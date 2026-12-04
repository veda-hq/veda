// Runs a Claude Code plugin's own tests for a mutation lane (#923): the
// command Stryker's `command` runner starts in its sandbox, once per mutant.
//
// Stryker names the mutant to switch on in an environment variable. A plugin's
// modules run inside Claude Code's engine, which has no `process`, so they
// never see it and every mutant would survive. So this copies the plugin,
// writes the mutant's number into the copy's mutated files, and tests the
// copy: the runs share one sandbox, so they cannot write into it.
import { spawnSync } from 'node:child_process';
import { cpSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const mutant = process.env.__STRYKER_ACTIVE_MUTANT__;
const copy = mkdtempSync(join(tmpdir(), 'plugin-'));
try {
  for (const part of ['.claude-plugin', 'hooks', 'types']) cpSync(part, join(copy, part), { recursive: true });
  if (mutant !== undefined) {
    const hooks = join(copy, 'hooks');
    for (const name of readdirSync(hooks)) {
      const text = readFileSync(join(hooks, name), 'utf8');
      // Only a file Stryker mutated reads the number.
      if (text.includes('stryMutAct_')) writeFileSync(join(hooks, name), `globalThis.__stryker__ = { activeMutant: ${JSON.stringify(mutant)} };\n${text}`);
    }
  }
  const run = spawnSync('claude', ['plugin', 'test', copy], { stdio: 'inherit' });
  if (run.error !== undefined) console.error(`claude did not start, and this lane needs Claude Code: ${run.error.message}`);
  process.exitCode = run.status ?? 1;
} finally {
  rmSync(copy, { recursive: true, force: true });
}
