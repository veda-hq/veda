/**
 * What pnpm's lockfile holds for some workspaces: the packages their
 * dependencies lead to. The rest of the file is other workspaces' packages,
 * which change nothing here.
 *
 * The file is read by its lines: pnpm writes it, always in one shape. Each
 * entry of a section stands at two spaces and is a block of deeper lines.
 */
import { join } from 'node:path/posix';

export const LOCKFILE = 'pnpm-lock.yaml';

/** The groups of an entry that lead to other packages. */
const DEPENDENCIES: ReadonlySet<string | undefined> = new Set(['dependencies', 'devDependencies', 'optionalDependencies']);

/** How deep a line stands, its key, and what follows the key on it. */
function readLine(line: string): { depth: number; key: string; value: string | undefined } {
  const [key, value] = `${line} `.split(': ').map((part) => part.replaceAll("'", '').trim());
  return { depth: line.search(/\S/), key: String(key), value };
}

/** Each entry of each section, by `section key`. A file of several documents holds the first one's too. */
function blocksOf(lockfile: string): Map<string, string[]> {
  const blocks = new Map<string, string[]>();
  let section: string | undefined;
  let block: string[] | undefined;
  // A key of over 1024 characters stands on a line of its own: `? key`, then `: ` and the entry.
  for (const line of lockfile.replaceAll('\n  ? ', '\n  ').replaceAll('\n  : ', ':\n    ').split('\n')) {
    const { depth, key, value } = readLine(line);
    if (depth === 0) section = key;
    else if (depth === 2) {
      const name = `${section} ${key}`;
      block = [...(blocks.get(name) ?? []), String(value)];
      blocks.set(name, block);
    } else block?.push(line);
  }
  return blocks;
}

/** The versions a block's dependencies are locked at: `name: version` in a package's entry, `version:` under the name in a workspace's. */
function* dependenciesOf(block: readonly string[]): Generator<{ name: string; version: string }> {
  let group: string | undefined;
  let name: string | undefined;
  for (const { depth, key, value } of block.map(readLine)) {
    if (depth === 4) group = key;
    if (!DEPENDENCIES.has(group)) continue;
    if (depth === 6) name = key;
    if ((depth === 6 || key === 'version') && value) yield { name: String(name), version: value };
  }
}

/** The blocks of the lockfile that `workspaces` install, sorted, or null when one of them cannot be found. */
export function lockedFor(lockfile: string, workspaces: readonly string[]): string | null {
  const blocks = blocksOf(lockfile);
  const taken = new Map<string, string>();
  const waiting = workspaces.map((name) => ({ section: 'importers', name }));
  for (const { section, name } of waiting) {
    const entry = `${section} ${name}`;
    if (taken.has(entry)) continue;
    // What a package's entry says beside its dependencies, its checksum among it, stands under its name with no peers.
    const entries = section === 'snapshots' ? [entry, `packages ${name.replace(/\(.*/, '')}`] : [entry];
    for (const one of entries) {
      const block = blocks.get(one);
      if (block === undefined) return null;
      taken.set(one, [one, ...block].join('\n'));
    }
    for (const { name: dependency, version } of dependenciesOf(blocks.get(entry) as string[])) {
      if (version.startsWith('link:')) waiting.push({ section: 'importers', name: join(name, version.slice('link:'.length)) });
      // An alias is locked as the package it stands for: `name: other@1.0.0`.
      else waiting.push({ section: 'snapshots', name: blocks.has(`snapshots ${version}`) ? version : `${dependency}@${version}` });
    }
  }
  return [...taken.keys()].sort().map((entry) => taken.get(entry)).join('\n');
}
