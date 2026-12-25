import assert from 'node:assert/strict';
import { test } from 'node:test';

import { sharedFiles, type SharedFiles } from './shared-imports.ts';

const MANIFEST = JSON.stringify({ name: '@x/shared', exports: { '.': { types: './src/index.ts', default: './dist/index.js' }, './deep': ['./gone.ts', './src/deep.ts'], './typed': { types: './typed.d.ts', default: './typed.js' }, './data.json': './src/data.json' } });

/** The shared package: an index that passes names on, and files that make them. */
const SHARED: Record<string, string> = {
  'shared/package.json': MANIFEST,
  'shared/src/index.ts': `
    import type { Money } from './money';
    export type { Money };
    export { money, toCents } from './money';
    export { day } from './day';
    export { old as fresh } from './renamed';
    export type { Shape } from './shape';
    export { type Size, size } from './size';
    export * from './stars';
    export * from './more-stars';
    export type * from './shape';
    export * as math from './math';
    export { z } from 'zod';
  `,
  'shared/src/money.ts': "import { round } from './math'; import type { Shape } from './shape'; export type Money = number; export const money = round(1); export function toCents() {}",
  'shared/src/math.ts': 'export const round = (n: number) => n; export const floor = 1;',
  'shared/src/day.ts': "import { useful, type Unused } from './helpers'; import './globals'; export class day { x = useful; }",
  'shared/src/helpers.ts': "export { useful } from './useful'; export { idle } from './idle';",
  'shared/src/useful.ts': 'export const useful = 1;',
  'shared/src/idle.ts': 'export const idle = 1;',
  'shared/src/globals.ts': 'globalThis.x = 1;',
  'shared/src/renamed.ts': 'export const old = 1;',
  'shared/src/shape.ts': 'export interface Shape { a: 1 }',
  'shared/src/size.ts': 'export type Size = 1; export const size = 1;',
  'shared/src/stars.ts': "export * from './more-stars'; export const star = 1;",
  'shared/src/more-stars.ts': "export * from './stars'; export * from 'elsewhere'; export const moreStar = 1;",
  'shared/src/deep.ts': 'export default function deep() {}',
  'shared/src/data.json': '{}',
  'shared/src/view.tsx': 'export const View = () => <b>{1}</b>;',
  'shared/typed.d.ts': 'export const typed: 1;',
  'shared/typed.js': 'export const typed = 1;',
};

function follow(files: Record<string, string>): SharedFiles {
  const all: Record<string, string> = { ...SHARED, ...files };
  return sharedFiles('shared', Object.keys(files).filter((path) => !path.startsWith('shared/')), Object.keys(all), (path) => all[path]);
}

/** The shared files that one file of a lane leads to, named within `shared/src/`. */
function from(text: string, path = 'app/src/a.ts', more: Record<string, string> = {}): string[] {
  const { files, whole } = follow({ [path]: text, ...more });
  assert.equal(whole, undefined);
  return [...files].map((file) => file.replace('shared/src/', '')).sort();
}

const whyWhole = (text: string, path = 'app/src/a.ts', more: Record<string, string> = {}): string | undefined => {
  const { files, whole } = follow({ [path]: text, ...more });
  assert.deepEqual([...files], []);
  return whole;
};

/** All that the index of the package leads to. */
const EVERYTHING = ['day.ts', 'globals.ts', 'index.ts', 'math.ts', 'money.ts', 'more-stars.ts', 'renamed.ts', 'size.ts', 'stars.ts', 'useful.ts'];

test('a name leads through the index to the file that makes it, and to what that file runs', () => {
  assert.deepEqual(from("import { money } from '@x/shared';"), ['math.ts', 'money.ts']);
  assert.deepEqual(from("import { toCents as cents } from '@x/shared';"), ['math.ts', 'money.ts']);
  assert.deepEqual(from("import { 'size' as s } from '@x/shared';"), ['size.ts']);
  assert.deepEqual(from("import { day } from '@x/shared';"), ['day.ts', 'globals.ts', 'useful.ts'], 'a side-effect import runs; a name beside the one taken does not');
  assert.deepEqual(from("import { money } from '@x/shared'; import { size } from '@x/shared';"), ['math.ts', 'money.ts', 'size.ts']);
  assert.deepEqual(from("import { z } from '@x/shared';"), [], 'the index passes on another package');
  assert.deepEqual(from("import { size } from '@x/shared';", 'app/src/a.ts', { 'app/src/b.ts': "import { size } from '@x/shared';" }), ['size.ts'], 'taken twice');
  assert.deepEqual(from("export { size } from '@x/shared'; export { floor as f } from '../../shared/src/math';"), ['math.ts', 'size.ts'], 'a lane passes names on too');
});

test('a name passed on under another one counts the file that renames it', () => {
  assert.deepEqual(from("import { fresh } from '@x/shared';"), ['index.ts', 'renamed.ts']);
  assert.deepEqual(from("import { math } from '@x/shared';"), ['index.ts', 'math.ts'], 'export * as');
});

test('what a file that passes names on imports for its effect runs, however the name is passed', () => {
  const barrel = "import './globals'; import { idle } from './idle'; export { size } from './size'; export * from './useful'; export type { Shape } from './shape';";
  const through = (name: string): string[] => from(`import { ${name} } from '../../shared/src/barrel';`, 'app/src/a.ts', { 'shared/src/barrel.ts': barrel });
  assert.deepEqual(through('size'), ['globals.ts', 'size.ts']);
  assert.deepEqual(through('useful'), ['globals.ts', 'useful.ts']);
  assert.deepEqual(through('Shape'), []);
});

test('a name behind `export *` is looked for in turn, and two files that pass on each other end the search', () => {
  assert.deepEqual(from("import { star } from '@x/shared';"), ['stars.ts']);
  assert.deepEqual(from("import { moreStar } from '@x/shared';"), ['more-stars.ts']);
  assert.equal(whyWhole("import { none } from '@x/shared';"), 'app/src/a.ts takes none from @x/shared, which does not export it');
});

test('a type leads nowhere', () => {
  for (const text of [
    "import type { money } from '@x/shared';",
    "import { type money } from '@x/shared';",
    "import type * as shared from '@x/shared';",
    "import { Shape, Money, Size } from '@x/shared';",
    "import { Shape } from '../../shared/src/shape';",
    "import { Money } from '../../shared/src/money';",
    "export type { money } from '@x/shared';",
    "export { type money } from '@x/shared';",
    "export type * from '@x/shared';",
    "let x: typeof import('@x/shared'); let y: import('@x/shared').Shape;",
    "type T = typeof import('@x/shared'); interface I { a: import('@x/shared').Shape }",
    "f<typeof import('@x/shared')>();",
  ]) {
    assert.deepEqual(from(text), [], text);
  }
  assert.deepEqual(from("import { type money, size } from '@x/shared';"), ['size.ts']);
});

test('one name can be a constant and its type', () => {
  assert.deepEqual(from("import { both } from '../../shared/src/both';", 'app/src/a.ts', { 'shared/src/both.ts': 'export type both = 1; export const both = 1;' }), ['both.ts']);
});

test('the whole package as a value counts what its index leads to', () => {
  for (const text of [
    "import '@x/shared';",
    "import * as shared from '@x/shared'; use(shared);",
    "import * as shared from '@x/shared'; shared['money'];",
    "import * as shared from '@x/shared'; const { money } = shared;",
    "import * as shared from '@x/shared'; const copy = { ...shared };",
    "import * as shared from '@x/shared'; const copy = { shared };",
    "import * as shared from '@x/shared'; const copy = { a: shared };",
    "import * as shared from '@x/shared'; const copy = { [shared]: 1 };",
    "import * as shared from '@x/shared'; other[shared];",
    "export * from '@x/shared';",
    "export * as shared from '@x/shared';",
    "const shared = require('@x/shared');",
    "import('@x/shared');",
    "await vi.importActual('@x/shared');",
    "jest.requireActual('@x/shared');",
    "vi.mock('@x/shared');",
    "vi.doMock('@x/shared', async (load) => use(await load()));",
    "vi.mock('@x/shared', async (load) => { const real = await load(); return real; });",
    "vi.mock('@x/shared', async (load) => { const { size } = await load(); return { size }; });",
  ]) {
    assert.deepEqual(from(text), EVERYTHING, text);
  }
});

test('a namespace leads to the names read off it', () => {
  const read = (use: string): string[] => from(`import * as shared from '@x/shared'; ${use}`);
  assert.deepEqual(read(''), []);
  assert.deepEqual(read('shared.size; shared.fresh();'), ['index.ts', 'renamed.ts', 'size.ts']);
  assert.deepEqual(read('type S = typeof shared; let s: shared.Shape; s as shared.Money;'), []);
  assert.deepEqual(read('function f<T extends shared.A>(): shared.B {} f<shared.C>(); class D extends E<shared.F> implements shared.day {} interface I extends shared.day {}'), []);
  assert.deepEqual(read('function g() { const shared = 1; } class C { m = function shared() {}; }'), [], 'another thing of that name');
  assert.deepEqual(read('other.shared; const o = { shared: 1 }; o.shared.size;'), [], 'the word as the name of a member');
  assert.deepEqual(from("import * as shared from '@x/shared'; const x = <shared.View a={shared.size} />;", 'app/src/a.tsx'), EVERYTHING, 'a component read off it');
});

test("a mock counts what its factory reads off the real module; the module's users name the rest", () => {
  const mock = (factory: string): string[] => from(`vi.mock('@x/shared', ${factory});`);
  assert.deepEqual(mock('() => ({ money: fn() })'), []);
  assert.deepEqual(mock('async (load) => ({ ...(await load()), money: 1 })'), []);
  assert.deepEqual(mock("async (load) => { const real = await load<typeof import('@x/shared')>(); return { ...real, size: fn(real.size) }; }"), ['size.ts']);
  assert.deepEqual(mock('async function (load) { const real = await load(); const again = await load(); return { a: real.size, b: again.fresh }; }'), ['index.ts', 'renamed.ts', 'size.ts']);
  assert.deepEqual(mock('(load) => { const real = load(); return { a: real.size }; }'), ['size.ts']);
  assert.deepEqual(mock('async (load) => { other(); return { ...(await load()) }; }'), []);
  assert.deepEqual(from("mock('@x/shared', () => ({}));"), [], 'called by its own name');
});

test('calls that only name the package, and imports of other modules, lead nowhere', () => {
  for (const text of [
    "expect('@x/shared'); log('@x/shared', 1); vi.unmock('@x/shared');",
    "require(shared); require(); require(`@x/shared`);",
    "import { a } from './shared-things'; import b from 'b'; import { c } from '@x/shared-ui'; require('b');",
    "import { d } from '../../shared-ui/src/d';",
  ]) {
    assert.deepEqual(from(text), [], text);
  }
});

test('a file of the package is found by its path, whatever its ending', () => {
  const at = (path: string, text = 'export const it = 1;', spec = path.replace(/(\/index)?\.\w+$/, '')): string[] => from(`import { it } from '../../${spec}';`, 'app/src/a.ts', { [path]: text });
  for (const ending of ['ts', 'tsx', 'mts', 'js', 'jsx', 'mjs', 'cjs']) assert.deepEqual(at(`shared/src/it.${ending}`), [`it.${ending}`]);
  for (const ending of ['ts', 'tsx', 'js']) assert.deepEqual(at(`shared/src/it/index.${ending}`), [`it/index.${ending}`]);
  assert.deepEqual(at('shared/src/it.json', '{}'), ['it.json']);
  assert.deepEqual(at('shared/src/it.ts', undefined, 'shared/src/it.ts'), ['it.ts']);
  assert.deepEqual(at('shared/src/it.ts', undefined, 'shared/src/it.js'), ['it.ts']);
  assert.deepEqual(at('shared/src/it.mts', undefined, 'shared/src/it.mjs'), ['it.mts']);
  assert.deepEqual(at('shared/src/it.tsx', undefined, 'shared/src/it.js'), ['it.tsx']);
  assert.deepEqual(at('shared/src/it.tsx', undefined, 'shared/src/it.jsx'), ['it.tsx']);
  assert.deepEqual(at('shared/src/it.cts', undefined, 'shared/src/it.cjs'), ['it.cts']);
  assert.deepEqual(at('shared/src/it.js', undefined, 'shared/src/it.js'), ['it.js']);
  for (const folder of ['it.ts', 'it.tsx']) {
    assert.match(whyWhole("import { a } from '../../shared/src/it.js/b.ts';", 'app/src/a.ts', { [`shared/src/${folder}/b.ts`]: 'export const a = 1;' }) ?? '', /leads to no file/, 'only an ending is read as another one');
  }
  assert.deepEqual(at('shared/index.ts', undefined, 'shared'), ['shared/index.ts']);
  assert.equal(whyWhole("import { a } from '../../shared/src/gone';"), 'app/src/a.ts imports ../../shared/src/gone, which leads to no file git sees');
});

test('a path into the package is found by its manifest', () => {
  assert.deepEqual(from("import deep from '@x/shared/deep';"), ['deep.ts'], 'the first that git sees');
  assert.deepEqual(from("import data from '@x/shared/data.json';"), ['data.json']);
  assert.deepEqual(from("import { typed } from '@x/shared/typed';"), ['shared/typed.js'], 'never a declaration file');
  assert.equal(whyWhole("import { a } from '@x/shared/other';"), 'app/src/a.ts imports @x/shared/other, which leads to no file git sees');
  const plain = (manifest: object): Record<string, string> => ({ 'shared/package.json': JSON.stringify({ name: '@x/shared', ...manifest }) });
  assert.deepEqual(from("import { size } from '@x/shared';", 'app/src/a.ts', plain({ types: 'src/size.ts', main: 'dist/index.js' })), ['size.ts']);
  assert.deepEqual(from("import { size } from '@x/shared';", 'app/src/a.ts', plain({ main: './src/size.ts' })), ['size.ts']);
  assert.equal(whyWhole("import { size } from '@x/shared/size';", 'app/src/a.ts', plain({ main: './src/size.ts' })), 'app/src/a.ts imports @x/shared/size, which leads to no file git sees');
  assert.deepEqual(from("import { size } from '@x/shared';", 'app/src/a.ts', plain({ exports: { '.': { browser: null, default: './src/size.ts' } } })), ['size.ts']);
  const declared = { 'shared/a.d.ts': 'export const size: 1;', 'shared/a.d.mts': 'export const size: 1;', 'shared/a.d.ts.js': 'export const size = 1;' };
  assert.deepEqual(from("import { size } from '@x/shared';", 'app/src/a.ts', { ...plain({ exports: { '.': ['./a.d.ts', './a.d.mts', './a.d.ts.js'] } }), ...declared }), ['shared/a.d.ts.js']);
  assert.equal(whyWhole("import { size } from '@x/shared';", 'app/src/a.ts', plain({ exports: { '.': null } })), 'app/src/a.ts imports @x/shared, which leads to no file git sees');
});

test('a manifest that does not say which package it is counts every file', () => {
  const why = (text: string | undefined): string => sharedFiles('shared', [], [], () => text).whole ?? '';
  assert.equal(why(undefined), 'shared/package.json cannot be read');
  assert.match(why('{'), /^shared\/package\.json does not parse: ./);
  for (const text of ['{}', 'null', '{"name":""}']) assert.equal(why(text), 'shared/package.json names no package', text);
});

test('of targets that depend on a condition, each that git sees counts, and one of them must have the name', () => {
  const manifest = JSON.stringify({ name: '@x/shared', exports: { '.': { browser: './src/browser.ts', types: './src/index.d.ts', default: './src/size.ts' } } });
  const at = (browser: string): SharedFiles => follow({ 'app/src/a.ts': "import { size } from '@x/shared';", 'shared/package.json': manifest, 'shared/src/browser.ts': browser });
  assert.deepEqual([...at('export const size = 2;').files].sort(), ['shared/src/browser.ts', 'shared/src/size.ts']);
  assert.deepEqual([...at('export const other = 2;').files], ['shared/src/size.ts']);
  assert.deepEqual(from("import { it } from '../../shared/src/it';", 'app/src/a.ts', { 'shared/src/it.ts': 'export const it = 1;', 'shared/src/it.js': 'export const it = 1;' }), ['it.ts'], 'a path leads to one file');
});

test('every way to make a name counts as made there', () => {
  const made = (text: string, name = 'it', path = 'shared/src/it.ts'): string[] =>
    from(`import ${name === 'default' ? 'it' : `{ ${name} }`} from '../../${path}';`, 'app/src/a.ts', { [path]: text });
  for (const text of [
    'export const it = 1;',
    'export let other = 1, it = 2;',
    'export const { it } = f();',
    'export const { a: { it = 1 }, ...rest } = f();',
    'export const [, it] = f();',
    'export function it() {}',
    'export async function* it() {}',
    'export class it {}',
    'export enum it { A }',
    'export namespace it { export const a = 1; }',
    'const it = 1; export { it };',
    'const a = 1; export { a as it };',
    "import { size } from './size'; const it = size; export { it as 'it' };",
  ]) {
    assert.ok(made(text).includes('it.ts'), text);
  }
  assert.deepEqual(made('export default 1;', 'default'), ['it.ts']);
  assert.deepEqual(made('export default class A {}', 'default'), ['it.ts']);
  assert.deepEqual(made('const a = 1; export { a as default };', 'default'), ['it.ts']);
  assert.deepEqual(from("import { it } from '../../shared/src/it';", 'app/src/a.ts', { 'shared/src/it.ts': 'export type { it }; type it = 1;' }), []);
  assert.equal(whyWhole("import it from '../../shared/src/size';"), 'app/src/a.ts takes default from ../../shared/src/size, which does not export it');
  assert.match(whyWhole("import { it } from '../../shared/src/it';", 'app/src/a.ts', { 'shared/src/it.ts': 'const it = 1; it;' }) ?? '', /takes it from/, 'not exported');
});

test('files that import each other are each counted once', () => {
  assert.deepEqual(
    from("import { a } from '../../shared/src/a';", 'app/src/a.ts', { 'shared/src/a.ts': "import { b } from './b'; export const a = b;", 'shared/src/b.ts': "import { a } from './a'; import { size } from './size'; export const b = () => a + size;" }),
    ['a.ts', 'b.ts', 'size.ts'],
  );
});

test('a file of the package is read once, and a lane file that is no code never', () => {
  const texts: Record<string, string> = { ...SHARED, 'app/a.ts': "import { size, money } from '@x/shared';" };
  const asked: string[] = [];
  const { files, whole } = sharedFiles('shared', ['app/a.ts', 'app/picture.png'], Object.keys(texts), (path) => {
    asked.push(path);
    return texts[path];
  });
  assert.equal(whole, undefined);
  assert.deepEqual([...files].sort(), ['shared/src/math.ts', 'shared/src/money.ts', 'shared/src/size.ts']);
  assert.deepEqual(asked.filter((path) => path === 'shared/src/index.ts' || path.startsWith('app/')), ['app/a.ts', 'app/a.ts', 'shared/src/index.ts']);
});

test('a file that git lists and that cannot be read counts every file', () => {
  const read = (path: string): string | undefined => ({ ...SHARED, 'app/a.ts': "import '../shared/src/gone';" })[path];
  assert.equal(sharedFiles('shared', ['app/gone.ts'], [], read).whole, 'app/gone.ts cannot be read');
  assert.equal(sharedFiles('shared', ['app/a.ts'], ['shared/src/gone.ts'], read).whole, 'shared/src/gone.ts cannot be read');
});

test("each language is read as its own: a cast in .ts, a tag in .tsx, .jsx and .js, a decorator's parameters", () => {
  assert.deepEqual(from("import { size } from '@x/shared'; const a = <number>size;"), ['size.ts']);
  assert.deepEqual(from("import { size } from '@x/shared'; @Injectable() class A { constructor(@Inject(size) private readonly b: number) {} }"), ['size.ts']);
  for (const path of ['app/a.tsx', 'app/a.jsx', 'app/a.js', 'app/a.mjs', 'app/a.cjs', 'app/a.ts.js']) assert.deepEqual(from("import { size } from '@x/shared'; const a = <b>{size}</b>;", path), ['size.ts'], path);
  assert.deepEqual(from("import * as shared from '@x/shared'; a < shared.size > (b);", 'app/a.js'), ['size.ts'], 'two comparisons, where TypeScript reads a type');
  assert.deepEqual(from("const { size } = require('b');", 'app/shared.cjs'), []);
  assert.deepEqual(from("import { size } from '@x/shared'; const a: number = size;", 'app/a.cts'), ['size.ts']);
});

test('a file that does not parse counts every file of the package, unless it never names the package', () => {
  assert.match(whyWhole("import { size from '@x/shared';") ?? '', /^app\/src\/a\.ts does not parse: .+/);
  assert.match(whyWhole("import { broken } from '../../shared/src/broken';", 'app/src/a.ts', { 'shared/src/broken.ts': 'export const = 1;' }) ?? '', /^shared\/src\/broken\.ts does not parse: /);
  assert.deepEqual(from('import { size from "b";'), [], 'nothing in it can lead to the package');
  assert.deepEqual(from("import { size } from '@x/shared' {", 'app/README.md'), [], 'no code');
});

test('a fault that is not about following an import is thrown', () => {
  assert.throws(() => sharedFiles('shared', ['app/a.ts'], [], () => { throw new Error('EIO'); }), /EIO/);
  const read = (path: string): string | undefined => { if (path === 'shared/src/size.ts') throw new Error('EIO'); return { 'shared/package.json': MANIFEST, 'app/a.ts': "import { size } from '../shared/src/size';" }[path]; };
  assert.throws(() => sharedFiles('shared', ['app/a.ts'], ['shared/src/size.ts'], read), /EIO/);
});
