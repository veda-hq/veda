/** The reuse file's key: which files can change a lane's results. */
import { createHash } from 'node:crypto';
import { basename, dirname } from 'node:path/posix';

import { LOCKFILE, lockedFor } from './lockfile.ts';
import { sharedFiles } from './shared-imports.ts';

/** The repo facts the key reads beyond the workspace itself. */
export interface KeyPolicy {
  /** Always in the key (lockfile, Stryker's package.json). */
  always: readonly string[];
  /** Directory of the gate's Stryker plugins; its `.mjs` files are in the key. */
  pluginDir: string;
  /** Packages whose non-test files are always in the key (test helpers). */
  helperPackages: readonly string[];
  /** The package other workspaces' tests run unmutated: of it, a lane's key holds what the lane imports. */
  sharedWorkspace: string;
}

export interface KeyInputs {
  /** Repo-relative, sorted. */
  paths: string[];
  /** Why the key holds every file of the shared package, when the lane's imports of it could not be followed. */
  whole: string | undefined;
}

const TEST_FILE = /\.(test|spec)\.[cm]?[jt]sx?$/;
const HELPER_FOLDER = /(^|\/)(test|tests|__mocks__|__tests__|test-utils|testing|fixtures?|setup)\//;
/** `setup.ts`, `vitest.setup.ts`, `jestSetup.ts`, `setup-after-env.ts`: never a script or a picture with the word in its name. */
const SETUP_FILE = /(^|\/)(([\w.-]*\.)?setup|[\w.-]*(test|jest|global)-?setup|setup[\w-]*(tests?|jest|env))\.[cm]?[jt]sx?$/i;
const COMPILER_CONFIG = /^tsconfig[\w.-]*\.json$/;
const TEST_CONFIG = /^(vite|vitest)[\w.-]*\.[cm]?[jt]s$/;

/** The repo-relative files the key reads, chosen from the files git sees. */
export function keyInputPaths(
  workspace: string,
  configFile: string,
  tracked: readonly string[],
  policy: KeyPolicy,
  readFile: (repoRelative: string) => string | undefined,
): KeyInputs {
  const { sharedWorkspace: shared } = policy;
  const isHelper = (path: string): boolean => !TEST_FILE.test(path) && policy.helperPackages.some((dir) => path.startsWith(dir));
  /** Every path of the workspace starts so: any path does for a lane of the root. */
  const inside = workspace === '' ? '' : `${workspace}/`;
  const inWorkspace = (path: string): boolean => path.startsWith(inside);
  /** For the shared package's own lane its files are the workspace's, as any lane's. A repository can have no such package. */
  const imported = workspace === shared || !tracked.some((path) => path.startsWith(`${shared}/`)) ? undefined : sharedFiles(shared, tracked.filter((path) => inWorkspace(path) || isHelper(path)), tracked, readFile);
  const chosen = new Set<string>([...policy.always, `${inside}${configFile}`]);
  for (const path of tracked) {
    if (path.startsWith(policy.pluginDir) && path.endsWith('.mjs')) {
      chosen.add(path);
      continue;
    }
    if (TEST_FILE.test(path)) continue;
    if (isHelper(path)) {
      chosen.add(path);
      continue;
    }
    if (imported !== undefined && path.startsWith(`${shared}/`)) {
      const inner = path.slice(shared.length + 1);
      // The package's manifest and compiler settings decide which file an import gets, and what it is built to.
      if (imported.whole !== undefined || imported.files.has(path) || inner === 'package.json' || COMPILER_CONFIG.test(inner)) chosen.add(path);
      continue;
    }
    if (!inWorkspace(path)) continue;
    const inner = path.slice(inside.length);
    if (COMPILER_CONFIG.test(inner) || TEST_CONFIG.test(inner) || HELPER_FOLDER.test(inner) || SETUP_FILE.test(inner)) chosen.add(path);
  }
  return { paths: [...chosen].sort(), whole: imported?.whole };
}

/**
 * `text` of `path` as far as it can change the lane's results: of pnpm's
 * lockfile, what the lane's workspace, the helper packages, the shared one and
 * the root install (a file finds the root's packages too). Every other file,
 * and a lockfile that cannot be read so, counts whole.
 */
export function readByLane(workspace: string, path: string, text: string | undefined, tracked: readonly string[], policy: KeyPolicy): string | undefined {
  if (path !== LOCKFILE || text === undefined) return text;
  const folders = tracked.filter((one) => basename(one) === 'package.json').map(dirname);
  const helpers = folders.filter((folder) => policy.helperPackages.some((dir) => `${dir}/`.startsWith(`${folder}/`)));
  return lockedFor(text, ['.', workspace || '.', policy.sharedWorkspace, ...helpers]) ?? text;
}

/** The key, or null when an input cannot be read. */
export function incrementalKey(
  paths: readonly string[],
  readFile: (repoRelative: string) => string | undefined,
): string | null {
  const hash = createHash('sha256');
  for (const path of paths) {
    const text = readFile(path);
    if (text === undefined) return null;
    hash.update(`${path}\0${createHash('sha256').update(text).digest('hex')}\n`);
  }
  return hash.digest('hex').slice(0, 16);
}
