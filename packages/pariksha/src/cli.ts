#!/usr/bin/env node
// pariksha: repository checks. One subcommand per check.
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { checkAbsolutePaths, DEFAULT_GUIDANCE as ABSOLUTE_PATHS_GUIDANCE } from './absolute-paths.ts';
import { checkGates, DEFAULT_GATE_CONFIG, parseGateConfig as parseAggregateConfig } from './aggregate-gate-needs.ts';
import { parseDocConfig, readDoc, selectDocs } from './doc-files.ts';
import { DEFAULT_MASKED_CONFIG, findMaskedExits, formatMasked, parseMaskedConfig, readerFor as maskedReaderFor, shellFiles } from './masked-exit-codes.ts';
import { checkNonSyncedResources, DEFAULT_GUIDANCE as NON_SYNCED_GUIDANCE } from './non-synced-resources.ts';
import { ALL_CHECKS as SHELL_CHECKS, type CheckName as ShellCheckName, parseGatesConfig, runShellGates, shellcheckRunner, type Mode as ShellMode, type ShellcheckRunner } from './shell-gates.ts';
import { checkPnpmSettings, DEFAULT_PNPM_CONFIG, formatParity, parsePnpmConfig } from './pnpm-settings.ts';
import { adrDirOf, committedAdrs, DEFAULTS, findUncited, formatClaims, listAdrs, readOrUndefined, stagedSource, treeSource, type Options } from './authority-citations.ts';
import { findDenied, hash, isText, parseDenyList, type TrackedFile } from './boundary.ts';
import { DEFAULT_CONFIG, entries, findGaps, formatGaps, listedPaths, parseConfig, treePaths, type Config } from './coverage-by-type.ts';
import { checkBuild, checkPackage, checkVitest, formatViolations, loaderFailure, loadVitestExclude, missingConfigs, ownedBy, parseConfig as parseExemptions } from './coverage-exemptions.ts';
import { checkBudgets } from './doc-budgets.ts';
import { lycheeRunner, type LinkRunner } from './doc-links.ts';
import { parseConfig as parseDocReferencesConfig, type Config as DocReferencesConfig } from './doc-references-config.ts';
import { formatReport as formatDocReferences, runGate, type GateMode, type GateReport } from './doc-references-gate.ts';
import { CHECK_IDS, type CheckId } from './doc-references.ts';
import { diskReads, formatReads, listFiles, needsTypescript, parseConfig as parseGateConfig, readerFor, readGate, type Reads } from './env-gate-switches.ts';
import { loadTypescript, typescriptLoaders, type Ts } from './typescript.ts';
import { checkExportDeletions, formatReport } from './export-deletions.ts';
import { findMissing, formatFindings, parseRequirements } from './required-settings.ts';
import { BASE_CANDIDATES, gitAt, gitAtTop, must, PLAIN_DIFF, resolveBase, topOf, trackedUnder } from './git.ts';
import { discover as discoverCodecs, fileOf as codecFileOf, findings as codecFindings, formatFindings as formatCodecFindings, parseBaseline as parseCodecBaseline, parseConfig as parseCodecConfig, type Config as CodecConfig, type Discovery, type Format } from './codec-registry.ts';
import { discoverGroup, findings as faultFindings, formatFindings as formatFaultFindings, parseBaseline as parseFaultBaseline, parseConfig as parseFaultConfig, type Config as FaultConfig } from './fault-injection-registry.ts';
import { emptyRoots, growthSince, isRepoPath, readBaseline, wholeId, type Baseline } from './registry-ratchet.ts';
import { checkRegressionControls, formatControls, headTracks, indexReader, parseRegistry, worktreeReader, type Reader } from './regression-controls.ts';
import { checkClaims, formatOutcome, loadEslint, parseConfig as parseClaimsConfig, type LinterClass } from './enforcement-claims.ts';
import { parseConfig as parseDuplicateConfig, runDuplicateTests } from './duplicate-tests.ts';
import { DEFAULT_RUNS, npxVitest, parseConfig as parseFlakyConfig, parseRuns, runFlakyTests, type VitestRunner } from './flaky-tests.ts';
import { inheritRunner, runPythonFloor, type Options as PythonFloorOptions, type PythonRunner } from './python-floor.ts';
import { checkSchemaRoots, jsonFiles, readDocuments } from './schema-roots.ts';
import { diskRepo, parseConfig as parseRepoRulesConfig, runRules, staleAllowances, type Config as RepoRulesConfig, type Rule as RepoRule, type Side } from './repo-rules.ts';
import { WORKFLOW_RULES } from './repo-rules-workflows.ts';
import { FILE_RULES } from './repo-rules-files.ts';
import { CONFIG_RULES } from './repo-rules-configs.ts';
import { turboInputsCoverReads } from './repo-rules-turbo.ts';
import { CONFIG_FILE, entryObject, entryText, loadProjectConfig, type Entry } from './project-config.ts';
import { selectedList, selectionOf, settingsInputs } from './selection.ts';
import { DEFAULT_CONFIG as DEFAULT_ESLINT_TARGETS, parseConfig as parseEslintTargetsConfig, rangeTargets } from './eslint-targets.ts';
import { DEFAULT_CONFIG as DEFAULT_ESLINT_BY_WORKSPACE, inheritEslint, lintByWorkspace, parseConfig as parseEslintByWorkspaceConfig, type EslintRunner } from './eslint-by-workspace.ts';
import { parseLicenseConfig, pnpmLicenses, runLicenseCheck, type LicensesRunner, type Options as LicenseOptions } from './license-check.ts';
import { BASELINE_PATH as CODEQL_BASELINE, runCodeqlBaseline } from './codeql-baseline.ts';
import { type Commitlint, DEFAULT_PR_TITLE_CONFIG, loadCommitlint, parsePrTitleConfig, runPrTitle } from './pr-title.ts';
import { type BpIo, bpRules as runBpRules, DISK as BP_DISK } from './bp-rules.ts';
import { defaultDeps as provenanceDeps, ownProvenance as runOwnProvenance, type OwnProvenanceDeps } from './own-provenance.ts';

export interface Io {
  readonly out: (line: string) => void;
  readonly err: (line: string) => void;
  /** Standard input, read whole; only `--files-from -` reads it. */
  readonly stdin?: () => string;
  /** How a check that needs TypeScript gets it; the product's own install by default. */
  readonly typescript?: () => Ts | string;
  /** How env-gate-switches reads the repository at a root; git and the disk by default. */
  readonly gateReads?: (root: string) => Reads;
  /** How doc-references checks links; lychee on PATH by default. */
  readonly links?: LinkRunner;
  /** How enforcement-claims gets ESLint's class; the `eslint` peer beside pariksha by default. */
  readonly eslint?: () => Promise<LinterClass | string>;
  /** The time pnpm-settings holds an expiry to; the clock by default. */
  readonly now?: () => number;
  /** How shell-gates runs ShellCheck; `shellcheck` on PATH by default. */
  readonly shellcheck?: ShellcheckRunner;
  /** How flaky-tests runs Vitest; `npx vitest` by default. */
  readonly vitest?: VitestRunner;
  /** How python-floor runs the named interpreter; a child sharing this process's stdio by default. */
  readonly python?: PythonRunner;
  /** How eslint-by-workspace runs each group's ESLint; on this process's own streams by default. */
  readonly eslintRunner?: EslintRunner;
  /** How license-check gets `pnpm licenses list --json` text; pnpm on PATH, run at the root, by default. */
  readonly licenses?: LicensesRunner;
  /** The directory `.pariksha.json` is found from; the process's own by default. */
  readonly cwd?: () => string;
  /** How pr-title gets commitlint and the config at a root; the peers beside pariksha by default. */
  readonly commitlint?: (root: string) => Promise<Commitlint | string>;
  /** How own-provenance reads files, loads Sigstore and asks the registry; the disk, the peers and npm's registry by default. */
  readonly provenance?: Partial<Pick<OwnProvenanceDeps, 'readFile' | 'loadSigstore' | 'fetchJson'>>;
  /** How bp-rules reads the corpus and the clock; the disk and the clock by default. */
  readonly bp?: Partial<Pick<BpIo, 'reader' | 'exists' | 'now'>>;
  /**
   * Text written as it is, no line ending added: bp-rules' output, which
   * `--regenerate-index > index.md` must give back byte for byte. Without
   * it, the text goes to `out` and `err` a line at a time.
   */
  readonly write?: (stream: 'out' | 'err', text: string) => void;
}

/**
 * What `.pariksha.json` gave a run's flags, kept beside them since no user
 * can type it: the config file, when the settings came from it at all, and
 * an inline entry's settings text.
 */
const projectFile = new WeakMap<Map<string, string>, string>();
const inlineText = new WeakMap<Map<string, string>, string>();

/**
 * No paths, and no arguments: one list for both, so a mutant that fills it
 * shows as ESLint arguments nobody passed.
 */
const NONE: readonly string[] = [];

/** The folder `--root` names, the working directory without one. */
const rootOf = (f: Map<string, string>): string => resolve(f.get('--root') ?? process.cwd());

/** The text of the settings `--config` names, or the inline entry's. */
const configText = (f: Map<string, string>, root: string): string => inlineText.get(f) ?? readFileSync(resolve(root, f.get('--config') as string)).toString();

/**
 * What `body` returns; when it throws, undefined, with the reason on stderr
 * after `prefix`: nothing was checked, and the caller exits 2, never 0.
 */
const unchecked = <T>(prefix: string, io: Io, body: () => T): T | undefined => {
  try {
    return body();
  } catch (e) {
    io.err(`${prefix} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return undefined;
  }
};

/** `path` with its folders' links resolved, as git names the top level; itself when it does not exist. */
const real = (path: string): string => {
  try {
    return realpathSync(path);
  } catch {
    // fail-open: a settings file that does not exist is compared by the path given; the check reads it later and fails there.
    return path;
  }
};

/**
 * The list a check that judges files reads: the files `--staged`, `--base` or
 * `--all` select in the repository holding `root`, the `--files-from` list,
 * or undefined for the check's own default. A selection that changes the
 * check's settings lists every tracked file, unless `widen` is false.
 */
const listOf = (f: Map<string, string>, io: Io, root: string, widen = true): string | undefined => {
  const selection = selectionOf(f);
  if (selection !== undefined && 'error' in selection) throw new Error(selection.error);
  if (selection === undefined) {
    const from = f.get('--files-from');
    return from === undefined ? undefined : listFrom(from, io);
  }
  const top = topOf(root);
  if (top === undefined) throw new Error(`${root} is not in a git repository, so --staged, --base and --all have nothing to list`);
  // The file the settings are read from: an inline entry's is the config
  // file itself, any other the file named. So an edit to one check's entry
  // in `.pariksha.json` widens no other check's run.
  const configPath = f.get('--config');
  const settings = !widen ? undefined : inlineText.has(f) ? projectFile.get(f) : configPath === undefined ? undefined : resolve(root, configPath);
  // An untracked settings file has package.json stand in for it.
  const git = gitAt(top);
  const inputs = [settings].filter((s) => s !== undefined).flatMap((s) => settingsInputs(git, top, real(s)));
  // Relative to the root, as a caller's list names them: a check's `include`
  // is matched against the path as listed, so `^docs/` must see `docs/a.md`.
  const base = real(root);
  return entries(selectedList(git, top, selection, inputs))
    .map((path) => relative(base, path))
    .join('\0');
};

export const DENY_FILE = '.veda/deny.sha256';

const USAGE = [
  'usage: pariksha authority-citations [--mode staged|tree] [--authority <a,b>] [--issue-prefix <A,B>] [--adr-dir <dir>] [--root <dir>]',
  '       pariksha absolute-paths [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--root <dir>]',
  '       pariksha aggregate-gate-needs [--config <file>] [--root <dir>]',
  '       pariksha boundary [--root <dir>] [--deny <file>]',
  '       pariksha bp-rules (--inventory | --gaps | --due [--within <0..3650>] [--today <YYYY-MM-DD>] | --next-id <PREFIX> | --corpus-fingerprint | --check-wiring [--ids <a,b>] | --regenerate-index | --check-index) [--config <file>] [--root <dir>]',
  '       pariksha codec-registry --config <file> [--base <ref> | --no-base] [--root <dir>]',
  '       pariksha codeql-baseline (--check <results.sarif> | --write <results.sarif>) [--baseline <file>] [--root <dir>]',
  '       pariksha coverage-by-type [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--root <dir>]',
  '       pariksha coverage-exemptions --config <file> [--package <dir>] [--root <dir>]',
  '       pariksha doc-budgets --table <file> [--section <name>] [--root <dir>]',
  '       pariksha doc-references --config <file> (--staged | --base <ref> [--head <ref>] | --all [--update-baseline | --write-baseline]) [--checks <ids>] [--root <dir>]',
  '       pariksha duplicate-tests [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--root <dir>]',
  '       pariksha enforcement-claims --config <file> [--root <dir>]',
  '       pariksha env-gate-switches --config <file> [--mode staged|tree] [--root <dir>]',
  '       pariksha eslint-by-workspace [--config <file>] [--files-from <file>|-] [--root <dir>] [<file>...] [-- <eslint args>...]',
  '       pariksha eslint-targets --range <git range> [--config <file>] [--root <dir>]',
  '       pariksha export-deletions [--base <ref>] [--root <dir>]',
  '       pariksha fault-injection-registry --config <file> [--base <ref> | --no-base] [--root <dir>]',
  '       pariksha flaky-tests [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--runs <n>] [--root <dir>]',
  '       pariksha license-check --config <file> [--report <file.json>] [--root <dir>]',
  '       pariksha masked-exit-codes [--config <file>] [--staged] [--root <dir>]',
  '       pariksha non-synced-resources [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--root <dir>]',
  '       pariksha own-provenance --config <file> [--root <dir>]',
  '       pariksha pnpm-settings [--config <file>] [--root <dir>]',
  '       PR_TITLE=<title> [PR_NUMBER=<n>] [HEAD_REF=<branch>] pariksha pr-title [--config <file>] [--root <dir>]',
  '       pariksha python-floor --python <interpreter> --floor-file <path> [--exclude <regex>] [--selector <path>] [--root <dir>]',
  '       pariksha regression-controls --config <file> [--staged] [--root <dir>]',
  '       pariksha repo-rules [--config <file>] [--staged | --base <ref> [--head <ref>] | --all | --files-from <file>|-] [--root <dir>]',
  '       pariksha required-settings --require <file> [--settings <file>] [--root <dir>]',
  '       pariksha schema-roots [--files-from <file>|-] [--root <dir>] [<file>...]',
  '       pariksha shell-gates [--config <file>] [--staged | --all | --base <ref> | --files-from <file>|-] [--only <checks>] [--root <dir>]',
  '       pariksha hash <word>',
  '       pariksha --version',
].join('\n');

export const ownVersion = (): string => {
  const pkg = join(import.meta.dirname, '..', 'package.json');
  return (JSON.parse(readFileSync(pkg, 'utf8')) as { version: string }).version;
};

/** The files git tracks under root, text ones only. */
export const trackedFiles = (root: string): TrackedFile[] => {
  const names = must(gitAt(root), ['ls-files', '-z']).split('\0').filter(Boolean);
  const files: TrackedFile[] = [];
  for (const path of names) {
    const full = join(root, path);
    if (!existsSync(full)) continue; // deleted in the working tree, not yet committed
    const bytes = readFileSync(full);
    if (isText(bytes)) files.push({ path, text: bytes.toString('utf8') });
  }
  return files;
};

/**
 * `--name value` pairs, each name allowed once and from `allowed`, and bare
 * `switches` (`--no-base`), each once, held as ''; undefined on anything else.
 * An empty value is refused: `--base ""` names no ref.
 */
export const flags = (rest: readonly string[], allowed: readonly string[], switches?: readonly string[]): Map<string, string> | undefined => {
  const out = new Map<string, string>();
  for (let i = 0; i < rest.length; i += 1) {
    const name = rest[i] as string;
    if (out.has(name)) return undefined;
    if (switches?.includes(name)) {
      out.set(name, '');
      continue;
    }
    const value = rest[i + 1];
    if (!allowed.includes(name) || !value) return undefined;
    out.set(name, value);
    i += 1;
  }
  return out;
};

type Doc = { readonly file: string; readonly text: () => string };

/**
 * absolute-paths and non-synced-resources: the documents `--files-from`
 * lists (a file, or `-` for stdin), or every tracked one, each path read
 * from `--root`; the report goes to stdout, as the shell checks printed it.
 */
const docCheck =
  (name: string, defaultGuidance: readonly string[], check: (docs: readonly Doc[], base: string, guidance: ReturnType<typeof parseDocConfig>) => { ok: boolean; out: string[] }) =>
  (f: Map<string, string>, io: Io): number => {
    const P = `pariksha ${name}:`;
    const base = rootOf(f);
    try {
      const configPath = f.get('--config');
      const config = parseDocConfig(configPath === undefined ? undefined : configText(f, base), defaultGuidance);
      const listed = listOf(f, io, base);
      const docs = selectDocs(base, listed, config.include).map((file) => ({ file, text: () => readDoc(base, file) }));
      const result = check(docs, base, config);
      result.out.forEach(io.out);
      return result.ok ? 0 : 1;
    } catch (e) {
      io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
      return 2;
    }
  };

const absolutePaths = docCheck('absolute-paths', ABSOLUTE_PATHS_GUIDANCE, (docs, _base, config) => checkAbsolutePaths(docs, config));

const nonSyncedResources = docCheck('non-synced-resources', NON_SYNCED_GUIDANCE, (docs, base, config) =>
  checkNonSyncedResources(
    docs,
    () => {
      const top = topOf(base);
      if (top === undefined) throw new Error(`${base} is not in a git repository`);
      return top;
    },
    config,
  ),
);

/** Standard input, or the file `from` names, read whole. */
const listFrom = (from: string, io: Io): string => (from === '-' ? (io.stdin ?? (() => readFileSync(0, 'utf8')))() : readFileSync(resolve(from), 'utf8'));

/**
 * masked-exit-codes: the shell files git tracks under `--root`, read from
 * the working tree, or the index with `--staged`. The report goes to stdout
 * when clean and stderr when not, as the original printed it.
 */
const maskedExitCodes = (f: Map<string, string>, io: Io): number => {
  const root = rootOf(f);
  try {
    const configPath = f.get('--config');
    const config = configPath === undefined ? DEFAULT_MASKED_CONFIG : parseMaskedConfig(configText(f, root));
    const files = shellFiles(root, config);
    // No files reads nothing, so finds nothing; formatMasked fails that run.
    const problems = findMaskedExits(root, files, maskedReaderFor(f.has('--staged')), config);
    const result = formatMasked(problems, files.length, config.id);
    result.out.forEach(io.out);
    result.err.forEach(io.err);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(`pariksha masked-exit-codes: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

/**
 * shell-gates: one of `--staged` (the default), `--all`, `--base <ref>` or
 * `--files-from <file>|-`; `--only` names the checks to run, and then
 * ShellCheck sits the run out, as the original did.
 */
const shellGates = (f: Map<string, string>, io: Io): number => {
  const P = '❌ Shell gates could not run:';
  const root = rootOf(f);
  const modes = ['--staged', '--all', '--base', '--files-from'].filter((name) => f.has(name));
  if (modes.length > 1) {
    io.err(`${P} choose one of --staged, --all, --base, --files-from (got ${modes.join(', ')})`);
    return 2;
  }
  let config: ReturnType<typeof parseGatesConfig>;
  let mode: ShellMode;
  try {
    const configPath = f.get('--config');
    config = parseGatesConfig(configPath === undefined ? '{}' : configText(f, root));
    const base = f.get('--base');
    const from = f.get('--files-from');
    if (from !== undefined) {
      const files = entries(listFrom(from, io));
      if (files.length === 0) throw new Error('the --files-from list names no file, and a check of nothing is no pass');
      mode = { kind: 'files', files };
    } else mode = base !== undefined ? { kind: 'base', base } : f.has('--all') ? { kind: 'all' } : { kind: 'staged' };
  } catch (e) {
    io.err(`${P} ${(e as Error).message}`);
    return 2;
  }
  const only = f.get('--only');
  let checks: ShellCheckName[] = SHELL_CHECKS.filter((name) => name !== 'preamble' || config.preamble !== undefined);
  if (only !== undefined) {
    const names = only.split(',').filter(Boolean);
    const unknown = names.filter((name) => !SHELL_CHECKS.some((check) => check === name));
    if (names.length === 0 || unknown.length > 0) {
      io.err(`${P} --only takes ${SHELL_CHECKS.join(',')}; got ${names.join(',') || 'nothing'}`);
      return 2;
    }
    checks = SHELL_CHECKS.filter((name) => names.includes(name));
  }
  return runShellGates({ root, mode, checks, only: only !== undefined }, config, { out: io.out, err: io.err, shellcheck: io.shellcheck ?? shellcheckRunner() });
};

const aggregateGateNeeds = (f: Map<string, string>, io: Io): number => {
  const root = rootOf(f);
  const configPath = f.get('--config');
  let config = DEFAULT_GATE_CONFIG;
  try {
    if (configPath !== undefined) config = parseAggregateConfig(configText(f, root));
  } catch (e) {
    io.err(`pariksha aggregate-gate-needs: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const result = checkGates(root, config);
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

const pnpmSettings = (f: Map<string, string>, io: Io): number => {
  const root = rootOf(f);
  const configPath = f.get('--config');
  try {
    const config = configPath === undefined ? DEFAULT_PNPM_CONFIG : parsePnpmConfig(configText(f, root));
    const result = formatParity(checkPnpmSettings(root, config, (io.now ?? Date.now)()), config.id);
    result.err.forEach(io.err);
    result.out.forEach(io.out);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(`pariksha pnpm-settings: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

const boundary = (f: Map<string, string>, io: Io): number => {
  const root = rootOf(f);
  const denyPath = resolve(root, f.get('--deny') ?? DENY_FILE);
  if (!existsSync(denyPath)) {
    io.err(`pariksha boundary: no deny list at ${denyPath}`);
    return 2;
  }
  let deny: Set<string>;
  try {
    deny = parseDenyList(readFileSync(denyPath, 'utf8'));
  } catch (e) {
    io.err(`pariksha boundary: ${denyPath}: ${(e as Error).message}`);
    return 2;
  }
  const files = trackedFiles(root);
  const hits = findDenied(files, deny);
  if (hits.length > 0) {
    for (const h of hits) {
      const at = h.line === 0 ? `${h.file} (its path)` : `${h.file}:${h.line}`;
      io.err(`pariksha boundary: ${at}: "${h.word}" is on the deny list`);
    }
    return 1;
  }
  io.out(`pariksha boundary: ${files.length} files, none names a denied word (${deny.size} on the list)`);
  return 0;
};

const fileSize = (path: string): number | undefined => {
  try {
    const s = statSync(path);
    if (s.isFile()) return s.size;
  } catch {
    // A path that cannot be read has no size, as a folder has none.
  }
  return undefined;
};

const docBudgets = (f: Map<string, string>, io: Io): number => {
  const table = f.get('--table');
  if (table === undefined) {
    io.err(USAGE);
    return 2;
  }
  const root = rootOf(f);
  const tablePath = resolve(root, table);
  if (fileSize(tablePath) === undefined) {
    io.err(`pariksha doc-budgets: no budget table at ${tablePath}`);
    return 2;
  }
  const outcome = checkBudgets(readFileSync(tablePath, 'utf8'), f.get('--section') ?? 'Budgets', relative(root, tablePath), (p) => fileSize(resolve(root, p)));
  outcome.out.forEach(io.out);
  outcome.err.forEach(io.err);
  return outcome.ok ? 0 : 1;
};

/** `--checks 01,DOC-DRIFT-04` as check ids, or every id that is not one. */
const checkList = (value: string): CheckId[] | { unknown: string } => {
  const ids = value.split(',').map((id) => (id.startsWith('DOC-DRIFT-') ? id : `DOC-DRIFT-${id}`));
  const unknown = ids.filter((id) => !(CHECK_IDS as readonly string[]).includes(id));
  if (unknown.length === 0) return ids as CheckId[];
  return { unknown: `${unknown.join(', ')} ${unknown.length === 1 ? 'is not one' : 'are not'} of` };
};

const docReferences = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha doc-references:';
  const configPath = f.get('--config');
  const base = f.get('--base');
  const all = f.has('--all');
  // The baseline switch given, by the name runGate takes: --update-baseline or --write-baseline.
  const baseline = (['update', 'write'] as const).find((kind) => f.has(`--${kind}-baseline`));
  const modes = [f.has('--staged'), all, base !== undefined].filter(Boolean).length;
  if (configPath === undefined || modes !== 1 || (f.has('--update-baseline') && f.has('--write-baseline')) || (baseline !== undefined && !all) || (f.has('--head') && base === undefined)) {
    io.err(USAGE);
    return 2;
  }
  const asked = f.get('--checks');
  const listed = asked === undefined ? undefined : checkList(asked);
  if (listed !== undefined && !Array.isArray(listed)) {
    io.err(`${P} --checks: ${listed.unknown} ${CHECK_IDS.join(', ')}`);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  const mode: GateMode = base !== undefined ? { kind: 'range', base, head: f.get('--head') ?? 'HEAD' } : all ? { kind: 'all' } : { kind: 'staged' };
  const checks: readonly CheckId[] = listed ?? [...CHECK_IDS];
  let config: DocReferencesConfig;
  let report: GateReport;
  try {
    config = parseDocReferencesConfig(configText(f, root));
    report = runGate({ root, config, mode, checks, baseline, links: io.links ?? lycheeRunner() });
  } catch (e) {
    io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const result = formatDocReferences(report, { config, mode, checks }, projectFile.has(f) ? undefined : configPath);
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

const enforcementClaims = async (f: Map<string, string>, io: Io): Promise<number> => {
  const configPath = f.get('--config');
  if (configPath === undefined) {
    io.err(USAGE);
    return 2;
  }
  const root = rootOf(f);
  let P = 'pariksha enforcement-claims:';
  try {
    const config = parseClaimsConfig(configText(f, root));
    if (config.id !== undefined) P = `pariksha enforcement-claims (${config.id}):`;
    const ESLint = await (io.eslint ?? loadEslint)();
    if (typeof ESLint === 'string') {
      io.err(`${P} ${ESLint}`);
      return 2;
    }
    const result = formatOutcome(P, await checkClaims(root, config, ESLint));
    result.out.forEach(io.out);
    result.err.forEach(io.err);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

const exportDeletions = (f: Map<string, string>, io: Io): number => {
  const dir = rootOf(f);
  const git = gitAtTop(dir);
  if (git === undefined) {
    io.err(`pariksha export-deletions: ${dir} is not in a git repository`);
    return 2;
  }
  const asked = f.get('--base');
  const base = asked === undefined ? resolveBase(git) : resolveBase(git, [asked]);
  if (base === undefined) {
    // A shallow single-branch checkout lands here; passing it would pass unread work.
    io.err(
      asked === undefined
        ? `pariksha export-deletions: none of ${BASE_CANDIDATES.join(', ')} names a commit; fetch one or pass --base`
        : `pariksha export-deletions: --base ${asked} names no commit`,
    );
    return 2;
  }
  let report: ReturnType<typeof checkExportDeletions>;
  try {
    report = checkExportDeletions(git, base);
  } catch (e) {
    io.err(`pariksha export-deletions: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const result = formatReport(report);
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

/** A comma-separated flag value as a list; empty entries dropped. */
const list = (value: string | undefined): string[] => (value ?? '').split(',').map((s) => s.trim()).filter(Boolean);

const authorityCitations = (f: Map<string, string>, io: Io, env: NodeJS.ProcessEnv): number => {
  const mode = f.get('--mode') ?? 'staged';
  if (mode !== 'staged' && mode !== 'tree') {
    io.err(USAGE);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`pariksha authority-citations: ${dir} is not in a git repository`);
    return 2;
  }
  const git = gitAt(root);
  const opts: Options = {
    authorities: list(f.get('--authority')),
    issuePrefixes: list(f.get('--issue-prefix')),
    adrDir: adrDirOf(f.get('--adr-dir') ?? DEFAULTS.adrDir),
  };
  let result: ReturnType<typeof formatClaims>;
  try {
    const tree = mode === 'tree';
    const source = tree ? treeSource(git, root, readOrUndefined) : stagedSource(git, env, readOrUndefined);
    // Staged mode counts only ADRs HEAD already holds: one the commit adds is no citation.
    const adrs = tree ? listAdrs(root, opts.adrDir) : committedAdrs(git, root, opts.adrDir);
    result = formatClaims(findUncited(source, opts, git, adrs), opts);
  } catch (e) {
    io.err(`pariksha authority-citations: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

const coverageByType = (f: Map<string, string>, io: Io): number => {
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`pariksha coverage-by-type: ${dir} is not in a git repository`);
    return 2;
  }
  const ts = (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))();
  if (typeof ts === 'string') {
    io.err(`pariksha coverage-by-type: ${ts}`);
    return 2;
  }
  try {
    const configPath = f.get('--config');
    const config: Config = configPath === undefined ? DEFAULT_CONFIG : parseConfig(configText(f, root));
    const listed = listOf(f, io, root);
    const paths = listed === undefined ? treePaths(root, must(gitAt(root), ['ls-files', '-z'])) : listedPaths(root, listed);
    const findings = findGaps(ts, config, root, paths);
    if ((listed === undefined || f.has('--all')) && findings.judged === 0) {
      // The whole tree in no category is a config that checks nothing.
      io.err(`pariksha coverage-by-type: none of ${findings.listed} tracked file(s) is in a category; nothing was checked, so this is not a pass`);
      return 2;
    }
    const result = formatGaps(config, findings);
    result.out.forEach(io.out);
    result.err.forEach(io.err);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(`pariksha coverage-by-type: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

const coverageExemptions = (f: Map<string, string>, io: Io): number => {
  const configPath = f.get('--config');
  if (configPath === undefined) {
    io.err(USAGE);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`pariksha coverage-exemptions: ${dir} is not in a git repository`);
    return 2;
  }
  try {
    const config = parseExemptions(configText(f, root));
    const pkg = f.get('--package');
    const refused = pkg === undefined ? undefined : checkPackage(root, pkg);
    if (refused !== undefined) {
      io.err(`pariksha coverage-exemptions: --package ${refused}`);
      return 2;
    }
    const vitest = ownedBy(config.vitest.configs, pkg);
    const build = ownedBy(config.build.configs, pkg);
    const missing = missingConfigs(root, [...vitest, ...build]);
    if (missing.length > 0) {
      io.err(`pariksha coverage-exemptions: ${missing.join(', ')} named in ${configPath} but not a file; nothing was checked, so this is not a pass`);
      return 2;
    }
    const noLoader = vitest.length > 0 ? loaderFailure(root, config.loader) : undefined;
    if (noLoader !== undefined) {
      io.err(`pariksha coverage-exemptions: ${noLoader}; nothing was checked, so this is not a pass`);
      return 2;
    }
    let violations = checkVitest(config, vitest, (c) => loadVitestExclude(root, c, config.loader));
    if (build.length > 0) {
      const ts = (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))();
      if (typeof ts === 'string') {
        io.err(`pariksha coverage-exemptions: ${ts}`);
        return 2;
      }
      violations = [...violations, ...checkBuild(ts, config, root, build)];
    }
    const result = formatViolations(violations, vitest.length, build.length, pkg);
    result.out.forEach(io.out);
    result.err.forEach(io.err);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(`pariksha coverage-exemptions: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

const envGateSwitches = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha env-gate-switches:';
  // One name for the working tree, the default and what staged mode also lists.
  const TREE = 'tree';
  const configPath = f.get('--config');
  const mode = f.get('--mode') ?? TREE;
  if (configPath === undefined || (mode !== 'staged' && mode !== TREE)) {
    io.err(USAGE);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  let reader: ReturnType<typeof readerFor>;
  let words: readonly string[];
  try {
    const config = parseGateConfig(configText(f, root));
    reader = readerFor(config);
    words = config.words;
  } catch (e) {
    io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const reads = (io.gateReads ?? diskReads)(root);
  let result: ReturnType<typeof formatReads>;
  try {
    const listed = listFiles(reads, mode).filter((l) => reader.isGateCode(l.file));
    // A tree with no gate code is a config whose gatePaths match nothing (a
    // typo): staged mode would pass every commit under it, so both refuse.
    if (!(mode === TREE ? listed.length > 0 : listFiles(reads, TREE).some((l) => reader.isGateCode(l.file)))) {
      io.err(`${P} no tracked file is gate code under the config's gatePaths; nothing was checked, so this is not a pass`);
      return 2;
    }
    const sources = listed.flatMap((entry) => {
      const text = readGate(reads, mode, entry);
      return text === undefined ? [] : [{ file: entry.file, text }];
    });
    if (mode === TREE && sources.length === 0) {
      // Staged mode reads the index, which holds every file it lists.
      io.err(`${P} every tracked gate file (${listed.length}) is gone from the working tree; nothing was checked, so this is not a pass`);
      return 2;
    }
    const ts = sources.some((s) => needsTypescript(s.file)) ? (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))() : undefined;
    if (typeof ts === 'string') {
      io.err(`${P} ${ts}`);
      return 2;
    }
    result = formatReads(
      sources.flatMap((s) => reader.findSwitchReads(s.file, s.text, ts)),
      words,
      sources.length,
      configPath,
    );
  } catch (e) {
    // An unread gate, or one the reader failed on, is unchecked, never clean.
    io.err(`${P} could not read gate code, so it is unchecked: ${(e as Error).message}`);
    return 2;
  }
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

/** What a registry ratchet plugs into the shared run: its config, discovery, findings and verdict. */
interface Ratchet<C extends { readonly baseline: string; readonly skipped: readonly string[] }> {
  readonly name: string;
  readonly parse: (source: string) => C;
  /** The baseline a text holds; `atBase` reads the merge base's copy against today's lists. */
  readonly parseBaseline: (source: string, where: string, config: C, atBase: boolean) => Baseline;
  /** The roots discovery reads, all of them. */
  readonly roots: (config: C) => readonly string[];
  /** What discovery finds among the tracked files under the roots, as baseline-shaped lists. */
  readonly discover: (root: string, files: readonly string[], config: C, ts: () => Ts) => Baseline;
  /** What one discovered list is, for a vacuity message: its noun and the roots it was read under. */
  readonly kind: (list: string, config: C) => { readonly noun: string; readonly roots: readonly string[] };
  /** The file an id names, for rename detection: the whole id, or its path before a suffix. */
  readonly fileOf: (id: string) => string;
  readonly findings: (root: string, config: C, found: Baseline, baseline: Baseline, grown: readonly string[], ts: () => Ts) => string[];
  readonly format: (list: readonly string[], found: Baseline, baseline: Baseline, notChecked: readonly string[], compared: boolean) => { ok: boolean; out: string[]; err: string[] };
}

/** Thrown when TypeScript cannot be loaded; carries the loader's message. */
class NoTypescript extends Error {}

const runRatchet = <C extends { readonly baseline: string; readonly skipped: readonly string[] }>(spec: Ratchet<C>, f: Map<string, string>, io: Io): number => {
  const P = `pariksha ${spec.name}:`;
  const configPath = f.get('--config');
  const noBase = f.has('--no-base');
  if (configPath === undefined || (noBase && f.has('--base'))) {
    io.err(USAGE);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  const git = gitAt(root);
  try {
    const config = spec.parse(configText(f, root));
    const baseline = readBaseline(root, config.baseline, (source, where) => spec.parseBaseline(source, where, config, false));
    const roots = spec.roots(config);
    const files = trackedUnder(git, root, roots);
    const empty = emptyRoots(files, roots);
    if (empty.length > 0) throw new Error(`no tracked file lies under ${empty.join(', ')}, so discovery there would read nothing`);
    const ts = (): Ts => {
      const loaded = (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))();
      if (typeof loaded === 'string') throw new NoTypescript(loaded);
      return loaded;
    };
    const found = spec.discover(root, files, config, ts);
    // Each kind discovery reads must find something: one finding nothing is a
    // config (or a discovery) that checks nothing of that kind, never a pass.
    const none = Object.entries(found).find(([, ids]) => ids.length === 0)?.[0];
    if (none !== undefined) {
      const { noun, roots: under } = spec.kind(none, config);
      throw new Error(`discovery finds no ${noun} under ${under.join(', ')}, so nothing of that kind would be checked`);
    }
    let grown: string[] = [];
    if (!noBase) {
      const asked = f.get('--base');
      const base = asked === undefined ? resolveBase(git) : resolveBase(git, [asked]);
      if (base === undefined) {
        throw new Error(asked === undefined ? `none of ${BASE_CANDIDATES.join(', ')} names a commit, so the baseline cannot be held to its merge base; fetch one, pass --base, or pass --no-base` : `--base ${asked} names no commit`);
      }
      grown = growthSince(git, base, config.baseline, baseline, (source, where) => spec.parseBaseline(source, where, config, true), spec.fileOf);
    }
    const notChecked = [...config.skipped, ...(noBase ? ['baseline growth (--no-base)'] : [])];
    const result = spec.format(spec.findings(root, config, found, baseline, grown, ts), found, baseline, notChecked, !noBase);
    result.out.forEach(io.out);
    result.err.forEach(io.err);
    return result.ok ? 0 : 1;
  } catch (e) {
    io.err(e instanceof NoTypescript ? `${P} ${e.message}` : `${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
};

const CODEC_REGISTRY: Ratchet<CodecConfig> = {
  name: 'codec-registry',
  parse: parseCodecConfig,
  parseBaseline: (source, where, _config, atBase) => parseCodecBaseline(source, where, atBase),
  roots: (config) => config.roots,
  discover: (root, files, config, ts) => discoverCodecs(ts(), root, files, new Set(Object.keys(config.oracles) as Format[])),
  kind: (list, config) => ({ noun: list === 'handParsers' ? 'hand parser' : 'producer/consumer pair', roots: config.roots }),
  fileOf: codecFileOf,
  findings: (root, config, found, baseline, grown, ts) => codecFindings(ts(), root, config, found as Discovery, baseline, grown),
  format: (list, found, baseline, notChecked, compared) => formatCodecFindings(list, found as Discovery, baseline, notChecked, compared),
};

const FAULT_INJECTION_REGISTRY: Ratchet<FaultConfig> = {
  name: 'fault-injection-registry',
  parse: parseFaultConfig,
  parseBaseline: parseFaultBaseline,
  roots: (config) => [...new Set(Object.values(config.discover).flatMap((g) => g.roots))],
  discover: (root, files, config) =>
    Object.fromEntries(Object.entries(config.discover).map(([name, group]) => [name, discoverGroup(root, files.filter((file) => group.roots.some((r) => file === r || file.startsWith(`${r}/`))), group)])),
  // `list` is one of discovery's own lists, so a group of that name exists.
  kind: (list, config) => ({ noun: `${list} source`, roots: (config.discover[list] as FaultConfig['discover'][string]).roots }),
  fileOf: wholeId,
  findings: (root, config, found, baseline, grown, ts) => faultFindings(ts(), root, config, found, baseline, grown),
  format: formatFaultFindings,
};

const codecRegistry = (f: Map<string, string>, io: Io): number => runRatchet(CODEC_REGISTRY, f, io);
const faultInjectionRegistry = (f: Map<string, string>, io: Io): number => runRatchet(FAULT_INJECTION_REGISTRY, f, io);

export const DEFAULT_SETTINGS = '.claude/settings.json';

const requiredSettings = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha required-settings:';
  const requirePath = f.get('--require');
  if (requirePath === undefined) {
    io.err(USAGE);
    return 2;
  }
  const root = rootOf(f);
  const settingsPath = f.get('--settings') ?? DEFAULT_SETTINGS;
  const read = (path: string, what: string): string | undefined => {
    try {
      // UTF-8, a Buffer's default: both files are JSON, which reads no other.
      return readFileSync(resolve(root, path)).toString();
    } catch {
      io.err(`${P} cannot read the ${what} ${resolve(root, path)}; nothing was checked, so this is not a pass`);
      return undefined;
    }
  };
  const requireText = read(requirePath, 'requirements');
  if (requireText === undefined) return 2;
  let requirements: ReturnType<typeof parseRequirements>;
  try {
    requirements = parseRequirements(requireText);
  } catch (e) {
    io.err(`${P} ${requirePath}: ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const settingsText = read(settingsPath, 'settings');
  // A missing settings file lacks every required key: a refusal, not a usage error.
  if (settingsText === undefined) return 1;
  let findings: ReturnType<typeof findMissing>;
  try {
    findings = findMissing(settingsText, requirements);
  } catch (e) {
    io.err(`${P} ${settingsPath}: ${(e as Error).message}`);
    return 1;
  }
  const result = formatFindings(findings, requirements.length, settingsPath, requirePath);
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

/**
 * The test files duplicate-tests and flaky-tests judge, relative to the root:
 * those `--files-from` lists (mode `files`; a relative entry is read from the
 * root), or every tracked file on disk (mode `all`), kept when `include`
 * matches the root-relative path. A change to their settings never widens
 * the selection: comparing every pair of tests, or rerunning every test,
 * outlasts any CI step.
 */
const testFiles = (f: Map<string, string>, io: Io, root: string, include: RegExp): { mode: string; files: string[] } => {
  const text = listOf(f, io, root, false);
  const listed =
    text === undefined
      ? must(gitAt(root), ['ls-files', '-z'])
          .split('\0')
          .filter((p) => p && existsSync(join(root, p)))
      : entries(text).map((e) => relative(root, resolve(root, e)));
  return { mode: text === undefined || f.has('--all') ? 'all' : 'files', files: listed.filter((p) => include.test(p)) };
};

/** duplicate-tests: the report on stdout, warnings and parse errors on stderr, as the original printed them. */
const duplicateTests = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha duplicate-tests:';
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  const ts = (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))();
  if (typeof ts === 'string') {
    io.err(`${P} ${ts}`);
    return 2;
  }
  return (
    unchecked(P, io, () => {
      const configPath = f.get('--config');
      const config = parseDuplicateConfig(configPath === undefined ? undefined : configText(f, root));
      const { mode, files } = testFiles(f, io, root, config.include);
      const listed = files.map((file) => ({ file, path: resolve(root, file), read: () => readFileSync(resolve(root, file), 'utf8') }));
      const result = runDuplicateTests(ts, config, mode, listed);
      result.out.forEach(io.out);
      result.err.forEach(io.err);
      return result.code;
    }) ?? 2
  );
};

/** flaky-tests: `--runs` passes (default 5) of Vitest over the test files, from each package root. */
const flakyTests = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha flaky-tests:';
  const runsText = f.get('--runs');
  const runs = runsText === undefined ? DEFAULT_RUNS : parseRuns(runsText);
  if (runs === null) {
    io.err('--runs must be an integer from 1 to 1000');
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  let selected: { config: ReturnType<typeof parseFlakyConfig>; mode: string; files: string[] };
  try {
    const configPath = f.get('--config');
    const config = parseFlakyConfig(configPath === undefined ? undefined : configText(f, root));
    selected = { config, ...testFiles(f, io, root, config.include) };
  } catch (e) {
    io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  return runFlakyTests(selected.config, runs, selected.mode, root, selected.files, io.vitest ?? npxVitest, io.out);
};

/**
 * eslint-by-workspace: the files named as bare words and in the
 * `--files-from` list, each linted by its owning workspace's ESLint; what
 * follows `--` goes to ESLint as it is.
 */
const eslintByWorkspace = (f: Map<string, string>, named: readonly string[], eslintArgs: readonly string[], io: Io): number => {
  const P = 'pariksha eslint-by-workspace:';
  const from = f.get('--files-from');
  if (from === undefined && named.length === 0) {
    io.err(USAGE);
    return 2;
  }
  // Paths are relative to the checkout's top level, wherever it is run from;
  // `--root` names another folder, and outside git the folder it runs in.
  const here = io.cwd?.() ?? process.cwd();
  const root = resolve(f.get('--root') ?? topOf(here) ?? here);
  const read = unchecked(P, io, () => ({
    config: f.has('--config') ? parseEslintByWorkspaceConfig(configText(f, root)) : DEFAULT_ESLINT_BY_WORKSPACE,
    files: [...named, ...(from === undefined ? [] : entries(listFrom(from, io)))],
  }));
  if (read === undefined) return 2;
  return lintByWorkspace(root, read.config, read.files, eslintArgs, io.eslintRunner ?? inheritEslint, io);
};

/** eslint-targets: the lint targets a range's configuration changes reach, one per stdout line; none is no line. */
const eslintTargets = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha eslint-targets:';
  const range = f.get('--range');
  if (range === undefined || range.startsWith('-')) {
    io.err(USAGE);
    return 2;
  }
  const dir = rootOf(f);
  const root = topOf(dir);
  if (root === undefined) {
    io.err(`${P} ${dir} is not in a git repository`);
    return 2;
  }
  const targets = unchecked(P, io, () => rangeTargets(gitAt(root), root, f.has('--config') ? parseEslintTargetsConfig(configText(f, root)) : DEFAULT_ESLINT_TARGETS, range));
  if (targets === undefined) return 2;
  targets.forEach(io.out);
  return 0;
};

/** python-floor: the packaged script under the `--python` the caller names, its output and exit code passed through. */
const pythonFloor = (f: Map<string, string>, io: Io): number => {
  if (!f.has('--python') || !f.has('--floor-file')) {
    io.err(USAGE);
    return 2;
  }
  // Each flag given, as the option it sets: one not given sets none, so the
  // script's own default holds.
  const option: Readonly<Record<string, keyof PythonFloorOptions>> = { '--python': 'python', '--floor-file': 'floorFile', '--root': 'root', '--exclude': 'exclude', '--selector': 'selector' };
  const options = Object.fromEntries([...f].map(([flag, value]) => [option[flag], value])) as unknown as PythonFloorOptions;
  return runPythonFloor(options, io.python ?? inheritRunner, io.err);
};

/**
 * license-check: the licences `pnpm licenses list` reports at `--root`, or
 * the saved report `--report` names, against the allow list the settings
 * give. With no settings there is no allow list, and nothing to judge by.
 */
const licenseCheck = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha license-check:';
  if (!f.has('--config')) {
    io.err(`${P} no allow list: name a settings file with --config or set checks.license-check in ${CONFIG_FILE}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const root = rootOf(f);
  const config = unchecked(P, io, () => parseLicenseConfig(configText(f, root)));
  if (config === undefined) return 2;
  // readInventory reads an undefined report as none, so --report is passed as it is.
  const options = { config, root, report: f.get('--report') } as LicenseOptions;
  return unchecked(P, io, () => runLicenseCheck(options, io.licenses ?? pnpmLicenses(), io)) ?? 2;
};

/** codeql-baseline: one of `--check <sarif>` or `--write <sarif>`, against the baseline `--baseline` names under `--root`. */
const codeqlBaseline = (f: Map<string, string>, io: Io): number => {
  const check = f.get('--check');
  const write = f.get('--write');
  const sarif = check ?? write;
  if (sarif === undefined || (check !== undefined && write !== undefined)) {
    io.err(USAGE);
    return 2;
  }
  const options = { mode: check === undefined ? 'write' : 'check', sarif, root: rootOf(f), baseline: f.get('--baseline') ?? CODEQL_BASELINE } as const;
  return unchecked('pariksha codeql-baseline:', io, () => runCodeqlBaseline(options, io.out)) ?? 2;
};

/**
 * The registry text: with `--staged`, as the index holds it when it lies
 * under the root and the index has it, so a commit is judged on the registry
 * it records; otherwise as `--config`, or the inline entry, gives it.
 * Undefined when HEAD tracks it and the index lacks it: the commit deletes
 * the registry, so the working tree's copy is not what it records.
 */
const registryText = (f: Map<string, string>, root: string, read: Reader, staged: boolean): string | undefined => {
  if (staged && !inlineText.has(f)) {
    const under = relative(real(root), real(resolve(root, f.get('--config') as string)))
      .split(sep)
      .join('/');
    if (isRepoPath(under)) {
      const indexed = read(under);
      if (indexed !== null) return indexed;
      if (headTracks(root, under)) return undefined;
    }
  }
  return configText(f, root);
};

/**
 * regression-controls: the registry `--config` names, each control's files
 * read under `--root` from the working tree, or from the index with
 * `--staged`. Exit 1 on a control that is not whole, or with `--staged` on a
 * registry HEAD tracks and the index lacks; 2 on a bad registry, a
 * failed git call or no `typescript`.
 */
const regressionControls = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha regression-controls:';
  const configPath = f.get('--config');
  if (configPath === undefined) {
    io.err(USAGE);
    return 2;
  }
  const root = rootOf(f);
  const staged = f.has('--staged');
  const ts = (io.typescript ?? (() => loadTypescript(typescriptLoaders(root))))();
  if (typeof ts === 'string') {
    io.err(`${P} ${ts}`);
    return 2;
  }
  const result = unchecked(P, io, () => {
    const read = staged ? indexReader(root) : worktreeReader(root);
    const source = registryText(f, root, read, staged);
    if (source === undefined) {
      return { ok: false, out: [], err: [`${P} ${configPath} is tracked at HEAD but missing from the index, so this commit deletes the registry; stage it again (git add) or drop the check with it`] };
    }
    let registry: ReturnType<typeof parseRegistry>;
    try {
      registry = parseRegistry(source);
    } catch (e) {
      throw new Error(`${configPath}: ${(e as Error).message}`);
    }
    return formatControls(checkRegressionControls(ts, read, registry), registry, configPath, staged);
  });
  if (result === undefined) return 2;
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

/**
 * pr-title: the title in PR_TITLE, against the commitlint config found from
 * `--root` and the shape the settings give. Exit 1 on a title that fails;
 * 2 on no title, bad settings, or no commitlint.
 */
const prTitle = async (f: Map<string, string>, io: Io, env: NodeJS.ProcessEnv): Promise<number> => {
  const root = rootOf(f);
  const config = unchecked('pariksha pr-title:', io, () => (f.has('--config') ? parsePrTitleConfig(configText(f, root)) : DEFAULT_PR_TITLE_CONFIG));
  if (config === undefined) return 2;
  const report = await runPrTitle(env, config, root, io.commitlint ?? loadCommitlint);
  report.stdout.forEach(io.out);
  report.stderr.forEach(io.err);
  return report.code;
};

/** `text` on `stream` as it is; through `out` or `err` a line at a time when the Io writes no raw text. */
const writeText = (io: Io, stream: 'out' | 'err', text: string): void => {
  if (io.write !== undefined) {
    io.write(stream, text);
    return;
  }
  if (text === '') return;
  // The line ending `out` and `err` add stands in for the last one.
  text.replace(/\n$/, '').split('\n').forEach(stream === 'out' ? io.out : io.err);
};

/**
 * bp-rules: one mode over the best-practice rule corpus and its index, both
 * named by the settings. Exit 1 on a failed check (--check-wiring,
 * --check-index) or rules --regenerate-index could not place; 2 on a usage
 * error, no settings or bad ones, or a read that failed.
 */
const bpRules = (f: Map<string, string>, io: Io): number => {
  if (!f.has('--config')) {
    io.err(`pariksha bp-rules: no settings: name a settings file with --config or set checks.bp-rules in ${CONFIG_FILE}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const root = rootOf(f);
  const settings = unchecked('pariksha bp-rules:', io, () => configText(f, root));
  if (settings === undefined) return 2;
  const result = runBpRules(f, settings, { reader: BP_DISK, exists: existsSync, now: () => new Date(), ...io.bp, root });
  writeText(io, 'out', result.stdout);
  writeText(io, 'err', result.stderr);
  return result.code;
};

/**
 * own-provenance: each package of the settings' scope the lockfile under
 * `--root` resolves, against its npm provenance. Its lines carry the
 * `own-provenance:` prefix of the script it replaces. Exit 1 on a package
 * that is not the repository's signed build or could not be checked; 2 on
 * no settings or bad ones.
 */
const ownProvenance = async (f: Map<string, string>, io: Io): Promise<number> => {
  if (!f.has('--config')) {
    io.err(`own-provenance: no settings: name a settings file with --config or set checks.own-provenance in ${CONFIG_FILE}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const root = rootOf(f);
  const settings = unchecked('own-provenance:', io, () => configText(f, root));
  if (settings === undefined) return 2;
  return runOwnProvenance(settings, root, { ...provenanceDeps, ...io.provenance, out: io.out, err: io.err });
};

/** `rest` split into its `--name value` pairs and the bare words around them, the files a command names. */
export const splitFiles = (rest: readonly string[]): { flagArgs: string[]; files: string[] } => {
  const flagArgs: string[] = [];
  const files: string[] = [];
  for (let i = 0; i < rest.length; i += 1) {
    const word = rest[i] as string;
    if (!word.startsWith('--')) {
      files.push(word);
      continue;
    }
    flagArgs.push(...rest.slice(i, i + 2));
    i += 1;
  }
  return { flagArgs, files };
};

/**
 * schema-roots: the `.json` files named on the command line and in the
 * `--files-from` list, relative ones read from the root; other files are
 * not read, and none at all is a pass. The first file that cannot be read or
 * parsed exits 2, naming it, with no finding printed.
 */
const schemaRoots = (rest: readonly string[], io: Io): number => {
  const P = 'pariksha schema-roots:';
  const { flagArgs, files: named } = splitFiles(rest);
  const f = flags(flagArgs, ['--files-from', '--root']);
  if (!f) {
    io.err(USAGE);
    return 2;
  }
  const root = rootOf(f);
  const from = f.get('--files-from');
  let documents: ReturnType<typeof readDocuments>;
  try {
    const listed = from === undefined ? named : [...named, ...entries(listFrom(from, io))];
    const files = [...new Set(jsonFiles(listed).map((p) => relative(root, resolve(root, p))))];
    documents = readDocuments(files, (file) => readFileSync(resolve(root, file), 'utf8'));
  } catch (e) {
    io.err(`${P} ${(e as Error).message}; nothing was checked, so this is not a pass`);
    return 2;
  }
  const result = checkSchemaRoots(documents);
  result.out.forEach(io.out);
  result.err.forEach(io.err);
  return result.ok ? 0 : 1;
};

/** Every repo-rules rule, in the order a run reports them. */
export const REPO_RULES: readonly RepoRule[] = [...WORKFLOW_RULES, ...FILE_RULES, ...CONFIG_RULES, turboInputsCoverReads];

/** A selection `listOf` has accepted: one, or none. */
type Accepted = Exclude<ReturnType<typeof selectionOf>, { readonly error: string }>;

/**
 * The old paths a selection deletes or renames away. Renames are not paired
 * (`PLAIN_DIFF`), so a rename's old path is listed as the deletion it is.
 */
const removedPaths = (top: string, selection: Accepted): readonly string[] => {
  if (selection === undefined || selection.kind === 'all') return NONE;
  const git = gitAt(top);
  const commit = (ref: string): string => must(git, ['rev-parse', '--verify', '--end-of-options', `${ref}^{commit}`]).trim();
  const range = selection.kind === 'staged' ? ['--cached'] : [`${commit(selection.base)}...${commit(selection.head)}`];
  return must(git, ['diff', '--name-only', '-z', '--diff-filter=D', ...PLAIN_DIFF, ...range])
    .split('\0')
    .filter(Boolean);
};

/**
 * repo-rules: the files `--staged`, `--base`, `--all` or `--files-from`
 * select (every tracked file by default), judged by every rule that is on.
 */
const repoRules = (f: Map<string, string>, io: Io): number => {
  const P = 'pariksha repo-rules:';
  const root = rootOf(f);
  const outcome = unchecked(P, io, (): ReturnType<typeof runRules> | 'stale' => {
    const top = topOf(root);
    if (top === undefined) throw new Error(`${root} is not in a git repository`);
    const git = gitAt(top);
    const config: RepoRulesConfig = f.has('--config') ? parseRepoRulesConfig(configText(f, root), REPO_RULES) : { rules: new Map() };
    const tracked = (): string[] => must(git, ['ls-files', '-z']).split('\0').filter(Boolean);
    const listed = listOf(f, io, root);
    const base = real(root);
    const files = (listed === undefined ? tracked().map((p) => join(top, p)) : entries(listed).map((p) => resolve(base, p))).map((p) => relative(real(top), real(p)));
    const stale = staleAllowances(config, tracked());
    if (stale.length > 0) {
      for (const s of stale) io.err(`${P} ${s} names a file git does not track; drop the stale allowance`);
      return 'stale';
    }
    // listOf has refused flags that name no one selection, so these name one or none.
    const selection = selectionOf(f) as Accepted;
    const side: Side = selection?.kind === 'staged' ? { kind: 'index' } : selection?.kind === 'range' ? { kind: 'commit', commit: selection.head } : { kind: 'tree' };
    return runRules(diskRepo(top, files, tracked, () => removedPaths(top, selection), git, side), REPO_RULES, config);
  });
  if (outcome === undefined) return 2;
  if (outcome === 'stale') return 1;
  outcome.out.forEach(io.out);
  outcome.err.forEach(io.err);
  return outcome.ok ? 0 : 1;
};

const COMMANDS: Record<string, { allowed: readonly string[]; switches?: readonly string[]; run: (f: Map<string, string>, io: Io, env: NodeJS.ProcessEnv) => number | Promise<number> }> = {
  'codec-registry': { allowed: ['--config', '--base', '--root'], switches: ['--no-base'], run: codecRegistry },
  'codeql-baseline': { allowed: ['--check', '--write', '--baseline', '--root'], run: codeqlBaseline },
  'coverage-exemptions': { allowed: ['--config', '--package', '--root'], run: coverageExemptions },
  'fault-injection-registry': { allowed: ['--config', '--base', '--root'], switches: ['--no-base'], run: faultInjectionRegistry },
  'absolute-paths': { allowed: ['--config', '--files-from', '--base', '--head', '--root'], switches: ['--staged', '--all'], run: absolutePaths },
  'aggregate-gate-needs': { allowed: ['--config', '--root'], run: aggregateGateNeeds },
  'non-synced-resources': { allowed: ['--config', '--files-from', '--base', '--head', '--root'], switches: ['--staged', '--all'], run: nonSyncedResources },
  'own-provenance': { allowed: ['--config', '--root'], run: ownProvenance },
  'pnpm-settings': { allowed: ['--config', '--root'], run: pnpmSettings },
  'pr-title': { allowed: ['--config', '--root'], run: prTitle },
  'python-floor': { allowed: ['--python', '--floor-file', '--exclude', '--selector', '--root'], run: pythonFloor },
  'regression-controls': { allowed: ['--config', '--root'], switches: ['--staged'], run: regressionControls },
  'authority-citations': { allowed: ['--mode', '--authority', '--issue-prefix', '--adr-dir', '--root'], run: authorityCitations },
  boundary: { allowed: ['--root', '--deny'], run: boundary },
  'bp-rules': { allowed: ['--within', '--today', '--next-id', '--ids', '--config', '--root'], switches: ['--inventory', '--gaps', '--due', '--corpus-fingerprint', '--check-wiring', '--regenerate-index', '--check-index'], run: bpRules },
  'coverage-by-type': { allowed: ['--config', '--files-from', '--base', '--head', '--root'], switches: ['--staged', '--all'], run: coverageByType },
  'doc-budgets': { allowed: ['--table', '--section', '--root'], run: docBudgets },
  'doc-references': { allowed: ['--config', '--base', '--head', '--checks', '--root'], switches: ['--staged', '--all', '--update-baseline', '--write-baseline'], run: docReferences },
  'duplicate-tests': { allowed: ['--config', '--files-from', '--base', '--head', '--root'], switches: ['--staged', '--all'], run: duplicateTests },
  'enforcement-claims': { allowed: ['--config', '--root'], run: enforcementClaims },
  'eslint-targets': { allowed: ['--range', '--config', '--root'], run: eslintTargets },
  'flaky-tests': { allowed: ['--config', '--files-from', '--base', '--head', '--runs', '--root'], switches: ['--staged', '--all'], run: flakyTests },
  'env-gate-switches': { allowed: ['--config', '--mode', '--root'], run: envGateSwitches },
  'export-deletions': { allowed: ['--base', '--root'], run: exportDeletions },
  'license-check': { allowed: ['--config', '--report', '--root'], run: licenseCheck },
  'masked-exit-codes': { allowed: ['--config', '--root'], switches: ['--staged'], run: maskedExitCodes },
  'repo-rules': { allowed: ['--config', '--files-from', '--base', '--head', '--root'], switches: ['--staged', '--all'], run: repoRules },
  'required-settings': { allowed: ['--require', '--settings', '--root'], run: requiredSettings },
  'shell-gates': { allowed: ['--config', '--base', '--files-from', '--only', '--root'], switches: ['--staged', '--all'], run: shellGates },
};

/**
 * Checks whose flags `.pariksha.json` may set, by field: the value is a
 * string, or for a list flag a list of strings joined with commas. A file
 * field is read from the config file's folder, as a file entry is; `adrDir`
 * is not a file to read but the folder citations name under `--root`.
 */
type FlagField = { readonly flag: string; readonly list?: boolean; readonly file?: boolean };
const FLAG_FIELDS: Readonly<Record<string, Readonly<Record<string, FlagField>>>> = {
  'authority-citations': { authority: { flag: '--authority', list: true }, issuePrefix: { flag: '--issue-prefix', list: true }, adrDir: { flag: '--adr-dir' } },
  'codeql-baseline': { baseline: { flag: '--baseline', file: true } },
  'doc-budgets': { table: { flag: '--table', file: true }, section: { flag: '--section' } },
};

/** The checks an entry in `.pariksha.json` can configure: those taking `--config`, and those with settable flags. */
export const CONFIGURABLE = [
  ...Object.entries(COMMANDS)
    .filter(([name, spec]) => spec.allowed.includes('--config') || Object.hasOwn(FLAG_FIELDS, name))
    .map(([name]) => name),
  'eslint-by-workspace',
].sort();

/** A flag-only check's entry as its flags, onto `f` where the command line did not give them. */
const applyFlags = (command: string, entry: Entry, folder: string, f: Map<string, string>, version: string): void => {
  const fields = FLAG_FIELDS[command] as Readonly<Record<string, FlagField>>;
  for (const [key, value] of Object.entries(entryObject(entry, command, version))) {
    const field = Object.hasOwn(fields, key) ? fields[key] : undefined;
    if (field === undefined) throw new Error(`checks.${command}: unknown field "${key}" (pariksha ${version}); ${command} reads ${Object.keys(fields).join(', ')}`);
    const text = field.list && Array.isArray(value) && value.every((v) => typeof v === 'string') ? value.join(',') : typeof value === 'string' ? value : undefined;
    if (text === undefined || text === '') throw new Error(`checks.${command}.${key} must be ${field.list ? 'a string or a list of strings' : 'a string'} (pariksha ${version})`);
    if (!f.has(field.flag)) f.set(field.flag, field.file ? resolve(folder, text) : text);
  }
};

/**
 * The check's settings from `.pariksha.json`, onto `f`: `--config` on the
 * command line wins; otherwise a file entry becomes `--config` (absolute, so
 * `--root` does not move it) and an inline one is the settings text itself.
 */
const applyProject = (command: string, f: Map<string, string>, io: Io, env: NodeJS.ProcessEnv, version: string): void => {
  const project = loadProjectConfig((io.cwd ?? (() => process.cwd()))(), env, CONFIGURABLE, version);
  const entry = project.checks.get(command);
  if (entry === undefined) return;
  // A config with an entry was read from a file.
  const file = project.file as string;
  if (Object.hasOwn(FLAG_FIELDS, command)) {
    applyFlags(command, entry, dirname(file), f, version);
    return;
  }
  if (f.has('--config')) return;
  projectFile.set(f, file);
  if (entry.kind === 'file') {
    f.set('--config', entry.path);
    return;
  }
  f.set('--config', `${CONFIG_FILE} (checks.${command})`);
  inlineText.set(f, entryText(entry));
};

/** Whether `.pariksha.json`'s settings for `command` were read into `f`; why not is on stderr. */
const projectApplied = (command: string, f: Map<string, string>, io: Io, env: NodeJS.ProcessEnv, version: string): boolean =>
  unchecked(`pariksha ${command}:`, io, () => {
    applyProject(command, f, io, env, version);
    return true;
  }) === true;

/** The exit code; a Promise of it for the checks that are asynchronous (those that load an optional peer: enforcement-claims, own-provenance, pr-title). */
export const run = (args: readonly string[], io: Io, version: string = ownVersion(), env: NodeJS.ProcessEnv = process.env): number | Promise<number> => {
  const [command, ...rest] = args;
  if (command === '--version' && rest.length === 0) {
    io.out(version);
    return 0;
  }
  if (command === 'hash' && rest.length === 1 && rest[0]) {
    io.out(hash(rest[0]));
    return 0;
  }
  // The checks that take files as bare words, so not through `flags`.
  if (command === 'schema-roots') return schemaRoots(rest, io);
  if (command === 'eslint-by-workspace') {
    const cut = rest.indexOf('--');
    const { flagArgs, files } = splitFiles(cut === -1 ? rest : rest.slice(0, cut));
    const f = flags(flagArgs, ['--config', '--files-from', '--root']);
    if (!f) {
      io.err(USAGE);
      return 2;
    }
    if (!projectApplied(command, f, io, env, version)) return 2;
    return eslintByWorkspace(f, files, cut === -1 ? NONE : rest.slice(cut + 1), io);
  }
  const entry = Object.entries(COMMANDS).find(([name]) => name === command);
  const f = entry && flags(rest, entry[1].allowed, entry[1].switches);
  if (!entry || !f) {
    io.err(USAGE);
    return 2;
  }
  const [name, spec] = entry;
  if (CONFIGURABLE.includes(name) && !projectApplied(name, f, io, env, version)) return 2;
  return spec.run(f, io, env);
};

/** The console as an Io: what a check prints to stdout and stderr. */
export const consoleIo: Io = {
  out: (line) => console.info(line),
  err: (line) => console.error(line),
  write: (stream, text) => {
    (stream === 'out' ? process.stdout : process.stderr).write(text);
  },
};

/**
 * The exit code of a process started as `argv` (node, the script, then its
 * arguments) when the script is this file; undefined when cli.ts is only
 * imported.
 */
export const main = async (argv: readonly string[], io: Io = consoleIo): Promise<number | undefined> => {
  const [, entry, ...args] = argv;
  return entry !== undefined && realpathSync(entry) === fileURLToPath(import.meta.url) ? run(args, io) : undefined;
};

// Imported, it leaves the importer's exit code as it is.
const code = await main(process.argv);
if (code !== undefined) process.exitCode = code;
