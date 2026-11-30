"""git_safety.py's readers called directly (#466's sweep).

``bash_guard.py`` runs before this module and refuses many of the same
commands in the same words, so through the guard a mutant here can still show
the expected refusal. These tests call ``git_safety``'s functions themselves,
in a child that imports the module, under a timeout: a mutant that loops
forever fails the test instead of hanging the suite.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path

from .outside import outside

PYTHON = Path(__file__).resolve().parents[1]

# The developer's git configuration and kavach settings stay out.
ENV = {
    key: value
    for key, value in os.environ.items()
    if not key.startswith("GIT_") and key not in ("CDPATH", "KAVACH_CONFIG", "HOOK_INPUT")
}
ENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

# Imports git_safety from the folder given first, runs each snippet with the
# module as `g`, and prints repr() of what it left in `result`, or the type
# and text of what it raised.
READER = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from kavach import git_safety as g
out = []
for snippet in json.loads(sys.argv[2]):
    scope = {"g": g}
    try:
        exec(snippet, scope)
        out.append(repr(scope.get("result")))
    except Exception as error:
        out.append(f"raised {type(error).__name__}: {error}")
print(json.dumps(out))
"""

UNTERMINATED = "raised Blocked: unterminated $'...' quoting"
# Past the small integers Python shares, where `is` and `==` differ.
LONG = "x" * 300


class Direct(unittest.TestCase):
    def run_snippets(self, *snippets: str) -> list[str]:
        result = subprocess.run(
            [sys.executable, "-c", READER, str(PYTHON), json.dumps(snippets)],
            cwd=outside(self),
            env=ENV,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        # A warning on loading counts: Python warns of `is` against a literal.
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return json.loads(result.stdout)

    def returns(self, call: str, cases: dict[object, object]) -> None:
        """``call`` with each case's arguments (a tuple, or one value) gives
        the value whose repr() is given; a string starting with "raised " is
        what it raised."""

        def arguments(case: object) -> str:
            return ", ".join(map(repr, case if isinstance(case, tuple) else (case,)))

        got = self.run_snippets(*(f"result = {call}({arguments(case)})" for case in cases))
        want = [value if isinstance(value, str) and value.startswith("raised ") else repr(value) for value in cases.values()]
        self.assertEqual(dict(zip(cases, got)), dict(zip(cases, want)))


class AnsiCQuoting(Direct):
    """``decode_ansi_c`` reads a ``$'...'`` body from after its opening quote
    as bash decodes it: the value, and the index past the closing quote."""

    def decodes(self, cases: dict[object, object]) -> None:
        self.returns("g.decode_ansi_c", {case if isinstance(case, tuple) else (case, 0): value for case, value in cases.items()})

    def test_the_value_ends_at_the_first_closing_quote(self) -> None:
        # Characters sorting before the quote are text too.
        self.decodes({"a b'": ("a b", 4), "$!'z": ("$!", 3), ("zz'ab'", 3): ("ab", 6)})

    def test_the_value_ends_at_its_first_nul(self) -> None:
        self.decodes({"--force\\000x'": ("--force", 13), "a\\0b\\0c'": ("a", 8)})

    def test_a_body_with_no_closing_quote_is_refused(self) -> None:
        # A trailing backslash escapes nothing, at an even and an odd length
        # and past the shared integers; a start past the end reads nothing.
        self.decodes(
            {
                "x\\": UNTERMINATED,
                "\\'": UNTERMINATED,
                LONG + "\\": UNTERMINATED,
                LONG + "x\\": UNTERMINATED,
                ("abc", 5): UNTERMINATED,
            }
        )

    def test_an_octal_escape_takes_three_digits_at_most_and_keeps_its_low_byte(self) -> None:
        self.decodes(
            {
                "\\12'": ("\n", 4),
                "\\1234'": ("S4", 6),
                "\\455'": ("-", 5),
                "\\08'": ("", 4),
                LONG + "\\101'": (LONG + "A", 305),
                "\\1": UNTERMINATED,
                "\\12": UNTERMINATED,
            }
        )

    def test_a_hex_or_unicode_escape_takes_its_most_digits(self) -> None:
        self.decodes(
            {
                "\\x414'": ("A4", 6),
                "\\xg'": ("\\xg", 4),
                "ab\\u00e9z'": ("abéz", 10),
                "\\u12345'": ("ሴ5", 8),
                "\\U0001F6000'": ("😀0", 12),
                LONG + "\\x41'": (LONG + "A", 305),
                LONG + "\\x414'": (LONG + "A4", 306),
                "\\x4": UNTERMINATED,
            }
        )

    def test_a_code_point_past_unicode_is_the_replacement_character(self) -> None:
        self.decodes({"\\U0010FFFF'": ("\U0010ffff", 11), "\\U00110000'": ("�", 11)})

    def test_a_control_escape_needs_a_character_after_it(self) -> None:
        self.decodes({"\\cA'": ("\x01", 4), "\\c": UNTERMINATED, LONG + "\\c": UNTERMINATED})

    def test_any_other_escape_stays_as_typed(self) -> None:
        # Before and after `c` in sort order.
        self.decodes({"\\q'": ("\\q", 3), "\\8'": ("\\8", 3), "\\Q'": ("\\Q", 3)})


class HeredocBodies(Direct):
    """``skip_heredoc_bodies`` skips each pending body, from just after a
    newline, past its end marker's line, and empties the list."""

    def test_each_body_ends_at_its_marker_line(self) -> None:
        cases = {
            ("\nEOF\nrest", (("EOF", False),)): 5,
            ("a\nEOF\nrest", (("EOF", False),)): 6,
            ("\tEOF\nrest", (("EOF", True),)): 5,
            ("\tEOF\nrest", (("EOF", False),)): 9,
            ("x\nA\ny\nB\nz", (("A", False), ("B", False))): 8,
            ("a\nb", (("EOF", False),)): 3,
        }
        got = self.run_snippets(
            *(f"p = {list(pending)!r}; result = (g.skip_heredoc_bodies({text!r}, 0, p), p)" for text, pending in cases)
        )
        self.assertEqual(got, [repr((end, [])) for end in cases.values()])


class Nesting(Direct):
    def test_six_nested_shell_programs_are_read_and_seven_refused(self) -> None:
        def nested(depth: int) -> str:
            command = "true"
            for _ in range(depth):
                command = "bash -c " + shlex.quote(command)
            return command

        got = self.run_snippets(*(f"result = g.check({nested(n)!r}, '/', read_config=False)" for n in (6, 7)))
        self.assertEqual(got, ["None", repr("nested shell programs too deep to verify")])


class Words(Direct):
    def test_a_word_could_be_a_flag_when_computed_or_globbed_from_a_dash_or_plus(self) -> None:
        # (text, dynamic, glob, glob_leading)
        cases = {
            ("-x", False, False, False): False,
            ("x", True, False, False): True,
            ("x", False, False, True): True,
            ("-x", False, True, False): True,
            ("+x", False, True, False): True,
            ("x", False, True, False): False,
            ("a-", False, True, False): False,
        }
        got = self.run_snippets(
            *(f"result = g.Word(text={t!r}, dynamic={d}, glob={gl}, glob_leading={lead}).could_be_flag()" for t, d, gl, lead in cases)
        )
        self.assertEqual(got, [repr(value) for value in cases.values()])

    def test_an_assignment_has_nothing_quoted_before_its_equals_sign(self) -> None:
        # (text, first_quoted)
        cases = {
            ("A=b", None): "A",
            ("A=b", 0): None,
            ("A=b", 1): None,
            ("A=b", 2): "A",
            ("A+=b", 2): None,
            ("A+=b", 3): "A",
            ("AB=c=d", 2): None,
            ("AB=c=d", 3): "AB",
            ("_a9=x\ny", None): "_a9",
            ("1A=b", None): None,
            ("A", None): None,
        }
        got = self.run_snippets(*(f"result = g.Word(text={t!r}, first_quoted={q}).is_assignment()" for t, q in cases))
        self.assertEqual(got, [repr(value) for value in cases.values()])
