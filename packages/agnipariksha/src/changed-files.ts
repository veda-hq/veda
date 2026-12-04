/** Which files a push changed, and whether a file's change is comment-only. */

export type Git = (args: string[]) => string;

export interface Changes {
  base: string;
  /** Changed (deletions excluded) plus untracked, repo-relative. */
  files: string[];
  /** Files judged whatever their diff says: untracked ones. */
  alwaysJudged: Set<string>;
}

/** The paths of a `-z` git listing: NUL-separated, the empty one after the last NUL dropped. */
export const entries = (out: string): string[] => out.split('\0').filter((entry) => entry !== '');

/**
 * Why `base` may be stale, or null: it is on origin (`origin/<x>`) and a
 * `remote.origin.fetch` refspec writes `refs/heads/*` straight from the
 * fetch, as a mirror clone's does (`+refs/*:refs/*`,
 * `+refs/heads/*:refs/heads/*`), and none writes `refs/remotes/origin/`, so
 * no fetch moves `refs/remotes/origin/*`.
 */
export function staleBase(git: Git, base: string): string | null {
  if (!base.startsWith('origin/')) return null;
  const refspecs = entries(git(['config', '-z', '--list']))
    .filter((entry) => entry.startsWith('remote.origin.fetch\n'))
    .map((entry) => entry.slice('remote.origin.fetch\n'.length));
  const mirror = refspecs.find((refspec) => /:refs\/(?:\*|heads\/)/.test(refspec));
  // A refspec that also writes refs/remotes/origin/ keeps the base fresh.
  if (mirror === undefined || refspecs.some((refspec) => refspec.includes(':refs/remotes/origin/'))) return null;
  return `the base ${base} can be stale in a mirror clone: this one fetches origin with ${mirror}, which writes refs/heads/* directly, so no fetch moves refs/remotes/origin/*. Run \`git fetch origin main\`, then point the base at local main (--base main, or "upstream": "main" in agnipariksha.json); never repair it with \`git update-ref\``;
}

/**
 * Merge-base of HEAD with `base` (default `upstream`) → working tree, plus
 * untracked files unless `trackedOnly` (a push carries no untracked file).
 * Throws on a base a mirror clone keeps stale ({@link staleBase}).
 */
export function changedFiles(git: Git, upstream: string, base?: string, trackedOnly = false): Changes {
  const stale = staleBase(git, base ?? upstream);
  if (stale !== null) throw new Error(stale);
  // As today, a --base is resolved to its merge-base, so a moving ref brings in only this branch.
  const from = git(['merge-base', base ?? upstream, 'HEAD']).trim();
  const tracked = entries(git(['diff', '--name-only', '-z', '--diff-filter=d', from]));
  const untracked = trackedOnly ? [] : entries(git(['ls-files', '-z', '--others', '--exclude-standard']));
  return { base: from, files: [...new Set([...tracked, ...untracked])], alwaysJudged: new Set(untracked) };
}

/** Blank, `//`, or a block-comment line (`/*`, `*`, `*\/` first after whitespace). */
const COMMENT_OR_BLANK = /^\s*(?:\/\/|\/\*|\*|$)/;

/**
 * Whether a `git diff -U0` touches only comments and blank lines. Lines before
 * the first hunk are headers; an empty diff is not comment-only (judge it).
 */
export function commentOnly(diff: string): boolean {
  const lines = diff.split('\n');
  const firstHunk = lines.findIndex((line) => line.startsWith('@@'));
  if (firstHunk === -1) return false;
  return lines
    .slice(firstHunk)
    .filter((line) => line.startsWith('+') || line.startsWith('-'))
    .every((line) => COMMENT_OR_BLANK.test(line.slice(1)));
}
