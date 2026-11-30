"""bash_guard.py's own readings (#466's sweep, slice #507).

Two ways in. Most tests run the command guard as Claude Code does and check
that the git-command check refused with exactly one ``BLOCKED`` line, its own:
a check that exits with any code but 0 or 2, or raises, still blocks, but the
command guard then adds a line of its own saying so. The shell reader
(``strip_comments`` and ``tokenize``) is also called directly, in a child
that loads ``bash_guard.py`` as the guard does, under a timeout, so a reader
that loops forever fails the test instead of hanging the suite.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from .outside import outside

KAVACH = Path(__file__).resolve().parents[1] / "kavach"
GUARD = KAVACH / "command_guard.py"

# The developer's git configuration and kavach settings stay out.
ENV = {
    key: value
    for key, value in os.environ.items()
    if not key.startswith("GIT_") and key not in ("CDPATH", "KAVACH_CONFIG", "HOOK_INPUT")
}
ENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

# Each as this check words it: the shell-code check after it (git_safety.py)
# refuses some of the same commands in other words.
NO_VERIFY = "BLOCKED: --no-verify is forbidden on all git commands (hooks auto-validate;"
NO_VERIFY_ALIAS = "BLOCKED: 'git commit -n' (--no-verify alias) is forbidden."
PROGRAM_VARIABLE = "BLOCKED: this command sets a variable or option that makes a program run text"

# Loads bash_guard.py as the guard does, on a command that runs it to its
# end, then runs each snippet in a copy of the module's globals and prints
# what it left in `result`: a set as a sorted list, an Unresolved directory as
# {"unresolved": its target}.
READER = r"""
import json, os, sys
kavach, snippets = sys.argv[1], json.loads(sys.argv[2])
sys.path.insert(0, kavach)
path = os.path.join(kavach, "bash_guard.py")
scope = {"__name__": "bash_guard", "__file__": path}
try:
    exec(compile(open(path, encoding="utf-8").read(), path, "exec"), scope)
except SystemExit:
    pass

def plain(value):
    if isinstance(value, scope["Unresolved"]):
        return {"unresolved": value.target}
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(repr(value))

import contextlib, io
results = []
for snippet in snippets:
    run = dict(scope)
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            exec(snippet, run)
        results.append(["returned", run.get("result")])
    except SystemExit as end:
        results.append(["exited", end.code, said.getvalue().split("\n", 1)[0]])
    except Exception as error:
        results.append(["raised", type(error).__name__])
print(json.dumps(results, default=plain))
"""


class GuardRun(unittest.TestCase):
    def run_guard(self, command: object, config: dict | None = None, cwd: Path | None = None) -> tuple[int, str]:
        where = cwd or outside(self)
        env = dict(ENV)
        if config is not None:
            path = outside(self) / "settings.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            env["KAVACH_CONFIG"] = str(path)
        event = json.dumps({"tool_input": {"command": command}, "cwd": str(where)})
        result = subprocess.run(
            [sys.executable, str(GUARD)],
            input=event.encode(),
            cwd=where,
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )
        return result.returncode, result.stderr.decode("utf-8", "replace")

    def assert_refuses(self, command: object, refusal: str, **kwargs) -> None:
        """Exit 2, and the only BLOCKED line is the check's own, starting with ``refusal``."""
        code, stderr = self.run_guard(command, **kwargs)
        blocked = [line for line in stderr.splitlines() if line.startswith("BLOCKED")]
        self.assertEqual((code, len(blocked)), (2, 1), stderr)
        self.assertTrue(blocked[0].startswith(refusal), stderr)

    def assert_allows(self, command: str, **kwargs) -> None:
        self.assertEqual(self.run_guard(command, **kwargs), (0, ""))

    def repository(self, name: str) -> Path:
        path = outside(self) / name
        path.mkdir()
        for args in (["init", "-q", "."], ["remote", "add", "origin", "https://example.com/x.git"]):
            subprocess.run(["git", *args], cwd=path, env=ENV, check=True, capture_output=True, timeout=60)
        return path


class EachRefusalIsTheChecksOwn(GuardRun):
    """Every refusal exits 2 itself: exiting 1 or 3 would add the command
    guard's own line."""

    def test_a_command_that_is_not_text(self) -> None:
        self.assert_refuses(5, "BLOCKED: the git-command check could not read a command in its hook input")

    def test_a_program_variable(self) -> None:
        self.assert_refuses("HOME=/tmp ls", PROGRAM_VARIABLE)

    def test_a_protected_variable(self) -> None:
        settings = {"command": {"protectedVariables": ["HOSTED_REMOTE"], "protectedVariablesReason": "it is the host's"}}
        self.assert_refuses("HOSTED_REMOTE=1 ls", "BLOCKED: this command sets HOSTED_REMOTE", config=settings)

    def test_a_hook_bypass(self) -> None:
        self.assert_refuses("git commit --no-verify", NO_VERIFY)


class Heredocs(GuardRun):
    def test_a_body_is_not_read_up_to_its_end_marker(self) -> None:
        # Lines that sort before and after the marker are body too.
        self.assert_allows("cat <<EOF\nAAA\nzzz\ngit commit --no-verify\nEOF")

    def test_the_lines_after_the_end_marker_are_read(self) -> None:
        self.assert_refuses("cat <<EOF\nhi\nEOF\ngit commit --no-verify", NO_VERIFY)


class AnsiCQuoting(GuardRun):
    """$'...' is decoded as bash decodes it before the variable rules read it."""

    def test_a_control_escape_is_its_control_character(self) -> None:
        # \cL is a form feed and \cI a tab, blanks before the `=`.
        self.assert_refuses("HOME$'\\cL'=x", PROGRAM_VARIABLE)
        self.assert_refuses("HOME$'\\cI'=x", PROGRAM_VARIABLE)

    def test_an_octal_escape_keeps_its_low_byte(self) -> None:
        # Octal 475 is 317, whose low byte is 61, `=`.
        self.assert_refuses("HOME$'\\475'/tmp ls", PROGRAM_VARIABLE)

    def test_a_code_point_past_unicode_is_no_character(self) -> None:
        self.assert_allows("echo $'\\U00110000'")


class NoVerifyInTheText(GuardRun):
    def test_an_abbreviation_is_refused_wherever_it_stands(self) -> None:
        self.assert_refuses("git commit -m --no-veri", NO_VERIFY)

    def test_dash_n_is_refused_in_a_command_that_cannot_be_parsed(self) -> None:
        self.assert_refuses('git commit -n -m "x', NO_VERIFY_ALIAS)


class DangerousLongOptions(GuardRun):
    def test_a_double_dash_is_no_option(self) -> None:
        self.assert_allows("git push origin -- main", cwd=self.repository("clean"))


class ChangedDirectories(GuardRun):
    def test_cd_dash_cannot_be_resolved(self) -> None:
        self.assert_refuses("cd - && git push", "BLOCKED: cannot statically resolve the directory '-'.")

    def test_a_relative_cd_after_an_unresolved_one_stays_unresolved(self) -> None:
        self.assert_refuses("cd $X && cd sub && git push", "BLOCKED: cannot statically resolve the directory '$X'.")

    def test_a_directory_whose_name_sorts_before_a_dash_is_read(self) -> None:
        self.repository(",x")
        self.assert_allows("cd ,x && git push origin main")


class ConfigOverrides(GuardRun):
    PLUS = "BLOCKED: '-c remote.origin.push=+a:b' sets a forcing '+' push refspec for this command."

    def test_a_forcing_push_refspec_after_another_override(self) -> None:
        self.assert_refuses("git -c user.name=x -c remote.origin.push=+a:b push", self.PLUS)

    def test_another_key_may_start_with_a_plus(self) -> None:
        self.assert_allows("git -c core.editor=+x push origin main", cwd=self.repository("clean"))


class Direct(unittest.TestCase):
    """bash_guard.py's functions called in a child that loads it."""

    def run_snippets(self, *snippets: str) -> list:
        env = dict(ENV, HOOK_INPUT=json.dumps({"tool_input": {"command": "git status"}, "cwd": str(outside(self))}))
        result = subprocess.run(
            [sys.executable, "-c", READER, str(KAVACH), json.dumps(snippets)],
            cwd=outside(self),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def read(self, name: str, *args: object) -> list:
        """``name`` called on each argument in turn."""
        return self.run_snippets(*(f"result = {name}({arg!r})" for arg in args))

    def assert_snippets(self, cases: list[tuple[str, list]]) -> None:
        """Each snippet gives its result; OUT names this test's own temp folder."""
        prefix = f"OUT = {str(outside(self))!r}\n"
        got = self.run_snippets(*(prefix + snippet for snippet, _ in cases))
        self.assertEqual(got, [expected for _, expected in cases])

    def returns(self, cases: dict[str, object]) -> None:
        """Each snippet (an expression) gives its value."""
        got = self.run_snippets(*(f"result = {expression}" for expression in cases))
        self.assertEqual(got, [["returned", value] for value in cases.values()])


class Reader(Direct):
    def assert_tokens(self, pairs: dict[str, list[str] | None]) -> None:
        got = self.read("tokenize", *pairs)
        self.assertEqual(got, [["returned", tokens] for tokens in pairs.values()])

    def test_a_backslash_newline_joins_only_after_a_backslash(self) -> None:
        self.assert_tokens({"ls A\npwd": ["ls", "A", "\n", "pwd"]})

    def test_a_trailing_backslash_cannot_be_parsed(self) -> None:
        # At an even and an odd place, inside double quotes and out, and past
        # the small integers Python shares.
        long = "x" * 3000
        self.assert_tokens(
            {
                "echo a\\": None,
                "echo ab\\": None,
                'echo "a\\': None,
                'echo "ab\\': None,
                f"echo {long}\\": None,
                f'echo "{long}\\': None,
            }
        )

    def test_an_escaped_quote_does_not_end_the_quoted_word(self) -> None:
        self.assert_tokens(
            {
                'echo "a\\" #x" b': ["echo", 'a" #x', "b"],
                'echo "abcdefgh\\" #x" b': ["echo", 'abcdefgh" #x', "b"],
                'echo "a\\;b" c': ["echo", "a\\;b", "c"],
            }
        )

    def test_an_escaped_quote_outside_quotes_opens_none(self) -> None:
        self.assert_tokens(
            {
                "echo a\\' # x": ["echo", "a'"],
                "echo abcdefgh\\' # x": ["echo", "abcdefgh'"],
            }
        )

    def test_a_backslash_inside_single_quotes_escapes_nothing(self) -> None:
        self.assert_tokens({"echo 'a\\' # x": ["echo", "a\\"]})

    def assert_hidden(self, text: str, length: int, tail: str = "") -> None:
        """``text`` is `echo` and one word of ``length`` characters, its
        operator characters still hidden (whatever stands in for them)."""
        ((how, tokens),) = self.read("tokenize", text)
        self.assertEqual((how, len(tokens), tokens[0]), ("returned", 2, "echo"), tokens)
        word = tokens[1]
        self.assertEqual(len(word), length, word)
        self.assertFalse(set(word) & set(";&|<>()"), word)
        self.assertTrue(word.endswith(tail), word)

    def test_an_escaped_operator_is_a_word(self) -> None:
        self.assert_hidden("echo \\;", 1)

    def test_a_blank_inside_double_quotes_starts_no_comment(self) -> None:
        self.assert_tokens({'echo "a #b"': ["echo", "a #b"]})

    def test_a_comment_starts_only_at_a_word(self) -> None:
        self.assert_tokens(
            {
                "#x\ngit status": ["\n", "git", "status"],
                "echo a#b": ["echo", "a#b"],
                "echo wxyz #b\npwd": ["echo", "wxyz", "\n", "pwd"],
            }
        )

    def test_a_comment_runs_to_its_newline_and_keeps_it(self) -> None:
        self.assert_tokens(
            {
                "ls # a\tb\npwd": ["ls", "\n", "pwd"],
                "ls #\npwd": ["ls", "\n", "pwd"],
            }
        )

    def test_a_file_descriptor_number_is_dropped_only_at_a_word(self) -> None:
        long = "x" * 3000
        self.assert_tokens(
            {
                "2>err ls": [">", "err", "ls"],
                "echo a2>x": ["echo", "a2", ">", "x"],
                f"echo {long} 12": ["echo", long, "12"],
            }
        )

    def test_a_run_of_every_operator_character_is_split(self) -> None:
        self.assert_tokens({"a ();<>|&\nb": ["a", "(", ")", ";", "<>", "|&", "\n", "b"]})

    def test_a_word_of_quoted_operators_keeps_them_hidden(self) -> None:
        # So it can never equal an operator; a word with any other character
        # gets them back.
        self.assert_hidden("echo ';'", 1)
        self.assert_hidden("echo '();<>|&\n'", 8, tail="\n")
        self.assert_tokens({"echo 'a;'": ["echo", "a;"]})

    def test_unbalanced_quotes_cannot_be_parsed(self) -> None:
        self.assert_tokens({'echo "x': None})

    def test_a_long_option_is_read_by_its_name_before_any_equals_sign(self) -> None:
        # The shell-code check refuses these pushes too, in the same words,
        # so this check's own reading is asked directly.
        options = ["--force-with-lease=main", "--mir=x", "--f", "--fo", "--", "-f", "--forced"]
        self.assertEqual(
            self.read("is_dangerous_long", *options),
            [["returned", "--force-with-lease"], ["returned", "--mirror"], ["returned", "--force"],
             ["returned", "--force"], ["returned", None], ["returned", None], ["returned", None]],
        )

    def test_a_push_refspec_override_from_config_env_or_an_expansion_is_unreadable(self) -> None:
        overrides = [
            [["--config-env", "remote.origin.push=V"]],
            [["-c", "remote.origin.push=$X"]],
            [["-c", "remote.origin.push=main"]],
        ]
        unreadable = "sets a push refspec from a value this guard cannot read, so it cannot be proven non-forcing."
        self.assertEqual(
            self.read("check_config_overrides", *overrides),
            [
                ["exited", 2, f"BLOCKED: '--config-env remote.origin.push=...' {unreadable}"],
                ["exited", 2, f"BLOCKED: '-c remote.origin.push=...' {unreadable}"],
                ["returned", None],
            ],
        )


# What the walker marks a directory or variable a compound body may have set.
BODY_CD = {"unresolved": "a cd inside an if/while/for/case body"}
BODY_SET = "$(set only if an if/while/for/case body ran)"


class Walker(Direct):
    """The helpers iter_git_calls reads a command's tokens with (slice #508)."""

    def test_command_head_skips_assignments_and_wrappers(self) -> None:
        self.returns(
            {
                'command_head(["cd"], 0)': -1,
                'command_head(["a", "cd"], 1)': 0,
                'command_head(["a", "builtin", "X=1", "cd"], 3)': 0,
                'command_head(["X=1", "command", "cd"], 2)': -1,
                'command_head(["a", ";", "cd"], 2)': 1,
            }
        )

    def test_at_command_start(self) -> None:
        self.returns(
            {
                'at_command_start(["cd", "x"], 0)': True,
                'at_command_start(["echo", "cd"], 1)': False,
                'at_command_start(["a", "b", "cd"], 2)': False,
                'at_command_start(["a", ";", "cd"], 2)': True,
                'at_command_start(["X=1", "cd"], 1)': True,
            }
        )

    def test_assignment_only(self) -> None:
        self.returns(
            {
                'assignment_only(["A=1"], 0)': True,
                'assignment_only(["A=1", "B=2", ";", "ls"], 0)': True,
                'assignment_only(["A=1", "&&", "ls"], 0)': True,
                'assignment_only(["A=1", "ls"], 0)': False,
                'assignment_only(["ls"], 0)': False,
                'assignment_only(["ls", "A=1"], 1)': True,
            }
        )

    def test_is_argument_of_a_command_that_only_prints_or_searches(self) -> None:
        self.returns(
            {
                'is_argument(["echo", "git"], 1)': True,
                'is_argument(["git"], 0)': False,
                'is_argument(["a", ";", "echo", "git"], 3)': True,
                'is_argument(["echo", "x", ";", "git"], 3)': False,
                'is_argument(["X=1", "echo", "git"], 2)': True,
                'is_argument(["echo", "x", "git"], 2)': True,
                'is_argument(["X=1", "git"], 1)': False,
                'is_argument(["sudo", "git"], 1)': False,
                'is_argument(["if", "grep", "git"], 2)': True,
                # Wrappers start no command of their own.
                'is_argument(["time", "echo", "git"], 2)': False,
                'is_argument(["!", "echo", "git"], 2)': False,
                'is_argument(["builtin", "echo", "git"], 2)': False,
                'is_argument(["echo", "git", "X=1"], 2)': True,
            }
        )

    def test_in_pipeline(self) -> None:
        self.returns(
            {
                'in_pipeline(["a", "|", "cd", "x"], 2, 3)': True,
                'in_pipeline(["|", "cd", "x"], 1, 2)': True,
                'in_pipeline(["cd", "x", "|", "cat"], 0, 2)': True,
                'in_pipeline(["cd", "x", "|&", "cat"], 0, 2)': True,
                'in_pipeline(["cd", "x", ";", "a", "|", "b"], 0, 2)': False,
                'in_pipeline(["cd", "x", "&&", "a", "|", "b"], 0, 2)': False,
                'in_pipeline(["cd", "x"], 0, 2)': False,
                'in_pipeline(["a", ";", "cd", "x"], 2, 4)': False,
                'in_pipeline(["cd", "x", ";", "a", "|"], 0, 2)': False,
            }
        )

    def test_runs_conditionally(self) -> None:
        self.returns(
            {
                'runs_conditionally(["false", "&&", "cd", "x"], 2)': True,
                'runs_conditionally(["a", "||", "X=1", "cd"], 3)': True,
                'runs_conditionally(["a", "&&", "b", "cd"], 3)': True,
                'runs_conditionally(["&&", "cd"], 1)': True,
                'runs_conditionally(["a", ";", "cd", "x"], 2)': False,
                'runs_conditionally(["a", "&&", "b", ";", "cd"], 4)': False,
                'runs_conditionally(["(", "cd"], 1)': False,
                'runs_conditionally(["cd"], 0)': False,
                'runs_conditionally(["cd", "x", "&&"], 0)': False,
            }
        )

    def test_list_end(self) -> None:
        self.returns(
            {
                'list_end(["a", ";", "b"], 0)': 1,
                'list_end(["a", "b"], 0)': None,
                'list_end(["x", ";", "a", ";"], 2)': 3,
                'list_end(["a", ")", ";"], 0)': 1,
                'list_end(["(", "a", ";", "b", ")", ";"], 0)': 5,
                'list_end(["(", "(", ")", ";", ")", "\\n"], 0)': 5,
                'list_end(["a", "&&", "b", "||", "c"], 0)': None,
            }
        )

    def test_first_or(self) -> None:
        self.returns(
            {
                'first_or(["a", "||", "b"], 0, None)': 1,
                'first_or(["a", "&&", "b"], 0, None)': None,
                'first_or(["x", "||", "a", "||"], 2, None)': 3,
                'first_or(["a", "||", "b"], 0, 1)': None,
                'first_or(["(", "a", "||", "b", ")", "||", "c"], 0, None)': 5,
                'first_or(["(", "||", ")"], 0, None)': None,
                'first_or(["a", ")", "||"], 0, None)': None,
                'first_or(["a", "&&", "b", "||"], 0, None)': 3,
                'first_or(["a", "}", "||"], 0, None)': 2,
            }
        )

    def test_background_end(self) -> None:
        self.returns(
            {
                'background_end(["cd", "x", "&&", "git", "commit", "&"], 2)': 5,
                'background_end(["cd", "x", ";", "a", "&"], 2)': None,
                'background_end(["cd", "x", ")", "&"], 2)': None,
                'background_end(["(", "a", "&", ")", "&"], 0)': 4,
                'background_end(["(", "a", ";", ")", "&"], 0)': 4,
                'background_end(["(", ")", ")", "&"], 0)': None,
                'background_end(["a", ")", "(", "&"], 0)': None,
                'background_end(["a", "!", "b"], 0)': None,
                'background_end(["a", "b"], 0)': None,
            }
        )

    def test_command_env_starts_at_the_command(self) -> None:
        self.returns(
            {
                'command_env(["GIT_DIR=x", "git"], 1, {})': {"GIT_DIR": "x"},
                'command_env(["GIT_DIR=x", ";", "git"], 2, {})': {},
                'command_env(["GIT_DIR=x", "command", "git"], 2, {})': {"GIT_DIR": "x"},
                'command_env(["GIT_DIR=x", "time", "git"], 2, {})': {"GIT_DIR": "x"},
                'command_env(["GIT_DIR=x", "if", "git"], 2, {})': {},
                'command_env(["a", "&&", "GIT_DIR=y", "git"], 3, {"GIT_DIR": "e"})': {"GIT_DIR": "y"},
                'command_env(["git"], 0, {"GIT_DIR": "e", "CDPATH": "c"})': {"GIT_DIR": "e"},
                'command_env(["GIT_DIR=x", "git", "GIT_WORK_TREE=w"], 1, {})': {"GIT_DIR": "x"},
                'command_env(["GIT_DIR=a", ";", "GIT_DIR=b", ";", "GIT_WORK_TREE=c", "git"], 5, {})': {
                    "GIT_WORK_TREE": "c"
                },
                'command_env(["a", ";", "GIT_DIR=x", "GIT_WORK_TREE=w", "git"], 4, {})': {
                    "GIT_DIR": "x",
                    "GIT_WORK_TREE": "w",
                },
            }
        )


class CompoundBodies(Direct):
    """Branches: what a body of an if/while/for/case may have changed."""

    # A value equal to the entry's but another object, so an identity test
    # cannot stand in for equality.
    SAME = '"".join(["id", "x"])'

    def test_a_new_compound_has_changed_nothing(self) -> None:
        self.returns({'Branches("if", "/a", {}, []).cwd_changed': False})

    def note(self, cwd: str, env: str, stack: str) -> str:
        entry = 'Branches("if", "/a", {"GIT_DIR": "x", "GIT_INDEX_FILE": "idx", "CDPATH": "c"}, ["/s"])'
        return f"b = {entry}\nb.note({cwd}, {env}, {stack})\nresult = [b.cwd_changed, b.env_changed]"

    def test_note_marks_what_differs_from_the_entry(self) -> None:
        unchanged = f'{{"GIT_DIR": "x", "GIT_INDEX_FILE": {self.SAME}, "CDPATH": "c"}}'
        changed = f'{{"GIT_DIR": "y", "GIT_INDEX_FILE": {self.SAME}, "GIT_WORK_TREE": "w"}}'
        got = self.run_snippets(
            self.note('"".join(["/", "a"])', unchanged, '["/s"]'),
            self.note('"/b"', unchanged, '["/s"]'),
            self.note('Unresolved("x")', unchanged, '["/s"]'),
            self.note('"/a"', unchanged, "[]"),
            self.note('"/a"', unchanged, '["/s", "/t"]'),
            self.note('"/a"', changed, '["/s"]'),
        )
        self.assertEqual(
            got,
            [
                ["returned", [False, []]],
                ["returned", [True, []]],
                ["returned", [True, []]],
                ["returned", [True, []]],
                ["returned", [True, []]],
                ["returned", [False, ["CDPATH", "GIT_DIR", "GIT_WORK_TREE"]]],
            ],
        )

    def test_restart_starts_from_the_condition_or_the_entry(self) -> None:
        entry = 'b = Branches("if", "/a", {"GIT_DIR": "x"}, ["/s"])\n'
        self.assertEqual(
            self.run_snippets(entry + "result = b.restart()", entry + 'b.start = ("/t", {}, [])\nresult = b.restart()'),
            [["returned", ["/a", {"GIT_DIR": "x"}, ["/s"]]], ["returned", ["/t", {}, []]]],
        )

    def blend(self, cwd: str, env: str, stack: str, start: str = "") -> str:
        entry = 'b = Branches("case", "/a", {"GIT_DIR": "x", "GIT_INDEX_FILE": "idx", "CDPATH": "c"}, ["/s"])\n'
        return entry + (f"b.start = {start}\n" if start else "") + f"result = b.blend({cwd}, {env}, {stack})"

    def test_blend_makes_whatever_differs_from_the_start_unknown(self) -> None:
        unchanged = f'{{"GIT_DIR": "x", "GIT_INDEX_FILE": {self.SAME}, "CDPATH": "c"}}'
        changed = f'{{"GIT_DIR": "y", "GIT_INDEX_FILE": {self.SAME}, "GIT_WORK_TREE": "w"}}'
        entry_env = {"GIT_DIR": "x", "GIT_INDEX_FILE": "idx", "CDPATH": "c"}
        got = self.run_snippets(
            self.blend('"".join(["/", "a"])', unchanged, '["/s"]'),
            self.blend('"/b"', unchanged, '["/s"]'),
            self.blend('Unresolved("x")', unchanged, '["/s"]'),
            self.blend('"/a"', unchanged, "[]"),
            self.blend('"/a"', unchanged, '["/s", "/t"]'),
            self.blend('"/a"', changed, '["/s"]'),
            self.blend('"/t"', "{}", "[]", start='("/t", {}, [])'),
        )
        self.assertEqual(
            got,
            [
                ["returned", ["/a", entry_env, ["/s"]]],
                ["returned", [BODY_CD, entry_env, ["/s"]]],
                ["returned", [BODY_CD, entry_env, ["/s"]]],
                ["returned", [BODY_CD, entry_env, []]],
                ["returned", [BODY_CD, entry_env, ["/s", "/t"]]],
                [
                    "returned",
                    ["/a", {"GIT_DIR": BODY_SET, "GIT_INDEX_FILE": "idx", "GIT_WORK_TREE": BODY_SET, "CDPATH": BODY_SET}, ["/s"]],
                ],
                ["returned", ["/t", {}, []]],
            ],
        )

    def test_after_makes_whatever_a_body_changed_unknown(self) -> None:
        entry = 'b = Branches("while", "/a", {"GIT_DIR": "x", "CDPATH": "c"}, ["/s"])\n'
        self.assertEqual(
            self.run_snippets(
                entry + "result = b.after()",
                entry + 'b.cwd_changed, b.env_changed = True, {"GIT_DIR"}\nresult = b.after()',
            ),
            [
                ["returned", ["/a", {"GIT_DIR": "x", "CDPATH": "c"}, ["/s"]]],
                ["returned", [BODY_CD, {"GIT_DIR": BODY_SET, "CDPATH": "c"}, ["/s"]]],
            ],
        )


class Walk(Direct):
    """iter_git_calls on token lists (slice #509): each yielded call as
    [sub, args, cwd, git_dir, work_tree, env, overrides, pos, end], at most six,
    taken lazily so a walk that never ends still answers. A soft push yields
    an unknown repository instead of refusing. Tokens from tokenize() are new
    strings each, where list literals share one object per text."""

    def assert_calls(self, cases: list[tuple[str, list]]) -> None:
        got = self.run_snippets(*(f"result = {expression}" for expression, _ in cases))
        self.assertEqual(got, [expected for _, expected in cases])

    def assert_walks(self, cases: list[tuple[str, bool, list]]) -> None:
        snippets = (
            "result = [list(call) for call in itertools.islice(iter_git_calls("
            f"{tokens}, {{'push'}}, frozenset({['push'] if soft else []!r})), 6)]"
            for tokens, soft, _ in cases
        )
        got = self.run_snippets(*snippets)
        self.assertEqual(got, [expected for _, _, expected in cases])

    def test_cd_dir_takes_the_first_cdpath_entry_that_holds_the_target(self) -> None:
        self.assertEqual(
            self.run_snippets(
                f"d = {str(outside(self))!r}\nos.makedirs(d + '/b/x')\n"
                "result = [cd_dir('x', '/r', '/nope:' + d + '/b') == d + '/b/x', cd_dir('x', d + '/b', '/nope:') == d + '/b/./x']"
            ),
            [["returned", [True, True]]],
        )

    def test_cd_p_follows_links_and_cd_l_keeps_them(self) -> None:
        self.assertEqual(
            self.run_snippets(
                f"d = os.path.realpath({str(outside(self))!r})\nos.makedirs(d + '/real')\n"
                "os.symlink(d + '/real', d + '/link')\n"
                "calls = [list(iter_git_calls(tokenize(f'cd {o} {d}/link; git push'), {'push'}))[0][2] for o in ('-L', '-P', '')]\n"
                "result = [c == d + '/link' for c in calls] + [calls[1] == d + '/real']"
            ),
            [["returned", [True, False, True, True]]],
        )

    def test_command_env_reads_env_s_options(self) -> None:
        self.assert_calls(
            [
                ('command_env(["sudo", "-i", "git"], 2, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(["sudo", "-u", "GIT_DIR", "git"], 3, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(["env", "FOO", "GIT_DIR=y", "git"], 3, {})', ['returned', {'GIT_DIR': 'y'}]),
                ('command_env(["X", "GIT_DIR=y", "git"], 2, {})', ['returned', {'GIT_DIR': 'y'}]),
                ('command_env(["env", "-u", "GIT_DIR", "git"], 3, {"GIT_DIR": "e"})', ['returned', {}]),
                ('command_env(["env", "X=1", "-u", "GIT_DIR", "git"], 4, {"GIT_DIR": "e"})', ['returned', {}]),
                ('command_env(["env", "-u", "-i", "git"], 3, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(["env", "-u", "X", "GIT_DIR=y", "git"], 4, {})', ['returned', {'GIT_DIR': 'y'}]),
                ('command_env(["-uGIT_DIR", "git"], 1, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(["env", "--unset=GIT_DIR", "git"], 2, {"GIT_DIR": "e"})', ['returned', {}]),
                ('command_env(["env", "-uGIT_DIR", "git"], 2, {"GIT_DIR": "e"})', ['returned', {}]),
                ('command_env(["env", "-u", "git"], 2, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(["env", "--unset", "git"], 2, {"GIT_DIR": "e"})', ['returned', {'GIT_DIR': 'e'}]),
                ('command_env(tokenize("env -u GIT_DIR git"), 3, {"GIT_DIR": "e"})', ['returned', {}]),
                ('command_env(["a"] * 300 + ["git", "push", "GIT_DIR=z"], 300, {})', ['returned', {}]),
            ]
        )

    def test_cd_path_reads_the_cd_s_own_prefix_first(self) -> None:
        self.assert_calls(
            [
                ('cd_path(["Z=1", "cd", "x"], 1, {"CDPATH": "/e"})', ['returned', '/e']),
                ('cd_path(["A=1", "cd", "x"], 1, {})', ['returned', '']),
                ('cd_path(["CDPATH=/c", "builtin", "cd", "x"], 2, {})', ['returned', '/c']),
                ('cd_path(["CDPATH=/c", ";", "cd", "x"], 2, {})', ['returned', '']),
                ('cd_path(["CDPATH=/c", "command", "Z=1", "cd"], 3, {})', ['returned', '/c']),
                ('cd_path(["cd", "x"], 0, {"CDPATH": "/e"})', ['returned', '/e']),
                ('cd_path(tokenize("CDPATH=/c cd x"), 1, {})', ['returned', '/c']),
            ]
        )

    def test_cd_dir_searches_cdpath_as_bash_does(self) -> None:
        self.assert_calls(
            [
                ('cd_dir("x", Unresolved("y"), "/a")', ['returned', {'unresolved': 'CDPATH=/a cd x'}]),
                ('cd_dir("x", "/r", "~/a")', ['returned', {'unresolved': 'CDPATH=~/a cd x'}]),
                ('cd_dir("x", "/r", "/nonexistent-q")', ['returned', '/r/x']),
                ('cd_dir("x", "/r", "$C")', ['returned', {'unresolved': 'CDPATH=$C cd x'}]),
                ('cd_dir("./x", "/r", "/a")', ['returned', '/r/./x']),
            ]
        )

    def test_is_redirect(self) -> None:
        self.assert_calls(
            [
                ("is_redirect('<>&|')", ['returned', True]),
                ("is_redirect('a>')", ['returned', False]),
                ("is_redirect('>')", ['returned', True]),
                ("is_redirect('&')", ['returned', False]),
                ("is_redirect('')", ['returned', False]),
                ("is_redirect('2>')", ['returned', False]),
                ("is_redirect('>>')", ['returned', True]),
                ("is_redirect('|')", ['returned', False]),
            ]
        )

    def test_the_walk_ends_with_its_tokens(self) -> None:
        self.assert_walks(
            [
                ('["git"]', False, ['returned', []]),
                ('["git", "-C", "x"]', False, ['returned', []]),
                ('["git", "push", ";", "cd"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 2]]]),
                ('["git", "-C"]', False, ['returned', []]),
                ('["git", "-C", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
                ('["cd", "/a", "git", "push"]', False, ['returned', []]),
                ('["git", "-C", "push"]', False, ['returned', []]),
                ('["git", "push", ">"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 4]]]),
                ('["git", "push", ">", "f"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 4]]]),
                ('["cd", "/a", ">"]', False, ['returned', []]),
                ('["cd", "/a", "||"]', False, ['returned', []]),
                ('["cd", "/a"]', False, ['returned', []]),
            ]
        )

    def test_a_list_that_may_be_skipped_leaves_its_changes_unknown(self) -> None:
        self.assert_walks(
            [
                ('["cd", "/a", ";", "false", "&&", "cd", "/a", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 8, 10]]]),
                ('["export", "GIT_DIR=/a", ";", "false", "&&", "export", "X=1", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 8, 10]]]),
                ('["false", "&&", "export", "GIT_DIR=/x", ";", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_DIR is set from a value this guard cannot resolve ('$(set only if an earlier && or || ran it)')."]),
                ('["export", "GIT_DIR=/a", ";", "false", "&&", "export", "GIT_DIR=/b", ";", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_DIR is set from a value this guard cannot resolve ('$(set only if an earlier && or || ran it)')."]),
                ('["export", "GIT_DIR=/a", ";", "false", "&&", "export", "GIT_DIR=/a", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 8, 10]]]),
                ('["export", "GIT_DIR=/a", ";", "false", "&&", "unset", "GIT_DIR", ";", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_DIR is set from a value this guard cannot resolve ('$(set only if an earlier && or || ran it)')."]),
                ('tokenize("cd /a; false && cd /a; git push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 8, 10]]]),
                ('tokenize("export GIT_DIR=/a; false && export GIT_DIR=/a; git push")', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 8, 10]]]),
                ('["cd", "/a", "|", "true", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('["cd", "/a", "&&", "true", "&", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('["cd", "/a", "||", "exit", "1", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 6, 8]]]),
                ('["cd", "/a", "||", "true", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 5, 7]]]),
                ('["cd", "/a", "||", "exit"]', False, ['returned', []]),
                ('["cd", "/a", "||", "return", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 5, 7]]]),
                ('["false", "&&", "cd", "/a", "||", "exit", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 7, 9]]]),
                ('["cd", "-P", "/a", "||", "exit", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 6, 8]]]),
                ('tokenize("x x x; cd /a || exit 1; git push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 10, 12]]]),
            ]
        )

    def test_compound_bodies(self) -> None:
        self.assert_walks(
            [
                ('["while", "c", ";", "do", "if", "d", ";", "then", "cd", "/x", ";", "fi", ";", "done", ";", "git", "push"]', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory 'a cd inside an if/while/for/case body'."]),
                ('["cd", "/a", ";", "while", "c", ";", "do", "if", "d", ";", "then", "cd", "/x", ";", "fi", ";", "git", "push", ";", "done"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 16, 18]]]),
                ('["while", "c", ";", "do", "cd", "/b", ";", "if", "d", ";", "then", "true", ";", "fi", ";", "git", "push", ";", "done"]', True, ['returned', [['push', [], '/b', None, None, {}, [], 15, 17]]]),
                ('["if", "c", ";", "then", "cd", "/x", ";", "else", "git", "push", ";", "fi"]', False, ['returned', [['push', [], None, None, None, {}, [], 8, 10]]]),
                ('["if", "c", ";", "then", "cd", "/x", ";", "elif", "d", ";", "then", "git", "push", ";", "fi"]', False, ['returned', [['push', [], None, None, None, {}, [], 11, 13]]]),
                ('["if", "c", ";", "then", "cd", "/x", ";", "fi", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 9, 11]]]),
                ('tokenize("if a; then cd /x ;; git push; fi")', True, ['returned', [['push', [], '/x', None, None, {}, [], 7, 9]]]),
                ('tokenize("for x in a; do cd /a; else git push; done")', True, ['returned', [['push', [], '/a', None, None, {}, [], 10, 12]]]),
                ('tokenize("while a; do cd /a; elif b; then git push; done")', True, ['returned', [['push', [], '/a', None, None, {}, [], 11, 13]]]),
                ('["for", "x", "in", "a", ";", "do", "git", "push", ";", "done"]', False, ['returned', [['push', [], None, None, None, {}, [], 6, 8]]]),
                ('["echo", "in", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
            ]
        )

    def test_case_arms(self) -> None:
        self.assert_walks(
            [
                ('["case", "x", "in", "esac", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('tokenize("case x in esac; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('["case", "x", "in", "a", ")", "cd", "/q", ";;", "b", ")", "git", "push", ";;", "esac"]', False, ['returned', [['push', [], None, None, None, {}, [], 10, 12]]]),
                ('["case", "x", "in", "a", ")", "cd", "/q", ";&", "b", ")", "git", "push", ";;", "esac"]', False, ['returned', [['push', [], '/q', None, None, {}, [], 10, 12]]]),
                ('["case", "x", "in", "a", ")", "cd", "/q", ";;&", "b", ")", "git", "push", ";;", "esac"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 10, 12]]]),
                ('["case", "x", "in", "zz", ")", "cd", "/q", ";;", "esac", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 10, 12]]]),
                ('tokenize("case x in a) true ;; cd) git push ;; esac")', True, ['returned', [['push', [], None, None, None, {}, [], 9, 11]]]),
                ('tokenize("case x in a) true ;; pushd) git push ;; esac")', True, ['returned', [['push', [], None, None, None, {}, [], 9, 11]]]),
                ('tokenize("case x in (cd) git push ;; esac")', True, ['returned', [['push', [], None, None, None, {}, [], 6, 8]]]),
                ('tokenize("( case x in a) cd /q ;; esac ); git push")', True, ['returned', [['push', [], None, None, None, {}, [], 12, 14]]]),
                ('tokenize("( case a in b) cd /q ;; esac ); git push")', True, ['returned', [['push', [], None, None, None, {}, [], 12, 14]]]),
                ('tokenize("( case x in (a) cd /q ;; esac ); git push")', True, ['returned', [['push', [], None, None, None, {}, [], 13, 15]]]),
                ('tokenize("( case x in a|b) cd /q ;; esac ); git push")', True, ['returned', [['push', [], None, None, None, {}, [], 14, 16]]]),
            ]
        )

    def test_cd_pushd_and_popd(self) -> None:
        self.assert_walks(
            [
                ('["(", "cd", "/a", ")", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('[")", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 1, 3]]]),
                ('["cd", "-P", "/a", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 4, 6]]]),
                ('["cd", "-L", "/a/../b", ";", "git", "push"]', False, ['returned', [['push', [], '/b', None, None, {}, [], 4, 6]]]),
                ('["cd", "-e", "-@", "/a", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 5, 7]]]),
                ('["cd", "--", "/a", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 4, 6]]]),
                ('["cd", "/a", ">", "log", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 5, 7]]]),
                ('["cd", "/a", "/b", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 4, 6]]]),
                ('["cd", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 2, 4]]]),
                ('["cd"]', True, ['returned', []]),
                ('["pushd", "/a", ";", "popd", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('["pushd", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 2, 4]]]),
                ('["popd", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 2, 4]]]),
                ('["cd", "/a", ";", "pushd", "/b", ";", "popd", ";", "git", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 8, 10]]]),
                ('tokenize("cd /a; cd /b; popd; git push")', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory 'popd'."]),
                ('tokenize("pushd /a; popd; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 5, 7]]]),
                ('tokenize("popd; git push")', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory 'popd'."]),
                ('tokenize("cd; git push")', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory '~'."]),
                ('tokenize("pushd; git push")', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory 'pushd'."]),
                ('tokenize("cd -P /a; git push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 4, 6]]]),
                ('tokenize("cd -L /a; git push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 4, 6]]]),
            ]
        )

    def test_export_unset_and_assignments(self) -> None:
        self.assert_walks(
            [
                ('["export", "-n", "GIT_DIR=/a", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 4, 6]]]),
                ('["export", "GIT_DIR=/a", ";", "export", "-n", "GIT_DIR", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 7, 9]]]),
                ('["GIT_DIR=/a", ";", "export", "GIT_DIR", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 5, 7]]]),
                ('["GIT_DIR=/a", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 2, 4]]]),
                ('["export", "GIT_DIR=/a", ";", "GIT_DIR=/b", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/b'}, [], 5, 7]]]),
                ('["cd", "/r", ";", "CDPATH=/c", ";", "cd", "x", ";", "git", "push"]', False, ['returned', [['push', [], '/r/x', None, None, {}, [], 8, 10]]]),
                ('["unset", "GIT_DIR", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
                ('["export", "GIT_DIR=/a", ";", "unset", "GIT_DIR", ";", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 6, 8]]]),
                ('tokenize("zz=1 GIT_DIR=/a; export GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 6, 8]]]),
                ('tokenize("export -n GIT_DIR=/a; export GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 7, 9]]]),
                ('tokenize("export -n GIT_DIR; export GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 7, 9]]]),
                ('tokenize("export GIT_DIR=/a; export -n GIT_DIR; export GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 10, 12]]]),
                ('tokenize("CDPATH=$C; cd x; git push")', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 5, 7]]]),
                ('tokenize("unset GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
                ('tokenize("export GIT_DIR=/a; unset GIT_DIR; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 6, 8]]]),
                ('tokenize("export -f GIT_DIR=/a; git push")', False, ['returned', [['push', [], None, None, None, {'GIT_DIR': '/a'}, [], 4, 6]]]),
            ]
        )

    def test_git_s_own_options(self) -> None:
        self.assert_walks(
            [
                ('["git", "-C", "/a", "-C", "b", "push"]', False, ['returned', [['push', [], '/a/b', None, None, {}, [], 0, 6]]]),
                ('["git", "-C=/a", "push"]', False, ['returned', [['push', [], '/a', None, None, {}, [], 0, 3]]]),
                ('["git", "--git-dir", "/g", "--work-tree", "/w", "push"]', False, ['returned', [['push', [], None, '/g', '/w', {}, [], 0, 6]]]),
                ('["git", "--git-dir=/g", "--work-tree=/w", "push"]', False, ['returned', [['push', [], None, '/g', '/w', {}, [], 0, 4]]]),
                ('["git", "-c", "a.b=c", "--config-env", "x=Y", "push"]', False, ['returned', [['push', [], None, None, None, {}, [['-c', 'a.b=c'], ['--config-env', 'x=Y']], 0, 6]]]),
                ('["git", "--namespace", "n", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 4]]]),
                ('["git", "--bare", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 3]]]),
                ('["git", "push", "origin", ">", "log", "main", "2>&1"]', False, ['returned', [['push', ['origin', 'main', '2>&1'], None, None, None, {}, [], 0, 7]]]),
                ('["git", "push", "a", "&&", "git", "push", "b"]', False, ['returned', [['push', ['a'], None, None, None, {}, [], 0, 3], ['push', ['b'], None, None, None, {}, [], 4, 7]]]),
                ('["git", "commit", "&&", "git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
                ('["git", "-C", "$D", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 0, 4]]]),
                ('["git", "--git-dir", "$G", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 0, 4]]]),
                ('["git", "--work-tree", "~/w", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 0, 4]]]),
                ('["GIT_DIR=$X", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 1, 3]]]),
                ('["GIT_DIR=~/x", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 1, 3]]]),
                ('["GIT_DIR=$X", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_DIR is set from a value this guard cannot resolve ('$X')."]),
                ('["GIT_DIR=~/x", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_DIR is set from a value this guard cannot resolve ('~/x')."]),
                ('["GIT_DIR=/x", "GIT_WORK_TREE=$W", "git", "push"]', False, ['exited', 2, "BLOCKED: GIT_WORK_TREE is set from a value this guard cannot resolve ('$W')."]),
                ('["echo", "git", "push"]', False, ['returned', []]),
                ('["/usr/bin/git", "push"]', False, ['returned', [['push', [], None, None, None, {}, [], 0, 2]]]),
                ('["cd", "$X", ";", "git", "status"]', False, ['returned', []]),
                ('tokenize("git -C /a push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 0, 4]]]),
                ('tokenize("git -c a=b push")', False, ['returned', [['push', [], None, None, None, {}, [['-c', 'a=b']], 0, 4]]]),
                ('tokenize("git push -C")', False, ['returned', [['push', ['-C'], None, None, None, {}, [], 0, 3]]]),
            ]
        )

    def test_past_the_small_integers_python_shares(self) -> None:
        self.assert_walks(
            [
                ('["a"] * 300 + [";"] + ["cd"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "/a"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "-P"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "--"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "/a", ">"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["export", "X=1"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["export"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["git", "-C"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["git", "-C", "/a"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["git", "push", "x"]', True, ['returned', [['push', ['x'], None, None, None, {}, [], 301, 304]]]),
                ('["a"] * 300 + [";"] + ["git", "push", ">"]', True, ['returned', [['push', [], None, None, None, {}, [], 301, 305]]]),
                ('["a"] * 300 + [";"] + ["git", "push", ">", "f", "x"]', True, ['returned', [['push', ['x'], None, None, None, {}, [], 301, 306]]]),
                ('["a"] * 300 + [";"] + ["git"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "/a", "||"]', True, ['returned', []]),
                ('["a"] * 300 + [";"] + ["cd", "/a", "/b"]', True, ['returned', []]),
            ]
        )

    def test_the_walk_moves_on_past_what_each_step_took(self) -> None:
        self.assert_walks(
            [
                ('["git", "git", "push"]', False, ['returned', []]),
                ('["git", "-c=a.b=c", "push"]', False, ['returned', [['push', [], None, None, None, {}, [['-c', 'a.b=c']], 0, 3]]]),
                ('["git", "-C", "$D", "push", ";", "git", "push"]', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 0, 4], ['push', [], None, None, None, {}, [], 5, 7]]]),
                ('tokenize("cd -; git push")', False, ['exited', 2, "BLOCKED: cannot statically resolve the directory '-'."]),
                ('tokenize("cd /a /b /c; git push")', True, ['returned', [['push', [], {'unresolved': 'push'}, None, None, {}, [], 5, 7]]]),
                ('tokenize("cd -P -L /a; git push")', False, ['returned', [['push', [], '/a', None, None, {}, [], 5, 7]]]),
                ('tokenize("if c; then cd /x; else git push; fi")', True, ['returned', [['push', [], None, None, None, {}, [], 8, 10]]]),
                ('tokenize("export -n GIT_DIR=/a; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 4, 6]]]),
                # An assignment alone keeps a new variable unexported, whatever its first word.
                ('tokenize("zz=1 GIT_DIR=/a; git push")', False, ['returned', [['push', [], None, None, None, {}, [], 3, 5]]]),
                ('tokenize("( cd /a && true ); git push")', False, ['returned', [['push', [], None, None, None, {}, [], 7, 9]]]),
                # Past index 256, where Python no longer shares one int per value.
                ('tokenize("true; " * 150 + "git -C /r push")', False, ['returned', [['push', [], '/r', None, None, {}, [], 300, 304]]]),
            ]
        )


class AnsiCProbe(GuardRun):
    def test_ansi_c_quoting_in_a_push_is_refused(self) -> None:
        self.assert_refuses(
            "echo $'x'; git push origin main",
            "BLOCKED: this command mixes ANSI-C/locale quoting ($'...') with a git push",
        )


class PushArgsAndGit(Direct):
    """check_push_args, ansi_char, the git_* readers and the commit options
    (slice #510). The git readers run against a repository made in the
    test's own temp folder."""

    # A repository whose origin pushes with a forcing refspec, and a call into
    # it; `broken` names a PATH where git cannot start.
    REPO = "import subprocess, io, contextlib\nr = OUT + '/repo'\nsubprocess.run(['git', 'init', '-q', r], check=True)\nsubprocess.run(['git', '-C', r, 'config', 'remote.origin.push', '+refs/heads/*:refs/heads/*'], check=True)\ncall = GitCall('push', [], r, None, None, {}, [], 0, 1)\nbroken = call._replace(env={'PATH': OUT + '/no-bin'})\n"
    # git_strict's refusal names the first line of git's own error, whatever
    # this git's words are.
    STRICT = "git_args = {args}\nfirst = subprocess.run(['git', '-C', r, *git_args], capture_output=True, text=True).stderr.strip().splitlines()[0]\nsaid = io.StringIO()\nwith contextlib.redirect_stderr(said):\n    try:\n        git_strict(git_args, call)\n        result = 'returned'\n    except SystemExit as end:\n        result = [end.code, said.getvalue().split(chr(10))[0] == 'BLOCKED: could not inspect the repository this commit targets (git ' + ' '.join(git_args) + ': ' + first + '), so the paired-change check cannot run. Fix the repository state or run the commit from inside the repository.']"

    def test_check_push_args_reads_options_and_refspecs(self) -> None:
        self.assert_snippets(
            [
                ('result = check_push_args(["origin", "main"])', ['returned', ['origin', 'main']]),
                ('result = check_push_args(["-o", "+x", "origin"])', ['returned', ['origin']]),
                ('result = check_push_args(["--push-option", "+x", "origin", "main"])', ['returned', ['origin', 'main']]),
                ('result = check_push_args(["-o", "a", "origin"])', ['returned', ['origin']]),
                ('result = check_push_args(["--repo", "+x"])', ['returned', []]),
                ('result = check_push_args(["-q", "origin"])', ['returned', ['origin']]),
                ('result = check_push_args(["-u", "origin"])', ['returned', ['origin']]),
                ('result = check_push_args(["--", "x"])', ['returned', ['x']]),
                ('result = check_push_args(["-o", "x", "-f"])', ['exited', 2, "BLOCKED: 'git push -f' is forbidden."]),
                ('result = check_push_args(["--mirror"])', ['exited', 2, "BLOCKED: 'git push --mirror' force-updates and deletes remote refs."]),
                ('result = check_push_args(["--force-with-lease"])', ['exited', 2, "BLOCKED: 'git push --force-with-lease' is forbidden."]),
                ('result = check_push_args(["--force"])', ['exited', 2, "BLOCKED: 'git push --force' is forbidden."]),
                ('result = check_push_args(["-f"])', ['exited', 2, "BLOCKED: 'git push -f' is forbidden."]),
                ('result = check_push_args(["-uf"])', ['exited', 2, "BLOCKED: 'git push -f' is forbidden."]),
                ('result = check_push_args(["origin", "+main"])', ['exited', 2, "BLOCKED: a '+' refspec on git push forces the update."]),
                ('result = check_push_args(["+main"])', ['exited', 2, "BLOCKED: a '+' refspec on git push forces the update."]),
            ]
        )

    def test_ansi_c_escapes_decode_as_bash_does(self) -> None:
        self.assert_snippets(
            [
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\x41')", ['returned', 'A']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\x')", ['returned', '\\x']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\x4')", ['returned', '\x04']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\u263a')", ['returned', '☺']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\U0010FFFF')", ['returned', '\U0010ffff']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\U00110000')", ['returned', '�']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\101')", ['returned', 'A']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\475')", ['returned', '=']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\12')", ['returned', '\n']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\cI')", ['returned', '\t']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\cL')", ['returned', '\x0c']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\c1')", ['returned', '\x11']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\c')", ['returned', '\\c']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\n')", ['returned', '\n']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\q')", ['returned', '\\q']),
                ("result = ANSI_ESCAPE.sub(ansi_char, '\\\\8')", ['returned', '\\8']),
                ('result = plain_quoting("$\'a b\'")', ['returned', "'a b'"]),
                ('result = plain_quoting(\'$"x"\')', ['returned', '"x"']),
                ('result = plain_quoting("$\'\\\\U0010FFFF\'")', ['returned', "'\U0010ffff'"]),
            ]
        )

    def test_git_reads_the_repository_the_call_targets(self) -> None:
        self.assert_snippets(
            [
                # git_run gives git 10 seconds: read off a stand-in for subprocess.
                ("import types\nG = git_run.__globals__\nsaved = G['subprocess']\nG['subprocess'] = types.SimpleNamespace(run=lambda *a, **k: k)\ntry:\n    result = git_run(['status'], GitCall('push', [], None, None, None, {}, [], 0, 1))['timeout']\nfinally:\n    G['subprocess'] = saved", ['returned', 10]),
                (self.REPO + "result = git_out(['config', '--get-all', 'remote.origin.push'], call)", ['returned', '+refs/heads/*:refs/heads/*\n']),
                (self.REPO + "result = git_out(['config', '--get-all', 'remote.origin.push'], broken)", ['returned', '']),
                (self.REPO + "result = [config_force_refspec('origin', call), config_force_refspec('upstream', call)]", ['returned', [True, False]]),
                (self.REPO + "result = git_run(['config', '--get', 'core.x'], call._replace(overrides=[('-c', 'core.x=y')])).stdout", ['returned', 'y\n']),
                (self.REPO + "p = git_run(['config', '--get', 'core.x'], call._replace(overrides=[('--config-env', 'core.x=V')]))\nresult = [p.returncode, p.stdout]", ['returned', [1, '']]),
                (self.REPO + "result = git_run(['config', '--get', 'remote.origin.push'], call._replace(cwd=OUT, git_dir=r + '/.git')).stdout", ['returned', '+refs/heads/*:refs/heads/*\n']),
                (self.REPO + "result = git_run(['rev-parse', '--show-toplevel'], call._replace(cwd=OUT, git_dir=r + '/.git', work_tree=OUT)).stdout.strip() == os.path.realpath(OUT)", ['returned', True]),
                (self.REPO + "saved = dict(os.environ)\nos.environ.update(GIT_DIR=OUT + '/elsewhere', AAA_SWEEP='1', ZZZ_SWEEP='1')\ntry:\n    out = git_run(['envdump'], call._replace(overrides=[('-c', 'alias.envdump=!env')])).stdout\nfinally:\n    os.environ.clear()\n    os.environ.update(saved)\nresult = ['HOOK_INPUT=' in out, 'GIT_DIR=' + OUT in out, 'AAA_SWEEP=1' in out, 'ZZZ_SWEEP=1' in out]", ['returned', [False, False, True, True]]),
                (self.REPO + "result = git_run(['envdump'], call._replace(env={'GIT_WORK_TREE': r}, overrides=[('-c', 'alias.envdump=!env')])).stdout.count('GIT_WORK_TREE=' + r)", ['returned', 1]),
                (self.REPO + "result = git_run(['status'], broken)", ['returned', None]),
                (self.REPO + "said = io.StringIO()\nwith contextlib.redirect_stderr(said):\n    try:\n        git_run(['status'], call._replace(cwd=OUT + '/nope'))\n        result = 'returned'\n    except SystemExit as end:\n        text = said.getvalue()\n        result = [end.code, text.startswith('BLOCKED: cannot inspect the target directory'), text.endswith(AMBIGUOUS_REMEDY + '\\n')]", ['returned', [2, True, True]]),
                (self.REPO + "result = git_strict(['config', '--get', 'remote.origin.push'], call)", ['returned', '+refs/heads/*:refs/heads/*\n']),
                (self.REPO + self.STRICT.format(args="['rev-parse', '--verify', 'nope']"), ['returned', [2, True]]),
                (self.REPO + "result = git_strict(['config', '--get', 'nope.nope'], call)", ['exited', 2, 'BLOCKED: could not inspect the repository this commit targets (git config --get nope.nope: no output), so the paired-change check cannot run. Fix the repository state or run the commit from inside the repository.']),
                (self.REPO + self.STRICT.format(args="['log', 'nope']"), ['returned', [2, True]]),
                (self.REPO + "result = git_strict(['status'], broken)", ['exited', 2, 'BLOCKED: could not inspect the repository this commit targets (git status: timed out or could not start), so the paired-change check cannot run. Fix the repository state or run the commit from inside the repository.']),
            ]
        )

    def test_commit_options(self) -> None:
        self.assert_snippets(
            [
                ("result = sorted(o for o in COMMIT_LONG if parse_commit_args([o, 'v'])[2] == [])", ['returned', ['--author', '--cleanup', '--date', '--file', '--fixup', '--inter-hunk-context', '--message', '--pathspec-from-file', '--reedit-message', '--reuse-message', '--squash', '--template', '--trailer', '--unified']]),
                ("result = commit_long('--mess')", ['returned', '--message']),
                ("result = commit_long('--message=x')", ['returned', '--message']),
                ("result = commit_long('--author=x=y')", ['returned', '--author']),
                ("result = commit_long('--a')", ['returned', None]),
                ("result = commit_long('--al')", ['returned', None]),
                ("result = commit_long('--nope')", ['returned', None]),
                ("result = commit_long('--all')", ['returned', '--all']),
                ("result = commit_long('--amen')", ['returned', '--amend']),
                ("result = parse_commit_args(['--message'])", ['returned', [False, False, [], False, False, False, False]]),
                ("result = parse_commit_args(['x'] * 300)[2] == ['x'] * 300", ['returned', True]),
            ]
        )


if __name__ == "__main__":
    unittest.main()
