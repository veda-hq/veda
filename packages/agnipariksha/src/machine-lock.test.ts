import assert from 'node:assert/strict';
import { test } from 'node:test';

import { acquireLock, LOCK_POLL_MS, LOCK_SAY_MS, pidAlive, PLACE_KEPT_MS, startOf, writerAlive, type LockDeps } from './machine-lock.ts';

/** One file system and one clock for the runs of a test. `onSleep` is the world going on while a run waits. */
function fakeLock(alive: (pid: number, since: number) => boolean, initial?: string, onSleep?: (files: Map<string, string>, clock: number) => void) {
  const files = new Map<string, string>();
  /** When each file was made or last touched. */
  const marked = new Map<string, number>();
  if (initial !== undefined) files.set('/lock', initial);
  const logs: string[] = [];
  let clock = Date.UTC(2026, 11, 25);
  const start = clock;
  let steps = 0;
  // A mutant that never ends its wait, or spins without polling, fails here instead of hanging the run.
  const step = (): void => {
    if ((steps += 1) > 5_000) throw new Error('over 5000 looks at the lock and its line');
  };
  const deps: LockDeps = {
    create: (path, text) => {
      step();
      if (files.has(path)) return false;
      files.set(path, text);
      marked.set(path, clock);
      return true;
    },
    touch: (path) => {
      step();
      if (files.has(path)) marked.set(path, clock);
    },
    touched: (path) => (files.has(path) ? marked.get(path) : undefined),
    read: (path) => {
      step();
      return files.get(path);
    },
    remove: (path) => {
      files.delete(path);
    },
    list: (folder) => [...files.keys()].filter((path) => path.startsWith(`${folder}/`)).map((path) => path.slice(folder.length + 1)),
    alive,
    now: () => clock,
    sleep: async (ms) => {
      step();
      clock += ms;
      onSleep?.(files, clock - start);
    },
    log: (line) => logs.push(line),
  };
  /** Another run takes a place, and is not heard of again. */
  const leave = (path: string): void => {
    files.set(path, 'another run');
    marked.set(path, clock);
  };
  return { deps, files, logs, now: () => clock, leave };
}

test('defaults: poll every 5 seconds, say so every 5 minutes, keep a place for a minute', () => {
  assert.equal(LOCK_POLL_MS, 5_000);
  assert.equal(LOCK_SAY_MS, 300_000);
  assert.equal(PLACE_KEPT_MS, 60_000);
});

test('a free lock is taken with the pid and start time, leaves the line empty, and is released', async () => {
  const { deps, files, logs } = fakeLock(() => true);
  const release = await acquireLock('/lock', 42, deps);
  assert.deepEqual([...files], [['/lock', '42 2026-12-25T00:00:00.000Z']]);
  release();
  assert.equal(files.has('/lock'), false);
  assert.deepEqual(logs, []);
});

test('release leaves a lock another run has since taken', async () => {
  const { deps, files } = fakeLock(() => true);
  const release = await acquireLock('/lock', 42, deps);
  files.set('/lock', '7 later');
  release();
  assert.equal(files.get('/lock'), '7 later');
});

test('a dead holder is asked for by its pid and time; its lock, or one that names none, is taken over at once', async () => {
  for (const [initial, named, asked] of [
    ['99 2026-01-01T00:00:00.000Z\n', '99 2026-01-01T00:00:00.000Z', [99, Date.UTC(2026, 0, 1)]],
    ['garbage', 'garbage', [Number.NaN, Number.NaN]],
  ] as const) {
    const calls: number[][] = [];
    let polls = 0;
    const { deps, files, logs } = fakeLock((...args) => (calls.push(args), false), initial, () => {
      polls += 1;
    });
    await acquireLock('/lock', 42, deps);
    assert.match(files.get('/lock') ?? '', /^42 /);
    assert.deepEqual(logs, [`agnipariksha: taking over a stale lock (${named})`]);
    assert.deepEqual(calls, [asked]);
    assert.equal(polls, 0);
  }
});

test('a lock that vanishes between create and read is taken on the next poll', async () => {
  const { deps, files, logs } = fakeLock(() => true);
  const create = deps.create;
  let refused = 0;
  deps.create = (path, text) => (path === '/lock' && (refused += 1) === 1 ? false : create(path, text));
  await acquireLock('/lock', 42, deps);
  assert.match(files.get('/lock') ?? '', /^42 /);
  assert.deepEqual(logs, []);
});

test('an empty lock is being written: it gets one poll, then counts as stale', async () => {
  let polls = 0;
  const { deps, files, logs } = fakeLock((pid) => !Number.isNaN(pid), '', () => {
    polls += 1;
  });
  await acquireLock('/lock', 42, deps);
  assert.equal(polls, 1);
  assert.match(files.get('/lock') ?? '', /^42 /);
  assert.deepEqual(logs, ['agnipariksha: taking over a stale lock (empty)']);
});

test('a stale lock replaced before removal is left alone', async () => {
  const { deps, files, logs } = fakeLock((pid) => pid !== 99, '99 old', (held) => held.delete('/lock'));
  const read = deps.read;
  let reads = 0;
  deps.read = (path) => {
    if (path === '/lock' && (reads += 1) === 2) files.set('/lock', '7 fresh');
    return read(path);
  };
  await acquireLock('/lock', 42, deps);
  assert.deepEqual(logs, ['agnipariksha: waiting for pid 7 fresh, which holds /lock; 0 run(s) ahead in the line, 0 min so far']);
});

test('a live holder is waited for however long it runs, named at once, every five minutes, and when it changes', async () => {
  const { deps, files, logs, now } = fakeLock(() => true, '7 then\n', (held, waited) => {
    if (waited === 11 * 60_000) held.set('/lock', '8 later');
    if (waited === 40 * 60_000) held.delete('/lock');
  });
  const start = now();
  const at: number[] = [];
  const log = deps.log;
  deps.log = (line) => {
    at.push((now() - start) / 60_000);
    log(line);
  };
  await acquireLock('/lock', 42, deps);
  assert.match(files.get('/lock') ?? '', /^42 /);
  assert.deepEqual(at, [0, 5, 10, 11, 16, 21, 26, 31, 36]);
  const said = (holder: string, minutes: number): string => `agnipariksha: waiting for pid ${holder}, which holds /lock; 0 run(s) ahead in the line, ${minutes} min so far`;
  assert.deepEqual(logs, [said('7 then', 0), said('7 then', 5), said('7 then', 10), ...[11, 16, 21, 26, 31, 36].map((minutes) => said('8 later', minutes))]);
});

test('the runs that wait take the lock in the order they came, whichever looks first', async () => {
  const { deps, files, now, logs } = fakeLock(() => true, '7 then');
  /** Runs asleep: woken together, the last to sleep first. */
  let asleep: (() => void)[] = [];
  const shared: LockDeps = { ...deps, sleep: () => new Promise((wake) => asleep.unshift(wake)) };
  const settle = (): Promise<void> => new Promise((done) => setImmediate(done));
  const order: number[] = [];
  const releases: (() => void)[] = [];
  for (const pid of [1, 2, 3]) {
    void acquireLock('/lock', pid, shared).then((release) => {
      order.push(pid);
      releases.push(release);
    });
    await settle();
  }
  assert.deepEqual([...files.keys()], ['/lock', '/lock.line/1', '/lock.line/2', '/lock.line/3']);
  assert.deepEqual(logs.map((line) => / (\d) run\(s\) ahead/.exec(line)?.[1]), ['0', '1', '2']);
  files.delete('/lock');
  for (let round = 0; round < 12 && order.length < 3; round += 1) {
    await deps.sleep(LOCK_POLL_MS);
    const woken = asleep;
    asleep = [];
    for (const wake of woken) {
      wake();
      await settle();
    }
    if (round % 2 === 1) releases.shift()?.();
  }
  assert.deepEqual(order, [1, 2, 3]);
  assert.ok(now() > 0);
});

test('a place is one past the last, and one taken meanwhile is not taken again', async () => {
  const { deps, files, leave } = fakeLock(() => true, undefined, (held) => held.delete('/lock'));
  leave('/lock.line/4');
  files.set('/lock.line/.DS_Store', '');
  const create = deps.create;
  const tried: string[] = [];
  deps.create = (path, text) => {
    // Another run takes the place first.
    if (tried.push(path) === 1) files.set('/lock.line/5', text);
    return create(path, text);
  };
  files.set('/lock', '7 then');
  await acquireLock('/lock', 42, deps);
  assert.deepEqual(tried.slice(0, 2), ['/lock.line/5', '/lock.line/6']);
  assert.equal(files.has('/lock.line/6'), false);
});

test('a run ahead that has not looked for a minute keeps no place, and its file is cleared', async () => {
  let polls = 0;
  const { deps, files, logs, leave } = fakeLock(() => true, undefined, () => {
    polls += 1;
  });
  leave('/lock.line/1');
  await acquireLock('/lock', 42, deps);
  assert.equal(polls, 12, 'a minute of polls');
  assert.equal(files.has('/lock.line/1'), false);
  assert.deepEqual(logs, [], 'nobody holds the lock, so nobody is named');
});

test('a run that waits marks its own place at each look, and leaves it when the wait fails', async () => {
  const seen: (number | undefined)[] = [];
  const { deps, files, now } = fakeLock(() => true, '7 then', (held, waited) => {
    assert.equal(held.get('/lock.line/1'), '42 2026-12-25T00:00:00.000Z');
    seen.push((deps.touched('/lock.line/1') as number) - now());
    if (waited === 10_000) throw new Error('stopped');
  });
  await assert.rejects(acquireLock('/lock', 42, deps), /stopped/);
  assert.deepEqual(seen, [-5_000, -5_000], 'marked just before each wait');
  assert.deepEqual([...files.keys()], ['/lock']);
});

test('a place cleared while its run was stopped is taken again, before those that came later', async () => {
  const { deps, files, logs, leave } = fakeLock(() => true, '7 then', (held, waited) => {
    if (waited === 5_000) held.delete('/lock.line/1');
    if (waited === 10_000) assert.equal(held.get('/lock.line/1'), '42 2026-12-25T00:00:00.000Z');
    if (waited === 15_000) held.delete('/lock');
  });
  const sleep = deps.sleep;
  deps.sleep = async (ms) => {
    leave('/lock.line/2');
    await sleep(ms);
  };
  await acquireLock('/lock', 42, deps);
  assert.match(files.get('/lock') ?? '', /^42 /);
  assert.deepEqual(files.get('/lock.line/2'), 'another run');
  assert.equal(files.has('/lock.line/1'), false);
  assert.equal(logs.length, 1);
});

test('a place given to another run meanwhile is left to it, and the run goes to the end', async () => {
  let looks = 0;
  const { deps, files, logs, leave } = fakeLock(() => true, '7 then', (_held, waited) => {
    if (waited === 5_000) leave('/lock.line/1');
    if (waited === 6 * 60_000) throw new Error('stopped');
  });
  const touch = deps.touch;
  deps.touch = (path) => {
    if (path === '/lock.line/1') looks += 1;
    touch(path);
  };
  await assert.rejects(acquireLock('/lock', 42, deps), /stopped/);
  assert.equal(looks, 1, "never marked once it is the other run's");
  assert.deepEqual([...files.keys()], ['/lock'], 'the other run was not heard of again, so its place was cleared');
  assert.equal(logs.length, 2);
  const at = fakeLock(() => true, '7 then', (_held, waited) => {
    if (waited === 5_000) at.leave('/lock.line/1');
    if (waited === 10_000) {
      assert.equal(at.files.get('/lock.line/2'), '42 2026-12-25T00:00:00.000Z');
      at.leave('/lock.line/2');
      throw new Error('stopped');
    }
  });
  await assert.rejects(acquireLock('/lock', 42, at.deps), /stopped/);
  assert.deepEqual([...at.files.keys()], ['/lock', '/lock.line/1', '/lock.line/2'], "another run's place is not removed on leaving");
});

test('pidAlive: signal 0 succeeds or EPERM is alive, anything else is dead', () => {
  assert.equal(pidAlive(process.pid), true);
  // No such process (above every system's pid limit); signal 0 only asks, it sends nothing.
  assert.equal(pidAlive(2_147_483_647), false);
  assert.equal(pidAlive(2_147_483_648), false);
  assert.equal(pidAlive(Number.NaN), false);
  assert.equal(pidAlive(1, () => undefined), true);
  const fail = (code: string) => () => {
    throw Object.assign(new Error(code), { code });
  };
  assert.equal(pidAlive(1, fail('EPERM')), true);
  assert.equal(pidAlive(1, fail('ESRCH')), false);
});

test('startOf: when a process started, NaN for one that is gone', () => {
  const start = Date.now() - process.uptime() * 1000;
  assert.ok(Math.abs(startOf(process.pid) - start) < 5_000);
  assert.equal(startOf(2_147_483_647), Number.NaN);
  const asked: unknown[] = [];
  const said = startOf(7, (program, args, { env }) => (asked.push(program, args, env), { stdout: 'Fri Dec 25 18:35:02 2026\n' }));
  assert.equal(said, new Date(2026, 11, 25, 18, 35, 2).getTime());
  assert.deepEqual(asked, ['ps', ['-o', 'lstart=', '-p', '7'], { ...process.env, LC_ALL: 'C' }], 'in a language whose dates can be read');
});

test('writerAlive: a process that started over a minute after the lock was written only has its pid', () => {
  const at = Date.UTC(2026, 11, 25);
  assert.equal(writerAlive(process.pid, at, () => at + 60_000), true);
  assert.equal(writerAlive(process.pid, at, () => at + 60_001), false);
  assert.equal(writerAlive(process.pid, at, () => Number.NaN), true, 'ps does not say: the pid answers');
  assert.equal(writerAlive(process.pid, Number.NaN, () => at), true, 'the lock names no time');
  assert.equal(writerAlive(2_147_483_647, at, () => at), false);
  assert.equal(writerAlive(process.pid, Date.now()), true);
});
