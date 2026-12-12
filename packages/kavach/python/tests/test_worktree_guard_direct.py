"""worktree_guard.py's readers called directly (#466's sweep): loading its
modules, the session's own folders, the harness's state roots, the words of
a refusal."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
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

    def test_a_session_folder_either_side_of_this_one_s(self) -> None:
        # Session ids sorting before and after this one's: only equality opens.
        for session in (LOWER, HIGHER):
            pad = self.make(self.root, "proj", session)
            with self.subTest(session=session):
                self.assertIsNone(self.of(pad / "f"))
                self.assertEqual(self.of(pad / "f", session=session), pad)


HIGHER = "cccccccc-0000-0000-0000-000000000000"


class ShortScratchpadName(unittest.TestCase):
    """The desktop app's ``s/<N>`` name, ported from its bundle (veda#960)."""

    def test_the_known_pairs(self) -> None:
        for session, name in (
            # Measured on 2026-12-12.
            ("b09106bd-3a04-4945-8efb-dfc235369d18", "437909717564"),
            # The session whose write veda#960 reports refused.
            ("c7be7de1-1956-47fe-8325-a6d485d76119", "578911829043"),
            # Computed with the app's own expression: needs four zeros of padding.
            ("00000000-0000-4000-8000-000000000097", "000051937361"),
            # The slice's padding pair.
            ("00000040-0000-0000-0000-000000000000", "002751792086"),
        ):
            with self.subTest(session=session):
                self.assertEqual(wg.short_scratchpad_name(session), name)

    def test_the_id_is_hashed_lower_cased(self) -> None:
        self.assertEqual(wg.short_scratchpad_name("C7BE7DE1-1956-47FE-8325-A6D485D76119"), "578911829043")


class ShortScratchpad(Folder):
    """``<root>/s/<N>/scratchpad``, the desktop app's layout: the same checks
    as the long one, with ``N`` derived from the payload's session id only."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.work / f"claude-{os.getuid()}"
        self.n = wg.short_scratchpad_name(SID)
        self.pad = self.make(self.root, "s", self.n)

    def make(self, root: Path, first: str, second: str, name: str = "scratchpad") -> Path:
        folder = root / first / second / name
        folder.mkdir(parents=True)
        return folder

    def of(self, target: Path, session: Any = SID, base: Any = None) -> Path | None:
        folders = wg.SessionFolders(session, {"CLAUDE_CODE_TMPDIR": str(base or self.work)})
        return folders.scratchpad_of(target)

    def test_this_session_s_short_scratchpad_and_what_is_in_it(self) -> None:
        self.assertEqual(self.of(self.pad / "f"), self.pad)
        self.assertEqual(self.of(self.pad), self.pad)
        self.assertEqual(self.of(self.pad / "deep" / "er" / "f"), self.pad)

    def test_the_long_layout_still_opens_beside_it(self) -> None:
        long = self.make(self.root, "proj", SID)
        self.assertEqual(self.of(long / "f"), long)
        self.assertEqual(self.of(self.pad / "f"), self.pad)

    def test_another_session_s_short_scratchpad(self) -> None:
        other = self.make(self.root, "s", wg.short_scratchpad_name(LOWER))
        self.assertIsNone(self.of(other / "f"))
        self.assertEqual(self.of(other / "f", session=LOWER), other)
        # This session's own, for that one: no.
        self.assertIsNone(self.of(self.pad / "f", session=LOWER))

    def test_n_only_under_s_and_only_as_scratchpad(self) -> None:
        for first in ("proj", "x", "a", "t"):
            self.make(self.root, first, self.n)
        self.make(self.root, "s", self.n, "other")
        self.make(self.root, "s", self.n[:-1] + "x")
        for target in (
            self.root / "s",
            self.root / "s" / self.n,
            self.root / "s" / self.n / "f",
            self.root / "s" / self.n / "other" / "f",
            self.root / "s" / (self.n[:-1] + "x") / "scratchpad" / "f",
            self.root / "proj" / self.n / "scratchpad" / "f",
            self.root / "x" / self.n / "scratchpad" / "f",
            self.root / "a" / self.n / "scratchpad" / "f",
            self.root / "t" / self.n / "scratchpad" / "f",
        ):
            with self.subTest(target=target):
                self.assertIsNone(self.of(target))

    def test_the_unpadded_name_opens_nothing(self) -> None:
        padded = "00000040-0000-0000-0000-000000000000"
        self.assertEqual(wg.short_scratchpad_name(padded), "002751792086")
        own = self.make(self.root, "s", "002751792086")
        bare = self.make(self.root, "s", "2751792086")
        self.assertEqual(self.of(own / "f", session=padded), own)
        self.assertIsNone(self.of(bare / "f", session=padded))

    def test_a_root_someone_else_owns(self) -> None:
        for uid in (os.getuid() + 1, os.getuid() - 1):
            with self.subTest(uid=uid), mock.patch.object(wg.os, "getuid", lambda: uid):
                pad = self.make(self.work / f"claude-{uid}", "s", self.n)
                self.assertIsNone(self.of(pad / "f"))

    def test_a_scratchpad_that_is_a_file_or_missing(self) -> None:
        self.pad.rmdir()
        self.assertIsNone(self.of(self.pad / "f"))
        self.pad.write_text("", encoding="utf-8")
        self.assertIsNone(self.of(self.pad))
        self.assertIsNone(self.of(self.pad / "f"))

    def test_a_symlink_at_s(self) -> None:
        shutil.rmtree(self.root / "s")
        for elsewhere in (self.root / "real-s", self.work / "outside-s"):
            with self.subTest(elsewhere=elsewhere):
                self.make(elsewhere, self.n, "")
                link = self.root / "s"
                link.symlink_to(elsewhere, target_is_directory=True)
                self.assertTrue((link / self.n / "scratchpad").is_dir())
                self.assertIsNone(self.of(link / self.n / "scratchpad" / "f"))
                link.unlink()

    def test_a_symlink_at_s_n_or_at_the_scratchpad(self) -> None:
        """A symlink in the layout opens nothing. Targets are compared
        resolved, so a link at ``s``, ``s/<N>`` or ``scratchpad`` makes the
        target name its destination, which is no ``s/<N>/scratchpad`` (a
        link to the real pad is no link in the layout). So these refusals
        come from the layout check; ``real_directory`` on those folders
        holds the file-or-missing case, and the root's link
        (``test_a_symlinked_temp_root``)."""
        shutil.rmtree(self.root / "s" / self.n)
        real = self.root / "s" / "real"
        (real / "scratchpad").mkdir(parents=True)
        (self.root / "s" / self.n).symlink_to(real, target_is_directory=True)
        self.assertIsNone(self.of(self.root / "s" / self.n / "scratchpad" / "f"))
        (self.root / "s" / self.n).unlink()
        (self.root / "s" / self.n).mkdir()
        (self.root / "s" / self.n / "scratchpad").symlink_to(real / "scratchpad", target_is_directory=True)
        self.assertIsNone(self.of(self.root / "s" / self.n / "scratchpad" / "f"))

    def test_a_symlinked_temp_root(self) -> None:
        linked = self.work / "linked"
        linked.mkdir()
        real = self.work / "real"
        self.make(real, "s", self.n)
        (linked / f"claude-{os.getuid()}").symlink_to(real)
        self.assertIsNone(self.of(linked / f"claude-{os.getuid()}" / "s" / self.n / "scratchpad" / "f", base=linked))


class ScratchpadHint(Folder):
    def test_it_names_both_layouts(self) -> None:
        temp = self.work / "claude-1"
        for session, short, own in (
            (SID, wg.short_scratchpad_name(SID), SID),
            (None, "<N>", "<session id>"),
        ):
            folders = wg.SessionFolders(session, {})
            with self.subTest(session=session), mock.patch.object(wg, "claude_temp_root", lambda _: temp):
                self.assertEqual(
                    wg.session_folder_hint(temp / "x" / "f", folders),
                    f"; in Claude Code's temp folder only this session's own scratchpad, "
                    f"{temp}/s/{short}/scratchpad or {temp}/<project>/{own}/scratchpad, is writable, "
                    "and only while it and the folders above it are real directories, not symlinks",
                )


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
                    # A folder passed over comes before one kept.
                    "directories": [str(self.notes / name) for name in (MISSING, OTHER, HOST, IN_A_CHECKOUT)],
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


def unknown(head: str) -> str:
    return f"`{head}`, a program whose writes the guard does not know"


CHAIN = "a chain of commands (`;`, `&&` or `||`)"


class WhatIsUnread(Folder):
    """What `unreadable_constructs` names, command by command."""

    def found(self, command: str) -> list[str]:
        return wg.unreadable_constructs(command, Path("/"))

    def test_claude_s_version_only_in_its_own_forms(self) -> None:
        moved = "`claude` with a `BUN_` variable or `NODE_OPTIONS` set, which can load a program before it prints its version"
        with mock.patch.dict(os.environ, {"BUN_OPTIONS": "x"}):
            self.assertEqual(self.found("ls x"), [])
            self.assertNotIn(moved, self.found("claude --version --x"))
            self.assertEqual(self.found("claude --version; foo y"), [moved, unknown("foo"), CHAIN])

    def test_each_command_of_a_line_is_read(self) -> None:
        for command, expected in (
            ("X=1; foo y", [unknown("foo"), CHAIN]),
            ("python3 -c x; foo y", ["an inline python3 program (`python3 -c`)", unknown("foo"), CHAIN]),
            ("foo curl x", [unknown("foo")]),
            ("python3", []),
            ("\nls", []),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.found(command), expected)

    def test_curl_s_default_config_is_read_past_its_own_word(self) -> None:
        rc = self.work / ".curlrc"
        rc.write_text("output = x\n", encoding="utf-8")
        default = "`curl` where a default config may set its output, or `SSLKEYLOGFILE` or `QLOGDIR` is set (`curl -q` first skips the config)"
        with mock.patch.object(wg.boundary, "curl_default_configs", lambda: [str(rc)]):
            self.assertIn(default, self.found("curl http://x"))
            for command in ("curl -q http://x", "command curl -q http://x", "timeout 5 curl -q http://x"):
                with self.subTest(command=command):
                    self.assertNotIn(default, self.found(command))

    def test_a_curl_config_names_only_its_own_command(self) -> None:
        for head in ("foo", "bar"):
            with self.subTest(head=head):
                self.assertIn(unknown(head), self.found(f"curl -K cfg x; {head} y"))

    def test_what_a_line_with_its_own_construct_names(self) -> None:
        for command, expected in (
            ("foo <<EOF\nx\nEOF", ["a heredoc (`<<`)"]),
            ("git push origin x > out", ["an output redirection (`>` to out)"]),
            ("zzz push $X", []),
            ("aaa push $X", []),
            ("git status $X", []),
            # The verb third, past an option.
            ("git -p push $X", ["`git push` with an expansion on its line, whose destination the guard cannot place"]),
            ("git -C $X", []),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.found(command), expected)

    def test_what_git_and_the_runners_leave_unread(self) -> None:
        for command, expected in (
            ("foo push x", [unknown("foo")]),
            ("git -c a=b", [unknown("git")]),
            (
                "git -p remote add origin https://example.com/x",
                [
                    "`git remote` writing a push destination into the shared config that the guard cannot place "
                    "(only a URL on a host worktree.pushHosts lists, `github.com`, or this repository itself)"
                ],
            ),
            ("npx git", ["`npx` with `git` on its line, which the guard reads only when `git` is the command itself"]),
            ("zzz pack --dir b", [unknown("zzz")]),
            ("aaa pack --dir b", [unknown("aaa")]),
            ("foo y", [unknown("foo")]),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.found(command), expected)

    def test_items_are_joined_with_commas_and_a_last_and(self) -> None:
        self.assertEqual(wg.joined(["a"]), "a")
        self.assertEqual(wg.joined(["a", "b"]), "a and b")
        self.assertEqual(wg.joined(["a", "b", "c"]), "a, b and c")


class Refusals(Folder):
    def test_a_file_tool_s_unread_path(self) -> None:
        self.assertEqual(
            wg.unresolved("Edit", {}, Path("/")),
            f"{wg.UNRESOLVED}: the file path cannot be read as one place. Give the tool an absolute path inside this worktree.",
        )
        self.assertEqual(wg.not_owned("Edit", {}, Path("/"), None), f"{wg.NOT_OWNED}. The tool's file path cannot be read as one place.")
        self.assertEqual(wg.not_owned("Edit", {}, Path("/"), []), f"{wg.NOT_OWNED}.")

    def test_the_places_a_call_writes_at_most_three_named(self) -> None:
        places = [Path(f"/p{n}") for n in range(5)]
        for count, tail in ((3, "`/p0`, `/p1` and `/p2`"), (4, "`/p0`, `/p1`, `/p2` and 1 more"), (5, "`/p0`, `/p1`, `/p2` and 2 more")):
            with self.subTest(count=count):
                self.assertEqual(
                    wg.not_owned("Edit", {}, Path("/"), places[:count]),
                    f"{wg.NOT_OWNED}. The guard counts this call as writing {tail}.",
                )

    def test_the_folders_bash_runs_in(self) -> None:
        with mock.patch.object(wg.boundary, "git_command", lambda words, cwd: (2, Path("/x"))):
            self.assertEqual(wg.run_folders([(["git", "-C", "x"], Path("/w")), (["ls"], Path("/v"))]), {Path("/x"), Path("/v")})

    def test_a_clone_whose_git_folder_cannot_be_found(self) -> None:
        with mock.patch.object(wg, "git_dir_of", lambda root: None):
            self.assertEqual(
                refusal(lambda: wg.clone_fences(self.work, SimpleNamespace(protected_paths=()), {})),
                (2, f"BLOCKED: cannot find the git folder of this session's checkout {self.work}\n"),
            )


class PushMarkers(Folder):
    def test_a_marker_s_pid(self) -> None:
        for pid, accepted in ((0, False), (1, False), (2, True), (2**53 - 1, True), (2**53, False)):
            with self.subTest(pid=pid):
                run = wg.parse_push_run(f'{{"pid": {pid}, "startIdentity": null}}')
                self.assertEqual(run is not None, accepted)

    def test_ps_answers_only_with_status_0(self) -> None:
        for returncode, expected in ((0, "x"), (1, None), (-9, None)):
            def run(argv: list, **options: Any) -> Any:
                return subprocess.CompletedProcess(argv, returncode, " x \n", "")

            with self.subTest(returncode=returncode), mock.patch.object(wg.subprocess, "run", run):
                self.assertEqual(wg.ps_field(5, "stat", {}), expected)

    def test_a_live_process_is_probed_with_signal_0(self) -> None:
        sent: list = []
        with mock.patch.object(wg.os, "kill", lambda pid, signal: sent.append((pid, signal))), mock.patch.object(
            wg, "ps_field", lambda pid, field, environment: "S"
        ):
            self.assertTrue(wg.process_alive(5))
        self.assertEqual(sent, [(5, 0)])

    def test_a_push_whose_pid_started_at_another_time_is_gone(self) -> None:
        for recorded, current, gone in (("a", "b", True), ("b", "a", True), ("a", "a", False)):
            run = wg.PushRun(5, f"{wg.START_IDENTITY_FORMAT} {recorded}", None)
            with self.subTest(recorded=recorded, current=current), mock.patch.object(
                wg, "process_alive", lambda pid: True
            ), mock.patch.object(wg, "start_identity_of", lambda pid: f"{wg.START_IDENTITY_FORMAT} {current}"):
                self.assertIs(wg.push_is_gone(run), gone)

    def test_a_marker_that_cannot_be_read_is_passed_over(self) -> None:
        (self.work / "kavach-push-in-progress.1.json").mkdir()
        (self.work / "kavach-push-in-progress.2.json").write_text('{"pid": 5, "startIdentity": null}', encoding="utf-8")
        with mock.patch.object(wg, "git_dir_of", lambda root: self.work), mock.patch.object(wg, "push_is_gone", lambda run: False):
            run = wg.live_push(self.work)
        self.assertEqual(run.pid if run else None, 5)

    def test_git_ignores_only_on_status_0(self) -> None:
        for returncode, expected in ((0, True), (1, False), (-9, False)):
            with self.subTest(returncode=returncode), mock.patch.object(
                wg.boundary, "run_git_result", lambda *args: subprocess.CompletedProcess(args, returncode, "", "")
            ):
                self.assertIs(wg.git_ignores(self.work, self.work / "x"), expected)

    def test_a_write_during_a_push_names_its_first_changed_file(self) -> None:
        with mock.patch.object(wg, "live_push", lambda root: wg.PushRun(5, None, None)), mock.patch.object(
            wg, "git_ignores", lambda root, target: False
        ):
            self.assertEqual(
                refusal(lambda: wg.refuse_during_push("Edit", [self.work / "a", self.work / "b"], self.work)),
                (
                    2,
                    "BLOCKED: this worktree's push (pid 5) is still running, and this edits a, which git does not "
                    "ignore. Wait for the push to end, then retry. Read-only commands still run, and files git "
                    "ignores can still be written with Edit or Write.\n",
                ),
            )
            self.assertIn("this command may write in it", refusal(lambda: wg.refuse_during_push("Bash", [self.work], self.work))[1])


class FenceWalk(Folder):
    def test_a_fence_that_exists_is_matched_by_identity_only(self) -> None:
        fence = self.work / "a"
        fence.mkdir()
        # On a case-insensitive filesystem `A` is `a`; on another it is not there.
        self.assertEqual(wg.in_fence(self.work / "A" / "x", fence), (self.work / "A").exists())

    def test_the_missing_parts_of_a_fence_are_read_in_order(self) -> None:
        fence = self.work / "a" / "b" / "c"
        self.assertTrue(wg.in_fence(self.work / "A" / "B" / "C" / "x", fence))
        self.assertFalse(wg.in_fence(self.work / "B" / "A" / "C" / "x", fence))
