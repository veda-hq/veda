"""rules.py's readers called directly (#466's sweep): the records a rule
reads, how a Bash command is read, and the checkout a command runs in."""

from __future__ import annotations

import contextlib
import dataclasses
import json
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


class CdOutOfWorktree(unittest.TestCase):
    """cd_out_of_worktree with the checkouts it reads stubbed."""

    def find(self, script: str, checkouts: dict, owned: tuple = (), dirs: bool = False) -> str | None:
        with contextlib.ExitStack() as stack:
            for name, stub in (
                ("session_checkout", checkouts.get),
                ("ownable", lambda folder, settings: folder in owned),
                ("recorded_worktree", lambda call: None),
                ("recorded_main_checkout", lambda call: None),
                ("git_toplevel", lambda path: "/top"),
                ("peer_worktree", lambda target, root: None),
            ):
                stack.enter_context(mock.patch.object(rules, name, stub))
            stack.enter_context(mock.patch.object(rules.os.path, "isdir", lambda path: dirs))
            return rules.cd_out_of_worktree(rules.Call("Bash", {"command": script}, "/w"))

    def test_a_step_that_moves_nothing_is_passed_over(self) -> None:
        for script in ("(cd /x); cd /out", "ls; cd /out", "cd /w/in; cd /out"):
            with self.subTest(script=script):
                found = self.find(script, {"/w": "/w"}, owned=("/w",))
                self.assertTrue((found or "").startswith("`cd /out` moves the shell to outside this session's checkout"))

    def test_from_a_checkout_no_session_owns_a_cd_into_one_moves_the_root(self) -> None:
        # Into the checkout that holds the folder, or the folder itself where
        # no checkout holds it: a later cd inside it stays.
        self.assertIsNone(self.find("cd /a/sub; cd /a/other", {"/w": "/w", "/a/sub": "/a"}, owned=("/a/sub", "/a"), dirs=True))
        self.assertIsNone(self.find("cd /a/sub; cd /a/sub/x", {"/w": "/w"}, owned=("/a/sub",), dirs=True))


class StrykerInPlace(unittest.TestCase):
    def find(self, script: str) -> str | None:
        return rules.stryker_inplace(rules.Call("Bash", {"command": script}, "/"))

    def test_the_option_after_stryker(self) -> None:
        for script in (
            "npx stryker run --inPlace",
            "npx stryker --inPlace",
            "pnpm exec stryker --inPlace",
            "ls; npx stryker run --inPlace",
            "npx stryker run --inPlace=false=x",
            "npx stryker run --inPlace=1",
        ):
            with self.subTest(script=script):
                self.assertTrue((self.find(script) or "").startswith(rules.IN_PLACE_REASON))
        for script in (
            # Before stryker, a word is the runner's, even one whose last path part is stryker.
            "npx --inPlace=x/stryker run",
            "pnpm --inPlace stryker run",
            "npx stryker run --dryRun --inPlace=false",
            "npx stryker run",
        ):
            with self.subTest(script=script):
                self.assertIsNone(self.find(script))

    def test_a_script_without_both_words_is_not_read(self) -> None:
        read: list[str] = []
        with mock.patch.object(rules, "parse", lambda script: read.append(script) or []):
            for script in ("npx stryker run", "echo inPlace", "npx stryker run --inPlace"):
                self.assertIsNone(self.find(script))
        self.assertEqual(read, ["npx stryker run --inPlace"])

    def test_any_other_tool_is_read_by_its_file(self) -> None:
        call = rules.Call("Agent", {"file_path": "/r/stryker.config.json", "content": '{"inPlace": true}'}, "/")
        self.assertTrue((rules.stryker_inplace(call) or "").startswith("this sets `inPlace: true` in stryker.config.json."))


class Uncommitted(unittest.TestCase):
    def test_git_status_has_five_seconds_and_must_exit_0(self) -> None:
        seen: list = []

        def run(argv: list, **options: Any) -> Any:
            seen.append(options["timeout"])
            return subprocess.CompletedProcess(argv, status, " M a\0UU b\0", "")

        for status in (-9, 1):
            with self.subTest(status=status), mock.patch.object(rules.subprocess, "run", run):
                with self.assertRaises(RuntimeError):
                    rules.uncommitted(["a"], "/w")
        status = 0
        with mock.patch.object(rules.subprocess, "run", run):
            self.assertEqual(rules.uncommitted(["a", "b"], "/w"), ["a"])
        self.assertEqual(seen, [5, 5, 5])


class CheckoutDiscardsUncommitted(unittest.TestCase):
    def find(self, script: str, changed: Any = None) -> tuple:
        seen: list = []

        def uncommitted(paths: Any, cwd: str) -> list[str]:
            seen.append(list(paths))
            return [path for path in paths if changed is None or path in changed]

        with mock.patch.object(rules, "uncommitted", uncommitted):
            return rules.checkout_discards_uncommitted(rules.Call("Bash", {"command": script}, "/")), seen

    def test_the_paths_after_a_double_dash(self) -> None:
        self.assertEqual(self.find("git checkout -- a")[1], [["a"]])
        self.assertEqual(self.find("git checkout HEAD -- a b")[1], [["a", "b"]])

    def test_a_step_that_names_no_changed_path_is_passed_over(self) -> None:
        for script, changed in (
            ("git checkout $x; git checkout -- a", None),
            ("git checkout main; git checkout -- a", None),
            ("git restore --staged a; git restore a", None),
            ("git restore -s HEAD; git restore a", None),
            ("git restore b; git restore a", {"a"}),
        ):
            with self.subTest(script=script):
                found, seen = self.find(script, changed)
                self.assertTrue((found or "").startswith("`git restore` overwrites the whole of each file it names, and a holds")
                                or (found or "").startswith("`git checkout` overwrites the whole of each file it names, and a holds"))
        self.assertEqual(self.find("git checkout main"), (None, []))

    def test_the_message_names_five_paths_and_the_side(self) -> None:
        tail = " holds uncommitted changes that would be lost."
        self.assertTrue((self.find("git restore a b c d e")[0] or "").startswith(
            "`git restore` overwrites the whole of each file it names, and a, b, c, d, e" + tail))
        self.assertTrue((self.find("git restore a b c d e f")[0] or "").startswith(
            "`git restore` overwrites the whole of each file it names, and a, b, c, d, e and more" + tail))
        self.assertTrue((self.find("git checkout --ours a")[0] or "").startswith(
            "`git checkout --ours` overwrites the whole of each file it names, and a" + tail))


class CommitMessages(unittest.TestCase):
    def setUp(self) -> None:
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work)
        Path(self.work, "+x").write_text("from a file", encoding="utf-8")

    def messages(self, command: str) -> list[str] | None:
        found = rules.git_subcommand(first(command).words, self.work)
        assert found is not None
        return rules.commit_messages(found[1], found[2])

    def test_each_way_a_message_is_given(self) -> None:
        for command, expected in (
            ("git commit -m a -m b", ["a", "b"]),
            ("git commit -m $x -m b", ["", "b"]),
            ("git commit $x -m a", ["a"]),
            ("git commit -m a -- -m b", ["a"]),
            ("git commit -m a - -m b", ["a", "b"]),
            ("git commit --amend -m a", ["a"]),
            ("git commit -mabc", ["abc"]),
            ("git commit -amabc", ["abc"]),
            ("git commit -am x", ["x"]),
            ("git commit -mxF file", ["xF"]),
            ("git commit -c -mx -m y", ["y"]),
            ("git commit -C HEAD -m a", ["a"]),
            ("git commit --message=a=b", ["a=b"]),
            ("git commit -F +x", ["from a file"]),
            ("git commit --file=+x", ["from a file"]),
            ("git commit -F+x -m a", ["from a file", "a"]),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.messages(command), expected)

    def test_none_where_the_message_is_not_known(self) -> None:
        for command in (
            "git commit -m",
            "git commit -am",
            "git commit -F -",
            "git commit -F $x",
            "git commit -F missing",
            "git commit -Fmissing",
            "git commit --file=missing",
            "git commit --fixup=a -m b",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.messages(command))


LONG = "see #12 " + "x" * 100


class CommitBodyRefLineLength(unittest.TestCase):
    def find(self, script: str) -> str | None:
        return rules.commit_body_ref_line_length(rules.Call("Bash", {"command": script}, "/"))

    def test_a_long_line_with_a_reference_in_any_commit_of_the_script(self) -> None:
        for script in (
            f"git commit -m t -m '{LONG}'",
            f"echo hi; git commit -m t -m '{LONG}'",
            f"git commit --fixup=x; git commit -m t -m '{LONG}'",
            f"git commit -m 'Merge branch x'; git commit -m t -m '{LONG}'",
            f"git commit -m t -m '# {LONG}' -m '{LONG}'",
        ):
            with self.subTest(script=script):
                self.assertTrue((self.find(script) or "").startswith(
                    "this commit message has a body line of 108 characters holding `#12`"))

    def test_only_a_commit(self) -> None:
        for script in (f"git add -m t -m '{LONG}' commit", f"git status -m t -m '{LONG}' commit"):
            with self.subTest(script=script):
                self.assertIsNone(self.find(script))


class CaseFoldPathCollision(unittest.TestCase):
    def find(self, path: str, entries: list[str]) -> str | None:
        with mock.patch.object(rules.os, "listdir", lambda folder: entries):
            return rules.case_fold_path_collision(rules.Call("Write", {"file_path": path}, "/"))

    def test_a_name_that_differs_only_by_case(self) -> None:
        self.assertIsNone(self.find("/d/aaa", ["zzz"]))
        self.assertEqual(
            self.find("/d/readme", ["README", "Readme"]),
            "readme differs only by letter case from README, already in /d; on a case-insensitive "
            "filesystem (macOS APFS) this Write overwrites README. Name the file so it differs by more "
            "than case: key per-item files by index or a numeric id, not by a case-sensitive id.",
        )


def completed(returncode: int, stdout: str, seen: list) -> Any:
    def run(argv: list, **options: Any) -> Any:
        seen.append((argv, options))
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    return run


class SyncBaseOnOrigin(unittest.TestCase):
    def find(self, base: Any, returncode: int = 0, top: str | None = "/top") -> tuple:
        seen: list = []
        with mock.patch.object(rules.subprocess, "run", completed(returncode, "", seen)), mock.patch.object(
            rules, "git_toplevel", lambda cwd: top
        ):
            return rules.sync_base_on_origin(rules.Call(rules.SYNC_TOOL, {"base": base}, "/w")), seen

    def test_no_base(self) -> None:
        for base in (None, ""):
            with self.subTest(base=base):
                found, seen = self.find(base)
                self.assertTrue((found or "").startswith("the sync-with-base-branch tool with no `base` merges"))
                self.assertEqual(seen, [])
        self.assertEqual(self.find(5), (None, []))

    def test_a_base_origin_knows_passes(self) -> None:
        self.assertEqual(
            self.find("origin/x"),
            (
                None,
                [
                    (
                        ["git", "-C", "/w", "rev-parse", "--verify", "--quiet", "refs/remotes/origin/x"],
                        {"capture_output": True, "text": True, "timeout": 5},
                    )
                ],
            ),
        )

    def test_any_other_status_names_the_missing_ref_inside_a_checkout(self) -> None:
        for returncode in (1, -9):
            with self.subTest(returncode=returncode):
                self.assertEqual(
                    self.find("x", returncode)[0],
                    '`base: "x"` names no branch this checkout knows on origin (no refs/remotes/origin/x), so the '
                    "sync would fail at fetch. " + rules.SYNC_WAY_OUT,
                )
        self.assertIsNone(self.find("x", 1, top=None)[0])


class MainCheckout(unittest.TestCase):
    def test_the_folder_above_the_common_git_folder(self) -> None:
        for returncode, stdout, expected in (
            (0, "/r/.git\n", "/r"),
            (0, "\n", None),
            (1, "/r/.git\n", None),
            (-9, "/r/.git\n", None),
        ):
            seen: list = []
            with self.subTest(returncode=returncode, stdout=stdout), mock.patch.object(
                rules.subprocess, "run", completed(returncode, stdout, seen)
            ):
                self.assertEqual(rules.main_checkout("/t"), expected)
                self.assertEqual(
                    seen,
                    [
                        (
                            ["git", "-C", "/t", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            {"capture_output": True, "text": True, "timeout": 5},
                        )
                    ],
                )


class WorkflowNameInWorktree(unittest.TestCase):
    def setUp(self) -> None:
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work)
        self.top, self.main = os.path.join(self.work, "top"), os.path.join(self.work, "main")
        for folder, files in ((self.top, {"x.js": "a", "x.mjs": "b", "y.js": "c"}), (self.main, {"x.js": "a"})):
            os.makedirs(os.path.join(folder, ".claude", "workflows"))
            for name, text in files.items():
                Path(folder, ".claude", "workflows", name).write_text(text, encoding="utf-8")
        Path(self.top, ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")

    def find(self, name: Any, main: str | None) -> str | None:
        with mock.patch.object(rules, "git_toplevel", lambda cwd: self.top), mock.patch.object(
            rules, "main_checkout", lambda top: main
        ):
            return rules.workflow_name_in_worktree(rules.Call("Workflow", {"name": name}, self.top))

    def test_the_files_of_a_name(self) -> None:
        self.assertEqual(
            rules.workflow_files(self.top, "x"), {"x.js": b"a", "x.mjs": b"b"}
        )
        self.assertEqual(rules.workflow_files(self.top, "y"), {"y.js": b"c"})

    def test_the_worktree_s_first_script_is_named(self) -> None:
        script = os.path.join(self.top, ".claude", "workflows", "x.js")
        self.assertEqual(
            self.find("x", self.main),
            f'`Workflow({{name: "x"}})` runs the main checkout\'s copy in {self.main}, and this worktree\'s '
            "differs (or the main checkout has none), so the branch's edits are ignored. Pass "
            f'`scriptPath: "{script}"` with the same args.',
        )

    def test_no_main_checkout_or_this_one(self) -> None:
        self.assertIsNone(self.find("x", None))
        self.assertIsNone(self.find("x", self.top))

    def test_a_name_that_is_not_text_reads_no_checkout(self) -> None:
        def unread(cwd: str) -> None:
            raise AssertionError(cwd)

        with mock.patch.object(rules, "git_toplevel", unread):
            for name in (5, None, ""):
                self.assertIsNone(rules.workflow_name_in_worktree(rules.Call("Workflow", {"name": name}, "/w")))


class Judge(unittest.TestCase):
    def judge(self, settings: Any) -> tuple:
        def broken(call: Any) -> None:
            raise ValueError("broken")

        fires: list = []
        detectors = (rules.Rule("a", ("T",), broken), rules.Rule("b", ("T",), lambda call: "found"))
        with mock.patch.object(rules, "RULES", detectors):
            return rules.judge(rules.Call("T", {}, "/"), settings, lambda *fire: fires.append(fire)), fires

    def test_a_warning_rule_s_error_allows_and_the_next_rule_still_runs(self) -> None:
        outcome, fires = self.judge(None)
        self.assertEqual(outcome.refusals, [])
        self.assertEqual(outcome.warnings, [rules.Fire("b", "warn", "found")])
        self.assertEqual(
            fires,
            [
                ("a", "warn", "the a check failed (ValueError), so it did not judge this call; the call was allowed."),
                ("b", "warn", "found"),
            ],
        )

    def test_only_refuse_refuses(self) -> None:
        from kavach.config import RuleMode

        outcome, _ = self.judge(mock.Mock(rules={"a": RuleMode("other"), "b": RuleMode("other")}))
        self.assertEqual(outcome.warnings, [rules.Fire("b", "other", "found")])
        outcome, _ = self.judge(mock.Mock(rules={"b": RuleMode("refuse", "2026-12-01")}))
        self.assertEqual(outcome.refusals, [rules.Fire("b", "refuse", "found", "2026-12-01")])
        with self.assertRaises(ValueError):
            self.judge(mock.Mock(rules={"a": RuleMode("refuse")}))

    def test_the_tool_guard_s_matcher_names_every_tool_but_bash(self) -> None:
        self.assertEqual(
            rules.TOOL_MATCHER, "Write|Edit|MultiEdit|RemoteTrigger|mcp__ccd_host__sync_with_base_branch|Workflow"
        )


class ReadCall(unittest.TestCase):
    def test_a_folder_that_is_not_absolute_text_is_the_process_s(self) -> None:
        for cwd, expected in ((5, os.getcwd()), ("x", os.getcwd()), ("/x", "/x")):
            with self.subTest(cwd=cwd):
                call = rules.read_call(f'{{"tool_name": "Bash", "tool_input": {{}}, "cwd": {json.dumps(cwd)}}}')
                self.assertEqual(call.cwd if call else None, expected)
