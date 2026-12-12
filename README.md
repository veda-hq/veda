# Veda

Generic, public tooling for repositories that coding agents work in: the
guards that keep an agent inside its bounds, the repository checks, the git
hooks that run cheap checks at commit and expensive ones once at push, the
mutation-testing gate, lint rules, and a Claude Code plugin that carries them.

Veda knows nothing of the products that use it. Each product keeps its own
rules, baselines and presets in its own repository and pins a Veda release;
Veda's packages take that configuration as input.

## Packages

Each is published to npm under `@veda-hq`, at exact versions, signed with
provenance from this repository's release workflow; a folder with no
`package.json` (`needs-you`) is a Claude Code plugin only, installed from
this repository's marketplace, `.claude-plugin/marketplace.json`. Names are
Sanskrit; each package's description says its job in plain English.

| Package | Meaning | Job | Status |
| --- | --- | --- | --- |
| [`@veda-hq/pariksha`](packages/pariksha) | परीक्षा, examination | Repository checks: doc drift, rule enforcement, test-quality ratchets | v0.7: checks set in one `.pariksha.json`, each listed in [its README](packages/pariksha#readme); markdownlint rules for Markdown that renders mangled (`@veda-hq/pariksha/markdownlint`) |
| [`@veda-hq/kavach`](packages/kavach) | कवच, armour | Agent guards: refuses unsafe or out-of-bounds agent commands | v0.7: worktree boundary, command guard, tool guard and rule-check engine, with the rules that hold a lesson, each in [its README](packages/kavach#readme) |
| [`@veda-hq/dvara`](packages/dvara) | द्वार, gate | Git hooks: cheap checks at commit, expensive ones once at push | v0.6: the hook supervisor and its commit and push gates, each in [its README](packages/dvara#readme) |
| [`@veda-hq/agnipariksha`](packages/agnipariksha) | अग्निपरीक्षा, trial by fire | Mutation gate: wiring and policy on top of Stryker | v0.8: lanes from `agnipariksha.json`, `--pushed-refs` for a pre-push hook, and the `arid-nodes` Stryker plugin; what it judges is in [its README](packages/agnipariksha#readme) |
| [`@veda-hq/eslint-plugin-shuddhi`](packages/eslint-plugin-shuddhi) | शुद्धि, purification | Generic ESLint rules | v0.6: error handling, input parsing, server boundary, NestJS and Prisma, and test lint rules, each listed in [its README](packages/eslint-plugin-shuddhi#readme); a hermetic git env for tests (`@veda-hq/eslint-plugin-shuddhi/hermetic-git`) |
| [`@veda-hq/sarathi`](packages/sarathi) | सारथि, charioteer | Runs a project's Claude Code hooks from one entry per event, kavach's guards built in; its plugin `sarathi@veda` carries the agents | v0.7: hook runner with kavach's guards and its own handlers, claude.ai pages, worktrees and services, each in [its README](packages/sarathi#readme); its plugin's agents and skills |
| [`needs-you`](packages/needs-you) | (a plugin, not a package) | A band above Claude Code's message box listing what the chat is waiting on from you: its end-of-turn question, an open question dialog, a side session waiting on you | v0.1: plugin `needs-you@veda` only, not on npm |

The work rules for repositories that track work in GitHub Issues live in their
own repository, `veda-hq/niyam` (नियम, rule).

Every package must show it still catches something before it is published: a
check that has refused no real mistake in its last 30 days of use is not
carried over.

## The boundary check

`pariksha boundary` refuses any file git tracks, by its path or its text,
that names a word on the repository's deny list. The list,
`.veda/deny.sha256`, holds SHA-256 hashes of lowercase words, so a repository
can refuse a name without writing it down. Words are runs of letters and
digits, compared case-insensitively.

```sh
npx @veda-hq/pariksha@0.1.0 boundary              # this repository
npx @veda-hq/pariksha@0.1.0 boundary --root ../x  # another one
npx @veda-hq/pariksha@0.1.0 hash someword         # a line for the deny list
```

Every veda-hq repository runs it; this one runs it from source in CI. Others
call the shared workflow at a release:

```yaml
jobs:
  boundary:
    uses: veda-hq/veda/.github/workflows/boundary.yml@v0.1.0
    with:
      pariksha-version: 0.1.0
```

## Shared checks

[`checks.yml`](.github/workflows/checks.yml) runs the generic checks that need
no install of the calling repository's dependencies, each only where the caller
has what it reads: dvara's `records` and `frozen` gates (the caller's
`.dvara.json`, at the dvara version its `package.json` pins, so its git hooks
and CI run one release), and actionlint with ShellCheck over its workflows.
Call it from one job, pinned to a commit. Name the checks the repository relies
on in `require`, so losing what one reads fails instead of skipping:

```yaml
jobs:
  veda-checks:
    permissions:
      contents: read
    uses: veda-hq/veda/.github/workflows/checks.yml@<commit>
    with:
      require: dvara,actionlint
      # Self-hosted only in a private repository: see "Choosing the runner".
      runner: ${{ vars.CI_RUNNER_LABEL || 'ubuntu-latest' }}
```

This repository calls it too, from source.

**Choosing the runner.** The job, named `Checks` on any runner, runs on the
label `runner` gives (`runs-on: ${{ inputs.runner || 'ubuntu-latest' }}`), so
a caller that passes none, or an empty one, runs on `ubuntu-latest`. GitHub
bills each job on its own runners a whole minute however short, so a private
repository whose own CI runs elsewhere names that runner's label, here from
the repository variable `CI_RUNNER_LABEL`. The runner needs what the job uses
on `ubuntu-latest`: a GitHub Actions runner on x86_64 or aarch64 Linux that
runs `actions/checkout` and `actions/setup-node`; bash 4 or later; `git`,
`jq`, `curl`, `tar`, `grep` and GNU coreutils (`sha256sum`, `tr`, `uname`);
network access to GitHub and the npm registry; and Node 24 with its npm, which
`actions/setup-node` may take from the runner image's own cache, so its patch
can differ from `ubuntu-latest`'s. A label no runner serves leaves the check
queued, not failed, until GitHub cancels the job: after 24 hours in the
queue, for a self-hosted runner's label
(https://docs.github.com/en/actions/reference/limits, read 12 December 2026).
On that runner the job installs and runs the
`@veda-hq/dvara` release the caller's `package.json` pins (with
`--ignore-scripts`, so no install script runs), with the caller's
`.dvara.json`, and lints the caller's workflows. A pull request can change
that pin and that file, so it chooses what runs there: name a self-hosted
runner only where a fork's pull request cannot reach it, never in a public
repository.

## Rules this repository keeps

- **A package's own repository is guarded by the last released version of its
  guards**, never by the copy being changed: a broken change must not be able
  to switch off the check that should catch it.
- **Veda never depends on a product.** The boundary check above enforces it.
- **Exact versions everywhere**, and new third-party versions install only
  once they are a day old (`pnpm-workspace.yaml`).

## Developing

Node 24 (`.nvmrc`) and pnpm (`packageManager`). `pnpm install`, then
`pnpm check`: for each package, typecheck, tests (coverage at least 95% of
lines and functions, 90% of branches), build, smoke. CI also lints the
workflows with actionlint and scans the whole history with Gitleaks and
TruffleHog.

## Releasing

### The version rule

One tag, `vX.Y.Z`, releases the whole repository, and each release is
compared with the previous `v*` tag:

- **Patch** up to 20: `x.y.0`, `x.y.1`, … `x.y.20`, one at a time, none
  skipped.
- **Minor** only after `x.y.20`: the release after `x.y.20` is `x.(y+1).0`.
- **Major** only with Alok's yes. Ask him before bumping one. A major release
  is `(x+1).0.0`, and its run waits in the `major-release` environment until
  he approves that deployment on GitHub himself (or he pushes the tag
  himself). The check reads his approval back from GitHub, so no one else's
  approval, and no label, input or variable, lets one through.

[`scripts/version-rule.mjs`](scripts/version-rule.mjs) enforces it, through
the shared workflow [`version-rule.yml`](.github/workflows/version-rule.yml):
CI refuses a change that sets a package to a version that is neither released
nor the next legal one, and the release workflow refuses a tag that is not the
next legal one. Other veda-hq repositories call the same workflow at a
release; its header shows how.

It takes `runner` as `checks.yml` does (see "Choosing the runner" in "Shared
checks"): both its jobs, `Version rule` and `Major release, Alok's approval`,
run on that label, and on `ubuntu-latest` when it is missing or empty. What
they need of that runner: `actions/checkout` and `actions/setup-node` with
Node 24, bash, and `git`, since `scripts/version-rule.mjs` lists the `v*` tags
with `git tag --list` after a checkout with full history. The major-release
job also reaches GitHub's API with Node's `fetch` and the job's token, to read
the deployment approval back. A caller pins a commit that has the input, with
`veda-ref` at the same commit; this repository's own calls stay pinned to a
released commit, on `ubuntu-latest`.

### Steps

1. Set the version of each package being released to the next legal version,
   on main.
2. Tag `vX.Y.Z` on main and push the tag. The release workflow checks the
   version rule, that the tag is on main and names at least one package's
   version, runs `pnpm check`, publishes every package at that version that is
   not on npm yet, and makes the GitHub release with the packed packages
   attached.

## Licence

[MIT](LICENSE).
