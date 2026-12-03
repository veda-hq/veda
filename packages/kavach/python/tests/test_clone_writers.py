"""The readers of `clone_writers.py`, called directly, with git stood in.

`test_worktree_guard.py` runs them end to end through the guard; these call
each reader with the words it is given, a clone root and its fences, and a
`git` that answers from a table, so every branch is reached without a
repository."""

from __future__ import annotations

import dataclasses
import subprocess
import unittest
import warnings
from collections.abc import Callable
from pathlib import Path

from kavach import boundary, clone_writers

SOURCE = Path(clone_writers.__file__)
ROOT = Path("/clone").resolve()
GUARD = (ROOT / ".claude", "the guard's settings")
Refused = clone_writers.Refused
Answer = Callable[[tuple[str, ...]], "subprocess.CompletedProcess[str]"]


def done(code: int = 0, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, "")


def in_fence(target: Path, fence: Path) -> bool:
    return target == fence or fence in target.parents


def segment(*words: str, prefix: tuple[str, ...] = (), alone: bool = True, cwd: Path = ROOT) -> clone_writers.Segment:
    return clone_writers.Segment(tuple(words), cwd, prefix, alone)


class CompilesCleanly(unittest.TestCase):
    """Each test first compiles clone_writers.py with warnings as errors: `is`
    against a literal compiles only with a SyntaxWarning."""

    def setUp(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(SOURCE.read_text(encoding="utf-8"), str(SOURCE), "exec")
        self.calls: list[tuple[Path, tuple[str, ...]]] = []

    def context(
        self, answer: Answer = lambda _args: done(), fences: tuple[clone_writers.Fence, ...] = (GUARD,)
    ) -> clone_writers.Context:
        context = clone_writers.Context(ROOT, fences, in_fence, boundary)

        def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
            self.calls.append((cwd, args))
            return answer(args)

        context.git = git  # type: ignore[method-assign]
        return context

    def refuses(self, call: Callable[[], object], *parts: str) -> None:
        with self.assertRaises(Refused) as caught:
            call()
        for part in parts:
            self.assertIn(part, str(caught.exception))


class SegmentsAndGitStartTest(CompilesCleanly):
    def test_a_segment_is_frozen(self) -> None:
        with self.assertRaises(dataclasses.FrozenInstanceError):
            segment("git").alone = False  # type: ignore[misc]

    def test_programs_that_run_git_or_a_package_manager(self) -> None:
        context = self.context()
        for words, part in (
            (("env", "git", "status"), "`env` would run `git`"),
            (("xargs", "git"), "`xargs` would run `git`"),
            (("timeout", "5", "pnpm", "install"), "would run `pnpm`"),
            (("bun", "install"), "`bun install`"),
            (("pnpm", "$X"), "expansion"),
        ):
            with self.subTest(words=words):
                self.refuses(lambda: clone_writers.judge_segment(segment(*words), context), part)
        for words in (("ls", "-la"), ("bun", "test"), ("git",), ("git", "--version")):
            with self.subTest(words=words):
                self.assertIsNone(clone_writers.judge_segment(segment(*words), context))

    def test_what_comes_before_the_subcommand(self) -> None:
        context = self.context()
        self.refuses(
            lambda: clone_writers.judge_segment(segment("git", "status", prefix=("A=1", "env")), context), "`A=1`"
        )
        for words in (("git", "-C", ".", "status"), ("git", "-C", "", "status"), ("git", "--no-pager", "status")):
            with self.subTest(words=words):
                self.assertIsNone(clone_writers.judge_segment(segment(*words), context))
        for words, part in (
            (("git", "-C", "-", "status"), "`git -C -` names no folder"),
            (("git", "-C"), "`git -C` before the subcommand"),
            (("git", "-D", "status"), "`git -D` before"),
            (("git", "--bogus", "status"), "`git --bogus` before"),
            (("git", "-$X", "status"), "before the subcommand"),
            (("git", "--no-pager", "reset", "--hard"), "rewrites the work tree"),
            (("git", "$X"), "subcommand spelled with an expansion"),
            (("git", "-C", ".", "checkout", "--", ".claude"), "reaches"),
        ):
            with self.subTest(words=words):
                self.refuses(lambda: clone_writers.judge_segment(segment(*words), context), part)
        # `-C` moves the folder the paths are read from.
        below = ROOT / "sub"
        self.assertIsNone(clone_writers.judge_segment(segment("git", "checkout", "--", ".claude", cwd=below), context))
        self.refuses(
            lambda: clone_writers.judge_segment(
                segment("git", "-C", "..", "checkout", "--", ".claude", cwd=below), context
            ),
            "reaches",
        )

    def test_named_path_writers_in_a_worktree(self) -> None:
        context = self.context()
        below = ROOT / "sub"
        for words in (
            ("ls",),
            ("git",),
            ("git", "status"),
            ("git", "-c", "x=y", "log"),
            ("git", "checkout", "--", "x"),
        ):
            with self.subTest(words=words):
                self.assertIsNone(clone_writers.judge_named_segment(segment(*words), context))
        self.assertIsNone(clone_writers.judge_named_segment(segment("git", "rm", ".claude", cwd=below), context))
        for words, cwd, part in (
            (("git", "-c", "x=y", "checkout", "--", ".claude"), ROOT, "options before `checkout`"),
            (("git", "$X"), ROOT, "subcommand spelled with an expansion"),
            (("git", "rm", "$X"), ROOT, "`git rm` with an expansion"),
            (("git", "checkout", "--", ".claude"), ROOT, "reaches"),
            (("git", "-C", "..", "rm", ".claude"), below, "reaches"),
        ):
            with self.subTest(words=words):
                self.refuses(lambda: clone_writers.judge_named_segment(segment(*words, cwd=cwd), context), part)

    def test_tree_free_subcommands(self) -> None:
        context = self.context()
        for words, part in (
            (("git", "log", "--out=x"), "writes a file"),
            (("git", "push", "--exec=x"), "runs a program"),
            (("git", "frob"), "can write any file"),
            (("git", "checkout", "$X"), "with an expansion in it"),
        ):
            with self.subTest(words=words):
                self.refuses(lambda: clone_writers.judge_segment(segment(*words), context), part)
        self.assertIsNone(clone_writers.judge_segment(segment("git", "log", "--ou=x"), context))

    def test_long_options_and_programs(self) -> None:
        for word, option, matches in (
            ("--out", "--output", True),
            ("--ou", "--output", False),
            ("--output", "--output", True),
            ("--outp=x", "--output", True),
            ("-out", "--output", False),
            ("--outx", "--output", False),
        ):
            with self.subTest(word=word):
                self.assertIs(clone_writers.is_long_option(word, option), matches)
        for sub, word, runs in (
            ("diff", "-Ox", False),
            ("grep", "-Ox", True),
            ("push", "--e=x=y", True),
            ("push", "--ex=y", True),
        ):
            with self.subTest(sub=sub, word=word):
                self.assertIs(clone_writers.runs_program(sub, word), runs)


class OptionsAndPathsTest(CompilesCleanly):
    def test_parse_options(self) -> None:
        checkout = clone_writers.CHECKOUT
        for args, parsed in (
            (["+x", "a"], ({}, ["+x", "a"], [])),
            (["-"], ({}, ["-"], [])),
            (["-qf"], ({"-q": [None], "-f": [None]}, [], [])),
            (["a", "--", "b", "--"], ({}, ["a"], ["b", "--"])),
            (["-b", "x", "y"], ({"-b": ["x"]}, ["y"], [])),
            (["-b", "--"], ({"-b": ["--"]}, [], [])),
            (["--orphan=x"], ({"--orphan": ["x"]}, [], [])),
            (["--orphan="], ({"--orphan": [""]}, [], [])),
            (["--orphan", "x", "--orphan", "y"], ({"--orphan": ["x", "y"]}, [], [])),
            (["--quiet", "-q"], ({"--quiet": [None], "-q": [None]}, [], [])),
        ):
            with self.subTest(args=args):
                self.assertEqual(clone_writers.parse_options(args, checkout, "c"), parsed)
        self.assertEqual(
            clone_writers.parse_options(["--prefix", "p/"], clone_writers.READ_TREE, "r"), ({"--prefix": ["p/"]}, [], [])
        )
        for args, part in (
            (["-b"], "`c -b` has no value"),
            (["--orphan"], "`c --orphan` has no value"),
            (["--quiet=x"], "`c --quiet=x` is not an option"),
            (["--qu"], "`c --qu` is not an option"),
            (["-z"], "`c -z` is not an option"),
            (["-qb"], "`c -qb` is not an option"),
        ):
            with self.subTest(args=args):
                self.refuses(lambda: clone_writers.parse_options(args, checkout, "c"), part)

    def test_check_paths(self) -> None:
        context = self.context()
        for path, part in (
            (":x", "the pathspec `:x`"),
            ("a*", "the pathspec `a*`"),
            ("-", "cannot resolve"),
            (".claude/x", "reaches"),
            (".", "reaches"),
        ):
            with self.subTest(path=path):
                self.refuses(lambda: clone_writers.check_paths(["x", path], ROOT, "c", context), part)
        self.assertIsNone(clone_writers.check_paths(["x", "a/b"], ROOT, "c", context))

    def test_require_alone(self) -> None:
        self.assertIsNone(clone_writers.require_alone(segment("git"), "c"))
        self.refuses(lambda: clone_writers.require_alone(segment("git", alone=False), "c"), "a command of its own")
        self.refuses(lambda: clone_writers.require_alone(segment("git", prefix=("A=1",)), "c"), "a command of its own")


class CommitsAndSwitchesTest(CompilesCleanly):
    def test_resolve_commit(self) -> None:
        context = self.context(lambda _args: done(0, "abc\n"))
        self.assertEqual(clone_writers.resolve_commit("-", ROOT, "c", context), "abc")
        self.assertEqual(clone_writers.resolve_commit("main", ROOT, "c", context), "abc")
        self.assertEqual([args[-1] for _cwd, args in self.calls], ["@{-1}^{commit}", "main^{commit}"])
        self.refuses(lambda: clone_writers.resolve_commit("-x", ROOT, "c", context), "`-x`, which is not a commit")
        for code, out in ((1, "abc"), (-1, "abc"), (0, ""), (0, " \n")):
            with self.subTest(code=code, out=out):
                failing = self.context(lambda _args: done(code, out))
                self.refuses(lambda: clone_writers.resolve_commit("main", ROOT, "c", failing), "names no commit")

    def test_fence_pathspecs(self) -> None:
        for place, specs in (
            (ROOT / ".claude", [":(icase).claude"]),
            (ROOT, []),
            (ROOT / ".git", []),
            (ROOT / ".GIT" / "x", []),
            (ROOT / "x" / ".git", [":(icase)x/.git"]),
            (ROOT / "a*b", [":(literal)a*b"]),
            (ROOT / "a\\b", [":(literal)a\\b"]),
            (Path("/elsewhere"), []),
        ):
            with self.subTest(place=place):
                context = self.context(fences=((place, "a fence"),))
                self.assertEqual(clone_writers.fence_pathspecs(context), specs)

    def switch(self, rev: str, branch: subprocess.CompletedProcess[str], diff: subprocess.CompletedProcess[str]) -> list[str]:
        """The commits `check_switch` compares, with `rev` at c1 and its branch name answered by ``branch``."""

        def answer(args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            if args[0] == "diff":
                return diff
            return branch if args[-1].startswith("refs/heads/") else done(0, "c1\n")

        self.calls.clear()
        clone_writers.check_switch(rev, segment("git"), ROOT, "c", self.context(answer))
        return [args[-3] for _cwd, args in self.calls if args[0] == "diff"]

    def test_which_commits_a_switch_compares(self) -> None:
        self.assertEqual(self.switch("main", done(0, "c2\n"), done()), ["c1", "c2"])
        self.assertEqual(self.switch("+x", done(0, "c2\n"), done()), ["c1", "c2"])
        for rev in ("-", "refs/tags/v1"):
            with self.subTest(rev=rev):
                self.assertEqual(self.switch(rev, done(0, "c2\n"), done()), ["c1"])
        for branch in (done(1, "c2"), done(-1, "c2"), done(0, ""), done(0, " \n")):
            with self.subTest(branch=branch):
                self.assertEqual(self.switch("main", branch, done()), ["c1"])

    def test_what_a_switch_refuses(self) -> None:
        for code in (1, -1):
            with self.subTest(code=code):
                self.refuses(lambda: self.switch("main", done(1), done(code)), "could not compare main")
        self.refuses(lambda: self.switch("main", done(1), done(0, "a\0b\0")), "would change a,")
        self.refuses(
            lambda: clone_writers.check_switch("main", segment("git", alone=False), ROOT, "c", self.context()),
            "a command of its own",
        )
        # With no fence the diff can name, nothing is compared.
        self.calls.clear()
        context = self.context(lambda _args: done(0, "c1"), fences=((ROOT / ".git", "the git folder"),))
        self.assertIsNone(clone_writers.check_switch("main", segment("git"), ROOT, "c", context))
        self.assertFalse(any(args[0] == "diff" for _cwd, args in self.calls))


class CheckoutAndSwitchTest(CompilesCleanly):
    def checkout(self, *args: str) -> list[tuple[str, ...]]:
        self.calls.clear()
        context = self.context(lambda git: done() if git[0] == "diff" else done(0, "c1"))
        clone_writers.git_checkout(list(args), ROOT, segment("git"), context)
        return [git for _cwd, git in self.calls]

    def test_checkout(self) -> None:
        for args, part in (
            (("-b", "x", "--", "a"), "in this shape"),
            (("a", "b", "--", "c"), "in this shape"),
            (("-p", "--"), "reaches"),
            (("--", ".claude"), "reaches"),
            (("a", "b"), "may name paths"),
            (("-p",), "reaches"),
        ):
            with self.subTest(args=args):
                self.refuses(lambda: self.checkout(*args), part)
        self.assertEqual(self.checkout("--"), [])
        self.assertEqual(self.checkout("a", "--", "b"), [])
        self.assertEqual(self.checkout(), [])
        self.assertIn("main^{commit}", [git[-1] for git in self.checkout("main")])
        self.assertIn("HEAD^{commit}", [git[-1] for git in self.checkout("-f")])

    def test_switch_orphan(self) -> None:
        for args in (["--orphan", "x"], ["--orphan=x"]):
            with self.subTest(args=args):
                self.refuses(
                    lambda: clone_writers.git_switch(args, ROOT, segment("git"), self.context()),
                    "removes every tracked file",
                )


if __name__ == "__main__":
    unittest.main()
