// The needs-you plugin's lane in veda's own mutation gate (agnipariksha.json,
// #923). Its tests run only under `claude plugin test`, so each mutant runs
// the whole suite through stryker/plugin-tests.mjs.
import { fileURLToPath } from 'node:url';

import { lane } from '../../stryker/lane.mjs';

/** @param {string} name a file in stryker/ */
const shared = name => fileURLToPath(new URL(`../../stryker/${name}`, import.meta.url));
const { tap: _tap, ...base } = lane('packages/needs-you');

export default {
  ...base,
  testRunner: 'command',
  commandRunner: { command: `node ${JSON.stringify(shared('plugin-tests.mjs'))}` },
  coverageAnalysis: 'off',
  plugins: [shared('plugin-events.mjs')],
  ignorers: ['plugin-events'],
};
