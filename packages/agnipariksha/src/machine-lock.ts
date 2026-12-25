/** One gate run per machine: a lock file all worktrees share, and the line of the runs that wait for it. */
import { spawnSync } from 'node:child_process';

export const LOCK_POLL_MS = 5_000;
/** How often a run that waits says so again. */
export const LOCK_SAY_MS = 5 * 60_000;
/** A run that waits looks at each poll. One that has not for this long (stopped, or killed) keeps no place. */
export const PLACE_KEPT_MS = 60_000;

export interface LockDeps {
  /** Create the file with the text and the folder it is in, failing (false) when it exists. */
  create: (path: string, text: string) => boolean;
  write: (path: string, text: string) => void;
  read: (path: string) => string | undefined;
  remove: (path: string) => void;
  /** The names in a folder; none when there is no such folder. */
  list: (folder: string) => string[];
  /** Whether the process that wrote its pid at `since` still runs. */
  alive: (pid: number, since: number) => boolean;
  now: () => number;
  sleep: (ms: number) => Promise<void>;
  log: (line: string) => void;
}

/** The places taken in a line. */
const places = (line: string, deps: LockDeps): number[] => deps.list(line).map(Number).filter(Boolean);

/** A place in the line: a file named by its number, one past the last there, that holds when its run last looked. */
function takePlace(line: string, deps: LockDeps): number {
  for (;;) {
    const place = Math.max(0, ...places(line, deps)) + 1;
    if (deps.create(`${line}/${place}`, String(deps.now()))) return place;
  }
}

/** How many runs came before `place` and still wait. A place not kept is cleared; a run that was only stopped takes it again when it next looks. */
function runsAhead(line: string, place: number, deps: LockDeps): number {
  let ahead = 0;
  for (const other of places(line, deps).filter((one) => one < place)) {
    if (deps.now() - Number(deps.read(`${line}/${other}`) ?? 0) < PLACE_KEPT_MS) ahead += 1;
    else deps.remove(`${line}/${other}`);
  }
  return ahead;
}

/**
 * Take the lock, in the order the runs came. Resolves to its release. A run
 * waits for as long as the holder runs: no wait is long enough to refuse it.
 */
export async function acquireLock(path: string, pid: number, deps: LockDeps): Promise<() => void> {
  const mine = `${pid} ${new Date(deps.now()).toISOString()}`;
  const line = `${path}.line`;
  const place = takePlace(line, deps);
  const startedAt = deps.now();
  /** The holder last named, and when. */
  let named: string | undefined;
  let saidAt = 0;
  let sawEmpty = false;
  try {
    for (;;) {
      deps.write(`${line}/${place}`, String(deps.now()));
      const ahead = runsAhead(line, place, deps);
      if (ahead === 0 && deps.create(path, mine)) {
        return () => {
          if (deps.read(path) === mine) deps.remove(path);
        };
      }
      const held = deps.read(path);
      // `wx` creates the file before its writer fills it: an empty lock gets one poll.
      if (held === '' && !sawEmpty) sawEmpty = true;
      else if (held !== undefined) {
        const [, since] = held.trim().split(' ');
        if (!deps.alive(Number.parseInt(held, 10), Date.parse(String(since)))) {
          // Remove only what was read as stale, never a lock another run just took.
          if (deps.read(path) === held) {
            deps.log(`agnipariksha: taking over a stale lock (${held.trim() || 'empty'})`);
            deps.remove(path);
          }
          continue;
        }
        if (named !== held || deps.now() - saidAt >= LOCK_SAY_MS) {
          const waited = Math.round((deps.now() - startedAt) / 60_000);
          deps.log(`agnipariksha: waiting for pid ${held.trim()}, which holds ${path}; ${ahead} run(s) ahead in the line, ${waited} min so far`);
          named = held;
          saidAt = deps.now();
        }
      }
      await deps.sleep(LOCK_POLL_MS);
    }
  } finally {
    deps.remove(`${line}/${place}`);
  }
}

/** Whether a pid is alive: EPERM means it is, under another user. */
export function pidAlive(pid: number, kill: (pid: number, signal: 0) => unknown = (p, s) => process.kill(p, s)): boolean {
  try {
    kill(pid, 0);
    return true;
  } catch (error: unknown) {
    // fail-open: the error is the answer; ESRCH means no such process, and a pid that is no number is none.
    return (error as NodeJS.ErrnoException).code === 'EPERM';
  }
}

/** Runs a program and gives what it printed. */
type Run = (program: string, args: string[], options: { env: NodeJS.ProcessEnv }) => { stdout: unknown };

/** When a process started, as `ps` says, to the second; NaN when it does not. */
export function startOf(pid: number, run: Run = spawnSync): number {
  // In another language `ps` names the month in a way that no date is read from.
  return Date.parse(String(run('ps', ['-o', 'lstart=', '-p', String(pid)], { env: { ...process.env, LC_ALL: 'C' } }).stdout));
}

/**
 * Whether the process that wrote its pid at `since` still runs. One that
 * started later (a minute is left for a clock that was set) was only given
 * the pid of a run that is gone.
 */
export function writerAlive(pid: number, since: number, started: (pid: number) => number = startOf): boolean {
  return pidAlive(pid) && !(started(pid) > since + 60_000);
}
