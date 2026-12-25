import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { parseConfig } from './config.ts';
import { incrementalKey, keyInputPaths, readByLane } from './reuse-key.ts';

const config = parseConfig(readFileSync(new URL('../test/fixture/agnipariksha.json', import.meta.url), 'utf8'));
if (typeof config === 'string') throw new Error(config);
const KEY_POLICY = config.reuseKey;

const tracked = [
  'apps/server/src/a.ts',
  'apps/server/src/a.test.ts',
  'apps/server/test/helpers.ts',
  'apps/server/test/x.e2e.test.ts',
  'apps/server/vitest.config.ts',
  'apps/server/tsconfig.build.json',
  'apps/server/src/test-setup.ts',
  'apps/web/src/b.ts',
  'packages/shared/package.json',
  'packages/shared/tsconfig.build.json',
  'packages/shared/vitest.config.ts',
  'packages/shared/src/package.json',
  'packages/shared/src/index.ts',
  'packages/shared/src/money.ts',
  'packages/shared/src/money.test.ts',
  'packages/shared/src/other.ts',
  'packages/test-utils/src/builders.ts',
  'packages/test-utils/src/builders.test.ts',
  'scripts/mutation/arid-nodes.mjs',
  'scripts/mutation/thing.test.mjs',
  'scripts/mutation/runner.ts',
];

/** What the files say; every other one is empty. */
const texts: Record<string, string> = {
  'packages/shared/package.json': '{"name":"@x/shared","types":"./src/index.ts"}',
  'packages/shared/src/index.ts': "export { money } from './money';\nexport { other } from './other';",
  'packages/shared/src/money.ts': 'export const money = 1;',
  'packages/shared/src/other.ts': 'export const other = 1;',
  'apps/server/src/a.ts': "import { money } from '@x/shared';",
};
const read = (path: string): string => texts[path] ?? '';

test('the server key reads its config, helpers, test-utils, what it imports of shared, and the plugins', () => {
  assert.deepEqual(keyInputPaths('apps/server', 'stryker.config.mjs', tracked, KEY_POLICY, read).paths, [
    'apps/server/src/test-setup.ts',
    'apps/server/stryker.config.mjs',
    'apps/server/test/helpers.ts',
    'apps/server/tsconfig.build.json',
    'apps/server/vitest.config.ts',
    'node_modules/@stryker-mutator/core/package.json',
    'packages/shared/package.json',
    'packages/shared/src/money.ts',
    'packages/shared/tsconfig.build.json',
    'packages/test-utils/src/builders.ts',
    'pnpm-lock.yaml',
    'scripts/mutation/arid-nodes.mjs',
    'scripts/mutation/thing.test.mjs',
  ]);
});

test('a helper package runs in the lane, so what it imports of shared counts; its tests do not', () => {
  const imports = "import { other } from '@x/shared';";
  const held = (file: string): boolean =>
    keyInputPaths('apps/web', 'stryker.config.mjs', tracked, KEY_POLICY, (path) => (path === file ? imports : read(path))).paths.includes('packages/shared/src/other.ts');
  assert.equal(held('packages/test-utils/src/builders.ts'), true);
  assert.equal(held('packages/test-utils/src/builders.test.ts'), false);
  assert.equal(held('apps/web/src/b.ts'), true);
  assert.equal(held('apps/server/src/a.ts'), false, 'another lane');
});

test("a lane's tests count for what they import of shared", () => {
  const { paths } = keyInputPaths('apps/server', 'stryker.config.mjs', tracked, KEY_POLICY, (path) => (path === 'apps/server/src/a.test.ts' ? "import { other } from '@x/shared';" : read(path)));
  assert.equal(paths.includes('packages/shared/src/other.ts'), true);
});

test('imports that cannot be followed hold every file of shared but its tests, and say why', () => {
  const { paths, whole } = keyInputPaths('apps/server', 'stryker.config.mjs', tracked, KEY_POLICY, (path) => (path === 'apps/server/src/a.ts' ? "import { none } from '@x/shared';" : read(path)));
  assert.equal(whole, 'apps/server/src/a.ts takes none from @x/shared, which does not export it');
  assert.deepEqual(paths.filter((path) => path.startsWith('packages/shared/')), tracked.filter((path) => path.startsWith('packages/shared/') && !path.includes('.test.')).sort());
});

test('a lane of the root reads the whole repository: what its files import of shared counts, and its settings', () => {
  const { paths, whole } = keyInputPaths('', 'stryker.config.mjs', ['tools/a.ts', 'test/helper.ts', 'vitest.config.ts', ...tracked.filter((path) => path.startsWith('packages/shared/'))], KEY_POLICY, (path) => (path === 'tools/a.ts' ? "import { other } from '@x/shared';" : read(path)));
  assert.equal(whole, undefined);
  assert.deepEqual(paths, ['node_modules/@stryker-mutator/core/package.json', 'packages/shared/package.json', 'packages/shared/src/other.ts', 'packages/shared/tsconfig.build.json', 'pnpm-lock.yaml', 'stryker.config.mjs', 'test/helper.ts', 'vitest.config.ts']);
});

test("shared's own key leaves its sources out, and follows no import", () => {
  const { paths, whole } = keyInputPaths('packages/shared', 'stryker.config.mjs', tracked, KEY_POLICY, () => 'import {');
  assert.equal(whole, undefined);
  assert.equal(paths.includes('packages/shared/src/money.ts'), false);
  assert.equal(paths.includes('packages/shared/stryker.config.mjs'), true);
});

test('a repository without the shared package has nothing of it to follow', () => {
  const { paths, whole } = keyInputPaths('w', 'c.mjs', ['w/a.ts', 'shared-ui/a.ts', 'w/test/a.ts'], { ...KEY_POLICY, always: [], sharedWorkspace: 'shared' }, () => undefined);
  assert.equal(whole, undefined);
  assert.deepEqual(paths, ['w/c.mjs', 'w/test/a.ts']);
});

test('a workspace key tells test files, configs and helpers from look-alikes', () => {
  const policy = { always: [], pluginDir: 'tools/stryker/', helperPackages: ['libs/a/', 'libs/b/'], sharedWorkspace: 'shared' };
  const paths = [
    'w/test/x.test.ts.bak',
    'w/test/x.test.mts',
    'w/vite.config.mts',
    'w/vite.config.ts.bak',
    'w/src/vite.config.ts',
    'w/tsconfig.json.bak',
    'w/src/tsconfig.json',
    'libs/b/src/x.ts',
    'web/test/x.ts',
    'w/src/fixture/a.ts',
    'w/src/fixtures/a.ts',
    'w/src/__mocks__/a.ts',
    'w/contest/a.ts',
    'w/src/latest/a.ts',
  ];
  assert.deepEqual(keyInputPaths('w', 'stryker.config.mjs', paths, policy, () => undefined).paths, [
    'libs/b/src/x.ts',
    'w/src/__mocks__/a.ts',
    'w/src/fixture/a.ts',
    'w/src/fixtures/a.ts',
    'w/stryker.config.mjs',
    'w/test/x.test.ts.bak',
    'w/vite.config.mts',
  ]);
});

test('`setup` counts as the name of a folder or of a set-up file for tests, never as a word in another name', () => {
  const policy = { always: [], pluginDir: 'tools/', helperPackages: [], sharedWorkspace: 'shared' };
  const held = [
    'setup.ts', 'src/setup.js', 'vitest.setup.ts', 'jest.perf.setup.mjs', 'src/test-setup.ts', 'src/vitest-setup.cts', 'jestSetup.tsx', 'global-setup.ts',
    'src/globalSetup.ts', 'setup-tests.ts', 'src/setupTest.jsx', 'setup-jest.js', 'setupAfterEnv.ts', 'setup-env.ts', 'e2e/setup/screen.png',
  ];
  const left = [
    'e2e/screens/01-setup-phone.png', 'scripts/test-setup.sh', 'src/printer-setup.tsx', 'src/setup-printer.ts', 'src/presetup.ts', 'src/setup.md', 'src/setup.ts.bak',
    'src/test-setups.ts', 'src/setup-tests.json', 'src/setup-environment.ts', 'src/presetup-env.ts', 'setups/a.ts',
  ];
  const { paths } = keyInputPaths('w', 'c.mjs', [...held, ...left].map((path) => `w/${path}`), policy, () => undefined);
  assert.deepEqual(paths, ['w/c.mjs', ...held.map((path) => `w/${path}`)].sort());
});

test('readByLane: the lockfile counts by what the lane, its helpers, shared and the root install', () => {
  const lock = (more: string): string => `importers:

  .:
    devDependencies:
      root:
        version: 1.0.0

  apps/server:
    dependencies:
      server:
        version: 1.0.0

  apps/web:
    dependencies:
      web:
        version: 1.0.0

  tools:
    dependencies:
      tool:
        version: 1.0.0

  packages/shared:
    dependencies:
      shared:
        version: 1.0.0

  packages/test-utils:
    dependencies:
      helper:
        version: 1.0.0

packages:

  helper@1.0.0: {}

  tool@1.0.0: {}

  root@1.0.0: {}

  server@1.0.0: {}

  shared@1.0.0: {}

  web@1.0.0: {}

snapshots:

  helper@1.0.0: {}

  tool@1.0.0: {}

  root@1.0.0: {}

  server@1.0.0: {}

  shared@1.0.0: {}

  web@1.0.0: {}
`.replace(new RegExp(`(  ${more}@1.0.0:) {}`), '$1 changed');
  const manifests = ['tools/package.json', 'tools/helpers/a.ts', 'package.json', 'apps/server/package.json', 'apps/web/package.json', 'packages/shared/package.json', 'packages/test-utils/package.json', 'packages/test/package.json', 'packages/test-utils/src/x.ts'];
  // One helper folder is a whole package, the other a part of one.
  const policy = { ...KEY_POLICY, helperPackages: [...KEY_POLICY.helperPackages, 'tools/helpers/'] };
  const by = (text: string | undefined, path = 'pnpm-lock.yaml'): string | undefined => readByLane('apps/server', path, text, manifests, policy);
  const before = by(lock('none'));
  assert.match(before ?? '', /server@1\.0\.0/);
  assert.doesNotMatch(before ?? '', /web/);
  assert.equal(by(lock('web')), before);
  for (const name of ['root', 'server', 'shared', 'helper', 'tool']) assert.notEqual(by(lock(name)), before, name);
  const root = readByLane('', 'pnpm-lock.yaml', lock('none'), [], { ...KEY_POLICY, helperPackages: [] }) ?? '';
  assert.match(root, /root@1\.0\.0/, 'a lane of the root');
  assert.doesNotMatch(root, /server/);
  assert.equal(by('lockfileVersion: 6'), 'lockfileVersion: 6', 'one that cannot be read by lane counts whole');
  assert.equal(by(undefined), undefined);
  assert.equal(by(lock('web'), 'other.yaml'), lock('web'));
});

test('the key hashes each path with its content hash, in order', () => {
  const files: Record<string, string> = { a: '1', b: '2' };
  const sha = (text: string): string => createHash('sha256').update(text).digest('hex');
  const expected = createHash('sha256').update(`a\0${sha('1')}\n`).update(`b\0${sha('2')}\n`).digest('hex').slice(0, 16);
  assert.equal(incrementalKey(['a', 'b'], (path) => files[path]), expected);
});

test('the key is stable, moves with content, and is null when an input is unreadable', () => {
  const files: Record<string, string> = { a: '1', b: '2' };
  const read = (path: string) => files[path];
  const first = incrementalKey(['a', 'b'], read);
  assert.match(first ?? '', /^[0-9a-f]{16}$/);
  assert.equal(incrementalKey(['a', 'b'], read), first);
  files.b = '3';
  assert.notEqual(incrementalKey(['a', 'b'], read), first);
  assert.equal(incrementalKey(['a', 'missing'], read), null);
});
