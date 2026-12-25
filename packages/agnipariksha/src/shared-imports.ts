/**
 * The files of the shared package that a lane's code runs: followed import by
 * import and, through a file that only passes names on (the package's index),
 * name by name. A type is gone before a test runs, so it leads nowhere.
 *
 * What cannot be followed (the whole package taken as one value, a file that
 * does not parse, a name no file exports) is the reason to count every file.
 * An import whose module is not written as plain text, or that names the
 * package by an alias, is not seen.
 */
import { basename, dirname, join } from 'node:path/posix';

import { parse, type ParserPlugin } from '@babel/parser';

/** A syntax tree node, read by its fields: Babel's own types have a member per kind. */
interface Node {
  type: string;
  [field: string]: unknown;
}

/** An import: the module it names, and the names it takes, or null for all of them. */
interface Use {
  from: string;
  names: readonly string[] | null;
}

interface Module {
  uses: Use[];
  /** Names whose value this file makes. */
  own: Set<string>;
  types: Set<string>;
  /** Names passed on from another module, and what each is called there (null: that whole module). */
  passed: Map<string, { from: string; name: string | null }>;
  /** Modules whose every name is passed on (`export * from`). */
  stars: Set<string>;
}

export interface SharedFiles {
  files: Set<string>;
  /** Why every file of the package counts instead. */
  whole?: string;
}

const CODE = /\.[cm]?[jt]sx?$/;
const TYPESCRIPT = /\.[cm]?tsx?$/;
const DECLARATIONS = /\.d\.[cm]?ts$/;
const ENDINGS = ['', '.ts', '.tsx', '.mts', '.js', '.jsx', '.mjs', '.cjs', '.json', '/index.ts', '/index.tsx', '/index.js'];
/** Fields that hold types, and statements that are types: no value is in them. */
const TYPE_FIELDS: ReadonlySet<string> = new Set(['typeAnnotation', 'typeParameters', 'typeArguments', 'superTypeArguments', 'implements']);
const TYPE_STATEMENTS: ReadonlySet<string> = new Set(['TSInterfaceDeclaration', 'TSTypeAliasDeclaration']);
/** Calls that give a module as one value, and calls that put another in its place. */
const LOADERS: ReadonlySet<string> = new Set(['require', 'importActual', 'requireActual']);
const MOCKS: ReadonlySet<string> = new Set(['mock', 'doMock']);

class NotFollowed extends Error {}

const isNode = (value: unknown): value is Node => typeof (value as Partial<Node> | null | undefined)?.type === 'string';
const nodes = (value: unknown): Node[] => [value].flat().filter(isNode);
/** A name, written plainly or as a string. */
const nameOf = (node: unknown): string => String((node as Node).name ?? (node as Node).value);

/** A node, and the one it stands in: none for the node a walk starts from. */
interface Place {
  node: Node;
  around: Place | undefined;
}

/** Every node of `node` that is no type. */
function within(node: Node): Place[] {
  const places: Place[] = [{ node, around: undefined }];
  // The list grows while it is read, until no node has one that is not in it.
  for (const place of places) {
    for (const [field, value] of Object.entries(place.node)) {
      if (TYPE_FIELDS.has(field)) continue;
      for (const child of nodes(value)) if (!TYPE_STATEMENTS.has(child.type)) places.push({ node: child, around: place });
    }
  }
  return places;
}

/**
 * The names read off a module held as one value in `binding`: `binding.name`
 * wherever it stands in `scope`. Null when it is used in any other way. A
 * second thing of that name is read as the module too, which only adds names.
 * `spread` allows `...binding`: a mock that passes the real module on, whose
 * names count where the mocked module is imported.
 */
function namesRead(binding: string, scope: Node, spread: boolean): string[] | null {
  const names: string[] = [];
  for (const { node, around } of within(scope)) {
    if (node.name !== binding) continue;
    const parent = (around as Place).node;
    const plain = parent.computed !== true;
    if (parent.type === 'ImportNamespaceSpecifier' || parent.id === node) continue;
    if (parent.type === 'MemberExpression' && plain) {
      if (parent.object === node) names.push(nameOf(parent.property));
      continue;
    }
    if (parent.type === 'ObjectProperty' && plain && parent.value !== node) continue;
    if (parent.type === 'SpreadElement' && spread) continue;
    return null;
  }
  return names;
}

/** The names a mock's factory reads off the real module, which its first parameter loads: `vi.mock('m', async (original) => …)`. */
function namesMocked(factory: Node | undefined): readonly string[] | null {
  if (factory === undefined) return null;
  const [load] = nodes(factory.params);
  if (load === undefined) return [];
  const names: string[] = [];
  for (const { node, around } of within(factory)) {
    if (node.type !== 'CallExpression' || nameOf(node.callee) !== nameOf(load)) continue;
    let holder = around as Place;
    if (holder.node.type === 'AwaitExpression') holder = holder.around as Place;
    if (holder.node.type === 'SpreadElement') continue;
    const read = holder.node.type === 'VariableDeclarator' ? namesRead(nameOf(holder.node.id), factory, true) : null;
    if (read === null) return null;
    names.push(...read);
  }
  return names;
}

/** Imports that are calls, wherever they stand. */
function* loaded(program: Node): Generator<Use> {
  for (const { node } of within(program)) {
    if (node.type === 'ImportExpression') yield { from: nameOf(node.source), names: null };
    if (node.type !== 'CallExpression') continue;
    const callee = node.callee as Node;
    const called = nameOf(callee.property ?? callee);
    const [module, factory] = nodes(node.arguments);
    if (module?.type !== 'StringLiteral') continue;
    if (LOADERS.has(called)) yield { from: nameOf(module), names: null };
    if (MOCKS.has(called)) yield { from: nameOf(module), names: namesMocked(factory) };
  }
}

function readModule(path: string, text: string): Module {
  const plugins: ParserPlugin[] = ['decorators-legacy'];
  if (TYPESCRIPT.test(path)) plugins.push('typescript');
  // `<T>value` is a cast in a .ts file, and would read as JSX.
  if (path.endsWith('x') || !TYPESCRIPT.test(path)) plugins.push('jsx');
  let program: Node;
  try {
    program = parse(text, { sourceType: 'unambiguous', plugins }).program as unknown as Node;
  } catch (error: unknown) {
    // fail-open: a file that cannot be followed counts every file of the package.
    throw new NotFollowed(`${path} does not parse: ${(error as Error).message}`);
  }
  const module: Module = { uses: [...loaded(program)], own: new Set(), types: new Set(), passed: new Map(), stars: new Set() };
  for (const statement of nodes(program.body)) {
    const isType = (one: Node): boolean => (statement.importKind ?? statement.exportKind) === 'type' || (one.importKind ?? one.exportKind) === 'type';
    const from = isNode(statement.source) ? nameOf(statement.source) : undefined;
    const specifiers = nodes(statement.specifiers);
    if (statement.type === 'ImportDeclaration') {
      const names: string[] = [];
      let all = specifiers.length === 0;
      for (const one of specifiers.filter((specifier) => !isType(specifier))) {
        const read = one.type === 'ImportNamespaceSpecifier' ? namesRead(nameOf(one.local), program, false) : [one.type === 'ImportSpecifier' ? nameOf(one.imported) : 'default'];
        if (read === null) all = true;
        else names.push(...read);
      }
      module.uses.push({ from: from as string, names: all ? null : names });
    } else if (statement.type === 'ExportAllDeclaration') {
      if (!isType(statement)) module.stars.add(from as string);
    } else if (statement.type === 'ExportDefaultDeclaration') module.own.add('default');
    else {
      // `export { a }` or `export const a`: every other statement has neither names nor a declaration.
      for (const one of specifiers) {
        const name = nameOf(one.exported);
        if (isType(one)) module.types.add(name);
        else if (from === undefined) module.own.add(name);
        else module.passed.set(name, { from, name: one.type === 'ExportSpecifier' ? nameOf(one.local) : null });
      }
      const [declared] = nodes(statement.declaration);
      if (declared === undefined) continue;
      const names = TYPE_STATEMENTS.has(declared.type) ? module.types : module.own;
      // A pattern (`export const { a, b } = c`) holds its names; what stands beside them only adds to them.
      for (const { node } of nodes(declared.id ?? declared.declarations).flatMap((one) => within((one.id as Node | undefined) ?? one))) names.add(nameOf(node));
    }
  }
  return module;
}

/** Every string in `value`, however deep. */
const strings = (value: unknown): string[] => (typeof value === 'string' ? [value] : Object.values(value ?? {}).flatMap(strings));

/**
 * The files of `shared` that `readers` run, of those git sees. `readers` are
 * the lane's files, tests included, and those of the packages its tests use.
 */
export function sharedFiles(shared: string, readers: readonly string[], tracked: readonly string[], read: (path: string) => string | undefined): SharedFiles {
  const known = new Set(tracked);
  const modules = new Map<string, Module>();
  const files = new Set<string>();
  const taken = new Map<string, boolean>();

  const manifest = JSON.parse(read(`${shared}/package.json`) ?? '{}') as { name?: string; exports?: Record<string, unknown>; types?: string; main?: string };
  const packageName = manifest.name ?? shared;

  const moduleOf = (path: string): Module => {
    const module = modules.get(path) ?? readModule(path, read(path) ?? '');
    modules.set(path, module);
    return module;
  };

  /** The file of the package that `from` names in `file`, or null when it names something else. */
  const fileOf = (file: string, from: string): string | null => {
    let options: string[];
    if (from.startsWith('.')) {
      const path = join(dirname(file), from);
      if (!`${path}/`.startsWith(`${shared}/`)) return null;
      options = [...ENDINGS.map((ending) => `${path}${ending}`), path.replace(/\.([cm]?)js$/, '.$1ts'), path.replace(/\.jsx?$/, '.tsx')];
    } else if (from === packageName || from.startsWith(`${packageName}/`)) {
      const key = `.${from.slice(packageName.length)}`;
      options = strings(manifest.exports?.[key] ?? (key === '.' && [manifest.types, manifest.main])).map((path) => join(shared, path));
    } else return null;
    const found = options.find((path) => known.has(path) && !DECLARATIONS.test(path));
    if (found === undefined) throw new NotFollowed(`${file} imports ${from}, which leads to no file git sees`);
    return found;
  };

  const follow = (file: string, from: string, name: string | null): void => {
    const target = fileOf(file, from);
    if (target !== null && !take(target, name)) throw new NotFollowed(`${file} takes ${name} from ${from}, which does not export it`);
  };

  const run = (file: string): void => {
    files.add(file);
    for (const { from, names } of moduleOf(file).uses) for (const name of names ?? [null]) follow(file, from, name);
  };

  /** Count what `name` of `file` runs, or for null all of it. False when the file has no such name. */
  const take = (file: string, name: string | null): boolean => {
    const key = JSON.stringify([file, name]);
    const before = taken.get(key);
    if (before !== undefined) return before;
    // Until it is found: two files that pass on each other's every name ask each other once.
    taken.set(key, false);
    const found = (): true => {
      taken.set(key, true);
      return true;
    };
    if (!CODE.test(file)) {
      files.add(file);
      return found();
    }
    const module = moduleOf(file);
    if (name === null) {
      found();
      run(file);
      for (const { from, name: there } of module.passed.values()) follow(file, from, there);
      for (const from of module.stars) follow(file, from, null);
      return true;
    }
    if (module.own.has(name)) {
      found();
      run(file);
      return true;
    }
    const passed = module.passed.get(name);
    if (passed === undefined) {
      // After the values: one name can be both a constant and its type.
      if (module.types.has(name)) return found();
      const starred = [...module.stars].some((from) => {
        const target = fileOf(file, from);
        return target !== null && take(target, name);
      });
      if (!starred) return false;
    }
    found();
    // `import './globals'` beside it: asked for by whoever loads this file.
    for (const { from, names } of module.uses) if (names === null) follow(file, from, null);
    if (passed !== undefined) {
      // Passed on under another name, which name it is stands in this file alone.
      if (passed.name !== name) files.add(file);
      follow(file, passed.from, passed.name);
    }
    return true;
  };

  try {
    for (const reader of readers.filter((path) => CODE.test(path))) {
      const text = read(reader);
      if ([packageName, basename(shared)].some((word) => text?.includes(word))) take(reader, null);
    }
  } catch (error: unknown) {
    // fail-open: what cannot be followed counts every file of the package, as the reason says.
    if (error instanceof NotFollowed) return { files: new Set(), whole: error.message };
    throw error;
  }
  return { files: new Set([...files].filter((path) => path.startsWith(`${shared}/`))) };
}
