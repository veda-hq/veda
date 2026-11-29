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

results = []
for snippet in snippets:
    run = dict(scope)
    try:
        exec(snippet, run)
        results.append(["returned", run.get("result")])
    except SystemExit as end:
        results.append(["exited", end.code])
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
        self.assertEqual(self.read("check_config_overrides", *overrides), [["exited", 2], ["exited", 2], ["returned", None]])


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


if __name__ == "__main__":
    unittest.main()
