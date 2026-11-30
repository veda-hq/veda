"""worktree_guard.py's readers called directly (#466's sweep): loading its
modules, the session's own folders, the harness's state roots, the words of
a refusal."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from kavach import worktree_guard as wg

SID = "bbbbbbbb-0000-0000-0000-000000000000"
LOWER = "aaaaaaaa-0000-0000-0000-000000000000"
HOST = "local_cccccccc-0000-0000-0000-000000000000"
OTHER = "local_dddddddd-0000-0000-0000-000000000000"
MISSING = "local_eeeeeeee-0000-0000-0000-000000000000"
IN_A_CHECKOUT = "local_ffffffff-0000-0000-0000-000000000000"


class Folder(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work)


def refusal(call: Any) -> tuple[Any, str]:
    """The exit code ``call`` raises and what it printed."""

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            call()
        except SystemExit as error:
            return error.code, err.getvalue()
    return None, err.getvalue()


class LoadModule(Folder):
    def test_is_exit_reads_an_int(self) -> None:
        self.assertTrue(wg.is_exit(SystemExit(2), 2))
        self.assertFalse(wg.is_exit(SystemExit(True), 1))
        self.assertFalse(wg.is_exit(SystemExit(2.0), 2))
        self.assertFalse(wg.is_exit(SystemExit(3), 2))

    def test_a_module_is_loaded_unregistered_unless_asked(self) -> None:
        path = self.work / "plain.py"
        path.write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(wg.load_module("kavach_direct_plain", path).X, 1)
        self.assertNotIn("kavach_direct_plain", sys.modules)
        with self.assertRaises(TypeError):
            wg.load_module("kavach_direct_plain", path, True)  # type: ignore[misc]

    def test_a_path_with_no_loader_refuses(self) -> None:
        path = self.work / "notes.txt"
        path.write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(
            refusal(lambda: wg.load_module("kavach_direct_text", path)),
            (
                2,
                f"BLOCKED: the ownership guard could not load notes.txt (ImportError: no loader for {path}), "
                "so it cannot judge this call\n",
            ),
        )

    def test_a_refusal_while_loading_passes_through_and_any_other_exit_refuses(self) -> None:
        refusing, exiting = self.work / "refusing.py", self.work / "exiting.py"
        refusing.write_text("raise SystemExit(2)\n", encoding="utf-8")
        exiting.write_text("raise SystemExit(3)\n", encoding="utf-8")
        self.assertEqual(refusal(lambda: wg.load_module("kavach_direct_refusing", refusing)), (2, ""))
        self.assertEqual(
            refusal(lambda: wg.load_module("kavach_direct_exiting", exiting)),
            (
                2,
                "BLOCKED: the ownership guard could not load exiting.py (exit 3 instead of a verdict), "
                "so it cannot judge this call\n",
            ),
        )

    def test_a_real_directory_is_no_symlink_and_no_file(self) -> None:
        folder, file, link = self.work / "d", self.work / "f", self.work / "l"
        folder.mkdir()
        file.write_text("", encoding="utf-8")
        link.symlink_to(folder)
        self.assertTrue(wg.real_directory(folder))
        self.assertFalse(wg.real_directory(file))
        self.assertFalse(wg.real_directory(link))


class Scratchpad(Folder):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.work / f"claude-{os.getuid()}"
        self.pad = self.make(self.root, "proj", SID)

    def make(self, root: Path, project: str, session: str, name: str = "scratchpad") -> Path:
        folder = root / project / session / name
        folder.mkdir(parents=True)
        return folder

    def of(self, target: Path, session: Any = SID, base: Any = None) -> Path | None:
        folders = wg.SessionFolders(session, {"CLAUDE_CODE_TMPDIR": str(base or self.work)})
        return folders.scratchpad_of(target)

    def test_this_session_s_scratchpad_and_what_is_in_it(self) -> None:
        self.assertEqual(self.of(self.pad / "f"), self.pad)
        self.assertEqual(self.of(self.pad), self.pad)

    def test_the_folders_above_it_another_session_s_or_another_name(self) -> None:
        self.make(self.root, "a.b", SID)
        self.make(self.root, "proj", LOWER)
        for name in ("aaa", "zzz"):
            self.make(self.root, "proj", SID, name)
        for target in (
            self.root,
            self.root / "proj",
            self.root / "proj" / SID,
            self.root / "a.b" / SID / "scratchpad" / "f",
            self.root / "proj" / LOWER / "scratchpad" / "f",
            self.root / "proj" / SID / "aaa" / "f",
            self.root / "proj" / SID / "zzz" / "f",
        ):
            with self.subTest(target=target):
                self.assertIsNone(self.of(target))
        self.assertIsNone(self.of(self.pad / "f", session="x"))

    def test_no_temp_root_or_a_root_that_is_missing(self) -> None:
        self.assertIsNone(self.of(Path("/x"), base="relative"))
        empty = self.work / "empty"
        empty.mkdir()
        self.assertIsNone(self.of(empty / f"claude-{os.getuid()}" / "proj" / SID / "scratchpad" / "f", base=empty))

    def test_a_root_someone_else_owns(self) -> None:
        for uid in (os.getuid() + 1, os.getuid() - 1):
            with self.subTest(uid=uid), mock.patch.object(wg.os, "getuid", lambda: uid):
                pad = self.make(self.work / f"claude-{uid}", "proj", SID)
                self.assertIsNone(self.of(pad / "f"))

    def test_a_scratchpad_that_is_no_real_directory(self) -> None:
        (self.root / "proj" / SID / "scratchpad").rmdir()
        (self.root / "proj" / SID / "scratchpad").write_text("", encoding="utf-8")
        self.assertIsNone(self.of(self.pad / "f"))
        linked = self.work / "linked"
        linked.mkdir()
        real = self.work / "real"
        self.make(real, "proj", SID)
        (linked / f"claude-{os.getuid()}").symlink_to(real)
        self.assertIsNone(self.of(linked / f"claude-{os.getuid()}" / "proj" / SID / "scratchpad" / "f", base=linked))


class Notes(Folder):
    def setUp(self) -> None:
        super().setUp()
        self.app, self.notes = self.work / "app", self.work / "app" / "side-session-notes"
        for name in (HOST, OTHER, IN_A_CHECKOUT):
            (self.notes / name).mkdir(parents=True)
        self.record: dict = {
            "cliSessionId": SID,
            "sessionPermissionUpdates": [
                {
                    "type": "addDirectories",
                    "directories": [str(self.notes / name) for name in (OTHER, HOST, MISSING, IN_A_CHECKOUT)],
                }
            ],
        }

    def found(self, host: str = HOST, session: Any = SID, app: Path | None = None) -> tuple:
        with mock.patch.object(wg, "claude_app_root", lambda: app or self.app), mock.patch.object(
            wg, "notes_root", lambda: self.notes
        ), mock.patch.object(wg, "session_record", lambda app, host: self.record), mock.patch.object(
            wg, "lands_in_a_checkout", lambda folder: folder.name == IN_A_CHECKOUT
        ):
            return wg.SessionFolders(session, {"CLAUDE_CODE_HOST_SESSION_ID": host}).notes()

    def test_the_session_s_own_folder_and_each_granted_one_once(self) -> None:
        self.assertEqual(self.found(), (self.notes / HOST, self.notes / OTHER))

    def test_nothing_without_a_host_session_or_from_a_linked_app_folder(self) -> None:
        self.assertEqual(self.found(host="x"), ())
        self.assertEqual(self.found(session=None), ())
        link = self.work / "link"
        link.symlink_to(self.app)
        self.assertEqual(self.found(app=link), ())

    def test_the_granted_folders_named_exactly(self) -> None:
        notes = Path("/n")
        record = {
            "sessionPermissionUpdates": [
                "x",
                {"type": "aaa", "directories": ["/n/" + HOST]},
                {"type": "zzz", "directories": ["/n/" + HOST]},
                {"type": "addDirectories", "directories": [5, "/n/" + HOST, "/n/" + OTHER + "/", "/n/" + MISSING + "/."]},
            ]
        }
        self.assertEqual(wg.granted_notes(record, notes), [HOST, OTHER])


class LandsInACheckout(unittest.TestCase):
    def lands(self, files: Any, git: Any) -> bool:
        with mock.patch.object(wg, "checkout_per_files", lambda directory: files), mock.patch.object(
            wg.boundary, "run_git", lambda directory, *args: git
        ):
            return wg.lands_in_a_checkout(Path("/d"))

    def test_git_s_files_first_then_git(self) -> None:
        self.assertIs(self.lands(True, None), True)
        self.assertIs(self.lands(False, "/top"), False)
        self.assertIs(self.lands(None, "/top"), True)
        self.assertIs(self.lands(None, None), False)


class HarnessStateRoots(Folder):
    def roots(self, states: dict, files: Any = False, git: list | None = None) -> tuple:
        with mock.patch.object(wg, "project_state_root", lambda checkout: states[checkout]), mock.patch.object(
            wg, "checkout_per_files", lambda directory: files
        ), mock.patch.object(wg.boundary, "run_git_all", lambda calls: git if git is not None else [None] * len(calls)):
            return wg.harness_state_roots(self.root, self.primary)

    def setUp(self) -> None:
        super().setUp()
        self.root, self.primary = self.work / "root", self.work / "primary"
        self.primary.mkdir()
        self.state = self.work / "projects" / "state"
        self.state.mkdir(parents=True)

    def test_a_candidate_that_fails_a_gate_is_passed_over(self) -> None:
        linked = self.work / "projects" / "linked"
        linked.symlink_to(self.state)
        inside = self.primary / "inside"
        inside.mkdir()
        for first in (linked, inside, self.work / "projects" / "missing"):
            with self.subTest(first=first):
                self.assertEqual(self.roots({self.root: first, self.primary: self.state}), (self.state,))

    def test_git_answers_what_its_files_do_not(self) -> None:
        states = {self.root: self.state, self.primary: self.state}
        self.assertEqual(self.roots(states, files=None, git=["/top"]), ())
        self.assertEqual(self.roots(states, files=None, git=[None]), (self.state,))
        self.assertEqual(self.roots(states, files=True, git=[]), ())


class MutationTargets(unittest.TestCase):
    def test_a_file_tool_needs_its_path_and_an_unknown_tool_refuses(self) -> None:
        for tool, values in (("Edit", {"file_path": 5}), ("Write", {"file_path": ""}), ("Edit", {}), ("Agent", {})):
            with self.subTest(tool=tool, values=values):
                self.assertEqual(refusal(lambda: wg.mutation_targets(tool, values, Path("/")))[0], 2)
        self.assertIsNone(wg.mutation_targets("Bash", {"command": ""}, Path("/")))


class Words(Folder):
    def test_the_system_temp_folders(self) -> None:
        base = [Path("/tmp").resolve(), Path("/var/tmp").resolve(), Path(tempfile.gettempdir()).resolve()]
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.work)}):
            self.assertEqual(wg.system_temp_roots(), [*base, self.work])
        environ = {key: value for key, value in os.environ.items() if key != "TMPDIR"}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertEqual(wg.system_temp_roots(), base)

    def test_where_a_write_into_a_worktree_belongs(self) -> None:
        primary = self.work / "p"
        trees = {name: primary / ".claude" / "worktrees" / name for name in ("a", "b")}
        for name, tree in trees.items():
            tree.mkdir(parents=True)
            entry = primary / ".git" / "worktrees" / name
            entry.mkdir(parents=True)
            (entry / "gitdir").write_text(f"{tree / '.git'}\n", encoding="utf-8")
        with mock.patch.object(wg, "git_dir_of", lambda root: None):
            self.assertTrue(
                wg.where_instead(trees["a"] / "f", trees["b"], primary).startswith("; that is another worktree")
            )
            self.assertTrue(
                wg.where_instead(trees["b"] / "f", trees["b"], primary).startswith("; that is the main checkout")
            )

    def test_shown_text_is_one_line_of_at_most_80_characters(self) -> None:
        text = "0123456789" * 10
        self.assertEqual(wg.shown(text[:80]), text[:80])
        self.assertEqual(wg.shown(text[:81]), text[:77] + "...")
        self.assertEqual(wg.shown(text), text[:77] + "...")
        self.assertEqual(wg.shown("a\nb"), "a b")

    def test_each_interpreter_s_inline_flags(self) -> None:
        for head, flags in (
            ("bash", {"-c"}),
            ("python3", {"-c"}),
            ("osascript", {"-e"}),
            ("pwsh", {"-c", "-Command"}),
            ("node", wg.INLINE_FLAGS),
            ("ruby", wg.INLINE_FLAGS),
            ("zzz", wg.INLINE_FLAGS),
        ):
            with self.subTest(head=head):
                self.assertEqual(wg.inline_flags(head), flags)


class ShellReader(Folder):
    NAME = "kavach_worktree_shell"

    def setUp(self) -> None:
        super().setUp()
        saved = sys.modules.pop(self.NAME, None)
        self.addCleanup(lambda: sys.modules.pop(self.NAME, None) if saved is None else sys.modules.update({self.NAME: saved}))

    def test_loaded_once(self) -> None:
        first = wg.shell_reader()
        self.assertIsNotNone(first)
        self.assertIs(wg.shell_reader(), first)

    def test_none_where_it_cannot_load(self) -> None:
        with mock.patch.object(wg.importlib.util, "spec_from_file_location", lambda name, path: None):
            self.assertIsNone(wg.shell_reader())
        for body in ("raise ValueError('no')\n", "raise SystemExit(3)\n"):
            with self.subTest(body=body), mock.patch.object(wg, "HERE", self.work):
                (self.work / "git_safety.py").write_text(body, encoding="utf-8")
                self.assertIsNone(wg.shell_reader())
                self.assertNotIn(self.NAME, sys.modules)


class UnreadableConstructs(unittest.TestCase):
    def test_a_reader_that_fails_names_nothing(self) -> None:
        def parse(command: str) -> None:
            raise ValueError(command)

        with mock.patch.object(wg, "shell_reader", lambda: SimpleNamespace(parse=parse)):
            self.assertEqual(wg.unreadable_constructs("ls", Path("/")), [])

    def test_a_redirection_to_the_null_device_is_no_write(self) -> None:
        found = wg.unreadable_constructs("ls > /dev/null", Path("/"))
        self.assertFalse(any(text.startswith("an output redirection") for text in found))
        found = wg.unreadable_constructs("ls > out", Path("/"))
        self.assertIn("an output redirection (`>` to out)", found)

    def test_claude_s_version_where_a_program_may_load_first(self) -> None:
        moved = "`claude` with a `BUN_` variable or `NODE_OPTIONS` set, which can load a program before it prints its version"
        with mock.patch.dict(os.environ, {"BUN_OPTIONS": "x"}):
            self.assertIn(moved, wg.unreadable_constructs("claude --version", Path("/")))
            self.assertIn(moved, wg.unreadable_constructs("claude --version --verbose", Path("/")))
            for command in ("aaa --version", "zzz --version"):
                with self.subTest(command=command):
                    self.assertNotIn(moved, wg.unreadable_constructs(command, Path("/")))


class Fences(Folder):
    def test_a_fence_not_made_yet_is_matched_below_its_nearest_folder_without_case(self) -> None:
        fence = self.work / "a" / "b" / "c"
        self.assertTrue(wg.in_fence(self.work / "A" / "B" / "C" / "x", fence))
        self.assertFalse(wg.in_fence(self.work / "B" / "A" / "C" / "x", fence))

    def test_the_root_by_path_or_by_file(self) -> None:
        missing = Path("/nonexistent-kavach-root")
        self.assertTrue(wg.is_root(missing / "x", missing / "x"))
        self.assertFalse(wg.is_root(missing / "a", missing / "b"))
        self.assertTrue(wg.is_root(self.work, self.work))

    def test_a_command_that_names_the_root_holding_a_fence(self) -> None:
        hooks = self.work / ".claude" / "hooks"
        code, said = refusal(
            lambda: wg.refuse_named_root([(["rm", "-rf", "."], self.work, None, None)], self.work, ((hooks, "the hooks"),), (), "way")
        )
        self.assertEqual(code, 2)
        self.assertTrue(said.startswith("BLOCKED: `rm` names "), said)
        self.assertIn(f"the checkout's root, as what it writes, and the root holds {hooks}, the hooks; way.", said)

    def test_a_target_inside_a_fence_or_holding_one(self) -> None:
        hooks = self.work / ".claude" / "hooks"
        fences = ((hooks, "the hooks"),)
        for target, where in ((hooks / "x", "is inside"), (self.work / ".claude", "holds")):
            with self.subTest(target=target):
                self.assertEqual(
                    refusal(lambda: wg.refuse_target(target, self.work, self.work, fences, way_out="way")),
                    (2, f"BLOCKED: mutation target {target} {where} {hooks}, the hooks; way\n"),
                )


class Run(unittest.TestCase):
    def test_only_main_s_own_verdicts_pass_through(self) -> None:
        for code, said in (
            (0, ""),
            (2, ""),
            (3, "BLOCKED: the ownership guard failed (exit 3 instead of a verdict), so it cannot judge this call\n"),
        ):
            def main(code: int = code) -> None:
                raise SystemExit(code)

            with self.subTest(code=code), mock.patch.object(wg, "main", main):
                self.assertEqual(refusal(wg.run), (code if code != 3 else 2, said))

    def test_loaded_under_another_name_the_guard_runs_nothing(self) -> None:
        import importlib.util

        names = [name for name in sys.modules if name.startswith("kavach_worktree_")]
        saved = {name: sys.modules[name] for name in names}
        self.addCleanup(sys.modules.update, saved)
        spec = importlib.util.spec_from_file_location("A_guard", wg.HERE / "worktree_guard.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "stdin", io.StringIO("{}")):
            self.assertEqual(refusal(lambda: spec.loader.exec_module(module)), (None, ""))
