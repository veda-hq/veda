"""rules.py's readers called directly (#466's sweep): the records a rule
reads, how a Bash command is read, and the checkout a command runs in."""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from kavach import git_safety, rules

ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
ENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
HOME = os.path.expanduser("~")


def git(cwd: str, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, timeout=60)


def first(text: str) -> Any:
    """The first command git_safety reads in ``text``."""

    return git_safety.parse(text)[0]


def texts(words: Any) -> list[str]:
    return [word.text for word in words]


class Records(unittest.TestCase):
    def test_a_call_a_rule_and_a_fire_are_frozen(self) -> None:
        for record in (
            rules.Call("Bash", {}, "/"),
            rules.Rule("x", ("Bash",), lambda call: None),
            rules.Fire("x", "warn", "m"),
        ):
            with self.subTest(record=type(record).__name__), self.assertRaises(dataclasses.FrozenInstanceError):
                record.tool = "x"  # type: ignore[misc]

    def test_settings_and_the_session_are_not_compared(self) -> None:
        self.assertEqual(rules.Call("Bash", {}, "/", settings=1), rules.Call("Bash", {}, "/", settings=2))
        self.assertEqual(rules.Call("Bash", {}, "/", session_id="a"), rules.Call("Bash", {}, "/", session_id="b"))
        self.assertNotEqual(rules.Call("Bash", {}, "/"), rules.Call("Bash", {}, "/w"))


class Words(unittest.TestCase):
    def test_the_program_a_word_names(self) -> None:
        self.assertEqual(rules.program(None), "")
        self.assertEqual(rules.program(first("/usr/bin/git x").words[0]), "git")
        self.assertEqual(rules.program(first("git x").words[0]), "git")
        self.assertEqual(rules.program(first("$X x").words[0]), "")

    def test_a_literal_word(self) -> None:
        self.assertEqual(rules.literal(first("x").words[0]), "x")
        self.assertIsNone(rules.literal(first("$X").words[0]))


class GitSubcommand(unittest.TestCase):
    def read(self, text: str) -> Any:
        found = rules.git_subcommand(first(text).words, "/w")
        return found and (found[0], texts(found[1]), found[2])

    def test_the_subcommand_its_words_and_folder(self) -> None:
        cases = {
            "git status": ("status", [], "/w"),
            "/usr/bin/git status x y": ("status", ["x", "y"], "/w"),
            "git -C a status x": ("status", ["x"], "/w/a"),
            "git -C a -C ../b log": ("log", [], "/w/b"),
            "git -c a=b -C a status": ("status", [], "/w/a"),
            "git -c a=b status": ("status", [], "/w"),
            "git --git-dir x status": ("status", [], "/w"),
            "git --work-tree x --namespace y status": ("status", [], "/w"),
            "git -c $X status": ("status", [], "/w"),
            "git -p --no-pager status": ("status", [], "/w"),
        }
        for text, value in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.read(text), value)

    def test_nothing_when_not_git_or_computed(self) -> None:
        for text in (
            "git", "git -C", "git -c", "git -p", "git --version", "git -C $D status", "git $X status",
            "cat status", "ls status", "gix status", "$X status",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.read(text))
        self.assertIsNone(rules.git_subcommand([], "/w"))


class Tilde(unittest.TestCase):
    def test_a_leading_tilde_is_home(self) -> None:
        self.assertEqual(rules.tilde("~"), HOME)
        self.assertEqual(rules.tilde("~/x"), HOME + "/x")
        for text in ("~x", "x", "x~/", ""):
            with self.subTest(text=text):
                self.assertEqual(rules.tilde(text), text)


class Steps(unittest.TestCase):
    def read(self, text: str) -> list:
        return [(texts(step.command.words), step.cwd, step.pipes_on) for step in rules.steps(text, "/w")]

    def test_a_top_level_cd_moves_what_follows(self) -> None:
        cases = {
            "ls": [(["ls"], "/w", False)],
            "cd a; ls": [(["cd", "a"], "/w", False), (["ls"], "/w/a", False)],
            "cd a && cd b && ls": [(["cd", "a"], "/w", False), (["cd", "b"], "/w/a", False), (["ls"], "/w/a/b", False)],
            # In a subshell or a pipeline it moves nothing after it.
            "(cd a); ls": [(["cd", "a"], "/w", False), (["ls"], "/w", False)],
            "cd a | cat; ls": [(["cd", "a"], "/w", True), (["cat"], "/w", False), (["ls"], "/w", False)],
            "ls | cd a; ls": [(["ls"], "/w", True), (["cd", "a"], "/w", False), (["ls"], "/w", False)],
            "a | b | c": [(["a"], "/w", True), (["b"], "/w", True), (["c"], "/w", False)],
        }
        for text, value in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.read(text), value)


class CdTarget(unittest.TestCase):
    def target(self, text: str) -> str | None:
        return rules.cd_target(first(text), "/w")

    def test_where_a_literal_cd_goes(self) -> None:
        cases = {
            "cd a": "/w/a",
            "pushd a": "/w/a",
            "cd a b": "/w/a",
            "cd -P a": "/w/a",
            "cd .. ": "/",
            "cd ''": "/w",
            "cd ~/x": HOME + "/x",
            "cd ~": HOME,
            "cd": HOME,
            "cd -L": HOME,
            "cd --": HOME,
        }
        for text, value in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.target(text), value)

    def test_nothing_where_it_cannot_say(self) -> None:
        for text in ("pushd", "cd -", "cd +1", "pushd +1", "cd $X", "cd -P $X", "cd a $X", "$X a", "ls a", "> x"):
            with self.subTest(text=text):
                self.assertIsNone(self.target(text))


class Pushes(unittest.TestCase):
    def test_only_git_push_pushes(self) -> None:
        for text, value in {"git push": True, "git -C a push x": True, "git status": False, "git commit": False, "ls": False}.items():
            with self.subTest(text=text):
                self.assertIs(rules.pushes(first(text), "/"), value)


class PipeMasksExit(unittest.TestCase):
    def find(self, command: str) -> str | None:
        return rules.pipe_masks_exit(rules.Call("Bash", {"command": command}, "/"))

    def test_the_finding_names_the_program(self) -> None:
        self.assertEqual(
            self.find("x | tail -n 5 && git push"),
            "`... | tail && git push` pushes even when the command before the pipe failed: a pipeline exits with "
            "its last command's status, here tail's, which is 0. Run the check on its own (in the background if it "
            "is long), read its result, then push in a separate call; or start the line with `set -o pipefail`.",
        )

    def test_the_chain_of_and_and_before_the_push(self) -> None:
        for command in (
            "x | tail && git push",
            "x | head && y && git push",
            "x | tail && git push; ls",
            "a; x | tail && git push",
        ):
            with self.subTest(command=command):
                self.assertIn("| ", self.find(command) or "")
        for command in (
            "x | tail; y && git push",
            "x | tail\ny && git push",
            "x | tail || y && git push",
            "x | tail && b; c && git push",
            "tail x && git push",
            "x | ls && git push",
            "x | tail && git status",
            "x | tail && git push --pipefail",
            "x | tail",
            "push | tail",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.find(command))

    def test_a_script_without_push_or_without_tail_and_head_is_not_read(self) -> None:
        read: list[str] = []
        with mock.patch.object(rules, "parse", lambda script: read.append(script) or []):
            for command in ("git push", "x | tail", "x | head -1", "ls", "x | tail && git push"):
                self.assertIsNone(self.find(command))
        self.assertEqual(read, ["x | tail && git push"])


class Stubbed(unittest.TestCase):
    """git_toplevel and peer_worktree with subprocess.run stubbed."""

    def run_with(self, call: Any, returncode: int = 0, stdout: str = "", raises: BaseException | None = None) -> tuple:
        seen: list = []

        def run(argv: list, **options: Any) -> Any:
            seen.append((argv, options))
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(argv, returncode, stdout, "")

        with mock.patch.object(rules.subprocess, "run", run):
            return call(), seen

    def test_the_top_level_needs_a_status_of_0_and_a_folder(self) -> None:
        toplevel = lambda: rules.git_toplevel("/w")  # noqa: E731
        cases = [
            ((0, "/r\n"), "/r"),
            ((0, ""), None),
            ((0, "\n"), None),
            ((128, "/r\n"), None),
            ((1, "/r\n"), None),
            ((-1, "/r\n"), None),
        ]
        for (code, stdout), value in cases:
            with self.subTest(code=code, stdout=stdout):
                self.assertEqual(self.run_with(toplevel, code, stdout)[0], value)
        got, seen = self.run_with(toplevel, 0, "/r\n")
        self.assertEqual(seen, [(["git", "-C", "/w", "rev-parse", "--show-toplevel"], {"capture_output": True, "text": True, "timeout": 5})])

    def test_a_git_that_cannot_start_or_finish_is_no_answer(self) -> None:
        for call in (lambda: rules.git_toplevel("/w"), lambda: rules.peer_worktree("/t", "/w")):
            for raises in (OSError("x"), subprocess.TimeoutExpired("git", 5)):
                with self.subTest(raises=raises):
                    self.assertIsNone(self.run_with(call, raises=raises)[0])
            with self.assertRaises(ValueError):
                self.run_with(call, raises=ValueError("x"))

    def test_the_worktree_list_is_read(self) -> None:
        listed = "worktree /w\nHEAD x\n\nworktree /p\nHEAD y\n\nworktree /p/q\n"
        got, seen = self.run_with(lambda: rules.peer_worktree("/p/q/r", "/w"), 0, listed)
        self.assertEqual(got, "/p/q")
        self.assertEqual(seen, [(["git", "-C", "/w", "worktree", "list", "--porcelain"], {"capture_output": True, "text": True, "timeout": 5})])


class Checkouts(unittest.TestCase):
    def setUp(self) -> None:
        self.work = os.path.realpath(tempfile.mkdtemp(prefix="kavach-rules-direct-"))
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_nested_clones_are_climbed_out_of_eight_times_at_most(self) -> None:
        folders = [self.work]
        for level in range(10):
            folders.append(os.path.join(folders[-1], f"r{level}"))
            os.mkdir(folders[-1])
            git(folders[-1], "init", "-q", ".")
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertEqual(rules.session_checkout(folders[-1]), folders[2])
            self.assertEqual(rules.session_checkout(folders[3]), folders[1])
            self.assertIsNone(rules.session_checkout(self.work))

    def test_a_peer_worktree_holds_the_target_and_not_the_root(self) -> None:
        repo = os.path.join(self.work, "repo")
        os.mkdir(repo)
        git(repo, "init", "-q", ".")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        peer = os.path.join(self.work, "peer")
        inner = os.path.join(repo, "inner")
        git(repo, "worktree", "add", "-q", peer, "-b", "peer")
        git(repo, "worktree", "add", "-q", inner, "-b", "inner")
        elsewhere = os.path.join(self.work, "elsewhere")
        os.mkdir(elsewhere)
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.assertEqual(rules.peer_worktree(os.path.join(peer, "x"), repo), peer)
            self.assertEqual(rules.peer_worktree(os.path.join(repo, "x"), peer), repo)
            # A worktree inside the root's folder is a peer too, and the
            # deepest tree that holds the target is the one named.
            self.assertEqual(rules.peer_worktree(os.path.join(inner, "x"), repo), inner)
            self.assertEqual(rules.peer_worktree(os.path.join(inner, "x"), peer), inner)
            self.assertIsNone(rules.peer_worktree(os.path.join(repo, "x"), repo))
            self.assertIsNone(rules.peer_worktree(elsewhere, repo))
