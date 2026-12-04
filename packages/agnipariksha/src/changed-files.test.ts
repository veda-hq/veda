import assert from 'node:assert/strict';
import { test } from 'node:test';

import { changedFiles, commentOnly, staleBase } from './changed-files.ts';

function fakeGit(outputs: Record<string, string>) {
  const calls: string[][] = [];
  const git = (args: string[]): string => {
    calls.push(args);
    return outputs[args[0] as string] ?? '';
  };
  return { git, calls };
}

test('changed files: merge-base to working tree, deletions out, untracked in, deduplicated', () => {
  const { git, calls } = fakeGit({ 'merge-base': 'abc123\n', diff: 'a.ts\0b.ts\0', 'ls-files': 'b.ts\0new.ts\0' });
  const changes = changedFiles(git, 'origin/main');
  assert.equal(changes.base, 'abc123');
  assert.deepEqual(changes.files, ['a.ts', 'b.ts', 'new.ts']);
  assert.deepEqual([...changes.alwaysJudged], ['b.ts', 'new.ts']);
  assert.deepEqual(calls, [
    ['config', '-z', '--list'],
    ['merge-base', 'origin/main', 'HEAD'],
    ['diff', '--name-only', '-z', '--diff-filter=d', 'abc123'],
    ['ls-files', '-z', '--others', '--exclude-standard'],
  ]);
});

test('tracked only: untracked files are not listed, nor asked for', () => {
  const { git, calls } = fakeGit({ 'merge-base': 'abc123\n', diff: 'a.ts\0', 'ls-files': 'new.ts\0' });
  const changes = changedFiles(git, 'origin/main', undefined, true);
  assert.deepEqual(changes.files, ['a.ts']);
  assert.deepEqual([...changes.alwaysJudged], []);
  assert.equal(calls.some((args) => args[0] === 'ls-files'), false);
});

test('a --base override is resolved to its merge-base with HEAD', () => {
  const { git, calls } = fakeGit({ 'merge-base': 'feed\n' });
  const changes = changedFiles(git, 'origin/main', 'some-ref');
  assert.equal(changes.base, 'feed');
  assert.deepEqual(changes.files, []);
  // A base not on origin is not checked for a mirror's refspec.
  assert.deepEqual(calls[0], ['merge-base', 'some-ref', 'HEAD']);
});

/** `git config -z --list` output: `key\nvalue\0` per entry. */
const configList = (...pairs: [string, string][]): string => pairs.map(([key, value]) => `${key}\n${value}\0`).join('');
const REFUSAL = (base: string, refspec: string): string =>
  `the base ${base} can be stale in a mirror clone: this one fetches origin with ${refspec}, which writes refs/heads/* directly, so no fetch moves refs/remotes/origin/*. Run \`git fetch origin main\`, then point the base at local main (--base main, or "upstream": "main" in agnipariksha.json); never repair it with \`git update-ref\``;

test('a mirror clone refuses an origin/ base before any diff (veda#356)', () => {
  for (const refspec of ['+refs/*:refs/*', '+refs/heads/*:refs/heads/*']) {
    const config = configList(['core.bare', 'false'], ['remote.origin.url', 'https://example.com/r.git'], ['remote.origin.fetch', refspec]);
    const { git, calls } = fakeGit({ config, 'merge-base': 'abc123\n' });
    assert.throws(() => changedFiles(git, 'origin/main'), { message: REFUSAL('origin/main', refspec) });
    assert.throws(() => changedFiles(git, 'main', 'origin/release'), { message: REFUSAL('origin/release', refspec) });
    assert.equal(calls.some((args) => args[0] === 'merge-base'), false, refspec);
    // A local base is what the refusal asks for: it runs.
    assert.equal(changedFiles(git, 'origin/main', 'main').base, 'abc123');
  }
});

test('an ordinary clone, or one with no origin, runs on an origin/ base', () => {
  const ordinary = configList(['remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*']);
  // A mirror refspec of another remote, or under another key, is not origin's.
  const others = configList(['remote.upstream.fetch', '+refs/*:refs/*'], ['x.remote.origin.fetch', '+refs/*:refs/*'], ['remote.origin.url', 'x:refs/heads/a']);
  for (const config of [ordinary, others, '']) {
    const { git } = fakeGit({ config, 'merge-base': 'abc123\n' });
    assert.equal(changedFiles(git, 'origin/main').base, 'abc123');
  }
});

test('the refusal names the refspec that writes refs/heads/*; one that also writes refs/remotes/origin/ keeps the base fresh', () => {
  const mirror = configList(['remote.origin.fetch', '+refs/tags/*:refs/tags/*'], ['remote.origin.fetch', '+refs/heads/main:refs/heads/main']);
  assert.equal(staleBase(fakeGit({ config: mirror }).git, 'origin/main'), REFUSAL('origin/main', '+refs/heads/main:refs/heads/main'));
  assert.equal(staleBase(fakeGit({ config: mirror }).git, 'upstream/main'), null);
  const both = configList(['remote.origin.fetch', '+refs/heads/main:refs/heads/main'], ['remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*']);
  assert.equal(staleBase(fakeGit({ config: both }).git, 'origin/main'), null);
});

const diff = (...body: string[]): string => ['diff --git a/x.ts b/x.ts', '--- a/x.ts', '+++ b/x.ts', ...body, ''].join('\n');

test('comment-only: line comments, block comments and blank lines', () => {
  assert.equal(commentOnly(diff('@@ -1 +1 @@', '-// old', '+// new', '+', '+  /* a', '+   * b', '+   */')), true);
  assert.equal(commentOnly(diff('@@ -3,0 +4 @@', '+   ', '\\ No newline at end of file')), true);
  // git names the enclosing function after a hunk header, so the header starts with @@ but need not end with it.
  assert.equal(commentOnly(diff('@@ -5 +5 @@ export function x() {', '-  // old', '+  // new')), true);
});

test('any code line judges the file', () => {
  assert.equal(commentOnly(diff('@@ -1 +1 @@', '-// old', '+const a = 1; // new')), false);
  assert.equal(commentOnly(diff('@@ -1 +1 @@', '-return x;')), false);
});

test('a removed line that reads like a header is still a line', () => {
  assert.equal(commentOnly(diff('@@ -1 +0,0 @@', '--- x')), false);
});

test('an empty diff is not comment-only', () => {
  assert.equal(commentOnly(''), false);
  assert.equal(commentOnly('diff --git a/x b/x\nold mode 100644\nnew mode 100755\n'), false);
});
