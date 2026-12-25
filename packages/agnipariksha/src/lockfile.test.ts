import assert from 'node:assert/strict';
import { test } from 'node:test';

import { LOCKFILE, lockedFor } from './lockfile.ts';

const LONG = `long@1.0.0(${'peer@1.0.0'.repeat(110)})`;

/** As pnpm 12 writes one: a document for pnpm itself, then the repository's. */
const LOCK = `---
lockfileVersion: '9.0'

importers:

  .:
    packageManagerDependencies:
      pnpm:
        specifier: 12.10.0
        version: 12.10.0

packages:

  pnpm@12.10.0:
    resolution: {integrity: sha512-pnpm}

snapshots:

  pnpm@12.10.0: {}

---
lockfileVersion: '9.0'

settings:
  autoInstallPeers: false

overrides:
  a: 1.0.0

importers:

  .:
    devDependencies:
      tool:
        specifier: 1.0.0
        version: 1.0.0

  apps/one:
    dependencies:
      '@s/a':
        specifier: ^1.0.0
        version: 1.0.0(b@2.0.0)
      lib:
        specifier: workspace:*
        version: link:../../packages/lib
    devDependencies:
      called:
        specifier: npm:real@3.0.0
        version: real@3.0.0
    dependenciesMeta:
      '@s/a':
        injected: true

  apps/two:
    dependencies:
      ${'long'}:
        specifier: 1.0.0
        version: ${LONG.slice('long@'.length)}

  packages/lib:
    optionalDependencies:
      b:
        specifier: 2.0.0
        version: 2.0.0

packages:

  '@s/a@1.0.0':
    resolution: {integrity: sha512-a}
    peerDependencies:
      b: '*'

  b@2.0.0:
    resolution: {integrity: sha512-b}

  c@1.0.0:
    resolution: {integrity: sha512-c}

  d@1.0.0:
    resolution: {integrity: sha512-d}

  long@1.0.0:
    resolution: {integrity: sha512-long}

  real@3.0.0:
    resolution: {integrity: sha512-real}

  tool@1.0.0:
    resolution: {integrity: sha512-tool}

snapshots:

  '@s/a@1.0.0(b@2.0.0)':
    dependencies:
      b: 2.0.0
      c: '1.0.0'
    transitivePeerDependencies:
      - supports-color

  b@2.0.0:
    optionalDependencies:
      '@s/a': 1.0.0(b@2.0.0)

  c@1.0.0: {}

  d@1.0.0: {}

  ? ${LONG}
  : dependencies:
      d: 1.0.0

  real@3.0.0: {}

  tool@1.0.0: {}
`;

const packagesOf = (lock: string, ...workspaces: string[]): string[] | null =>
  lockedFor(lock, workspaces)?.split('\n').filter((line) => /^(importers|snapshots) /.test(line)).map((line) => line.replace(LONG, 'LONG')) ?? null;

test('a workspace leads to its packages, through links and aliases, and to theirs', () => {
  assert.equal(LOCKFILE, 'pnpm-lock.yaml');
  assert.deepEqual(packagesOf(LOCK, 'apps/one'), ['importers apps/one', 'importers packages/lib', 'snapshots @s/a@1.0.0(b@2.0.0)', 'snapshots b@2.0.0', 'snapshots c@1.0.0', 'snapshots real@3.0.0']);
  assert.deepEqual(packagesOf(LOCK, 'packages/lib'), ['importers packages/lib', 'snapshots @s/a@1.0.0(b@2.0.0)', 'snapshots b@2.0.0', 'snapshots c@1.0.0']);
  assert.deepEqual(packagesOf(LOCK, 'apps/two'), ['importers apps/two', 'snapshots d@1.0.0', 'snapshots LONG'], 'a long key stands on a line of its own');
  assert.deepEqual(packagesOf(LOCK, '.'), ['importers .', 'snapshots tool@1.0.0'], "pnpm's own document names no package the root installs");
});

test('several workspaces give what each leads to, once, whatever their order', () => {
  assert.equal(lockedFor(LOCK, ['apps/one', 'packages/lib', '.']), lockedFor(LOCK, ['.', 'packages/lib', 'apps/one', '.']));
  assert.deepEqual(packagesOf(LOCK, '.', 'packages/lib')?.length, 6);
});

test('a package is held as the lockfile has it: its checksum, its dependencies and what the workspace asks for', () => {
  const before = lockedFor(LOCK, ['apps/one']);
  for (const [from, to] of [
    ['integrity: sha512-c', 'integrity: sha512-other'],
    ['integrity: sha512-a', 'integrity: sha512-other'],
    ['specifier: ^1.0.0', 'specifier: ^1.0.1'],
    ['injected: true', 'injected: false'],
    ['- supports-color', '- other'],
  ] as const) {
    assert.ok(LOCK.includes(from));
    assert.notEqual(lockedFor(LOCK.replace(from, to), ['apps/one']), before, from);
  }
  for (const [from, to] of [
    ['integrity: sha512-tool', 'integrity: sha512-other'],
    ['integrity: sha512-long', 'integrity: sha512-other'],
    ['integrity: sha512-pnpm', 'integrity: sha512-other'],
    ['autoInstallPeers: false', 'autoInstallPeers: true'],
  ] as const) {
    assert.ok(LOCK.includes(from));
    assert.equal(lockedFor(LOCK.replace(from, to), ['apps/one']), before, from);
  }
});

test('what is held is the text of each entry under its section and name', () => {
  const lock = `importers:
  a:
    dependencies:
      '@s/p':
        version: 1.0.0(q@1.0.0)
packages:
  '@s/p@1.0.0':
    resolution: {integrity: p}
snapshots:
  '@s/p@1.0.0(q@1.0.0)': {}`;
  assert.equal(
    lockedFor(lock, ['a']),
    `importers a

    dependencies:
      '@s/p':
        version: 1.0.0(q@1.0.0)
packages @s/p@1.0.0

    resolution: {integrity: p}
snapshots @s/p@1.0.0(q@1.0.0)
{}`,
  );
});

test('a workspace or a package that is not there, or a file of another shape, is not read by workspace', () => {
  assert.equal(lockedFor(LOCK, ['apps/three']), null);
  assert.equal(lockedFor(LOCK, ['apps/one', 'apps/three']), null);
  assert.equal(lockedFor(LOCK.replace('  c@1.0.0: {}\n', ''), ['apps/one']), null, 'no snapshot');
  assert.equal(lockedFor(LOCK.replace('  c@1.0.0:\n    resolution: {integrity: sha512-c}\n', ''), ['apps/one']), null, 'no package');
  assert.equal(lockedFor('', ['.']), null);
});
