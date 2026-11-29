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
# end, then prints what the named function gives for each argument.
READER = r"""
import json, os, sys
kavach, name, args = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
sys.path.insert(0, kavach)
path = os.path.join(kavach, "bash_guard.py")
scope = {"__name__": "bash_guard", "__file__": path}
try:
    exec(compile(open(path, encoding="utf-8").read(), path, "exec"), scope)
except SystemExit:
    pass
results = []
for arg in args:
    try:
        results.append(["returned", scope[name](arg)])
    except SystemExit as end:
        results.append(["exited", end.code])
    except Exception as error:
        results.append(["raised", type(error).__name__])
print(json.dumps(results))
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


class Reader(unittest.TestCase):
    def read(self, name: str, *args: object) -> list:
        env = dict(ENV, HOOK_INPUT=json.dumps({"tool_input": {"command": "git status"}, "cwd": str(outside(self))}))
        result = subprocess.run(
            [sys.executable, "-c", READER, str(KAVACH), name, json.dumps(args)],
            cwd=outside(self),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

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


if __name__ == "__main__":
    unittest.main()
