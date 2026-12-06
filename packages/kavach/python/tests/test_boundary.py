#!/usr/bin/env python3
"""Focused tests for the shared deterministic worktree boundary (``boundary.py``),
mostly through the Claude adapter (``worktree_guard.py``) that loads it.

Tests of the adapter's own behaviour live in ``test_worktree_guard.py``, which
reuses the fixtures here."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from .outside import outside

PACKAGE =Path(__file__).resolve().parents[1] / "kavach"
MODULE_PATH = PACKAGE / "boundary.py"
SPEC = importlib.util.spec_from_file_location("kavach_boundary_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

ADAPTER_PATH = PACKAGE / "worktree_guard.py"
SCRIPTS_MANIFEST = json.dumps(
    {"name": "fixture", "scripts": {name: "true" for name in ("check", "test:python", "build", "lint", "guards")}}
)
ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "kavach_worktree_guard_under_test", ADAPTER_PATH
)
assert ADAPTER_SPEC and ADAPTER_SPEC.loader
ADAPTER = importlib.util.module_from_spec(ADAPTER_SPEC)
sys.modules[ADAPTER_SPEC.name] = ADAPTER
ADAPTER_SPEC.loader.exec_module(ADAPTER)


# Values every fixture Git command runs with, whatever the machine adds.
#
# Dropping `GIT_*` keeps a run launched from inside a Git hook — where `GIT_DIR`
# and `GIT_INDEX_FILE` are exported — from operating on the hook's repository
# instead of the fixture, and closes the config-injection vectors git honours
# over the masks below (`GIT_CONFIG`, `GIT_CONFIG_PARAMETERS`, and the
# `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n` family). The masks
# then remove what the developer's own configuration adds — in particular
# `trace2.eventtarget`, which reports every fixture commit to the git-ai daemon,
# which writes `refs/notes/ai` back INTO the fixture 0.8-3.6s later and races
# `tearDown` to `ENOTEMPTY`. The trace2 variables cover a target exported rather
# than configured, and take precedence over configuration.
#
# `setUp` sets `user.name`/`user.email` on the fixture, so nothing here needs
# the developer's identity. `boundary.py`'s own `git_environment` deliberately
# stays bare, because it inspects the REAL checkout, where `safe.directory` and
# `core.excludesfile` are part of the answer it is asked for.
#
# The guard's own settings variable is dropped too, so a developer's settings
# file never decides a verdict here; a test that needs settings sets it.
HERMETIC_GIT_VARIABLES = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TRACE2": "0",
    "GIT_TRACE2_EVENT": "0",
    "GIT_TRACE2_PERF": "0",
}


def hermetic_git_env() -> dict[str, str]:
    """Environment for git commands inside a throwaway fixture repository."""

    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(HERMETIC_GIT_VARIABLES)
    environment.pop("KAVACH_CONFIG", None)
    return environment


def git(cwd: Path, *args: str) -> None:
    environment = hermetic_git_env()
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )


def git_output(cwd: Path, *args: str) -> str:
    """`git` for the assertions, isolated the same way as the fixture builder."""

    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=hermetic_git_env(),
    ).stdout.strip()


class GuardFixture(unittest.TestCase):
    """Temp-repository bootstrap and teardown shared by the guard fixtures.

    Only the parts that are genuinely identical live here. The two fixtures
    deliberately differ in whether they resolve their paths -- the memory
    fixture must, because the adapter derives a slug from the checkout git
    itself reports (physical), while the boundary fixture asserts against
    unresolved paths -- so path construction stays with each subclass.
    """

    temporary: tempfile.TemporaryDirectory[str]

    def make_repository(self, main: Path) -> None:
        """`git init` plus the one commit every fixture starts from."""
        main.mkdir(parents=True, exist_ok=True)
        git(main, "init", "-q")
        git(main, "config", "user.email", "guard@example.invalid")
        git(main, "config", "user.name", "Guard Test")
        git(main, "config", "commit.gpgsign", "false")
        (main / "tracked.txt").write_text("base\n", encoding="utf-8")
        (main / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
        git(main, "add", "tracked.txt", ".gitignore")
        git(main, "commit", "-qm", "base")
        git(main, "branch", "-M", "main")

    def tearDown(self) -> None:
        # The git-ai daemon writes refs/notes/ai into any fresh repository a
        # few seconds after a commit, so cleanup races it and raises ENOTEMPTY.
        # `hermetic_git_env` is what removes that writer; these retries are the
        # backstop. They cannot close the window on their own — the racer is
        # another process — so they stay for any writer nobody has thought of.
        for attempt in range(5):
            try:
                self.temporary.cleanup()
                return
            except OSError as error:
                if error.errno != errno.ENOTEMPTY or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))


class BoundaryFixture(GuardFixture):
    """A primary checkout, a Claude-managed worktree, a manual one, and an
    outside directory; and the adapter's verdict on one event, as the hook
    runs it. No tests of its own, so importing it runs nothing twice."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        temp = Path(self.temporary.name)
        self.main = temp / "main"
        self.claude = self.main / ".claude" / "worktrees" / "claude-task"
        self.manual = temp / "manual-task"
        self.external = temp / "external"
        self.external.mkdir()
        self.make_repository(self.main)
        self.claude.parent.mkdir(parents=True)
        git(self.main, "worktree", "add", "-qb", "claude-task", str(self.claude))
        git(self.main, "worktree", "add", "-qb", "manual-task", str(self.manual))
        # The package scripts the rows run: pnpm runs a word that is no
        # script of the package as a program (#256).
        for checkout in (self.main, self.claude):
            (checkout / "package.json").write_text(SCRIPTS_MANIFEST, encoding="utf-8")
        (self.claude / "pkg").mkdir()
        (self.claude / "pkg" / "package.json").write_text(SCRIPTS_MANIFEST, encoding="utf-8")

    def claude_bash(
        self, cwd: Path, command: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The Claude adapter's verdict on one Bash call, as the hook runs it."""

        return self.invoke(
            cwd, tool_name="Bash", tool_input={"command": command}, env=env
        )

    def invoke(
        self,
        cwd: Path,
        *,
        tool_name: str = "Write",
        tool_input: dict[str, str],
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """The Claude adapter's verdict on one event, as the hook runs it,
        from a folder outside every repository (#387)."""

        return subprocess.run(
            [sys.executable, str(ADAPTER_PATH)],
            input=json.dumps(
                {"cwd": str(cwd), "tool_name": tool_name, "tool_input": tool_input}
            ),
            cwd=outside(self),
            capture_output=True,
            text=True,
            check=False,
            env=hermetic_git_env() if env is None else env,
        )


class HarmlessCommandsTest(BoundaryFixture):
    """veda#917: commands a session was refused though they write nothing
    outside it, and runner lines that passed though they steer what runs."""

    def test_they_run_in_an_owned_worktree(self) -> None:
        bins = self.claude / "node_modules" / ".bin"
        bins.mkdir(parents=True)
        (bins / "fixturetool").write_text("")
        for command in (
            "kill 12345",
            "kill -TERM 12345 %1",
            "mise exec -- /bin/bash x.sh",
            "mise x -- /bin/bash x.sh",
            "pnpm exec env CI=1 node x.js",
            "pnpm exec env CI=1",
            "mise exec -- env -u CI CI=1 node x.js",
            "yarn build",
            "yarn fixturetool --any",
            "CI=1 pnpm check",
            "GIT_AUTHOR_NAME=x pnpm check",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_git_question_runs_anywhere_and_kill_only_there(self) -> None:
        for flag in ("--is-ancestor", "--fork-point", "--octopus", "--independent", "--all"):
            with self.subTest(flag=flag):
                result = self.claude_bash(self.main, f"git merge-base {flag} main HEAD")
                self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("git merge-base --bogus main HEAD", "git log --is-ancestor", "kill 12345"):
            with self.subTest(command=command):
                self.assertEqual(self.claude_bash(self.main, command).returncode, 2)

    def test_these_are_refused_there_too(self) -> None:
        for command in (
            "kill -9 -1",
            "kill $!",
            "/bin/kill 12345",
            "mise exec -- /bin/cp a b",
            "mise exec -- $HOME/bash x.sh",
            "yarn cowsay hi",
            "yarn --silent cowsay hi",
            "yarn touch .tmp/x",
            "GIT_SSH_COMMAND=.tmp/x bash -c 'pnpm check'",
            "env GIT_CONFIG_COUNT=1 sh -c 'pnpm check'",
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor pnpm check",
            "GIT_CONFIG_GLOBAL=.tmp/rc make",
            "GIT_SSH_COMMAND=.tmp/x pnpm check",
            "env CURL_HOME=.tmp pnpm check",
            # The same variables, and `PATH`, given to what a runner starts.
            "pnpm exec env GIT_SSH_COMMAND=.tmp/x node x.js",
            "pnpm exec env GIT_CONFIG_COUNT=1 vitest run",
            "pnpm exec env PATH=.tmp node x.js",
            "pnpm exec env -i node x.js",
            "pnpm exec env -S 'node x.js'",
            "pnpm exec env -C / node x.js",
            "pnpm exec env CI=1 node -e 1",
            "pnpm exec env CI=1 deno eval 1",
            "pnpm exec env CI=1 deno node x.js",
            "pnpm exec nice node x.js",
            "npx env CI=1 node x.js",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        # An absolute program is a package these would fetch, not a write.
        for runner in ("npx", "npm exec --", "pnpm dlx"):
            with self.subTest(runner=runner):
                result = self.claude_bash(self.claude, f"{runner} /bin/bash x.sh")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("a bin that is not installed", result.stderr)
        # What the program is given is still confined.
        result = self.claude_bash(self.claude, f"mise exec -- /bin/bash {self.external / 'x.sh'}")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"mutation target {(self.external / 'x.sh').resolve()} is outside", result.stderr)


class RunnerAssignmentsTest(BoundaryFixture):
    """veda#934: a variable before a runner cannot send its writes outside."""

    def verdict(self, command: str) -> tuple[int, str]:
        result = self.claude_bash(self.claude, command)
        return result.returncode, result.stderr

    def test_an_outside_path_is_refused_as_after_pnpm_exec_env(self) -> None:
        out = self.external.resolve()
        for assignment, target in (
            (f"NODE_V8_COVERAGE={out}", out),
            (f"npm_config_store_dir={out}", out),
            (f"TMPDIR={out}", out),
            (f"HOME='{out}'", out),
            (f"GIT_TRACE={out}/t", out / "t"),
            (f"CI=1 TMPDIR={out}", out),
            ("TMPDIR=..", self.claude.resolve().parent),
            ("TMPDIR=~", Path.home().resolve()),
        ):
            for line in (
                "{} pnpm check",
                "{} make",
                "env {} pnpm check",
                "{} bash -c 'pnpm check'",
                "bash -c \"{} pnpm check\"",
                "pnpm exec env {} vitest run",
            ):
                command = line.format(assignment)
                with self.subTest(command=command):
                    code, stderr = self.verdict(command)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(f"mutation target {target} is outside", stderr)

    def test_an_assignment_names_a_path_from_the_folder_it_runs_in(self) -> None:
        self.assertEqual(self.verdict("cd pkg && TMPDIR=../x pnpm check")[0], 0)
        self.assertEqual(self.verdict("cd pkg && TMPDIR=../../x pnpm check")[0], 2)

    def test_what_the_shell_fills_in_is_refused(self) -> None:
        for command in (
            "FOO=$X pnpm check",
            "FOO=`date` make",
            "env FOO=$X pnpm check",
            'A=1 FOO="$X" pnpm check',
            # `env` is given what the shell expands, braces and globs too.
            f"env TMPDIR={{.tmp,{self.external}}} pnpm check",
            "A=1 env DEBUG=* pnpm test",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("mutation targets could not be resolved", stderr)

    def test_a_steering_git_variable_is_refused_before_any_runner(self) -> None:
        for name in (
            "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS", "GIT_PROXY_COMMAND",
            "GIT_EXTERNAL_DIFF", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR", "GIT_DIR", "GIT_WORK_TREE",
            "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "CURL_HOME",
        ):
            with self.subTest(name=name):
                self.assertFalse(MODULE.runner_prefix_is_inert(["CI=1", f"{name}=x"]))
                self.assertTrue(MODULE.runner_prefix_is_inert([f"MY_{name}=x", name]))
        self.assertTrue(MODULE.runner_prefix_is_inert(["GIT_SSHX=x", "GIT_DIRECTORY=x", "GIT_SHA=x"]))
        for command in ("GIT_SSH=.tmp/x pnpm check", "env GIT_DIR=.git make", "GIT_ASKPASS=x bash -c 'pnpm check'"):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("mutation targets could not be resolved", stderr)

    def test_harmless_assignments_run(self) -> None:
        for command in (
            "CI=1 pnpm test",
            "DEBUG=* pnpm test",
            "A=1 X={a,/b} pnpm test",
            "env 'DEBUG=*' pnpm test",
            "FILES=src/*.ts pnpm test",
            "X='$HOME' make",
            "GIT_SHA=abc123 make",
            "GIT_TRACE=1 pnpm install",
            "GIT_EDITOR=true GIT_SEQUENCE_EDITOR=: GIT_PAGER=cat pnpm check",
            "TMPDIR=.tmp/scratch pnpm check",
            "DATABASE_URL=postgres://localhost/x?schema=public pnpm test",
            "GH_TOKEN=$X gh pr create -t x -b y",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 0, stderr)

    def test_a_plain_word_hides_nothing(self) -> None:
        self.assertIsNone(MODULE.assigned_paths(["TMPDIR=$X"], self.claude))
        self.assertEqual(MODULE.assigned_paths(["DEBUG=1", "env", "-u", "/x"], self.claude), [])

    def test_a_session_folder_may_be_named(self) -> None:
        space = self.external.resolve()
        for prefix, expected in (([f"TMPDIR={space}/t"], []), (["TMPDIR=/elsewhere"], [Path("/elsewhere")])):
            with self.subTest(prefix=prefix):
                self.assertEqual(MODULE.assigned_paths(prefix, self.claude, (space,)), expected)

    def test_yarn_options_before_the_command(self) -> None:
        for command in (
            "yarn --immutable-cache",
            "yarn --flat",
            "yarn --modules-folder vendor",
            "yarn --emoji false install",
            "yarn --emoji",
            "yarn -W add x",
            "yarn --cwd=pkg --modules-folder vendor install",
            "yarn --production --silent install",
            "yarn install --emoji --cwd pkg",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 0, stderr)
        for command in (
            "yarn --flat cowsay",
            "yarn --modules-folder vendor cowsay",
            # `add` is the folder here, and `cowsay` the bin.
            "yarn --emoji --modules-folder add cowsay",
            # The file can name the yarn to run.
            "yarn --use-yarnrc .tmp/rc install",
            "yarn --cwd",
            "yarn install --cwd",
            "yarn install --modules-folder",
            "yarn install --modules-folder $X",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("mutation targets could not be resolved", stderr)

    def test_a_folder_yarn_names_stays_inside(self) -> None:
        out = self.external.resolve()
        (self.claude / "away").symlink_to(out)
        (self.claude / "pkg" / "far").symlink_to(out)
        for option in (
            "--cache-folder", "--global-folder", "--link-folder", "--modules-folder", "--preferred-cache-folder",
            "--cwd",
        ):
            for named in (f"{option} {out}", f"{option}={out}", f"{option} away", f"{option}=away"):
                for command in (f"yarn {named} install", f"yarn install {named}"):
                    with self.subTest(command=command):
                        code, stderr = self.verdict(command)
                        self.assertEqual(code, 2, stderr)
                        self.assertIn(f"mutation target {out} is outside", stderr)
        # Yarn reads the folder from `--cwd`'s.
        code, stderr = self.verdict("yarn --cwd pkg --modules-folder far install")
        self.assertEqual(code, 2, stderr)
        self.assertIn(f"mutation target {out} is outside", stderr)


# Runs the guard as `invoke` does, with the user lookup the test gives in
# argv[1]: a JSON map of user names to home folders, where "*" answers any
# other name and a null one is a user this machine lacks.
LOOKUP_LAUNCHER = """
import json, pwd, runpy, sys
homes = json.loads(sys.argv[1])
def getpwnam(name):
    home = homes.get(name, homes["*"])
    if home is None:
        raise KeyError(name)
    return pwd.struct_passwd((name, "x", 4321, 20, "", home, "/bin/sh"))
pwd.getpwnam = getpwnam
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class TildeAndNullValuesTest(BoundaryFixture):
    """veda#937: a `~` or /dev/null value before a runner gets the right
    verdict, and no `~` makes the guard fail."""

    def verdict(self, command: str, cwd: Path | None = None) -> tuple[int, str]:
        # `user` lives outside the worktree; `nosuchuser` is no user; every
        # other name has a home inside the worktree, so only the guard's own
        # reading refuses `~-` and the directory stack.
        homes = {"user": str(self.external), "nosuchuser": None, "*": str(self.claude / "home")}
        payload = {"cwd": str(cwd or self.claude), "tool_name": "Bash", "tool_input": {"command": command}}
        result = subprocess.run(
            [sys.executable, "-c", LOOKUP_LAUNCHER, json.dumps(homes), str(ADAPTER_PATH)],
            input=json.dumps(payload),
            cwd=outside(self),
            capture_output=True,
            text=True,
            check=False,
            env=hermetic_git_env(),
        )
        self.assertNotIn("ownership guard failed", result.stderr)
        self.assertNotIn("Could not determine home directory", result.stderr)
        return result.returncode, result.stderr

    def test_another_users_home_is_outside(self) -> None:
        out = self.external.resolve()
        for command in (
            "TMPDIR=~user pnpm check",
            "HOME=~user make",
            "env TMPDIR=~user pnpm check",
            "TMPDIR=~user/x pnpm check",
            "pnpm check ~user",
            f"if TMPDIR={out} pnpm check; then echo ok; fi",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn(f"mutation target {out}", stderr)
                self.assertIn("is outside", stderr)

    def test_a_folder_the_guard_cannot_know_is_refused(self) -> None:
        for command in (
            "TMPDIR=~- pnpm check",
            "TMPDIR=~-/x pnpm check",
            "TMPDIR=~+1 pnpm check",
            "TMPDIR=~-1/x pnpm check",
            "X=~nosuchuser/x make",
            "pnpm check ~nosuchuser",
            # The shell expands a `~` right after a `:`, and the value is
            # read as one path.
            "X=a:~user/b make",
            # A quoted character in the prefix keeps the shell from
            # expanding it; the guard does not read that either.
            "X=~'user'/x make",
            "if env DEBUG=* pnpm test; then echo ok; fi",
            "env X=a$Y pnpm check",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("mutation targets could not be resolved", stderr)

    def test_the_working_folder_is_inside(self) -> None:
        for command, cwd in (
            ("TMPDIR=~+/x pnpm check", None),
            ("pnpm check ~+/x", None),
            ("TMPDIR=~+ pnpm check", None),
            ("cd pkg && TMPDIR=~+/../x pnpm check", None),
            ("TMPDIR=~+/../x pnpm check", self.claude / "pkg"),
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command, cwd)
                self.assertEqual(code, 0, stderr)
        # `~+` is the shell's folder, not the one pnpm runs a package in.
        above = (self.claude / "..").resolve()
        for command in (
            "cd pkg && TMPDIR=~+/../../x pnpm check",
            "pnpm --dir pkg exec vitest ~+/../x",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn(f"mutation target {above}", stderr)

    def test_values_that_write_nothing_outside_run(self) -> None:
        for command in (
            "npm_config_userconfig=/dev/null npm ci",
            "GIT_TRACE=/dev/null pnpm install",
            "env GIT_TRACE=/dev/null pnpm install",
            "GIT_TRACE='/dev/null' TMPDIR=.tmp/x pnpm install",
            "URL=https://example.com/~user/x pnpm test",
            "env URL=https://example.com/~user/x pnpm test",
            "X=a~b make",
            "TMPDIR=a~/b pnpm check",
            "X='~user' make",
            "if DEBUG=* pnpm test; then echo ok; fi",
            "if true; then DEBUG=* pnpm test; fi",
            "while true; do DEBUG=* pnpm test; done",
        ):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 0, stderr)

    def test_only_null_itself_passes(self) -> None:
        for command in ("X=/dev/null/../x make", "X=/dev/nul make", "pnpm check /dev/null"):
            with self.subTest(command=command):
                code, stderr = self.verdict(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("is outside", stderr)

    def test_tilde_folders(self) -> None:
        base = Path(self.temporary.name).resolve()
        homes = {"user": str(base / "user"), "relative": "home", "-": str(base), "+1": str(base)}

        def lookup(name: str) -> object:
            if name not in homes:
                raise KeyError(name)
            return mock.Mock(pw_dir=homes[name])

        with mock.patch.object(MODULE.pwd, "getpwnam", lookup):
            for name, shell_cwd, folder in (
                ("user", None, str(base / "user")),
                ("relative", None, None),
                ("missing", None, None),
                ("+", base, str(base)),
                ("+", None, None),
                ("-", base, None),
                ("+1", base, None),
            ):
                with self.subTest(name=name, shell_cwd=shell_cwd):
                    self.assertEqual(MODULE.tilde_folder(name, shell_cwd), folder)
            with mock.patch.object(MODULE.os.path, "expanduser", return_value="~"):
                self.assertIsNone(MODULE.tilde_folder("", base))
            with mock.patch.object(MODULE.os.path, "expanduser", return_value="/home/me"):
                self.assertEqual(MODULE.tilde_folder("", base), "/home/me")
            for word, shell_cwd, path in (
                ("~user/a", None, base / "user/a"),
                ("~user", None, base / "user"),
                ("~+/a", base, base / "a"),
                ("~+/a", None, None),
                ("~user/a~b", None, None),
                (MODULE.ShellWord("~user/a~b", (False,) * 7 + (True, False)), None, base / "user/a~b"),
                (MODULE.ShellWord("~user", (False, False, True, False, False)), None, None),
                (MODULE.ShellWord("~user", (True,) + (False,) * 4), None, base / "~user"),
                (MODULE.ShellWord("a~b", (False, True, False)), None, base / "a~b"),
            ):
                with self.subTest(word=word, shell_cwd=shell_cwd):
                    self.assertEqual(MODULE.resolve_shell_path(word, base, shell_cwd=shell_cwd), path)

    def test_assigned_values(self) -> None:
        base = Path(self.temporary.name).resolve()
        for prefix, paths in (
            (["X=/dev/null"], []),
            (["X=/dev/null", "Y=a/b"], [base / "a/b"]),
            (["if", "X=a/b"], [base / "a/b"]),
            (["then", "X=*"], []),
            (["if", "env", "X=*"], None),
            (["X=https://h/~u/x"], [base / "https:/h/~u/x"]),
            (["X=a/~b"], [base / "a/~b"]),
            (["X=a:~b"], None),
            (["X=a=~b/c"], None),
            (["X=a:b~c/d"], [base / "a:b~c/d"]),
            (["X=~+/a"], [base / "a"]),
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(MODULE.assigned_paths(prefix, base), paths)


class WorktreeBoundaryTest(BoundaryFixture):
    def test_classifies_all_checkout_types(self) -> None:
        main_state = MODULE.checkout_state(self.main)
        claude_state = MODULE.checkout_state(self.claude)
        manual_state = MODULE.checkout_state(self.manual)
        assert main_state and claude_state and manual_state
        primary = self.main.resolve()
        self.assertEqual(main_state, (primary, False, primary))
        self.assertEqual(claude_state, (self.claude.resolve(), True, primary))
        self.assertEqual(manual_state, (self.manual.resolve(), True, primary))
        self.assertFalse(MODULE.is_claude_managed(self.main, self.main))
        self.assertTrue(MODULE.is_claude_managed(self.claude, self.main))
        self.assertFalse(MODULE.is_claude_managed(self.manual, self.main))

    def test_checkout_state_reads_one_line_per_path_or_nothing(self) -> None:
        """The three paths come from one rev-parse.

        Its answer is read only when it is exactly three non-empty lines; any
        other shape is no answer, which every caller turns into a denial. This
        is the git path, which the file reader hands every layout it does not
        model.
        """

        expected = (self.claude.resolve(), True, self.main.resolve())
        self.assertEqual(MODULE.checkout_state_from_git(self.claude), expected)
        real = MODULE.run_git_all
        paths, listing = real([(self.claude, probe) for probe in MODULE.CHECKOUT_PROBES])
        assert paths and listing
        lines = paths.splitlines()
        for shape, answer in (
            ("two lines", "\n".join(lines[:2])),
            ("four lines", "\n".join([*lines, lines[0]])),
            ("an empty line", "\n".join([lines[0], "", lines[2]])),
        ):
            with self.subTest(shape=shape):
                MODULE.run_git_all = lambda calls, _answer=answer: [_answer, listing]
                try:
                    self.assertIsNone(MODULE.checkout_state_from_git(self.claude))
                finally:
                    MODULE.run_git_all = real

    def test_files_answer_as_git_does_without_starting_git(self) -> None:
        """The checkout read from git's files is git's own answer.

        Git is made to fail if started, so each case also proves the file
        reader settled it: a layout quietly handed back to git would not be
        faster, and a repository may run with per-worktree config.
        """

        (self.main / "sub").mkdir()
        (self.claude / "sub").mkdir()
        (self.external / "into-claude").symlink_to(self.claude, target_is_directory=True)
        git(self.main, "config", "extensions.worktreeConfig", "true")
        git(self.claude, "config", "--worktree", "core.untrackedCache", "true")
        places = (
            self.main,
            self.main / "sub",
            self.claude,
            self.claude / "sub",
            self.manual,
            self.external,
            self.external / "into-claude",
        )
        expected = {place: MODULE.checkout_state_from_git(place) for place in places}
        self.assertIsNone(expected[self.external])
        self.assertEqual(expected[self.claude], (self.claude.resolve(), True, self.main.resolve()))
        with mock.patch.object(MODULE, "run_git_all", side_effect=AssertionError("git started")):
            for place in places:
                with self.subTest(place=str(place)):
                    self.assertEqual(MODULE.checkout_state(place), expected[place])

    def test_layouts_the_files_do_not_model_go_to_git(self) -> None:
        """Each of these raises GitMustAnswer, and the guard then asks git."""

        bare = self.external / "bare.git"
        git(self.external, "init", "-q", "--bare", str(bare))
        through_bare = self.external / "through-bare"
        through_bare.mkdir()
        (through_bare / ".git").write_text(f"gitdir: {bare}\n", encoding="utf-8")
        garbled = self.external / "garbled"
        garbled.mkdir()
        (garbled / ".git").write_text("not a pointer\n", encoding="utf-8")
        linked = self.external / "linked"
        linked.mkdir()
        (linked / ".git").symlink_to(self.main / ".git", target_is_directory=True)
        cases = {
            "a git dir itself": self.main / ".git",
            "inside a linked worktree's git dir": self.main / ".git" / "worktrees" / "claude-task",
            "a bare repository's work tree": through_bare,
            "a .git file naming no git dir": garbled,
            "a symlinked .git": linked,
            "a missing directory": self.external / "missing",
        }
        for name, place in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(MODULE.GitMustAnswer):
                    MODULE.checkout_from_files(place)
                if place.is_dir():
                    self.assertEqual(
                        MODULE.checkout_state(place), MODULE.checkout_state_from_git(place)
                    )
        for name, key, value in (
            ("core.worktree", "core.worktree", str(self.external)),
            ("an include", "include.path", os.devnull),
            ("an unknown extension", "extensions.frobnicate", "true"),
        ):
            with self.subTest(config=name):
                git(self.main, "config", key, value)
                try:
                    with self.assertRaises(MODULE.GitMustAnswer):
                        MODULE.checkout_from_files(self.claude)
                    self.assertEqual(
                        MODULE.checkout_state(self.claude),
                        MODULE.checkout_state_from_git(self.claude),
                    )
                finally:
                    git(self.main, "config", "--unset", key)
        with self.subTest(case="owned by another user"):
            with mock.patch.object(MODULE.os, "geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(MODULE.GitMustAnswer):
                    MODULE.checkout_from_files(self.claude)

    def test_config_reader_moves_only_on_keys_that_move_the_checkout(self) -> None:
        config = self.external / "config"
        moves = {
            "core.worktree": "[core]\n\tworktree = /elsewhere\n",
            "core.bare true": "[core]\n\tbare = true\n",
            "core.bare as a bare key": "[core]\n\tbare\n",
            "a key on the header line": "[core] worktree = /elsewhere\n",
            "a comment after the header": "[core] # set below\n\tworktree = /elsewhere\n",
            "a comment hard after the header": "[ core ];x\n\tworktree = /elsewhere\n",
            "the old [core.sub] spelling": "[Core.sub]\n\tWorkTree = /elsewhere\n",
            "an include": '[includeIf "gitdir:/x/"]\n\tpath = y\n',
            "a continued line": "[core]\n\tbare = fa\\\nlse\n",
            "an unclosed header": "[core\n",
            "an empty header": "[]\n\tworktree = /elsewhere\n",
            "a blank header": "[ ]\n",
            "format 2": "[core]\n\trepositoryformatversion = 2\n",
            "an unknown extension": "[extensions]\n\tfrobnicate = true\n",
        }
        stays = {
            "an ordinary repository's shape": (
                "[core]\n\trepositoryformatversion = 1\n\tbare = false\n"
                '[extensions]\n\tworktreeConfig = true\n[branch "claude/worktree-x"]\n'
                "\tremote = origin\n"
            ),
            "a worktree key in another section": '[remote "worktree"]\n\tworktree = /x\n',
            "bare false with a comment": "[core]\n\tbare = false ; set by init\n",
            "comments and blank lines": "# [core]\n; worktree = /x\n\n[core]\n",
        }
        for name, text in moves.items():
            with self.subTest(moves=name):
                config.write_text(text, encoding="utf-8")
                with self.assertRaises(MODULE.GitMustAnswer):
                    MODULE.check_repository_config(config)
        for name, text in stays.items():
            with self.subTest(stays=name):
                config.write_text(text, encoding="utf-8")
                MODULE.check_repository_config(config)
        config.unlink()
        MODULE.check_repository_config(config)
        # A FIFO or device at a git path is refused before reading (a FIFO
        # would block forever). The null device reads empty, so only the
        # regular-file check can refuse it.
        with self.assertRaises(MODULE.GitMustAnswer):
            MODULE.check_repository_config(Path(os.devnull))

    def test_parallel_probes_reap_earlier_starts_when_one_fails(self) -> None:
        """A failed launch must not leave the probes already started behind."""

        class Started:
            def __init__(self, exited: bool) -> None:
                self.exited = exited
                self.events: list[str] = []

            def kill(self) -> None:
                self.events.append("kill")
                if self.exited:
                    raise ProcessLookupError

            def communicate(self) -> tuple[str, str]:
                self.events.append("communicate")
                return "", ""

        for exited in (False, True):
            with self.subTest(exited=exited):
                running, still_running = Started(exited), Started(False)
                launches = iter((running, still_running, OSError("no such directory")))

                def launch(*_args, **_kwargs) -> Started:
                    outcome = next(launches)
                    if isinstance(outcome, OSError):
                        raise outcome
                    return outcome

                with mock.patch.object(MODULE.subprocess, "Popen", launch):
                    with self.assertRaisesRegex(OSError, "no such directory"):
                        MODULE.run_git_all(
                            [(self.claude, ("rev-parse",))] * 2
                            + [(self.claude, ("status",))]
                        )
                # An already-exited probe is still reaped, and so is every later one.
                self.assertEqual(running.events, ["kill", "communicate"])
                self.assertEqual(still_running.events, ["kill", "communicate"])

    def test_unresolvable_checkout_denial_quotes_git(self) -> None:
        """A broken git must not present as a worktree-ownership problem.

        This denial fires for every Bash, Edit and Write call, so when git
        fails for an unrelated reason -- an unaccepted Xcode licence exits 69
        before git does any work -- a session reads "cannot determine this
        session's repository checkout" as an ownership fault and goes looking
        for the wrong thing. `run_git` had git's own message on stderr and
        dropped it.
        """

        # Negative control, `checkout_failure` reverted to `return ""`:
        #   AssertionError: 'not a git repository' not found in ''
        # This is the assertion defending the fix -- it observes git's own text,
        # which is exactly what the old paraphrase discarded. Confirmed.
        self.assertIn("not a git repository", MODULE.checkout_failure(self.external))
        adapter = ADAPTER_PATH
        result = subprocess.run(
            [sys.executable, str(adapter)],
            input=json.dumps(
                {
                    "cwd": str(self.external),
                    "tool_name": "Bash",
                    "tool_input": {"command": "touch x"},
                }
            ),
            cwd=outside(self), capture_output=True, text=True, check=False,
            env=hermetic_git_env(),
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("cannot determine this session's repository", result.stderr)
        self.assertIn("not a git repository", result.stderr)

        # A LATER probe failing must not be reported as the first one's
        # successful output. Found in review: re-running only
        # `rev-parse --show-toplevel` meant stdout — the resolved repository
        # path — became the "failure reason", recreating exactly the confusion
        # this function removes. Every probe is named so the message can never
        # be a path.
        for index, probe in enumerate(MODULE.CHECKOUT_PROBES):
            with self.subTest(failing_probe=" ".join(probe)):
                real = MODULE.run_git_result

                def only_this_one_fails(cwd, *args, _index=index, _real=real):
                    if list(args) == list(MODULE.CHECKOUT_PROBES[_index]):
                        return subprocess.CompletedProcess(
                            args=["git", *args], returncode=128,
                            stdout="", stderr="fatal: probe %d is broken\n" % _index,
                        )
                    return _real(cwd, *args)

                MODULE.run_git_result = only_this_one_fails
                try:
                    message = MODULE.checkout_failure(self.claude)
                finally:
                    MODULE.run_git_result = real
                self.assertIn(f"probe {index} is broken", message)
                self.assertIn(" ".join(probe), message)
                self.assertNotIn(str(self.claude), message)

    def test_a_shell_in_no_repository_still_reads_and_returns(self) -> None:
        """veda#335: a shell Claude Code left in a folder no repository holds
        runs proven reads, the `cd` back among them, and nothing else."""

        (self.external / "notes.md").write_text("x\n", encoding="utf-8")
        for command in (
            f"cd {self.claude}",
            f"cd '{self.claude}' && pwd",
            f"cd {self.main}",
            "cat *.md",
            "ls",
            "pwd",
        ):
            with self.subTest(read=command):
                result = self.claude_bash(self.external, command)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        for label, result in (
            ("touch", self.claude_bash(self.external, "touch x")),
            ("cd back, then write", self.claude_bash(self.external, f"cd {self.claude} && touch x")),
            ("write into the worktree", self.claude_bash(self.external, f"touch {self.claude}/x")),
            ("unproven", self.claude_bash(self.external, "pnpm check")),
            ("Write", self.invoke(self.external, tool_input={"file_path": str(self.claude / "x"), "content": "x\n"})),
            ("Edit", self.invoke(
                self.external,
                tool_name="Edit",
                tool_input={"file_path": str(self.claude / "x"), "old_string": "a", "new_string": "b"},
            )),
        ):
            with self.subTest(refused=label):
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("cannot determine this session's repository checkout", result.stderr)
                self.assertIn("not a git repository", result.stderr)
                self.assertIn(f"The shell is in {self.external.resolve()}; reads still run", result.stderr)
                self.assertIn("run `cd <your worktree>` alone to return", result.stderr)

    def test_quoted_commands_preserve_the_boundary(self) -> None:
        owned = self.claude
        (owned / "escape").symlink_to(self.external, target_is_directory=True)
        allowed = (
            "gh api graphql -f query='mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}'",
            "gh api 'repos/{owner}/{repo}/pulls/404'",
            'echo "a > b"',
            "grep -n pattern file",
            "bash -c 'ls'",
            'touch "line\nname"',
            "touch './{literal}'",
            "echo '$(literal)'",
            "ONE=a TWO='b' grep -n pattern file",
            "! true",
            "noglob ls",
        )
        denied = (
            "tar -cf archive.tar *",
            "tar -cf archive.tar dist/*",
            'gh api graphql -f query="mutation($id)"',
            "echo hi > /etc/x",
            "python3 scripts/task.py",
            "python3 scripts/worktree.py retire --pr 404 --help",
            "python3 -c 'pass'",
            "python3 /outside/worktree/script.py",
            "/usr/bin/python3 script.py",
            f"touch '{self.external}/{{literal}}'",
            "touch 'escape/{literal}'",
            f"sh -c 'touch {self.external}/result'",
            "sh -c 'echo $(touch outside)'",
            "./grep -n pattern file",
            "PATH=./bin grep -n pattern file",
            "'NAME=value'",
            "NAME''=value",
            "''if",
            "command NAME=value",
            "exec NAME=value",
            "command if",
            '"!" true',
            "!'' true",
            "command ! true",
            "exec ! true",
            "env ! true",
            '"noglob" true',
            "noglob'' true",
            r"no\glob true",
            "command noglob true",
            "exec noglob true",
            "env noglob true",
        )
        for command, expected in [(value, 0) for value in allowed] + [(value, 2) for value in denied]:
            with self.subTest(command=command):
                result = self.claude_bash(owned, command)
                self.assertEqual(result.returncode, expected, result.stderr)
        # An empty target list must not permit execution from an unowned
        # checkout, and syntax failure must never become an empty success.
        for cwd in (self.main, self.manual):
            result = self.claude_bash(cwd, "bash -c 'ls'")
            self.assertEqual(result.returncode, 2, result.stderr)
        result = self.claude_bash(owned, "bash -c 'echo >'")
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_shared_documents_require_the_expected_worktree_link(self) -> None:
        shared = self.main / ".local"
        shared.mkdir()
        target = shared / "audits" / "run.md"
        self.assertFalse(MODULE.is_session_target(target, self.claude, self.main))
        (self.claude / ".local").symlink_to(shared, target_is_directory=True)
        self.assertTrue(MODULE.is_session_target(target, self.claude, self.main))
        self.assertFalse(MODULE.is_session_target(self.main / "tracked.txt", self.claude, self.main))
        self.assertFalse(MODULE.is_session_target(self.manual / "tracked.txt", self.claude, self.main))
        (self.claude / ".local").unlink()
        (self.claude / ".local").symlink_to(self.main, target_is_directory=True)
        self.assertFalse(MODULE.is_session_target(target, self.claude, self.main))

    def test_shared_document_exception_requires_real_directory(self) -> None:
        shared = self.main / ".local"
        root = self.claude
        (root / ".local").symlink_to(shared, target_is_directory=True)
        for state in ("absent", "file", "symlink", "directory"):
            if state == "file":
                shared.write_text("not a directory")
            elif state == "symlink":
                shared.unlink()
                shared.symlink_to(self.external, target_is_directory=True)
            elif state == "directory":
                shared.unlink()
                shared.mkdir()
            with self.subTest(state=state):
                # Target the exception root itself: a regular file cannot
                # hide behind an impossible child path in this regression.
                result = self.claude_bash(root, 'touch .local')
                self.assertEqual(result.returncode, 0 if state == "directory" else 2, result.stderr)
                edit = self.invoke(root, tool_input={"file_path": str(root / ".local")})
                self.assertEqual(edit.returncode, 0 if state == "directory" else 2, edit.stderr)

    def test_git_output_destinations_are_confined(self) -> None:
        owned = self.claude
        nested = owned / "nested"
        nested.mkdir()
        for verb in ("diff", "show", "log"):
            for separator in ("=", " "):
                for cwd, destination, expected in (
                    (owned, "result with spaces.patch", 0),
                    (owned, str(self.external / "outside.patch"), 2),
                    (owned, os.path.relpath(self.external / "outside.patch", owned), 2),
                    (self.main, "outside.patch", 2),
                    (self.manual, "outside.patch", 2),
                ):
                    command = f'git {verb} --output{separator}"{destination}"'
                    with self.subTest(command=command, cwd=cwd):
                        result = self.claude_bash(cwd, command)
                        self.assertEqual(result.returncode, expected, result.stderr)
            for destination, expected in (("result.patch", 0), ("../../../../outside.patch", 2)):
                command = f'git -C nested -C .. {verb} --output="{destination}"'
                with self.subTest(command=command):
                    result = self.claude_bash(owned, command)
                    self.assertEqual(result.returncode, expected, result.stderr)
            # Resolving -C twice would put this output inside owned/nested
            # and accidentally allow the actual outside-owned destination.
            command = f'git -C nested {verb} --output=../../outside.patch'
            result = self.claude_bash(owned, command)
            self.assertEqual(result.returncode, 2, result.stderr)

    def test_git_output_elsewhere_is_refused_on_every_subcommand(self) -> None:
        """`--output` writes a file on more subcommands than READ_GIT lists:
        diff-files, diff-index, range-diff, shortlog, whatchanged,
        format-patch, reflog and stash show all take it. Each once counted
        only its folder."""
        outside = self.external / "outside.patch"
        nested = self.claude / "nested"
        nested.mkdir()
        relative = os.path.relpath(outside, nested)
        for command in (
            f"git diff-files --output={outside}",
            f"git diff-files --output {outside}",
            f"git diff-files --output='{outside}'",
            f"git diff-index --output={outside} HEAD",
            f"git range-diff HEAD~2..HEAD~1 HEAD~1..HEAD --output={outside}",
            f"git shortlog -1 HEAD --output={outside}",
            f"git whatchanged --i-still-use-this -1 --output={outside}",
            f"git format-patch -1 --output={outside}",
            f"git reflog -1 --output={outside}",
            f"git stash show --output={outside}",
            f"git -C nested diff-files --output={relative}",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        # Git 2.54 rejects these as ambiguous with --output-indicator-*; an
        # older or newer Git might not, so they stay unproven.
        for command in (
            "git diff-files --outpu=x",
            "git shortlog --out x",
            "git format-patch -1 --o=x",
            "git diff-files --output",
            "git diff-files --output=",
            "git diff-files --output --stat",
            'git diff-files --output="$HOME/x"',
            "git diff-files --output=$X",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git diff-files --output=inside.patch",
            "git -C nested format-patch -1 --output=../inside.patch",
            "git shortlog -sn",
            "git format-patch -1 -o .tmp",
            "git format-patch -1 --output-directory .tmp",
            "git range-diff --output-indicator-new=+ HEAD~2..HEAD~1 HEAD~1..HEAD",
            "git rebase --onto main HEAD~1",
            "git commit -m x",
            "git diff-files -- --output=x",
            f"git diff-files -- --output={outside}",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(outside.exists())

    def test_git_destination_operands_elsewhere_are_refused(self) -> None:
        """format-patch, archive, bundle, clone and init name what they
        write with `-o`, `--output-directory`, `--output` or a positional
        operand, not only git's diff option `--output`. Git 2.54 writes each
        of these; each once counted only its folder."""
        outside = self.external / "out"
        nested = self.claude / "nested"
        nested.mkdir()
        relative = os.path.relpath(outside, nested)
        # A push is placed through its remote's URL.
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        for command in (
            f"git format-patch -1 -o {outside}",
            f"git format-patch -1 -o{outside}",
            f"git format-patch -1 -o '{outside}'",
            f"git format-patch -1 --output-directory {outside}",
            f"git format-patch -1 --output-directory={outside}",
            f"git format-patch -o {outside} -1",
            f"git format-patch -1 -o .tmp -o {outside}",
            # `--subject-prefix` takes the `--` as its value; git writes.
            f"git format-patch -1 --subject-prefix -- -o {outside}",
            f"git format-patch -1 --to -- --output-directory {outside}",
            f"git format-patch -1 --subject-prefix -- --output={outside}",
            f"git archive -o {outside} HEAD",
            f"git archive -o{outside} HEAD",
            f"git archive HEAD -o {outside}",
            f"git archive --format=tar --prefix x/ -o {outside} HEAD",
            f"git archive --output={outside} HEAD",
            f"git archive --output {outside} HEAD",
            f"git bundle create {outside} HEAD",
            f"git bundle create -q --version 2 {outside} HEAD",
            f"git bundle create --version=2 {outside} HEAD",
            f"git clone . {outside}",
            f"git clone -q . {outside}",
            f"git clone -qn --depth 1 -b main . {outside}",
            f"git clone -o upstream . {outside}",
            f"git clone . {outside} --bare",
            f"git clone -- . {outside}",
            f"git clone --separate-git-dir={outside} . .tmp/copy",
            f"git clone --separate-git-dir {outside} . .tmp/copy",
            f"git init {outside}",
            f"git init -q {outside}",
            f"git init --bare -b main {outside}",
            f"git init --shared {outside}",
            f"git init -- {outside}",
            f"git init --separate-git-dir {outside} .tmp/repo",
            f"git -C nested init {relative}",
            f"git -C nested archive -o {relative} HEAD",
            f"git -C {self.external} init",
            f"git -C {self.external} clone {self.claude}",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        # What the readers cannot place stays unproven.
        for command in (
            "git format-patch -1 -o",
            "git format-patch -1 -o --stdout",
            "git format-patch -1 --output-directory",
            "git format-patch -1 --output-dir=x",
            "git format-patch -1 --output-d x",
            "git format-patch -1 -ko x",
            'git format-patch -1 -o "$HOME/x"',
            "git archive -o",
            "git archive -lo x HEAD",
            "git bundle create",
            "git bundle create --unknown x HEAD",
            "git bundle create -- x HEAD",
            "git clone --sep=x . .tmp/copy",
            "git clone --template=.tmp/t . .tmp/copy",
            "git clone -c core.x=y . .tmp/copy",
            "git clone -u .tmp/x.sh . .tmp/copy",
            "git clone -qx . .tmp/copy",
            "git clone --bare=x . .tmp/copy",
            "git clone --branch",
            "git clone -b",
            "git clone . .tmp/copy extra",
            "git init .tmp/a .tmp/b",
            "git init --sep=x .tmp/repo",
            "git init --template .tmp/t .tmp/repo",
            "git init --initial-branch",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git format-patch -1 -o .tmp",
            "git format-patch -1 -o.tmp",
            "git format-patch -1 --output-directory=.tmp",
            "git format-patch -1 --output-indicator-new=+ -o .tmp",
            f"git format-patch -1 -o .tmp -- {outside}",
            "git -C nested format-patch -1 -o ../.tmp",
            "git archive -o .tmp/x.tar HEAD",
            "git archive --format=tar -o .tmp/x.tar HEAD",
            "git bundle create .tmp/x.bundle HEAD",
            "git bundle create -q .tmp/x.bundle --all",
            "git bundle verify .tmp/x.bundle",
            "git clone . .tmp/copy",
            f"git clone {self.external} .tmp/copy",
            "git clone --bare --depth=1 . .tmp/copy",
            "git clone --recurse-submodules=docs . .tmp/copy",
            "git -C .tmp clone ..",
            "git init .tmp/repo",
            "git init -q --bare --initial-branch=main .tmp/repo",
            "git init --shared=group .tmp/repo",
            "git init",
            "git grep -o guard",
            "git push -o ci.skip origin HEAD",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(outside.exists())

    def test_git_more_destinations_elsewhere_are_refused(self) -> None:
        """bugreport, diagnose, index-pack, config and checkout-index name
        what they write their own way; a global option that takes the next
        word once moved which word was read as the subcommand. Git 2.54
        writes each of these (#179); each once counted only its folder."""
        outside = self.external / "out"
        nested = self.claude / "nested"
        nested.mkdir()
        relative = os.path.relpath(outside, nested)
        # checkout-index resolves --prefix from the top of the work tree.
        top_relative = os.path.relpath(outside, self.claude)
        for command in (
            f"git bugreport -o {outside}",
            f"git bugreport -o{outside}",
            f"git bugreport --output-directory {outside}",
            f"git bugreport --output-directory={outside}",
            f"git bugreport --output {outside}",
            f"git bugreport -s x -o {outside}",
            f"git bugreport -sx -o{outside}",
            f"git bugreport --suffix -- -o {outside}",
            # After a swallowed `--`, git still takes abbreviations.
            f"git bugreport --suffix -- --output {outside}",
            f"git bugreport --suffix -- --o={outside}",
            f"git bugreport --suffix -- --outp {outside}",
            f"git bugreport --output-d={outside}",
            f"git diagnose --suffix -- --output {outside}",
            f"git diagnose --suffix -- --o={outside}",
            f"git bugreport --no-diagnose -o {outside}",
            f"git -C nested bugreport -o {relative}",
            f"git diagnose -o {outside}",
            f"git diagnose -o{outside}",
            f"git diagnose --output-directory={outside}",
            f"git diagnose --mode=stats -s x -o {outside}",
            f"git diagnose --suffix -- -o {outside}",
            f"git index-pack -o {outside}/x.idx x.pack",
            f"git index-pack x.pack -o {outside}/x.idx",
            f"git index-pack {outside}/x.pack",
            f"git index-pack --stdin {outside}/x.pack",
            f"git index-pack --progress-title x -o {outside}/x.idx x.pack",
            f"git index-pack --keep -o {outside}/x.idx x.pack",
            f"git -C nested index-pack -o {relative}/x.idx x.pack",
            f"git config -f {outside}/x core.x y",
            f"git config -f{outside}/x core.x y",
            f"git config --file {outside}/x core.x y",
            f"git config --file={outside}/x core.x y",
            f"git config --fil={outside}/x core.x y",
            f"git config -zf {outside}/x core.x y",
            f"git config --type=bool -f {outside}/x core.x true",
            f"git config -f {outside}/x --add core.x y",
            f"git config -f {outside}/x --replace-all core.x y",
            f"git config -f {outside}/x --unset core.x",
            f"git config --file {outside}/x -- core.x y",
            f"git config --comment -- -f {outside}/x core.x y",
            f"git config set -f {outside}/x core.x y",
            f"git -C nested config -f {relative}/x core.x y",
            f"git checkout-index -a --prefix={outside}/",
            f"git checkout-index -a --prefix {outside}/",
            f"git checkout-index -a --pre={outside}/",
            f"git checkout-index --prefix={outside}/ tracked.txt",
            f"git checkout-index -af --prefix={outside}/",
            f"git checkout-index --prefix={outside}/ -- tracked.txt",
            f"git checkout-index -a --prefix={top_relative}/",
            # Resolved from nested, ../x/ would be inside the worktree.
            "git -C nested checkout-index --prefix=../x/ ../tracked.txt",
            f"git -C nested checkout-index -a --prefix={top_relative}/",
            f"git --namespace x init {outside}",
            f"git --attr-source HEAD bugreport -o {outside}",
            f"git --no-advice bugreport -o {outside}",
            f"git --bare bugreport -o {outside}",
            f"git -p bugreport -o {outside}",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        # What the readers cannot place stays unproven. Git 2.54 writes the
        # first eight; the guard refuses each without reading its target.
        for command in (
            f"git -c format.outputDirectory={outside} format-patch -1",
            "git --config-env=format.outputDirectory=OUTDIR format-patch -1",
            "git --config-env format.outputDirectory=OUTDIR format-patch -1",
            f"git -c core.worktree={outside} checkout -- .",
            f"git --git-dir={outside} init",
            f"git --git-dir {outside} init",
            f"git --work-tree={outside} checkout -- .",
            f"git --work-tree {outside} checkout -- .",
            f"git -cformat.outputDirectory={outside} format-patch -1",
            "git --git-d=x init",
            "git --unknown x init .tmp/repo",
            "git config --global core.x y",
            "git config --system core.x y",
            "git config --gl core.x y",
            "git config --global --unset core.x",
            "git config -f x --comm --list core.x y",
            "git config -f x --typ bool core.x y",
            "git config -f x -k core.x y",
            # Git 2.54 writes the first; it calls --fi and --f ambiguous.
            f"git config --comm -- -f {outside}/x core.x y",
            f"git config --fi={outside}/x core.x y",
            f"git config --f={outside}/x core.x y",
            "git config --typ bool core.x",
            "git config -f",
            "git config -f --list core.x y",
            "git index-pack -o",
            f"git index-pack -o{outside}/x.idx x.pack",
            "git index-pack --threads 2 x.pack",
            "git index-pack --unknown x.pack",
            "git index-pack a.pack b.pack",
            "git index-pack -o --stdin",
            "git checkout-index -a --prefix",
            "git bugreport -o",
            "git bugreport -so x",
            "git bugreport --outp x",
            "git diagnose -o --suffix",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git bugreport -o .tmp",
            "git bugreport --output-directory=.tmp -s x",
            "git -C nested bugreport -o ../.tmp",
            "git bugreport --output-d .tmp",
            "git diagnose -o .tmp --mode=all",
            "git bugreport",
            "git index-pack -o .tmp/x.idx .tmp/x.pack",
            "git index-pack --stdin --fix-thin",
            "git index-pack --threads=2 --strict .tmp/x.pack",
            "git config -f .tmp/x core.x y",
            "git config user.name x",
            "git config --unset core.x",
            "git config --global --get user.name",
            "git config --global user.name",
            "git config --system --list",
            "git config get --global user.name",
            "git config list --global",
            f"git config -f {outside} --list",
            f"git config -f {outside} core.x",
            f"git config -lf {outside}",
            "git checkout-index -a --prefix=.tmp/co/",
            "git -C nested checkout-index -a --prefix=.tmp/co/",
            "git checkout-index -a",
            "git checkout-index --stage=all -- tracked.txt",
            "git --no-pager log -1",
            "git --no-optional-locks status",
            "git --literal-pathspecs add tracked.txt",
            "git --version",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(outside.exists())

    def test_git_writers_and_runners_elsewhere_are_refused(self) -> None:
        """merge-file, fast-export and fast-import marks, pack-objects and
        read-tree name what they write their own way; rebase and bisect run
        a command; an assignment before git moves where it writes or what it
        runs. Git 2.54 writes each of the first group (#182); each once
        counted only its folder."""
        outside = self.external / "out"
        nested = self.claude / "nested"
        nested.mkdir()
        relative = os.path.relpath(outside, nested)
        # fast-export, pack-objects and read-tree, and the commands rebase
        # and bisect run, resolve from the top of the work tree.
        top_relative = os.path.relpath(outside, self.claude)
        for command in (
            f"git merge-file {outside}/cur base other",
            f"git merge-file -L x -L y -L z {outside}/cur base other",
            f"git merge-file -Lx {outside}/cur base other",
            f"git merge-file -L -- {outside}/cur base other",
            f"git merge-file -- {outside}/cur base other",
            f"git merge-file --marker-size 9 {outside}/cur base other",
            f"git merge-file --marker-size=9 -q {outside}/cur base other",
            f"git merge-file --zd {outside}/cur base other",
            f"git -C nested merge-file {relative}/cur ../base ../other",
            f"git fast-export --export-marks={outside}/m HEAD",
            f"git fast-export --export-marks {outside}/m HEAD",
            f"git fast-export HEAD --export-marks={outside}/m",
            f"git fast-export --import-marks=x --export-marks={outside}/m HEAD",
            f"git fast-export HEAD -- --export-marks={outside}/m",
            f"git -C nested fast-export --export-marks={top_relative}/m HEAD",
            # Resolved from nested, ../x would be inside the worktree.
            "git -C nested fast-export --export-marks=../x/m HEAD",
            f"git fast-import --export-marks={outside}/m",
            f"git fast-import --quiet --export-pack-edges={outside}/e",
            f"git -C nested fast-import --export-marks={relative}/m",
            f"echo HEAD | git pack-objects --revs {outside}/p",
            f"git pack-objects {outside}/p --revs",
            f"git pack-objects --revs -- {outside}/p",
            f"git pack-objects --window 10 {outside}/p",
            "git -C nested pack-objects ../x/p",
            f"git read-tree --index-output={outside}/idx HEAD",
            f"git read-tree --index-output {outside}/idx HEAD",
            f"git read-tree --index-o={outside}/idx HEAD",
            f"git read-tree --i={outside}/idx HEAD",
            f"git read-tree HEAD --index-output={outside}/idx",
            f"git read-tree --prefix -- --index-output={outside}/idx HEAD",
            "git -C nested read-tree --index-output=../x/idx HEAD",
            f"git credential-store --file {outside}/c store",
            f"git credential-store --file={outside}/c erase",
            f"git credential-store --fi {outside}/c store",
            f"git rebase -x 'touch {outside}/x' HEAD~1",
            f"git rebase --exec 'touch {outside}/x' HEAD~1",
            f"git rebase --exec='touch {outside}/x' HEAD~1",
            f"git rebase --exe 'touch {outside}/x' HEAD~1",
            f"git rebase HEAD~1 -x 'touch {outside}/x'",
            f"git rebase '-xtouch {outside}/x' HEAD~1",
            f"git rebase -qx 'touch {outside}/x' HEAD~1",
            f"git rebase -s ort -X -- -x 'touch {outside}/x' HEAD~1",
            f"git rebase -x true -x 'touch {outside}/x' HEAD~1",
            f"git rebase -x 'cd {outside} && touch x' HEAD~1",
            f"git rebase -x \"bash -c 'touch {outside}/x'\" HEAD~1",
            "git -C nested rebase -x 'touch ../x' HEAD~1",
            f"git bisect run touch {outside}/x",
            f"git bisect run sh -c 'touch {outside}/x'",
            "git -C nested bisect run touch ../x",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        # What the readers cannot place stays unproven. Git 2.54 writes the
        # first fourteen for real (#182); the guard refuses each without
        # reading its target.
        for command in (
            f"GIT_DIR={outside} git init",
            f"GIT_WORK_TREE={outside} git checkout -- tracked.txt",
            f"GIT_INDEX_FILE={outside}/idx git add tracked.txt",
            f"GIT_OBJECT_DIRECTORY={outside} git hash-object -w tracked.txt",
            f"env GIT_DIR={outside} git init",
            f"GIT_TRACE={outside}/t git status",
            f"GIT_TRACE2_EVENT={outside}/t git status",
            f"GIT_CONFIG_GLOBAL={outside}/g git config --global x.y z",
            f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=diff.external GIT_CONFIG_VALUE_0='touch {outside}/x' git diff",
            f"GIT_EXTERNAL_DIFF='touch {outside}/x' git diff",
            f"GIT_EDITOR='touch {outside}/x' git commit --amend",
            f"git difftool -x 'touch {outside}/x' HEAD",
            f"git difftool --extcmd='touch {outside}/x' HEAD",
            f"git filter-branch --tree-filter 'touch {outside}/x' HEAD",
            f"GIT_COMMON_DIR={outside} git status",
            "GIT_DIR=.git git status",
            "GIT_INDEX_FILE=.tmp/idx git add tracked.txt",
            "GIT_PAGER=less git log -1",
            "GIT_TRACE=1 git status",
            f"EDITOR='touch {outside}/x' git commit --amend",
            f"HOME={outside} git status",
            "GIT_EDITOR=vi git commit --amend",
            "env -i GIT_DIR=x git status",
            f"git submodule foreach 'touch {outside}/x'",
            "git submodule --quiet foreach true",
            "git difftool HEAD",
            "git mergetool",
            "git filter-branch --msg-filter cat HEAD",
            "git rebase HEAD~1 -x",
            "git rebase -x \"$CMD\" HEAD~1",
            "git rebase --exec=\"$(echo touch x)\" HEAD~1",
            "git bisect run",
            "git bisect run \"$CMD\"",
            "git fast-import --allow-unsafe-features",
            "git fast-import --relative-marks --export-marks=m",
            "git fast-import --export-marks m",
            "git fast-import --export-marks=",
            f"git fast-export --export-m={outside}/m HEAD",
            "git fast-export --exp=m HEAD",
            "git fast-export --export-marks",
            "git fast-export --export-marks -x HEAD",
            "git merge-file --unknown cur base other",
            "git merge-file -k cur base other",
            "git merge-file cur base",
            "git merge-file --no-stdout cur base other",
            "git merge-file -L",
            "git read-tree --index-output",
            "git read-tree --index-output= HEAD",
            "git read-tree --index-output -x HEAD",
            "git credential-store store",
            "git credential-store erase",
            "git credential-store --file",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git rebase -x 'pnpm test' HEAD~1",
            "git rebase --exec='pnpm --dir pkg test:python' HEAD~1",
            "git rebase -x 'touch .tmp/x' HEAD~1",
            "git rebase -i HEAD~1",
            "git -C nested rebase -x 'touch .tmp/x' HEAD~1",
            "git bisect run pnpm test",
            "git bisect run touch .tmp/x",
            "git bisect start HEAD HEAD~1",
            "GIT_EDITOR=true git rebase --continue",
            "GIT_EDITOR=: git commit --amend",
            "GIT_PAGER=cat git log -1",
            "PAGER=cat git diff",
            "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~1",
            "GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x@example.invalid git commit -m x",
            "env GIT_COMMITTER_DATE=2026-01-01 git commit -m x",
            "GIT_TERMINAL_PROMPT=0 git fetch",
            "LC_ALL=C git status",
            f"git merge-file -p {outside}/cur base other",
            f"git merge-file --stdout {outside}/cur base other",
            f"git merge-file --std {outside}/cur base other",
            f"git merge-file -qp {outside}/cur base other",
            f"git merge-file {outside}/cur base other -p",
            "git merge-file --object-id HEAD:a HEAD:b HEAD:c",
            "git merge-file .tmp/cur base other",
            "git fast-export --export-marks=.tmp/m HEAD",
            f"git fast-export --import-marks={outside}/m HEAD",
            "git fast-export HEAD",
            "git -C nested fast-export --export-marks=.tmp/m HEAD",
            "git fast-import --export-marks=.tmp/m",
            f"git fast-import --quiet --import-marks={outside}/m",
            "git pack-objects --stdout --revs",
            "git pack-objects --revs .tmp/p",
            "git pack-objects --window 10 .tmp/p",
            "git -C nested pack-objects .tmp/p",
            "git read-tree --index-output=.tmp/idx HEAD",
            "git read-tree -m HEAD",
            "git -C nested read-tree --index-output=.tmp/idx HEAD",
            "git credential-store --file .tmp/c store",
            "git credential-store get",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(outside.exists())

    def test_git_programs_verbs_and_config_elsewhere_are_refused(self) -> None:
        """mailsplit, mailinfo, interpret-trailers and the object-dir writers
        name what they write their own way; transports run a program; a verb
        git does not list, a runner's git and a config key that runs a
        program are unproven. Git 2.54 writes or runs each the probe ran for
        real (#189); each once counted only its folder."""
        outside = self.external / "out"
        nested = self.claude / "nested"
        nested.mkdir()
        relative = os.path.relpath(outside, nested)
        # A push is placed through its remote's URL.
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        # interpret-trailers and the object-dir writers resolve from the top
        # of the work tree.
        top_relative = os.path.relpath(outside, self.claude)
        for command in (
            f"git mailsplit -o{outside} m",
            f"git mailsplit -b -o{outside} m",
            f"git mailsplit -d3 --keep-cr -o{outside} m",
            f"git -C nested mailsplit -o{relative} ../m",
            f"git mailinfo {outside}/msg {outside}/patch",
            f"git mailinfo -k --encoding=UTF-8 {outside}/msg patch",
            f"git mailinfo msg {outside}/patch -k",
            f"git mailinfo -- msg {outside}/patch",
            f"git -C nested mailinfo {relative}/msg patch",
            f"git commit-graph write --object-dir {outside}",
            f"git commit-graph --object-dir={outside} write",
            f"git commit-graph write --obj={outside} --reachable",
            f"git multi-pack-index --object-dir={outside} write",
            f"git multi-pack-index write --object-dir {outside}",
            f"git -C nested multi-pack-index --object-dir={top_relative} write",
            "git -C nested commit-graph write --object-dir ../x",
            f"git interpret-trailers --in-place --trailer x=y {outside}/msg",
            f"git interpret-trailers --in {outside}/msg",
            f"git interpret-trailers --in-place -- {outside}/msg",
            f"git -C nested interpret-trailers --in-place {top_relative}/msg",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        for command in (
            f"git fetch --upload-pack='touch {outside}/x; git-upload-pack' .",
            f"git fetch --upl='touch {outside}/x; git-upload-pack' .",
            f"git fetch --upload-pack 'touch {outside}/x; git-upload-pack' .",
            f"git fetch . --upload-pack='touch {outside}/x; git-upload-pack'",
            f"git pull --upload-pack='touch {outside}/x; git-upload-pack' . main",
            f"git fetch-pack --exec='touch {outside}/x' . main",
            f"git fetch-pack --upload-pack='touch {outside}/x' . main",
            f"git push --receive-pack='touch {outside}/x; git-receive-pack' . HEAD:y",
            f"git push --exec='touch {outside}/x; git-receive-pack' . HEAD:y",
            f"git push --e 'touch {outside}/x; git-receive-pack' . HEAD:y",
            f"git push -o --exec='touch {outside}/x' . HEAD:y",
            f"git send-pack --receive-pack='touch {outside}/x' . main:y",
            f"git ls-remote --upload-pack='touch {outside}/x; git-upload-pack' .",
            f"git ls-remote --exec='touch {outside}/x; git-upload-pack' .",
            f"git archive --remote=. --exec='touch {outside}/x' HEAD",
            f"git grep -O'touch {outside}/x' alpha",
            f"git grep -iO'touch {outside}/x' alpha",
            f"git grep --open-files-in-pager='touch {outside}/x' alpha",
            f"git grep --op='touch {outside}/x' alpha",
            # Options that let a listed verb write where no reader places.
            f"git apply --unsafe-paths --directory={outside} .tmp/p.patch",
            "git apply --uns .tmp/p.patch",
            f"git repack -a -d --filter=blob:none --filter-to={outside}/f",
            f"git repack -a -d --filter-t={outside}/f",
            f"git repack -a -d --cruft --expire-to={outside}/e",
            f"git gc --cruft --expire-to={outside}/g",
            "git --exec-path=.tmp commit -qm x",
            "git --exec-path=.tmp status",
            # A verb git does not list: an alias (`!` runs the shell), a
            # git-<name> on PATH, and the verbs left out on purpose.
            "git lg",
            "git x",
            "git ai",
            f"git daemon --detach --pid-file={outside}/pid --listen=127.0.0.1 --port=0",
            f"git daemon --base-path={outside}",
            f"git shell -c 'git-receive-pack {outside}'",
            f"git receive-pack {outside}",
            "git instaweb",
            f"git cvsexportcommit -w {outside} HEAD",
            "git for-each-repo --config=maintenance.repo gc",
            "git merge-index -a touch",
            "git init-db",
            "git credential fill",
            "git credential approve",
            "git hook run pre-commit",
            "git maintenance register",
            "git maintenance unregister",
            "git maintenance start",
            "git maintenance stop",
            f"git maintenance register --config-file {outside}/cfg",
            "git maintenance",
            # git under a runner gets none of git's readers.
            f"GIT_DIR={outside} pnpm exec git init",
            f"pnpm exec git rebase -x 'touch {outside}/x' HEAD~1",
            f"GIT_TRACE={outside}/t pnpm exec git status",
            f"pnpm exec git fetch --upload-pack='touch {outside}/x; git-upload-pack' .",
            "pnpm exec -- git status",
            "pnpm --filter x exec git status",
            f"npx git rebase -x 'touch {outside}/x' HEAD~1",
            f"npm exec git rebase -x 'touch {outside}/x' HEAD~1",
            "yarn exec git status",
            "mise exec -- git status",
            "pnpm exec /usr/bin/git status",
            # Config that runs a program, moves a write, or names a file.
            f"git config alias.x '!touch {outside}/x'",
            f"git config core.fsmonitor 'touch {outside}/x'",
            f"git config core.hooksPath {outside}",
            f"git config set core.fsmonitor 'touch {outside}/x'",
            f"git config --add core.sshCommand 'touch {outside}/x'",
            f"git config --replace-all diff.external 'touch {outside}/x'",
            f"git config --worktree core.worktree {outside}",
            f"git config --local include.path {outside}/c",
            f"git config CORE.FSMONITOR 'touch {outside}/x'",
            f"git config filter.x.clean 'touch {outside}/x'",
            f"git config remote.origin.uploadpack 'touch {outside}/x'",
            "git config protocol.ext.allow always",
            "git config core.x y",
            "git config user.x.name y",
            "git config branch.main.x y",
            "git config --rename-section x alias",
            "git config rename-section x alias",
            "git config --edit",
            "git config -e",
            "git config edit",
            "git config \"$KEY\" y",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git mailsplit -o.tmp m",
            "git mailsplit m",
            f"git mailsplit -- -o{outside} m",
            "git mailinfo .tmp/msg .tmp/patch",
            "git commit-graph write --reachable",
            "git commit-graph write --object-dir .git/objects",
            "git multi-pack-index write",
            f"git interpret-trailers --trailer x=y {outside}/msg",
            "git interpret-trailers --in-place .tmp/msg",
            "git interpret-trailers --no-in-place .tmp/msg",
            "git maintenance run",
            "git maintenance run --task=gc",
            "git fetch",
            "git fetch origin main",
            "git pull --rebase",
            "git push origin main",
            "git push -u origin HEAD",
            "git ls-remote origin",
            "git archive -o .tmp/a.tar HEAD",
            "git grep -n alpha",
            "git grep -o alpha",
            "git apply .tmp/p.patch",
            "git apply --directory=sub .tmp/p.patch",
            "git repack -a -d --filter=blob:none",
            "git gc --auto",
            "git --exec-path",
            "git annotate tracked.txt",
            "git history --help",
            "git config user.name x",
            "git config user.email x@example.invalid",
            "git config set user.name x",
            "git config --add remote.origin.fetch '+refs/heads/x:refs/remotes/origin/x'",
            "git config branch.Main.remote origin",
            "git config Branch.main.Merge refs/heads/main",
            "git config push.autoSetupRemote true",
            "git config advice.detachedHead false",
            "git config --worktree --unset core.hooksPath",
            "git config --unset-all alias.x",
            "git config unset core.fsmonitor",
            "git config --remove-section alias",
            "git config core.hooksPath",
            "git config --get alias.x",
            "git config -f .tmp/x alias.x '!true'",
            "pnpm exec tsx .tmp/x.ts",
            "pnpm exec node --version",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(outside.exists())

    def test_git_push_to_another_local_repository_is_unproven(self) -> None:
        """A push writes the refs and objects of the repository it names and
        runs that repository's hooks (#200). A destination is placed only
        when it is plainly remote, or this repository itself. Git reads a
        path from the top of the work tree, after `git -C sub` too, and
        follows a `.git` file inside the worktree anywhere (git 2.54)."""
        outside = self.external / "repo"
        nested = self.claude / "nested"
        nested.mkdir()
        # From the top, as git reads it; `git -C nested` does not move it.
        from_top = os.path.relpath(outside, self.claude)
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        for command in (
            f"git push {outside} HEAD:refs/heads/x",
            f"git push {from_top} HEAD:x",
            f"git -C nested push {from_top} HEAD:x",
            f"git push file://{outside} HEAD:x",
            f"git push file://localhost{outside} HEAD:x",
            f"git push file://host{outside} HEAD:x",
            "git push 'file:///s%20p' HEAD:x",
            "git push FILE:///repo HEAD:x",
            "git push testgit::/repo HEAD:x",
            "git push ftp://example.invalid/repo HEAD:x",
            "git push '~/repo' HEAD:x",
            "git push ~/repo HEAD:x",
            f"git push -f {outside} HEAD:x",
            f"git push {outside} -f HEAD:x",
            f"git push -qfo ci.skip {outside} HEAD:x",
            f"git push -o ci.skip {outside} HEAD:x",
            f"git push -- {outside} HEAD:x",
            f"git push --repo={outside}",
            f"git push --repo {outside}",
            f"git push -u --repo={outside}",
            # Inside the worktree but not this repository: git follows a
            # `.git` file there, or a `<path>.git` link, to anywhere.
            "git push nested HEAD:x",
            "git push ./nested HEAD:x",
            "git push .tmp/scratch.git HEAD:x",
            # A name the config does not hold, which git reads as a path.
            "git push nosuch HEAD:x",
            # Options off git 2.54's `git push -h`, abbreviated, or missing
            # their value; and submodules pushed to their own remotes.
            "git push --forc origin HEAD:x",
            "git push --mirr origin",
            "git push --frobnicate origin HEAD:x",
            "git push origin HEAD:x -o",
            "git push --recurse-submodules=on-demand origin HEAD:x",
            "git push --recurse-submodules only origin HEAD:x",
            "git push $REPO HEAD:x",
            f"git send-pack {outside} main",
            f"git send-pack {from_top} main",
            f"git -C nested send-pack {from_top} main",
            f"git send-pack --thin file://{outside} main",
            f"git send-pack --remote=origin {outside} main",
            "git send-pack nested main",
            # The config is read before the line runs: a write before the
            # push on its line could move where it goes.
            f"git remote set-url origin {outside} && git push origin main",
            f"git config remote.origin.pushurl {outside} && git push origin HEAD:x",
            f"git remote add o {outside}; git push o HEAD:x",
            "git fetch --set-upstream . main && git push",
            "touch .tmp/x && git push origin main",
            f"sh -c 'git remote set-url origin {outside}' && git push origin main",
            f"git remote set-url origin {outside} && sh -c 'git push origin main'",
            f"git remote set-url origin {outside} && git send-pack origin main",
            # `&` and `|` run commands side by side: a write anywhere there
            # may land before the push reads the config.
            f"git push origin main & git remote set-url origin {outside}",
            f"git push origin main | git remote set-url origin {outside}",
            f"sh -c 'sleep 1; git push origin main' & git remote set-url origin {outside}",
            f"sh -c 'git push origin main &'; git remote set-url origin {outside}",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "git push origin main",
            "git push -u origin HEAD",
            "git push",
            "git push --all",
            "git push --tags origin",
            "git push -qf origin HEAD:x",
            "git push --force-with-lease origin HEAD:x",
            "git push --force-with-lease=main:abc origin HEAD:x",
            "git push --no-force-with-lease origin HEAD:x",
            "git push --signed=if-asked origin HEAD:x",
            "git push -o ci.skip origin HEAD:x",
            "git push -oci.skip origin HEAD:x",
            "git push --push-option=ci.skip origin HEAD:x",
            "git push --recurse-submodules=check origin HEAD:x",
            "git push --recurse-submodules no origin HEAD:x",
            "git push --repo=origin",
            f"git push --repo={outside} origin HEAD:x",
            "git push origin --delete x",
            "git push https://github.com/veda-hq/veda.git HEAD:x",
            "git push git@github.com:veda-hq/veda.git HEAD:x",
            "git push ssh://git@github.com/veda-hq/veda.git HEAD:x",
            # An unconfigured name is read as a URL: here scp-like ssh.
            "git push github.com:veda HEAD:x",
            # This repository itself: what every commit already writes.
            "git push . HEAD:refs/heads/x",
            "git -C nested push . HEAD:x",
            f"git push {self.main} HEAD:x",
            f"git push {self.main}/.git HEAD:x",
            f"git push file://{self.main} HEAD:x",
            f"git push {self.claude} HEAD:x",
            "git push nested/.. HEAD:x",
            "git send-pack . main:refs/heads/x",
            f"git send-pack {self.main} main:refs/heads/x",
            "git add tracked.txt && git commit -qm x && git push origin HEAD",
            "git commit -qm x && git push",
            "git push origin HEAD && git push origin --tags",
            "git push origin HEAD; touch .tmp/after",
            "git push origin HEAD | cat",
            "git push origin HEAD & git push origin --tags",
            # A remote URL written into the config (#226 refuses a local one).
            "git remote add o https://github.com/veda-hq/veda.git",
            "git remote set-url origin git@github.com:veda-hq/veda.git",
            "git config remote.o.url https://github.com/veda-hq/veda.git",
            f"git fetch {outside}",
            f"git pull {outside} main",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_runner_shells_local_hosts_and_local_remotes_are_unproven(self) -> None:
        """#226: a runner's shell program, a push to this machine named by
        its host, and a local URL written into the shared remote config.
        A runner puts its bin folders first on PATH and `--dir` moves the
        folder its shell runs in (pnpm 12.9), so the program is not read;
        a script file it runs stays the runner limit (#116)."""
        outside = self.external / "repo"
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        host = socket.gethostname()
        # The package bins the allowed rows run, installed: npx fetches a
        # bin it does not find (#256).
        bins = self.claude / "node_modules" / ".bin"
        bins.mkdir(parents=True)
        for name in ("tsc", "vitest"):
            (bins / name).write_text("#!/bin/sh\n", encoding="utf-8")
        for command in (
            f"pnpm exec sh -c 'git push {outside} HEAD:x'",
            f"pnpm exec sh -c 'touch {outside}/x'",
            "pnpm exec sh -c 'touch .tmp/x'",
            f"pnpm exec bash -c 'touch {outside}/x'",
            f"pnpm exec -- sh -c 'touch {outside}/x'",
            f"pnpm exec /bin/sh -ec 'touch {outside}/x'",
            f"pnpm exec env sh -c 'touch {outside}/x'",
            f"pnpm --dir nested exec sh -c 'touch {outside}/x'",
            f"pnpm exec -c 'touch {outside}/x'",
            f"pnpm exec --shell-mode 'touch {outside}/x'",
            f"pnpm --dir nested exec -c 'touch {outside}/x'",
            f"npx sh -c 'touch {outside}/x'",
            f"npx -c 'touch {outside}/x'",
            f"npx --call 'touch {outside}/x'",
            f"npx -y -c 'touch {outside}/x'",
            f"npm exec -c 'touch {outside}/x'",
            f"npm exec --call='touch {outside}/x'",
            f"npm x -c 'touch {outside}/x'",
            f"npm exec -- sh -c 'touch {outside}/x'",
            f"mise exec -- sh -c 'touch {outside}/x'",
            f"mise exec -c 'touch {outside}/x'",
            f"mise exec node@20 --command 'touch {outside}/x'",
            f"yarn exec 'touch {outside}/x'",
            f"bun exec 'touch {outside}/x'",
            # A shell reading its standard input, a shell mode after a
            # runner option the slot does not list, and an option the slot
            # does not list before a shell mode.
            f"printf 'touch {outside}/x' | pnpm exec sh",
            "pnpm exec bash -s",
            "pnpm exec sh -e",
            f"pnpm --reporter silent exec -c 'touch {outside}/x'",
            f"pnpm exec -C nested -c 'touch {outside}/x'",
            f"npm --prefix . exec -c 'touch {outside}/x'",
            f"npm exec --frobnicate x -c 'touch {outside}/x'",
            f"npx --frobnicate x -c 'touch {outside}/x'",
            f"npx -yc 'touch {outside}/x'",
            f"timeout 5 pnpm exec sh -c 'touch {outside}/x'",
            # A shell option's value does not end the read (review, #245).
            f"pnpm exec bash -o posix -c 'touch {outside}/x'",
            f"pnpm exec bash -O extglob -c 'touch {outside}/x'",
            f"pnpm exec bash --rcfile .tmp/rc -c 'touch {outside}/x'",
            "pnpm exec bash +o posix -s",
            "git push ssh://%6cocalhost/repo HEAD:x",
            # `?` and `#` end a URL's authority too (review, #245).
            "git push 'http://localhost#x/repo' HEAD:x",
            "git push 'http://localhost?x/repo' HEAD:x",
            "git push 'ssh://127.0.0.1#x/repo' HEAD:x",
            f"git remote -v add o {outside}",
            f"git remote --verbose set-url origin {outside}",
            f"git remote --frobnicate add o {outside}",
            f"git pull --set-upstream {outside} main",
            f"git fetch --set-upstream -o origin {outside} main",
            # This machine, named by its host.
            "git push ssh://localhost/repo HEAD:x",
            "git push ssh://git@localhost:2222/repo HEAD:x",
            "git push localhost:/repo HEAD:x",
            "git push git@localhost:repo HEAD:x",
            "git push git://127.0.0.1/repo HEAD:x",
            "git push http://localhost:8080/repo HEAD:x",
            "git push https://LOCALHOST./repo HEAD:x",
            "git push ssh://repo.localhost/x HEAD:x",
            "git push ssh://127.1/repo HEAD:x",
            "git push ssh://0x7f.0.0.1/repo HEAD:x",
            "git push ssh://2130706433/repo HEAD:x",
            "git push ssh://0.0.0.0/repo HEAD:x",
            "git push 'ssh://[::1]/repo' HEAD:x",
            "git push 'git@[::1]:repo' HEAD:x",
            "git push 'ssh://[::ffff:127.0.0.1]/repo' HEAD:x",
            f"git push ssh://{host}/repo HEAD:x",
            f"git push {host}:repo HEAD:x",
            "git send-pack localhost:/repo main",
            # A local URL written into the config every worktree shares.
            f"git remote add o {outside}",
            f"git remote add -f --tags o {outside}",
            f"git remote add o file://{outside}",
            "git remote add o ssh://localhost/repo",
            "git remote add o ../other",
            f"git remote set-url origin {outside}",
            f"git remote set-url --push origin {outside}",
            f"git remote set-url --add origin {outside}",
            "git remote add --frobnicate o https://github.com/o/r.git",
            f"git config remote.o.url {outside}",
            f"git config --add remote.origin.pushurl {outside}",
            f"git config set remote.origin.url {outside}",
            f"git config branch.claude-task.pushRemote {outside}",
            "git config branch.claude-task.remote ../other",
            f"git fetch --set-upstream {outside} main",
            "git fetch --set-u ../other main",
            "git fetch --set-upstream nosuch main",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "pnpm exec tsx .tmp/x.ts",
            "pnpm exec node --experimental-strip-types .tmp/x.ts",
            "pnpm exec node --version",
            "pnpm --dir pkg test:python -k x",
            "pnpm --filter @veda-hq/kavach check",
            "pnpm install --frozen-lockfile",
            "pnpm exec bash run.sh",
            "pnpm exec /bin/bash .tmp/x.sh",
            "pnpm exec sh --version",
            "pnpm exec -r -- tsx .tmp/x.ts",
            "pnpm --reporter silent exec tsx .tmp/x.ts",
            "npx -y tsx .tmp/x.ts",
            "npx --yes tsc -p .",
            "mise exec -- node --version",
            "git remote -v",
            "git remote -v add o https://github.com/veda-hq/veda.git",
            "git pull --set-upstream origin main",
            "npx vitest run -c vitest.config.ts",
            "npx tsc -p .",
            "npm exec -- vitest run -c vitest.config.ts",
            "pnpm exec vitest run -c vitest.config.ts",
            "git push origin main",
            "git push git@github.com:veda-hq/veda.git HEAD:x",
            "git push ssh://git@github.com/veda-hq/veda.git HEAD:x",
            "git push https://github.com:443/veda-hq/veda.git HEAD:x",
            "git remote add o https://github.com/veda-hq/veda.git",
            "git remote add -f o git@github.com:veda-hq/veda.git",
            "git remote set-url origin https://github.com/veda-hq/veda.git",
            "git remote set-url --delete origin x",
            f"git remote add self {self.main}",
            "git config remote.o.url https://github.com/veda-hq/veda.git",
            "git config branch.claude-task.remote origin",
            "git config branch.claude-task.pushRemote origin",
            "git config branch.claude-task.remote .",
            "git config --unset remote.origin.pushurl",
            "git config --get remote.origin.url",
            "git config remote.o.url",
            "git fetch --set-upstream origin main",
            "git fetch --set-upstream . main",
            "git fetch origin main",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_runner_inline_programs_unlisted_hosts_and_renames_are_unproven(self) -> None:
        """#243: an interpreter a runner hands program text (an inline
        option, or no script, when it reads standard input); a push to, or
        a URL written for, a host `worktree.pushHosts` does not list (a name
        may reach this machine through DNS, `localtest.me`); and
        `git remote rename` of a remote whose URL is not placed, which
        moves that URL to another name (git 2.54)."""
        outside = self.external / "repo"
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        git(self.main, "remote", "add", "backup", str(outside))
        git(self.main, "remote", "add", "lab", "https://gitlab.com/veda-hq/veda.git")
        for command in (
            f"pnpm exec node -e 'require(\"fs\").writeFileSync(\"{outside}/x\", \"\")'",
            "pnpm exec node -e '1'",
            "pnpm exec node --eval='1'",
            "pnpm exec node --print 1",
            "pnpm exec node -pe 1",
            "pnpm exec node -",
            "pnpm exec node",
            "pnpm exec node -i",
            "pnpm exec node -r ./x -e 1",
            "pnpm exec node --frobnicate x.js",
            f"printf 'require(\"fs\").writeFileSync(\"{outside}/x\", \"\")' | pnpm exec node",
            "pnpm exec env node -e 1",
            "pnpm exec /usr/bin/node -e 1",
            "pnpm node -e 1",
            "npx node -p 1",
            "npx -p node node -e 1",
            "npm exec node -e 1",
            "npm exec -- node -e 1",
            "mise exec -- node -e '1'",
            "mise exec node@24 -- node -e 1",
            "yarn node -e 1",
            "pnpm exec tsx -e 1",
            "pnpm exec ts-node -p 1",
            "pnpm exec bun -e 1",
            "pnpm exec python3 -c 1",
            "pnpm exec python3 -Ic 1",
            "pnpm exec python3 -W error -c 1",
            "pnpm exec python3 -",
            "pnpm exec python3 -- -",
            "pnpm exec node -- -",
            # An unlisted short option is refused even with `=`.
            "pnpm exec node -x=foo .tmp/x.js",
            "pnpm exec python3",
            "pnpm exec python3 -v",
            "pnpm exec python3 -i x.py",
            "pnpm exec python3.14 -c 1",
            "pnpm exec python3 -m",
            # A module may run text (`-m timeit '<code>'`, `-m code`).
            "pnpm exec python3 -m timeit 1",
            "pnpm exec python3 -m code",
            "pnpm exec python3 -m json.tool",
            # A `data:` URL is program text; a version is not a disguise.
            "pnpm exec node --import data:text/javascript,1 .tmp/x.js",
            "pnpm exec node --import=data:text/javascript,1 .tmp/x.js",
            "pnpm exec node -r data:text/javascript,1 .tmp/x.js",
            "pnpm exec bun run -",
            "npx node@20 -e 1",
            "pnpm dlx tsx@4 -e 1",
            # Nor is a path to the interpreter.
            "pnpm exec /usr/bin/node -e 1",
            "pnpm exec ./node_modules/.bin/tsx -e 1",
            "npx /usr/bin/python3 -c 1",
            # Past an option the runner's tables do not list, a package verb
            # does not spare the line.
            "pnpm --no-such-option add node -e 1",
            "pnpm exec perl -e 1",
            "pnpm exec perl -E 1",
            "pnpm exec ruby -e 1",
            "pnpm exec lua -e 1",
            "pnpm exec php -r 1",
            # A host the settings do not list, or none at all.
            "git push ssh://localtest.me/repo HEAD:x",
            "git push https://gitlab.com/veda-hq/veda.git HEAD:x",
            "git push git@gitlab.com:veda-hq/veda.git HEAD:x",
            "git push ssh://git@github.com.example/x HEAD:x",
            "git push git://192.0.2.1/repo HEAD:x",
            "git push ssh://192.0.2.1/repo HEAD:x",
            "git push lab HEAD:x",
            "git push",
            "git send-pack ssh://localtest.me/repo main",
            "git remote add o https://gitlab.com/veda-hq/veda.git",
            "git remote set-url origin ssh://localtest.me/repo",
            "git config remote.o.url git@gitlab.com:veda-hq/veda.git",
            "git fetch --set-upstream https://gitlab.com/veda-hq/veda.git main",
            # A rename that moves a URL a push could not go to.
            "git remote rename backup origin2",
            "git remote -v rename backup origin2",
            "git remote rename --no-progress backup origin2",
            "git remote rename --progress lab origin2",
            "git remote rename --prog origin origin2",
            "git remote rename --frobnicate origin origin2",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in (
            "pnpm exec tsx .tmp/x.ts",
            "pnpm exec tsx watch .tmp/x.ts",
            "pnpm exec node --experimental-strip-types .tmp/x.ts",
            "pnpm exec node --import tsx .tmp/x.ts",
            "pnpm exec node --env-file=.env .tmp/x.js",
            "pnpm exec node -- .tmp/x.js",
            "pnpm exec node .tmp/x.js -e 1",
            "pnpm exec node --version",
            "pnpm exec node -v",
            "npx node --version",
            "pnpm exec python3 --version",
            "pnpm exec python3 -V",
            "pnpm exec python3 -I .tmp/x.py",
            "pnpm exec python3 -IB .tmp/x.py",
            "pnpm exec python3 -Wignore::DeprecationWarning .tmp/x.py",
            "pnpm exec node --max-old-space-size=4096 .tmp/x.js",
            "pnpm exec node --test",
            "pnpm exec node --import ./.tmp/hook.js .tmp/x.js",
            "pnpm exec bun run .tmp/x.ts",
            "npx node@20 .tmp/x.js",
            # A subcommand that names packages, first on the line.
            "pnpm add -D tsx",
            "pnpm add node",
            "npm install tsx",
            "mise install node",
            "mise ls python",
            # ...found past the runner's global options (#256).
            "pnpm --filter x add node",
            "pnpm -w add -D tsx",
            "pnpm exec vitest run",
            "pnpm --dir pkg test:python -k x",
            "git push origin main",
            "git push https://github.com/veda-hq/veda.git HEAD:x",
            "git push ssh://git@GitHub.com:22/veda-hq/veda.git HEAD:x",
            "git remote add o https://github.com/veda-hq/veda.git",
            "git remote rename origin gh",
            "git remote rename nosuch gh",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_runners_program_is_read_as_the_bare_line(self) -> None:
        """#256: the program a runner starts is judged as the same words
        would be without it, in the folder it runs in, unless it is a shell
        or a listed interpreter (read as #239 and #251 read them) or a
        package bin installed in a bin folder the runner looks in first,
        which is the repository's code (the README's runner limit)."""
        nested = self.claude / "nested"
        nested.mkdir()
        bins = self.claude / "node_modules" / ".bin"
        bins.mkdir(parents=True)
        tool = bins / "fixturetool"
        tool.write_text("#!/bin/sh\n", encoding="utf-8")
        tool.chmod(0o755)
        for command in (
            # Programs the bare line refuses, under every runner form.
            "pnpm exec deno eval 1",
            "pnpm exec osascript -e 1",
            "pnpm exec fish -c 1",
            "pnpm exec pwsh -c 1",
            "pnpm exec xargs touch",
            "pnpm exec find . -exec deno eval 1 {} +",
            "pnpm exec zx --eval 1",
            "pnpm exec node22 -e 1",
            "pnpm exec pypy3 -c 1",
            "pnpm exec sqlite3 x .shell",
            "pnpm exec vim -c 1",
            "pnpm exec env deno eval 1",
            "pnpm exec timeout 5 deno eval 1",
            "pnpm deno eval 1",
            "pnpm -r exec deno eval 1",
            "pnpm recursive exec deno eval 1",
            "pnpm --filter x exec deno eval 1",
            "pnpm --reporter silent deno eval 1",
            "npx deno eval 1",
            "npx -y cowsay hi",
            "npx -p cowsay cowsay hi",
            "npx -p cowsay touch x",
            # Behind `--package`, a shell's or an interpreter's name is one of
            # the package's bins.
            "npx -p cowsay sh run.sh",
            "npx --package=cowsay node .tmp/x.js",
            "npm exec -p cowsay -- tsx .tmp/x.ts",
            "pnpm dlx --package cowsay bash run.sh",
            "pnpm dlx touch x",
            "pnpm dlx prettier@3 --check .",
            "npx vitest run",
            "npm exec -- deno eval 1",
            "npm x deno eval 1",
            "pnpm dlx cowsay hi",
            "mise exec -- deno eval 1",
            "mise x node@20 -- deno eval 1",
            # A path to a program, as the bare line reads one.
            "pnpm exec ./node_modules/.bin/fixturetool",
            # pnpm's dlx shell mode, as #239 read exec's.
            "pnpm dlx -c 'touch x'",
            "pnpm dlx --package cowsay --shell-mode 'cowsay hi'",
            # Forms the guard does not read.
            "pnpm create vite",
            "pnpm with 9 exec tsc",
            "pnpm --no-such-option exec tsc",
            "npm --no-such-option exec tsc",
            "npx --no-such-option tsc",
            # A package bin only in a folder pnpm does not look in: under
            # `--dir`, only that folder's own and, in a workspace, the
            # root's (pnpm 12.9).
            "pnpm --dir nested exec fixturetool",
            "pnpm -C nested exec fixturetool",
            "pnpm exec --dir nested fixturetool",
            "pnpm --reporter silent --dir nested exec fixturetool",
            "pnpm --dir nested --filter y exec fixturetool",
            "pnpm --dir missing exec fixturetool",
            # Outside a workspace, `-w` names no folder.
            "pnpm -w exec fixturetool",
            # npm under another folder or a workspace looks in its bins.
            "npm --prefix nested exec -- fixturetool",
            "npx -w nested fixturetool",
            # mise's own options, and the folder it moves to.
            "mise -q exec -- deno eval 1",
            "mise --cd nested exec -- deno eval 1",
            "mise --no-such-option exec -- tsc",
            # #277: a tool argument puts that tool's bins ahead of `PATH`,
            # so the program's name proves nothing; and an option of
            # `exec`'s the table does not list.
            "mise exec node@24 -- node --version",
            "mise exec npm:cowsay -- touch .tmp/x",
            "mise x node@24 -- pnpm check",
            "mise exec --jobs 2 node@24 -- touch .tmp/x",
            "mise x npm:cowsay -c 'touch .tmp/x'",
            "mise exec --no-such-option -- touch .tmp/x",
            # #277: `yarn dlx` fetches the package it runs.
            "yarn dlx cowsay",
            "yarn dlx --package cowsay touch .tmp/x",
            "yarn --cwd nested dlx cowsay",
            "yarn workspace x dlx cowsay",
            "yarn workspaces foreach -A dlx cowsay",
            "yarn --cwd run dlx cowsay",
            "yarn workspaces foreach -A --exclude run dlx cowsay",
            "yarn workspace x run dlx",
            # #277: npm reads node-options from the file `--userconfig` names.
            "npm --userconfig .tmp/rc run check",
            "npm --userconfig=.tmp/rc exec -- fixturetool",
            # npm takes its settings after the verb too, and expands an
            # unambiguous prefix (npm 11 ran each of these).
            "npm run check --userc .tmp/rc",
            "npm run check --node-o=--import=x",
            "npm run check --scr .tmp/x.sh",
            "npm run check --globalc .tmp/rc",
            "npm test --NODE_OPTIONS=x",
            "npx fixturetool --userc .tmp/rc",
            # A setting every later run reads, and a package npm downloads
            # or a command it runs elsewhere.
            "pnpm config set node-options --import=x",
            "pnpm set script-shell /x",
            "npm config set node-options --import=x",
            "npm init vite",
            "npm create vite",
            "npm explore left-pad -- ls",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(
            self.claude_bash(self.claude, f"pnpm exec touch {self.external / 'x'}").returncode, 2
        )
        for command in (
            "pnpm exec fixturetool --any -e 1",
            "pnpm fixturetool --any",
            "npx fixturetool --any",
            "npm exec -- fixturetool",
            "pnpm exec touch .tmp/x",
            "pnpm exec env CI=1 vitest run",
            "pnpm exec vitest run",
            "pnpm uname -s",
            "pnpm check",
            "pnpm test",
            "pnpm run build",
            "pnpm --filter x check",
            "pnpm -r check",
            "pnpm -v",
            "npm --version",
            "npm run check",
            "npm run check --silent",
            "npm run check -- --userc x",
            "npm ls --global",
            # A script named dlx is not `yarn dlx` (Cubic, #285).
            "yarn run dlx",
            "yarn run dlx -- dlx",
            "pnpm dlx tsx .tmp/x.ts",
            "mise exec -- go test ./...",
            "mise -q exec -- go test ./...",
            "mise exec --deny-net -vv -- go test ./...",
            "mise exec -E ci --jobs 2 -- go test ./...",
            "mise exec --cd nested -- touch .tmp/x",
            "mise run lint",
            "pnpm config get registry",
            "npm init -y",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        # In a workspace, pnpm looks in the root's bin folder from every
        # package too; across packages, a script of any of them is a script.
        (nested / "package.json").write_text(
            '{"name": "nested", "scripts": {"deno": "true"}}', encoding="utf-8"
        )
        (self.claude / "pnpm-workspace.yaml").write_text("packages:\n  - nested\n", encoding="utf-8")
        for command in (
            "pnpm --dir nested exec fixturetool",
            "pnpm -r exec fixturetool",
            "pnpm -w exec fixturetool",
            "pnpm -r deno eval 1",
            # Every package has `deno`, so any selection runs the script.
            "pnpm --filter 'nested...' deno eval 1",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        # A filter the guard cannot resolve may select a package without the
        # script, where pnpm runs the word as a program (pnpm 12.9 printed
        # `Darwin` for `--filter 'b...' uname`, the script only in `a`); and
        # a selector in the exec slot moves it, as pnpm applies one there.
        other = self.claude / "other"
        other.mkdir()
        (other / "package.json").write_text('{"name": "other"}', encoding="utf-8")
        (self.claude / "pnpm-workspace.yaml").write_text(
            "packages:\n  - nested\n  - other\n", encoding="utf-8"
        )
        for command in (
            "pnpm --filter 'other...' deno eval 1",
            "pnpm exec --filter nested fixturetool",
            "pnpm exec -r fixturetool",
            "pnpm exec -w fixturetool",
            "pnpm dlx --filter nested fixturetool",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
        for command in (
            "pnpm -r deno eval 1",
            "pnpm exec -r -- tsx .tmp/x.ts",
            "pnpm exec --filter nested tsc",
            "pnpm -r --include-workspace-root lint",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        # The root is no package `-r` selects: a script only in its manifest
        # is a program in each package (pnpm 12.9 printed `Darwin` for
        # `pnpm -r uname`, the script only in the root's).
        self.assertEqual(self.claude_bash(self.claude, "pnpm -r lint").returncode, 2)
        # Behind a selector the program runs in packages the guard does not
        # place, so it is read from the workspace root too: from a folder
        # deep below, `../../x` stays inside, and from the root it leaves.
        deep = nested / "a" / "b"
        deep.mkdir(parents=True)
        for command in ("pnpm exec -w touch ../../x", "pnpm -r exec touch ../../x"):
            with self.subTest(command=command):
                result = self.claude_bash(deep, command)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.claude_bash(deep, "pnpm exec -w touch x").returncode, 0)

    def test_a_listed_host_that_is_this_machine_is_still_unproven(self) -> None:
        """`worktree.pushHosts` widens which hosts are remote, never this
        machine: a listed `localhost` or loopback address is still read as
        a repository here. A listed host matches exactly, in any case."""
        listed = ("localhost", "127.0.0.1", "gitlab.com", "github.com")
        for url in (
            "ssh://localhost/repo",
            "git@localhost:repo",
            "ssh://127.0.0.1/repo",
            "ssh://%67itlab.com/repo",
            "https://sub.gitlab.com/repo",
            "https://gitlab.com.evil/repo",
        ):
            with self.subTest(url=url):
                self.assertIsNone(MODULE.git_url_local_path(url, listed))
        for url in (
            "https://gitlab.com/veda-hq/veda.git",
            "git@GitLab.com:veda-hq/veda.git",
            "ssh://git@gitlab.com:2222/veda-hq/veda.git",
            "https://github.com./veda-hq/veda.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(MODULE.git_url_local_path(url, listed), "")
        self.assertIsNone(MODULE.git_url_local_path("https://github.com/x/y", ()))
        self.assertEqual(MODULE.DEFAULT_PUSH_HOSTS, ("github.com",))

    def test_git_push_through_a_local_remote_is_unproven(self) -> None:
        """A remote's URL, push URL, and each `url.<base>.insteadOf` or
        `pushInsteadOf` rewrite of a URL are read from the config; a bare
        `git push` reads every remote and each name it may pick (#200)."""
        outside = self.external / "repo"
        git(self.main, "remote", "add", "origin", "https://github.com/veda-hq/veda.git")
        git(self.main, "config", "branch.claude-task.pushRemote", str(outside))
        for command, expected in (
            ("git push", 2),
            ("git push --all", 2),
            ("git push origin HEAD:x", 0),
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, expected, result.stderr)
        git(self.main, "config", "--unset", "branch.claude-task.pushRemote")
        git(self.main, "config", "branch.claude-task.remote", ".")
        result = self.claude_bash(self.claude, "git push")
        self.assertEqual(result.returncode, 0, result.stderr)
        git(self.main, "remote", "add", "loc", str(outside))
        git(self.main, "remote", "add", "rel", "../../../../external/repo")
        git(self.main, "remote", "add", "pu", "https://github.com/veda-hq/pu.git")
        git(self.main, "config", "remote.pu.pushurl", f"file://{outside}")
        git(self.main, "remote", "add", "gh", "https://mirror.invalid/gh.git")
        git(self.main, "config", f"url.{self.external}/.pushInsteadOf", "https://mirror.invalid/")
        git(self.main, "remote", "add", "Up", "https://github.com/veda-hq/up.git")
        for command in (
            "git push loc HEAD:x",
            "git push rel HEAD:x",
            "git push pu HEAD:x",
            "git push gh HEAD:x",
            "git push https://mirror.invalid/gh.git HEAD:x",
            "git push up HEAD:x",
            "git push",
            "git push -u",
            "git push --tags",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)
        for command in ("git push origin HEAD:x", "git push Up HEAD:x"):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_inspection_flags_preserve_reads_and_deny_ambiguous_writes(self) -> None:
        reads = ("git diff --stat", "git show HEAD", "git log -1 --oneline", "git diff -- --output=filename", "git show -- --ext-diff")
        writes = ("git diff --output", "git diff --output=", "git diff --ext-diff", "git log --textconv", "git diff --out=result", "git rev-list --unknown-write-option", "git --paginate log", "git log --pretty --output=outside.patch")
        for cwd in (self.claude, self.main, self.manual):
            for command, expected in [(command, 0) for command in reads] + [(command, 2) for command in writes]:
                with self.subTest(cwd=cwd, command=command):
                    result = self.claude_bash(cwd, command)
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_managed_task_resolves_relative_shell_navigation(self) -> None:
        relative_main = os.path.relpath(self.main, self.claude)
        inspection = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": f"cd {relative_main} && git status --short"},
        )
        mutation = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": f"cd {relative_main} && touch changed.txt"},
        )
        self.assertEqual(inspection.returncode, 0, inspection.stderr)
        self.assertEqual(mutation.returncode, 2, mutation.stderr)
        self.assertIn("outside this session's Claude worktree", mutation.stderr)

        unresolved = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": 'cd "$OTHER_WORKTREE" && touch changed.txt'},
        )
        self.assertEqual(unresolved.returncode, 2, unresolved.stderr)
        self.assertIn("could not be resolved", unresolved.stderr)

    def test_managed_task_rejects_conditional_shell_navigation(self) -> None:
        relative_main = os.path.relpath(self.main, self.claude)
        result = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={
                "command": (
                    f"cd {relative_main} || cd {self.claude}; "
                    "touch changed.txt"
                )
            },
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_rejects_wrapped_shell_navigation(self) -> None:
        relative_main = os.path.relpath(self.main, self.claude)
        commands = (
            f"! cd {relative_main}; touch changed.txt",
            f"builtin cd {relative_main}; touch changed.txt",
            f"command cd {relative_main}; touch changed.txt",
            f"command -p git -C {relative_main} branch unsafe-branch",
            f"command -- git -C {relative_main} branch unsafe-branch",
            f"env git -C {relative_main} branch unsafe-branch",
            f'env -S "git -C {relative_main} branch unsafe-branch"',
            f"exec git -C {relative_main} branch unsafe-branch",
            f"time git -C {relative_main} branch unsafe-branch",
            f"nice git -C {relative_main} branch unsafe-branch",
            f"noglob cd {relative_main}; touch changed.txt",
            f"if cd {relative_main}; then touch changed.txt; fi",
            f"command git -C {relative_main} branch unsafe-branch",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("BLOCKED:", result.stderr)

    def test_managed_task_rejects_directory_stack_navigation(self) -> None:
        relative_main = os.path.relpath(self.main, self.claude)
        commands = (
            f"pushd {relative_main}; touch changed.txt",
            "popd; touch changed.txt",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                # Negative control before directory-stack parsing:
                # AssertionError: 0 != 2
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_navigation_words_as_arguments_remain_allowed(self) -> None:
        commands = (
            "touch cd",
            "touch -- -C",
            "rg cd tracked.txt && touch changed.txt",
            "if rg cd tracked.txt; then touch changed.txt; fi",
            "rg cd tracked.txt || touch changed.txt",
            "rg git -C tracked.txt && touch changed.txt",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_managed_task_resolves_cumulative_git_c_paths(self) -> None:
        temp_root = self.main.parent
        relative_root = os.path.relpath(temp_root, self.claude)
        inspection = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": f"git -C {relative_root} -C main status --short"},
        )
        mutation = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": f"git -C {relative_root} -C main branch new-branch"},
        )
        self.assertEqual(inspection.returncode, 0, inspection.stderr)
        self.assertEqual(mutation.returncode, 2, mutation.stderr)
        self.assertIn("outside this session's Claude worktree", mutation.stderr)

        unresolved = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": 'git -C "$OTHER_WORKTREE" branch new-branch'},
        )
        self.assertEqual(unresolved.returncode, 2, unresolved.stderr)
        self.assertIn("could not be resolved", unresolved.stderr)

    # The forms once refused with `-C` and allowed without it: control
    # operators, subshells and wrappers.
    GIT_C_FORMS = (
        "{git} commit --amend --no-edit",
        "{git} commit --amend --no-edit || true",
        "({git} commit --amend --no-edit)",
        "GIT_EDITOR=true {git} commit --amend",
        "env GIT_EDITOR=true {git} commit --amend",
        "command {git} commit --amend --no-edit",
        "time {git} commit --amend --no-edit",
        "nice {git} commit --amend --no-edit",
        "exec {git} commit --amend --no-edit",
        "! {git} commit --amend --no-edit",
        "{git} log -1 --format='%(trailers)'",
        "{git} log -1 --format='%(trailers)' || true",
        "GIT_PAGER=cat {git} log -1 --format='%(trailers:key=Signed-off-by,valueonly)'",
        "{git} log --oneline HEAD --not main",
        "{git} rev-list --count HEAD --not main || true",
        "{git} commit --amend --no-edit && {git} log -1 --format='%(trailers)'",
    )

    def test_git_c_own_worktree_is_judged_as_the_plain_command(self) -> None:
        subdirectory = self.claude / "sub"
        subdirectory.mkdir()
        relative = os.path.relpath(self.claude, subdirectory)
        for form in self.GIT_C_FORMS:
            for cwd, git_c in (
                (self.claude, "git"),
                (self.claude, f"git -C {self.claude}"),
                (self.claude, "git -C ."),
                (subdirectory, f"git -C {self.claude}"),
                (subdirectory, f"git -C {relative}"),
            ):
                command = form.format(git=git_c)
                with self.subTest(cwd=str(cwd), command=command):
                    result = self.invoke(
                        cwd, tool_name="Bash", tool_input={"command": command}
                    )
                    # Negative control before these forms were read, `|| true`, wrapper and
                    # subshell forms only: AssertionError: 2 != 0 ... BLOCKED:
                    # mutation targets could not be resolved
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_c_other_checkout_stays_refused_in_every_form(self) -> None:
        for form in self.GIT_C_FORMS:
            if "commit" not in form:
                # Read-only inspection of another checkout is allowed with
                # or without -C; only its mutations are confined.
                continue
            for other in (self.main, self.manual):
                command = form.format(git=f"git -C {other}")
                with self.subTest(command=command):
                    result = self.invoke(
                        self.claude, tool_name="Bash", tool_input={"command": command}
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("outside this session's Claude worktree", result.stderr)

    def test_reads_of_another_checkout_pass_from_the_worktree(self) -> None:
        """veda#66: kavach 0.6.0 refused these as writes to the other
        checkout, or as "mutation targets could not be resolved"."""

        for command in (
            f'git -C {self.main} ls-tree -r --name-only main | grep -iE "tracked|other"',
            f"git -C {self.main} grep -n -i -E 'base|x' main -- ':!.gitignore'",
            f"git -C {self.main} cat-file -p main:tracked.txt",
            "gh api repos/o/r/contents/package.json --jq .content | base64 -d",
            f"shasum -a 256 {self.main}/tracked.txt",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            f"git -C {self.main} grep -O 'touch {self.external}/x' base",
            f"git -C {self.main} grep --open-files-in-pager=vi base",
            f"base64 -o {self.external}/x < {self.main}/tracked.txt",
            f"openssl x509 -in cert.pem -out {self.external}/x",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_curl_and_trusted_root_from_each_checkout(self) -> None:
        """veda#195. kavach 0.7.1 refused a curl loop everywhere. From the
        session's own worktree, it passed four curl forms that write where a
        config or a `-w` format says. `gh attestation trusted-root` writes
        gh's TUF cache, so it passes only where every gh call does."""

        loop = "for r in a b; do curl -sS https://api.github.com/repos/o/$r; done"
        for cwd in (self.claude, self.main):
            with self.subTest(cwd=cwd):
                result = self.claude_bash(cwd, loop)
                self.assertEqual(result.returncode, 0, result.stderr)
        result = self.claude_bash(self.claude, "gh attestation trusted-root")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.claude_bash(self.main, "gh attestation trusted-root")
        self.assertEqual(result.returncode, 2, result.stderr)
        result = self.claude_bash(self.claude, "curl -sS -o out.json https://x.example")
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            f"curl -s -w '%output{{{self.external}/x}}x' file://{self.main}/tracked.txt",
            f"printf 'output = \"{self.external}/x\"' | curl -s -K - https://x.example",
            "curl -s -K cfg https://x.example",
            "HOME=. curl -s https://x.example",
            "CURL_HOME=. curl -s https://x.example",
            "XDG_CONFIG_HOME=. curl -s https://x.example",
            "HOME=.; echo $(curl -s https://x.example)",
            f"SSLKEYLOGFILE={self.external}/x curl -s https://x.example",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("`curl` with a config", result.stderr)
        # The hook's environment stands for the Bash tool's: a default config
        # there, or a variable naming a file curl writes, leaves curl unproven.
        disabled = "for r in a b; do curl -q -sS https://api.github.com/repos/o/$r; done"
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".curlrc").write_text('output = "/elsewhere/x"\n')
            configured = {**hermetic_git_env(), "HOME": home, "CURL_HOME": home, "XDG_CONFIG_HOME": home}
            result = self.claude_bash(self.main, loop, env=configured)
            self.assertEqual(result.returncode, 2, result.stderr)
            result = self.claude_bash(self.main, disabled, env=configured)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.claude_bash(self.claude, loop, env=configured)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("`curl -q` first skips the config", result.stderr)
            result = self.claude_bash(self.claude, disabled, env=configured)
            self.assertEqual(result.returncode, 0, result.stderr)
        keylog = {**hermetic_git_env(), "SSLKEYLOGFILE": f"{self.external}/keys"}
        result = self.claude_bash(self.main, disabled, env=keylog)
        self.assertEqual(result.returncode, 2, result.stderr)
        # A wrapper around such a curl is not named as a second unknown program.
        for wrapper in ("env", "timeout 5", "nohup"):
            with self.subTest(wrapper=wrapper):
                result = self.claude_bash(self.claude, f"{wrapper} curl -K cfg https://x.example")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("`curl` with a config", result.stderr)
                self.assertNotIn("a program whose writes the guard does not know", result.stderr)

    def test_brief_6_reads_pass_from_each_checkout(self) -> None:
        """veda#6. kavach 0.7.3 refused `claude --version` and an attached
        `git log -S'…'` everywhere, naming `claude` and `git log`."""

        clean = {
            key: value for key, value in hermetic_git_env().items()
            if not key.startswith("BUN_") and key != "NODE_OPTIONS"
        }
        for cwd in (self.claude, self.main):
            for command in (
                "claude --version",
                "claude -v",
                "ls -A . 2>/dev/null",
                "git log -S'base' --oneline",
                "git log -G'ba.e' --oneline -- tracked.txt",
            ):
                with self.subTest(cwd=cwd, command=command):
                    result = self.claude_bash(cwd, command, env=clean)
                    self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("claude -p hi", "claude --help"):
            with self.subTest(command=command):
                result = self.claude_bash(self.main, command, env=clean)
                self.assertEqual(result.returncode, 2, result.stderr)
        result = self.claude_bash(self.claude, f"git log -Sbase --output={self.external}/x")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("outside this session's Claude worktree", result.stderr)
        # The hook's environment stands for the Bash tool's: a program
        # BUN_OPTIONS or NODE_OPTIONS loads runs before the version prints.
        for name in ("BUN_OPTIONS", "NODE_OPTIONS"):
            with self.subTest(name=name):
                moved = {**clean, name: f"--preload {self.external}/p.js"}
                result = self.claude_bash(self.main, "claude --version", env=moved)
                self.assertEqual(result.returncode, 2, result.stderr)
                result = self.claude_bash(self.claude, "claude --version", env=moved)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("`claude` with a `BUN_` variable or `NODE_OPTIONS` set", result.stderr)
                self.assertNotIn("a program whose writes the guard does not know", result.stderr)
        result = self.claude_bash(self.claude, "BUN_OPTIONS=--preload=./p.js claude --version", env=clean)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("`claude` with a `BUN_` variable or `NODE_OPTIONS` set", result.stderr)

    def test_git_c_own_worktree_keeps_every_other_refusal(self) -> None:
        commands = (
            # cd under control flow or a wrapper still fails closed, so a
            # relative -C can never resolve from a directory the model lost.
            f"cd {self.main} || git -C . commit --amend --no-edit",
            f"(cd {self.main} && git -C . commit --amend --no-edit)",
            f"builtin cd {self.main}; git -C . commit --amend --no-edit",
            # Repository selection and lookup changes stay refused.
            f"git -C {self.claude} -c core.hooksPath=/dev/null commit --amend",
            f"git -C {self.claude} --git-dir={self.main}/.git commit --amend",
            f"PATH=/tmp git -C {self.claude} commit --amend --no-edit",
            f"command -p git -C {self.claude} commit --amend --no-edit",
            f"env -C {self.main} git -C . commit --amend --no-edit",
            f'git -C "$OTHER_WORKTREE" commit --amend --no-edit || true',
            f"xargs git -C {self.claude} commit --amend --no-edit",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("BLOCKED:", result.stderr)

    def test_reviewed_redirections_open_no_file(self) -> None:
        """`2>&1`, `>&2` and /dev/null targets resolve; every other one fails closed.

        Once any `<` or `>` made the scanner give up, so
        `grep -rl x . 2>/dev/null | head` was refused although the same
        command without the redirection passed.
        """

        (self.claude / "victim.txt").write_text("x", encoding="utf-8")
        allowed = (
            "grep -rl base . 2>/dev/null | head",
            "grep base tracked.txt 2>&1 | head -5",
            "git log -1 --format=%B 2>&1",
            "git status --short >/dev/null",
            "ls 2>>/dev/null",
            "ls &>/dev/null",
            "ls &>>/dev/null",
            "ls >|/dev/null",
            "ls > /dev/null 2>&1",
            "ls >&2",
            "ls 3>&- >&-",
            # Digits alone are a descriptor in bash, zsh and sh: a closed one
            # fails with "Bad file descriptor" and creates no file `123`.
            "ls >&123",
            "2>/dev/null ls",
            "(ls 2>/dev/null)",
            "rm -f victim.txt 2>/dev/null",
            "git commit --amend --no-edit 2>&1 | tail -3",
            # Input opens a file for reading only.
            "ls < tracked.txt",
            "wc -l <tracked.txt",
            "cat 0< tracked.txt <&0 <&-",
            "cat <<< 'some text'",
            "wc -l <tracked.txt; echo x",
            "cat <tracked.txt | head -1",
            "cat <tracked.txt>/dev/null",
            "cat < <(ls)",
        )
        for command in allowed:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        unresolved = (
            "ls > out.txt",
            "ls >> out.txt",
            "ls >& out.txt",
            "ls &> out.txt",
            "ls 2>/dev/nullx",
            "ls >/dev/null/x",
            "ls >&1x",
            # zsh, the Bash tool's shell here, writes a file named `3-`.
            "ls 4>&3-",
            "ls >&9-",
            "ls 2>& 1",
            "ls >'/dev/null'",
            "cat <<EOF",
            # `<>` opens its file for writing too, creating it.
            "cat <> tracked.txt",
            "ls >(cat)",
            # A quoted digit is an argument, so this runs a program named 2.
            '"2">/dev/null ls',
        )
        for command in unresolved:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)
        # `²` is not a descriptor in any shell: it stays touch's operand, here
        # a link out of the worktree (str.isdigit() would have dropped it).
        (self.claude / "²").symlink_to(self.external / "linked.txt")
        outside = (
            "touch ²>/dev/null",
            f"rm -f {self.external / 'x'} 2>/dev/null",
            f"git -C {self.main} commit --amend --no-edit 2>&1 | tail -3",
        )
        for command in outside:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)

    def test_a_for_header_writes_nothing(self) -> None:
        """Every `for` loop was once refused, its body unread."""

        allowed = (
            'for n in 1 2; do sed -n "${n},5p" tracked.txt; echo ---; done; '
            "git stash list | head -0; git show main:tracked.txt | grep -c base",
            "for f in tracked.txt; do git log -1 --format=%h -- $f; done",
            "for n; do echo $n; done",
            "for n in a b\ndo\n  sed -n \"${n}p\" tracked.txt\ndone",
            "while read -r line; do echo $line; done",
            "read -rs answer rest",
            "read -r -- line",
            "read",
            # The quiet-machine check before a heavy emulator run.
            "pgrep -fl qemu-system",
            "pgrep -fl GradleDaemon; pgrep -fl detox; uptime",
            "ps -axo pid,command | grep -c gradle",
            # Read-only substitutions in a header.
            "for n in $(ls); do echo $n; done",
        )
        for command in allowed:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        unresolved = (
            # The variable makes the body's path unknown.
            "for n in a b; do touch made-$n.txt; done",
            # The name may be exported in the Bash tool's shell, which the
            # hook cannot see, so a write on the same line fails closed.
            "for n in a b; do touch made.txt; done",
            "read -r line; touch made.txt",
            "while read -r line; do rm -f victim.txt; done",
            # These names change what later segments run or which repository.
            "for PATH in /tmp; do git status; done",
            "for GIT_DIR in /tmp; do git commit --amend; done",
            '"for" n in a b; do echo; done',
            "for ((i=0;i<2;i++)); do echo; done",
            # A substitution that may write is still refused.
            "for n in $(touch made.txt); do echo $n; done",
            "pkill -f qemu-system",
            # zsh's lowercase specials and exported names steer later segments.
            "for path in /tmp; do git status; done",
            "zsh -c 'for path in /tmp; do git status; done'",
            "for cdpath in /tmp; do cd x; done",
            "for npm_config_prefix in /tmp; do echo; done",
            "read PATH; touch made.txt",
            "read -r path; touch made.txt",
            "read -a commands",
            "read -A fpath",
            # zsh's -p reads the coprocess: PATH is then a name, not a prompt.
            "read -p PATH; touch made.txt",
            "read -e words",
            "read -a words",
            "read 'x?prompt'",
            "read -k x",
            # A body runs once per iteration; one modelled `cd` would be short.
            "for n in a b; do cd ..; done; touch made.txt",
            "while true; do cd ..; done; touch made.txt",
            "until false; do cd ..; done; touch made.txt",
        )
        for command in unresolved:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)
        result = self.claude_bash(
            self.claude, f"for n in a b; do rm -f {self.external / 'x'}; done"
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("BLOCKED:", result.stderr)
        for command in ("git stash list", "git stash show -p", "git stash list --oneline"):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))
        for command in ("git stash", "git stash pop", "git stash list --output=x"):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_sed_empty_suffix_program_is_a_file_only_if_it_exists(self) -> None:
        """BSD `sed -i ''` reads the next word as the program, GNU as a file.

        sed -i rewrites only files it can open, so that word is a target only
        when it names an existing path.
        """

        (self.claude / "edited.txt").write_text("import x\n", encoding="utf-8")
        outside = self.external / "existing.txt"
        outside.write_text("x\n", encoding="utf-8")
        allowed = (
            "sed -i '' '/^import/d' edited.txt",
            "sed -i '' '/^import/d; s/a/b/' edited.txt",
            f"sed -i '' '/^import/d' {self.claude / 'edited.txt'}",
            "sed -i '' 's/a/b/' edited.txt 2>&1",
        )
        for command in allowed:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        refused = (
            # The word names an existing file outside: GNU sed would edit it.
            f"sed -i '' '{outside}' edited.txt",
            f"sed -i '' '/^import/d' {outside}",
            f"sed -i '' -e 's/a/b/' {outside}",
        )
        for command in refused:
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)

    def test_managed_task_confines_mutation_path_operands(self) -> None:
        outside_commands = (
            f"rm {self.external / 'removed.txt'}",
            f"chmod 600 {self.external / 'chmod-target.txt'}",
            f"chown 1000 {self.external / 'chown-target.txt'}",
            f"chgrp 1000 {self.external / 'chgrp-target.txt'}",
            f"cp tracked.txt {self.external / 'copied.txt'}",
            f"cp -t {self.external} tracked.txt",
            f"install -d {self.external / 'installed-directory'}",
            f"mv movable.txt {self.external / 'moved.txt'}",
            f"git worktree add {self.external / 'new-worktree'} HEAD",
            f"git worktree add -b review-test {self.external / 'branched-worktree'} HEAD",
            f"sed --in-place s/base/changed/ {self.external / 'edited.txt'}",
            f"find {self.external} -delete",
            f"find . -fprint {self.external / 'find-report.txt'}",
            f"truncate -s 0 {self.external / 'truncated.txt'}",
            f"tee {self.external / 'tee-output.txt'}",
            f"dd if=/dev/null of={self.external / 'dd-output.txt'}",
            f"time rm {self.external / 'timed-remove.txt'}",
            f"time -p chmod 600 {self.external / 'timed-chmod-target.txt'}",
            f"nice -n 5 chown 1000 {self.external / 'nice-chown-target.txt'}",
            f"sh -c 'rm {self.external / 'nested-shell-remove.txt'}'",
            f"bash -c 'cp tracked.txt {self.external / 'nested-shell-copy.txt'}'",
        )
        for command in outside_commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)

        unresolved_commands = (
            'rm "$REMOVE_TARGET"',
            'chmod 600 "$CHMOD_TARGET"',
            'chown 1000 "$CHOWN_TARGET"',
            'chgrp 1000 "$CHGRP_TARGET"',
            'cp tracked.txt "$COPY_TARGET"',
            'git worktree add "$WORKTREE_TARGET" HEAD',
            'find "$FIND_TARGET" -delete',
            'find . -fprint "$FIND_REPORT"',
            'truncate -s 0 "$TRUNCATE_TARGET"',
            'tee "$TEE_TARGET"',
            'dd if=/dev/null "of=$DD_TARGET"',
            'time rm "$TIMED_REMOVE_TARGET"',
        )
        for command in unresolved_commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

        inside_commands = (
            "rm removable.txt",
            "chmod 600 tracked.txt",
            'chmod "$MODE" tracked.txt',
            "chmod --reference=/tmp/reference-mode tracked.txt",
            "chown 1000 tracked.txt",
            'chown "$OWNER" tracked.txt',
            "chown --reference=/tmp/reference-owner tracked.txt",
            "chgrp 1000 tracked.txt",
            "cp tracked.txt copied.txt",
            f"cp {self.external / 'readable-source.txt'} copied-from-outside.txt",
            "ln -s tracked.txt inside-link.txt",
            "git worktree add nested-worktree HEAD",
            "sed --in-place s/base/changed/ tracked.txt",
            "find . -delete",
            "find . -fprint find-report.txt",
            "truncate -s 0 truncated.txt",
            "tee tee-output.txt",
            "dd if=/dev/null of=dd-output.txt",
            "time rm removable.txt",
            "nice -n 5 chmod 600 tracked.txt",
            "sh -c 'rm removable.txt'",
            "bash -lc 'cp tracked.txt nested-shell-copy.txt'",
            "time pnpm test",
            "nice pnpm test",
        )
        for command in inside_commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_link_that_leads_out_is_refused(self) -> None:
        """A link makes every write through it a write where it leads, and
        one the same command makes does not exist when the guard looks
        (veda#110): what it leads to counts as written."""

        main_file = self.main / "tracked.txt"
        refused = (
            f"ln -s {self.main} wout && touch wout/x.txt",
            f"ln -s {self.main} wout",
            f"ln {main_file} hard-link.txt",
            f"ln -sf {main_file} .tmp-link",
            f"ln -s -t . {main_file}",
            f"ln --symbolic --target-directory=. {main_file}",
            f"ln -s {main_file}",
            f"ln -s {self.external / 'link-target.txt'} inside-link.txt",
            "ln -s ../../../escaped wout",
            "ln ../../../tracked.txt hard-up.txt",
            "mkdir -p sub && ln -sr ../../../tracked.txt sub/relative-up.txt",
            "ln --sym ../../../tracked.txt short-option.txt",
            "ln -S.s ../../../tracked.txt suffixed-hard.txt",
            f"cp -s {main_file} sym-copy.txt",
            f"cp -l {main_file} hard-copy.txt",
            f"cp -al {self.main} tree-copy",
            f"cp --symbolic-link {main_file} sym-copy.txt",
            f"cp --link {main_file} hard-copy.txt",
            f"cp --sym {main_file} sym-copy.txt",
        )
        for command in refused:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.main / "x.txt").exists())
        # The link leads inside, but a later write goes through it before it
        # exists (`a/..` is the link's target's parent, not `x/y/z`), or a
        # move re-aims a relative link. Each such write is unprovable.
        (self.claude / "deep" / "er").mkdir(parents=True)
        (self.claude / "deep" / "er" / "S").symlink_to("../..")
        (self.claude / "kept").symlink_to("deep")
        through = (
            "mkdir -p x/y/z && ln -s ../../.. x/y/z/a && touch x/y/z/a/../../../escaped.txt",
            "ln -s deep/er d1 && cd d1/../.. && touch escaped.txt",
            "mv deep/er/S S2 && touch S2/escaped.txt",
            "mv deep/er/S S3 && truncate -s 0 S3",
            "cp -R deep copy && touch copy/er/S/escaped.txt",
            "ln -sfn deep/er kept && touch kept/../../escaped.txt",
            "sh -c 'ln -s deep/er q && touch q/../../escaped.txt'",
            "ln -s deep/er q5 && sh -c 'touch q5/../../escaped.txt'",
            "ln -s README.md readme-link.md && touch readme-link.md",
        )
        for command in through:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)
        # A `-t` value is a folder, never flags: `s` there is no `-s`, so this
        # stays a hard link read from the working directory (GNU ln).
        self.assertEqual(
            MODULE.link_modes("ln", ["-ts/b/c/d", "../../../tracked.txt"]), {"hard"}
        )
        self.assertEqual(
            MODULE.link_modes("ln", ["--target-directory", "s", "x"]), {"hard"}
        )
        self.assertEqual(MODULE.link_modes("ln", ["-S", "s", "x", "y"]), {"hard"})
        self.assertEqual(MODULE.link_modes("ln", ["-sr", "x", "y"]), {"symbolic", "relative"})
        self.assertEqual(MODULE.link_modes("cp", ["-al", "x", "y"]), {"hard"})
        self.assertEqual(MODULE.link_modes("cp", ["--sym", "x", "y"]), {"symbolic"})
        self.assertEqual(MODULE.link_modes("cp", ["-S.s", "x", "y"]), set())
        self.assertEqual(MODULE.link_modes("mv", ["-s", "x", "y"]), set())
        self.assertEqual(
            MODULE.link_sources(["../../../tracked.txt"], "s/b/c/d", self.claude, {"hard"}),
            [(self.claude / "../../../tracked.txt").resolve()],
        )
        allowed = (
            "ln -s tracked.txt inside-link.txt",
            "ln tracked.txt hard-inside.txt",
            f"ln -s {self.claude / 'tracked.txt'} absolute-inside.txt",
            "mkdir -p sub && ln -s ../tracked.txt sub/up-link.txt",
            "mkdir -p deep/er && ln -s ../../tracked.txt deep/er/two-up.txt",
            "mkdir -p rel && ln -sr tracked.txt rel/relative.txt",
            "ln -s tracked.txt read-link.txt && cat read-link.txt",
            "mv tracked.txt moved.txt && touch moved.txt",
            "mkdir -p made && touch made/file.txt",
            "cp tracked.txt plain-copy.txt",
            f"cp {main_file} copied-from-main.txt",
            f"cp -S.s {main_file} suffix-is-no-link.txt",
            f"cp --suffix=s {main_file} long-suffix-is-no-link.txt",
        )
        for command in allowed:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_managed_task_rejects_ambiguous_mutator_destinations(self) -> None:
        commands = (
            f"find -Z {self.external} -delete",
            f"truncate --unknown {self.external / 'truncated.txt'}",
            f"tee --unknown {self.external / 'tee-output.txt'}",
            f"dd unsupported {self.external / 'dd-output.txt'}",
            f"rsync tracked.txt {self.external / 'rsync-output.txt'}",
            f"unknown --output={self.external / 'unknown-output.txt'}",
            'unknown "$UNKNOWN_TARGET"',
            'unknown "--output=$UNKNOWN_TARGET"',
            f"curl -o{self.external / 'curl-output.txt'} https://example.test",
            f"tar -cf{self.external / 'archive.tar'} tracked.txt",
            "sh script-that-cannot-be-inspected.sh",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                unresolved = (
                    "$" in command
                    or "--unknown" in command
                    or "unsupported" in command
                    or " -Z " in command
                    or command.startswith(
                        ("curl -o", "tar -cf", "sh script", "unknown")
                    )
                )
                if unresolved:
                    self.assertIn("could not be resolved", result.stderr)
                else:
                    self.assertIn(
                        "outside this session's Claude worktree", result.stderr
                    )

    def test_managed_task_rejects_non_shell_inline_programs(self) -> None:
        commands = (
            (
                "python3 -c 'from pathlib import Path; "
                'Path("..", "..", "escaped").write_text("x")\''
            ),
            (
                "python3 -Ic 'from pathlib import Path; "
                'Path("..", "..", "escaped").write_text("x")\''
            ),
            (
                "python3 -X dev -W ignore -c 'from pathlib import Path; "
                'Path("..", "..", "escaped").write_text("x")\''
            ),
            (
                "julia -e 'open(joinpath(\"..\", \"..\", \"escaped\"), "
                '\"w\") do io; write(io, \"x\"); end\''
            ),
            (
                "pwsh -Command '$parts = @(\"..\", \"..\", \"escaped\"); "
                "Set-Content -Path ([IO.Path]::Combine($parts)) -Value x'"
            ),
            (
                "node --eval 'require(\"fs\").writeFileSync("
                '"..".concat(String.fromCharCode(47), "..", '
                'String.fromCharCode(47), "escaped"), "x")\''
            ),
            (
                "bun -e 'Bun.write(String.fromCharCode(46,46,47,46,46,47,"
                "101,115,99,97,112,101,100), \"x\")'"
            ),
            'ruby -e \'File.write(File.join("..", "..", "escaped"), "x")\'',
            (
                "perl -MFile::Spec -e 'open(F, \">\", "
                'File::Spec->catfile("..", "..", "escaped"))\''
            ),
            (
                "php -r 'file_put_contents(join(DIRECTORY_SEPARATOR, "
                'array("..", "..", "escaped")), "x");\''
            ),
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_rejects_non_shell_interpreter_script_files(self) -> None:
        for command in (
            "python3 scripts/task.py",
            "python3 -I scripts/task.py",
            "python3.12 scripts/task.py",
            "node scripts/task.js",
            "node --import tsx scripts/task.ts",
            "bun scripts/task.ts",
            "ruby scripts/task.rb",
            "perl scripts/task.pl",
            "php scripts/task.php",
            "lua scripts/task.lua",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_read_only_shell_segment_does_not_poison_a_compound_command(self) -> None:
        """A read-only `bash -n` beside a mutation must not deny the whole line.

        `shell_is_read_only` needs EVERY segment to be read-only, so a compound
        command containing one mutation arrives at `mutation_directories`
        entire. The nested-program branch there fails closed on any shell not
        running a `-c` program, which refused `rm -f x && bash -n y` even
        though each half is allowed alone. Found by running the command, not by
        reading the parser.
        """

        (self.claude / "victim.txt").write_text("x", encoding="utf-8")
        for command in (
            "rm -f victim.txt && bash -n scripts/task.sh",
            "bash -n scripts/task.sh && touch made.txt",
            "touch made.txt && bash --version",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                # Negative control, the read-only short-circuit
                # before the nested-shell branch reverted to `and False`:
                #   all three subTests
                #   AssertionError: 2 != 0 : BLOCKED: shell mutation target
                #   could not be resolved
                # This is the assertion defending the fix -- the denial it
                # catches is the poisoned compound command itself, not a
                # fixture or import failure. Confirmed.
                self.assertEqual(result.returncode, 0, result.stderr)
        # The mutating half is still gated, and an executing shell still fails
        # closed, so the skip cannot be reached by dropping the -n.
        for command, expected in (
            (f"rm -f {self.external / 'victim.txt'} && bash -n scripts/task.sh", 2),
            ("touch made.txt && bash scripts/task.sh", 2),
            ("touch made.txt && bash -v scripts/task.sh", 2),
        ):
            with self.subTest(denied=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_toolchain_managers_stay_behind_the_worktree_gate(self) -> None:
        """`mise`, `pod`, `bundle` and `gem` are runners, not read-only commands.

        Naming them makes their command lines parseable, which is the whole
        fix -- an executable absent from every set is treated as a possible
        interpreter and refused with a message about mutation targets. It does
        NOT claim they write nothing, so each must still be refused from a
        checkout this session does not own. For mise that is measured, not
        assumed: `--version` refreshes a cache and the first config read
        records the file under mise's state directory.

        A reviewed runner may invoke an interpreter as its own argument. An
        inline program it hands one (`mise exec -- node -e`) is refused as
        the bare spelling is (#243), on `pnpm exec`, `npx` and `npm exec` too,
        pinned below; a script file it runs (`mise exec -- node x.js`) is the
        runner limit, bounded by the worktree gate every command here faces.
        """

        for command in (
            "mise",
            "mise --version",
            "mise ls",
            "mise install",
            "mise exec -- node .tmp/x.js",
            "pod install",
            "bundle exec fastlane",
            "gem list",
        ):
            with self.subTest(command=command):
                owned = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                # Negative control, `"mise"` removed from
                # GENERIC_SCOPED_COMMANDS: every mise subTest fails here with
                #   AssertionError: 2 != 0 : BLOCKED: mutation targets could
                #   not be resolved
                # which is the refusal this change fixes.
                self.assertEqual(owned.returncode, 0, owned.stderr)
                for cwd in (self.main, self.manual):
                    refused = self.invoke(
                        cwd, tool_name="Bash", tool_input={"command": command}
                    )
                    self.assertEqual(refused.returncode, 2, refused.stderr)
                    self.assertIn("Claude-managed worktree", refused.stderr)
        # Declared path operands stay confined even for a reviewed runner.
        escape = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": f"pod install --project-directory={self.external}"},
        )
        self.assertEqual(escape.returncode, 2, escape.stderr)
        self.assertIn("outside this session's Claude worktree", escape.stderr)
        # The same for every runner: these ran until #243, as the set's
        # standing contract, and are refused as unproven since.
        for command in (
            "mise exec -- node -e '1'",
            "pnpm exec node -e '1'",
            "npx node -e '1'",
            "npm exec node -e '1'",
        ):
            with self.subTest(inline=command):
                result = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("mutation targets could not be resolved", result.stderr)

    def test_retired_fnm_is_an_unknown_executable(self) -> None:
        """fnm was replaced by mise, so the guard no longer reviews it.

        Even this session's own worktree refuses it, as it refuses every unlisted
        executable is: it might be an interpreter, so its targets
        cannot be proved. Its read-only spellings no longer pass from the
        primary checkout either.
        """

        for command in (
            "fnm",
            "fnm list",
            "fnm --version",
            "fnm install 22",
            "fnm exec --using=22 node -e '1'",
        ):
            with self.subTest(command=command):
                owned = self.invoke(
                    self.claude, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(owned.returncode, 2, owned.stderr)
                self.assertIn("mutation targets could not be resolved", owned.stderr)
                primary = self.invoke(
                    self.main, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(primary.returncode, 2, primary.stderr)

    def test_version_queries_and_noexec_run_from_any_checkout(self) -> None:
        """The node probes of the fnm/node brief, plus what must stay denied.

        These write nothing, so they are read-only and run from the primary
        checkout as well as an owned worktree. The negatives are the point:
        the interpreter contract for `node` survives for the BARE spelling,
        and `bash`'s `-v` is verbose mode rather than a version query.

        A runner's `node -e` is refused too since #243, pinned in
        test_toolchain_managers_stay_behind_the_worktree_gate. These negatives
        say the inline spellings are refused; they do not claim the
        capability is unreachable, since a script file a runner runs is the
        runner limit.
        """

        for command in (
            "node --version",
            "node -v",
            "nodejs --version",
            "bash -n scripts/lib/select-node.sh",
            "bash -nx scripts/lib/select-node.sh",
            "sh -n scripts/lib/select-node.sh",
            "bash --version",
            "shellcheck scripts/lib/select-node.sh",
        ):
            for cwd in (self.claude, self.main, self.manual):
                with self.subTest(allowed=command, cwd=cwd.name):
                    result = self.invoke(
                        cwd, tool_name="Bash", tool_input={"command": command}
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            # The inline-interpreter contract for node is unchanged.
            "node -e '1'",
            "node -p 'process.env'",
            "node --eval '1'",
            "node scripts/task.js",
            "node",
            # bash -v is verbose mode; the program still executes.
            "bash -v scripts/task.sh",
            # -n after the operand is a positional parameter, not noexec.
            "bash scripts/task.sh -n",
            # An interactive shell ignores -n.
            "bash -i -n scripts/task.sh",
            # -c names a program whose options this parser does not interpret.
            "bash -no errexit scripts/task.sh",
            # Every mise command can write mise's own state (the toolchain
            # comment in worktree-boundary.py), so none is read-only.
            "mise --version",
            "mise ls",
            # A path-qualified lookalike is arbitrary code.
            "./mise ls",
            "./node --version",
        ):
            with self.subTest(denied=command):
                result = self.invoke(
                    self.main, tool_name="Bash", tool_input={"command": command}
                )
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_adb_reads_run_from_every_checkout(self) -> None:
        """Debugging a mobile app over USB starts with these, from anywhere.

        Every one was refused before with "mutation targets could not be
        resolved": an executable no parser knew was treated as a possible
        interpreter. They change neither this host's files nor the device.
        """

        for command in (
            "adb devices -l",
            "adb version",
            "adb -s emulator-5554 get-state",
            "adb logcat -d -v time",
            "adb logcat -d -b crash ReactNativeJS:V",
            "adb shell pm list packages",
            "adb shell pm list packages -3 example",
            "adb shell 'pm path com.example.app'",
            "adb shell dumpsys package com.example.app",
            "adb shell dumpsys meminfo com.example.app",
            "adb shell getprop ro.build.version.sdk",
            "adb exec-out getprop",
            "adb shell logcat -d -t 200",
            "adb shell pidof com.example.app",
        ):
            for cwd in (self.claude, self.main, self.manual):
                with self.subTest(command=command, cwd=cwd.name):
                    result = self.claude_bash(cwd, command)
                    # Negative control, the `adb` branch of
                    # `segment_is_read_only` removed:
                    #   subTest command='adb devices -l', cwd='main'
                    #   AssertionError: 2 != 0 : BLOCKED: Claude mutations
                    #   require this session's Claude-managed worktree
                    # Removing the `adb` parser too reproduces the reported
                    # "mutation targets could not be resolved" from the
                    # session's own worktree.
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_adb_device_writes_run_only_from_the_owned_worktree(self) -> None:
        """Phone-side changes write nothing in a checkout.

        They take the reviewed runners' place: allowed from this session's
        own worktree, refused from one it does not own. A host file they only
        READ, such as the APK, is not a destination, and a device path is never
        resolved on the host at all.
        """

        for command in (
            "adb install -r android/app/build/outputs/apk/debug/app-debug.apk",
            f"adb install {self.external / 'app.apk'}",
            "adb uninstall com.example.app",
            "adb shell pm clear com.example.app",
            "adb shell",
            "adb push tracked.txt /sdcard/Download/tracked.txt",
            "adb reverse tcp:8081 tcp:8081",
            "adb logcat -c",
            "adb shell dumpsys battery set level 5",
            "adb shell 'getprop; reboot'",
            "TMPDIR=. adb devices",
        ):
            with self.subTest(command=command):
                owned = self.claude_bash(self.claude, command)
                # Negative control, `adb` dropped from
                # `adb_mutation_paths`'s device tier (`return []` -> `None`):
                #   subTest command='adb uninstall com.example.app'
                #   AssertionError: 2 != 0 : BLOCKED: mutation targets could
                #   not be resolved
                self.assertEqual(owned.returncode, 0, owned.stderr)
                for cwd in (self.main, self.manual):
                    refused = self.claude_bash(cwd, command)
                    self.assertEqual(refused.returncode, 2, refused.stderr)
                    self.assertIn("Claude-managed worktree", refused.stderr)

    def test_adb_host_destinations_are_confined_to_the_worktree(self) -> None:
        """`pull`, `bugreport`, `backup -f` and `keygen` write on this host."""

        for command in (
            "adb pull /sdcard/Download/report.csv",
            "adb pull -a /sdcard/Download/report.csv .tmp/report.csv",
            "adb bugreport .tmp/bugreport.zip",
            "adb backup -f .tmp/app.ab com.example.app",
            "TMPDIR=.tmp adb devices",
        ):
            with self.subTest(allowed=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            f"adb pull /sdcard/Download/report.csv {self.external}",
            f"adb pull /sdcard/a /sdcard/b {self.main / 'report.csv'}",
            f"adb bugreport {self.external / 'bugreport.zip'}",
            f"adb backup -f {self.external / 'app.ab'} com.example.app",
            f"adb keygen {self.external / 'adbkey'}",
            # The server's log and keys follow these variables, so moving them
            # out of the worktree is a write out of it, read-only verb or not.
            f"TMPDIR={self.external} adb devices",
            f"ANDROID_USER_HOME={self.main} adb shell getprop",
            f"TMPDIR={self.external}; adb devices -l",
        ):
            with self.subTest(denied=command):
                result = self.claude_bash(self.claude, command)
                # Negative control, the `pull` branch of
                # `adb_mutation_paths` returning []:
                #   subTest denied='adb pull /sdcard/Download/report.csv <external>'
                #   AssertionError: 0 != 2
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)
        for command in (
            # Unreviewed: the emulator console writes host files, ppp runs a
            # host daemon, -L may name a host socket path.
            "adb emu screenrecord start /tmp/x.webm",
            "adb ppp dev:/dev/ttyUSB0",
            "adb -L localfilesystem:/tmp/adb.sock devices",
            "adb backup -f.tmp/app.ab com.example.app",
            "./adb devices",
            "adb",
        ):
            with self.subTest(unreviewed=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_managed_task_detects_combined_install_directory_flags(self) -> None:
        for option in ("-vd", "-dm755"):
            with self.subTest(option=option):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={
                        "command": f"install {option} {self.external / 'escaped'}"
                    },
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)

    def test_managed_task_rejects_path_qualified_generic_runners(self) -> None:
        for command in (
            "./npm run clean",
            "nested/npm run clean",
            "/usr/bin/npm run clean",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_rejects_all_path_qualified_trusted_commands(self) -> None:
        for command in (
            "./cat tracked.txt",
            "nested/echo hello",
            "/usr/bin/printf hello",
            "./ls",
            "nested/rg needle tracked.txt",
            "/tmp/git status",
            "./find .",
            "./sed -n 1p tracked.txt",
            "./cd ..",
            "./sh -c 'touch changed.txt'",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_allows_bun_run_but_rejects_direct_bun_code(self) -> None:
        (self.claude / "package.json").write_text(
            json.dumps(
                {
                    "scripts": {
                        "test": "echo test",
                        "./scripts/task.ts": "echo path-like",
                        "-": "echo stdin-like",
                    }
                }
            ),
            encoding="utf-8",
        )
        allowed = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": "bun run test"},
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

        for command in (
            "FOO=value bun run test",
            "env FOO=value bun run test",
            "command bun run test",
        ):
            with self.subTest(command=command):
                allowed_wrapped = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(allowed_wrapped.returncode, 0, allowed_wrapped.stderr)

        for command in (
            "bun scripts/task.ts",
            "bun run missing",
            "bun run ./scripts/task.ts",
            "bun run -",
            "bun -e 'Bun.write(\"x\", \"y\")'",
        ):
            with self.subTest(command=command):
                rejected = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertIn("could not be resolved", rejected.stderr)

    def test_managed_task_rejects_bun_run_with_modified_command_lookup(self) -> None:
        (self.claude / "package.json").write_text(
            json.dumps({"scripts": {"test": "echo test"}}),
            encoding="utf-8",
        )
        for command in (
            "PATH=. bun run test",
            "env PATH=. bun run test",
            "env -i bun run test",
            "env -u PATH bun run test",
            "env --unset=PATH bun run test",
            "command -p bun run test",
            "exec -c bun run test",
            "PATH=. sh -c 'bun run test'",
            "env PATH=. bash -c 'bun run test'",
            "command -p zsh -c 'bun run test'",
            "exec -c sh -c 'bun run test'",
            "PATH=.; bun run test",
            "PATH=.; sh -c 'bun run test'",
            "PATH=.; touch changed.txt",
            "PATH=. touch changed.txt",
        ):
            with self.subTest(command=command):
                rejected = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                # Negative controls without lookup_modified in Bun
                # classification or before nested-shell recursion:
                # AssertionError: 0 != 2. This exit-code assertion defends the
                # review findings it was written for.
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertIn("could not be resolved", rejected.stderr)

    def test_managed_task_rejects_abbreviated_install_long_options(self) -> None:
        for option in ("--dir", "--direc", "--target-d", "--unknown"):
            with self.subTest(option=option):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={
                        "command": f"install {option} {self.external / 'escaped'}"
                    },
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_install_context_does_not_consume_path_operands(self) -> None:
        for option in ("--context", "--context=system_u:object_r:bin_t:s0"):
            with self.subTest(option=option):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={
                        "command": (
                            f"install {option} {self.claude / 'tracked.txt'} "
                            f"{self.external / 'escaped'}"
                        )
                    },
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside this session's Claude worktree", result.stderr)

    def test_managed_task_allows_read_only_output_and_external_cat_input(self) -> None:
        for command in (
            "echo hello",
            "printf '%s\\n' hello",
            f"cat {self.external / 'source'}",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsafe_checkout_allows_read_only_output_and_external_cat_input(self) -> None:
        for command in (
            "echo hello",
            "printf '%s\\n' hello",
            f"cat {self.external / 'source'}",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.main,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_managed_task_still_blocks_read_only_command_redirection_outside(self) -> None:
        for command in (
            f"echo hello > {self.external / 'echo-output.txt'}",
            f"printf hello > {self.external / 'printf-output.txt'}",
            f"cat tracked.txt > {self.external / 'cat-output.txt'}",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                # The parser never resolves a redirection target; it refuses
                # the whole command as unprovable.
                self.assertIn("could not be resolved", result.stderr)

    def test_install_option_values_and_non_directory_flags_remain_allowed(self) -> None:
        for command in (
            f"install -gdevelopers {self.external / 'source'} installed.txt",
            f"install -m755 {self.external / 'source'} installed.txt",
            f"install -D {self.external / 'source'} nested/installed.txt",
            "install -d nested/one nested/two",
            "install --directory nested/one nested/two",
            "install -t nested tracked.txt",
            "install tracked.txt installed.txt",
            "install -vd nested/one nested/two",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_managed_task_allows_generic_in_worktree_destinations(self) -> None:
        commands = (
            "rsync tracked.txt rsync-output.txt",
            "pnpm turbo run test --filter='...[origin/main]'",
        )
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_pnpm_reads_paths_after_the_subcommand_from_the_selected_package(self) -> None:
        # `pnpm --filter server exec ...` runs in apps/server, so a path
        # after `exec` is read from there; an escape from there is still one.
        # Negative control, with `pnpm_selected_directory` returning None:
        # AssertionError: 2 != 0 : BLOCKED: mutation target <main>/.claude/.tmp/x.ts
        # is outside this session's Claude worktree ...
        (self.claude / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
        server = self.claude / "apps" / "server"
        server.mkdir(parents=True)
        (server / "package.json").write_text('{"name": "@x/server"}')
        for command in (
            "pnpm --filter server exec tsx ../../.tmp/x.ts",
            "pnpm -F @x/server exec tsx ../../.tmp/x.ts",
            "pnpm --dir apps/server exec tsx ../../.tmp/x.ts",
            "pnpm --filter ./apps/server run build ../../.tmp/out",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            "pnpm --filter server exec touch ../../../outside",
            "pnpm --dir apps/server exec touch ../../../outside",
            "pnpm -r --filter server exec tsx ../../.tmp/x.ts",
            "pnpm --filter server... exec tsx ../../.tmp/x.ts",
            "pnpm --filter server exec /bin/bash run.sh",
        ):
            with self.subTest(command=command):
                result = self.claude_bash(self.claude, command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("is outside this session's Claude worktree", result.stderr)

    def test_pnpm_exec_program_path_is_not_a_mutation_target(self) -> None:
        # `pnpm exec /bin/bash x` runs the same program as `pnpm exec bash x`:
        # the word after `exec` is what pnpm runs, not a path it writes.
        # Negative control, with `exec_program_index` returning None:
        # AssertionError: 2 != 0 : BLOCKED: mutation target /bin/bash is
        # outside this session's Claude worktree ...
        (self.claude / "run.sh").write_text("true\n")
        bash = shutil.which("bash") or "/bin/bash"
        for command in (
            # The command the refusal was reported on (#116), as typed.
            "pnpm exec /bin/bash .tmp/noclobber-race.sh",
            "pnpm exec bash run.sh",
            f"pnpm exec {bash} run.sh",
            "pnpm exec /bin/bash ./run.sh",
            "pnpm exec -- /bin/bash run.sh",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
        # Its operands are still confined, whichever spelling names the
        # program: the refusal names the outside operand, not the program.
        for command, outside in (
            (f"pnpm exec bash {self.external / 'run.sh'}", "run.sh"),
            (f"pnpm exec /bin/bash {self.external / 'run.sh'}", "run.sh"),
            (f"pnpm exec -- /bin/bash {self.external / 'run.sh'}", "run.sh"),
            (f"pnpm exec cp run.sh {self.external / 'copied.sh'}", "copied.sh"),
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(
                    f"mutation target {(self.external / outside).resolve()} is outside",
                    result.stderr,
                )
        # A program other than a shell or a listed interpreter is read as the
        # bare line is (#256), where a path to it is unproven: `/bin/cp` may be
        # a shim the repository put there.
        result = self.invoke(
            self.claude, tool_name="Bash", tool_input={"command": "pnpm exec /bin/cp run.sh copied.sh"}
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("could not be resolved", result.stderr)
        # Any other shape keeps the program word confined, as before.
        for command in (
            "pnpm -C . exec /bin/bash run.sh",
            "pnpm --filter app exec /bin/bash run.sh",
            "pnpm exec -r /bin/bash run.sh",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                # Resolved, so `/usr/bin/bash` where `/bin` is a link to it.
                self.assertRegex(result.stderr, r"mutation target \S*/bash is outside")
        # `pnpm exec -c` runs its words through a shell, so it is unproven
        # before its program word is read (#226).
        result = self.claude_bash(self.claude, "pnpm exec -c /bin/bash run.sh")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("mutation targets could not be resolved", result.stderr)
        # A program word the guard cannot expand stays unresolvable. Negative
        # control, with the program skipped before the dynamic-marker check:
        # AssertionError: 0 != 2
        result = self.invoke(
            self.claude,
            tool_name="Bash",
            tool_input={"command": "pnpm exec $HOME/bash run.sh"},
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("could not be resolved", result.stderr)

    def test_execution_wrappers_fail_closed_when_options_are_ambiguous(self) -> None:
        for command in (
            "time --format=%e pnpm test",
            "nice --unknown-option pnpm test",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_rejects_path_qualified_shell_normalizers(self) -> None:
        for token in (
            "builtin",
            "command",
            "env",
            "exec",
            "nice",
            "noglob",
            "time",
            "!",
            "if",
            "then",
            "elif",
            "else",
            "fi",
            "while",
            "until",
            "do",
            "done",
        ):
            command = f"./{token} git status"
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                # Negative control with the production raw-token check removed:
                # self.assertEqual(result.returncode, 2, result.stderr)
                # AssertionError: 0 != 2 :
                # This is the exit-code assertion that defends SIG-001.
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("could not be resolved", result.stderr)

    def test_managed_task_preserves_bare_shell_normalizers(self) -> None:
        for command in (
            "builtin -- git status",
            "command -- git status",
            "env KEY=value git status",
            "exec -- git status",
            "nice -n 5 git status",
            "noglob -- git status",
            "time -p git status",
            "! git status",
        ):
            with self.subTest(command=command):
                result = self.invoke(
                    self.claude,
                    tool_name="Bash",
                    tool_input={"command": command},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_sed_long_in_place_options_are_mutating(self) -> None:
        for option in ("--in-place", "--in-place=.bak"):
            with self.subTest(option=option):
                result = self.invoke(
                    self.main,
                    tool_name="Bash",
                    tool_input={"command": f"sed {option} s/base/changed/ tracked.txt"},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Claude-managed worktree", result.stderr)

        short = self.invoke(
            self.main,
            tool_name="Bash",
            tool_input={"command": "sed -i.bak s/base/changed/ tracked.txt"},
        )
        plain = self.invoke(
            self.main,
            tool_name="Bash",
            tool_input={"command": "sed s/base/changed/ tracked.txt"},
        )
        self.assertEqual(short.returncode, 2, short.stderr)
        self.assertEqual(plain.returncode, 0, plain.stderr)

    def test_sed_programs_that_write_or_execute_are_mutating(self) -> None:
        """A sed program writes files (`w`, `W`, the `s///w` flag) or runs
        commands (`e`, the `s///e` flag) without any in-place option."""
        for command in (
            "sed 'w /tmp/pwned.txt' tracked.txt",
            "sed -n 'W out.txt' tracked.txt",
            "sed '1e touch x' tracked.txt",
            "sed 's/a/b/w out.txt' tracked.txt",
            "sed 's/a/b/gw out.txt' tracked.txt",
            "sed 's/.*/date/e' tracked.txt",
            "sed -e p -e 'w out.txt' tracked.txt",
            "sed --expression='w out.txt' tracked.txt",
            "sed --expr 'w out.txt' tracked.txt",
            "sed -ne 'w out.txt' tracked.txt",
            "sed -new_out.txt tracked.txt",
            "sed '/x/{p;w out.txt\n}' tracked.txt",
            "sed 'b;w out.txt' tracked.txt",
            "sed '/[/]/w out.txt' tracked.txt",
            "sed 's/[/]/x/w out.txt' tracked.txt",
            "sed -f script.sed tracked.txt",
            "sed --file=script.sed tracked.txt",
            "sed -I '' s/a/b/ tracked.txt",
            "sed --in s/a/b/ tracked.txt",
            "sed -a p tracked.txt",
            "sed 'k' tracked.txt",
            "sed 's/a/b' tracked.txt",
            "sed",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))
        for command in (
            "sed -n 1,5p tracked.txt",
            "sed s/base/changed/ tracked.txt",
            "sed -E 's/(a|b)+/c/g' tracked.txt",
            "sed -n '/^$/!{p;q}' tracked.txt",
            "sed '1!G;h;$!d' tracked.txt",
            "sed 's|/usr|/opt|2' tracked.txt",
            "sed 'y/abc/xyz/' tracked.txt",
            "sed -n '$=' tracked.txt",
            "sed '0,/re/d' tracked.txt",
            "sed -n 'l 80' tracked.txt",
            "sed 's/[[:space:]]*$//' tracked.txt",
            "sed '/x/a appended' tracked.txt",
            "sed -e 's/a/b/I' -e 's/c/d/M' tracked.txt",
            "sed -n --quiet -- p tracked.txt",
            "sed 's/w/e/' tracked.txt",
            "sed 'r other.txt' tracked.txt",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))

class ShellPolicyTest(unittest.TestCase):
    def test_scanner_preserves_literal_words_and_real_operators(self) -> None:
        cases = (
            ('echo "a > b"', [["echo", "a > b"]]),
            ("echo ';' '|' '(' ')'", [["echo", ";", "|", "(", ")"]]),
            ("echo a'b'c ''", [["echo", "abc", ""]]),
            ('touch "line\nname"', [["touch", "line\nname"]]),
            ('touch "line\rname"', [["touch", "line\rname"]]),
            ("echo a\\\nb", [["echo", "ab"]]),
            (r'echo \; \> \$ \`', [["echo", ";", ">", "$", "`"]]),
            (r'echo "\$id" "a\qb"', [["echo", "$id", "a\\qb"]]),
            ("echo x#y # ignored $(program) > x\npwd", [["echo", "x#y"], ["pwd"]]),
            ("echo ''; pwd && ls || true | head", [["echo", ""], ["pwd"], ["ls"], ["true"], ["head"]]),
        )
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(MODULE.split_commands(command), expected)

    def test_literal_metadata_survives_path_option_extraction(self) -> None:
        cwd = Path.cwd()
        for command, target in (
            # A GET is read-only; a POST is a runner's write.
            ("gh api -X POST 'repos/{owner}/{repo}/pulls/404'", "repos/{owner}/{repo}/pulls/404"),
            ("touch 'file$[?*{x}`'", "file$[?*{x}`"),
            ('touch "line\nname"', "line\nname"),
            ("touch '~/literal'", "~/literal"),
            ("git diff --output='./{report}.patch'", "{report}.patch"),
            ("cp source --target-directory='./{directory}'", "{directory}"),
            ("cp source -t'./{directory}'", "{directory}"),
            ("dd 'of=./{report}'", "{report}"),
        ):
            with self.subTest(command=command):
                self.assertEqual(MODULE.mutation_directories(command, cwd), [cwd, cwd / target])
        for command in (
            'git diff --output="./$REPORT"',
            'cp source --target-directory="./$DIRECTORY"',
            'cp source -t"./$DIRECTORY"',
            'dd "of=./$REPORT"',
            "tar -cf archive.tar dist/*",
            "tar -cf archive.tar *",
            "gh api graphql -f query='literal'$id",
            'gh api graphql -f query="mutation($id)"',
        ):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.mutation_directories(command, cwd))

    def test_scanner_rejects_active_execution_and_unsupported_syntax(self) -> None:
        for command in (
            'echo "$(touch outside)"',
            "echo $\\\n(touch outside)",
            'echo "$\\\n(touch outside)"',
            "echo `touch outside`",
            "echo hi > /etc/x",
            "cat <(program)",
            "echo 'unterminated",
            'echo "unterminated',
            "echo trailing\\",
            "echo $'escaped'",
            'echo $"translated"',
            "echo x\0y",
            "echo x ;; pwd",
        ):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.tokenize_command(command))
                self.assertFalse(MODULE.shell_is_read_only(command))
        for command in ("echo '$(literal)'", "echo '`literal`'", 'echo "a > b"', "grep -n pattern file"):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))

    def test_nested_shell_reparses_program_without_outer_quote_protection(self) -> None:
        cwd = Path.cwd()
        self.assertEqual(MODULE.mutation_directories("bash -c 'ls'", cwd), [])
        for command in (
            "sh -c 'echo $(touch outside)'",
            "sh -c 'echo `touch outside`'",
            "sh -c 'touch $TARGET'",
            'sh -c "echo $PROGRAM"',
            'sh -c "$PROGRAM"',
            "'if' touch x",
            "i''f touch x",
            "'NAME=value'",
            "NAME''=value",
            r"NAME\=value",
            "command NAME=value",
            "exec NAME=value",
            "command if",
            '"!" true',
            "!'' true",
            "command ! true",
            "exec ! true",
            "env ! true",
            '"noglob" true',
            "noglob'' true",
            r"no\glob true",
            "command noglob true",
            "exec noglob true",
            "env noglob true",
        ):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.mutation_directories(command, cwd))

    def test_mutation_analysis_rejects_path_qualified_normalizers(self) -> None:
        for token in (
            *sorted(MODULE.SHELL_COMMAND_WRAPPERS),
            *sorted(MODULE.SHELL_CONTROL_WORDS),
            "!",
        ):
            command = f"./{token} git status"
            with self.subTest(command=command):
                self.assertIsNone(MODULE.mutation_directories(command, Path.cwd()))

    def test_allows_read_commands_only(self) -> None:
        self.assertTrue(MODULE.shell_is_read_only("rg -n worktree AGENTS.md | head -20"))
        self.assertTrue(MODULE.shell_is_read_only("git worktree list --porcelain"))
        self.assertFalse(
            MODULE.shell_is_read_only(
                "git worktree add -b codex/x /tmp/codex-x origin/main"
            )
        )

    def test_operand_free_read_commands_are_allowed(self) -> None:
        """Commands with no way to name an output file.

        These were refused before, not because the boundary caught anything,
        but because an unparsed command name falls through to operand analysis
        and fails closed there -- reported as the misleading "mutation targets
        could not be resolved". `date +%F` was the everyday casualty.
        """
        for command in (
            "date +%F",
            "date -u +%Y-%m-%dT%H:%M:%SZ",
            "uname -a",
            "uptime",
            "whoami",
            "id -u",
            "printenv PATH",
            "seq 1 5",
            "sleep 1",
            "diff tracked.txt other.txt",
            "cmp tracked.txt other.txt",
            "nl tracked.txt",
            "rev tracked.txt",
            "cat tracked.txt | tr a-z A-Z",
            "date +%F | wc -c",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))

    def test_realpath_reads_like_readlink(self) -> None:
        """`realpath` resolves a path and prints it; no option names an output.

        It was refused as "mutation targets could not be resolved" for the
        same reason `date +%F` once was.
        """
        for command in (
            "realpath .",
            "realpath -e tracked.txt",
            "realpath -m missing/path",
            "realpath -s --relative-to=. tracked.txt",
            "realpath --relative-base=/ -z tracked.txt other.txt",
            "readlink -f . | realpath -q tracked.txt",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))
        for command in (
            "realpath . ; touch changed.txt",
            "realpath . > report.txt",
            "realpath . | tee report.txt",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_status_checks_a_question_session_runs_before_any_worktree(self) -> None:
        """A cloud session that only answers a question has no worktree.

        `git status --short --branch` and a bare `env` were refused in the
        clone root as "Claude mutations require this session's Claude-managed
        worktree": `--branch` was missing from the reviewed
        status flags, and a bare `env` (a wrapper with no program) had no
        reading at all. `env` running a program stays refused.
        """
        for command in (
            "git status --short --branch",
            "git status --branch",
            "git status -sb",
            "git status --porcelain --branch --ahead-behind",
            "git status --untracked-files=no",
            "git status --show-stash",
            "env",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))
        for command in (
            "env touch changed.txt",
            "env FOO=bar bash scripts/setup.sh",
            "env -u PATH touch changed.txt",
            "env > report.txt",
            "git status --branch > report.txt",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_date_reading_a_clock_is_allowed_but_setting_one_is_not(self) -> None:
        """`date` is parsed, not allowlisted, because two spellings set state.

        The bare-operand form carries no option, so an unrecognised word has to
        be treated AS a setter -- which is why admission is an allowlist and
        the divergent short options are excluded rather than guessed at.
        """
        for command in (
            "date",
            "date +%F",
            "date -u +%Y-%m-%dT%H:%M:%SZ",
            "date --utc +%s",
            "date -R",
            "date -Iseconds",
            "date --iso-8601=seconds",
            "date --date=yesterday +%F",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))
        for command in (
            "date -s '2026-01-01 00:00:00'",
            "date --set=2026-01-01",
            "date 202601010000",
            "date -f fmt 2026-01-01",
            "date -d dst",
            "date -j 202601010000",
            "date -v +1d",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_near_neighbours_that_name_an_output_stay_excluded(self) -> None:
        """The admission test is "cannot name a file it writes", not a feeling.

        Each of these looks as harmless as the set above and is deliberately
        absent: two take an output path, and one sets system state.
        """
        for command in (
            "sort -o report.txt tracked.txt",
            "sort --output=report.txt tracked.txt",
            "uniq tracked.txt report.txt",
            "hostname newname",
            "tee report.txt",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_read_only_prefix_never_licenses_a_later_write(self) -> None:
        """A newly allowed command cannot launder the segment beside it."""
        for command in (
            "date +%F ; touch changed.txt",
            "date +%F && rm tracked.txt",
            "uname -a | tee report.txt",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_git_read_allowlist_is_option_aware(self) -> None:
        for command in (
            "git branch",
            "git branch --list codex/*",
            "git branch --show-current",
            "git remote -v",
            "git remote get-url --all origin",
            "git tag",
            "git tag --list v1.*",
        ):
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))
        for command in (
            "git fetch origin main",
            "git -c core.pager='touch changed.txt' log -1",
            "git branch new-branch",
            "git branch -D old-branch",
            "git remote add upstream https://github.com/veda-hq/repo.git",
            "git remote remove origin",
            "git tag v1.0.0",
            "git tag -d v1.0.0",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_rejects_hidden_execution_in_read_commands(self) -> None:
        for command in (
            "rg \"$(touch changed.txt)\"",
            "rg `touch changed.txt`",
            "find . -exec touch changed.txt ;",
            "find . -execdir touch changed.txt ;",
            "find . -delete",
            "find . -fprint report.txt",
            "rg --pre 'touch changed.txt' needle",
            "rg --pre=./filter needle",
            "rg --hostname-bin 'touch changed.txt' needle",
            "rg --hostname-bin=./filter needle",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_blocks_writes_unknown_interpreters_and_redirection(self) -> None:
        self.assertFalse(MODULE.shell_is_read_only("touch changed.txt"))
        self.assertFalse(MODULE.shell_is_read_only("bash scripts/setup.sh"))
        self.assertFalse(MODULE.shell_is_read_only("python3 -c 'open(\"x\", \"w\")'"))
        self.assertFalse(MODULE.shell_is_read_only("sed -i '' s/a/b/ file"))
        self.assertFalse(MODULE.shell_is_read_only("sed --in-place s/a/b/ file"))
        self.assertFalse(
            MODULE.shell_is_read_only("sed --in-place=.bak s/a/b/ file")
        )
        # After `--`, `--in-place` is a file operand; the program is `p`.
        self.assertTrue(MODULE.shell_is_read_only("sed -- p --in-place"))
        self.assertFalse(MODULE.shell_is_read_only("git commit -m nope"))
        self.assertFalse(MODULE.shell_is_read_only("rg needle > report.txt"))

    def test_path_qualified_commands_are_not_trusted_as_read_only(self) -> None:
        for command in (
            "./cat tracked.txt",
            "nested/echo hello",
            "/bin/printf x",
            "./ls",
            "nested/rg needle tracked.txt",
            "/tmp/git status",
            "./find .",
            "./sed -n 1p tracked.txt",
            "./cd ..",
            "./sh -c 'pwd'",
        ):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_adb_read_only_tier_refuses_every_device_or_host_write(self) -> None:
        """What `adb_is_read_only` must NOT admit, each for its own reason."""

        for command in (
            # logcat clusters are read letter by letter: -c clears, -G/-P set.
            "adb logcat -dc",
            "adb logcat -c",
            "adb logcat --clear",
            "adb logcat -G 16M",
            "adb logcat -P '~1000'",
            "adb logcat -f /sdcard/log.txt",
            "adb logcat --file=/sdcard/log.txt",
            # The device shell re-parses the joined line, unescaped.
            "adb shell 'getprop; reboot'",
            "adb shell 'getprop\nreboot'",
            "adb shell getprop '&&' reboot",
            "adb shell 'pm list packages > /sdcard/p.txt'",
            "adb shell 'getprop $(reboot)'",
            # A service reads trailing words as commands of its own.
            "adb shell dumpsys battery set level 5",
            "adb shell dumpsys battery unplug",
            "adb shell dumpsys deviceidle force-idle",
            "adb shell dumpsys gfxinfo com.example.app reset",
            "adb shell dumpsys batterystats --reset",
            "adb shell pm clear com.example.app",
            "adb shell pm list",
            "adb shell setprop debug.x 1",
            "adb shell",
            # Host or server state, and options nobody reviewed.
            "adb pull /sdcard/x",
            "adb -a devices",
            "adb devices --everything",
            "adb version extra",
            "adb kill-server",
            "adb -s",
            "adb",
            # An attached value is not parsed: `-shell` is not `-s hell`.
            "adb -shell devices",
            "adb -semulator-5554 devices",
        ):
            with self.subTest(command=command):
                # Negative control, `LOGCAT_FLAGS` given "c":
                #   subTest command='adb logcat -dc'
                #   AssertionError: True is not false
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_adb_resolves_host_writes_and_never_device_paths(self) -> None:
        cwd = Path.cwd()
        for command, expected in (
            ("adb push app.apk /data/local/tmp/app.apk", [cwd]),
            ("adb install -r /elsewhere/app.apk", [cwd]),
            ("adb pull /sdcard/a", [cwd]),
            ("adb pull -z brotli /sdcard/a /sdcard/b out", [cwd, cwd / "out"]),
            ("adb -s emulator-5554 bugreport /tmp/br.zip", [cwd, Path("/tmp/br.zip").resolve()]),
            ("adb keygen keys/adbkey", [cwd, cwd / "keys/adbkey", cwd / "keys/adbkey.pub"]),
            ("adb devices -l", []),
            # An assignment that moves adb's server state is a destination.
            ("env TMPDIR=. adb devices", [cwd, cwd]),
            ("TMPDIR=other ANDROID_SERIAL=emulator-5554 adb devices", [cwd / "other", cwd]),
            ("ANDROID_SERIAL=emulator-5554 adb devices", [cwd]),
            ("TMPDIR=/tmp/x; adb devices", [Path("/tmp/x").resolve()]),
            ("ANDROID_USER_HOME=keys adb install app.apk", [cwd / "keys", cwd]),
        ):
            with self.subTest(command=command):
                self.assertEqual(MODULE.mutation_directories(command, cwd), expected)
        for command in (
            "adb emu kill",
            "adb ppp dev:/dev/ttyUSB0",
            "adb bugreport -x out.zip",
            "adb backup -f",
            "adb pull /sdcard/a \"$OUT\"",
            # An unreviewed pull option could take a value and hide the real
            # destination among the positionals, so it is never skipped.
            "adb pull --sync /elsewhere/out /sdcard/a .",
            "adb pull -q /sdcard/a out",
            "adb pull -z",
            "adb -semulator-5554 uninstall com.example.app",
            'TMPDIR="$OUT" adb devices',
            "HOME= adb devices",
        ):
            with self.subTest(unresolved=command):
                self.assertIsNone(MODULE.mutation_directories(command, cwd))


class ReadOnlyFormsTest(unittest.TestCase):
    """Read-only commands pass from any checkout.

    Every command in READ was once refused or is newly read here, and must
    be `shell_is_read_only`; every one in WRITES names a file it writes, runs a
    command, or hides an option in an expansion, and must not be.
    """

    def setUp(self) -> None:
        # curl's verdict reads the machine: its default configs and the
        # variables naming files it writes. These rows assume a machine with
        # neither, whatever this one has.
        self.real_configs = MODULE.curl_default_configs
        configs = mock.patch.object(MODULE, "curl_default_configs", return_value=[])
        configs.start()
        self.addCleanup(configs.stop)
        environment = mock.patch.dict(
            os.environ,
            {key: value for key, value in os.environ.items()
             if key.upper() not in {"SSLKEYLOGFILE", "QLOGDIR", "NODE_OPTIONS"}
             and not key.startswith("BUN_")},
            clear=True,
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_curl_reads_only_without_a_config_or_a_write_variable(self) -> None:
        """veda#199 review: curl reads its default config unless `-q` is
        first, and a config may set `output`; SSLKEYLOGFILE and QLOGDIR in
        the environment name files it writes whatever its options."""

        plain = "curl -sS https://x.example"
        disabled = "curl -q -sS https://x.example"
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".curlrc"
            with mock.patch.object(MODULE, "curl_default_configs", return_value=[config]):
                self.assertTrue(MODULE.shell_is_read_only(plain))
                config.write_text('output = "/elsewhere/x"\n')
                self.assertFalse(MODULE.shell_is_read_only(plain))
                self.assertFalse(MODULE.shell_is_read_only("curl -s -q https://x.example"))
                self.assertTrue(MODULE.shell_is_read_only(disabled))
                self.assertTrue(MODULE.shell_is_read_only("curl --disable -sS https://x.example"))
            with mock.patch.dict(os.environ, {"HOME": home, "CURL_HOME": "", "XDG_CONFIG_HOME": ""}):
                self.assertIn(config, self.real_configs())
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
                self.assertIn(Path(home) / "curlrc", self.real_configs())
        for name in ("SSLKEYLOGFILE", "QLOGDIR", "sslkeylogfile"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "/elsewhere/x"}):
                self.assertFalse(MODULE.shell_is_read_only(disabled))
        with mock.patch.dict(os.environ, {"SSLKEYLOGFILE": ""}):
            self.assertTrue(MODULE.shell_is_read_only(disabled))
        with mock.patch.object(MODULE.pwd, "getpwuid", side_effect=KeyError("uid")), \
                mock.patch.dict(os.environ, {"HOME": "/h", "CURL_HOME": "", "XDG_CONFIG_HOME": ""}):
            self.assertEqual(
                self.real_configs(),
                [Path("/h/.curlrc"), Path("/h/curlrc"), Path("/h/.config/curlrc")],
            )

    READ = (
        # sort and uniq
        "git log --format=%an | sort | uniq -c | sort -rn | head",
        "sort -u -k2,2 -t: tracked.txt",
        "sort --numeric --reverse tracked.txt",
        "sort -- -o",
        "uniq -c tracked.txt",
        "uniq -f1 -",
        # awk
        "awk '{print $1}' tracked.txt",
        "awk -F, 'NR>1 {s+=$2} END {print s}' tracked.txt",
        "awk -F: -v n=2 '$1 > n && length($0) > 3 {print NR / 2}' tracked.txt",
        "awk '/a\\/b/ {print}' tracked.txt",
        "awk '{ if ($1 ~ /x[/]y/) print; else print \"a > b\" }' tracked.txt",
        "awk 'BEGIN { getline line < \"tracked.txt\"; print line }'",
        "awk '{print (x || y)}' tracked.txt",
        "gawk '{n++} END {print n}' tracked.txt",
        # input redirection, loops and tests
        "while read -r line; do echo \"$line\"; done < tracked.txt",
        "[ -d scripts ] && ls scripts | head -3",
        "[[ -f tracked.txt ]] && echo yes",
        "if [ -f tracked.txt ]; then cat tracked.txt; fi",
        "for f in a b; do git log -1 --format=%h -- \"$f\"; done",
        "for n in 1 2; do sed -n \"${n}p\" tracked.txt; done",
        "for n in 3191 3193; do gh api repos/o/r/issues/$n --jq .title; done",
        # substitutions
        "echo \"$(git rev-parse HEAD)\"",
        "git show --stat $(git rev-parse origin/main)",
        "git log $(git merge-base HEAD origin/main)..HEAD --oneline",
        "diff <(git show HEAD:tracked.txt) tracked.txt",
        "wc -l $(git ls-files)",
        "echo \"$(echo \")\")\"",
        "echo $(echo $(pwd))",
        # xargs and tee
        "git ls-files | xargs wc -l | tail -1",
        "xargs -n1 echo < tracked.txt",
        "find . -name '*.py' -print0 | xargs -0 grep -l x",
        "xargs -I {} echo {} < tracked.txt",
        "ls | tee /dev/null",
        # gh and the rest
        "gh issue view 3200 --json title --jq .title",
        "gh pr list --search 'is:open' --json number",
        "gh api repos/o/r/pulls --paginate --jq '.[].number'",
        "gh api -X GET repos/o/r",
        "gh api graphql -f query='{ viewer { login } }'",
        "gh run view 1 --log",
        "printf '%s\\n' \"$x\"",
        "file tracked.txt",
        "git branch --list codex/*",
        # veda#66: read-only commands a session ran against other checkouts.
        "git -C /elsewhere ls-tree -r --name-only origin/main | grep -iE \"pariksha|run-validation\"",
        "git -C /elsewhere grep -n -i -E \"ownScopes|OWN_SCOPE\" origin/main -- ':!pnpm-lock.yaml'",
        "gh api repos/o/r/contents/package.json --jq .content | base64 -d",
        "for p in a.json b.json; do gh api repos/o/r/contents/$p --jq .content | base64 -d; done",
        "gh api repos/o/r/commits/$(git rev-parse HEAD) --jq .sha",
        "shasum -a 256 tracked.txt",
        "openssl x509 -noout -text < cert.pem",
        "git -C /elsewhere cat-file -p HEAD:package.json",
        "git -C /elsewhere diff --stat origin/main",
        "git grep -rniE 'a|b' -- '*.py'",
        "git grep -n -e -x -A 2 -C3 -3 --max-depth 2 --color=never x HEAD",
        "git grep --max-count=1 -fpatterns.txt HEAD",
        "git ls-tree -rt --long --abbrev=8 --format '%(path)' HEAD -- src",
        "git cat-file --batch-check='%(objectname)' --buffer < tracked.txt",
        "git cat-file -e HEAD && echo yes",
        "base64 tracked.txt",
        "base64 -D < tracked.txt",
        "base64 --decode -",
        "openssl x509 -in cert.pem -noout -subject -enddate -nameopt RFC2253",
        # veda#195: curl printing what it fetched.
        "curl -sS https://api.github.com/repos/o/r",
        "for r in a b; do curl -sS https://api.github.com/repos/o/$r; done",
        "curl -fsSL -H 'Accept: application/json' https://x.example | jq .",
        "curl -sS -o /dev/null -w '%{http_code}\\n' https://x.example",
        "curl -sSo/dev/null --output /dev/null https://x.example",
        "curl -sSI -X HEAD --request GET https://x.example",
        "curl -HAccept:x -m5 --max-time 5 --retry 2 -A ua -e ref https://x.example",
        "curl -u user:pass -r 0-99 --url https://x.example FILE:///etc/hosts",
        'curl -s "https://x.example/$r"',
        "curl -q -s file:///etc/hosts",
        # veda#6: Claude Code's version, and git's attached pickaxe.
        "claude --version",
        "claude -v",
        "claude -V",
        "claude --version --verbose",
        "claude -v | head -1",
        "git log -S'segment_is_read_only' --oneline",
        "git log --oneline -S\"two words\" -- src",
        "git log -G'read_.*only' --pickaxe-regex --pickaxe-all -p",
        "git diff -Sneedle HEAD~1",
        "git diff-tree -r -Gx HEAD",
        "git show -Sx HEAD",
        "git rev-list -Sx HEAD",
        "git stash show -p -Sx",
        # The rest of the word is the pickaxe, whatever it spells.
        "git log -S--output=out",
        "git log -S'x --output=out'",
    )

    WRITES = (
        "sort -o out tracked.txt",
        "sort --output=out tracked.txt",
        "sort --out=out tracked.txt",
        "sort --o=out tracked.txt",
        "sort -uo out tracked.txt",
        "sort -T /tmp tracked.txt",
        "sort --compress-program=gzip tracked.txt",
        "sort --files0-from=list.txt",
        "sort -k1oout tracked.txt",
        # Not a write in getopt (separator "o"), but refused: an attached value
        # spelling a writing option is not read on one getopt's word.
        "sort -to tracked.txt",
        "uniq tracked.txt out",
        "uniq -c - out",
        "awk '{print > \"out\"}' tracked.txt",
        "awk '{print $1 >> \"out\"}' tracked.txt",
        "awk '{printf(\"%s\", $1) > \"out\"}' tracked.txt",
        "awk '{print (1 > 0)}' tracked.txt",
        "awk 'BEGIN { system(\"touch out\") }'",
        "awk '{print | \"cat\"}' tracked.txt",
        "awk '{\"date\" | getline d}' tracked.txt",
        "awk '{ if ($0 ~ /}/) print > \"out\" }' tracked.txt",
        "awk '{ x = /;/; print > \"out\" }' tracked.txt",
        "awk '{ print \"a\" \\\n > \"out\" }' tracked.txt",
        "awk '@include \"x\"'",
        "awk -f prog.awk tracked.txt",
        "awk -- '{print}' tracked.txt",
        "gawk -i inplace '{print}' tracked.txt",
        "awk --source='{print}' tracked.txt",
        "awk \"$prog\" tracked.txt",
        "awk -F $sep '{print}' tracked.txt",
        "awk '{print \"unterminated}' tracked.txt",
        "awk '{print /unterminated}' tracked.txt",
        "echo out | xargs touch",
        "xargs rm < tracked.txt",
        "xargs sh -c 'touch x'",
        "xargs sed -i s/a/b/",
        "xargs printf -v PATH %s",
        "xargs $cmd",
        "xargs --process-slot-var=PATH echo",
        "xargs -I",
        "ls | tee out",
        "tee /dev/null out",
        "echo $(touch out)",
        "echo \"$(touch out)\"",
        "diff <(touch out) tracked.txt",
        "cat <(touch out)",
        "echo $(echo ')'; touch out)",
        "echo $(echo # ); touch out )",
        "echo $(case x in x) touch out;; esac)",
        "echo $(cat <<EOF\nx\nEOF\n)",
        "echo $((x = 1))",
        "echo $(echo `touch out`)",
        "cat <> out",
        "cat < tracked.txt > out",
        "cat <",
        "cat < ;",
        "cat <&x",
        "[ -f x ] && touch out",
        "while read -r l; do touch out; done < tracked.txt",
        "\"do\" ls",
        "X=--output=out; git log -1 $X",
        "git log -1 \"$X\"",
        "git log -1 $(echo --output=out)",
        "git log $(git rev-parse --output=out HEAD)",
        "git log $(git rev-parse $X)",
        "x=w; sed -n \"$x out\" tracked.txt",
        "f=-i; sed -n p \"$f\" tracked.txt",
        "find . $X",
        "find \"$dir\" -name x",
        "date $X",
        "for n in 1w; do sed -n \"$n out\" tracked.txt; done",
        "for n in 1; do n=w; sed \"$n out\" tracked.txt; done",
        "for n in 'a b'; do git log $n; done",
        "printf -v PATH %s ./bin",
        "printf -xv PATH %s ./bin",
        "printf \"$fmt\" x",
        "$cmd tracked.txt",
        "gh api -X POST repos/o/r/issues",
        "gh api repos/o/r -H",
        "gh api -H repos/o/r",
        "gh api repos/o/r/issues -f title=x",
        "gh api --cache 1h repos/o/r",
        "gh api repos/o/r --input body.json",
        "gh api graphql -f query='mutation { x }'",
        "gh api graphql -f query=\"$q\"",
        "gh api",
        "gh pr create --title x",
        "gh pr view 1 --web",
        "gh run download 1",
        "gh my-extension",
        "file -C -m magic",
        "file --compile -m magic",
        "git branch --list $X",
        # git grep -O runs a program on the matches; git takes abbreviations.
        "git grep -O less x",
        "git grep -Oless x",
        "git grep -nO x",
        "git grep --open-files-in-pager=less x",
        "git grep --open x",
        "git grep --textconv x",
        "git grep $X x",
        "git grep -c x",
        "git grep -e",
        "git -c core.pager=x grep x",
        "git --exec-path=/x grep x",
        "git ls-tree --no-such HEAD",
        "git ls-tree --format",
        "git cat-file --textconv HEAD:x",
        "git cat-file --filters HEAD:x",
        "git cat-file --path=x blob HEAD",
        "base64 -o out",
        "base64 --output=out",
        "base64 -do out",
        "base64 -i in -o out",
        "base64 a b",
        "base64 $X",
        "openssl x509 -in a -out b",
        "openssl x509 -engine x -text",
        "openssl x509 -in",
        "openssl req -new -out b",
        "openssl",
        "OPENSSL_CONF=x.cnf openssl x509 -noout -text",
        # veda#195: curl writing a file, sending a body, or reading a config
        # that may set `output`.
        "curl -o out https://x.example",
        "curl -sSo out https://x.example",
        "curl -oout https://x.example",
        "curl --output out https://x.example",
        "curl --outp out https://x.example",
        "curl --OUTPUT out https://x.example",
        "curl --output=/dev/null https://x.example",
        "curl -O https://x.example/f",
        "curl -D h.txt https://x.example",
        "curl -c jar https://x.example",
        "curl --trace t https://x.example",
        "curl --stderr e https://x.example",
        "curl --libcurl c.c https://x.example",
        "curl -d a=b https://x.example",
        "curl -F a=@f https://x.example",
        "curl -T f https://x.example",
        "curl -X POST https://x.example",
        "curl -X get https://x.example",
        "curl -K cfg https://x.example",
        "curl -sK- https://x.example",
        "printf 'output = \"/x\"' | curl -K - https://x.example",
        "curl --config cfg https://x.example",
        "curl -w '%output{/x}x' https://x.example",
        "curl -w '%OUTPUT{/x}x' https://x.example",
        "curl -sw@fmt https://x.example",
        "curl --write-out @fmt https://x.example",
        "curl -w \"$fmt\" https://x.example",
        "curl -w",
        "curl https://x.example -- -o",
        "curl x.example",
        "curl $URL",
        "curl https://x.example/$r",
        "HOME=. curl -s https://x.example",
        "CURL_HOME=. curl -s https://x.example",
        "XDG_CONFIG_HOME=. curl -s https://x.example",
        "export HOME=.; curl -s https://x.example",
        "HOME=.; echo $(curl -s https://x.example)",
        "SSLKEYLOGFILE=/x curl -s https://x.example",
        "QLOGDIR=/x curl -s https://x.example",
        "for r in a b; do curl -s -o $r.json https://x.example/$r; done",
        # xargs hands curl words the guard never sees, `-o` among them.
        "printf '%s\\n' -o /x https://x.example | xargs curl -s",
        "xargs curl -s < urls",
        # veda#195: gh writes sigstore's TUF metadata to its cache on every run.
        "gh attestation trusted-root",
        # veda#6: any other claude starts the full CLI, which writes its
        # config; BUN_OPTIONS or NODE_OPTIONS can load a program first.
        "claude",
        "claude -p hi",
        "claude --help",
        "claude -v -v",
        "claude --verbose -v",
        "claude --version x",
        "claude --versio",
        "claude update",
        "./claude --version",
        "$c --version",
        "BUN_OPTIONS=--preload=./p.js claude --version",
        "NODE_OPTIONS=--require=./p.js claude --version",
        "export BUN_OPTIONS=--preload=./p.js; claude --version",
        "env BUN_OPTIONS=--preload=./p.js claude --version",
        "BUN_OPTIONS=--preload=./p.js; echo $(claude --version)",
        "bash -c 'BUN_OPTIONS=--preload=./p.js claude --version'",
        "claude --version > out",
        # Setters with no `=` for the whole-text check to see stay
        # unproven themselves.
        "export BUN_OPTIONS; read -r BUN_OPTIONS < f; claude --version",
        "printf -v BUN_OPTIONS %s '--preload ./p.js'; export BUN_OPTIONS; claude -v",
        "for BUN_OPTIONS in '--preload ./p.js'; do export BUN_OPTIONS; claude -v; done",
        "declare -x BUN_OPTIONS; claude -v",
        "PATH=.tmp:$PATH claude --version",
        # veda#6: an attached pickaxe hides nothing, but an expansion or
        # another option still may.
        "git log -S",
        "git log -S$X",
        "git log -S\"$X\"",
        "git log -Sx --output=out",
        "git log -Sx --outp=out",
        "git log -Sx -O$X",
    )

    def test_read_only_forms_are_read_only(self) -> None:
        for command in self.READ:
            with self.subTest(command=command):
                self.assertTrue(MODULE.shell_is_read_only(command))

    def test_writing_forms_are_not(self) -> None:
        for command in self.WRITES:
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_claude_version_reads_only_where_nothing_loads_a_program(self) -> None:
        """veda#6: `BUN_OPTIONS=--preload` ran a file before Claude Code
        2.1.326 printed its version; under node, `NODE_OPTIONS` does."""

        self.assertTrue(MODULE.shell_is_read_only("claude --version"))
        for name, value in (
            ("BUN_OPTIONS", "--preload ./p.js"),
            ("BUN_INSTALL", "/h/.bun"),
            ("NODE_OPTIONS", "--require ./p.js"),
        ):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}):
                self.assertFalse(MODULE.shell_is_read_only("claude --version"))
                self.assertTrue(MODULE.shell_is_read_only("node --version"))
        with mock.patch.dict(os.environ, {"BUN_OPTIONS": "", "NODE_OPTIONS": ""}):
            self.assertTrue(MODULE.shell_is_read_only("claude --version"))

    def test_attached_pickaxe_only_where_s_is_the_pickaxe(self) -> None:
        """blame's -S names a revisions file, and the other READ_GIT verbs
        have none: an attached -S or -G there stays unproven."""

        for command in ("git blame -Srevs f", "git status -Sx", "git ls-files -Gx"):
            with self.subTest(command=command):
                self.assertFalse(MODULE.shell_is_read_only(command))

    def test_curl_configs_leave_writes_unknown(self) -> None:
        """veda#195: a config may set curl's `output`, and `-w %output{}`
        names a file, so neither write shows on the command line. Where
        curl writes a file it names, the target is still read."""

        cwd = Path.cwd()
        for command in (
            "curl -K cfg https://x.example",
            "curl -sK.tmp/cfg https://x.example",
            "curl --conf cfg https://x.example",
            "curl --CONFIG cfg https://x.example",
            "printf 'output = \"/x\"' | curl -K - https://x.example",
            "HOME=.tmp curl https://x.example",
            "HOME=.tmp; curl https://x.example",
            "export CURL_HOME=.tmp; curl https://x.example",
            "XDG_CONFIG_HOME=.tmp curl https://x.example",
            "curl -w '%output{/x}x' https://x.example",
            "curl -o .tmp/a -w '%output{/x}x' https://x.example",
            "curl -s -w @fmt https://x.example",
            "curl -sw@fmt https://x.example",
            "curl --write-out @fmt https://x.example",
            "curl --writ @fmt https://x.example",
            # An assignment meets a curl nested below it, and the variables
            # that name a file or folder curl writes count as the config's do.
            "HOME=.tmp; echo $(curl -s https://x.example)",
            "HOME=.tmp; cat <(curl -s https://x.example)",
            "HOME=.tmp bash -c 'curl -s https://x.example'",
            "HOME+=/x curl -s https://x.example",
            "HOME=.tmp; command curl -s https://x.example",
            "SSLKEYLOGFILE=/x curl -s https://x.example",
            "QLOGDIR=/x curl -s https://x.example",
            "export sslkeylogfile=/x; curl -s https://x.example",
        ):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.mutation_directories(command, cwd))
        targets = MODULE.mutation_directories("curl -sS -o .tmp/a https://x.example", cwd)
        self.assertIsNotNone(targets)
        self.assertIn(cwd.resolve() / ".tmp" / "a", targets)

    def test_expansions_that_may_be_options_leave_operands_unknown(self) -> None:
        """Once, `X=--output=<elsewhere>; git log -1 $X` passed: the
        parser read `$X` as a revision. Now an option-blind mutator with such
        an expansion has no provable targets."""

        cwd = Path.cwd()
        for command in (
            "X=--output=/elsewhere/out; git log -1 $X",
            "git log -1 \"$X\"",
            "X=-delete; find /elsewhere $X",
            "x=w; sed \"$x /elsewhere/out\" tracked.txt",
            "X='-C /elsewhere'; git $X commit --allow-empty -m x",
            "printf -v PATH %s ./bin; ls",
            # GNU cp, mv, ln and install read -t<dir> as the destination.
            'x=-t/elsewhere; cp "$x" a b',
            'mv "$x" a b',
            'ln "$x" a b',
            'install "$x" a b',
        ):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.mutation_directories(command, cwd))
        # The checked mutators still take an expansion they confine.
        for command in ('chmod "$MODE" tracked.txt', "rm -f tracked.txt 2>/dev/null"):
            with self.subTest(command=command):
                self.assertEqual(MODULE.mutation_directories(command, cwd), [cwd, cwd / "tracked.txt"])

    def test_tee_to_dev_null_writes_no_file(self) -> None:
        cwd = Path.cwd()
        self.assertEqual(MODULE.mutation_directories("echo x | tee /dev/null out", cwd), [cwd, cwd / "out"])
        self.assertEqual(MODULE.mutation_directories("ls | tee /dev/null; touch x", cwd), [cwd, cwd / "x"])

    def test_loop_values_are_read_once_each(self) -> None:
        bindings: dict[str, tuple[str, ...]] = {}
        header = MODULE.split_commands("for n in 1 2")[0]
        MODULE.update_bindings(header, bindings)
        self.assertEqual(bindings, {"n": ("1", "2")})
        words = MODULE.split_commands('sed -n "${n}p" f')[0]
        self.assertEqual(
            [list(map(str, variant)) for variant in MODULE.bound_variants(words, bindings)],
            [["sed", "-n", "1p", "f"], ["sed", "-n", "2p", "f"]],
        )
        many = MODULE.split_commands("for a in " + " ".join(map(str, range(9))))[0]
        MODULE.update_bindings(many, bindings)
        MODULE.update_bindings(MODULE.split_commands("for b in " + " ".join(map(str, range(9))))[0], bindings)
        self.assertIsNone(MODULE.bound_variants(MODULE.split_commands("echo $a$b")[0], bindings))
        MODULE.update_bindings(MODULE.split_commands("read -r n")[0], bindings)
        self.assertNotIn("n", bindings)
        MODULE.update_bindings(MODULE.split_commands("for a in $(ls)")[0], bindings)
        self.assertNotIn("a", bindings)


class GitProbesTest(unittest.TestCase):
    """What git is asked with, and which of its answers count."""

    def test_git_environment_drops_only_git_variables(self) -> None:
        caller = {"GIT_DIR": "/x", "GIT_CONFIG_COUNT": "1", "HOME": "/h", "LANG": "C", "MY_GIT_": "y"}
        with mock.patch.dict(os.environ, caller, clear=True):
            self.assertEqual(MODULE.git_environment(), {"HOME": "/h", "LANG": "C", "MY_GIT_": "y"})

    def test_only_a_clean_exit_is_an_answer(self) -> None:
        # Exit 1 is a failure, and so is a negative code: git killed by a signal.
        for code, answer in ((0, "out"), (1, None), (128, None), (-1, None), (-9, None)):
            with self.subTest(code=code):
                done = subprocess.CompletedProcess(["git"], code, " out \n", "")
                with mock.patch.object(MODULE.subprocess, "run", return_value=done):
                    self.assertEqual(MODULE.run_git(Path("."), "status"), answer)

        class Exited:
            def __init__(self, code: int) -> None:
                self.returncode = code

            def communicate(self) -> tuple[str, None]:
                return " out \n", None

        codes = iter((0, 1, -1, 0))
        with mock.patch.object(MODULE.subprocess, "Popen", lambda *_args, **_kwargs: Exited(next(codes))):
            self.assertEqual(
                MODULE.run_git_all([(Path("."), ("status",))] * 4), ["out", None, None, "out"]
            )


class CheckoutFilesTest(BoundaryFixture):
    """The file reader's own refusals, each in its own words, and the layouts
    where it and git still agree."""

    def layout(self, name: str, *, head: bool = True, objects: bool = True, refs: bool = True) -> Path:
        """A folder holding a `.git` directory with only the parts asked for."""

        top = self.external / name
        dot_git = top / ".git"
        dot_git.mkdir(parents=True)
        if head:
            (dot_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        if objects:
            (dot_git / "objects").mkdir()
        if refs:
            (dot_git / "refs").mkdir()
        return top

    def refused(self, place: Path, words: str) -> None:
        with self.assertRaisesRegex(MODULE.GitMustAnswer, words):
            MODULE.checkout_from_files(place)

    def test_git_files_are_read_up_to_a_mebibyte(self) -> None:
        path = self.external / "file"
        path.write_text("#" * (1024 * 1024), encoding="utf-8")
        self.assertEqual(len(MODULE.read_git_file(path) or ""), 1024 * 1024)
        path.write_text("#" * (1024 * 1024 + 1), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.GitMustAnswer, "larger than this reader reads"):
            MODULE.read_git_file(path)

    def test_each_refusal_says_its_reason(self) -> None:
        missing = self.external / "missing"
        self.refused(missing, "No such file or directory")
        (self.external / "plain.txt").write_text("x", encoding="utf-8")
        self.refused(self.external / "plain.txt", "is not a directory")
        pointer = self.external / "pointer"
        pointer.mkdir()
        (pointer / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
        self.refused(pointer, "No such file or directory")
        self.refused(self.layout("headless", head=False), "has no HEAD")
        self.refused(self.layout("no-objects", objects=False), "is not a repository")
        self.refused(self.layout("no-refs", refs=False), "is not a repository")
        empty = self.layout("empty-commondir")
        (empty / ".git" / "commondir").write_text("  \n", encoding="utf-8")
        self.refused(empty, "commondir is empty")
        lost = self.layout("lost-commondir")
        (lost / ".git" / "commondir").write_text("../gone\n", encoding="utf-8")
        self.refused(lost, "No such file or directory")

    def test_a_git_dir_not_named_dot_git_is_refused(self) -> None:
        # Names on both sides of ".git".
        for name in (".a", "-x", "zz", ".gz"):
            with self.subTest(name=name):
                top = self.layout(f"named{name}")
                (top / ".git").rename(top / name)
                (top / ".git").write_text(f"gitdir: {name}\n", encoding="utf-8")
                self.refused(top, "is not a checkout's .git")

    def test_a_folder_inside_the_common_dir_is_refused(self) -> None:
        # Its own `.git` names the Claude worktree's git dir, which lies
        # outside it; the common dir holds it.
        inner = self.main / ".git" / "inner"
        inner.mkdir()
        git_dir = git_output(self.claude, "rev-parse", "--absolute-git-dir")
        (inner / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        self.refused(inner, "is inside a git dir")

    def test_another_owner_either_side_is_refused(self) -> None:
        for other in (os.geteuid() + 1, os.geteuid() - 1):
            with self.subTest(euid=other):
                with mock.patch.object(MODULE.os, "geteuid", return_value=other):
                    self.refused(self.claude, "is owned by another user")

    def test_the_walk_stops_at_another_filesystem(self) -> None:
        start = self.main / "sub" / "deeper"
        start.mkdir(parents=True)
        found = MODULE.checkout_from_files(start)
        self.assertIsNotNone(found)
        real = Path.stat
        moved = self.main.resolve()
        for by in (1, -1):

            def stat(path: Path, *args: object, _by: int = by, **kwargs: object) -> os.stat_result:
                result = real(path, *args, **kwargs)
                if path != moved:
                    return result
                fields = list(result)
                fields[2] = result.st_dev + _by
                return os.stat_result(fields)

            with self.subTest(by=by), mock.patch.object(MODULE.Path, "stat", stat):
                self.assertIsNone(MODULE.checkout_from_files(start))

    def test_a_linked_git_dir_outside_the_common_dir(self) -> None:
        # Its git dir sorts before the common dir, and git takes it as linked.
        git_dir = self.external / "wt-gitdir"
        shutil.copytree(Path(git_output(self.claude, "rev-parse", "--absolute-git-dir")), git_dir)
        (git_dir / "commondir").write_text(f"{(self.main / '.git').resolve()}\n", encoding="utf-8")
        elsewhere = self.external / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        (git_dir / "gitdir").write_text(f"{elsewhere / '.git'}\n", encoding="utf-8")
        expected = (elsewhere.resolve(), True, self.main.resolve())
        self.assertEqual(MODULE.checkout_state_from_git(elsewhere), expected)
        with mock.patch.object(MODULE, "run_git_all", side_effect=AssertionError("git started")):
            self.assertEqual(MODULE.checkout_state(elsewhere), expected)

    def test_a_commondir_naming_its_own_git_dir_is_the_main_checkout(self) -> None:
        (self.main / ".git" / "commondir").write_text(".\n", encoding="utf-8")
        expected = (self.main.resolve(), False, self.main.resolve())
        self.assertEqual(MODULE.checkout_state_from_git(self.main), expected)
        with mock.patch.object(MODULE, "run_git_all", side_effect=AssertionError("git started")):
            self.assertEqual(MODULE.checkout_state(self.main), expected)

    def test_a_listing_without_a_worktree_is_no_answer(self) -> None:
        paths, _listing = MODULE.run_git_all([(self.claude, probe) for probe in MODULE.CHECKOUT_PROBES])
        with mock.patch.object(MODULE, "run_git_all", return_value=[paths, "bare\n"]):
            self.assertIsNone(MODULE.checkout_state_from_git(self.claude))

    def test_config_comments_section_and_key_names(self) -> None:
        config = self.external / "config"
        moves = {
            "a comment before core": "; note\n[core]\n\tworktree = /elsewhere\n",
            "a subsection of core": '[core "sub"]\n\tworktree = /elsewhere\n',
            "a subsection of core, unspaced": '[core"sub"]\n\tworktree = /elsewhere\n',
        }
        stays = {
            "a comment ending in a backslash": "# note \\\n[core]\n",
            "a comment after the extensions header": "[extensions] # a note\n",
            "the keys in a section before core": "[alias]\n\tworktree = x\n\tbare = true\n\trepositoryformatversion = 9\n",
            "the keys in a section after core": '[remote "x"]\n\tworktree = x\n\tbare = true\n\trepositoryformatversion = 9\n',
            "core keys before the ones that move": "[core]\n\tabbrev = 12\n",
            "core keys after the ones that move": "[core]\n\tfilemode = true\n\tzzz = 9\n",
        }
        for name, text in moves.items():
            with self.subTest(moves=name):
                config.write_text(text, encoding="utf-8")
                with self.assertRaises(MODULE.GitMustAnswer):
                    MODULE.check_repository_config(config)
        for name, text in stays.items():
            with self.subTest(stays=name):
                config.write_text(text, encoding="utf-8")
                MODULE.check_repository_config(config)

    def test_a_shared_link_aimed_past_the_shared_folder_exposes_nothing(self) -> None:
        shared = self.main / ".local"
        shared.mkdir()
        later = self.main / "zz"
        later.mkdir()
        (self.claude / ".local").symlink_to(later, target_is_directory=True)
        self.assertFalse(MODULE.is_session_target(shared / "run.md", self.claude, self.main))

    def test_a_project_dir_through_a_missing_folder_is_not_the_checkout(self) -> None:
        own = mock.Mock(env=())
        for project, owned in ((str(self.main), True), (f"{self.main}/missing/..", False)):
            with self.subTest(project=project):
                environ = {"CLAUDE_PROJECT_DIR": project}
                self.assertEqual(MODULE.owns_plain_checkout(own, self.main, environ), owned)


class TopLevelStringTest(unittest.TestCase):
    def test_top_level_string(self) -> None:
        for text, found in (
            ('   {"cwd": "/x"}', "/x"),
            ('{"cwd":"/x"}', "/x"),
            ('{"a": "cwd", "cwd": "/x"}', "/x"),
            ('{"a": "cwd", "b": "/x"}', None),
            ('{"a": "cwd"}"x"', None),
            ('{"a": 1} {"cwd": "/x"}', None),
            ('{"a": [1]} {"cwd": "/x"}', None),
            ('{"cwd": ', None),
            ('{"a": "' + "x" * 300 + '"', None),
            ('{"a": "' + "x" * 300 + '", "cwd": "/y"}', "/y"),
        ):
            with self.subTest(text=text[:40]):
                self.assertEqual(MODULE.top_level_string(text, "cwd"), found)


class RecordsFixture(unittest.TestCase):
    """A worktree and the app's records folder, under a temp HOME."""

    HOST = "local_00000000-0000-4000-8000-000000000000"
    EARLY = "local_11111111-1111-4111-8111-111111111111"
    LATE = "local_22222222-2222-4222-8222-222222222222"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        temp = Path(self.temporary.name).resolve()
        self.root = temp / "their-task"
        self.root.mkdir()
        self.home = temp / "home"
        self.records = self.home / "Library" / "Application Support" / "Claude" / "claude-code-sessions" / "a" / "o"
        self.records.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def scan(self) -> object:
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            return MODULE.worktree_owners(self.root, self.HOST)


class RecordSizesTest(RecordsFixture):
    """The limits on what `worktree_owners` reads, at their exact sizes."""

    def test_a_record_of_eight_mebibytes_is_read(self) -> None:
        limit = 8 * 1024 * 1024
        for session, size in ((self.EARLY, limit), (self.LATE, limit + 1)):
            text = json.dumps({"sessionId": session, "cwd": str(self.root), "padding": ""})
            text = text[:-2] + "x" * (size - len(text)) + '"}'
            self.assertEqual(len(text.encode()), size)
            (self.records / f"{session}.json").write_text(text, encoding="utf-8")
        self.assertEqual(self.scan(), MODULE.OwnerScan((self.EARLY,), 1))

    def test_the_head_is_four_kibibytes(self) -> None:
        # Each record's cwd names another folder and closes at its last byte,
        # and the rest names the worktree but does not parse. A cwd whole in
        # the head skips the record unread; one cut by the head is read whole,
        # fails to parse and is counted.
        for session, length in ((self.EARLY, 4096), (self.LATE, 4097)):
            text = f'{{"sessionId": "{session}", "cwd": "/'
            text += "x" * (length - len(text) - 1) + '"'
            self.assertEqual(len(text), length)
            text += f', "note": "{self.root.name}", "isArch'
            (self.records / f"{session}.json").write_text(text, encoding="utf-8")
        self.assertEqual(self.scan(), MODULE.OwnerScan((), 1))
class StringEndTest(unittest.TestCase):
    def test_string_end(self) -> None:
        for text, start, end in (
            ('"ab"', 0, 3),
            ('x"ab"', 1, 4),
            ('""', 0, 1),
            ('"a\\"b"', 0, 5),
            ('"\\\\"', 0, 3),
            ('"a\nb"', 0, 4),
            ('"a\\\nb"', 0, 5),
            ('"a', 0, None),
            ('"a\\', 0, None),
            ('"a\\"', 0, None),
        ):
            with self.subTest(text=text):
                self.assertEqual(MODULE.string_end(text, start), end)


class SessionRecordTest(unittest.TestCase):
    """`session_record` called directly: its callers swallow what it raises."""

    HOST = "local_55555555-5555-4555-8555-555555555555"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.app = Path(self.temporary.name).resolve() / "app"
        self.records = self.app / "claude-code-sessions" / "a" / "o"
        self.records.mkdir(parents=True)
        self.path = self.records / f"{self.HOST}.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def record(self, text: str) -> dict[str, object] | None:
        self.path.write_text(text, encoding="utf-8")
        return MODULE.session_record(self.app, self.HOST)

    def test_exactly_one_record_counts(self) -> None:
        self.assertIsNone(MODULE.session_record(self.app, self.HOST))
        good = {"sessionId": self.HOST}
        self.assertEqual(self.record(json.dumps(good)), good)
        other = self.app / "claude-code-sessions" / "b" / "o"
        other.mkdir(parents=True)
        (other / f"{self.HOST}.json").write_text(json.dumps(good), encoding="utf-8")
        self.assertIsNone(MODULE.session_record(self.app, self.HOST))

    def test_a_symlink_or_a_folder_is_no_record(self) -> None:
        real = self.app / "real.json"
        real.write_text(json.dumps({"sessionId": self.HOST}), encoding="utf-8")
        self.path.symlink_to(real)
        self.assertIsNone(MODULE.session_record(self.app, self.HOST))
        self.path.unlink()
        self.path.mkdir()
        self.assertIsNone(MODULE.session_record(self.app, self.HOST))

    def test_a_record_of_eight_mebibytes_is_read(self) -> None:
        limit = 8 * 1024 * 1024
        for size, read in ((limit, True), (limit + 1, False)):
            with self.subTest(size=size):
                text = json.dumps({"sessionId": self.HOST})
                text = text[:-1] + " " * (size - len(text)) + "}"
                self.assertEqual(len(text.encode()), size)
                found = self.record(text)
                self.assertEqual(found, {"sessionId": self.HOST} if read else None)

    def test_what_cannot_be_read_or_parsed_is_no_record(self) -> None:
        self.assertIsNone(self.record("{"))
        self.assertIsNone(self.record("[" * 100_000))
        self.path.write_text(json.dumps({"sessionId": self.HOST}), encoding="utf-8")
        with mock.patch.object(MODULE.Path, "read_text", side_effect=PermissionError("no")):
            self.assertIsNone(MODULE.session_record(self.app, self.HOST))

    def test_the_record_names_its_own_session(self) -> None:
        for name in (
            "local_00000000-0000-4000-8000-000000000000",
            "local_99999999-9999-4999-8999-999999999999",
        ):
            with self.subTest(name=name):
                self.assertIsNone(self.record(json.dumps({"sessionId": name})))
        self.assertIsNone(self.record("[]"))


class OwnerRecordsTest(RecordsFixture):
    """Which records `worktree_owners` reads past the head, and that one
    record it passes over never ends the scan."""

    def write(self, name: str, text: str) -> None:
        (self.records / name).write_text(text, encoding="utf-8")

    def owner(self) -> None:
        self.write(f"{self.EARLY}.json", json.dumps({"sessionId": self.EARLY, "cwd": str(self.root)}))

    def test_the_needle_is_the_whole_folder_name(self) -> None:
        # No top-level cwd in the head, and the text holds the name cut at
        # either end but never whole: the record is passed over unparsed.
        name = self.root.name
        self.write("local_0.json", f"x {name[1:]} {name[:-1]}")
        self.assertEqual(self.scan(), MODULE.OwnerScan((), 0))

    def test_a_record_that_is_not_a_file_is_passed_over(self) -> None:
        (self.records / "local_0.json").mkdir()
        self.owner()
        self.assertEqual(self.scan(), MODULE.OwnerScan((self.EARLY,)))

    def test_a_record_without_the_name_is_passed_over(self) -> None:
        self.write("local_0.json", "x")
        self.owner()
        self.assertEqual(self.scan(), MODULE.OwnerScan((self.EARLY,)))

    def test_a_record_that_does_not_parse_is_counted_and_passed_over(self) -> None:
        self.write("local_0.json", f"{self.root.name} {{")
        self.owner()
        self.assertEqual(self.scan(), MODULE.OwnerScan((self.EARLY,), 1))

    def test_a_head_naming_another_folder_is_passed_over(self) -> None:
        # Each head's cwd is another folder: a link of another name to the
        # worktree, or a folder of the worktree's name elsewhere. A record
        # read whole past that would name the worktree (a later cwd wins).
        temp = self.root.parent
        for link in ("aa", "zz"):
            (temp / link).symlink_to(self.root)
        heads = (temp / "aa", temp / "zz", temp / "a" / self.root.name, temp / "z" / self.root.name)
        for number, head in enumerate(heads):
            session = f"local_{number}{self.EARLY[7:]}"
            text = f'{{"cwd": {json.dumps(str(head))}, "sessionId": "{session}", "cwd": {json.dumps(str(self.root))}}}'
            self.write(f"{session}.json", text)
        self.assertEqual(self.scan(), MODULE.OwnerScan((), 0))


class GitAndShellHelpersTest(unittest.TestCase):
    PROBE = "rev-parse --path-format=absolute --show-toplevel --git-dir --git-common-dir"

    def test_deny_exits_two(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as raised:
                MODULE.deny("no")
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(stderr.getvalue(), "BLOCKED: no\n")

    def test_run_git_result_reads_text(self) -> None:
        result = MODULE.run_git_result(Path("."), "--version")
        self.assertEqual(result.returncode, 0)
        self.assertIsInstance(result.stdout, str)

    def test_checkout_failure_reads_each_answer(self) -> None:
        answered = (
            "every git probe answered on re-run, so the earlier failure did not "
            "reproduce; `git worktree list --porcelain` naming no worktree is the "
            "remaining way this can happen"
        )
        for code, stdout, stderr, said in (
            (0, "x", "", answered),
            (0, " \n", "", f"`git {self.PROBE}` answered nothing"),
            (1, "x", "", f"`git {self.PROBE}` exited 1 with no message"),
            (-9, "x", "", f"`git {self.PROBE}` exited -9 with no message"),
            (128, "", "first\nsecond\n", f"`git {self.PROBE}` failed: first"),
        ):
            with self.subTest(code=code, stdout=stdout):
                done = subprocess.CompletedProcess(["git"], code, stdout, stderr)
                with mock.patch.object(MODULE, "run_git_result", return_value=done):
                    self.assertEqual(MODULE.checkout_failure(Path(".")), said)

    def test_keyword_only_arguments(self) -> None:
        with self.assertRaises(TypeError):
            MODULE.ShellWord("x", (False,), True)
        with self.assertRaises(TypeError):
            MODULE.redirection_end(">&1", 1, True)

    def test_shell_suffixed_keeps_quoting(self) -> None:
        word = MODULE.shell_suffixed(MODULE.ShellWord("ab", (False, True)), "-x")
        self.assertIsInstance(word, MODULE.ShellWord)
        self.assertEqual((word, word.protected), ("ab-x", (False, True, True, True)))
        plain = MODULE.shell_suffixed("ab", "-x")
        self.assertEqual((type(plain), plain), (str, "ab-x"))

    def test_redirection_end(self) -> None:
        long = "x" * 300
        for command, start, duplicate, end in (
            (">&1", 1, True, 3),
            (">&12 x", 1, True, 4),
            (">&-", 1, True, 3),
            (">&1x", 1, True, None),
            (">&x", 1, True, None),
            (long + ">&2", 301, True, 303),
            (">/dev/null", 1, False, 10),
            (">  \t/dev/null;", 1, False, 13),
            (">>/dev/null", 1, False, 11),
            (">| /dev/null", 1, False, 12),
            (">/dev/nullx", 1, False, None),
            (">/dev/nul", 1, False, None),
            (long + "> /dev/null", 301, False, 311),
        ):
            with self.subTest(command=command[-16:], start=start):
                self.assertEqual(MODULE.redirection_end(command, start, duplicate=duplicate), end)

    def test_substitution_end_refuses_what_it_cannot_place(self) -> None:
        for body, end in (
            ("a)", 1),
            ("# x)", None),
            ("case x in a) ;; esac)", None),
            ("abc", None),
            ("a\\", None),
            ("a" * 300 + "\\", None),
        ):
            with self.subTest(body=body[:16]):
                self.assertEqual(MODULE.substitution_end(body, 0), end)


class CompilesCleanly(unittest.TestCase):
    """Each test first compiles boundary.py with warnings as errors. `is`
    against a literal (`character is "("`) compiles only with a SyntaxWarning:
    it tests identity where equality was meant."""

    def setUp(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(MODULE_PATH.read_text(encoding="utf-8"), str(MODULE_PATH), "exec")


class SubstitutionEndTest(CompilesCleanly):
    def test_where_a_substitution_closes(self) -> None:
        for body, end in (
            # Single quotes hide every character but the closing quote.
            ("'a)b')", 5),
            ("' )')", 4),
            ("'ab')", 4),
            ("'')", 2),
            ("'a'#)", 4),
            # A backslash takes the next character, and a word goes on.
            ("\\))", 2),
            ("\\a#)", 3),
            # Double quotes.
            ('"a)")', 4),
            ('" )")', 4),
            # A nested substitution, four characters in; a word goes on past it.
            ("abc$(b)#)", 8),
            ("abc$(')')x)", 10),
            ("$b)", 2),
            ("$ )", 2),
            ("$(`)", None),
            # Parentheses.
            ("(a))", 3),
            ("(a)b)", 4),
            ("a(b)#)", None),
            (" (b)#)", None),
            # A comment starts a word, after a blank too.
            (" a)", 2),
            # `<` alone is read; `<<` is a here document.
            ("a<b)", 3),
            (" <b)", 3),
            ("<b)", 2),
            ("< b)", 3),
            ("a<<b)", None),
            # `case` as a whole word only, four characters in.
            ("    case x)", None),
            ("    cases)", 9),
            # `$'` and `$"` outside double quotes; inside them `$'` is plain.
            ("$'a')", None),
            ('"$\'")', 4),
        ):
            with self.subTest(body=body):
                self.assertEqual(MODULE.substitution_end(body, 0), end)


class OptionFreeTest(unittest.TestCase):
    def test_only_object_and_ref_names(self) -> None:
        for body, free in (
            ("git rev-parse HEAD", True),
            ("git merge-base HEAD main", True),
            ("git rev-parse --verify HEAD", True),
            ("git rev-parse --short=7 HEAD", True),
            ("git rev-parse --short=123 HEAD", False),
            ("git rev-parse", False),
            ("echo rev-parse HEAD", False),
            ("ls rev-parse HEAD", False),
            ("git log HEAD", False),
            ("git rev-parse $x", False),
            ("git rev-parse --all", False),
            ("git rev-parse --verify --all", False),
            ("git rev-parse HEAD; git rev-parse HEAD", False),
            ("git rev-parse 'HEAD", False),
            ("", False),
        ):
            with self.subTest(body=body):
                self.assertIs(MODULE.substitution_is_option_free(body), free)


class TokenizeSubstitutionTest(CompilesCleanly):
    def test_a_substitution_stands_in_for_its_word(self) -> None:
        for command, text, protected in (
            ("cat <(echo a)", "/dev/fd/63", (True,) * 10),
            ("echo $(git rev-parse HEAD)", "0" * 40, (True,) * 40),
            ("echo $(echo ab)", "$(echo ab)", (False,) * 10),
            ('echo "$(echo ab)"', "$(echo ab)", (False,) + (True,) * 9),
        ):
            with self.subTest(command=command):
                tokens = MODULE.tokenize_command(command)
                assert tokens is not None
                self.assertEqual(len(tokens), 2)
                self.assertEqual(tokens[1], text)
                self.assertEqual(tokens[1].protected, protected)

    def test_the_scan_resumes_past_the_substitution(self) -> None:
        self.assertEqual(MODULE.tokenize_command("echo $(echo ab) x"), ["echo", "$(echo ab)", "x"])

    def test_backslashes(self) -> None:
        for command, text, protected in (
            ("echo \\$x", "$x", (True, False)),
            ('echo "a\\b"', "a\\b", (True, True, True)),
            ("echo a\\\tb", "a\tb", (False, True, False)),
            ("echo a\\\nb", "ab", (False, False)),
        ):
            with self.subTest(command=command):
                tokens = MODULE.tokenize_command(command)
                assert tokens is not None
                self.assertEqual(tokens[1:], [text])
                self.assertEqual(tokens[1].protected, protected)

    def test_line_continuations_join_a_dollar_to_what_follows(self) -> None:
        for command in ("echo $\\\n(pwd)", "echo $\\\n\\\n(pwd)", "echo $\\\n'a'", 'echo $\\\n\\\n"a"'):
            with self.subTest(command=command):
                self.assertIsNone(MODULE.tokenize_command(command))
        self.assertEqual(MODULE.tokenize_command("echo $\\\n\\\nx"), ["echo", "$x"])

    def test_substitutions_nest_eight_deep(self) -> None:
        command = "echo a"
        for _ in range(8):
            command = f"echo $({command})"
        self.assertIsNotNone(MODULE.tokenize_command(command))
        self.assertIsNone(MODULE.tokenize_command(f"echo $({command})"))
        self.assertIsNone(MODULE.tokenize_command(command, 1))


class TokenizeTailTest(CompilesCleanly):
    def assert_tokens(self, cases: tuple[tuple[str, list[str] | None], ...]) -> None:
        for command, tokens in cases:
            with self.subTest(command=command):
                self.assertEqual(MODULE.tokenize_command(command), tokens)

    def test_a_dollar_and_what_follows_it(self) -> None:
        self.assert_tokens((
            # A continuation joins only a dollar to `(`.
            ("echo !\\\n(x)", ["echo", "!", "(", "x", ")"]),
            ("echo a\\\n(x)", ["echo", "a", "(", "x", ")"]),
            ("echo $\\\n!", ["echo", "$!"]),
            # `(` after anything but a dollar is an operator.
            ("echo (pwd)", ["echo", "(", "pwd", ")"]),
            ("echo $ x", ["echo", "$", "x"]),
            # `$((` is arithmetic, `$( (` is not, four characters in.
            ("echo $((pwd))", None),
            ("echo  $((pwd))", None),
            ("echo $( pwd)", ["echo", "$( pwd)"]),
        ))

    def test_double_quotes_protect_all_but_a_dollar(self) -> None:
        for command, protected in (('echo "a b"', (True, True, True)), ('echo "a$b"', (True, False, True))):
            with self.subTest(command=command):
                tokens = MODULE.tokenize_command(command)
                assert tokens is not None
                self.assertEqual(tokens[1].protected, protected)

    def test_comments_and_output_redirections(self) -> None:
        self.assert_tokens((
            ("echo a #x\nls", ["echo", "a", ";", "ls"]),
            ("echo #x", ["echo"]),
            ("echo !x", ["echo", "!x"]),
            ("echo a%>/dev/null", ["echo", "a%"]),
            ("echo a &?/dev/null", ["echo", "a", "&", "?/dev/null"]),
            ("echo 2&>/dev/null", ["echo", "2"]),
            ("echo 2>/dev/null", ["echo"]),
        ))

    def test_process_substitution_and_input_redirections(self) -> None:
        self.assert_tokens((
            ("echo =(pwd)", ["echo", "=", "(", "pwd", ")"]),
            ("echo a;(pwd)", ["echo", "a", ";", "(", "pwd", ")"]),
            ("cat <(echo a) b", ["cat", "/dev/fd/63", "b"]),
            ("cat < < a", None),
            ("cat < >/dev/null", None),
            ("cat < ;", None),
            ("cat <a<b", ["cat"]),
            ("cat 2<a", ["cat"]),
            ("cat 2< a", ["cat"]),
            ("cat <<<'a b'", ["cat"]),
            ("cat <'a b' c", ["cat", "c"]),
            ("cat <&3 x", ["cat", "x"]),
            ("cat <&- x", ["cat", "x"]),
            ("cat <&3x", None),
            ("cat <&", None),
        ))

    def test_operators(self) -> None:
        self.assert_tokens((("echo a&&b", ["echo", "a", "&&", "b"]), ("a\nb", ["a", ";", "b"])))
        tokens = MODULE.tokenize_command("a&&b")
        assert tokens is not None
        self.assertTrue(tokens[1].operator)
        self.assertEqual(tokens[1].protected, (False, False))

    def test_split_commands_nests_eight_deep(self) -> None:
        command = "echo a"
        for _ in range(8):
            command = f"echo $({command})"
        self.assertIsNotNone(MODULE.split_commands(command))
        self.assertIsNone(MODULE.split_commands(f"echo $({command})"))


class EffectiveSegmentTest(CompilesCleanly):
    def test_wrappers_are_read_off(self) -> None:
        for words, segment in (
            (["a/", "x"], (["a/", "x"], False, False)),
            (["then", "env", "ls"], (["ls"], True, False)),
            (["!", "ls"], (["ls"], True, False)),
            (["!", "env", "ls"], (["ls"], True, False)),
            (["A=1", "ls"], (["ls"], True, False)),
            (["PATH=x", "ls"], (["ls"], True, True)),
            (["time", "ls"], (["ls"], True, False)),
            (["command"], ([], True, False)),
            (["command", "-v", "ls"], (["true"], False, False)),
            (["command", "-V"], (["true"], False, False)),
            (["command", "-p", "ls"], (["ls"], True, True)),
            (["command", "--", "ls"], (["ls"], True, False)),
            (["command", "-", "x"], (["-", "x"], True, False)),
            (["command", "ls", "-p"], (["ls", "-p"], True, False)),
            (["command", "env", "ls"], (["ls"], True, False)),
            (["env", "-u"], None),
            (["env", "-u", "PATH", "ls"], (["ls"], True, True)),
            (["env", "-u", "HOME", "ls"], (["ls"], True, False)),
            (["env", "-u", "ZZZ", "ls"], (["ls"], True, False)),
            (["env", "-i", "-u", "PATH"], ([], True, True)),
            (["env", "-i", "ls"], (["ls"], True, True)),
            (["env", "--ignore-environment", "ls"], (["ls"], True, True)),
            (["env", "--", "ls"], (["ls"], True, False)),
            (["env", "-", "ls"], None),
            (["env", "-x"], None),
            (["env", "-C", "x"], None),
            (["env", "--chdir=x"], None),
            (["env", "-S", "x"], None),
            (["env", "--split-string=x"], None),
            (["env", "--unset=PATH", "ls"], (["ls"], True, True)),
            (["env", "--unset=PATH=x", "ls"], (["ls"], True, False)),
            (["env", "--unset=HOME", "ls"], (["ls"], True, False)),
            (["env", "--unset=ZZZ", "ls"], (["ls"], True, False)),
            (["env", "A=1", "ls"], (["ls"], True, False)),
            (["env", "PATH=x", "ls"], (["ls"], True, True)),
            (["env", "ls", "-l"], (["ls", "-l"], True, False)),
            (["env", "nice", "ls"], (["ls"], True, False)),
            (["exec", "-a"], None),
            (["exec", "-a", "x", "ls"], (["ls"], True, False)),
            (["exec", "-c", "ls"], (["ls"], True, True)),
            (["exec", "-l", "ls"], (["ls"], True, False)),
            (["exec", "--", "ls"], (["ls"], True, False)),
            (["exec", "-x"], None),
            (["exec", "ls", "-l"], (["ls", "-l"], True, False)),
            (["exec", "env", "ls"], (["ls"], True, False)),
            # Each option is read on to the next one.
            (["env", "-u", "HOME", "-i", "ls"], (["ls"], True, True)),
            (["env", "--", "-i", "ls"], (["ls"], True, True)),
            (["env", "--unset=HOME", "-i", "ls"], (["ls"], True, True)),
            (["env", "A=1", "-i", "ls"], (["ls"], True, True)),
            (["env", "-i", "-u", "HOME", "ls"], (["ls"], True, True)),
            (["exec", "-a", "x", "-c", "ls"], (["ls"], True, True)),
            (["exec", "-l", "-c", "ls"], (["ls"], True, True)),
            (["command", "--", "-p", "ls"], (["ls"], True, True)),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.effective_segment(words), segment)


class EffectiveSegmentWrappersTest(CompilesCleanly):
    def test_time_nice_and_builtin(self) -> None:
        for words, segment in (
            (["time", "-p", "-x", "ls"], None),
            (["time", "ls", "-l"], (["ls", "-l"], True, False)),
            (["time", "env", "ls"], (["ls"], True, False)),
            (["time", "--", "ls"], (["ls"], True, False)),
            (["nice", "ls"], (["ls"], True, False)),
            (["nice", "-n", "5", "ls"], (["ls"], True, False)),
            (["nice", "-n"], None),
            (["nice", "-n", "x", "ls"], None),
            (["nice", "--adjustment", "-3", "ls"], (["ls"], True, False)),
            (["nice", "--adjustment=5", "ls"], (["ls"], True, False)),
            (["nice", "--adjustment=x"], None),
            (["nice", "-5", "ls"], (["ls"], True, False)),
            (["nice", "--", "-x"], (["-x"], True, False)),
            (["nice", "-", "ls"], None),
            (["nice", "+5"], None),
            (["nice", "-n", "5", "-3", "ls"], (["ls"], True, False)),
            (["nice", "--adjustment=5", "-3", "ls"], (["ls"], True, False)),
            (["nice", "-5", "-3", "ls"], (["ls"], True, False)),
            (["nice", "ls", "-l"], (["ls", "-l"], True, False)),
            (["nice", "env", "ls"], (["ls"], True, False)),
            (["builtin"], ([], True, False)),
            (["builtin", "--", "ls"], (["ls"], True, False)),
            (["builtin", "ls"], (["ls"], True, False)),
            (["builtin", "-", "ls"], (["-", "ls"], True, False)),
            (["noglob", "ls"], (["ls"], True, False)),
            (["builtin", "env", "ls"], (["ls"], True, False)),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.effective_segment(words), segment)


class GitReadersTest(CompilesCleanly):
    def test_a_nested_git_c(self) -> None:
        for words, nested in (
            (["x", "git", "-C"], True),
            (["x", "/usr/bin/git", "y", "-C", "d"], True),
            (["git", "-C", "x"], False),
            (["x", "git"], False),
            (["x", "-C", "git"], False),
            (["x", "ls", "-C"], False),
            (["x", "a", "-C"], False),
            (["x", "git", "-A"], False),
            (["x", "git", "y", "-D"], False),
        ):
            with self.subTest(words=words):
                self.assertIs(MODULE.contains_nested_git_c(words), nested)

    def test_git_reads(self) -> None:
        for words, read_only in (
            (["git", "-c", "a=b", "log"], False),
            (["git", "--config-env=a=B", "log"], False),
            (["git"], True),
            (["git", "stash", "show"], True),
            (["git", "stash", "list"], True),
            (["git", "-C", "x", "stash", "show", "--output=f"], False),
            (["git", "stash", "show", "--bogus"], False),
            (["git", "zzz", "show"], False),
            (["git", "zzz", "list"], False),
            (["git", "aaa", "list"], False),
            (["git", "worktree", "list"], True),
            (["git", "worktree", "prune"], False),
            (["git", "worktree"], False),
        ):
            with self.subTest(words=words):
                self.assertIs(MODULE.git_is_read_only(words), read_only)

    def test_global_options(self) -> None:
        for words, command_index, inert in (
            (["git", "log"], 1, True),
            (["git", "-C", "d", "--no-pager", "log"], 4, True),
            (["git", "-C"], 2, True),
            (["git", "-P", "log"], 2, False),
            (["git", "--bogus", "log"], 2, False),
            (["git", "--no-pager", "--bogus", "log"], 3, False),
        ):
            with self.subTest(words=words):
                self.assertIs(MODULE.git_globals_are_inert(words, command_index), inert)

    def test_config_reads(self) -> None:
        for args, read in (
            ([], False),
            (["key"], True),
            (["key", "value"], False),
            (["get", "a"], True),
            (["get", "--unset"], False),
            (["list"], True),
            (["set", "a", "b"], False),
            (["--get", "a"], True),
            (["--global", "a"], True),
            (["--global", "--list"], True),
            (["--file", "f", "--list"], True),
            (["--file", "f", "a"], True),
            (["--file"], False),
            (["--file", "-x"], False),
            (["--file=f", "--list"], True),
            (["--foo=bar", "key"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.git_config_is_read(args), read)

    def test_listed_options(self) -> None:
        table = ("ni", "Ce", frozenset({"--flag"}), frozenset({"--val"}), frozenset({"--opt"}))
        for args, listed in (
            ([], True),
            (["-", "--bogus"], False),
            (["--", "--bogus"], True),
            (["--flag", "--bogus"], False),
            (["--flag=x"], False),
            (["--opt"], True),
            (["--opt=x", "--bogus"], False),
            (["--val"], False),
            (["--val", "--bogus"], True),
            (["--val", "v", "--bogus"], False),
            (["--val=v"], True),
            (["--val=v", "--bogus"], False),
            (["--bogus"], False),
            (["pattern", "--bogus"], False),
            (["-3", "--bogus"], False),
            (["-n"], True),
            (["-x"], False),
            (["-C"], False),
            (["-C", "v"], True),
            (["-C", "--bogus"], True),
            (["-C5", "--bogus"], False),
            (["-Cn", "--bogus"], False),
            (["-nC"], False),
            (["-nC", "--bogus"], True),
            (["-nC", "v", "--bogus"], False),
            (["-nCx", "--bogus"], False),
            (["-niC", "--bogus"], True),
            (["-niCx", "--bogus"], False),
            (["-in", "--bogus"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.git_options_are_listed(args, *table), listed)
        self.assertIs(MODULE.git_options_are_listed(["-3"], "n", "e", frozenset(), frozenset(), frozenset()), False)

    def test_inspection_outputs(self) -> None:
        for words, command_index, outputs in (
            (["git", "log", "-"], 1, None),
            (["git", "log", "--", "--output=x"], 1, []),
            (["git", "log", "--output=a", "--output", "b"], 1, ["a", "b"]),
            (["git", "log", "--output"], 1, None),
            (["git", "log", "--output="], 1, None),
            (["git", "log", "--output", "-x"], 1, None),
            (["git", "log", "--author", "x", "--oneline"], 1, []),
            (["git", "log", "--author"], 1, None),
            (["git", "log", "--author", "-x"], 1, None),
            (["git", "log", "-n", "5"], 1, []),
            (["git", "log", "--decorate=short"], 1, []),
            (["git", "log", "--format=a=b"], 1, []),
            (["git", "log", "--bogus=x"], 1, None),
            (["git", "log", "-Sfoo"], 1, []),
            (["git", "log", "-Gx"], 1, []),
            (["git", "log", "-S", "foo"], 1, []),
            (["git", "merge-base", "--is-ancestor", "a", "b"], 1, []),
            (["git", "log", "--is-ancestor"], 1, None),
            (["git", "ls-files", "-Sfoo"], 1, None),
            (["git", "log", "-p", "x"], 1, []),
            (["git", "-C", "d", "log", "--output", "o"], 3, ["o"]),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.git_inspection_outputs(words, command_index), outputs)

    def test_output_options(self) -> None:
        for words, command_index, outputs in (
            (["git", "x", "-", "--output=f"], 1, ["f"]),
            (["git", "x", "--", "--output=f"], 1, []),
            (["git", "x", "--output"], 1, None),
            (["git", "x", "--output", "f"], 1, ["f"]),
            (["git", "x", "--output", "-x"], 1, None),
            (["git", "x", "--output=", "y"], 1, None),
            (["git", "x", "--outp=f"], 1, None),
            (["git", "x", "--o"], 1, None),
            (["git", "x", "--other", "-o"], 1, []),
            (["git", "-C", "d", "x", "--output", "f"], 3, ["f"]),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.git_output_options(words, command_index), outputs)

    def test_destinations_by_verb(self) -> None:
        for words, destinations in (
            (["git", "add", "-o", "x"], []),
            (["git", "commit", "--file=x"], []),
            (["git", "archive", "-o", "x", "HEAD"], ["x"]),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.git_destination_operands(words, 1), destinations)


class GitFileWritersTest(CompilesCleanly):
    def test_long_option_names(self) -> None:
        for name, options, option in (
            ("--x", {"--x"}, "--x"),
            ("--", {"--x"}, None),
            ("-", {"--x"}, None),
            ("--q", {"--x"}, None),
            ("--a", {"--ab", "--ac"}, None),
            ("--abc", {"--abcd", "--x"}, "--abcd"),
        ):
            with self.subTest(name=name, options=options):
                self.assertEqual(MODULE.git_long_option(name, frozenset(options)), option)
        for word, prefix in (
            ("--", False), ("-", False), ("--e", True), ("--exec=x", True), ("--x", False), ("e", False),
        ):
            with self.subTest(word=word):
                self.assertIs(MODULE.git_long_prefix(word, "--exec"), prefix)
        for word, option in (("-", False), ("--", True), ("-x", True), ("x", False), ("", False)):
            with self.subTest(word=word):
                self.assertIs(MODULE.shell_option_word(word), option)

    def test_merge_file(self) -> None:
        for args, outputs in (
            (["a", "b", "c"], ["a"]),
            (["-p", "a", "b", "c"], []),
            (["--stdout", "a", "b", "c"], []),
            (["--object-id", "a", "b", "c"], []),
            (["-q", "a", "b", "c"], ["a"]),
            (["-z", "a", "b", "c"], None),
            (["-D", "x", "a", "b", "c"], None),
            (["-L", "x", "a", "b", "c"], ["a"]),
            (["-Lx", "a", "b", "c"], ["a"]),
            (["-L"], None),
            (["-qL", "x", "a", "b", "c"], ["a"]),
            (["-pL"], None),
            (["-", "b", "c"], ["-"]),
            (["--", "-a", "b", "c"], ["-a"]),
            (["a", "b", "c", "d"], None),
            (["a", "b"], None),
            (["--marker-size", "7", "a", "b", "c"], ["a"]),
            (["--marker-size=7", "a", "b", "c"], ["a"]),
            (["--marker-size"], None),
            (["--quiet=x", "a", "b", "c"], None),
            (["--bogus", "a", "b", "c"], None),
            (["--diff3", "a", "b", "c"], ["a"]),
            (["--o", "a", "b", "c"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_merge_file_outputs(args), outputs)

    def test_fast_import_and_credential_store(self) -> None:
        for args, outputs in (
            (["--export-marks="], None),
            (["--export-marks=m"], ["m"]),
            (["--export-marks"], None),
            (["--export-marks=-x"], None),
            (["--relative-marks"], None),
            (["--export-pack-edges=e"], ["e"]),
            (["--quiet"], []),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_fast_import_outputs(args), outputs)
        for args, files in (
            (["--file", "f", "store"], ["f"]),
            (["--f=f", "store"], ["f"]),
            (["--fi", "f"], ["f"]),
            (["--f", "a", "--file=b"], ["a", "b"]),
            (["--file"], None),
            (["--file="], None),
            (["--file", "-x"], None),
            (["store"], None),
            (["erase"], None),
            (["get"], []),
            (["--fx", "store"], None),
            (["-f", "x", "store"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_credential_store_outputs(args), files)

    def test_programs_git_runs(self) -> None:
        for verb, args, runs in (
            ("grep", ["-iO"], True),
            ("grep", ["-i"], False),
            ("grep", ["--O"], False),
            ("grep", ["xO"], False),
            ("log", ["-iO"], False),
            ("zzz", ["-O"], False),
            ("aaa", ["-O"], False),
            ("log", ["xO"], False),
            ("log", ["--O"], False),
            ("push", ["--e=x"], True),
            ("apply", ["--uns"], True),
            ("apply", ["--un"], False),
        ):
            with self.subTest(verb=verb, args=args):
                self.assertIs(MODULE.git_runs_program(verb, args), runs)

    def test_operand_writers(self) -> None:
        for args, outputs in (
            (["a"], []),
            (["--in-place", "a", "--", "-b", "--"], ["a", "-b", "--"]),
            (["--in-place", "-"], ["-"]),
            (["--in-place", "-x", "y"], ["y"]),
            (["--in", "t"], ["t"]),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_trailer_outputs(args), outputs)
        self.assertEqual(MODULE.git_mailinfo_outputs(["msg", "patch"]), ["msg", "patch"])
        self.assertEqual(MODULE.git_mailinfo_outputs(["-k", "msg", "--", "-p"]), ["msg", "-p"])
        for args, outputs in (
            (["--object-dir", "d"], ["d"]),
            (["--obj=d"], ["d"]),
            (["--object-dir"], None),
            (["--object-dir="], None),
            (["--object-dir", "-x"], None),
            (["write", "--object-dir", "a", "--object-dir=b"], ["a", "b"]),
            (["write"], []),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_object_dir_outputs(args), outputs)
        for args, outputs in (
            (["-oout", "m"], ["out"]),
            (["-o"], None),
            (["-b", "-oout"], ["out"]),
            (["-x"], None),
            (["m", "-x"], []),
            (["--", "-x"], []),
            (["-", "-x"], []),
            (["-+"], None),
            (["-d3", "-ofoo"], ["foo"]),
            (["--keep-cr"], []),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_mailsplit_outputs(args), outputs)

    def test_top_relative_writers(self) -> None:
        for verb, args, outputs in (
            ("pack-objects", ["base"], ["base-pack"]),
            ("pack-objects", ["--x", "b", "--", "-c"], ["b-pack", "-c-pack"]),
            ("fast-export", ["--export-marks=m"], ["m"]),
            ("fast-export", ["--export-marks", "m"], ["m"]),
            ("fast-export", ["--export-m=m"], None),
            ("fast-export", ["--export-marks"], None),
            ("fast-export", ["--export-marks=-x"], None),
            ("fast-export", ["--x", "a"], []),
            ("read-tree", ["--i=o"], ["o"]),
            ("read-tree", ["--index-output", "o", "x"], ["o"]),
            ("read-tree", ["--", "--i=o"], ["o"]),
            ("read-tree", ["--x"], []),
            ("interpret-trailers", ["--in-place", "t"], ["t"]),
            ("commit-graph", ["--object-dir=d"], ["d"]),
        ):
            with self.subTest(verb=verb, args=args):
                self.assertEqual(MODULE.git_top_relative_outputs(verb, args), outputs)


class GitConfigAndDestinationsTest(CompilesCleanly):
    def test_index_pack(self) -> None:
        for args, outputs in (
            (["p.pack"], ["p.pack"]),
            (["-o", "i.idx", "p.pack"], ["i.idx", "p.pack"]),
            (["--progress-title", "t", "p"], ["p"]),
            (["-o"], None),
            (["-o", "-x"], None),
            (["--progress-title", "-x"], None),
            (["--stdin", "-v"], []),
            (["--keep", "p"], ["p"]),
            (["--threads=2", "p"], ["p"]),
            (["--threads", "p"], None),
            (["--bogus=1"], None),
            (["a", "b"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_index_pack_outputs(args), outputs)

    def test_inert_keys(self) -> None:
        for key, inert in (
            ("user.name", True),
            ("USER.Name", True),
            ("user", False),
            ("user.", False),
            ("advice", False),
            ("advice.", False),
            ("advice.detachedHead", True),
            ("abc.x", False),
            ("branch.main.remote", True),
            ("branch.$x.remote", False),
            ("branch..remote", False),
            ("core.editor", False),
            ("$x.name", False),
        ):
            with self.subTest(key=key):
                self.assertIs(MODULE.git_config_key_is_inert(key), inert)

    def test_config_writes(self) -> None:
        for args, outputs in (
            ([], None),
            (["user.name"], []),
            (["core.x"], []),
            (["core.x", "v"], None),
            (["user.name", "v"], []),
            (["get", "user.name"], []),
            (["get", "core.x", "y"], []),
            (["--get", "core.x", "y"], []),
            (["-l"], []),
            (["--list"], []),
            (["set", "user.name", "x"], []),
            (["set", "core.x", "y"], None),
            (["unset", "core.x"], []),
            (["--unset", "core.x"], []),
            (["remove-section", "core"], []),
            (["--rename-section", "a", "b"], None),
            (["--rename-section", "--unset", "a"], None),
            (["-e"], None),
            (["-e", "core.x"], None),
            (["-ze", "core.x"], None),
            (["edit"], None),
            (["--add", "user.name", "x"], []),
            (["--bool", "user.name", "x"], []),
            (["--bool=x", "core.x"], None),
            (["-", "v"], None),
            (["--", "user.name", "x"], []),
            (["user.name", "--", "x"], []),
            (["--type", "bool", "core.x"], []),
            (["--type=bool", "core.x"], []),
            (["--default"], None),
            (["-f", "f", "core.x", "v"], ["f"]),
            (["--file", "f", "core.x", "v"], ["f"]),
            (["--fil=f", "core.x", "v"], ["f"]),
            (["--fi", "f", "core.x", "v"], None),
            (["-ffile", "core.x", "v"], ["file"]),
            (["-fabc", "core.x", "v"], ["abc"]),
            (["-zzff", "core.x", "v"], ["f"]),
            (["-f"], None),
            (["--file"], None),
            (["-f", "f", "--get", "x"], []),
            (["-f", "f", "-e"], ["f"]),
            (["-f", "x", "-a"], None),
            (["-f", "f", "-t", "bool", "core.x", "v"], ["f"]),
            (["-tbool", "core.x"], []),
            (["-t", "bool", "core.x"], []),
            (["-~", "core.x"], None),
            (["-z", "--get", "x"], []),
            (["--global", "--get", "x"], []),
            (["--gl", "--get", "x"], []),
            (["--g", "--get", "x"], None),
            (["--sy", "--get", "x"], []),
            (["--s", "--get", "x"], None),
            (["--global", "user.name", "x"], None),
            (["--system", "user.name", "x"], None),
            (["-f", "", "core.x", "v"], None),
            (["-f", "-x", "core.x", "v"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_config_file_outputs(args), outputs)

    def test_config_push_urls(self) -> None:
        for args, outputs, urls in (
            (["remote.origin.url", "u"], [], [("remote.origin.url", "u")]),
            (["remote.origin.url", "u", "v"], [], [("remote.origin.url", "u")]),
            (["remote.origin.url"], [], []),
            (["--add", "remote.origin.url"], None, []),
            (["user.name", "x"], [], []),
        ):
            with self.subTest(args=args):
                seen: list[tuple[str, str]] = []
                self.assertEqual(MODULE.git_config_file_outputs(args, seen), outputs)
                self.assertEqual(seen, urls)

    def test_prefixes_and_dash_o(self) -> None:
        for args, prefixes in (
            (["--prefix", "p/"], ["p/"]),
            (["--pre=p/"], ["p/"]),
            (["--p", "x"], ["x"]),
            (["--prefix"], None),
            (["--", "--prefix=x"], ["x"]),
            (["-a"], []),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_checkout_index_prefixes(args), prefixes)
        patch = ("--output-directory", "--output")
        for args, long_options, abbreviated, outputs in (
            (["-o", "d"], (), "", ["d"]),
            (["-od"], (), "", ["d"]),
            (["-o"], (), "", None),
            (["-o", "-x"], (), "", None),
            (["x", "-o", "d"], (), "", ["d"]),
            (["-ko", "d"], (), "", None),
            (["--output-directory", "d"], patch, "", ["d"]),
            (["--output=d"], patch, "", ["d"]),
            (["--output-d=x"], patch, "", None),
            (["--output-"], patch, "", None),
            (["--outpu", "x"], patch, "", []),
            (["-1", "--subject-prefix", "--", "-o", "d"], patch, "", ["d"]),
            (["--o", "d"], ("--output-directory",), "--output-directory", ["d"]),
            (["--", "--outp=d"], ("--output-directory",), "--output-directory", ["d"]),
            (["--", "--outp=d"], ("--output-directory",), "", []),
        ):
            with self.subTest(args=args, abbreviated=abbreviated):
                self.assertEqual(MODULE.git_dash_o_outputs(args, long_options, abbreviated=abbreviated), outputs)

    def test_bundle(self) -> None:
        for args, outputs in (
            ([], []),
            (["verify", "x"], []),
            (["abc", "f"], []),
            (["create", "f", "HEAD"], ["f"]),
            (["create", "-q", "f"], ["f"]),
            (["create", "--version", "3", "f"], ["f"]),
            (["create", "--version=3", "f"], ["f"]),
            (["create", "--bogus", "f"], None),
            (["create"], None),
            (["create", "--version"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_bundle_outputs(args), outputs)

    def test_clone_and_init_destinations(self) -> None:
        for args, outputs in (
            (["repo"], []),
            (["repo", "dir"], ["dir"]),
            (["repo", "dir", "x"], None),
            (["-q", "repo", "dir"], ["dir"]),
            (["--", "repo", "dir"], ["dir"]),
            (["repo", "--", "-dir"], ["-dir"]),
            (["-", "dir"], ["dir"]),
            (["--depth", "1", "repo", "d"], ["d"]),
            (["--depth=1", "repo", "d"], ["d"]),
            (["--depth"], None),
            (["--depth", "-1"], None),
            (["--depth="], None),
            (["--separate-git-dir", "g", "repo", "d"], ["g", "d"]),
            (["--shallow-since", "x", "repo", "d"], ["d"]),
            (["--branch", "b", "r", "d"], ["d"]),
            (["--bare=x", "r"], None),
            (["--shared=x", "r", "d"], ["d"]),
            (["--bogus", "r"], None),
            (["-b", "main", "r", "d"], ["d"]),
            (["-bmain", "r", "d"], ["d"]),
            (["-b"], None),
            (["-b", "-x"], None),
            (["-qb", "main", "r", "d"], ["d"]),
            (["-bx", "r", "d"], ["d"]),
            (["-qbx", "r", "d"], ["d"]),
            (["-z", "r"], None),
            (["-qz"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_repository_destinations(args, MODULE.GIT_CLONE_OPTIONS, max_operands=2), outputs)
        for args, outputs in (([], []), (["d"], ["d"]), (["d", "e"], None), (["-b", "main", "d"], ["d"])):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_repository_destinations(args, MODULE.GIT_INIT_OPTIONS, max_operands=1), outputs)
        # The last of as many operands as can be, three here.
        self.assertEqual(
            MODULE.git_repository_destinations(["a", "b", "c"], MODULE.GIT_CLONE_OPTIONS, max_operands=3), ["c"]
        )

    def test_push_options(self) -> None:
        self.assertEqual(MODULE.git_negatable("--a", "--b"), {"--a", "--b", "--no-a", "--no-b"})
        long_flags = MODULE.GIT_PUSH_OPTIONS[2]
        for name in ("--verify", "--ipv4", "--ipv6", "--thin", "--no-thin"):
            with self.subTest(name=name):
                self.assertIn(name, long_flags)
        for args, read in (
            (["origin", "main"], (["origin", "main"], [])),
            (["--", "-x"], (["-x"], [])),
            (["-"], (["-"], [])),
            (["--repo", "r"], ([], [("--repo", "r")])),
            (["--repo=r"], ([], [("--repo", "r")])),
            (["--repo"], None),
            (["--no-repo"], ([], [("--repo", "")])),
            (["--no-thin"], ([], [])),
            (["--force"], ([], [])),
            (["--force=x"], None),
            (["--force-with-lease=x"], ([], [])),
            (["--bogus"], None),
            (["-o", "x"], ([], [("-o", "x")])),
            (["-ox"], ([], [("-o", "x")])),
            (["-fox"], ([], [("-o", "x")])),
            (["-fo", "x"], ([], [("-o", "x")])),
            (["-o"], None),
            (["-z"], None),
            (["-f", "origin"], (["origin"], [])),
            (["origin", "-f", "main"], (["origin", "main"], [])),
            (["-ox", "--bogus"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.git_transport_operands(args, MODULE.GIT_PUSH_OPTIONS), read)


class GitPushPlacesTest(CompilesCleanly):
    def test_url_local_paths(self) -> None:
        for url, path in (
            ("", None),
            ("x::y", None),
            ("https://github.com/o/r", ""),
            ("https://github.com", ""),
            ("https://github.com?x/y", ""),
            ("https://evil.com/r", None),
            ("https://github.com.evil/x", None),
            ("https://localhost#x/r", None),
            ("file:///a/b", "/a/b"),
            ("file://h/a", "/a"),
            ("file://x", None),
            ("file:///a%20", None),
            ("FILE://x", None),
            ("/a:b", "/a:b"),
            ("a/b:c", "a/b:c"),
            (":x", None),
            ("github.com:o/r", ""),
            ("git@github.com:o/r", ""),
            ("evil:o/r", None),
            ("~/r", None),
            ("r", "r"),
            ("../r", "../r"),
        ):
            with self.subTest(url=url):
                self.assertEqual(MODULE.git_url_local_path(url), path)
        ipv6 = ("2001:db8::1",)
        for url, path in (
            ("[2001:db8::1]:r", ""),
            ("user@[2001:db8::1]:r", ""),
            ("[2001:db8::1", ""),
            ("a]b@[2001:db8::1]:r", None),
            ("2001:db8::1:r", None),
        ):
            with self.subTest(url=url):
                self.assertEqual(MODULE.git_url_local_path(url, ipv6), path)
        self.assertIsNone(MODULE.git_url_local_path("https://localhost/r", ("localhost",)))

    def test_url_hosts(self) -> None:
        for authority, host in (
            ("[::1]", "::1"),
            ("[::1]:22", "::1"),
            ("user@Host.:22", "host"),
            ("a:b:c", "a:b:c"),
            ("a:b:c:d", "a:b:c:d"),
            ("h:22", "h"),
            ("h", "h"),
            ("%6c", None),
            ("", None),
        ):
            with self.subTest(authority=authority):
                self.assertEqual(MODULE.git_url_host(authority), host)
        self.assertIs(MODULE.git_host_is_listed("github.com", ["GitHub.com."]), True)
        self.assertIs(MODULE.git_host_is_listed("localhost", ["localhost"]), False)
        self.assertIs(MODULE.git_host_is_listed("%", ["%"]), False)

    def test_this_machine(self) -> None:
        for hostname, authority, local in (
            ("Box.local.", "localhost", True),
            ("Box.local.", "x.localhost", True),
            ("Box.local.", "m.example", False),
            ("Box.local.", "box", True),
            ("Box.local.", "box.local", True),
            ("box", "box.local", True),
            ("box", "box", True),
            ("Box.local.", "other", False),
            ("Box.local.", "127.1", True),
            ("Box.local.", "0x7f.0.0.1", True),
            ("Box.local.", "2130706433", True),
            ("Box.local.", "[::1]", True),
            ("Box.local.", "::ffff:127.0.0.1", True),
            ("Box.local.", "0.0.0.0", True),
            ("Box.local.", "8.8.8.8", False),
            ("Box.local.", "[2001:db8::1]", False),
            ("Box.local.", "%6c", True),
            ("Box.local.", "example.com", False),
        ):
            with self.subTest(hostname=hostname, authority=authority):
                with mock.patch.object(MODULE.socket, "gethostname", return_value=hostname):
                    self.assertIs(MODULE.git_host_is_this_machine(authority), local)

    def test_push_config(self) -> None:
        def answer(returncode: int, stdout: str) -> object:
            return mock.patch.object(
                MODULE.subprocess, "run",
                return_value=subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=""),
            )

        for error in (OSError("no git"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(MODULE.subprocess, "run", side_effect=error):
                    self.assertIsNone(MODULE.git_push_config(Path(".")))
        for returncode, stdout in (
            (0, ""), (2, ""), (1, "x\0"), (-1, "remote.o.url\nu\0"), (2, "remote.o.url\nu\0"), (0, "noline\0"),
        ):
            with self.subTest(returncode=returncode, stdout=stdout):
                with answer(returncode, stdout):
                    self.assertIsNone(MODULE.git_push_config(Path(".")))
        with answer(1, ""):
            self.assertEqual(MODULE.git_push_config(Path(".")), ({}, [], []))
        entries = (
            "remote.origin.url\nu", "remote.pushdefault\nd", "url.base.insteadof\np",
            "branch.main.remote\no", "zzz.a.b\nz", "url.x\nv",
        )
        with answer(0, "".join(entry + "\0" for entry in entries)):
            self.assertEqual(
                MODULE.git_push_config(Path(".")),
                ({"origin": ["u"]}, [("base", "p"), ("", "v")], ["d", "o", "z"]),
            )

    def test_legacy_remotes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            primary = Path(folder)
            (primary / ".git").mkdir()
            self.assertIs(MODULE.git_legacy_remotes(primary), False)
            (primary / ".git" / "remotes").mkdir()
            self.assertIs(MODULE.git_legacy_remotes(primary), False)
            (primary / ".git" / "branches").mkdir()
            (primary / ".git" / "branches" / "origin").write_text("u\n", encoding="utf-8")
            self.assertIs(MODULE.git_legacy_remotes(primary), True)
            (primary / ".git" / "branches" / "origin").unlink()
            (primary / ".git" / "remotes" / "origin").write_text("URL: u\n", encoding="utf-8")
            self.assertIs(MODULE.git_legacy_remotes(primary), True)
        with tempfile.TemporaryDirectory() as folder:
            primary = Path(folder)
            (primary / ".git").mkdir()
            (primary / ".git" / "remotes").write_text("", encoding="utf-8")
            self.assertIs(MODULE.git_legacy_remotes(primary), True)
        with tempfile.TemporaryDirectory() as folder:
            primary = Path(folder)
            (primary / ".git" / "branches").mkdir(parents=True)
            (primary / ".git" / "branches" / "origin").write_text("u\n", encoding="utf-8")
            self.assertIs(MODULE.git_legacy_remotes(primary), True)

    def test_remote_url_writes(self) -> None:
        none: tuple[list[str], list[str], list[str]] = ([], [], [])
        for verb, args, writes in (
            ("config", ["remote.o.url", "u"], (["u"], [], [])),
            ("config", ["branch.main.remote", "o"], ([], ["o"], [])),
            ("config", ["--bogus"], None),
            ("add", ["remote.o.url", "u"], none),
            ("fetch", ["origin"], none),
            ("fetch", ["--set-upstream", "o"], ([], ["o"], [])),
            ("fetch", ["--set", "o"], ([], ["o"], [])),
            ("fetch", ["--se", "o"], none),
            ("fetch", ["--set-upstream", "-v", "o"], None),
            ("fetch", ["--set-upstream"], none),
            ("zzz", ["add", "o", "u"], none),
            ("abc", ["add", "o", "u"], none),
            ("remote", [], none),
            ("remote", ["-v"], none),
            ("remote", ["-v", "add", "o", "u"], (["u"], [], [])),
            ("remote", ["--verbose", "-v", "add", "o", "u"], (["u"], [], [])),
            ("remote", ["-x", "add"], None),
            ("remote", ["rename", "o", "n"], ([], [], ["o"])),
            ("remote", ["rename", "--progress", "o", "n"], ([], [], ["o"])),
            ("remote", ["rename", "-x", "o"], None),
            ("remote", ["show", "o"], none),
            ("remote", ["add", "o", "u"], (["u"], [], [])),
            ("remote", ["add", "o"], none),
            ("remote", ["add", "o", "u", "x"], (["u"], [], [])),
            ("remote", ["add", "-f", "o", "u"], (["u"], [], [])),
            ("remote", ["add", "--mirror=fetch", "o", "u"], (["u"], [], [])),
            ("remote", ["add", "-t", "main", "o", "u"], (["u"], [], [])),
            ("remote", ["add", "--track=main", "o", "u"], (["u"], [], [])),
            ("remote", ["add", "-t=main", "o", "u"], None),
            ("remote", ["add", "--", "-o", "u"], (["u"], [], [])),
            ("remote", ["add", "-", "o", "u"], None),
            ("remote", ["add", "--push", "o", "u"], None),
            ("remote", ["add", "--delete", "o"], None),
            ("remote", ["set-url", "o", "u"], (["u"], [], [])),
            ("remote", ["set-url", "--push", "o", "u"], (["u"], [], [])),
            ("remote", ["set-url", "--delete", "o", "u"], none),
            ("remote", ["set-url", "-f", "o", "u"], None),
            ("remote", ["set-url", "--push=x", "o", "u"], None),
        ):
            with self.subTest(verb=verb, args=args):
                self.assertEqual(MODULE.git_remote_url_writes(verb, args), writes)


class GitCommandsAndPushesTest(CompilesCleanly):
    def test_push_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            repository = Path(folder) / "repo"
            repository.mkdir()
            git(repository, "init", "-q")
            empty = MODULE.GitPushConfig({}, [], [])
            origin = MODULE.GitPushConfig({"origin": ["."]}, [], [])
            for verb, args, config, destinations in (
                ("push", ["."], empty, []),
                ("push", ["../x"], empty, None),
                ("push", ["https://github.com/o/r"], empty, []),
                ("push", ["$x"], empty, None),
                ("push", [], empty, None),
                ("push", ["--repo", "."], empty, []),
                ("push", ["--push-option", "."], empty, None),
                ("push", ["-o", "."], empty, None),
                ("push", ["--recurse-submodules=check", "."], empty, []),
                ("push", ["--recurse-submodules=on-demand", "."], empty, None),
                ("push", ["--bogus"], empty, None),
                ("push", [], origin, []),
                ("push", ["origin"], origin, []),
                ("push", ["other"], origin, None),
                ("send-pack", ["."], empty, []),
                ("send-pack", [], empty, []),
                ("send-pack", ["-u", "."], empty, None),
                ("send-pack", ["--repo", "."], empty, None),
                ("send-pack", ["../x"], empty, None),
            ):
                with self.subTest(verb=verb, args=args):
                    with mock.patch.object(MODULE, "git_push_config", return_value=config):
                        self.assertEqual(MODULE.git_push_destinations(verb, args, repository), destinations)
            # No checkout, or no config answer.
            outside = Path(folder) / "outside"
            outside.mkdir()
            self.assertIsNone(MODULE.git_push_destinations("push", ["."], outside))
            with mock.patch.object(MODULE, "git_push_config", return_value=None):
                self.assertIsNone(MODULE.git_push_destinations("push", ["."], repository))
            # A legacy `.git/remotes` file may name the repository.
            (repository / ".git" / "remotes").mkdir()
            (repository / ".git" / "remotes" / "other").write_text("URL: .\n", encoding="utf-8")
            for args in ([], ["other"]):
                with self.subTest(legacy=args):
                    with mock.patch.object(MODULE, "git_push_config", return_value=empty):
                        self.assertIsNone(MODULE.git_push_destinations("push", args, repository))

    def test_assignments_before_git(self) -> None:
        for prefix, inert in (
            (["ls", "GIT_DIR=x"], False),
            (["X=1", "GIT_DIR=x"], False),
            (["GIT_AUTHOR_NAME=a", "GIT_DIR=x"], False),
            (["EDITOR=true", "GIT_DIR=x"], False),
            (["EDITOR=true"], True),
            (["EDITOR=vim"], False),
            (["HOME=/x"], False),
            (["GIT_AUTHOR_NAME=a"], True),
            (["X=1"], True),
            (["ls"], True),
        ):
            with self.subTest(prefix=prefix):
                self.assertIs(MODULE.git_prefix_is_inert(prefix), inert)

    def test_runner_programs(self) -> None:
        for words, programs in (
            (["git", "bisect", "run", "make", "test"], ["make test"]),
            (["git", "bisect", "run", "make"], ["make"]),
            (["git", "bisect", "start"], []),
            (["git", "bisect", "run"], None),
            (["git", "bisect"], []),
            (["git", "bisect", "reset", "x"], []),
            (["git", "am", "run", "x"], []),
            (["git", "zzz", "-x", "c"], []),
            (["git", "rebase", "-x", "c"], ["c"]),
            (["git", "rebase", "-xc"], ["c"]),
            (["git", "rebase", "-qxc"], ["c"]),
            (["git", "rebase", "-qx", "c", "-x", "d"], ["c", "d"]),
            (["git", "rebase", "-xc", "-x", "d"], ["c", "d"]),
            (["git", "rebase", "--exec", "c"], ["c"]),
            (["git", "rebase", "--e=c", "--exec", "d"], ["c", "d"]),
            (["git", "rebase", "--exec"], None),
            (["git", "rebase", "--e"], None),
            (["git", "rebase", "-x"], None),
            (["git", "rebase", "main"], []),
            (["git", "rebase", "--", "-x", "c"], ["c"]),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.git_runner_programs(words, 1), programs)

    def test_git_command(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            for words, cwd, found in (
                (["git"], base, (1, base)),
                (["git", "log"], base, (1, base)),
                (["git", "log", "-x"], base, (1, base)),
                (["git", "-p", "log"], base, (2, base)),
                (["git", "-p", "-p", "-C", "d", "log"], base, (5, (base / "d").resolve())),
                (["git", "-C", "d", "log"], base, (3, (base / "d").resolve())),
                (["git", "-C", "d", "log"], None, (3, None)),
                (["git", "-C", "", "log"], base, (3, base.resolve())),
                (["git", "-C", "$x", "log"], base, (None, None)),
                (["git", "-C"], base, (None, None)),
                (["git", "--git-dir"], base, (None, None)),
                (["git", "--git-dir", "x", "log"], base, (3, base)),
                (["git", "--git-dir=x", "log"], base, (2, base)),
                (["git", "-c=x", "log"], base, (None, None)),
                (["git", "--exec-path=x", "log"], base, (2, base)),
                (["git", "--exec-path", "log"], base, (2, base)),
                (["git", "-x", "log"], base, (None, None)),
            ):
                with self.subTest(words=words, cwd=cwd):
                    self.assertEqual(MODULE.git_command(words, cwd), found)

    def test_shell_paths(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            self.assertEqual(MODULE.resolve_shell_path("+x", base), (base / "+x").resolve())
            self.assertIsNone(MODULE.resolve_shell_path("-", base))
            self.assertIsNone(MODULE.resolve_shell_path("", base))
            self.assertEqual(MODULE.resolve_shell_path("", base, empty_is_current=True), base.resolve())
            quoted = MODULE.ShellWord("~/a", (True, False, False))
            self.assertEqual(MODULE.resolve_shell_path(quoted, base), (base / "~/a").resolve())
            bare = MODULE.ShellWord("~/a", (False, False, False))
            self.assertEqual(MODULE.resolve_shell_path(bare, base), (Path.home() / "a").resolve())
            self.assertIsNone(MODULE.resolve_shell_path("a~b", base))

    def test_branch_and_remote_reads(self) -> None:
        for args, read_only in (
            ([], True),
            (["--show-current"], True),
            (["--abc"], False),
            (["+x"], False),
            (["x"], False),
            (["-a"], True),
            (["--list", "b"], True),
            (["--contains=x", "b"], True),
            # A word the shell built, not one interned like a literal.
            (["".join(["--", "contains"]), "x", "b"], True),
        ):
            with self.subTest(branch=args):
                self.assertIs(MODULE.branch_is_read_only(args), read_only)
        for args, read_only in (
            ([], True),
            (["-v"], True),
            (["-v", "--verbose"], True),
            (["-v", "get-url", "o"], True),
            (["get-url"], False),
            (["show", "o"], True),
            (["-v", "show", "-n", "o"], True),
            (["add", "o", "u"], False),
        ):
            with self.subTest(remote=args):
                self.assertIs(MODULE.remote_is_read_only(args), read_only)


class MutationPathOperandsTest(CompilesCleanly):
    """`metadata_mutation_paths` past its value options, and
    `mutation_path_operands`: each command's operands, its git branch, and
    its signature's defaults (with `mutation_directories`')."""

    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def relative(self, paths: list[Path] | None) -> list[str] | None:
        if paths is None:
            return None
        return [path.relative_to(self.root).as_posix() for path in paths]

    def repository(self, name: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        git(folder, "init", "-q")
        git(folder, "config", "user.email", "guard@example.invalid")
        git(folder, "config", "user.name", "Guard Test")
        git(folder, "config", "commit.gpgsign", "false")
        (folder / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(folder, "add", "tracked.txt")
        git(folder, "commit", "-qm", "base")
        git(folder, "branch", "-M", "main")
        git(folder, "remote", "add", "origin", "https://github.com/o/r")
        return folder

    def test_metadata_operands(self) -> None:
        for line, expected in (
            # A value option's value: the next word, or attached.
            ("chmod --reference r f", ["f"]),
            ("chmod --reference=r f", ["f"]),
            ("chown --from a u f", ["f"]),
            ("chown --from=a u f", ["f"]),
            # A value option with no next word, at each place.
            ("chmod --reference", None),
            ("chmod -R --reference", None),
            ("chmod --reference r", []),
            ("chmod -R --reference r", []),
            ("chown --from", None),
            ("chown -R -R --from", None),
            ("chown -R -R --from a u f", ["f"]),
            # Long and short flags, before and after `--`.
            ("chown --quiet u f", ["f"]),
            ("chown --quiet --verbose u f", ["f"]),
            ("chmod u+x --quiet", ["--quiet"]),
            ("chown u --x f", None),
            ("chown -- u --x", ["--x"]),
            ("chown -- u -R", ["-R"]),
            ("chown -R u f", ["f"]),
            ("chown -Rv u f", ["f"]),
            ("chown u - f", None),
            ("chown -zR u f", None),
            ("chown -Rz u f", None),
        ):
            with self.subTest(line=line):
                name, *args = line.split()
                self.assertEqual(
                    self.relative(MODULE.metadata_mutation_paths(name, args, self.root)),
                    expected,
                )

    def test_command_operands(self) -> None:
        for line, expected in (
            # A path-qualified reviewed command may be a shim.
            ("/bin/cat f", None),
            ("x/cat f", None),
            ("x/pnpm f", None),
            ("cat f", []),
            ("x/touch f", ["f"]),
            ("/bin/touch f", ["f"]),
            ("python3 -c x", None),
            ("node x.js", None),
            ("touch git", ["git"]),
            ("printf -v x y", None),
            ("printf x", []),
            ("cd x", []),
            ("pushd x", []),
            ("aa f", None),
            ("sed -i s/a/b/ f", ["f"]),
            ("adb push a /sdcard/x", []),
            ("find f -delete", ["f"]),
            ("truncate -s 0 f", ["f"]),
            ("tee f", ["f"]),
            ("dd of=f", ["f"]),
            ("chmod u+x f", ["f"]),
            # install's long options, and its directory mode, are its own.
            ("ln --bogus a b", ["b", "a"]),
            ("cp --bogus a b", ["b"]),
            ("install --bogus a b", None),
            ("ln -d a b", ["b", "a"]),
            ("cp -d a b", ["b"]),
            ("install -d a b", ["a", "b"]),
            ("cp a b c", ["c"]),
            ("cp a b", ["b"]),
            ("cp a", []),
            ("cp -S", None),
            ("cp a $X", None),
            ("ln a $X", None),
            ("ln -s a b", ["b", "b/a", "a"]),
            # Only mv takes a target folder.
            ("mv -t d a", ["a", "d"]),
            ("touch -t 202001010000 f", ["f"]),
            ("mkdir -t d a", ["d", "a"]),
            ("mv -S", None),
            ("pnpm exec touch f", ["f"]),
            ("make f", []),
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    self.relative(MODULE.mutation_path_operands(line.split(), self.root)),
                    expected,
                )

    def test_git_operands(self) -> None:
        main = self.repository("main")
        git(main, "worktree", "add", "-qb", "side", str(self.root / "linked"))
        legacy = self.repository("legacy")
        (legacy / ".git" / "remotes").mkdir()
        (legacy / ".git" / "remotes" / "x").write_text(
            "URL: https://github.com/o/r\n", encoding="utf-8"
        )
        for where, line, expected in (
            ("main", "git", None),
            ("main", "git -C .", None),
            ("main", "git --bogus status", None),
            ("main", "git -C $X status", None),
            ("main", "git frobnicate", None),
            ("main", "git status", []),
            ("main", "git grep -Oless x", None),
            ("main", "git -C . grep -Oless x", None),
            ("main", "git worktree add ../w2", ["w2"]),
            ("main", "git write-tree", []),
            # Verbs that sort either side of `worktree` and `checkout-index`.
            ("main", "git write-tree add x", []),
            ("main", "git archive -o a.tar HEAD", ["main/a.tar"]),
            ("main", "git checkout-index --prefix=out/ -a", ["main/out"]),
            ("main", "git -C . checkout-index --prefix=out/ -a", ["main/out"]),
            ("main", "git push origin", []),
            ("main", "git -C . push ../x", None),
            ("main", "git remote rename origin o2", []),
            # Legacy remotes refuse a rename, not every remote write.
            ("legacy", "git remote add o https://github.com/o/r", []),
            ("legacy", "git remote rename origin o2", None),
            # A path is read from the top: the linked worktree's own `.git`
            # is not the main checkout's.
            ("linked", "git remote add o .git", None),
            ("main", "git remote add o .git", []),
            ("linked", "git config branch.main.remote ./.git", None),
            ("main", "git config branch.main.remote ./.git", []),
            ("linked", "git config branch.main.remote origin", []),
            ("linked", "git config branch.main.remote o2", []),
            ("linked", "git fetch --set-upstream ./.git", None),
            ("linked", "git fetch --set-upstream origin", []),
            ("linked", "git fetch --set-upstream o2", None),
            ("main", "git difftool", None),
            ("main", "git submodule foreach true", None),
            ("main", "git -C . submodule foreach true", None),
            ("main", "git submodule status", []),
            ("main", "git tag foreach", []),
            ("main", "git add foreach", []),
            ("main", "git fast-export --outp", None),
            ("main", "git fast-export --output=$X --export-marks=m", None),
            ("main", "git fast-export --export-marks=$X", None),
            ("main", "git fast-export --export-marks=m", ["main/m"]),
            ("main", "git -C . fast-export --export-marks=m", ["main/m"]),
            ("linked", "git fast-export --export-marks=m", ["linked/m"]),
            ("main", "git log --output=o", ["main/o"]),
            ("main", "git -C . format-patch -o p", ["main/p"]),
        ):
            with self.subTest(where=where, line=line):
                self.assertEqual(
                    self.relative(
                        MODULE.mutation_path_operands(line.split(), self.root / where)
                    ),
                    expected,
                )

    def test_signature_defaults(self) -> None:
        # Everything after `cwd` is keyword-only.
        with self.assertRaises(TypeError):
            MODULE.mutation_path_operands(["touch", "f"], self.root, False)
        with self.assertRaises(TypeError):
            MODULE.mutation_directories("touch f", self.root, 0)
        # A package script of `bun run` is read unless lookups changed.
        (self.root / "package.json").write_text(
            '{"scripts": {"build": "true"}}', encoding="utf-8"
        )
        self.assertEqual(MODULE.mutation_path_operands(["bun", "run", "build"], self.root), [])
        # Each runner reads its program a line deeper; the ninth is refused.
        for runners, expected, directories in (
            (8, ["f"], [".", "f"]),
            (9, None, None),
        ):
            words = ["pnpm", "exec"] * runners + ["touch", "f"]
            with self.subTest(runners=runners):
                self.assertEqual(
                    self.relative(MODULE.mutation_path_operands(words, self.root)), expected
                )
                self.assertEqual(
                    self.relative(MODULE.mutation_directories(" ".join(words), self.root)),
                    directories,
                )


class ReadersAndSedTest(CompilesCleanly):
    def test_remote_show_and_options(self) -> None:
        for args, read_only in (
            (["show"], False),
            (["show", "-v"], False),
            (["show", "-a"], False),
            (["show", "-n", "o"], True),
            (["zzz", "x"], False),
            (["get-url", "--all", "o"], True),
            (["get-url", "-x"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.remote_is_read_only(args), read_only)
        for args, allow, safe in (
            ([], False, True),
            (["-l"], False, True),
            (["-l", "-z"], False, False),
            (["--sort"], False, False),
            (["--sort", "x"], False, True),
            (["--sort", "x", "-z"], False, False),
            (["--sort", "-l", "-z"], False, False),
            (["--sort=x"], False, True),
            (["--sort=x", "-z"], False, False),
            (["-z"], True, False),
            (["b"], False, False),
            (["b"], True, True),
            (["-l", "b"], True, True),
        ):
            with self.subTest(args=args, allow=allow):
                self.assertIs(MODULE.option_list_is_safe(args, {"-l"}, {"--sort"}, allow), safe)

    def test_date(self) -> None:
        for args, read_only in (
            (["+%s"], True),
            (["-u"], True),
            (["-I"], True),
            (["--iso-8601"], True),
            (["--iso-8601=date"], True),
            (["-Ihours"], True),
            (["--rfc-3339=date"], True),
            (["--date=x"], True),
            (["+%s", "-x"], False),
            (["-u", "-x"], False),
            (["-I", "-x"], False),
            (["--iso-8601=date", "-x"], False),
            (["-Ihours", "-x"], False),
            (["--date=x", "-x"], False),
            (["202601011200"], False),
            (["-s", "x"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.date_is_read_only(args), read_only)

    def test_sed_options(self) -> None:
        for args, read_only in (
            (["p"], True),
            ([], False),
            (["-n", "p", "f"], True),
            (["-e", "p"], True),
            (["-ep"], True),
            (["-nep"], True),
            (["-ne", "p"], True),
            (["-e"], False),
            (["--expression=p"], True),
            (["--expression", "p"], True),
            (["--e=p"], True),
            (["--expression"], False),
            (["-i", "p"], False),
            (["--in-place", "p"], False),
            (["--i", "p"], False),
            (["--s", "p"], True),
            (["--line-length=5", "p"], True),
            (["--line-length", "5", "p"], True),
            (["-l", "5", "p"], True),
            (["-l", "w", "p"], True),
            (["-l"], False),
            (["--bogus", "p"], False),
            (["--=x", "p"], False),
            (["-f", "x"], False),
            (["--file=x"], False),
            (["-z", "p"], True),
            (["-x", "p"], False),
            (["--", "p"], True),
            (["-", "p"], False),
            (["--", "-n"], False),
            (["w out"], False),
            (["s/a/b/w x"], False),
            # GNU ends a pattern at its first `/`, BSD reads `[/]` whole:
            # one reading or the other fails each.
            (["s/[/]/"], False),
            (["s/[/]/x/"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.sed_is_read_only(args), read_only)

    def test_sed_delimited(self) -> None:
        for script, start, delimiter, brackets, end in (
            ("a/", 0, "/", False, 2),
            ("a\\//", 0, "/", False, 4),
            ("a\\", 0, "/", False, None),
            ("a\nb/", 0, "/", False, None),
            ("a\nb\t", 0, "\t", False, None),
            ("a\nb\n", 0, "\n", False, 2),
            ("a\tb/", 0, "/", False, 4),
            ("[/]/", 0, "/", True, 4),
            ("[/]/", 0, "/", False, 2),
            ("[^]/]/", 0, "/", True, 6),
            ("[]/]/", 0, "/", True, 5),
            ("[/", 0, "/", True, None),
            ("xx[/]/", 0, "/", True, 6),
            ("aλ", 0, "λ", False, 2),
            ("λaλ", 1, "λ", False, 3),
        ):
            with self.subTest(script=script, delimiter=delimiter, brackets=brackets):
                self.assertEqual(MODULE.sed_delimited(script, start, delimiter, brackets), end)
        for script, start, end in (("a\\\nb\nc", 0, 4), ("abc", 0, 3), ("a\\", 0, 3), ("ab\n", 1, 2)):
            with self.subTest(script=script):
                self.assertEqual(MODULE.sed_line_end(script, start), end)


class FileCommandMutationPathsTest(CompilesCleanly):
    """truncate, tee, dd, git worktree, git checkout-index, chmod, chown and
    chgrp: the paths each one writes, read off its words."""

    @staticmethod
    def relative(paths: list[Path] | None, base: Path) -> list[str] | None:
        if paths is None:
            return None
        return [os.path.relpath(path, base) for path in paths]

    def test_kill_operands(self) -> None:
        for line, writes_nothing in (
            ("1", True),
            ("12 34 %1 %12 % %% %+ %-", True),
            ("-9 12", True),
            ("-TERM 12", True),
            ("-s TERM 12", True),
            ("-n 9 12", True),
            ("-1 12", True),
            ("-9 -- 12", True),
            ("", False),
            ("-9", False),
            ("-s TERM", False),
            ("0", False),
            ("12 0", False),
            ("-- -12", False),
            ("-9 -1", False),
            ("12 -1", False),
            ("-x TERM 12", False),
            ("-l", False),
            ("12 name", False),
            ("%name", False),
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    MODULE.kill_mutation_paths(line.split(), Path("/")), [] if writes_nothing else None
                )

    def test_truncate_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            for args, expected in (
                (["a"], ["a"]),
                # `--` ends options, once.
                (["--", "-x"], ["-x"]),
                (["--", "--", "a"], ["--", "a"]),
                # A value option takes the next word, or fails closed last.
                (["-r"], None),
                (["a", "-r"], None),
                (["a", "b", "-s"], None),
                (["-s"], None),
                (["--reference"], None),
                (["--size"], None),
                (["-r", "x", "a"], ["a"]),
                (["-s", "1", "a"], ["a"]),
                (["--size", "1", "a"], ["a"]),
                (["--reference", "r", "a"], ["a"]),
                (["-r", "-s", "a"], ["a"]),
                (["-s", "1"], []),
                (["a", "-s", "1", "b"], ["a", "b"]),
                # Attached values.
                (["-s1", "a"], ["a"]),
                (["-rx", "a"], ["a"]),
                (["--reference=r", "a"], ["a"]),
                (["--size=1", "a"], ["a"]),
                # Flags.
                (["-c", "a"], ["a"]),
                (["-oc", "a"], ["a"]),
                (["--no-create", "a"], ["a"]),
                (["a", "-c"], ["a"]),
                # Anything else that looks like an option.
                (["-x", "a"], None),
                (["-", "a"], None),
            ):
                with self.subTest(args=args):
                    self.assertEqual(
                        self.relative(MODULE.truncate_mutation_paths(args, cwd), cwd),
                        expected,
                    )

    def test_tee_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            for args, expected in (
                (["a"], ["a"]),
                (["--", "-a"], ["-a"]),
                (["--", "--", "a"], ["--", "a"]),
                (["-a", "f"], ["f"]),
                (["--append", "f"], ["f"]),
                (["--output-error", "f"], ["f"]),
                (["--output-error=warn", "f"], ["f"]),
                (["-aip", "f"], ["f"]),
                (["f", "-a", "g"], ["f", "g"]),
                (["-x", "f"], None),
                (["-", "f"], None),
                ([os.devnull], []),
                (["--", os.devnull], []),
                ([os.devnull, "f"], ["f"]),
                # Built at run time: equal to os.devnull, not the same object.
                (["".join(os.devnull), "f"], ["f"]),
            ):
                with self.subTest(args=args):
                    self.assertEqual(
                        self.relative(MODULE.tee_mutation_paths(args, cwd), cwd),
                        expected,
                    )

    def test_dd_output(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            for args, expected in (
                (["of=x"], ["x"]),
                (["--help", "of=x"], ["x"]),
                (["--version", "of=y"], ["y"]),
                (["of=a=b"], ["a=b"]),
                (["count=1"], []),
                (["if=a", "bs=1", "of=x"], ["x"]),
                # Operands that sort after `of` are not `of`.
                (["oflag=sync", "of=x"], ["x"]),
                (["seek=1", "status=none", "of=x"], ["x"]),
                (["foo=1"], None),
                (["x"], None),
            ):
                with self.subTest(args=args):
                    self.assertEqual(
                        self.relative(MODULE.dd_mutation_paths(args, cwd), cwd),
                        expected,
                    )

    def test_git_worktree_paths(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            for words, command_index, expected in (
                (["git", "worktree"], 1, []),
                (["git", "worktree", "add", "p"], 1, ["p"]),
                (["worktree", "add", "p"], 0, ["p"]),
                (["x", "y", "worktree", "add", "p"], 2, ["p"]),
                (["worktree", "add", "p", "HEAD"], 0, ["p"]),
                (["worktree", "add", "-b"], 0, None),
                (["worktree", "add", "-b", "n", "p"], 0, ["p"]),
                (["worktree", "move", "a"], 0, ["a"]),
                (["worktree", "move", "a", "b", "c"], 0, ["a", "b"]),
                (["worktree", "lock", "a", "b"], 0, ["a"]),
                (["worktree", "remove", "a", "b"], 0, ["a"]),
                (["worktree", "remove"], 0, []),
                (["worktree", "unlock", "a", "b"], 0, ["a"]),
                (["worktree", "repair", "a", "b", "c"], 0, ["a", "b", "c"]),
                # Other actions, sorting below and above each known one.
                (["worktree", "Abc", "p"], 0, []),
                (["worktree", "abc", "p"], 0, []),
                (["worktree", "list", "a"], 0, []),
                (["worktree", "prune", "a"], 0, []),
                (["worktree", "rm", "a"], 0, []),
                (["worktree", "s", "a"], 0, []),
                (["worktree", "zap", "a"], 0, []),
            ):
                with self.subTest(words=words):
                    self.assertEqual(
                        self.relative(
                            MODULE.git_worktree_mutation_paths(words, command_index, cwd),
                            cwd,
                        ),
                        expected,
                    )

    def test_git_checkout_index_folders(self) -> None:
        home = Path("~").expanduser().resolve()
        with tempfile.TemporaryDirectory() as folder:
            top = Path(folder).resolve()
            # Outside any checkout.
            self.assertIsNone(MODULE.git_checkout_index_paths(["--prefix=out/"], top))
            self.assertEqual(MODULE.git_checkout_index_paths([], top), [])
            git(top, "init", "-q")
            (top / "sub").mkdir()
            tilde = "--prefix=~/"
            for args, expected in (
                ([], []),
                (["-a"], []),
                (["--prefix"], None),
                (["--prefix=$x/"], None),
                (["--prefix=out/"], [top / "out"]),
                (["--prefix=out"], [top]),
                (["--prefix="], [top]),
                (["--prefix", "a/", "--prefix=b/x"], [top / "a", top / "b"]),
                (["--prefix=../x/"], [top.parent / "x"]),
                ([tilde], [home]),
                ([MODULE.ShellWord(tilde, (False,) * len(tilde))], [home]),
                # A quoted tilde is a folder named `~`.
                ([MODULE.ShellWord(tilde, (False,) * 9 + (True, False))], [top / "~"]),
                ([MODULE.ShellWord("--prefix=", (False,) * 9)], [top]),
            ):
                for cwd in (top, top / "sub"):
                    with self.subTest(args=args, cwd=cwd):
                        self.assertEqual(MODULE.git_checkout_index_paths(args, cwd), expected)
            # A linked worktree's top, not the main checkout's.
            git(
                top, "-c", "user.name=Guard Test", "-c", "user.email=guard@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "base",
            )
            linked = top / "linked"
            git(top, "worktree", "add", "-q", "--detach", str(linked))
            self.assertEqual(
                MODULE.git_checkout_index_paths(["--prefix=out/"], linked), [linked / "out"]
            )

    def test_metadata_files(self) -> None:
        # Built at run time: equal to the option, but not the same object.
        reference = "".join(["--ref", "erence"])
        owner_from = "".join(["--fr", "om"])
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            for name, args, expected in (
                ("chown", ["u", "f"], ["f"]),
                ("chgrp", ["g", "f", "h"], ["f", "h"]),
                # Only chown takes --from, which names no file.
                ("chown", ["--from=a:b", "u", "f"], ["f"]),
                ("chown", ["--from", "a:b", "u", "f"], ["f"]),
                ("chown", [owner_from, "a:b", "u", "f"], ["f"]),
                ("chown", ["--from"], None),
                ("chgrp", ["--from", "x", "g", "f"], None),
                ("chgrp", ["--from=x", "g", "f"], None),
                ("chmod", ["--from", "x", "755", "f"], None),
                # A reference file replaces the mode or owner.
                ("chmod", ["--reference=r", "f"], ["f"]),
                ("chmod", ["--reference", "r", "f"], ["f"]),
                ("chmod", [reference, "r", "f"], ["f"]),
                ("chmod", ["--reference"], None),
                ("chown", ["--reference=r", "f"], ["f"]),
                ("chgrp", ["--reference=r", "f"], ["f"]),
                ("chown", ["--from=u", "--reference=r", "f"], ["f"]),
                ("chown", ["--reference=r", "--from=u", "f"], ["f"]),
                # Flags.
                ("chown", ["-R", "u", "f"], ["f"]),
                ("chown", ["--verbose", "u", "f"], ["f"]),
                ("chmod", ["-w", "f"], ["f"]),
                ("chmod", ["755", "-R", "f"], ["f"]),
                ("chown", ["--bogus", "u", "f"], None),
                ("chown", ["-", "f"], None),
                ("chown", ["-Z", "f"], None),
                ("chown", ["-Rv", "u", "f"], ["f"]),
                ("chown", ["-zR", "u", "f"], None),
                ("chown", ["-Rz", "u", "f"], None),
                ("chown", ["--quiet", "--verbose", "u", "f"], ["f"]),
                ("chmod", ["u+x", "--quiet"], ["--quiet"]),
                ("chown", ["--", "u", "--x"], ["--x"]),
                # A value option last has no value, or takes the last word.
                ("chown", ["-R", "-R", "--from"], None),
                ("chmod", ["-R", "--reference", "r"], []),
                # A symbolic chmod mode ends the options; for chown and chgrp
                # it is an owner or group like any other.
                ("chmod", ["u+x", "f"], ["f"]),
                ("chmod", ["-R", "u+x", "f"], ["f"]),
                ("chmod", ["u+x", "-R", "f"], ["-R", "f"]),
                ("chown", ["u+x", "-R", "f"], ["f"]),
                ("chgrp", ["a=r", "-R", "f"], ["f"]),
                # `--` ends the options.
                ("chmod", ["--", "-w", "f"], ["f"]),
                ("chmod", ["--", "u+x", "f"], ["f"]),
                ("chmod", ["755", "--", "f"], ["f"]),
                ("chown", ["--", "-u", "f"], ["f"]),
                ("chown", ["u", "--", "f"], ["f"]),
            ):
                with self.subTest(name=name, args=args):
                    self.assertEqual(
                        self.relative(MODULE.metadata_mutation_paths(name, args, cwd), cwd),
                        expected,
                    )


class SedProgramAndAdbTest(CompilesCleanly):
    def test_sed_text_and_labels(self) -> None:
        for script, start, end in (
            ("a\\x\n", 0, 3),
            ("a\nb", 0, 1),
            ("a\tb\n", 0, 3),
            ("ab\\", 0, 4),
        ):
            with self.subTest(script=script):
                self.assertEqual(MODULE.sed_line_end(script, start), end)
        for script, end in (("lab;p", 3), ("lab}", 3), ("lab\n", 3), ("lab", 3)):
            with self.subTest(label=script):
                self.assertEqual(MODULE.sed_label_end(script, 0), end)

    def test_sed_programs(self) -> None:
        for script, brackets, read_only in (
            ("p", False, True),
            ("", False, True),
            ("  ;{}!p", False, True),
            ("#c\np", False, True),
            ('"', False, False),
            ("k", False, False),
            ("1p", False, True),
            ("$p", False, True),
            ("1,3p", False, True),
            ("1~2p", False, True),
            ("/a/p", False, True),
            ("/a/Ip", False, True),
            ("/a/IMp", False, True),
            ("\\%a%p", False, True),
            ("\\", False, False),
            ("/a", False, False),
            ("/a/w x", False, False),
            ("w x", False, False),
            ("W x", False, False),
            ("e", False, False),
            ("q5", False, True),
            ("q 5;p", False, True),
            ("l 70", False, True),
            ("z", False, True),
            ("a text\np", False, True),
            ("i\\\ntext", False, True),
            ("c x", False, True),
            ("r file", False, True),
            ("R file", False, True),
            (":lab;p", False, True),
            ("b lab", False, True),
            ("t;p", False, True),
            ("v", False, True),
            ("s/a/b/", False, True),
            ("s/a/b/g", False, True),
            ("s/a/b/3p", False, True),
            ("s/a/b/w x", False, False),
            ("s/a/b/e", False, False),
            ("s/a/b/;b end", False, True),
            ("s", False, False),
            ("s\na\nb\n", False, False),
            ("s\\a\\b\\", False, False),
            ("s/a/b", False, False),
            ("s/a", False, False),
            ("sλaλbλ", False, True),
            ("y/ab/xy/", False, True),
            ("y/ab/xy/g", False, True),
            ("y/[/]/x/", True, False),
            ("s/[/]/x/", True, True),
            ("s/[/]/x/", False, False),
            # The replacement is read without brackets in either reading.
            ("s/a/[/]/", True, False),
            # A text argument may end past the script; the scan goes on
            # after a comment, a text command and a label.
            ("a\\", False, True),
            ("#c\nw x", False, False),
            ("a x\nw y", False, False),
            ("b lab;w x", False, False),
        ):
            with self.subTest(script=script, brackets=brackets):
                self.assertIs(MODULE.sed_program_is_read_only(script, brackets), read_only)

    def test_adb(self) -> None:
        for subcommands in ("devices", "connect", "shell"):
            with self.subTest(subcommand=subcommands):
                self.assertIn(subcommands, MODULE.ADB_DEVICE_SUBCOMMANDS)
        for args, index in (
            ([], None),
            (["devices"], 0),
            (["-d", "devices"], 1),
            (["-s", "X", "devices"], 2),
            (["-d", "-e", "-s", "X", "shell"], 4),
            (["-s"], None),
            (["-d"], None),
            (["-x", "devices"], None),
            (["--version"], 0),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.adb_subcommand(args), index)
        for args, read_only in (
            ([], True),
            (["-d"], True),
            (["-c"], False),
            (["-dc"], False),
            (["-b", "main"], True),
            (["-bmain"], True),
            (["-b"], False),
            (["-db", "main", "-c"], False),
            (["-dbmain", "-c"], False),
            # A one-letter value attached, at each place in the cluster.
            (["-bx", "-c"], False),
            (["-dbx", "-c"], False),
            (["-v", "brief", "-d"], True),
            (["--last"], True),
            (["--bogus"], False),
            (["*:S"], True),
            (["-", "-c"], False),
        ):
            with self.subTest(logcat=args):
                self.assertIs(MODULE.logcat_is_read_only(args), read_only)
        for args, read_only in (
            ([], True),
            (["-l"], True),
            (["-a"], False),
            (["-l", "x"], False),
            (["battery"], True),
            (["battery", "set"], False),
            (["battery", "com.x.y"], True),
            (["battery", "-a"], True),
        ):
            with self.subTest(dumpsys=args):
                self.assertIs(bool(MODULE.dumpsys_is_read_only(args)), read_only)
        for line, read_only in (("getprop", True), ("getprop a b", True), ("getprop a b c", False)):
            with self.subTest(line=line):
                self.assertIs(MODULE.device_command_is_read_only(line), read_only)


class MiseProgramsAndShellProgramTextTest(CompilesCleanly):
    """`runner_program`'s npx tail and mise branch, `runner_program_targets`,
    `shell_reads_program_text`, `nested_shell_program`, and the start of
    `has_inline_interpreter_program`'s python branch."""

    def test_npx_options_end(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw).resolve()
            for name, args, expected in (
                ("npx", ["--bogus", "x"], None),
                ("npx", [], False),
                ("npx", ["-y"], False),
                # `-p` with no value moves past the end.
                ("npx", ["-p"], False),
                ("npm", ["exec", "-p"], False),
                ("npx", ["--", "x"], 1),
                ("npx", ["-y", "x"], 1),
            ):
                with self.subTest(name=name, args=args):
                    found = MODULE.runner_program(name, args, cwd)
                    if isinstance(expected, int) and not isinstance(expected, bool):
                        self.assertEqual(found.index, expected)
                    else:
                        self.assertIs(found, expected)
            bins = tuple(place / "node_modules" / ".bin" for place in (cwd, *cwd.parents))
            for args, expected in (
                (["x"], MODULE.RunnerProgram(0, cwd, bins, fetched=True)),
                (["-p", "pkg", "x"], MODULE.RunnerProgram(2, cwd, (), fetched=True, packaged=True)),
                (["--ws", "x"], MODULE.RunnerProgram(1, cwd, (), fetched=True)),
            ):
                with self.subTest(args=args):
                    self.assertEqual(MODULE.runner_program("npx", args, cwd), expected)

    def test_mise_program(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw).resolve()
            (cwd / "sub").mkdir()
            (cwd / "other").mkdir()
            sub, other = cwd / "sub", cwd / "other"
            for name, args, expected in (
                # Names no branch reads, below and above `mise`.
                ("bun", ["exec", "--", "x"], False),
                ("zzz", ["exec", "--", "x"], False),
                ("mise", [], False),
                ("mise", ["-q"], False),
                ("mise", ["-j"], False),
                ("mise", ["", "exec", "--", "x"], False),
                ("mise", ["run", "--", "x"], False),
                ("mise", ["exec", "--", "x"], (2, cwd)),
                ("mise", ["x", "--", "x"], (2, cwd)),
                ("mise", ["exec", "--", "x", "y"], (2, cwd)),
                ("mise", ["-q", "exec", "--", "x"], (3, cwd)),
                ("mise", ["-j", "2", "exec", "--", "x"], (4, cwd)),
                ("mise", ["-j=2", "exec", "--", "x"], (3, cwd)),
                ("mise", ["-C", "sub", "exec", "--", "x"], (4, sub)),
                ("mise", ["-C=sub", "exec", "--", "x"], (3, sub)),
                ("mise", ["--cd", "sub", "exec", "--", "x"], (4, sub)),
                ("mise", ["-q", "-C", "sub", "exec", "--", "x"], (5, sub)),
                ("mise", ["-C", "sub", "-C", "../other", "exec", "--", "x"], (6, other)),
                ("mise", ["-C", "", "exec", "--", "x"], None),
                ("mise", ["-C", "-", "exec", "--", "x"], None),
                ("mise", ["-C"], None),
                ("mise", ["--bogus", "exec", "--", "x"], None),
                ("mise", ["-", "exec", "--", "x"], None),
                # `-j` takes `exec`, so `--` is read as an option.
                ("mise", ["-j", "exec", "--", "x"], None),
                # `exec`'s own options, before `--`.
                ("mise", ["exec"], False),
                ("mise", ["exec", "--"], False),
                ("mise", ["exec", "-q", "--"], False),
                ("mise", ["exec", "-q"], False),
                ("mise", ["exec", "-q", "--", "x", "y"], (3, cwd)),
                ("mise", ["exec", "-q", "-v", "--", "x", "y", "z"], (4, cwd)),
                ("mise", ["-q", "exec", "-q", "--", "x", "y", "z"], (4, cwd)),
                ("mise", ["exec", "-vv", "--", "x"], (3, cwd)),
                ("mise", ["exec", "--quiet", "-vvv", "--", "x", "y"], (4, cwd)),
                ("mise", ["exec", "-c", "cmd", "--", "x"], (4, cwd)),
                ("mise", ["exec", "-j", "2", "--", "x"], (4, cwd)),
                ("mise", ["exec", "-j=2", "--", "x"], (3, cwd)),
                ("mise", ["exec", "-C", "sub", "--", "x"], (4, sub)),
                ("mise", ["exec", "-C=sub", "--", "x"], (3, sub)),
                ("mise", ["exec", "--cd", "sub", "--", "x"], (4, sub)),
                ("mise", ["exec", "-q", "-C", "sub", "--", "x"], (5, sub)),
                ("mise", ["exec", "-C", "sub", "-C", "../other", "--", "x"], (6, other)),
                ("mise", ["-C", "sub", "exec", "-C", "../other", "--", "x"], (6, other)),
                ("mise", ["exec", "-C", "--", "x"], None),
                ("mise", ["exec", "-C", "", "--", "x"], None),
                ("mise", ["exec", "-C"], None),
                ("mise", ["exec", "node@24", "--", "x"], None),
                ("mise", ["exec", "--bogus", "--", "x"], None),
                ("mise", ["exec", "-x", "--", "x"], None),
                ("mise", ["exec", "-q", "node@24", "--", "x"], None),
                ("mise", ["exec", "-vx", "--", "x"], None),
                ("mise", ["exec", "-q", "node@24"], None),
            ):
                with self.subTest(name=name, args=args):
                    found = MODULE.runner_program(name, args, cwd)
                    if isinstance(expected, tuple):
                        self.assertEqual(
                            (type(found.index), found.index, found.folder, found.bins),
                            (int, *expected, ()),
                        )
                        self.assertEqual((found.also, found.fetched, found.packaged), (None, False, False))
                    else:
                        self.assertIs(found, expected)

    def test_runner_program_targets(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw).resolve()
            (cwd / "other").mkdir()
            other = cwd / "other"
            targets = MODULE.runner_program_targets
            # Every caller names the options; the first three may be named too.
            self.assertEqual(
                targets(name="mise", args=["exec", "--", "touch", "a"], cwd=cwd), [cwd / "a"]
            )
            (cwd / "node_modules" / ".bin").mkdir(parents=True)
            (cwd / "node_modules" / ".bin" / "tool").write_text("")
            for name, args, expected in (
                # A shell, an interpreter, or an installed bin.
                ("npx", ["sh", "run.sh"], []),
                ("npx", ["node", "run.js"], []),
                ("npx", ["tool", "a"], []),
                ("npx", ["./tool", "a"], None),
                ("npx", ["other", "a"], None),
                ("npx", ["-p", "pkg", "sh", "run.sh"], None),
                ("yarn", ["x"], None),
                ("yarn", ["tool"], []),
                ("yarn", ["add"], []),
                ("mise", ["exec"], []),
                ("npx", ["--bogus", "x"], None),
                ("mise", ["exec", "node@24", "--", "touch", "a"], None),
                ("mise", ["-C", "other", "exec", "--", "touch", "a", "b/c"], [other, other / "a", other / "b/c"]),
                ("mise", ["-C", "other", "exec", "-q", "--", "touch", "a"], [other, other / "a"]),
                ("mise", ["-C", "other", "exec", "-q", "-q", "--", "touch", "a"], [other, other / "a"]),
                ("mise", ["-C", "other", "exec", "--", "touch@1", "a"], [other, other / "a"]),
            ):
                with self.subTest(name=name, args=args):
                    self.assertEqual(targets(name, args, cwd), expected)
            # Each runner level counts one deeper, from 0 when not given.
            def read(chain: list[str], **depth: int) -> set[Path] | None:
                found = targets("mise", chain, cwd, **depth)
                return None if found is None else set(found)

            for levels, expected in ((8, {other / "a"}), (9, None)):
                chain = ["exec", "--", *["mise", "exec", "--"] * (levels - 1), "touch", "other/a"]
                with self.subTest(levels=levels):
                    self.assertEqual(read(chain), expected)
                    for depth in range(9):
                        expected_at = None if depth + levels > 8 else {other / "a"}
                        self.assertEqual(read(chain, nested_depth=depth), expected_at)

    def test_shell_reads_program_text(self) -> None:
        for args, expected in (
            ([], True),
            (["--"], True),
            (["--", "s.sh"], False),
            (["-x", "--"], True),
            (["-x", "--", "s.sh"], False),
            # Words sorting below `--`.
            (["+x", "-c", "x"], True),
            (["-", "-c", "x"], True),
            (["--version"], False),
            (["--help", "--version"], False),
            (["--help", "s.sh"], False),
            (["--version", "-c", "x"], True),
            (["-o", "posix", "-c", "x"], True),
            (["-o", "posix", "s.sh"], False),
            (["-O", "extglob", "s.sh"], False),
            (["--rcfile", "f", "s.sh"], False),
            (["-o", "-c"], True),
            (["-o"], True),
            (["-xo", "f"], True),
            (["-xo", "f", "s.sh"], False),
            (["+O", "f", "s.sh"], False),
            (["-eO", "f", "s.sh"], False),
            (["-x", "f"], False),
            (["-x", "s.sh"], False),
            (["+x", "s.sh"], False),
            (["-x"], True),
            (["-s"], True),
            (["-ec", "x"], True),
            (["+c"], True),
            (["s.sh"], False),
            (["s.sh", "-c", "x"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.shell_reads_program_text(args), expected)

    def test_nested_shell_program(self) -> None:
        for args, expected in (
            ([], None),
            (["-x"], None),
            (["-c"], None),
            (["-x", "-c"], None),
            (["-c", "p"], "p"),
            (["-c", "p", "q"], "p"),
            (["-x", "-c", "p", "q"], "p"),
            (["-xc", "p"], "p"),
            (["-cx", "p"], "p"),
            # Words sorting below `--` and `-c`, and above.
            (["+x", "-c", "p"], "p"),
            (["-", "-c", "p"], "p"),
            (["!", "-c", "p"], None),
            (["--", "-c", "p"], None),
            (["-a", "p"], None),
            (["-x", "p"], None),
            (["-d", "-c", "p"], "p"),
            (["+c", "p"], None),
            (["--c", "p"], None),
            (["s.sh", "-c", "p"], None),
            (["s.sh"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.nested_shell_program(args), expected)

    def test_python_inline_program_starts(self) -> None:
        for args, expected in (
            ([], False),
            (["-c", "x"], True),
            (["-b"], False),
            (["-b", "-c", "x"], True),
            (["x", "-c"], False),
            (["-W", "x", "-c", "y"], True),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.has_inline_interpreter_program("python3", args), expected)


class DeviceAndSegmentsTest(CompilesCleanly):
    def test_device_commands(self) -> None:
        for line, read_only in (
            ("ps", True),
            ("pidof x", True),
            ("pm path a", True),
            ("pm path a b", True),
            ("pm path", False),
            ("pm zz x", False),
            ("pm list packages", True),
            ("pm list", False),
            ("pm list nope", False),
            ("pm zz packages", False),
            ("pm abc packages", False),
            ("abc", False),
            ("kill", False),
            ("dumpsys", True),
            ("logcat -d", True),
        ):
            with self.subTest(line=line):
                self.assertIs(bool(MODULE.device_command_is_read_only(line)), read_only)

    def test_adb_reads(self) -> None:
        for args, read_only in (
            (["devices"], True),
            (["-d", "devices", "-l"], True),
            (["devices", "-z"], False),
            (["connect"], False),
            (["version"], True),
            (["version", "x"], False),
            (["get-state"], True),
            (["wait-for-device"], True),
            (["logcat", "-d"], True),
            (["shell", "getprop"], True),
            (["shell", "-n", "-T", "getprop"], True),
            (["exec-out", "-n", "getprop"], False),
            (["exec-out", "getprop"], True),
            (["shell"], False),
            (["shell", "-n"], False),
            (["-x"], False),
            (["push", "a", "b"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(bool(MODULE.adb_is_read_only(args)), read_only)
        self.assertEqual(MODULE.without_leading(["-n", "a", "-n"], frozenset({"-n"})), ["a", "-n"])
        self.assertEqual(MODULE.without_leading(["-n"], frozenset({"-n"})), [])

    def test_adb_host_writes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder)

            def at(*names: str) -> list[Path]:
                return [(cwd / name).resolve() for name in names]

            for args, paths in (
                (["pull", "/sdcard/x"], []),
                (["pull", "/sdcard/x", "out"], at("out")),
                (["pull", "a", "b", "c"], at("c")),
                (["pull", "-a", "/s", "out"], at("out")),
                (["pull", "-Z", "/s", "out"], at("out")),
                (["pull", "-z", "brotli", "/s", "out"], at("out")),
                (["pull", "-z"], None),
                (["pull", "-q", "/s", "o"], None),
                (["bugreport"], []),
                (["bugreport", "r.zip"], at("r.zip")),
                (["bugreport", "a", "b"], None),
                (["bugreport", "-x"], None),
                (["backup"], []),
                (["backup", "-all"], []),
                (["backup", "-f", "b.ab"], at("b.ab")),
                (["backup", "-all", "-f", "b.ab"], at("b.ab")),
                (["backup", "-f"], None),
                (["backup", "-fb.ab"], None),
                (["backup", "-fb"], None),
                (["abc"], None),
                (["keygen", "k"], at("k", "k.pub")),
                (["keygen"], None),
                (["keygen", "a", "b"], None),
                (["install", "a.apk"], []),
                (["wait-for-device"], []),
                (["emu", "x"], None),
                (["-x"], None),
            ):
                with self.subTest(args=args):
                    self.assertEqual(MODULE.adb_mutation_paths(args, cwd), paths)

    def test_segments(self) -> None:
        for words, read_only in (
            (["cd", "x"], True),
            (["cd"], False),
            (["cd", "--"], False),
            (["cd", "--", "x"], True),
            (["cd", "--", "--"], True),
            (["cd", "x", "y"], False),
            (["env"], True),
            (["env", "ls"], False),
            (["find"], True),
            (["find", "-name", "x"], True),
            (["find", ".", "-delete"], False),
            (["ab", "devices"], False),
            (["adb", "devices"], True),
            (["rg", "x"], True),
            (["rg", "--pre", "x"], False),
            (["rg", "--pre=x"], False),
        ):
            with self.subTest(words=words):
                self.assertIs(bool(MODULE.segment_is_read_only(words)), read_only)
        keyword = MODULE.ShellWord("for", (False, False, False))
        for words, read_only in (
            ([keyword, "x"], True),
            ([keyword, "x", "in", "a"], True),
            ([keyword, "x", "y"], False),
            ([keyword, "PATH", "in"], False),
            ([keyword], False),
        ):
            with self.subTest(header=words[1:]):
                self.assertIs(MODULE.for_header_is_read_only(words), read_only)
        for args, read_only in (
            ([], True),
            (["x"], True),
            (["a", "b"], True),
            (["-r", "x"], True),
            (["-rs", "x"], True),
            (["-p", "x"], False),
            (["--", "-r"], False),
            (["--", "x"], True),
            (["x", "-r"], False),
            (["+x"], False),
            (["PATH"], False),
        ):
            with self.subTest(read=args):
                self.assertIs(MODULE.read_is_read_only(args), read_only)

    def test_option_words(self) -> None:
        table = {"verbose": "flag", "version": "flag", "value": "value", "values": "flag", "output": "writes"}
        for word, parsed in (
            ("--verbose", ("flag", None)),
            ("--verbose=x", ("flag", "x")),
            ("--verbose=", ("flag", "")),
            ("--ver", ("flag", None)),
            ("--val", None),
            ("--value", ("value", None)),
            ("--values", ("flag", None)),
            ("--o", None),
            ("--", None),
            ("--x", None),
        ):
            with self.subTest(word=word):
                self.assertEqual(MODULE.long_option_kinds(word, table), parsed)
        long_options = {"value": "value", "verbose": "flag", "opt": "optional", "out": "writes"}
        for args, read in (
            ([], []),
            (["x"], ["x"]),
            (["--", "-a", "x"], ["-a", "x"]),
            (["x", "--", "y"], ["x", "y"]),
            (["--value", "x", "y"], ["y"]),
            (["--value"], None),
            (["--value=z", "y"], ["y"]),
            (["--verbose", "x"], ["x"]),
            (["--opt", "x"], ["x"]),
            (["--out"], None),
            (["--bogus"], None),
            (["-a", "x"], ["x"]),
            (["-ab"], []),
            (["-w"], None),
            (["-z"], None),
            (["-v", "x", "y"], ["y"]),
            (["-vx", "y"], ["y"]),
            (["-vab", "y"], ["y"]),
            (["-v"], None),
            (["-av"], None),
            (["-av", "x"], []),
            (["-avw"], None),
            (["-", "x"], ["-", "x"]),
        ):
            with self.subTest(args=args):
                self.assertEqual(
                    MODULE.option_words_are_read_only(
                        args, flags="ab", values="v", writes="w", long_options=long_options
                    ),
                    read,
                )


class RunnerProgramSlotsTest(CompilesCleanly):
    """`runner_verb_index` to `runner_program`'s npm slot, called directly."""

    @staticmethod
    def build(base: Path) -> None:
        def manifest(folder: Path, scripts: dict[str, str]) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "package.json").write_text(json.dumps({"name": folder.name, "scripts": scripts}))

        (base / "ws").mkdir()
        (base / "ws" / "pnpm-workspace.yaml").write_text("packages:\n  - 'pkgs/*'\n")
        manifest(base / "ws", {"rootonly": "x"})
        manifest(base / "ws" / "pkgs" / "a", {"both": "x", "aonly": "x"})
        manifest(base / "ws" / "pkgs" / "b", {"both": "x"})
        (base / "ws" / "sub").mkdir()
        manifest(base / "plain", {"pscript": "x"})
        # A workspace with no manifest of its own, inside a package.
        (base / "plain" / "inner").mkdir()
        (base / "plain" / "inner" / "pnpm-workspace.yaml").write_text("packages:\n  - 'pkgs/*'\n")
        (base / "bare").mkdir()
        (base / "wsnopkg" / "sub").mkdir(parents=True)
        (base / "wsnopkg" / "pnpm-workspace.yaml").write_text("packages:\n  - 'pkgs/*'\n")
        # A pattern `workspace_packages` does not follow.
        (base / "wsbad").mkdir()
        (base / "wsbad" / "pnpm-workspace.yaml").write_text("packages:\n  - '!x'\n")

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.build(self.base)

    def program(self, name: str, where: str, words: str) -> object:
        """`runner_program`'s answer, its paths relative to the test's folder
        (each bin folder above it read as `^`)."""
        found = MODULE.runner_program(name, words.split(), self.base / where)
        if not isinstance(found, MODULE.RunnerProgram):
            return found

        def relative(place: Path | None) -> str | None:
            if place is None:
                return None
            return place.relative_to(self.base).as_posix() if place.is_relative_to(self.base) else "^"

        bins = [relative(place) for place in found.bins]
        bins = [place for place in bins if place != "^"] + (["^"] if "^" in bins else [])
        return (found.index, relative(found.folder), tuple(bins), relative(found.also), found.fetched, found.packaged)

    def test_runner_verb_index(self) -> None:
        for name, args, index in (
            ("npm", ["-s", "x"], 1),
            ("npm", ["-s", "-q", "x"], 2),
            ("mise", ["-s", "x"], None),
            ("yarn", ["-s", "x"], None),
            ("bun", ["-s", "x"], None),
            ("npm", [], 0),
            ("npm", ["install", "-x"], 0),
            ("npm", ["--prefix"], 2),
            ("npm", ["--prefix", "-s", "x"], 2),
            ("npm", ["--prefix", "x", "install"], 2),
            ("npm", ["--prefix=x", "install"], 1),
            ("npm", ["--prefix=x", "-s", "install"], 2),
            ("npm", ["--prefix=x", "--prefix", "y", "install"], 3),
            ("npm", ["--bogus", "install"], None),
            ("pnpm", ["--config.x=1", "add"], 1),
            ("pnpm", ["--config.x=1", "-r", "add"], 2),
            ("pnpm", ["--config.x", "add"], None),
            ("npm", ["--config.x=1", "install"], None),
            ("mise", ["--config.x=1"], None),
            ("yarn", ["--config.x=1"], None),
            ("yarn", ["--x=1"], None),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(MODULE.runner_verb_index(name, args), index)
        # A name read off a command line equals the literal, but is another object.
        self.assertEqual(MODULE.runner_verb_index("".join(("pn", "pm")), ["--config.x=1", "add"]), 1)

    def test_runner_runs_inline_program(self) -> None:
        for name, args, inline in (
            ("npm", ["--prefix"], False),
            ("npm", ["-s"], False),
            ("npx", ["node", "-e", "1"], True),
            ("npx", ["node", "x.js"], False),
            ("npx", ["-y", "node", "-e", "1"], True),
            ("npm", ["--prefix", "x", "install", "node", "-e", "1"], False),
            ("npm", ["--prefix", "x", "exec", "node", "-e", "1"], True),
            ("npm", ["exec", "node", "-e", "1"], True),
        ):
            with self.subTest(name=name, args=args):
                self.assertIs(MODULE.runner_runs_inline_program(name, args), inline)

    def test_interpreter_reads_program_text(self) -> None:
        node, python = MODULE.NODE_OPTIONS, MODULE.PYTHON_OPTIONS
        for table, args, reads in (
            (node, [], True),
            (node, ["--"], True),
            (node, ["--", "-"], True),
            (node, ["--", ""], False),
            (node, ["--", "+"], False),
            (node, ["--", "x.js"], False),
            (node, ["--", "-", "x.js"], True),
            (node, [""], False),
            (node, ["+x"], False),
            (node, ["-"], True),
            (node, ["x.js", "-"], False),
            (node, ["run"], True),
            (node, ["run", "run"], False),
            (node, ["run", "x.ts"], False),
            (node, ["run", "-"], True),
            (node, ["-v"], False),
            (node, ["-v", "x.js"], False),
            (node, ["-v", "-e", "1"], True),
            (node, ["--version"], False),
            (node, ["--version", "-"], True),
            (node, ["--test", "--eval=1"], True),
            (node, ["-r"], True),
            (node, ["-r", "x"], True),
            (node, ["-r", "x", "y.js"], False),
            (node, ["-r", "x", "-e", "1"], True),
            (node, ["-r", "-v"], True),
            (node, ["-r", "data:x"], True),
            (node, ["-r", "data:x", "y.js"], True),
            (node, ["--import"], True),
            (node, ["--import", "--version"], True),
            (node, ["--import", "x", "y.js"], False),
            (node, ["--import", "data:x", "y.js"], True),
            (node, ["--import=data:x", "y.js"], True),
            (node, ["--import=x", "y.js"], False),
            (node, ["--import=x", "--version"], False),
            (node, ["-T"], True),
            (node, ["-T", "y.js"], False),
            (node, ["--no-warnings", "y.js"], False),
            (node, ["--bogus"], True),
            (node, ["--bogus=1", "y.js"], False),
            (node, ["-rx", "y.js"], False),
            (node, ["-rx", "-v"], False),
            (node, ["-r=x", "y.js"], False),
            (node, ["-rdata:x"], True),
            (node, ["-rdata:x", "y.js"], True),
            (node, ["-r-data:x", "y.js"], False),
            (node, ["-x"], True),
            (node, ["-x", "y.js"], True),
            (node, ["-x=1", "y.js"], True),
            (node, ["-pe"], True),
            (python, ["-I", "x.py"], False),
            (python, ["-IB"], True),
            (python, ["-IB", "-V"], False),
            (python, ["-Ic"], True),
            (python, ["-h", "x.py"], False),
            (python, ["-Wignore", "x.py"], False),
            (python, ["-W", "x", "x.py"], False),
            (python, ["-Wdata:x", "x.py"], True),
            (python, ["-Iq", "x.py"], False),
        ):
            with self.subTest(table=table is node, args=args):
                self.assertIs(MODULE.interpreter_reads_program_text(table, args), reads)

    def test_npm_sets_program_config(self) -> None:
        for args, sets in (
            ([], False),
            (["--"], False),
            (["--", "--userconfig"], False),
            (["-", "--userconfig=x"], True),
            (["", "--userc"], True),
            (["+", "--node-o"], True),
            (["-x", "--scr"], True),
            (["--u"], True),
            (["--g"], True),
            (["--glob"], True),
            (["--global"], False),
            (["--global", "--x"], False),
            (["--x"], False),
            (["--=x"], True),
            (["--NODE_O"], True),
            (["-u"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.npm_sets_program_config(args), sets)

    def test_package_scripts(self) -> None:
        plain = self.base / "plain"
        (plain / "sub").mkdir()
        (self.base / "bad").mkdir()
        (self.base / "bad" / "package.json").write_text("{")
        (self.base / "bytes").mkdir()
        (self.base / "bytes" / "package.json").write_bytes(b'{"scripts": {"\xff": 1}}')
        (self.base / "folder" / "package.json").mkdir(parents=True)
        (self.base / "list").mkdir()
        (self.base / "list" / "package.json").write_text("[]")
        (self.base / "other").mkdir()
        (self.base / "other" / "package.json").write_text('{"scripts": ["a"]}')
        none = frozenset()
        for where, moved, scripts in (
            ("plain/sub", None, {"pscript"}),
            ("plain/sub", False, {"pscript"}),
            ("plain/sub", True, none),
            ("plain", True, {"pscript"}),
            ("plain", False, {"pscript"}),
            ("bare", False, none),
            ("bare", True, none),
            ("bad", False, none),
            ("bad", True, none),
            ("bytes", False, none),
            ("bytes", True, none),
            ("folder", False, none),
            ("folder", True, none),
            ("list", True, none),
            ("other", True, none),
        ):
            with self.subTest(where=where, moved=moved):
                folder = self.base / where
                found = MODULE.package_scripts(folder) if moved is None else MODULE.package_scripts(folder, moved)
                self.assertEqual(found, scripts)

    def test_pnpm_bins(self) -> None:
        def bins(where: str, recursive: bool, moved: bool) -> tuple[str, ...]:
            found = MODULE.pnpm_bins(self.base / where, recursive, moved)
            return tuple(place.relative_to(self.base).as_posix() for place in found)

        for where, recursive, moved, places in (
            ("plain", False, False, ("plain/node_modules/.bin",)),
            ("plain", True, False, ()),
            ("plain/sub", False, True, ("plain/sub/node_modules/.bin",)),
            ("bare", False, False, ()),
            ("bare", True, False, ()),
            ("ws/pkgs/a", False, False, ("ws/pkgs/a/node_modules/.bin", "ws/node_modules/.bin")),
            ("ws/pkgs/a", True, False, ("ws/node_modules/.bin",)),
            ("ws/sub", False, False, ("ws/node_modules/.bin", "ws/node_modules/.bin")),
            ("ws/sub", False, True, ("ws/sub/node_modules/.bin", "ws/node_modules/.bin")),
            ("wsnopkg/sub", False, False, ("wsnopkg/node_modules/.bin",)),
        ):
            with self.subTest(where=where, recursive=recursive, moved=moved):
                (self.base / where).mkdir(parents=True, exist_ok=True)
                self.assertEqual(bins(where, recursive, moved), places)

    def test_yarn_and_other_names(self) -> None:
        for name, words, found in (
            ("zz", "dlx", False),
            ("x", "uname", False),
            ("yarn", "dlx", None),
            ("yarn", "run dlx", False),
            ("yarn", "run x dlx", None),
            ("yarn", "x dlx", None),
            ("yarn", "a dlx", None),
            ("yarn", "x run dlx", None),
            ("yarn", "run dlx -- dlx", False),
            ("yarn", "-- dlx", False),
            ("yarn", "", False),
            ("yarn", "add x", False),
            # Options only: an install.
            ("yarn", "--frozen-lockfile", False),
            ("yarn", "--registry", False),
            ("yarn", "--cwd", None),
            ("yarn", "--bogus", None),
            ("yarn", "--bogus x", None),
            ("yarn", "--cwd $x y", None),
            ("yarn", "--registry x add", False),
        ):
            with self.subTest(name=name, words=words):
                self.assertEqual(self.program(name, "bare", words), found)

    def test_yarn_implicit_form(self) -> None:
        """yarn runs a word that is none of its commands as a script of its
        package, or as a bin in its folder or one above (its `run.js`)."""

        for words, index, where in (
            ("uname", 0, "plain"),
            ("uname run", 0, "plain"),
            ("-s uname", 1, "plain"),
            ("--registry x uname", 2, "plain"),
            ("--registry=x uname", 1, "plain"),
            ("--cwd inner uname", 2, "plain/inner"),
            ("--cwd=inner uname", 1, "plain/inner"),
        ):
            with self.subTest(words=words):
                found = MODULE.runner_program("yarn", words.split(), self.base / "plain")
                folder = (self.base / where).resolve()
                self.assertEqual((found.index, found.folder.resolve()), (index, folder))
                self.assertEqual(
                    [place.resolve() for place in found.bins],
                    [place / "node_modules" / ".bin" for place in (folder, *folder.parents)],
                )
                self.assertEqual((found.also, found.fetched, found.packaged), (None, True, False))
        # A script of the package is the repository's code.
        self.assertIs(MODULE.runner_program("yarn", ["pscript"], self.base / "plain"), False)

    def test_pnpm_global_options(self) -> None:
        for where, words, found in (
            ("bare", "--reporter", False),
            ("bare", "--dir", False),
            ("bare", "-r", False),
            ("bare", "recursive", False),
            ("bare", "exec", False),
            ("bare", "add", False),
            ("bare", "", False),
            ("bare", "uname", (0, "bare", (), None, False, False)),
            ("bare", "--reporter=x add uname", False),
            ("bare", "--reporter x add uname", False),
            ("bare", "--reporter=x uname", (1, "bare", (), None, False, False)),
            ("bare", "--reporter x uname", (2, "bare", (), None, False, False)),
            ("bare", "--config.x add", None),
            ("bare", "--config.x=1 add", False),
            ("bare", "--config.x=1 uname", (1, "bare", (), None, False, False)),
            ("bare", "--bogus=x add", None),
            ("bare", "--a=x add", None),
            ("bare", "--zz=x add", None),
            ("bare", "--color=always add", False),
            ("bare", "--color add", False),
            ("bare", "-y uname", (1, "bare", (), None, False, False)),
            ("bare", "add -x", False),
            ("plain", "uname", (0, "plain", ("plain/node_modules/.bin",), None, False, False)),
            ("plain", "recursive uname", (1, "plain", (), None, False, False)),
            ("plain", "multi uname", (1, "plain", (), None, False, False)),
            ("plain", "-r uname", (1, "plain", (), None, False, False)),
            ("plain", "-y -r uname", (2, "plain", (), None, False, False)),
            ("plain", "pscript", False),
            ("plain", "recursive pscript", False),
            ("ws", "recursive uname", (1, "ws", ("ws/node_modules/.bin",), "ws", False, False)),
            ("ws", "-r uname", (1, "ws", ("ws/node_modules/.bin",), "ws", False, False)),
            ("ws", "-r both", False),
            ("ws", "-r aonly", False),
            ("ws", "-r rootonly", (1, "ws", ("ws/node_modules/.bin",), "ws", False, False)),
            ("ws", "-r --include-workspace-root rootonly", False),
            ("ws", "rootonly", False),
            ("ws/pkgs/a", "aonly", False),
            ("wsbad", "-r uname", None),
            ("wsbad", "uname", (0, "wsbad", ("wsbad/node_modules/.bin",), None, False, False)),
            ("ws/pkgs/a", "-r uname", (1, "ws/pkgs/a", ("ws/node_modules/.bin",), "ws", False, False)),
        ):
            with self.subTest(where=where, words=words):
                self.assertEqual(self.program("pnpm", where, words), found)

    def test_pnpm_selectors(self) -> None:
        a_bins = ("ws/pkgs/a/node_modules/.bin", "ws/node_modules/.bin")
        inner_bins = ("plain/inner/node_modules/.bin",)
        for where, words, found in (
            ("ws/sub", "-w uname", (1, "ws", ("ws/node_modules/.bin", "ws/node_modules/.bin"), None, False, False)),
            (
                "wsnopkg/sub", "-w uname",
                (1, "wsnopkg", ("wsnopkg/node_modules/.bin", "wsnopkg/node_modules/.bin"), None, False, False),
            ),
            (
                "wsnopkg/sub", "--workspace-root uname",
                (1, "wsnopkg", ("wsnopkg/node_modules/.bin", "wsnopkg/node_modules/.bin"), None, False, False),
            ),
            ("bare", "-w uname", None),
            ("ws", "--dir missing uname", None),
            ("ws", "--dir=missing uname", None),
            ("ws", "-C missing uname", None),
            ("ws", "-C=missing uname", None),
            ("ws", "--filter a uname", (2, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "--filter=a uname", (1, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "--filter nothere uname", None),
            ("ws", "--filter a --filter b uname", None),
            ("ws", "-w --filter a uname", None),
            ("ws", "--filter a -w uname", None),
            ("ws", "--filter=nothere uname", None),
            ("ws", "--filter=nothere both", False),
            ("ws", "--filter=nothere aonly", None),
            ("plain", "--filter=nothere uname", (1, "plain", (), None, False, False)),
            ("plain", "--filter nothere uname", (2, "plain", (), None, False, False)),
            ("plain", "--filter=nothere pscript", False),
            ("ws", "--dir pkgs/a uname", (2, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "--dir=pkgs/a uname", (1, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "--dir pkgs/a both", False),
            ("ws", "--dir pkgs/a rootonly", (2, "ws/pkgs/a", a_bins, None, False, False)),
            ("plain", "--dir missing uname", None),
            ("plain", "--dir=missing uname", None),
            ("plain", "-C missing uname", None),
            ("plain", "--filter a --filter b uname", None),
            ("plain", "-w --filter a uname", None),
            ("plain", "--filter a -w uname", None),
            ("plain", "--filter a --reporter x -w uname", None),
            ("plain/inner", "-r --include-workspace-root pscript", (2, "plain/inner", inner_bins, "plain/inner", False, False)),
            ("plain/inner", "-r pscript", (1, "plain/inner", inner_bins, "plain/inner", False, False)),
            ("plain/inner", "pscript", False),
        ):
            with self.subTest(where=where, words=words):
                self.assertEqual(self.program("pnpm", where, words), found)

    def test_pnpm_settings_and_fail_closed_verbs(self) -> None:
        for words, found in (
            ("config set x", None),
            ("config delete x", None),
            ("config get x", False),
            ("config", False),
            ("c", False),
            ("c set x", None),
            ("set x", None),
            ("-r config set x", None),
            ("-r config get x", False),
            ("-r c", False),
            ("--reporter x config set y", None),
            ("--reporter x config delete y", None),
            ("--reporter x config get y", False),
            ("-r -r -r config set y", None),
            ("-r -r -r config get y", False),
            ("-r -r config set y", None),
            ("with 1 x", None),
            ("create x", None),
        ):
            with self.subTest(words=words):
                self.assertEqual(self.program("pnpm", "bare", words), found)

    def test_pnpm_exec_and_dlx_slot(self) -> None:
        a_bins = ("ws/pkgs/a/node_modules/.bin", "ws/node_modules/.bin")
        plain_bins = ("plain/node_modules/.bin",)
        for where, words, found in (
            ("plain", "exec uname", (1, "plain", plain_bins, None, False, False)),
            ("plain", "dlx uname", (1, "plain", (), None, True, False)),
            ("plain", "-r exec uname", (2, "plain", (), None, False, False)),
            ("plain", "-r dlx uname", (2, "plain", (), None, True, False)),
            ("plain", "-r -r exec uname", (3, "plain", (), None, False, False)),
            ("plain", "--reporter x exec uname", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec --package x uname", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec --package=x uname", (2, "plain", plain_bins, None, False, False)),
            ("plain", "dlx --package x uname", (3, "plain", (), None, True, True)),
            ("plain", "dlx --package=x uname", (2, "plain", (), None, True, True)),
            ("plain", "dlx -y --package x uname", (4, "plain", (), None, True, True)),
            ("plain", "dlx --package x -y uname", (4, "plain", (), None, True, True)),
            ("plain", "dlx -y uname", (2, "plain", (), None, True, False)),
            ("plain", "dlx --reporter x uname", (3, "plain", (), None, True, False)),
            ("plain", "dlx --allow-build x uname", (3, "plain", (), None, True, False)),
            ("plain", "dlx --cpu x uname", (3, "plain", (), None, True, False)),
            ("plain", "exec --cpu x uname", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec -- -x", (2, "plain", plain_bins, None, False, False)),
            ("plain", "exec -- uname", (2, "plain", plain_bins, None, False, False)),
            ("plain", "exec -y -- -x", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec --", False),
            ("plain", "exec -y --", False),
            ("plain", "exec - uname", None),
            ("plain", "exec -y", False),
            ("plain", "exec --reporter", False),
            ("plain", "exec --reporter x", False),
            ("plain", "exec --reporter -y", False),
            ("plain", "exec --reporter=x -y uname", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec --reporter -y uname", (3, "plain", plain_bins, None, False, False)),
            ("plain", "exec --dir", None),
            ("plain", "exec --dir sub uname", (3, "plain/sub", ("plain/sub/node_modules/.bin",), None, False, False)),
            ("plain", "exec -C=sub uname", (2, "plain/sub", ("plain/sub/node_modules/.bin",), None, False, False)),
            ("ws", "exec --dir pkgs/a uname", (3, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "exec --dir=pkgs/a uname", (2, "ws/pkgs/a", a_bins, None, False, False)),
            ("ws", "exec --dir $X uname", None),
            ("ws", "--dir pkgs/a exec --dir pkgs/b uname", None),
            ("ws", "-w exec --dir pkgs/b uname", None),
            ("ws", "exec --filter a uname", (3, "ws", (), "ws", False, False)),
            ("ws", "exec -r uname", (2, "ws", (), "ws", False, False)),
            ("ws", "exec -w uname", (2, "ws", (), "ws", False, False)),
            ("ws", "-r exec uname", (2, "ws", ("ws/node_modules/.bin",), "ws", False, False)),
            ("ws", "dlx uname", (1, "ws", (), None, True, False)),
            ("plain", "exec --bogus uname", None),
            ("plain", "exec --bogus=1 uname", None),
            ("plain", "exec -y uname", (2, "plain", plain_bins, None, False, False)),
            ("plain", "exec uname -x", (1, "plain", plain_bins, None, False, False)),
        ):
            with self.subTest(where=where, words=words):
                self.assertEqual(self.program("pnpm", where, words), found)

    def test_npm_and_npx(self) -> None:
        up = ("bare/node_modules/.bin", "node_modules/.bin", "^")
        for name, words, found in (
            ("npm", "", False),
            ("npm", "-s", False),
            ("npm", "--prefix", False),
            ("npm", "--prefix=x", False),
            ("npm", "--prefix x", False),
            ("npm", "--bogus exec x", None),
            ("npm", "--userconfig x exec x", None),
            ("npm", "exec uname", (1, "bare", up, None, True, False)),
            ("npm", "x uname", (1, "bare", up, None, True, False)),
            ("npm", "-s exec uname", (2, "bare", up, None, True, False)),
            ("npm", "-s -q exec uname", (3, "bare", up, None, True, False)),
            ("npm", "--loglevel x exec uname", (3, "bare", up, None, True, False)),
            ("npm", "--prefix x exec uname", (3, "bare", (), None, True, False)),
            ("npm", "--prefix=x exec uname", (2, "bare", (), None, True, False)),
            ("npm", "--prefix=x -s exec uname", (3, "bare", (), None, True, False)),
            ("npm", "--prefix -s exec uname", (3, "bare", (), None, True, False)),
            ("npm", "-w x exec uname", (3, "bare", (), None, True, False)),
            ("npm", "init", False),
            ("npm", "init x", None),
            ("npm", "init -y", False),
            ("npm", "-s init", False),
            ("npm", "-s init -y", False),
            ("npm", "-s init x", None),
            ("npm", "-s -q init", False),
            ("npm", "create x", None),
            ("npm", "innit x", None),
            ("npm", "explore x -- ls", None),
            ("npm", "view x", False),
            ("npm", "config set x", None),
            ("npm", "config delete x", None),
            ("npm", "config get x", False),
            ("npm", "config", False),
            ("npm", "c", False),
            ("npm", "c set x", None),
            ("npm", "set x", None),
            ("npm", "-s config set x", None),
            ("npm", "-s config get x", False),
            ("npm", "--prefix x config set y", None),
            ("npm", "--prefix x config get y", False),
            ("npm", "-s -q -y config set x", None),
            ("npm", "exec", False),
            ("npm", "exec --", False),
            ("npm", "exec -- -x", (2, "bare", up, None, True, False)),
            ("npm", "exec -- uname", (2, "bare", up, None, True, False)),
            ("npm", "exec -y -- -x", (3, "bare", up, None, True, False)),
            ("npm", "exec - uname", None),
            ("npm", "exec -p x uname", (3, "bare", (), None, True, True)),
            ("npm", "exec -p=x uname", (2, "bare", (), None, True, True)),
            ("npm", "exec -p", False),
            ("npm", "exec -p -y", False),
            ("npm", "exec -p -y uname", (3, "bare", (), None, True, True)),
            ("npm", "exec -p=x -y uname", (3, "bare", (), None, True, True)),
            ("npm", "exec --ws uname", (2, "bare", (), None, True, False)),
            ("npm", "exec --workspaces uname", (2, "bare", (), None, True, False)),
            ("npm", "exec -y uname", (2, "bare", up, None, True, False)),
            ("npm", "exec --bogus uname", None),
            ("npm", "exec -w x uname", (3, "bare", (), None, True, False)),
            ("npm", "exec --allow-scripts x uname", (3, "bare", up, None, True, False)),
            ("npm", "exec uname -x", (1, "bare", up, None, True, False)),
            ("npx", "", False),
            ("npx", "uname", (0, "bare", up, None, True, False)),
            ("npx", "-y uname", (1, "bare", up, None, True, False)),
            ("npx", "-s uname", None),
            ("npx", "--ws uname", (1, "bare", (), None, True, False)),
            ("npx", "-p x uname", (2, "bare", (), None, True, True)),
            ("npx", "-p=x -y uname", (2, "bare", (), None, True, True)),
            ("npx", "--", False),
            ("npx", "-- uname", (1, "bare", up, None, True, False)),
            ("npx", "--userconfig x", None),
            ("npx", "init x", (0, "bare", up, None, True, False)),
            ("npx", "config set x", (0, "bare", up, None, True, False)),
        ):
            with self.subTest(name=name, words=words):
                self.assertEqual(self.program(name, "bare", words), found)


class TextToolsAndCurlTest(CompilesCleanly):
    def test_xargs(self) -> None:
        for args, read_only in (
            ([], True),
            (["ls"], True),
            (["ls", "-Q"], True),
            (["rm"], False),
            (["/bin/ls"], False),
            (["--", "ls"], True),
            (["--", "rm"], False),
            (["--"], True),
            (["-0", "ls"], True),
            (["-n", "1", "ls"], True),
            (["-n1", "ls"], True),
            (["-n"], False),
            (["-n", "$x", "ls"], False),
            (["-I", "{}", "ls"], True),
            (["-0n", "1", "ls"], True),
            (["-i", "ls"], True),
            (["-Q", "ls"], False),
            (["--null", "ls"], True),
            (["--max-args", "1", "ls"], True),
            (["--max-args"], False),
            (["--max-args=1", "ls"], True),
            (["--bogus", "ls"], False),
            (["$x"], False),
            (["-0", "-n", "1", "-r", "ls"], True),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.xargs_is_read_only(args), read_only)

    def test_tee_file_base64_openssl(self) -> None:
        for args, read_only in (
            ([], True),
            (["/dev/null"], True),
            (["-a", "/dev/null"], True),
            (["-ai", "/dev/null"], True),
            (["--append", "/dev/null"], True),
            (["--output-error", "/dev/null"], True),
            (["--output-error=warn", "/dev/null"], True),
            (["--", "/dev/null"], True),
            (["--", "-a"], False),
            (["--", "--", "/dev/null"], False),
            (["/dev/null", "--", "-a"], False),
            (["-", "/dev/null"], False),
            (["x"], False),
            (["-x"], False),
        ):
            with self.subTest(tee=args):
                self.assertIs(MODULE.tee_is_read_only(args), read_only)
        for args, read_only in (
            ([], True),
            (["x"], True),
            (["--", "-C"], True),
            (["-C", "x"], False),
            (["-bC"], False),
            (["-b"], True),
            (["--compile"], False),
            (["--com=x"], False),
            (["--=x"], False),
            (["--brief"], True),
        ):
            with self.subTest(file=args):
                self.assertIs(MODULE.file_is_read_only(args), read_only)
        for args, read_only in (
            ([], True),
            (["-d"], True),
            (["-d", "x"], True),
            (["x", "y"], False),
            (["-"], True),
            (["-o", "x"], False),
        ):
            with self.subTest(base64=args):
                self.assertIs(MODULE.base64_is_read_only(args), read_only)
        for args, read_only in (
            (["x509"], True),
            (["x509", "-noout", "-text"], True),
            (["x509", "-in", "c.pem", "-noout"], True),
            (["x509", "-in"], False),
            (["x509", "-out", "x"], False),
            (["x509", "-noout", "-out", "x"], False),
            (["req"], False),
            (["zzz"], False),
            ([], False),
        ):
            with self.subTest(openssl=args):
                self.assertIs(MODULE.openssl_is_read_only(args), read_only)

    def test_curl(self) -> None:
        for option, value, read_only in (
            ("-w", "code", True),
            ("-w", "@f", False),
            ("-w", "%output{x}", False),
            ("-w", "$x", False),
            ("-X", "GET", True),
            ("-X", "POST", False),
            ("-o", "/dev/null", True),
            ("-o", "x", False),
            ("-H", "x", True),
        ):
            with self.subTest(option=option, value=value):
                self.assertIs(MODULE.curl_value_is_read_only(option, value), read_only)
        with mock.patch.object(MODULE, "curl_inherits_writes", return_value=False):
            for args, read_only in (
                (["https://x"], True),
                (["x"], False),
                (["-s", "https://x"], True),
                (["-sS", "https://x"], True),
                (["-sSo", "/dev/null", "https://x"], True),
                (["-o/dev/null", "https://x"], True),
                (["-o", "x", "https://x"], False),
                (["-o"], False),
                (["-sZ", "https://x"], False),
                (["-H", "a: b", "-s", "https://x"], True),
                (["--silent", "https://x"], True),
                (["--output", "/dev/null", "https://x"], True),
                (["--output", "x", "https://x"], False),
                (["--output"], False),
                (["--bogus", "https://x"], False),
                (["-", "https://x"], False),
                (["--header", "a: b", "--fail", "https://x"], True),
            ):
                with self.subTest(curl=args):
                    self.assertIs(MODULE.curl_is_read_only(args), read_only)
        for segments, unproven in (
            ([["ls"]], False),
            ([["zz", "-K", "x"]], False),
            ([["aa", "-K", "x"]], False),
            ([["curl", "-K", "x"]], True),
            ([["/usr/bin/curl", "-sK", "x"]], True),
            ([["env", "-K", "curl", "u"]], False),
            ([["a", "-K", "b", "curl", "u"]], False),
            ([["curl", "--config", "x"]], True),
            ([["curl", "--c", "x"]], True),
            ([["curl", "--con=x"]], True),
            ([["curl", "-w", "@f", "u"]], True),
            ([["curl", "-w@f", "u"]], True),
            ([["curl", "-sw", "@f"]], True),
            ([["curl", "-w", "%{x}", "u"]], False),
            ([["curl", "--write-out", "@f"]], True),
            ([["curl", "--wr", "@f"]], True),
            ([["curl", "--w", "@f"]], False),
            ([["curl", "--write-out", "x", "-K", "y"]], True),
            ([["curl", "u", "%output{x}"]], True),
            ([["ls"], ["curl", "-K", "x"]], True),
            ([["ls", "-K"], ["curl", "u"]], False),
        ):
            with self.subTest(segments=segments):
                self.assertIs(MODULE.curl_config_is_unproven(segments), unproven)

    def test_awk(self) -> None:
        for args, read_only in (
            (["NR==1"], True),
            (["NR==1", "f"], True),
            ([], False),
            (["-F", ":", "NR==1"], True),
            (["-F:", "NR==1"], True),
            (["-v", "a=1", "NR==1"], True),
            (["-va=1", "NR==1"], True),
            (["-F"], False),
            (["-x", "NR==1"], False),
            (["--", "NR==1"], False),
            (["-f", "p"], False),
            (["$x"], False),
            (["-", "x"], True),
        ):
            with self.subTest(args=args):
                self.assertIs(bool(MODULE.awk_is_read_only(args)), read_only)

    def test_option_ends(self) -> None:
        for args, read_only in (
            (["+"], False),
            (["+", "cat"], False),
            (["--", "cat", "-n"], True),
            (["--null", "rm"], False),
            (["--replace", "rm"], False),
            (["--max-args=1", "cat"], True),
            (["--max-args", "1", "cat"], True),
            (["-n1", "rm"], False),
            (["-n1", "cat"], True),
            (["-iz", "cat"], True),
        ):
            with self.subTest(xargs=args):
                self.assertIs(MODULE.xargs_is_read_only(args), read_only)
        for args, read_only in (
            (["-a", "x"], False),
            (["-a", "/dev/null"], True),
            (["-z"], False),
            (["-"], False),
            (["--", "-a"], False),
            (["--", "/dev/null"], True),
        ):
            with self.subTest(tee=args):
                self.assertIs(MODULE.tee_is_read_only(args), read_only)
        self.assertIs(MODULE.file_is_read_only(["+", "-C"]), False)
        self.assertIs(MODULE.curl_value_is_read_only("-H", "@headers"), True)
        self.assertIs(MODULE.curl_value_is_read_only("-w", "@format"), False)
        with mock.patch.object(MODULE, "curl_inherits_writes", return_value=False):
            self.assertIs(MODULE.curl_is_read_only(["--silent", "--bogus"]), False)
        self.assertIs(MODULE.printf_is_read_only([]), True)


class RunnersAndPnpmSelectorsTest(CompilesCleanly):
    """`pnpm exec`'s program, pnpm's selected folder and its workspace,
    pariksha's reading checks, the generic operand reader, and the runners'
    shell modes and interpreter words."""

    @staticmethod
    def write(path: Path, text: str | bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")

    def package(self, folder: Path, name: object) -> None:
        self.write(folder / "package.json", json.dumps({"name": name}))

    def test_exec_program_index(self) -> None:
        for name, args, index in (
            ("pnpm", ["exec", "x"], 1),
            ("pnpm", ["exec", "--", "x"], 2),
            # Names sorting below and above `pnpm`.
            ("npx", ["exec", "x"], None),
            ("yarn", ["exec", "x"], None),
            ("pnpm", ["run", "x"], None),
            ("pnpm", ["exec"], None),
            ("pnpm", ["exec", "--"], None),
            # A first word sorting below `--` is the program.
            ("pnpm", ["exec", "!x", "y"], 1),
            ("pnpm", ["exec", "-x"], None),
            ("pnpm", ["exec", "--", "-x"], None),
            ("pnpm", ["exec", "a=b"], None),
            ("mise", ["exec", "--", "x"], 2),
            ("mise", ["x", "--", "x"], 2),
            # Without the `--`, mise reads a tool.
            ("mise", ["exec", "x"], None),
            ("mise", ["run", "--", "x"], None),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(MODULE.exec_program_index(name, args), index)

    def test_pnpm_slot_is_unplaced(self) -> None:
        for verb, words, unplaced in (
            ("exec", [], False),
            ("exec", ["x", "-w"], False),
            ("exec", ["--", "-w"], False),
            ("exec", ["-w"], True),
            # Words sorting below `--` that are no `--`.
            ("exec", ["-"], True),
            ("exec", ["-!"], True),
            # A value at the end, spaced or attached.
            ("exec", ["--reporter"], False),
            ("exec", ["--reporter", "-w"], False),
            ("exec", ["--reporter", "-w", "-w"], True),
            ("exec", ["--reporter=silent", "-w"], True),
            ("exec", ["--reporter=silent", "x"], False),
            ("exec", ["-y", "-w"], True),
            ("exec", ["-y", "x"], False),
            ("exec", ["-y=1"], True),
            # Only `--color` takes an attached value among the flags.
            ("exec", ["--color"], False),
            ("exec", ["--color=always"], False),
            ("exec", ["--color=always", "-w"], True),
            ("exec", ["--a=1"], True),
            ("exec", ["--z=1"], True),
            ("exec", ["--stream=1"], True),
            ("run", ["--if-present"], False),
            ("run", ["--if-present", "-w"], True),
            ("pack", ["x"], True),
            ("pack", ["--"], True),
            ("pack", ["--pack-destination", "out"], False),
            ("pack", ["--pack-destination", "out", "-w"], True),
            ("pack", ["--out=x.tgz"], False),
            ("pack", ["--dry-run=1"], True),
        ):
            with self.subTest(verb=verb, words=words):
                self.assertEqual(MODULE.pnpm_slot_is_unplaced(verb, words), unplaced)

    def test_workspace_packages(self) -> None:
        def found(yaml: str | bytes | None, packages: dict[str, object], dirs: tuple[str, ...] = ()):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if yaml is not None:
                    self.write(root / "pnpm-workspace.yaml", yaml)
                for folder, name in packages.items():
                    if isinstance(name, str) and name.startswith("raw:"):
                        self.write(root / folder / "package.json", name[4:])
                    else:
                        self.package(root / folder, name)
                for folder in dirs:
                    (root / folder).mkdir(parents=True)
                result = MODULE.workspace_packages(root)
                if result is None:
                    return None
                return [(folder.relative_to(root).as_posix(), name) for folder, name in result]

        for yaml, packages, dirs, expected in (
            (None, {}, (), None),
            (b"packages:\n  - \xff\n", {}, (), None),
            # Items before the list are no packages.
            ("  - x\npackages:\n  - a\n", {"x": "x", "a": "a"}, (), [("a", "a")]),
            ("packages:\n  - a-b # note\n", {"a-b": "ab"}, (), [("a-b", "ab")]),
            ("packages:\n  - 'a'\n  - \"b\"\n", {"a": "a", "b": "b"}, (), [("a", "a"), ("b", "b")]),
            # A top-level key ends the list; a blank or an indented line does not.
            ("packages:\n  - a\nother:\n  - b\n", {"a": "a", "b": "b"}, (), [("a", "a")]),
            ("packages:\n  - a\n\n  - b\n", {"a": "a", "b": "b"}, (), [("a", "a"), ("b", "b")]),
            ("packages:\n  - a\n  # c\n  - b\n", {"a": "a", "b": "b"}, (), [("a", "a"), ("b", "b")]),
            ("packages:\n  - a\n# c\n  - b\n", {"a": "a", "b": "b"}, (), [("a", "a"), ("b", "b")]),
            # Patterns this reading does not follow.
            ("packages:\n  - '!a'\n", {"a": "a"}, (), None),
            ("packages:\n  - x/y*/z\n", {}, (), None),
            ("packages:\n  - x*/y/z\n", {}, (), None),
            ("packages:\n  - ../x\n", {}, (), None),
            ("packages:\n  - a/b*\n", {}, (), None),
            # `*` lists the folder; a name sorting below `*` is a folder.
            ("packages:\n  - a/b/*\n", {"a/b/c": "c", "a/d": "d"}, ("a/b/e",), [("a/b/c", "c")]),
            ("packages:\n  - '%p'\n", {"other": "o"}, (), []),
            ("packages:\n  - missing/*\n  - b\n", {"b": "b"}, (), [("b", "b")]),
            ("packages:\n  - a\n  - b\n  - c\n  - d\n", {"a": "raw:[]", "b": "raw:{", "c": None, "d": "d"}, (), [("d", "d")]),
        ):
            with self.subTest(yaml=yaml):
                self.assertEqual(found(yaml, packages, dirs), expected)

    def test_pnpm_folder_unplaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            for args, unplaced in (
                ([], False),
                (["--dir"], False),
                (["pack"], False),
                (["pack", "x", "--dir", "a"], True),
                (["exec", "--dir", "a"], False),
                (["run", "--dir", "a"], False),
                (["-r", "pack", "--dir", "a"], True),
                (["--color", "pack", "-C", "x"], True),
                (["--reporter=x", "pack", "--dir=a"], True),
                (["--reporter", "silent", "pack", "--dir", "a"], True),
                (["--reporter", "pack", "--dir", "a"], False),
                (["--dir", "missing", "pack"], True),
                (["--dir", "sub", "exec", "-w"], True),
                (["--dir", "sub", "exec", "x"], False),
                (["--dir", "sub", "pack"], False),
            ):
                with self.subTest(args=args):
                    self.assertEqual(MODULE.pnpm_folder_unplaced(args, root), unplaced)

    def test_pnpm_selected_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "sub").mkdir()
            self.package(root / "pkg", "pkg")
            self.write(root / "pnpm-workspace.yaml", "packages:\n  - packages/*\n")
            for folder, name in (
                ("server", "@app/server"), ("web", "web"), ("space", "a b"), ("deep", "@s/a/b"),
                ("bare", "@foo"), ("empty", "@e/"), ("twin1", "twin"), ("twin2", "twin"),
            ):
                self.package(root / "packages" / folder, name)
            sub, pkg = root / "sub", root / "pkg"
            web, server = root / "packages/web", root / "packages/server"
            unplaced = MODULE.PNPM_UNPLACED
            brace = MODULE.ShellWord("{./a", (True, False, False, False))
            for args, expected in (
                ([], None),
                (["exec", "x"], None),
                (["--dir", "sub", "exec", "x"], (sub, 2)),
                (["--dir=sub", "exec", "x"], (sub, 1)),
                (["-C", "sub", "run", "s"], (sub, 2)),
                (["--dir", "sub", "pack"], (sub, 2)),
                (["--dir", "{./sub}", "exec", "x"], (sub, 2)),
                (["--dir", "sub", "exec", "--reporter", "silent", "x"], (sub, 2)),
                (["--dir", "sub", "exec", "--", "-w"], (sub, 2)),
                (["--dir", "sub", "exec", "-w"], unplaced),
                (["--dir=sub", "exec", "-w"], unplaced),
                # No subcommand, no value, a second selector, another option.
                (["-C"], None),
                (["--dir"], None),
                (["--dir", "sub"], None),
                (["--dir", "sub", "build"], None),
                (["--dir=", "sub", "exec"], None),
                (["--dir", "", "exec"], None),
                (["--dir", "sub", "--dir", "sub", "exec"], None),
                (["--dir", "sub", "-F", "web", "exec"], None),
                (["--dir", "sub", "-r", "exec"], None),
                (["-r", "--dir", "sub", "exec"], None),
                (["-Csub", "exec"], None),
                (["--dirx=sub", "exec"], None),
                (["-C=sub", "exec"], None),
                (["--dir", "missing", "exec"], None),
                (["--dir", "$x", "exec"], None),
                (["--dir", "{./su*}", "exec"], None),
                (["--dir", brace, "exec", "x"], None),
                # `--filter` by path needs a package there.
                (["--filter", "./pkg", "exec", "x"], (pkg, 2)),
                (["--filter={./pkg}", "exec", "x"], (pkg, 1)),
                (["--filter", "./pkg", "run", "s"], (pkg, 2)),
                (["--filter=./pkg", "exec", "-w"], unplaced),
                (["-F", "./sub", "exec", "x"], None),
                (["--filter", "./pkg", "pack"], None),
                (["-F", "./pkg", "pack"], None),
                # `--filter` by one package's name, with or without its scope.
                (["--filter", "web", "exec", "x"], (web, 2)),
                (["-F", "web", "run", "s"], (web, 2)),
                (["--filter", "server", "run", "s"], (server, 2)),
                (["--filter", "@app/server", "exec", "x"], (server, 2)),
                (["--filter=web", "exec", "-w"], unplaced),
                (["-F", "web", "exec", "-w"], unplaced),
                (["--filter", "web", "pack"], None),
                (["--filter", "a b", "exec", "x"], None),
                (["--filter", "-x", "exec", "x"], None),
                (["--filter", ".web", "exec", "x"], None),
                (["--filter", "b", "exec", "x"], None),
                (["--filter", "x", "exec", "y"], None),
                (["--filter", "twin", "exec", "y"], None),
                (["--filter=", "exec", "x"], None),
            ):
                with self.subTest(args=args):
                    self.assertEqual(MODULE.pnpm_selected_directory(args, root), expected)
        with tempfile.TemporaryDirectory() as tmp:
            # No workspace above: a name selects nothing.
            self.assertIsNone(MODULE.pnpm_selected_directory(["--filter", "web", "exec", "x"], Path(tmp)))

    def test_pariksha_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.write(
                root / "pariksha/package.json",
                json.dumps({"name": MODULE.PARIKSHA_PACKAGE, "bin": {"pariksha": "./dist/cli.js"}}),
            )
            for name in ("pariksha/src/cli.ts", "pariksha/dist/cli.js", "pariksha/other.ts",
                         "other/src/cli.ts", "noname/src/cli.ts", "dirpkg/cli.js",
                         "badjson/cli.js", "badbytes/cli.js", "loose/cli.js"):
                self.write(root / name, "")
            self.package(root / "other", "@a/x")
            self.write(root / "noname/package.json", "{}")
            (root / "dirpkg/package.json").mkdir()
            self.write(root / "badjson/package.json", "{")
            self.write(root / "badbytes/package.json", b"\xff")
            for script, cli in (
                ("pariksha/src/cli.ts", True),
                ("pariksha/dist/cli.js", True),
                ("pariksha/other.ts", False),
                ("pariksha", False),
                ("other/src/cli.ts", False),
                ("noname/src/cli.ts", False),
                ("dirpkg/cli.js", False),
                ("badjson/cli.js", False),
                ("badbytes/cli.js", False),
                ("loose/cli.js", False),
                ("missing.js", False),
                ("$x", False),
                ("", False),
            ):
                with self.subTest(script=script):
                    self.assertIs(MODULE.pariksha_cli_file(script, root), cli)
            cli = "pariksha/src/cli.ts"
            for words, values in (
                (["pariksha", "boundary", "--root", "."], {3}),
                (["node", cli, "boundary", "--root", "."], {4}),
                (["pariksha", "own-provenance", "--config", "c", "--root", "r"], {3, 5}),
                (["pariksha", "boundary", "--root", "a", "--deny", "b"], {3, 5}),
                # Names sorting above `pariksha`, between `node` and it, and
                # below `node`.
                (["zzz", "boundary", "--root", "."], set()),
                (["abc", cli, "boundary", "--root", "."], set()),
                (["npx", cli, "boundary", "--root", "."], set()),
                (["node", "other/src/cli.ts", "boundary", "--root", "."], set()),
                ([], set()),
                (["node"], set()),
                (["node", cli], set()),
                (["pariksha"], set()),
                (["pariksha", "boundary"], set()),
                (["pariksha", "lint", "--root", "."], set()),
                (["pariksha", "boundary", "--root"], set()),
                (["pariksha", "boundary", "--root", "$x"], set()),
                (["pariksha", "boundary", "--root", "-a"], set()),
                (["pariksha", "boundary", "--root", "a", "--deny", "-b"], set()),
                (["pariksha", "boundary", "--root", "-a", "--deny", "b"], set()),
                (["pariksha", "boundary", "--config", "a"], set()),
                (["pariksha", "boundary", "--root", "a", "--root"], set()),
            ):
                with self.subTest(words=words):
                    self.assertEqual(MODULE.pariksha_read_values(words, root), frozenset(values))

    def test_generic_mutation_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "sub"
            sub.mkdir()
            for name, args, kwargs, expected in (
                # The selected folder's words, and the selector's own.
                ("pnpm", ["--dir=./sub", "exec", "./tool", "a/b"], {}, [sub, sub / "tool", sub / "a/b"]),
                ("pnpm", ["--dir", "sub", "exec", "--", "pariksha", "boundary", "--root", ".."], {}, []),
                ("pnpm", ["--dir", "sub", "exec", "pariksha", "boundary", "--root", ".."], {}, []),
                ("pnpm", ["--dir", "sub", "exec", "+x", "pariksha", "boundary", "--root", ".."], {}, [root]),
                ("pnpm", ["--dir", "sub", "exec", "--", "+x", "pariksha", "boundary", "--root", ".."], {}, [root]),
                ("pnpm", ["--dir", "sub", "run", "pariksha", "boundary", "--root", ".."], {}, [root]),
                ("pnpm", ["--dir", "sub", "run", "x"], {}, []),
                ("pnpm", ["--dir", "sub", "pack"], {}, [sub]),
                ("pnpm", ["--dir", "sub", "exec"], {}, []),
                ("pnpm", ["--dir", "sub", "exec", "--"], {}, []),
                ("pnpm", ["--dir", "sub", "exec", "-w"], {}, None),
                ("pnpm", ["--dir", "sub", "exec", "./a/$x"], {}, None),
                # Only pnpm selects a folder.
                ("yarn", ["--dir", "sub", "exec", "x/y"], {}, [root / "x/y"]),
                ("npm", ["--dir", "sub", "exec", "x/y"], {}, [root / "x/y"]),
                ("pnpm", ["pack", "--dir", "x"], {}, None),
                ("yarn", ["pack", "--dir", "x"], {}, []),
                ("npm", ["pack", "--dir", "x"], {}, []),
                # Turbo's filters, under `turbo run` and `pnpm turbo run` only.
                ("turbo", ["run", "build", "--filter=./a"], {}, []),
                ("turbo", ["run", "--filter=./a", "./b"], {}, [root / "b"]),
                ("turbo", ["run", "./x"], {}, [root / "x"]),
                ("turbo", ["build", "--filter=./a"], {}, [root / "a"]),
                ("turbo", ["zz", "--filter=./a"], {}, [root / "a"]),
                ("turbo", ["a", "--filter=./x"], {}, [root / "x"]),
                ("yarn", ["run", "--filter=./a"], {}, [root / "a"]),
                ("npm", ["run", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["run", "x", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["turbo", "run", "--filter=./a"], {}, []),
                ("pnpm", ["turbo", "run", "x", "--filter=./a", "./b"], {}, [root / "b"]),
                ("npm", ["turbo", "run", "--filter=./a"], {}, [root / "a"]),
                ("yarn", ["turbo", "run", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["x", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["turbo", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["turbo", "zz", "--filter=./a"], {}, [root / "a"]),
                ("pnpm", ["turbo", "a", "--filter=./x"], {}, [root / "x"]),
                # A reading pariksha check's values; the program word.
                ("pnpm", ["exec", "pariksha", "boundary", "--root", "a/b", "--deny", "c/d"], {}, []),
                ("pnpm", ["exec", "./tool", "a/b"], {}, [root / "a/b"]),
                ("x", ["./tool", "a/b"], {}, [root / "tool", root / "a/b"]),
                # Expansions and attached options.
                ("x", ["--x=$y"], {}, None),
                ("x", ["$y"], {}, None),
                ("x", ["-$y"], {}, []),
                ("x", ["-o/tmp/x"], {}, None),
                ("x", ["--o=./x"], {}, [root / "x"]),
                ("x", ["a/~b"], {"read_namespaces": (root,)}, None),
                ("x", ["a/~b"], {}, None),
                ("x", ["./a", "./b/c"], {"read_namespaces": (root / "b",)}, [root / "a"]),
                ("x", ["./a", "./b/c"], {}, [root / "a", root / "b/c"]),
            ):
                with self.subTest(name=name, args=args):
                    self.assertEqual(MODULE.generic_mutation_paths(name, args, root, **kwargs), expected)

    def test_runner_runs_shell_program(self) -> None:
        for name, args, shell in (
            ("foo", ["x"], False),
            ("foo", ["sh", "-c", "x"], True),
            ("npm", ["exec", "-c", "x"], True),
            ("npm", ["-y", "exec", "-c", "x"], True),
            ("npm", ["run", "-c", "y"], False),
            ("npm", ["x", "-c", "y"], True),
            ("pnpm", ["exec", "-c", "x"], True),
            ("pnpm", ["dlx", "x"], False),
            ("yarn", ["exec", "x"], True),
            ("yarn", ["x"], False),
            ("npx", [], False),
            ("npx", ["--", "-c"], False),
            ("npx", ["vitest", "-c", "f"], False),
            ("npx", ["-c", "x"], True),
            # `-` alone is a bare word; one sorting below `--` is an option.
            ("npx", ["-"], False),
            ("npx", ["-!"], True),
            ("mise", ["exec", "-", "-c", "x"], True),
            ("mise", ["exec", "node@20", "-c", "x"], True),
            ("mise", ["exec", "node@20"], False),
            # Values, spaced and attached.
            ("npx", ["--package"], False),
            ("npx", ["--package", "-c"], False),
            ("npx", ["--package", "x", "-c", "y"], True),
            ("npx", ["--package=x", "-c", "y"], True),
            ("npx", ["--package=x"], False),
            # Flags and clusters of them.
            ("npx", ["-y", "-c", "x"], True),
            ("npx", ["-y"], False),
            ("npx", ["-x"], True),
            ("npx", ["-z"], True),
            ("npx", ["-zy"], True),
            ("npx", ["-yz"], True),
            ("npx", ["-yy"], False),
            ("npx", ["-yy", "-c", "x"], True),
            ("npx", ["-=x"], True),
            ("npx", ["--yy"], True),
            ("npx", ["-y-"], True),
            ("pnpm", ["exec", "-rw", "x"], False),
            ("pnpm", ["exec", "-rw", "-c", "x"], True),
        ):
            with self.subTest(name=name, args=args):
                self.assertIs(MODULE.runner_runs_shell_program(name, args), shell)

    def test_runner_interpreter_and_verb(self) -> None:
        node, python = MODULE.NODE_OPTIONS, MODULE.PYTHON_OPTIONS
        for word, table in (
            ("node", node),
            ("node@20", node),
            ("/usr/bin/node", node),
            ("@x/node", node),
            ("tsx@4", node),
            ("python3.12", python),
            ("python@3", python),
            ("", None),
            ("x/", None),
            ("@node", None),
            ("n@ode", None),
            ("nodex", None),
            ("onode", None),
        ):
            with self.subTest(word=word):
                self.assertIs(MODULE.runner_interpreter(word), table)
        for name, args, verb in (
            ("pnpm", ["--dir", "x", "add"], 2),
            ("yarn", ["--dir", "x", "add"], None),
            ("bun", ["--dir", "x", "add"], None),
            ("yarn", ["add"], 0),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(MODULE.runner_verb_index(name, args), verb)


class AwkProgramAndGhTest(CompilesCleanly):
    def test_awk_programs(self) -> None:
        for program, read_only in (
            ("", True),
            ("NR==1", True),
            ('"a"', True),
            ('"a\\"b"', True),
            ('"a\\\nb"', True),
            ('"a\nb"', False),
            ('"a', False),
            ('"a\\', False),
            ("# c > x\nNR", True),
            ("x # c", True),
            (" \t\rNR", True),
            ("/a/", True),
            ("/a\\/b/", True),
            ("/[/]/", True),
            ("/[]/]/", True),
            ("/[/", False),
            ("/a\nb/", False),
            ("/a", False),
            ("a / b / c", True),
            ("(a) / b", True),
            ("x[1] / 2", True),
            ("print /a/", True),
            ("system(\"ls\")", False),
            ("systemx", True),
            ("_x", True),
            ("x2y", True),
            ("1.5e3", True),
            (".5", True),
            ("a.b", True),
            ("@load", False),
            ("`", False),
            ("\\", False),
            ("a || b", True),
            ("a | b", False),
            ("a|", False),
            ("print 1 > \"f\"", False),
            ("print 1 >> \"f\"", False),
            ("printf \"%s\" > \"f\"", False),
            ("{print 1} {x > 1}", True),
            ("print 1; x > 1", True),
            ("print 1\nx > 1", True),
            ("x > 1", True),
            ("x++ / 2", True),
            ("++x / 2 /", True),
            ("x-- / 2", True),
            ("a - -b", True),
            ("(a)", True),
            ("((a)", False),
            ("(a))", False),
            (")(", False),
            ("{a}", True),
            ("{{a}", False),
            ("{a}}", False),
            ("}{", False),
            ("print (1 > 2)", False),
        ):
            with self.subTest(program=program):
                self.assertIs(MODULE.awk_program_is_read_only(program), read_only)

    def test_gh(self) -> None:
        for args, read_only in (
            (["--version"], True),
            (["auth", "status"], True),
            (["status"], True),
            (["issue", "view"], True),
            (["issue", "view", "1"], True),
            (["issue", "create"], False),
            (["issue"], False),
            (["issue", "view", "--web"], False),
            (["pr", "list", "-w"], False),
            (["abc", "x"], False),
            (["api", "x"], True),
            (["zzz", "x"], False),
        ):
            with self.subTest(gh=args):
                self.assertIs(MODULE.gh_is_read_only(args), read_only)
        for args, read_only in (
            (["repos/o/r"], True),
            ([], False),
            (["a", "b"], False),
            (["-H", "x", "repos/o/r"], True),
            (["-H"], False),
            (["--header=x", "repos/o/r"], True),
            (["--bogus=x", "repos/o/r"], False),
            (["--paginate", "repos/o/r"], True),
            (["-X", "GET", "repos/o/r"], True),
            (["-X", "get", "repos/o/r"], True),
            (["-X", "POST", "repos/o/r"], False),
            (["-X", "DELETE", "repos/o/r"], False),
            (["-X"], False),
            (["--method=GET", "repos/o/r"], True),
            (["--method=PATCH", "repos/o/r"], False),
            (["--method", "GET", "repos/o/r"], True),
            (["-f", "a=1", "repos/o/r"], False),
            (["-f"], False),
            (["-x", "repos/o/r"], False),
            (["graphql", "-f", "query=query"], True),
            (["graphql", "-F", "query=query", "-F", "n=1"], True),
            (["graphql", "-f", "query=mutation { x }"], False),
            (["graphql", "-f", "query={ x }", "-f", "query={ y }"], False),
            (["graphql", "-f", "n=1"], False),
        ):
            with self.subTest(api=args):
                self.assertIs(MODULE.gh_api_is_read_only(args), read_only)

    def test_awk_tokens_after_operands(self) -> None:
        for program, read_only in (
            ('"a" / 2', True),
            ("# c\nsystem", False),
            ("/a/ / 2", True),
            ("x |1", False),
            ("(1", False),
            ("a|~b", False),
            ("a||(b)", True),
            ("a || /)/", True),
            ("print 1;; x > 1", True),
            ("a +/)/", True),
            ("a - /)/", True),
            ("((a))", True),
            ("{{a}}", True),
            ("{print 1} x > 1", True),
        ):
            with self.subTest(program=program):
                self.assertIs(MODULE.awk_program_is_read_only(program), read_only)
        self.assertIs(MODULE.gh_api_is_read_only(["-f", "query=query x", "graphql"]), True)


class MutationDirectoriesAndReadInputTest(CompilesCleanly):
    """`mutation_directories` and `read_input`, issue #536."""

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "sub").mkdir()
        (self.root / "repo").mkdir()
        git(self.root / "repo", "init", "-q")

    def directories(self, command: str, cwd: str = "", **options) -> list[str] | None:
        """The folders, relative to the temporary root."""

        found = MODULE.mutation_directories(command, self.root / cwd, **options)
        if found is None:
            return None
        return [path.relative_to(self.root).as_posix() for path in found]

    def test_where_each_segment_writes(self) -> None:
        for command, cwd, expected in (
            ("touch f", "", [".", "f"]),
            ("cat f || true", "", []),
            # The program's own folder must be its name: `x/` sorts after it.
            ("x/touch f", "", None),
            # A loop navigates under the fail-closed rule, its word quoted too.
            ("while 'true'; do cd sub; done", "", None),
            ("while true; do cd sub; done", "", None),
            # A shell under `-n` runs nothing; the line goes on after it.
            ("bash -n y && touch f", "", [".", "f"]),
            ("bash -c 'touch f'", "", [".", "f"]),
            # A loop's value reads `git log $b` as `git log main`.
            ("for b in main; do git log $b; done", "repo", []),
            # Read-only `ls` passes through a link made before it; `cd` does not.
            ("ln -s sub link && ls link", "", [".", "link", "link/sub", "sub"]),
            ("ln -s sub link && cat link/x", "", [".", "link", "link/sub", "sub"]),
            ("ln -s sub link && cd link", "", None),
            # A `git -C` after the first word, for names below and above `git`;
            # git itself and wrapped commands are judged elsewhere.
            ("cp git -C d", "repo", None),
            ("touch git -C x", "repo", None),
            ("git add git -C x", "repo", ["repo"]),
            ("env touch git -C x", "repo", ["repo", "repo/git", "repo/x"]),
            # `cd <dir>` and `cd -- <dir>` move; every other form fails closed.
            ("cd sub && touch f", "", ["sub", "sub/f"]),
            ("cd -- sub && touch f", "", ["sub", "sub/f"]),
            ("cd +x && touch f", "", ["+x", "+x/f"]),
            ("cd -- -- && touch f", "", ["--", "--/f"]),
            ("cd && touch f", "", None),
            ("cd -- && touch f", "", None),
            ("cd a b && touch f", "", None),
            ("cd + b && touch f", "", None),
            ("cd -- a b && touch f", "", None),
            # git with no verb, before and after `-C`.
            ("git", "", []),
            ("git -C sub", "", []),
            # Only the program word's markers fail closed here.
            ('git commit -m "a$x"', "repo", ["repo"]),
            # A wrapped read-only command is still read-only, unless it is adb.
            ("env [ -f x ]", "", []),
            ("env adb devices", "", ["."]),
            ("TMPDIR=sub adb devices", "", ["sub", "."]),
            ("TMPDIR=sub touch f", "", [".", "f"]),
            # What cannot be read or placed fails closed.
            ("touch 'f", "", None),
            ("TMPDIR=", "", None),
            ("git rebase -x 'touch f'", "", None),
            ("git rebase -x 'cd a b'", "repo", None),
            ("cp x~ y", "", None),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.directories(command, cwd), expected)

    def test_nesting_depth(self) -> None:
        once = "bash -c 'touch f'"
        twice = "bash -c \"bash -c 'touch f'\""
        rebase = "git rebase -x 'touch f'"
        rebase_twice = "git rebase -x \"git rebase -x 'touch f'\""
        for command, cwd, depth, expected in (
            ("touch f", "", 8, [".", "f"]),
            ("touch f", "", 9, None),
            (once, "", 7, [".", "f"]),
            (once, "", 8, None),
            (twice, "", 6, [".", "f"]),
            (twice, "", 7, None),
            (rebase, "repo", 7, ["repo", "repo/f", "repo"]),
            (rebase, "repo", 8, None),
            (rebase_twice, "repo", 6, ["repo", "repo/f", "repo", "repo"]),
            (rebase_twice, "repo", 7, None),
        ):
            with self.subTest(command=command, depth=depth):
                self.assertEqual(
                    self.directories(command, cwd, nested_depth=depth), expected
                )

    def test_push_order(self) -> None:
        for command, expected in (
            ("ls | cat", {"wrote": False, "pushed": False, "unordered": True}),
            ("touch f", {"wrote": True, "pushed": False, "unordered": False}),
            ("git push", {"wrote": False, "pushed": True, "unordered": False}),
        ):
            with self.subTest(command=command):
                order = {"wrote": False, "pushed": False, "unordered": False}
                self.directories(command, push_order=order)
                self.assertEqual(order, expected)
        # A write passes after a push, and not beside one (`git push & touch f`).
        for unordered, expected in ((False, [".", "f"]), (True, None)):
            with self.subTest(unordered=unordered):
                order = {"wrote": False, "pushed": True, "unordered": unordered}
                self.assertEqual(self.directories("touch f", push_order=order), expected)

    def test_collected_segments(self) -> None:
        repo = self.root / "repo"
        for command, cwd, expected in (
            ("X=1 touch a b", "", [(("touch", "a", "b"), self.root, ("X=1",), True)]),
            (
                "touch a; touch b",
                "",
                [
                    (("touch", "a"), self.root, (), False),
                    (("touch", "b"), self.root, (), False),
                ],
            ),
            (
                "git rebase -x 'touch f'",
                "repo",
                [
                    (("touch", "f"), repo, (), False),
                    (("git", "rebase", "-x", "touch f"), repo, (), True),
                ],
            ),
        ):
            with self.subTest(command=command):
                collected: list = []
                self.directories(command, cwd, collected=collected)
                self.assertEqual(collected, expected)

    def test_read_input_checks_each_field(self) -> None:
        for payload, denied in (
            ({"cwd": "/x", "tool_name": "Bash", "tool_input": {}}, False),
            ({}, False),
            ({"cwd": 1}, True),
            ({"tool_name": 1}, True),
            ({"tool_input": "x"}, True),
        ):
            with self.subTest(payload=payload):
                stdin = io.StringIO(json.dumps(payload))
                with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stderr(
                    io.StringIO()
                ):
                    if denied:
                        with self.assertRaises(SystemExit):
                            MODULE.read_input()
                    else:
                        self.assertEqual(MODULE.read_input(), payload)


class ShellBindingsAndPositionalsTest(CompilesCleanly):
    @staticmethod
    def words(text: str) -> list[str]:
        segments = MODULE.split_commands(text)
        assert segments is not None
        return segments[0]

    def test_gh_api_graphql(self) -> None:
        def quoted(text: str) -> str:
            # Quoted braces are no brace expansion.
            return self.words(f"x '{text}'")[1]

        for args, read_only in (
            (["-H", "x"], False),
            (["a", "-f", "query=query viewer"], False),
            (["zzz", "-f", "query=query viewer"], False),
            (["graphql", "-f", "query=query viewer"], True),
            (["graphql", "-f", quoted("query={ viewer }")], True),
            (["graphql", "-f", quoted("query=  { viewer }")], True),
            (["graphql", "-f", quoted("query={ viewer }"), "-f", "n=1"], True),
            (["graphql", "-f", "query=viewer"], False),
            (["graphql", "-f", quoted("query={ viewer }=mutation")], False),
            (["graphql", "-f", quoted("query={ subscription }")], False),
            (["graphql", "-f", "query=query viewer", "-f", "1=2"], False),
            (["graphql", "-f", "query=query viewer", "-f", "n=$x"], False),
            (["graphql", "-f", "query=query viewer($x)"], False),
            (["graphql", "-f", "n=1"], False),
            (["graphql", "-f", "query=query a", "-f", "query=query b"], False),
        ):
            with self.subTest(api=args):
                self.assertIs(MODULE.gh_api_is_read_only(args), read_only)

    def test_shell_is_read_only(self) -> None:
        def nest(levels: int) -> str:
            command = "echo x"
            for _ in range(levels):
                command = f"echo $({command})"
            return command

        for command, read_only in (
            (nest(8), True),
            (nest(9), False),
            ("echo curl", True),
            ("echo curl HOME=x", False),
            ("echo claude", True),
            ("echo claude BUN_OPTIONS=x", False),
        ):
            with self.subTest(command=command):
                self.assertIs(MODULE.shell_is_read_only(command), read_only)

    def test_without_control_words(self) -> None:
        self.assertEqual(MODULE.without_control_words([""]), [""])
        self.assertEqual(MODULE.without_control_words([]), [])
        self.assertIsNone(MODULE.without_control_words(["!", "x"]))
        self.assertEqual(MODULE.without_control_words(self.words("! x")), ["x"])
        self.assertEqual(MODULE.without_control_words(self.words("do then x y")), ["x", "y"])
        self.assertIsNone(MODULE.without_control_words(self.words('"do" x')))

    def test_update_bindings(self) -> None:
        for text, before, after in (
            ("read x in a", {"REPLY": ("a",)}, {}),
            ("echo x in a", {}, {}),
            ("zzz", {"REPLY": ("a",)}, {"REPLY": ("a",)}),
            ("echo read", {"REPLY": ("a",)}, {"REPLY": ("a",)}),
            ("read", {"REPLY": ("a",)}, {}),
            ("x=1 echo", {"x": ("a",)}, {}),
            ("unset x", {"x": ("a",), "y": ("b",)}, {"y": ("b",)}),
            ("for x in a b", {}, {"x": ("a", "b")}),
            ("for x in", {"x": ("a",)}, {}),
            ("for x", {"x": ("a",)}, {}),
            ("for x in a $y", {"x": ("a",)}, {}),
            ("for x in 'a b'", {"x": ("a",)}, {}),
        ):
            with self.subTest(text=text):
                bindings = dict(before)
                MODULE.update_bindings(self.words(text), bindings)
                self.assertEqual(bindings, after)
        bindings = {"x": ("a",)}
        MODULE.update_bindings([], bindings)
        self.assertEqual(bindings, {"x": ("a",)})

    def test_bound_variants(self) -> None:
        word = MODULE.ShellWord
        self.assertEqual(MODULE.bound_variants(["$x"], {}), [["$x"]])
        self.assertEqual(MODULE.bound_variants(["$y"], {"x": ("a",)}), [["$y"]])
        self.assertEqual(
            MODULE.bound_variants(["$y $x"], {"x": ("a", "b")}), [["$y $x"], ["$y $x"]]
        )
        (variant,) = MODULE.bound_variants([word("$y$x", (False,) * 4)], {"x": ("a",)})
        self.assertEqual(variant, ["$ya"])
        self.assertEqual(variant[0].protected, (False, False, True))
        (variant,) = MODULE.bound_variants([word("${x}.", (False,) * 5)], {"x": ("ab",)})
        self.assertEqual(variant, ["ab."])
        self.assertEqual(variant[0].protected, (True, True, False))
        self.assertEqual(
            MODULE.bound_variants([word("$x", (True, False))], {"x": ("a",)}), [["$x"]]
        )
        eight = tuple("abcdefgh")
        self.assertEqual(len(MODULE.bound_variants(["$a$b"], {"a": eight, "b": eight})), 64)
        self.assertIsNone(
            MODULE.bound_variants(["$a$b"], {"a": tuple("abcde"), "b": tuple("abcdefghijklm")})
        )

    def test_expansion_risk_and_globs(self) -> None:
        word = MODULE.ShellWord
        for value, risk in (
            ("x", None),
            ("$x", "split"),
            (word("$x", (False, True)), "quoted"),
            (word("$x#", (False, True, False)), "split"),
            (word("$x!", (False, True, True)), "quoted"),
        ):
            with self.subTest(word=value):
                self.assertEqual(MODULE.expansion_risk(value), risk)
        for value, keeps in (
            ("a*", False),
            (word("", ()), False),
            (word("+*", (False, False)), True),
            (word("-*", (False, False)), False),
            (word("*x*", (True, False, False)), True),
            (word("*x", (False, False)), False),
            (word("a$x", (False, False, False)), False),
        ):
            with self.subTest(glob=value):
                self.assertIs(MODULE.glob_keeps_its_prefix(value), keeps)

    def test_expansions_are_inert(self) -> None:
        word = MODULE.ShellWord
        for name, args, inert in (
            ("adb", ["x"], True),
            ("adb", ["$x"], False),
            ("git", ["x"], True),
            ("git", ["+", "$x"], False),
            ("git", ["--", "$x"], True),
            ("cp", ["--", "$x"], False),
            ("git", [word("--", (True, True)), "$x"], True),
            ("git", [word("$x", (False, True))], False),
            ("git", [word("a$x", (True, False, True))], True),
            ("git", [word("a*", (False, False))], True),
            ("git", [word("$x", (False, False))], False),
        ):
            with self.subTest(name=name, args=args):
                self.assertIs(MODULE.expansions_are_inert(name, args), inert)

    def test_command_positionals(self) -> None:
        def parse(args: list[str]) -> tuple[list[str], str | None] | None:
            return MODULE.command_positionals(
                args,
                value_options={"-S", "--suffix"},
                target_options={"-t", "--target-directory"},
            )

        for args, parsed in (
            ([], ([], None)),
            (["a", "b"], (["a", "b"], None)),
            (["+x", "a"], (["+x", "a"], None)),
            (["--", "--", "-x"], (["--", "-x"], None)),
            (["-t", "d", "a"], (["a"], "d")),
            (["a", "-t", "d"], (["a"], "d")),
            (["-t", "--"], ([], "--")),
            (["-t"], None),
            (["--target-directory", "d"], ([], "d")),
            (["--target-directory=d", "a"], (["a"], "d")),
            (["-t=d"], ([], "d")),
            (["-tdir", "a"], (["a"], "dir")),
            (["--target-directoryX", "a"], (["a"], None)),
            (["-x", "a"], (["a"], None)),
            (["-", "a"], (["a"], None)),
            (["-S", "s", "a"], (["a"], None)),
            (["--suffix", "s", "a"], (["a"], None)),
            (["-S"], None),
            (["-Ss", "a"], (["a"], None)),
            (["--suffix=s", "a"], (["a"], None)),
            (["-S=1", "a"], (["a"], None)),
        ):
            with self.subTest(args=args):
                self.assertEqual(parse(args), parsed)
        self.assertEqual(MODULE.command_positionals(["-t", "a"]), (["a"], None))
        self.assertEqual(
            MODULE.command_positionals(["-t", "a"], value_options={"-t"}), ([], None)
        )
        self.assertEqual(
            MODULE.command_positionals(["-t", "a"], target_options={"-t"}), ([], "a")
        )
        protected = MODULE.ShellWord("-td", (False, False, True))
        (_, target) = MODULE.command_positionals([protected], target_options={"-t"})
        self.assertEqual(target.protected, (True,))


class OptionWordsAndLinksTest(CompilesCleanly):
    """`option_words`, `link_location`, `abbreviates`, `link_modes`,
    `link_sources`, `relinked_locations`, `goes_through` and
    `bun_run_is_package_script`, called directly."""

    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name).resolve()

    def test_option_words(self) -> None:
        for args, parsed in (
            ([], (set(), [])),
            (["x", "-a"], ({"a"}, [])),
            (["-a", "--"], ({"a"}, [])),
            (["-a", "-b"], ({"a", "b"}, [])),
            (["-ab"], ({"a", "b"}, [])),
            # `--` ends the options; `+` and `-` are no options.
            (["--", "-x"], (set(), [])),
            (["+", "-x"], ({"x"}, [])),
            (["+x", "-y"], ({"y"}, [])),
            (["-", "-x"], ({"x"}, [])),
            # A long value option takes the next word unless `=` gives it.
            (["--suffix", "-x"], (set(), ["--suffix"])),
            (["--suffix"], (set(), ["--suffix"])),
            (["--suffix", "v", "-x"], ({"x"}, ["--suffix"])),
            (["--suffix=s", "-x"], ({"x"}, ["--suffix"])),
            (["--other", "-x"], ({"x"}, ["--other"])),
            (["--other=a=b", "-x"], ({"x"}, ["--other"])),
            (["--=a", "-x"], ({"x"}, ["--"])),
            # A short value option takes the rest of its word, or the next.
            (["-S"], ({"S"}, [])),
            (["-S", "-x"], ({"S"}, [])),
            (["-S", "v", "-x"], ({"S", "x"}, [])),
            (["-Sbak", "-x"], ({"S", "x"}, [])),
            (["-Sv", "-x"], ({"S", "x"}, [])),
            (["-aS", "-x"], ({"a", "S"}, [])),
            (["-aSv", "-x"], ({"a", "S", "x"}, [])),
            (["-abS", "-x"], ({"a", "b", "S"}, [])),
            (["-abSv", "-x"], ({"a", "b", "S", "x"}, [])),
            (["-abcS", "-x"], ({"a", "b", "c", "S"}, [])),
            (["-t", "-x", "y"], ({"t"}, [])),
        ):
            with self.subTest(args=args):
                self.assertEqual(MODULE.option_words(args, MODULE.LINK_VALUE_OPTIONS), parsed)

    def test_link_location(self) -> None:
        cwd = self.cwd
        for raw, place in (
            ("x", cwd / "x"),
            ("a/b", cwd / "a" / "b"),
            ("a/../b", cwd / "b"),
            ("/x", Path("/x").resolve()),
            (".", MODULE.NOT_AN_ENTRY),
            ("..", MODULE.NOT_AN_ENTRY),
            ("a/..", MODULE.NOT_AN_ENTRY),
            ("/", MODULE.NOT_AN_ENTRY),
            ("", MODULE.NOT_AN_ENTRY),
            ("x~", None),
            ("$x", None),
            ("a*", None),
            ("-/x", None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(MODULE.link_location(raw, cwd), place)

    def test_abbreviates(self) -> None:
        for longs, named in (
            ([], False),
            (["--"], False),
            (["--s"], True),
            (["--sy"], True),
            (["--symbolic"], True),
            (["--x"], False),
            (["--x", "--sym"], True),
        ):
            with self.subTest(longs=longs):
                self.assertIs(MODULE.abbreviates(longs, "--symbolic"), named)

    def test_link_modes(self) -> None:
        for name, args, modes in (
            ("ln", [], {"hard"}),
            ("ln", ["-s"], {"symbolic"}),
            ("ln", ["-l"], {"hard"}),
            ("ln", ["--rel"], {"hard", "relative"}),
            ("ln", ["-r", "--sym"], {"symbolic", "relative"}),
            ("cp", [], set()),
            ("cp", ["-r"], set()),
            ("cp", ["-s"], {"symbolic"}),
            ("cp", ["-l"], {"hard"}),
            ("cp", ["--link", "--symbolic-link"], {"hard", "symbolic"}),
            ("mv", ["-s"], set()),
            ("lz", ["-s"], set()),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(MODULE.link_modes(name, args), modes)

    def test_link_sources(self) -> None:
        cwd = self.cwd
        for positionals, target, modes, sources in (
            # The last operand is the link, unless `-t` names its folder.
            (["a", "b", "c"], None, {"hard"}, [cwd / "a", cwd / "b"]),
            (["a", "b"], None, {"hard"}, [cwd / "a"]),
            (["a"], None, {"hard"}, [cwd / "a"]),
            (["a", "b"], "d", {"hard"}, [cwd / "a", cwd / "b"]),
            (["a", "b", "c"], "d", {"hard"}, [cwd / "a", cwd / "b", cwd / "c"]),
            ([], None, {"hard"}, []),
            (["a"], None, set(), []),
            # A symbolic link's operand reads from where the link lands.
            (
                ["a", "b", "d"],
                None,
                {"symbolic"},
                [cwd / "d" / "a", cwd / "a", cwd / "d" / "b", cwd / "b"],
            ),
            (["a", "d"], None, {"symbolic"}, [cwd / "d" / "a", cwd / "a"]),
            (["a"], None, {"symbolic"}, [cwd / "a"]),
            (["a"], ".", {"symbolic"}, [cwd / "a"]),
            (["a"], "sub/d", {"symbolic"}, [cwd / "sub" / "d" / "a", cwd / "sub" / "a"]),
            (["a", "b"], "sub/d", {"symbolic"}, [
                cwd / "sub" / "d" / "a", cwd / "sub" / "a", cwd / "sub" / "d" / "b", cwd / "sub" / "b",
            ]),
            (["a"], "-", {"symbolic"}, None),
            (["a", "-"], None, {"symbolic"}, None),
            (["a", "x~"], None, {"symbolic"}, None),
            (["$a", "d"], None, {"hard"}, None),
            ([""], None, {"hard"}, None),
            (["a", "d"], None, {"hard", "symbolic"}, [cwd / "a", cwd / "d" / "a"]),
        ):
            with self.subTest(positionals=positionals, target=target, modes=modes):
                self.assertEqual(MODULE.link_sources(positionals, target, cwd, modes), sources)

    def test_relinked_locations(self) -> None:
        cwd = self.cwd
        (cwd / "f").write_text("x", encoding="utf-8")
        (cwd / "dir").mkdir()
        (cwd / "link").symlink_to("f")
        for words, locations in (
            (["rm", "a"], []),
            # `ln` always counts: the last operand, and each name in it.
            (["ln", "a"], [cwd / "a"]),
            (["ln", "a", "b"], [cwd / "b", cwd / "b" / "a"]),
            (["/bin/ln", "a", "b"], [cwd / "b", cwd / "b" / "a"]),
            (["ln", "a", "b", "c"], [cwd / "c", cwd / "c" / "a", cwd / "c" / "b"]),
            (["ln", "-t", "d", "a"], [cwd / "d" / "a"]),
            (["ln", "-t", "d", "a", "b"], [cwd / "d" / "a", cwd / "d" / "b"]),
            (["ln", "-s", ".."], []),
            (["ln", "x", "."], [cwd / "x"]),
            (["ln", "-t"], None),
            (["ln", "a", "x~"], None),
            # `cp` counts when it links, copies a tree or keeps links.
            (["cp", "f", "g"], []),
            (["cp", "-R", "f", "g"], [cwd / "g", cwd / "g" / "f"]),
            (["cp", "-l", "f", "g"], [cwd / "g", cwd / "g" / "f"]),
            (["cp", "--rec", "f", "g"], [cwd / "g", cwd / "g" / "f"]),
            (["cp", "--x", "f", "g"], []),
            # `mv` and `cp` count when a source is a symlink or a folder.
            (["mv", "f", "g"], []),
            (["mv", "-d", "f", "g"], []),
            (["mv", "-R", "f", "g"], []),
            (["mv", "--rec", "f", "g"], []),
            (["mv", "/", "g"], []),
            (["mv", "a", "g"], []),
            (["mv", "dir", "g"], [cwd / "g", cwd / "g" / "dir"]),
            (["mv", "link", "g"], [cwd / "g", cwd / "g" / "link"]),
            (["cp", "link", "g"], [cwd / "g", cwd / "g" / "link"]),
            (["mv", "f", "dir", "g"], [cwd / "g", cwd / "g" / "f", cwd / "g" / "dir"]),
            (["mv", "x~", "g"], None),
        ):
            with self.subTest(words=words):
                self.assertEqual(MODULE.relinked_locations(words, cwd), locations)

    def test_goes_through(self) -> None:
        cwd = self.cwd
        for words, relinked, through in (
            (["touch", "a/x"], [cwd / "a"], True),
            (["touch", "a"], [cwd / "a"], True),
            (["touch", "b/x"], [cwd / "a"], False),
            (["touch", "x/../a/y"], [cwd / "a"], True),
            (["touch", ""], [cwd / "a"], False),
            (["touch"], [cwd / "a"], False),
            # The program's own name is no path.
            (["a", "x"], [cwd / "a"], False),
            # An option's value after `=`, only for a word that starts `-`.
            (["touch", "--o=a/x"], [cwd / "a"], True),
            (["touch", "k=a/x"], [cwd / "a"], False),
            (["touch", "--o=a=b/x"], [cwd / "a"], False),
            (["touch", "--o=a=b/x"], [cwd / "a=b"], True),
            # A root is never an entry.
            (["touch", "/"], [Path("/")], False),
            (["touch", "/abs/x"], [Path("/abs")], True),
            (["touch", "$x/a"], [cwd / "a"], False),
        ):
            with self.subTest(words=words, relinked=relinked):
                self.assertIs(MODULE.goes_through(words, cwd, relinked), through)

    def test_bun_run_is_package_script(self) -> None:
        cwd = self.cwd
        names = ("s", "+x", "-x", ".x", "a/b", "a\\b", "-")
        scripts = {name: "true" for name in names}
        scripts["k"] = 1
        (cwd / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")
        for words, script in (
            (["bun", "run", "s"], True),
            (["bun", "run", "s", "x"], True),
            (["bun", "run", "+x"], True),
            (["bun", "run"], False),
            (["bun"], False),
            (["bun", "a", "s"], False),
            (["bun", "x", "s"], False),
            (["npm", "run", "s"], False),
            (["bun", "run", "-"], False),
            (["bun", "run", "-x"], False),
            (["bun", "run", ".x"], False),
            (["bun", "run", "a/b"], False),
            (["bun", "run", "a\\b"], False),
            (["bun", "run", "k"], False),
            (["bun", "run", "missing"], False),
        ):
            with self.subTest(words=words):
                self.assertIs(MODULE.bun_run_is_package_script(words, cwd), script)

    def test_bun_run_reads_only_a_plain_manifest(self) -> None:
        manifest = json.dumps({"scripts": {"s": "true"}})
        for name, write in (
            ("missing", lambda folder: None),
            ("bytes", lambda folder: (folder / "package.json").write_bytes(b'{"\xff": 1}')),
            ("json", lambda folder: (folder / "package.json").write_text("{", encoding="utf-8")),
            ("list", lambda folder: (folder / "package.json").write_text("[]", encoding="utf-8")),
            (
                "symlink",
                lambda folder: (
                    (folder / "real.json").write_text(manifest, encoding="utf-8"),
                    (folder / "package.json").symlink_to("real.json"),
                ),
            ),
        ):
            with self.subTest(manifest=name), tempfile.TemporaryDirectory() as temporary:
                folder = Path(temporary).resolve()
                write(folder)
                self.assertIs(MODULE.bun_run_is_package_script(["bun", "run", "s"], folder), False)
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            (folder / "package.json").write_text(manifest, encoding="utf-8")
            self.assertIs(MODULE.bun_run_is_package_script(["bun", "run", "s"], folder), True)


class InlineProgramsReviewedLinesAndInstallOptionsTest(CompilesCleanly):
    """`has_inline_interpreter_program` through `install_long_options_are_unambiguous`."""

    class Entry:
        def __init__(self, **fields: object) -> None:
            self.__dict__.update(fields)

    def test_python_inline_program(self) -> None:
        for args, inline in (
            ([], False),
            (["-c", "x"], True),
            (["-Ic", "x"], True),
            (["-+c"], True),
            (["-b"], False),
            (["-u"], False),
            (["-"], False),
            (["-", "-c"], True),
            (["--", "-c"], False),
            (["x", "-c"], False),
            (["c"], False),
            (["-W", "ignore", "-c", "x"], True),
            (["-X", "dev", "-c"], True),
            (["-W", "-c"], False),
            (["-W"], False),
            (["-Wc"], False),
            (["-Xc"], False),
            (["-IWc"], False),
            (["-Wdefault", "-c"], True),
            (["-Xdev", "-c"], True),
            (["--config"], False),
            (["--foo", "-c"], True),
        ):
            for name in ("python", "python3", "python3.12"):
                with self.subTest(name=name, args=args):
                    self.assertIs(MODULE.has_inline_interpreter_program(name, args), inline)

    def test_other_inline_programs(self) -> None:
        for name, args, inline in (
            ("node", [], False),
            ("node", ["-e", "x"], True),
            ("node", ["-p"], True),
            ("node", ["-x"], False),
            ("node", ["-"], False),
            ("node", ["-+e"], True),
            ("node", ["-ex"], True),
            ("node", ["-xe"], True),
            ("node", ["-xye"], True),
            ("node", ["-xy"], False),
            ("node", ["--", "-e"], False),
            ("node", ["x", "-e"], False),
            ("node", ["--eval", "x"], True),
            ("node", ["--eval=1"], True),
            ("node", ["--evalx"], False),
            ("node", ["--inspect"], False),
            ("node", ["--inspect", "-e"], True),
            ("nodejs", ["--eval"], True),
            ("bun", ["--print"], True),
            ("perl", ["--eval"], False),
            ("perl", ["-E"], True),
            ("ruby", ["-e"], True),
            ("php", ["-r"], True),
            ("php", ["-e"], False),
            ("lua", ["-e"], True),
            ("pwsh", ["-Command", "x"], True),
            ("git", ["-c", "x"], False),
            ("npm", ["-e"], False),
            ("cat", [], False),
            ("rm", [], False),
            ("cd", [], False),
        ):
            with self.subTest(name=name, args=args):
                self.assertIs(MODULE.has_inline_interpreter_program(name, args), inline)

    def test_trusted_and_read_only_requests_run_from_the_root(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            root = base / "root"
            root.mkdir()
            (root / "s.py").write_text("", encoding="utf-8")
            (root / "b.py").write_text("", encoding="utf-8")
            (root / "a.py").symlink_to(root / "b.py")
            script = self.Entry(script="s.py", pattern=re.compile(r"python3 s\.py"))
            linked = self.Entry(script="a.py", pattern=re.compile(r"python3 a\.py"))
            for command, cwd, entries, trusted in (
                ("python3 s.py", root, [script], True),
                ("python3 s.py", base, [script], False),
                ("python3 s.py", root / "sub", [script], False),
                ("python3 a.py", root, [linked], False),
                ("python3 s.py", root, [linked, script], True),
                ("python3 s.py", root, [], False),
            ):
                with self.subTest(command=command, cwd=cwd):
                    self.assertIs(MODULE.trusted_request(command, cwd, root, entries), trusted)
            reader = self.Entry(pattern=re.compile("cat x"), env=())
            for cwd, entries, admitted in (
                (root, [reader], True),
                (base, [reader], False),
                (root / "sub", [reader], False),
                (root, [], False),
            ):
                with self.subTest(cwd=cwd, entries=entries):
                    self.assertIs(
                        MODULE.read_only_request("cat x", cwd, root, entries, {}), admitted
                    )

    def test_reviewed_cli_words(self) -> None:
        for command, words in (
            ("", []),
            ("  ", []),
            ("a b", ["a", "b"]),
            ("a\tb  c ", ["a", "b", "c"]),
            ("x", ["x"]),
            ("-x", ["-x"]),
            ("%", ["%"]),
            ("a=b", ["a=b"]),
            ("=a", None),
            ("a =b", None),
            ("''=a", ["=a"]),
            ("'=a'", ["=a"]),
            ("a 'b c' d", ["a", "b c", "d"]),
            ("'a b'", ["a b"]),
            ("'a'", ["a"]),
            ("'!'", ["!"]),
            ("''", [""]),
            ("x''y", ["xy"]),
            ("'$x'", ["$x"]),
            ("'a\"b'", ['a"b']),
            ("'a", None),
            ("'", None),
            ("a 'b", None),
            ('"a b"', ["a b"]),
            ('"a"', ["a"]),
            ('"!"', ["!"]),
            ('""', [""]),
            ('"a\'b"', ["a'b"]),
            ('"a', None),
            ('"$x"', None),
            ('"a`b"', None),
            ('"a\\b"', None),
            ('"$', None),
            ("'a'b\"c\"d", ["abcd"]),
            ('!x"', None),
            ("a;b", None),
            ("a\nb", None),
            ("a\\b", None),
            ("*", None),
            ("~", None),
            ("#", None),
        ):
            with self.subTest(command=command):
                self.assertEqual(MODULE.reviewed_cli_words(command), words)

    def test_judged_here(self) -> None:
        for name, judged in (
            ("pwd", True),
            ("printf", True),
            ("npm", True),
            ("bash", True),
            ("env", True),
            ("if", True),
            ("cd", True),
            ("rm", True),
            ("git", True),
            ("node", True),
            ("python3", True),
            ("mytool", False),
        ):
            with self.subTest(name=name):
                self.assertIs(MODULE.judged_here(name), judged)

    def test_declared_path_values(self) -> None:
        options = self.Entry(words=(), path_options=("-o", "--out"), path_operands=False)
        operands = self.Entry(words=(), path_options=("-o", "--out"), path_operands=True)
        for subcommand, args, values in (
            (options, [], []),
            (options, ["-o", "p"], ["p"]),
            (options, ["-o"], None),
            (options, ["--out", "p", "x"], ["p"]),
            (options, ["-o", "p", "-o", "q"], ["p", "q"]),
            (operands, ["-o", "p", "a"], ["p", "a"]),
            (options, ["--out=p"], ["p"]),
            (options, ["-op"], ["p"]),
            (options, ["-o=p"], ["p"]),
            (options, ["--outx"], []),
            (options, ["x", "-v"], []),
            (options, ["--", "--out", "x"], []),
            (options, ["+x", "-o", "p"], ["p"]),
            (operands, ["a", "-v", "-"], ["a", "-v", "-"]),
            (operands, ["--", "-o", "p"], ["-o", "p"]),
            (operands, ["-", "-o", "p"], ["-", "p"]),
            (operands, ["-ox", "a"], ["x", "a"]),
            (operands, ["-o", "--"], ["--"]),
        ):
            with self.subTest(operands=subcommand.path_operands, args=args):
                self.assertEqual(MODULE.declared_path_values(args, subcommand), values)

    def test_reviewed_cli_paths_and_name(self) -> None:
        other = self.Entry(
            program="other",
            subcommands=(self.Entry(words=("x",), path_options=(), path_operands=True),),
        )
        tool = self.Entry(
            program="mytool",
            subcommands=(
                self.Entry(words=("x",), path_options=("-o",), path_operands=False),
                self.Entry(words=("x",), path_options=(), path_operands=True),
            ),
        )
        judged = self.Entry(program="cat", subcommands=tool.subcommands)
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            root = base / "root"
            root.mkdir()
            for command, cwd, entries, paths in (
                ("mytool x -o", root, [other, tool], [root / "-o"]),
                ("mytool x -o=", root, [other, tool], [root / "-o="]),
                ("mytool x -o p", root, [other, tool], [root / "p"]),
                ("mytool x a /abs", root, [tool], []),
                ("mytool x -o", base, [tool], None),
                ("mytool x -o", root / "sub", [tool], None),
                ("mytool x -o", root, [], None),
                ("mytool y -o", root, [tool], None),
                ("cat x -o", root, [judged], None),
                ("", root, [tool], None),
                ("mytool x 'a", root, [tool], None),
            ):
                with self.subTest(command=command, cwd=cwd):
                    self.assertEqual(
                        MODULE.reviewed_cli_paths(command, cwd, root, entries), paths
                    )
        for command, named in (
            ("mytool x", tool),
            ("  mytool", tool),
            ("other x y", other),
            ("", None),
            ("   ", None),
            ("mytoolx", None),
            ("x mytool", None),
            ("cat x", None),
        ):
            with self.subTest(command=command):
                self.assertIs(MODULE.reviewed_cli_named(command, [other, tool, judged]), named)

    def test_install_options(self) -> None:
        for args, directory in (
            ([], False),
            (["-d"], True),
            (["--directory"], True),
            (["--", "-d"], False),
            (["+x", "-d"], True),
            (["-", "-d"], True),
            (["-"], False),
            (["--backup"], False),
            (["--dir"], False),
            (["ad"], False),
            (["x", "-d"], True),
            (["-m", "d"], False),
            (["-md"], False),
            (["-vd"], True),
            (["-a"], False),
            (["-v"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.install_uses_directory_mode(args), directory)
        for args, unambiguous in (
            ([], True),
            (["a"], True),
            (["--", "--bogus"], True),
            (["+x", "--bogus"], False),
            (["-", "--bogus"], False),
            (["-a", "--bogus"], False),
            (["--bogus"], False),
            (["--verb"], False),
            (["--verbose"], True),
            (["--verbose", "--bogus"], False),
            (["--verbose=x"], False),
            (["--backup"], True),
            (["--backup=x"], True),
            (["--backup="], False),
            (["--context=x"], True),
            (["--mode=1"], True),
            (["--mode=1", "--bogus"], False),
            (["--mode="], False),
            (["--mode"], False),
            (["--mode", "1"], True),
            (["--mode", "--bogus"], True),
            (["--mode", "1", "--bogus"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.install_long_options_are_unambiguous(args), unambiguous)


class SedFindMutationPathsTest(CompilesCleanly):
    """``install``'s option values, and the files ``sed -i`` and ``find``
    write, read off their words."""

    def paths(
        self, function: Callable[[list[str], Path], list[Path] | None], args: list[str]
    ) -> list[str] | None:
        """The function's paths relative to a folder holding the file ``p``."""

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "p").write_text("", encoding="utf-8")
            found = function(args, root)
        if found is None:
            return None
        return [path.relative_to(root).as_posix() for path in found]

    def test_install_long_option_takes_its_value(self) -> None:
        for args, unambiguous in (
            (["--mode"], False),
            (["--mode", "644"], True),
            (["x", "--mode"], False),
            (["x", "--mode", "644"], True),
            (["x", "y", "--mode"], False),
            (["x", "y", "z", "--mode", "644"], True),
            # The value is skipped whatever it looks like.
            (["--mode", "--bogus"], True),
            (["--mode", "644", "--bogus"], False),
            (["--mode", "644", "x", "--bogus"], False),
        ):
            with self.subTest(args=args):
                self.assertIs(MODULE.install_long_options_are_unambiguous(args), unambiguous)

    def test_sed_files(self) -> None:
        for args, files in (
            ([], []),
            (["s/a/b/"], []),
            (["s/a/b/", "f"], ["f"]),
            # Without `-i ''`, an existing first positional is the program.
            (["p", "f"], ["f"]),
            (["p", "f", "-i"], ["f"]),
            (["-n", "s", "f"], ["f"]),
            (["-n", "-s", "s", "f", "g"], ["f", "g"]),
            # A program from an option makes every positional a file.
            (["-e", "s", "f"], ["f"]),
            (["-e", "s", "p", "f"], ["p", "f"]),
            (["f", "-e", "s"], ["f"]),
            (["-e", "--", "f"], ["f"]),
            (["-e", "-n", "p"], ["p"]),
            (["--expression", "s", "f"], ["f"]),
            (["-f", "script", "f"], ["f"]),
            (["--file", "script", "f"], ["f"]),
            (["-e"], None),
            (["f", "-e"], None),
            (["f", "--file"], None),
            (["-es", "f"], ["f"]),
            (["-fscript", "f"], ["f"]),
            (["--expression=s", "f"], ["f"]),
            (["--file=script", "f"], ["f"]),
            (["--expression=s", "-n", "f"], ["f"]),
            # `--` ends the options.
            (["--", "s", "f"], ["f"]),
            (["--", "-x", "f"], ["f"]),
            (["--", "s", "-e", "f"], ["-e", "f"]),
            (["--", "s", "-n", "f"], ["-n", "f"]),
            (["--", "s", "--", "f"], ["--", "f"]),
            (["--", "-i", "", "f"], None),
            # `-i ''`: BSD's program is the next positional, kept only when
            # it exists as a file.
            (["-i", "", "s", "f"], ["f"]),
            (["-i", "", "p", "f"], ["p", "f"]),
            (["-i", "", "p"], ["p"]),
            (["-i", "", "q"], []),
            (["-i", "", "", "f"], None),
            (["-i", "", "-n", "s", "f"], ["f"]),
            (["-i", "", "-e", "s", "q"], ["q"]),
            (["-n", "-i", "", "s", "f", "g"], ["f", "g"]),
            # `-i` with a suffix, or before a non-empty word.
            (["-i", "x", "s", "f"], ["s", "f"]),
            (["-i", "-n", ""], []),
            (["-i", "-n", "", "f"], ["f"]),
            (["-i", "-n", "s", ""], None),
            (["-i", "x", "", "f"], None),
            (["-i"], []),
            # A word other than `-i` before `''` takes no suffix.
            (["-n", "", "q"], ["q"]),
            (["-E", "", "q"], ["q"]),
            (["-ix", "", "q"], ["q"]),
            (["s", "", "q"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.paths(MODULE.sed_mutation_paths, args), files)

    def test_find_destinations(self) -> None:
        for args, destinations in (
            ([], []),
            (["a"], []),
            # A test or action before any root reads as an unknown option.
            (["-delete"], None),
            (["-name", "x", "-fprint", "out"], None),
            (["a", "-delete"], ["a"]),
            (["a", "b", "-delete"], ["a", "b"]),
            (["a", "-name", "x", "-delete"], ["a"]),
            # Leading options before the roots.
            (["-H"], []),
            (["-H", "a", "-delete"], ["a"]),
            (["-H", "-L", "-P", "a", "-delete"], ["a"]),
            (["-L", "-delete"], None),
            (["-L", "--", "-delete"], ["."]),
            (["-P", "-H", "a", "b", "-delete"], ["a", "b"]),
            (["-D", "tree", "a", "-delete"], ["a"]),
            (["-H", "-D", "tree", "a", "-delete"], ["a"]),
            (["-D", "tree", "-delete"], None),
            (["-D", "tree", "--", "-delete"], ["."]),
            (["-D", "tree"], []),
            (["-D"], None),
            (["-H", "-D"], None),
            (["-D", "tree", "-H", "a", "-delete"], None),
            (["-O3", "a", "-delete"], ["a"]),
            (["-O3"], []),
            (["-O", "a", "-delete"], None),
            (["-D", "tree", "-O1", "a", "-delete"], ["a"]),
            (["-O1", "-O1", "a", "-delete"], None),
            (["--", "a", "-delete"], ["a"]),
            (["--"], []),
            (["--", "-a", "-delete"], ["."]),
            (["-O2", "--", "a", "-delete"], ["a"]),
            (["-H", "--", "-delete"], ["."]),
            (["-x", "a", "-delete"], None),
            (["-H", "-x", "a", "-delete"], None),
            (["--", "--", "a", "-delete"], ["."]),
            # Roots end at an operator or a test.
            (["a", "!", "-name", "x", "-delete"], ["a"]),
            (["a", "(", "-name", "x", ")", "-delete"], ["a"]),
            (["a", ")", "-delete"], ["a"]),
            (["a", ",", "-delete"], ["a"]),
            (["a", "-delete", "b"], ["a"]),
            (["a", "-name", "b", "-delete"], ["a"]),
            (["!", "a", "-delete"], ["."]),
            (["b", "c", "-print"], []),
            # Nested commands fail closed.
            (["a", "-exec", "rm", ";"], None),
            (["a", "-execdir", "rm", ";"], None),
            (["a", "-ok", "rm", ";"], None),
            (["a", "-okdir", "rm", ";"], None),
            # Output actions name the files they write.
            (["a", "-fprint", "out"], ["out"]),
            (["a", "-fprint0", "out"], ["out"]),
            (["a", "-fls", "out"], ["out"]),
            (["a", "-fprintf", "out", "%p"], ["out"]),
            (["a", "-fprint"], None),
            (["a", "-fprint0"], None),
            (["a", "-fls"], None),
            (["a", "-fprintf", "out"], None),
            (["a", "-fprintf"], None),
            (["a", "-fls", "one", "-fprint0", "two"], ["one", "two"]),
            (["a", "-fls", "one", "-name", "x", "-fprint", "two"], ["one", "two"]),
            (["a", "-name", "x", "-fprint", "out"], ["out"]),
            (["--", "-fprint", "out"], ["out"]),
            (["a", "-fls", "-fprint", "out"], ["-fprint"]),
            (["a", "-fprint", "-fls", "out"], ["-fls"]),
            (["a", "-fprintf", "one", "-fprint", "two"], ["one"]),
            (["a", "-fprintf", "one", "%p", "-fprint", "two"], ["one", "two"]),
            (["a", "-fprintf", "one", "%p", "-fls"], None),
            (["a", "-delete", "-fprint", "out"], ["a", "out"]),
            (["a", "-fprint", "$out"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.paths(MODULE.find_mutation_paths, args), destinations)


if __name__ == "__main__":
    unittest.main()
