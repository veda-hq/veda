/**
 * The real python3, for a suite that runs a hook under another HOME.
 *
 * `python3` on PATH may be a version manager's shim, which looks its version
 * up in the home folder. mise's, under a HOME it does not know, refuses its
 * own config as untrusted and runs nothing.
 */
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { delimiter, join } from 'node:path';

/** PATH with a `python3` first, made in `dir`, that runs the interpreter this process's own `python3` is. */
export function pathWithPython(dir: string): string {
  const python = execFileSync('python3', ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim();
  const bin = join(dir, 'python-bin');
  mkdirSync(bin, { recursive: true });
  writeFileSync(join(bin, 'python3'), `#!/bin/sh\nexec "${python}" "$@"\n`, { mode: 0o755 });
  return `${bin}${delimiter}${process.env['PATH'] ?? ''}`;
}
