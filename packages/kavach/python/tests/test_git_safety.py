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
# module as `g` (and the lexer's readers below), and prints repr() of what it
# left in `result`, or the type and text of what it raised.
READER = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from kavach import git_safety as g

def words(text):
    # Each word: its text, whether computed, whether quoted, the offsets of
    # its first quoted and computed characters, its bodies and hazards.
    return [
        (w.text, w.dynamic, w.quoted, w.first_quoted, w.first_dynamic, w.bodies, w.hazards)
        for c in g.parse(text)
        for w in c.words
    ]

def globs(text):
    # Each word: its text, whether it globs, starts with a glob, or expands braces.
    return [(w.text, w.glob, w.glob_leading, w.braces) for c in g.parse(text) for w in c.words]

def braced(text):
    # The first command's words after brace expansion: text, computed,
    # started, first computed character, glob, leading glob, bodies, hazards.
    return [
        (w.text, w.dynamic, w.started, w.first_dynamic, w.glob, w.glob_leading, w.bodies, w.hazards)
        for w in g.expand_braces(g.parse(text)[0].words)
    ]

def expansions(command):
    # What the shell-expansion rule finds, as (program, flag, kind, fragment, quoted).
    return [tuple(vars(e).values()) for e in g.analyse(command, "/", read_config=False)[1]]

def with_env(env, run):
    # run() with git's variables only as given, then the environment put back.
    import os
    saved = dict(os.environ)
    for key in [key for key in os.environ if key.startswith("GIT_")]:
        del os.environ[key]
    os.environ.update(dict(env or ()))
    try:
        return run()
    finally:
        os.environ.clear()
        os.environ.update(saved)

def refused(text, env=None):
    # check()'s reason for the command run from /w, git config unread.
    return with_env(env, lambda: g.check(text, "/w", read_config=False))

def checked(text, cwd, env=None, paired=False):
    # check()'s reason from cwd, reading git's configuration there (and with
    # a paired change: schema.sql needs a path with changesets/).
    import types
    pairs = (types.SimpleNamespace(changes="schema.sql", requires="changesets/", reason="it needs a changeset."),)
    quiet = (("GIT_CONFIG_GLOBAL", "/dev/null"), ("GIT_CONFIG_NOSYSTEM", "1"))
    return with_env(
        tuple(env or ()) + quiet,
        lambda: g.check(text, cwd, read_config=True, paired_changes=pairs if paired else ()),
    )

def scoped(text, env=None):
    # What a script leaves in its caller's scope: its directory, injected
    # variables, `set -a`, dropped variables; or its refusal.
    def run():
        analyzer = g.Analyzer("/w", read_config=False, paired_changes=(), tolerate_detection=False)
        scope = g.Scope(cwd="/w")
        try:
            analyzer.script(text, "/w", 0, scope)
        except g.Blocked as error:
            return "blocked: " + str(error)
        return (scope.cwd, sorted(scope.env_injected), scope.allexport, sorted(scope.env_dropped))
    return with_env(env, run)

def commands(text):
    # Each command: its words, redirect, input and herestring targets,
    # heredoc bodies, expanded bodies, depth, operator before it, and the
    # words of the command piped into it.
    return [
        (
            [w.text for w in c.words],
            [w.text for w in c.redirect_targets],
            [w.text for w in c.input_targets],
            [w.text for w in c.herestrings],
            c.heredocs,
            c.expanded_bodies,
            c.depth,
            c.follows,
            c.piped_from and [w.text for w in c.piped_from.words],
        )
        for c in g.parse(text)
    ]

def quietly(run):
    # run() with git's own variables cleared and its global config unread.
    return with_env((("GIT_CONFIG_GLOBAL", "/dev/null"), ("GIT_CONFIG_NOSYSTEM", "1")), run)

def stubbed(args, returncode=0, raises=None, seen=False):
    # git_read() with subprocess.run answering returncode (stdout "out"), or
    # raising; with seen, what it ran: argv, cwd, whether its
    # environment held HOOK_INPUT and PATH, and its timeout.
    import os
    real = g.subprocess.run
    calls = []

    def run(argv, **options):
        env = options.get("env", {})
        calls.append((argv, options.get("cwd"), "HOOK_INPUT" in env, "PATH" in env, options.get("timeout")))
        if raises is not None:
            raise raises
        return type("Done", (), {"returncode": returncode, "stdout": "out"})()

    g.subprocess.run = run
    os.environ["HOOK_INPUT"] = "x"
    try:
        got = g.git_read(list(args), None, None)
    finally:
        g.subprocess.run = real
        del os.environ["HOOK_INPUT"]
    return calls if seen else got

def untolerated(command, **options):
    # analysed() with the expansion detection broken: its reason and
    # failures, or what it raised.
    real = g.Expansion

    def broken(*args, **kwargs):
        raise LookupError("broken")

    g.Expansion = broken
    try:
        reason, analyzer = g.analysed(command, "/w", read_config=False, **options)
        return reason, analyzer.detection_failures
    finally:
        g.Expansion = real

def printf(*words):
    # render_printf() of the words given.
    return g.render_printf(list(words))

def hooked(raw):
    # read_hook_input(raw), or its exit code and what it wrote to stderr.
    import contextlib, io
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            return g.read_hook_input(raw)
        except SystemExit as stop:
            return stop.code, err.getvalue()

def hooking(command, mode=None, broken=None, heard=True):
    # hook_main on a payload run from /w: its exit code, stdout, stderr and
    # the fires it reported. broken names a function of the module that
    # raises LookupError instead; without heard, nothing hears the fires.
    import contextlib, io, os, types
    settings = None if mode is None else types.SimpleNamespace(
        paired_changes=(), shell_expansion=mode, shell_expansion_refuses_from=""
    )
    fires = []
    out, err = io.StringIO(), io.StringIO()
    real = getattr(g, broken) if broken else None

    def raiser(*args, **kwargs):
        raise LookupError("broken")

    if broken:
        setattr(g, broken, raiser)
    os.environ["HOOK_INPUT"] = json.dumps({"tool_input": {"command": command}, "cwd": "/w"})
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                g.hook_main(settings, (lambda *fired: fires.append(fired)) if heard else None)
            except SystemExit as stop:
                code = stop.code
    finally:
        del os.environ["HOOK_INPUT"]
        if broken:
            setattr(g, broken, real)
    return code, out.getvalue(), err.getvalue(), fires

out = []
for snippet in json.loads(sys.argv[2]):
    scope = {
        "g": g, "words": words, "globs": globs, "braced": braced, "expansions": expansions,
        "commands": commands, "refused": refused, "scoped": scoped, "checked": checked,
        "quietly": quietly, "stubbed": stubbed, "untolerated": untolerated, "hooked": hooked,
        "hooking": hooking, "printf": printf,
    }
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
            timeout=10,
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


class HeredocSubstitutions(Direct):
    """``substitutions_in`` lists the ``$(…)`` and backquote bodies an
    expanding heredoc runs; only a backslash escapes there."""

    def test_each_substitution_body_is_listed(self) -> None:
        self.returns(
            "g.substitutions_in",
            {
                "x$(a)y$(b)z": ["a", "b"],
                "x`a`y`b`": ["a", "b"],
                "``x`y`": ["", "y"],
                "`ab`c`d`": ["ab", "d"],
                "`a`$(b)": ["a", "b"],
                LONG + "`b`$(c)": ["b", "c"],
            },
        )

    def test_a_backslash_escapes_the_character_after_it(self) -> None:
        self.returns("g.substitutions_in", {"\\$(a)$(b)": ["b"], "\\x$(a)": ["a"], "a\\": []})

    def test_arithmetic_is_no_command_but_what_it_nests_is(self) -> None:
        self.returns("g.substitutions_in", {"$((1+2))$(b)": ["b"], "$((`a`))": ["a"]})

    def test_a_substitution_closes_at_its_balancing_parenthesis(self) -> None:
        self.returns("g.substitutions_in", {"$('(')": ["'('"]})

    def test_an_unterminated_backquote_is_refused(self) -> None:
        self.returns("g.substitutions_in", {"x`a": "raised Blocked: unterminated backquote in a heredoc"})


class MatchingClose(Direct):
    """``matching_close`` finds the index past the closer that balances an
    opener before ``start``, past quotes, escapes, backquotes, nested
    substitutions and heredoc bodies."""

    def closes(self, cases: dict[object, object]) -> None:
        self.returns(
            "g.matching_close",
            {(case if isinstance(case, tuple) else (case, 0)) + ("(", ")"): value for case, value in cases.items()},
        )

    def test_the_balancing_closer(self) -> None:
        self.closes({"a)b)": 2, "((a)))": 6, ("x)", 1): 2})
        self.returns("g.matching_close", {("{a}}", 0, "{", "}"): 4})

    def test_quoted_and_escaped_closers_do_not_count(self) -> None:
        # Characters sorting before each quote are text inside it.
        self.closes({"')')": 4, "' )')": 5, '" ")': 4, '"\\")")': 6, "\\))": 3, "`)`)": 4})

    def test_a_substitution_inside_double_quotes_is_read_through(self) -> None:
        self.closes(
            {
                '"a$(echo ")")")': 15,
                '"xx$(echo ")")")': 16,
                '"abcd$(echo ")")")': 18,
                # A parenthesis after anything but `$` is text.
                '"x(\')")': 7,
                '"!(\')")': 7,
                '"$a\'")': 6,
                '"$ \'")': 6,
            }
        )

    def test_a_heredoc_body_is_data(self) -> None:
        self.closes(
            {
                "cat <<'EOF'\n)\nEOF\n)": 19,
                "cat <<x\n)\nx\n)": 13,
                "cat <<x\nAx\n)\nx\n)": 16,
                "cat <<''\n)\n\n)": 13,
                "ab <<''\n)\n\n)": 12,
                "aaaa\nx\n<<x\n)\nx\n)": 16,
                # The body starts at the next line, and `<<<` opens none.
                "cat <<EOF\t)\nEOF\n)": 11,
                "cat <<<x)": 9,
            }
        )

    def test_an_unbalanced_opener_is_refused(self) -> None:
        unbalanced = "raised Blocked: unbalanced '('"
        self.closes({"'a": unbalanced, "a\\": unbalanced, LONG: unbalanced})
        self.returns("g.matching_close", {("({)", 0, "{", "}"): "raised Blocked: unbalanced '{'"})

    def test_nested_openers_and_substitutions_in_double_quotes(self) -> None:
        self.closes({"(()))": 5, "x$((1)))": 8, '"$(a)")': 7, '"$()")': 6})
        self.returns("g.matching_close", {("{{}}}", 0, "{", "}"): 5})

    def test_a_heredoc_needs_an_end_marker_after_its_operator(self) -> None:
        # `<<` with no word after it opens none; only `<<-` strips tabs.
        self.closes({"cat << )": 8, "<<)": 3, "cat <<x\n\tx\n)\nx\n)": 16, "cat <<-x\n\tx\n)": 13})

    def test_a_backquoted_part_is_skipped_whole(self) -> None:
        self.closes(
            {
                "`a`)": 4,
                "x`ab`)": 6,
                "x`a`b`c`)": 9,
                "`)": "raised Blocked: unterminated backquote",
            }
        )


# A plain word as `words` gives it.
def plain(text: str) -> tuple:
    return (text, False, False, None, None, [], [])


ECHO = plain("echo")


class LexedWords(Direct):
    """What the lexer makes of each word: its text after quote removal,
    whether it is computed or quoted, where its first quoted and computed
    characters are, the programs it runs, and what the shell would replace."""

    def test_the_first_quoted_and_computed_characters(self) -> None:
        self.returns(
            "words",
            {
                "x'y'z": [("xyz", False, True, 1, None, [], [])],
                "a\\ b": [("a b", False, True, 1, None, [], [])],
                "a$x$y": [("a$x$y", True, False, 1, 1, [], [])],
                "'a'$x": [("a$x", True, True, 0, 1, [], [])],
                "echo ab$xy": [ECHO, ("ab$xy", True, False, 2, 2, [], [])],
            },
        )

    def test_history_expansion_is_noted_where_an_interactive_shell_makes_it(self) -> None:
        self.returns(
            "words",
            {
                "echo !x": [ECHO, ("!x", False, False, None, None, [], [("history", "!x")])],
                "echo !x;y": [ECHO, ("!x", False, False, None, None, [], [("history", "!x")]), plain("y")],
                "echo !'a'": [ECHO, ("!a", False, True, 1, None, [], [("history", "!")])],
                'echo "a!b"': [ECHO, ("a!b", False, True, 0, None, [], [("history", "!b")])],
                # Not before a blank, `=`, `(`, a closing quote or the end.
                "echo a!": [ECHO, plain("a!")],
                "echo !=": [ECHO, plain("!=")],
                "echo !(": [ECHO, plain("!")],
                "echo ! x": [ECHO, plain("!"), plain("x")],
                'echo "!"': [ECHO, ("!", False, True, 0, None, [], [])],
            },
        )

    def test_substitutions_and_parameters_are_computed(self) -> None:
        self.returns(
            "words",
            {
                "echo $(a) $((1)) ${a}": [
                    ECHO,
                    ("$(a)", True, False, 0, 0, ["a"], [("substitution", "$(a)")]),
                    ("$((1))", True, False, 0, 0, ["(1)"], []),
                    ("${a}", True, False, 0, 0, [], []),
                ],
                "x ${a}": [plain("x"), ("${a}", True, False, 0, 0, [], [])],
                "echo ${}": [ECHO, ("${}", True, False, 0, 0, [], [])],
                "echo ${a}'x'": [ECHO, ("${a}x", True, True, 0, 0, [], [])],
                "echo ${a})": [ECHO, ("${a}", True, False, 0, 0, [], [])],
                "echo $1x $ab-c $@x $- $": [
                    ECHO,
                    ("$1x", True, False, 0, 0, [], []),
                    ("$ab-c", True, False, 0, 0, [], []),
                    ("$@x", True, False, 0, 0, [], []),
                    ("$-", True, False, 0, 0, [], []),
                    plain("$"),
                ],
                "echo $_a9.b": [ECHO, ("$_a9.b", True, False, 0, 0, [], [])],
                LONG + " $ab": [plain(LONG), ("$ab", True, False, 0, 0, [], [])],
            },
        )

    def test_a_parameter_ends_where_its_name_or_its_one_character_does(self) -> None:
        # What follows is read on its own: a substitution, or a `!` that
        # would be history.
        self.returns(
            "words",
            {
                "echo $1$(a)": [ECHO, ("$1$(a)", True, False, 0, 0, ["a"], [("substitution", "$(a)")])],
                "echo $a$(b)": [ECHO, ("$a$(b)", True, False, 0, 0, ["b"], [("substitution", "$(b)")])],
                "echo $!x": [ECHO, ("$!x", True, False, 0, 0, [], [])],
                "echo a$ $!": [ECHO, plain("a$"), ("$!", True, False, 0, 0, [], [])],
            },
        )

    def test_a_dollar_before_anything_else_is_text(self) -> None:
        self.returns(
            "words",
            {
                "echo $~": [ECHO, plain("$~")],
                "echo $}": [ECHO, plain("$}")],
                "echo $|": [ECHO, plain("$")],
                'echo "$" "$x" "$\'a\'"': [
                    ECHO,
                    ("$", False, True, None, None, [], []),
                    ("$x", True, True, 0, 0, [], []),
                    ("$'a'", False, True, 1, None, [], []),
                ],
            },
        )

    def test_the_programs_inside_a_braced_parameter(self) -> None:
        # A body the lexer cannot read is kept whole.
        self.returns(
            "words",
            {
                "echo ${x:-$(b)}": [ECHO, ("${x:-$(b)}", True, False, 0, 0, ["b"], [])],
                "echo ${$(b)}": [ECHO, ("${$(b)}", True, False, 0, 0, ["b"], [])],
                "x ${$(b)}": [plain("x"), ("${$(b)}", True, False, 0, 0, ["b"], [])],
                "echo ${$'a\\'}": [ECHO, ("${$'a\\'}", True, False, 0, 0, ["$'a\\'"], [])],
                "x ${$'a\\'}": [plain("x"), ("${$'a\\'}", True, False, 0, 0, ["$'a\\'"], [])],
            },
        )

    def test_ansi_c_and_locale_quoting(self) -> None:
        self.returns(
            "words",
            {
                "echo $'a'": [ECHO, ("a", False, True, 0, None, [], [])],
                "x $'a'": [plain("x"), ("a", False, True, 0, None, [], [])],
                'echo $"a"': [ECHO, ("a", True, True, 0, 0, [], [])],
            },
        )

    def test_backquotes_end_at_the_first_unescaped_backquote(self) -> None:
        self.returns(
            "words",
            {
                "echo `a` x`b`y": [
                    ECHO,
                    ("`a`", True, False, 0, 0, ["a"], [("backticks", "`a`")]),
                    ("x`b`y", True, False, 1, 1, ["b"], [("backticks", "`b`")]),
                ],
                "echo `A`": [ECHO, ("`A`", True, False, 0, 0, ["A"], [("backticks", "`A`")])],
                "echo `` x": [ECHO, ("``", True, False, 0, 0, [""], [("backticks", "``")]), plain("x")],
                "echo `a\\`b`": [ECHO, ("`a\\`b`", True, False, 0, 0, ["a`b"], [("backticks", "`a\\`b`")])],
                "echo x`a\\`b\\`c`d": [
                    ECHO,
                    ("x`a\\`b\\`c`d", True, False, 1, 1, ["a`b`c"], [("backticks", "`a\\`b\\`c`")]),
                ],
                "echo \\``a`": [ECHO, ("``a`", True, True, 0, 1, ["a"], [("backticks", "`a`")])],
                "echo \\\\`a`": [ECHO, ("\\`a`", True, True, 0, 1, ["a"], [("backticks", "`a`")])],
                "echo `a": "raised Blocked: unterminated backquote",
                "echo `\\`": "raised Blocked: unterminated backquote",
            },
        )


class LexedCommands(Direct):
    """How the lexer splits a script into commands."""

    def test_a_heredoc_body_expands_only_under_an_unquoted_marker(self) -> None:
        self.returns(
            "commands",
            {
                "cat <<'E'\n$(x)\nE": [(["cat"], [], [], [], ["$(x)"], [], 0, "", None)],
                "cat <<E\n$(x)\nE": [(["cat"], [], [], [], ["$(x)"], ["x"], 0, "", None)],
                "cat <<-E\n\t$(x)\n\tE\nls": [
                    (["cat"], [], [], [], ["$(x)"], ["x"], 0, "", None),
                    (["ls"], [], [], [], [], [], 0, "\n", None),
                ],
            },
        )

    def test_a_command_of_redirects_alone_is_a_command(self) -> None:
        self.returns(
            "commands",
            {
                "< in": [([], [], ["in"], [], [], [], 0, "", None)],
                "<<< s": [([], [], [], ["s"], [], [], 0, "", None)],
                "> out": [([], ["out"], [], [], [], [], 0, "", None)],
            },
        )

    def test_a_newline_after_an_and_or_a_pipe_continues_the_list(self) -> None:
        self.returns(
            "commands",
            {
                "a &&\n b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "&&", None)],
                "a |\n b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "|", ["a"])],
                "a | b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "|", ["a"])],
                "a |& b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "|&", ["a"])],
                # Any other operator, or a newline after anything else, starts anew.
                "a && ; b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, ";", None)],
                "a ;\n b": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "\n", None)],
                "a\nb": [(["a"], [], [], [], [], [], 0, "", None), (["b"], [], [], [], [], [], 0, "\n", None)],
                "(a) && b": [(["a"], [], [], [], [], [], 1, "(", None), (["b"], [], [], [], [], [], 0, "&&", None)],
            },
        )


def cmd(
    words: list[str],
    *,
    redirects: tuple[str, ...] = (),
    inputs: tuple[str, ...] = (),
    herestrings: tuple[str, ...] = (),
    heredocs: tuple[str, ...] = (),
    expanded: tuple[str, ...] = (),
    depth: int = 0,
    follows: str = "",
) -> tuple:
    """A command as `commands` gives it, with nothing piped into it."""
    return (words, [*redirects], [*inputs], [*herestrings], [*heredocs], [*expanded], depth, follows, None)


class HeredocBodiesRead(Direct):
    """At a newline, the lexer reads each pending heredoc's body up to its
    end marker's line, or to the text's end."""

    def test_a_body_ends_at_its_marker_line(self) -> None:
        self.returns(
            "commands",
            {
                # Lines sorting before and after the marker are body.
                "cat <<E\nAAA\nzzz\nE\nls": [cmd(["cat"], heredocs=("AAA\nzzz",)), cmd(["ls"], follows="\n")],
                "cat <<EOF\nx\nEOF\nls": [cmd(["cat"], heredocs=("x",)), cmd(["ls"], follows="\n")],
                "cat <<E\n\tE\nE": [cmd(["cat"], heredocs=("\tE",))],
                "cat <<-E\n\tx\n\tE": [cmd(["cat"], heredocs=("x",))],
                "cat <<A <<B\nA\nb\nB\nls": [cmd(["cat"], heredocs=("", "b")), cmd(["ls"], follows="\n")],
                "cat <<''\n\nls": [cmd(["cat"], heredocs=("",)), cmd(["ls"], follows="\n")],
                LONG + " <<E\nb\nE": [cmd([LONG], heredocs=("b",))],
            },
        )

    def test_a_body_with_no_marker_runs_to_the_end(self) -> None:
        self.returns(
            "commands",
            {
                "cat <<E\nx": [cmd(["cat"], heredocs=("x",))],
                "cat <<E\n": [cmd(["cat"], heredocs=("",))],
                "cat <<A\nA\n": [cmd(["cat"], heredocs=("",))],
                "cat <<E": [cmd(["cat"], heredocs=("",))],
                "cat <<A <<B": [cmd(["cat"], heredocs=("", ""))],
            },
        )

    def test_a_body_is_read_at_the_newline_and_its_substitutions_expand(self) -> None:
        self.returns(
            "commands",
            {
                "cat <<E; x\nbody\nE": [cmd(["cat"], heredocs=("body",)), cmd(["x"], follows=";")],
                "cat <<E\n$(x)\n`y`\nE": [cmd(["cat"], heredocs=("$(x)\n`y`",), expanded=("x", "y"))],
            },
        )


class Escapes(Direct):
    """A backslash quotes the character after it; before a newline it joins
    the lines."""

    def test_a_backslash_quotes_the_next_character(self) -> None:
        self.returns(
            "words",
            {
                "echo a\\;b": [ECHO, ("a;b", False, True, 1, None, [], [])],
                "a\\\tb": [("a\tb", False, True, 1, None, [], [])],
                "\\$x": [("$x", False, True, 0, None, [], [])],
                "ab\\cd\\ef": [("abcdef", False, True, 2, None, [], [])],
            },
        )

    def test_a_backslash_newline_joins_the_lines(self) -> None:
        self.returns(
            "words",
            {"ab\\\ncd": [plain("abcd")], "echo \\\nx": [ECHO, plain("x")], "x\\\n\\\ny": [plain("xy")]},
        )
        self.returns("commands", {"a\\\nb": [cmd(["ab"])]})

    def test_a_trailing_backslash_is_refused(self) -> None:
        self.returns("words", {"a\\": "raised Blocked: trailing backslash", "abc\\": "raised Blocked: trailing backslash"})


class Quotes(Direct):
    def test_single_quotes(self) -> None:
        self.returns(
            "words",
            {
                "echo '' x": [ECHO, ("", False, True, 0, None, [], []), plain("x")],
                "ab'cd'ef'gh'": [("abcdefgh", False, True, 2, None, [], [])],
                "''''": [("", False, True, 0, None, [], [])],
                "echo 'a": "raised Blocked: unterminated single quote",
            },
        )

    def test_double_quotes(self) -> None:
        self.returns(
            "words",
            {
                'echo ""': [ECHO, ("", False, True, None, None, [], [])],
                'echo "a"': [ECHO, ("a", False, True, 0, None, [], [])],
                'echo "abc': "raised Blocked: unterminated double quote",
                'echo "' + LONG: "raised Blocked: unterminated double quote",
            },
        )

    def test_inside_double_quotes_a_backslash_escapes_only_five_characters(self) -> None:
        self.returns(
            "words",
            {
                'echo "a\\$b"': [ECHO, ("a$b", False, True, 0, None, [], [])],
                'echo "ab\\"c"': [ECHO, ('ab"c', False, True, 0, None, [], [])],
                'echo "\\\\"': [ECHO, ("\\", False, True, 0, None, [], [])],
                'echo "a\\`b"': [ECHO, ("a`b", False, True, 0, None, [], [])],
                'echo "a\\\nb"': [ECHO, ("ab", False, True, 0, None, [], [])],
                'echo "abc\\$d\\\ne"': [ECHO, ("abc$de", False, True, 0, None, [], [])],
                'echo "\\x"': [ECHO, ("\\x", False, True, 0, None, [], [])],
                'echo "\\ x"': [ECHO, ("\\ x", False, True, 0, None, [], [])],
            },
        )

    def test_a_backslash_before_a_bang_stays_and_stops_history(self) -> None:
        self.returns(
            "words",
            {
                'echo "x\\!y"': [ECHO, ("x\\!y", False, True, 0, None, [], [])],
                'echo "\\!x"': [ECHO, ("\\!x", False, True, 0, None, [], [])],
                'echo "A!b"': [ECHO, ("A!b", False, True, 0, None, [], [("history", "!b")])],
            },
        )


class Comments(Direct):
    def test_a_comment_starts_a_word_and_runs_to_its_newline(self) -> None:
        self.returns(
            "commands",
            {
                "#x\nls": [cmd(["ls"], follows="\n")],
                "ls # a\nb": [cmd(["ls"]), cmd(["b"], follows="\n")],
                "ls #": [cmd(["ls"])],
            },
        )
        self.returns("words", {"echo a#b": [ECHO, plain("a#b")], "'a'#b": [("a#b", False, True, 0, None, [], [])]})

    def test_a_carriage_return_is_text(self) -> None:
        self.returns("words", {"echo a\rb": [ECHO, plain("a\rb")]})


class ProcessSubstitutions(Direct):
    def test_a_process_substitution_is_a_computed_word_that_runs_its_body(self) -> None:
        self.returns(
            "words",
            {
                "x <(a)": [plain("x"), ("<(a)", True, False, 0, 0, ["a"], [])],
                "xy <(a) >(b)": [plain("xy"), ("<(a)", True, False, 0, 0, ["a"], []), (">(b)", True, False, 0, 0, ["b"], [])],
                "cat <(a b)": [plain("cat"), ("<(a b)", True, False, 0, 0, ["a b"], [])],
                "cat <('x)')": [plain("cat"), ("<('x)')", True, False, 0, 0, ["'x)'"], [])],
                "<(a)": [("<(a)", True, False, 0, 0, ["a"], [])],
            },
        )
        # With a blank before the parenthesis it is a redirect and a subshell.
        self.returns("commands", {"x < (a)": [cmd(["x"]), cmd([], inputs=("a",), depth=1, follows="(")]})


class Redirects(Direct):
    def test_a_digit_word_before_a_redirect_is_its_descriptor(self) -> None:
        self.returns(
            "commands",
            {
                "2>err ls": [cmd(["ls"], redirects=("err",))],
                "echo 12>x": [cmd(["echo"], redirects=("x",))],
                "'2'>x ls": [cmd(["2", "ls"], redirects=("x",))],
                "a2>x": [cmd(["a2"], redirects=("x",))],
                "2 >x": [cmd(["2"], redirects=("x",))],
            },
        )

    def test_each_redirect_names_what_it_reads_or_writes(self) -> None:
        self.returns(
            "commands",
            {
                "ls <x": [cmd(["ls"], inputs=("x",))],
                "ls <&3": [cmd(["ls"], inputs=("3",))],
                "ls <<<x": [cmd(["ls"], herestrings=("x",))],
                "ls &>>x": [cmd(["ls"], redirects=("x",))],
                "ls >&2": [cmd(["ls"], redirects=("2",))],
                "ls <>x": [cmd(["ls"], redirects=("x",))],
                "ls >|x": [cmd(["ls"], redirects=("x",))],
                "ls &>x": [cmd(["ls"], redirects=("x",))],
                "ls >>x": [cmd(["ls"], redirects=("x",))],
            },
        )


class Subshells(Direct):
    def test_each_command_has_its_subshell_depth(self) -> None:
        self.returns(
            "commands",
            {
                "((a) b) c": [cmd(["a"], depth=2, follows="("), cmd(["b"], depth=1, follows=")"), cmd(["c"], follows=")")],
                "(((a) b) c) d": [
                    cmd(["a"], depth=3, follows="("),
                    cmd(["b"], depth=2, follows=")"),
                    cmd(["c"], depth=1, follows=")"),
                    cmd(["d"], follows=")"),
                ],
                "(((a))) b": [cmd(["a"], depth=3, follows="("), cmd(["b"], follows=")")],
                "((a) ; b) c": [cmd(["a"], depth=2, follows="("), cmd(["b"], depth=1, follows=";"), cmd(["c"], follows=")")],
                "((a) && b) || c": [cmd(["a"], depth=2, follows="("), cmd(["b"], depth=1, follows="&&"), cmd(["c"], follows="||")],
                "(a) ; b": [cmd(["a"], depth=1, follows="("), cmd(["b"], follows=";")],
                "(a)& b": [cmd(["a"], depth=1, follows="("), cmd(["b"], follows="&")],
                "(a);; b": [cmd(["a"], depth=1, follows="("), cmd(["b"], follows=";;")],
                "(a)\nb": [cmd(["a"], depth=1, follows="("), cmd(["b"], follows="\n")],
                # A stray closer goes no lower than the top.
                ") a": [cmd(["a"], follows=")")],
            },
        )


class Globs(Direct):
    def test_a_glob_or_brace_expansion_marks_its_word(self) -> None:
        self.returns(
            "globs",
            {
                "echo a* ?b [c] {a,b} ~a,b} x{y} {a, b} {1..3} {a {a,b": [
                    ("echo", False, False, False),
                    ("a*", True, False, False),
                    ("?b", True, True, False),
                    ("[c]", True, True, False),
                    ("{a,b}", True, True, True),
                    ("~a,b}", False, False, False),
                    ("x{y}", False, False, False),
                    ("{a,", False, False, False),
                    ("b}", False, False, False),
                    ("{1..3}", True, True, True),
                    ("{a", False, False, False),
                    ("{a,b", False, False, False),
                ],
                "*x x*": [("*x", True, True, False), ("x*", True, False, False)],
                "echo }a{b,c}": [("echo", False, False, False), ("}a{b,c}", True, False, True)],
                "echo {,a}": [("echo", False, False, False), ("{,a}", True, True, True)],
            },
        )


class InsideDoubleQuotes(Direct):
    def test_substitutions_parameters_and_text_inside_double_quotes(self) -> None:
        self.returns(
            "words",
            {
                'echo "`a`" "a$b" "a\\b"': [
                    ECHO,
                    ("`a`", True, True, 0, 0, ["a"], [("backticks", "`a`")]),
                    ("a$b", True, True, 0, 1, [], []),
                    ("a\\b", False, True, 0, None, [], []),
                ],
                'ab "cd"': [plain("ab"), ("cd", False, True, 0, None, [], [])],
            },
        )


class SubstitutionBodies(Direct):
    def test_the_programs_inside_braced_parameter_text(self) -> None:
        # Text the lexer cannot read is one program, whole.
        self.returns("g.substitution_bodies", {"$(a) `b`": ["a", "b"], "x": [], "$'a\\'": ["$'a\\'"]})


class HeredocMessages(Direct):
    """``heredoc_message``: a `$(...)` body that is one plain `cat` reading
    one heredoc whose body runs nothing."""

    def test_the_idiom(self) -> None:
        self.returns("g.heredoc_message", {"cat <<'E'\nx\nE": True, "cat <<E\nx\nE": True})

    def test_anything_else(self) -> None:
        self.returns(
            "g.heredoc_message",
            {
                "cat <<E\n$(x)\nE": False,
                "cat <<'E'\nx\nE\nls": False,
                "": False,
                "'": False,
                "cat": False,
                "dog <<'E'\nx\nE": False,
                "bat <<'E'\nx\nE": False,
                "$cat <<'E'\nx\nE": False,
                "'cat' <<'E'\nx\nE": False,
                "cat x <<'E'\nx\nE": False,
                "cat <<'A' <<'B'\nA\nB": False,
                "cat <<'E' >x\nx\nE": False,
                "cat <<'E' <x\nx\nE": False,
                "cat <<'E' <<<x\nx\nE": False,
            },
        )


class Options(Direct):
    def test_no_verify_and_its_abbreviations(self) -> None:
        self.returns(
            "g.is_no_verify",
            {
                "--no-verify": True,
                "--no-v": True,
                "--no-verify=1": True,
                "--no-ver=x": True,
                "--no-": False,
                "--no-vx": False,
                "--no-verifyx": False,
                "-n": False,
            },
        )

    def test_the_history_rewriting_options_and_their_abbreviations(self) -> None:
        self.returns(
            "g.dangerous_long",
            {
                "--force": "--force",
                "--f": "--force",
                "--fo=x": "--force",
                "--force-w": "--force-with-lease",
                "--force-with-lease=a": "--force-with-lease",
                "--mi": "--mirror",
                "--m": "--mirror",
                "--": None,
                "-f": None,
                "--x": None,
                "--forcex": None,
            },
        )

    def test_message_and_its_abbreviations(self) -> None:
        self.returns(
            "g.is_message_option",
            {
                "--message": True,
                "--m": True,
                "--mes": True,
                "--": False,
                "-": False,
                "-m": False,
                "--messages": False,
                "--x": False,
            },
        )


def expansion(program: str, flag: str, kind: str, fragment: str, quoted: bool = True) -> str:
    return f"g.Expansion({program!r}, {flag!r}, {kind!r}, {fragment!r}, {quoted})"


class ShellExpansionMessages(Direct):
    """``shell_expansion_message`` names each expansion of the first option
    found, and the remedy for its program."""

    def message(self, *found: str) -> str:
        (got,) = self.run_snippets(f"result = g.shell_expansion_message([{', '.join(found)}])")
        return got

    def test_an_expansion_is_hashable_and_immutable(self) -> None:
        one = expansion("git commit", "-m", "backticks", "`a`")
        self.assertEqual(self.run_snippets(f"result = hash({one}) == hash({one})"), ["True"])

    def test_one_expansion_and_the_commit_remedy(self) -> None:
        self.assertEqual(
            self.message(expansion("git commit", "-m", "backticks", "`a`")),
            repr(
                "the shell expands the backticks `a` inside this double-quoted -m before git sees it, so that "
                "text silently disappears from the message. Write the message to a file and use "
                "`git commit -F <file>` (or `gh ... --body-file <file>`)."
            ),
        )

    def test_two_expansions_unquoted_and_the_tag_remedy(self) -> None:
        self.assertEqual(
            self.message(
                expansion("git tag", "-m", "substitution", "$(a)", False),
                expansion("git tag", "-m", "history", "!x", False),
            ),
            repr(
                "the shell expands the command substitution $(a) and the history expansion !x inside this "
                "unquoted -m before git sees it, so that text silently disappears from the message. Write the "
                "message to a file and use `git tag -F <file>`."
            ),
        )

    def test_only_the_first_options_expansions_are_named(self) -> None:
        self.assertEqual(
            self.message(
                expansion("gh pr create", "--body", "backticks", "`a`"),
                expansion("git commit", "-m", "history", "!x"),
                expansion("gh pr create", "--body", "history", "!y"),
                expansion("gh pr create", "--title", "history", "!t"),
                expansion("gh pr create", "--body", "substitution", "$(z)"),
            ),
            repr(
                "the shell expands the backticks `a`, the history expansion !y and the command substitution $(z) "
                "inside this double-quoted --body before gh sees it, so that text silently disappears from the "
                "message. Write the body to a file and use `gh pr create --body-file <file>`."
            ),
        )
        # Options sorting before and after the first one.
        self.assertEqual(
            self.message(expansion("git tag", "-m", "history", "!a"), expansion("git commit", "-m", "history", "!b")),
            repr(
                "the shell expands the history expansion !a inside this double-quoted -m before git sees it, so "
                "that text silently disappears from the message. Write the message to a file and use "
                "`git tag -F <file>`."
            ),
        )
        self.assertIn(
            "expands the history expansion !a inside",
            self.message(expansion("git commit", "-m", "history", "!a"), expansion("gh pr create", "--body", "history", "!b")),
        )
        self.assertIn(
            "expands the history expansion !a and the history expansion !c inside this double-quoted --message",
            self.message(
                expansion("git commit", "--message", "history", "!a"),
                expansion("git commit", "-m", "history", "!b"),
                expansion("git commit", "--message", "history", "!c"),
            ),
        )

    def test_names_are_listed_with_commas_and_a_last_and(self) -> None:
        self.assertIn(
            "expands the history expansion !a and the history expansion !b inside",
            self.message(*(expansion("git commit", "-m", "history", "!" + c) for c in "ab")),
        )
        self.assertIn(
            "expands the history expansion !a, the history expansion !b, the history expansion !c and the "
            "history expansion !d inside",
            self.message(*(expansion("git commit", "-m", "history", "!" + c) for c in "abcd")),
        )

    def test_a_fragment_is_one_line_cut_past_sixty_characters(self) -> None:
        self.assertIn(
            "expands the history expansion !" + "x" * 59 + ", the history expansion !" + "y" * 56 + "... and the "
            "backticks `a b` inside",
            self.message(
                expansion("git commit", "-m", "history", "!" + "x" * 59),
                expansion("git commit", "-m", "history", "!" + "y" * 60),
                expansion("git commit", "-m", "backticks", "`a\nb`"),
            ),
        )

    def test_any_other_program_writes_its_body_to_a_file(self) -> None:
        self.assertEqual(
            self.message(expansion("gh issue create", "--body", "history", "!x", False)),
            repr(
                "the shell expands the history expansion !x inside this unquoted --body before gh sees it, so "
                "that text silently disappears from the message. Write the body to a file and use "
                "`gh issue create --body-file <file>`."
            ),
        )


class BraceExpansion(Direct):
    """``brace_alternatives``: the words bash's brace expansion makes."""

    def test_lists(self) -> None:
        self.returns(
            "g.brace_alternatives",
            {
                "a{b,c}d": ["abd", "acd"],
                "{a,b}": ["a", "b"],
                "{a,b,c}": ["a", "b", "c"],
                "{a+b,c}": ["a+b", "c"],
                "{a,b~}": ["a", "b~"],
                "{a,{b,c}}": ["a", "b", "c"],
                "{a,b}{c,d}": ["ac", "ad", "bc", "bd"],
                "x{a,b}y{c,d}": ["xayc", "xayd", "xbyc", "xbyd"],
                "pre{,x}": ["pre", "prex"],
                "{a,b}$": ["a$", "b$"],
            },
        )

    def test_what_is_not_a_list(self) -> None:
        # A parameter's braces, an unclosed brace, a group without commas
        # (a later one may still expand).
        self.returns(
            "g.brace_alternatives",
            {
                "${a,b}": ["${a,b}"],
                "x${a,b}": ["x${a,b}"],
                "xx${a,b}": ["xx${a,b}"],
                "a{b,c": ["a{b,c"],
                "x{y}z": ["x{y}z"],
                "{x}{a,b}": ["{x}a", "{x}b"],
            },
        )

    def test_sequences(self) -> None:
        self.returns(
            "g.brace_alternatives",
            {
                "{1..3}": ["1", "2", "3"],
                "x{1..3}": ["x1", "x2", "x3"],
                "{1..5..2}": ["1", "3", "5"],
                "{1..9..-3}": ["1", "4", "7"],
                "{5..1}": ["5", "4", "3", "2", "1"],
                "{-1..1}": ["-1", "0", "1"],
                "{a..c}": ["a", "b", "c"],
                "{c..a}": ["c", "b", "a"],
                "{1..a}": None,
                "{1..3..0}": None,
                # A later group that cannot expand refuses the whole word.
                "{a,b}{1..a}": None,
                "{1..2}x{1..3..0}": None,
            },
        )

    def test_at_most_256_words(self) -> None:
        cases = ["{1..256}", "{0..255}", "{1..512..2}", "{1..257}", "{1..513..2}", "{a,b}" * 8, "{a,b}" * 9]
        got = self.run_snippets(*(f"result = len(g.brace_alternatives({case!r}) or [])" for case in cases))
        self.assertEqual(got, ["256", "256", "256", "0", "0", "256", "0"])

    def test_a_sequence_of_more_than_256_words_is_refused_however_it_runs(self) -> None:
        # Past sys.maxsize too, where a range's len() raises.
        huge = "99999999999999999999"
        cases = ["{256..1}", "{1..255}", "{257..1}", "{1..1000000000}", f"{{1..{huge}}}", f"{{-{huge}..{huge}..3}}"]
        got = self.run_snippets(*(f"result = len(g.brace_alternatives({case!r}) or [])" for case in cases))
        self.assertEqual(got, ["256", "255", "0", "0", "0", "0"])

    def test_sequence_bounds_and_steps(self) -> None:
        self.returns(
            "g.brace_alternatives",
            {
                "{1..1}": ["1"],
                "{a..a}": ["a"],
                "{9..1..2}": ["9", "7", "5", "3", "1"],
                "{c..a..2}": ["c", "a"],
                "{a..e..2}": ["a", "c", "e"],
                "{A..C}": ["A", "B", "C"],
                "{1..10..3}": ["1", "4", "7", "10"],
                "{10..1..3}": ["10", "7", "4", "1"],
                "{-3..-1}": ["-3", "-2", "-1"],
                "{3..-1..2}": ["3", "1", "-1"],
                "{a..1}": None,
            },
        )


class BracedWords(Direct):
    """``expand_braces`` turns a brace word into the words bash makes of it."""

    def test_a_list_becomes_its_words(self) -> None:
        word = ("{a,b}", False, True, None, False, False, [], [])
        self.returns(
            "braced",
            {
                "echo {a,b}": [
                    ("echo", False, True, None, False, False, [], []),
                    ("a", False, True, None, False, False, [], []),
                    ("b", False, True, None, False, False, [], []),
                ],
                # A quoted brace expands nothing; a later word still does.
                "echo '{'a,b} {c,d}": [
                    ("echo", False, True, None, False, False, [], []),
                    word,
                    ("c", False, True, None, False, False, [], []),
                    ("d", False, True, None, False, False, [], []),
                ],
            },
        )

    def test_only_the_first_word_keeps_the_hazards(self) -> None:
        self.returns(
            "braced",
            {
                "echo {a,b}!x": [
                    ("echo", False, True, None, False, False, [], []),
                    ("a!x", False, True, None, False, False, [], [("history", "!x")]),
                    ("b!x", False, True, None, False, False, [], []),
                ],
            },
        )

    def test_each_word_globs_by_its_own_text(self) -> None:
        self.returns(
            "braced",
            {
                "echo {*a,b} {?a,[b} {a,b*}": [
                    ("echo", False, True, None, False, False, [], []),
                    ("*a", False, True, None, True, True, [], []),
                    ("b", False, True, None, False, False, [], []),
                    ("?a", False, True, None, True, True, [], []),
                    ("[b", False, True, None, True, True, [], []),
                    ("a", False, True, None, False, False, [], []),
                    ("b*", False, True, None, True, False, [], []),
                ],
            },
        )

    def test_a_word_this_reader_cannot_expand_is_computed(self) -> None:
        echo = ("echo", False, True, None, False, False, [], [])
        self.returns(
            "braced",
            {
                "echo {a,'b'} {c,d}": [
                    echo,
                    ("{a,b}", True, True, 0, False, False, [], []),
                    ("c", False, True, None, False, False, [], []),
                    ("d", False, True, None, False, False, [], []),
                ],
                "echo {1..300}": [echo, ("{1..300}", True, True, 0, False, False, [], [])],
                "echo {a,b}$(x)": [echo, ("{a,b}$(x)", True, True, 0, False, False, ["x"], [("substitution", "$(x)")])],
                "echo $x{a,b}": [echo, ("$x{a,b}", True, True, 0, False, False, [], [])],
                # An assignment's braces stay as they are.
                "echo x={a,b}": [echo, ("x={a,b}", False, True, None, True, False, [], [])],
            },
        )


class MessageExpansions(Direct):
    """What the shell-expansion rule notes in a message value."""

    def test_a_value_that_is_wholly_one_substitution_loses_nothing(self) -> None:
        self.returns("expansions", {'git commit -m "$(b)"': [], 'git commit -m "`b`"': []})

    def test_a_substitution_inside_other_text_is_noted_once(self) -> None:
        self.returns(
            "expansions",
            {
                'git commit -m " $(b)"': [("git commit", "-m", "substitution", "$(b)", True)],
                'git commit -m "x$(b)"': [("git commit", "-m", "substitution", "$(b)", True)],
                'git commit -m "x`b`"': [("git commit", "-m", "backticks", "`b`", True)],
                'git commit -m "!x"': [("git commit", "-m", "history", "!x", True)],
                'git commit -m "a!x" -m "a!x"': [("git commit", "-m", "history", "!x", True)],
                'git commit -m "$(a)$(b)"': [
                    ("git commit", "-m", "substitution", "$(a)", True),
                    ("git commit", "-m", "substitution", "$(b)", True),
                ],
            },
        )


FORCE = (
    "'git push --force' is forbidden.\nNever rewrite a pushed branch. To refresh it against main, merge instead:\n"
    "  git fetch origin main && git merge origin/main\nthen resolve any conflicts, commit, and `git push` normally.\n"
    "If a history rewrite is genuinely unavoidable, stop and ask the user to run it."
)
HOOKS = " Hooks auto-validate every commit and push; fix what they report instead of bypassing them."
COMPUTED = " is computed at run time and its arguments run git or override hooks or pushes." + HOOKS
TOO_DEEP = "nested shell programs too deep to verify"
LOST = (
    "'GIT_DIR' is set for this guard, and the command runs git without it, so git would read a repository or "
    "configuration the guard did not check." + HOOKS
)


def nested_heredocs(depth: int) -> str:
    """`cat <<E1` whose body runs `$(cat <<E2 …)`, ``depth`` deep."""
    body = "true"
    for n in range(1, depth + 1):
        body = f"cat <<E{n}\n$({body}\n)\nE{n}"
    return body


class Scripts(Direct):
    """``Analyzer.script``: an unparseable script, subshell directories, and
    the programs a command runs."""

    def test_an_unparseable_script_is_refused_only_when_it_runs_git(self) -> None:
        self.returns(
            "refused",
            {
                "echo 'x": None,
                "git push 'x": "the command cannot be parsed (unterminated single quote) and runs git or mentions a hook or push override",
                "echo --force 'x": "the command cannot be parsed (unterminated single quote) and runs git or mentions a hook or push override",
            },
        )

    def test_a_subshell_restores_the_directory_it_started_in(self) -> None:
        self.returns(
            "scoped",
            {
                "cd /a": ("/a", [], False, []),
                "(cd /a) ; cd b": ("/w/b", [], False, []),
                "(cd /a ; (cd /b) ; cd c) ; cd d": ("/w/d", [], False, []),
                "((cd /a) ; cd b) ; cd c": ("/w/c", [], False, []),
                "cd /a ; ( ( cd /b ) ) ; cd c": ("/a/c", [], False, []),
                "( cd /a ; ( cd /b ) ; cd c )": ("/a/c", [], False, []),
                "(true ; (cd /q ; (cd /r) ; true))": ("/q", [], False, []),
                "(true ; ((cd /q) ; true))": ("/w", [], False, []),
                # Nothing after the last subshell restores it.
                "(cd /a ; (cd /b ; (cd /c)))": ("/c", [], False, []),
                "cd $X ; cd b": ("\0unresolved", [], False, []),
                "cd": ("/w", [], False, []),
                "cd /a b": ("/a", [], False, []),
            },
        )

    def test_the_programs_a_command_runs_are_read(self) -> None:
        self.returns(
            "refused",
            {
                "echo $(git push --force)": FORCE,
                "echo x > $(git push --force)": FORCE,
                "cat < $(git push --force)": FORCE,
                "cat <<< $(git push --force)": FORCE,
                "cat <<E\n$(git push --force)\nE": FORCE,
            },
        )

    def test_each_nested_program_counts_towards_the_limit(self) -> None:
        self.returns(
            "refused",
            {
                "echo " + "$(echo " * 6 + "true" + ")" * 6: None,
                "echo " + "$(echo " * 7 + "true" + ")" * 7: TOO_DEEP,
                "cat <<E\n" + "$(echo " * 6 + "true" + ")" * 6 + "\nE": None,
                "cat <<E\n" + "$(echo " * 7 + "true" + ")" * 7 + "\nE": TOO_DEEP,
                nested_heredocs(6): None,
                nested_heredocs(7): TOO_DEEP,
                "eval " * 6 + "true": None,
                "eval " * 7 + "true": TOO_DEEP,
            },
        )

    def test_a_redirect_into_git_config_or_hooks_is_refused(self) -> None:
        self.returns(
            "refused",
            {
                "echo x > .git/config": "writing '.git/config' directly can disable the repository hooks." + HOOKS,
                "echo x > .git/hooks/pre-commit": "writing '.git/hooks/pre-commit' directly can disable the repository hooks." + HOOKS,
                "echo x > $X": None,
                "echo x > out": None,
            },
        )


class CommandPrefixes(Direct):
    """Assignments, wrappers, `function` and `coproc` before the command."""

    def test_wrappers_and_assignments_are_read_past(self) -> None:
        self.returns(
            "refused",
            {
                "env nice git push --force": FORCE,
                "env FOO=1 git push --force": FORCE,
                "FOO=1 BAR=2 env nice FOO=3 git push --force": FORCE,
                "/usr/bin/env git push --force": FORCE,
                "env -C $D git push --force": FORCE,
                "env -C /a git status": None,
                "A=1 " * 300: None,
            },
        )

    def test_function_and_coproc(self) -> None:
        self.returns(
            "refused",
            {
                "function f { git push --force; }": FORCE,
                "function f git push --force": FORCE,
                "function": None,
                "git function x": None,
                "coproc git push --force": FORCE,
                "coproc { git push --force; }": FORCE,
                "coproc NAME { git push --force; }": FORCE,
                "A=1 coproc NAME { git push --force; }": FORCE,
                "A=1 B=2 coproc NAME { git push --force; }": FORCE,
                # `coproc NAME cmd` runs NAME; a NAME is skipped only before a group.
                "coproc NAME git push --force": None,
                "{ coproc NAME git push --force": None,
                "coproc '(' git push --force": None,
                "coproc NAME '(' git push --force": None,
                "cat x y": None,
            },
        )

    def test_a_computed_command_whose_arguments_run_git_is_refused(self) -> None:
        self.returns(
            "refused",
            {
                '$"coproc" git status': "'coproc'" + COMPUTED,
                '$"function" git status': "'function'" + COMPUTED,
                "$D/env git status": "'$D/env'" + COMPUTED,
                "$X push --force": "'$X'" + COMPUTED,
                "$X --no-ver": "'$X'" + COMPUTED,
                "$X git": "'$X'" + COMPUTED,
                "$X a git": "'$X'" + COMPUTED,
                "$(echo git) status": None,
                "$X status": None,
            },
        )


class GitVariables(Direct):
    """How assignments, `export`, `unset` and their kin carry git's
    configuration variables to later commands."""

    def test_an_assignment_alone_is_exported_only_when_it_already_is(self) -> None:
        self.returns(
            "scoped",
            {
                "set -a ; GIT_DIR=x": ("/w", ["GIT_DIR"], True, []),
                "GIT_DIR=x": ("/w", [], False, []),
                ("GIT_DIR=x", (("GIT_DIR", "/h"),)): ("/w", ["GIT_DIR"], False, []),
                "export GIT_DIR=x ; GIT_DIR=y": ("/w", ["GIT_DIR"], False, []),
            },
        )

    def test_export_and_export_n(self) -> None:
        self.returns(
            "scoped",
            {
                "export GIT_DIR ; export GIT_DIR": ("/w", ["GIT_DIR"], False, []),
                "export FOO GIT_WORK_TREE=1 9x": ("/w", ["GIT_WORK_TREE"], False, []),
                "export -n GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                "export -an GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                # The command's own word is no name, even one that starts like one.
                "GIT_DIR/export x": ("/w", [], False, []),
                "export -n $X GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                "export GIT_DIR ; export -n GIT_DIR ; export -n GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                # Only `export` takes -n; any other declaration reads as an export.
                "local -n GIT_DIR": ("/w", ["GIT_DIR"], False, []),
                "declare -n GIT_DIR": ("/w", ["GIT_DIR"], False, []),
                "typeset GIT_DIR": ("/w", ["GIT_DIR"], False, []),
                "readonly GIT_DIR": ("/w", ["GIT_DIR"], False, []),
            },
        )

    def test_unset(self) -> None:
        self.returns(
            "scoped",
            {
                "unset GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                "unset GIT_DIR GIT_DIR": ("/w", [], False, ["GIT_DIR"]),
                "unset FOO GIT_CONFIG_COUNT": ("/w", [], False, ["GIT_CONFIG_COUNT"]),
                "unset $X": ("/w", [], False, ["*"]),
                "unset $X $Y": ("/w", [], False, ["*"]),
                "xargs GIT_DIR": ("/w", [], False, []),
            },
        )

    def test_an_injected_variable_reaches_nested_programs(self) -> None:
        injected = "'GIT_CONFIG_COUNT' was set earlier in this command and injects git configuration through the environment." + HOOKS
        self.returns(
            "refused",
            {
                "GIT_DIR=x git status": "'GIT_DIR' injects git configuration or repository selection through the environment, which this guard cannot verify." + HOOKS,
                "GIT_DIR=x ls": None,
                "GIT_CONFIG_COUNT=1 bash -c 'git status'": injected,
                # The variable the nested program inherited comes first.
                "GIT_CONFIG_COUNT=1 bash -c 'export GIT_DIR ; git status'": injected,
            },
        )

    def test_a_hook_selector_dropped_for_a_program_that_runs_git(self) -> None:
        hook = (("GIT_DIR", "/h"),)
        self.returns(
            "refused",
            {
                ("env -u GIT_DIR bash -c 'git status'", hook): LOST,
                ("unset GIT_DIR ; env -u GIT_DIR bash -c 'git status'", hook): LOST,
                ("env -u GIT_DIR bash -c x", hook): None,
                ("env -u GIT_DIR ls", hook): None,
            },
        )


class CommandKinds(Direct):
    def test_eval(self) -> None:
        self.returns(
            "refused",
            {"eval $x": "eval of a computed string cannot be verified", "eval x $y": "eval of a computed string cannot be verified"},
        )

    def test_an_inline_interpreter_program_is_read_for_the_telltale_words(self) -> None:
        self.returns(
            "refused",
            {
                "python3 -c 'x --force'": "an inline python3 program mentions a hook or push override." + HOOKS,
                "python3.12 -c 'x --force'": "an inline python3.12 program mentions a hook or push override." + HOOKS,
                "python3 --no-verify": "an inline python3 program mentions a hook or push override." + HOOKS,
                "ruby -e x --no-verify": "an inline ruby program mentions a hook or push override." + HOOKS,
                # The program's own path is not its text.
                "/x/--force/python3 -c x": None,
                "yes git push --force": None,
                "zip git push --force": None,
            },
        )

    def test_a_writer_on_git_config_or_hooks_is_refused(self) -> None:
        def on(name: str, target: str) -> str:
            return f"'{name}' on '{target}' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                "tee .git/config": on("tee", ".git/config"),
                "mv x .git/config": on("mv", ".git/config"),
                "dd of=.git/config": on("dd", "of=.git/config"),
                "ln -s x .git/hooks/pre-push": on("ln", ".git/hooks/pre-push"),
                "tee out.txt": None,
                "tee $X": None,
                # The writer's own path is not a target.
                "./.git/hooks/tee x": None,
                # sed writes only in place.
                "sed -i s/a/b/ .git/config": on("sed", ".git/config"),
                "sed -i s/a/b/ .git/config x": on("sed", ".git/config"),
                "sed --in-place s/a/b/ .git/config": on("sed", ".git/config"),
                "sed -e s/a/b/ -i .git/config": on("sed", ".git/config"),
                "sed s/a/b/ .git/config": None,
                # Nor is sed's own path its option.
                "-i/sed s/a/b/ .git/config": None,
                "--in-place/sed s/a/b/ .git/config": None,
                # cp, ln and install write only their destination.
                "cp .git/config out": None,
                "cp out .git/config": on("cp", ".git/config"),
                "cp -t .git/hooks x": on("cp", ".git/hooks"),
                "cp x -t .git/hooks y": on("cp", ".git/hooks"),
            },
        )

    def test_a_closing_word_ends_its_compound_and_find_runs_its_exec(self) -> None:
        self.returns(
            "refused",
            {
                "if true; then git push --force; fi": FORCE,
                "for x in a b; do git push --force; done": FORCE,
                "for x in a b; do true; done": None,
                "if true; then true; fi": None,
                "find . -exec git push --force ';'": FORCE,
                "find . -name x": None,
            },
        )

    def test_only_gh_is_read_as_gh(self) -> None:
        self.returns(
            "expansions",
            {
                'gh pr create --body "a`b`"': [("gh pr create", "--body", "backticks", "`b`", True)],
                'ls pr create --body "a`b`"': [],
                'cat pr create --body "a`b`"': [],
            },
        )


HOOK = (("GIT_DIR", "/h"),)
INJECTS = "'GIT_DIR' injects git configuration or repository selection through the environment, which this guard cannot verify." + HOOKS
SPLITS = "env -S splits a string into a command that cannot be verified"


def unknown(option: str) -> str:
    return f"'{option}' is an option this guard does not know, so the command it runs cannot be verified"


class WrittenOperands(Direct):
    """cp, ln and install write only their destination: `-t DIR`, or the
    last operand that is no option."""

    def test_the_target_directory(self) -> None:
        on = "'cp' on '.git/hooks' can disable the repository hooks." + HOOKS
        self.returns(
            "refused",
            {
                "cp -t .git/hooks x": on,
                "cp x -t .git/hooks y": on,
                "cp a b -t .git/hooks c": on,
                "cp --target-directory .git/hooks x": on,
                "cp -t out .git/config": None,
                "cp --target-directory=out .git/config": None,
                "cp .git/config -t out y": None,
                # With nothing after it, -t is no target.
                "cp -t": None,
                "cp .git/config -t": "'cp' on '.git/config' can disable the repository hooks." + HOOKS,
                "cp a b .git/config -t": "'cp' on '.git/config' can disable the repository hooks." + HOOKS,
            },
        )

    def test_every_form_gnu_reads_as_the_target_directory(self) -> None:
        def on(name: str) -> str:
            return f"'{name}' on '.git/hooks' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                # The value attached, by the whole name or a prefix that names it.
                "cp --target-directory=.git/hooks x": on("cp"),
                "cp --target=.git/hooks x": on("cp"),
                "cp --t=.git/hooks x": on("cp"),
                "cp --t .git/hooks x": on("cp"),
                "ln --target-directory=.git/hooks x": on("ln"),
                "install --target-directory=.git/hooks x": on("install"),
                # -t attached, or last in a cluster.
                "cp -t.git/hooks x": on("cp"),
                "cp -rt .git/hooks x": on("cp"),
                "cp -rt.git/hooks x": on("cp"),
                "ln -st .git/hooks x": on("ln"),
                # No target directory: `--` and a name no prefix of it ends options;
                # past -S (and install's -m) the cluster is a value.
                "cp -- .git/config out": None,
                # A lone `-` is a file, no prefix of --target-directory.
                "cp - .git/hooks y": None,
                "cp --tx=.git/hooks a": None,
                "cp -St .git/hooks y": None,
                "install -mt .git/hooks y": None,
                "cp --target-directory= out": None,
            },
        )

    def test_the_last_operand(self) -> None:
        self.returns(
            "refused",
            {
                "cp .git/config a b": None,
                "cp a .git/config b": None,
                "cp .git/config b": None,
                "cp -r a .git/hooks": "'cp' on '.git/hooks' can disable the repository hooks." + HOOKS,
                "cp -r": None,
                "install -m 755 x .git/hooks/pre-push": "'install' on '.git/hooks/pre-push' can disable the repository hooks." + HOOKS,
                # A computed operand may be the destination: all are judged.
                "cp x $Y .git/config": "'cp' on '.git/config' can disable the repository hooks." + HOOKS,
            },
        )

    def test_the_value_of_an_option_is_no_operand(self) -> None:
        def on(name: str, path: str = ".git/hooks") -> str:
            return f"'{name}' on '{path}' can disable the repository hooks." + HOOKS

        hook = ".git/hooks/pre-commit"
        self.returns(
            "refused",
            {
                # -t is the suffix, so the last operand is the destination.
                "cp -S -t x .git/hooks": on("cp"),
                "cp -rS -t x .git/hooks": on("cp"),
                "cp --suffix -t x .git/hooks": on("cp"),
                "cp --su -t x .git/hooks": on("cp"),
                "ln -S -t x .git/hooks": on("ln"),
                "install -m -t x .git/hooks": on("install"),
                "cp -S -t .git/hooks x": None,
                # A value after the operands is no destination.
                "cp a .git/hooks -S bak": on("cp"),
                "cp a .git/hooks --sp always": on("cp"),
                "cp a .git/hooks --no-p mode": on("cp"),
                "install x .git/hooks/pre-commit -m 755": on("install", hook),
                "install x .git/hooks/pre-commit -o root": on("install", hook),
                "install x .git/hooks/pre-commit -g wheel": on("install", hook),
                "install x .git/hooks/pre-commit --mode 755": on("install", hook),
                "install x .git/hooks/pre-commit --strip-program strip": on("install", hook),
                "cp .git/config out -S bak": None,
                # A value attached takes no next word.
                "cp -Sbak -t .git/hooks x": on("cp"),
                "cp --suffix=bak -t .git/hooks x": on("cp"),
                "cp a .git/hooks --suffix= x": None,
                # --strip is an option of its own, no prefix of --strip-program.
                "install --strip -t .git/hooks x": on("install"),
                # A name that is no option, or names two, takes no value.
                "cp a .git/hooks --suffixes bak": None,
                "cp --s -t x .git/hooks": None,
                # BSD stops reading options at the first operand: -S is a file.
                "cp a -S .git/hooks": on("cp"),
            },
        )

    def test_past_an_operand_bsd_reads_the_target_option_as_a_file(self) -> None:
        def on(name: str, path: str = ".git/hooks") -> str:
            return f"'{name}' on '{path}' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                # An operand before the target option: BSD's destination is the last word.
                "cp a -t out .git/hooks": on("cp"),
                "cp a -tout .git/hooks": on("cp"),
                "cp a -rt out .git/hooks": on("cp"),
                "cp a --target-directory=out .git/hooks": on("cp"),
                "cp a --target-directory out .git/hooks": on("cp"),
                "cp a --t=out .git/hooks": on("cp"),
                "ln a -t out .git/hooks": on("ln"),
                "ln -s a -t out .git/hooks": on("ln"),
                "install a -t out .git/hooks": on("install"),
                "cp $X -t out .git/hooks": on("cp"),
                "cp - -t out .git/hooks": on("cp"),
                # BSD's -S takes no value, so bak is its first operand.
                "cp -S bak -t out .git/hooks": on("cp"),
                "install -S x -t out .git/hooks": on("install"),
                # A value GNU reads, which this does not tell from an operand.
                "install -m 755 -t out .git/hooks/x": on("install", ".git/hooks/x"),
                "cp --suffix bak -t out .git/config": on("cp", ".git/config"),
                # Only the last word: the others are BSD's sources.
                "cp a -t out .git/config y": None,
                "cp .git/config -t out y": None,
                # No operand before it: BSD refuses the option and writes nothing.
                "cp -t out .git/config": None,
                "cp -rt out .git/config": None,
                "cp -r -t out .git/config": None,
                "cp --target-directory=out .git/config": None,
            },
        )

    def test_past_a_double_dash_every_word_is_an_operand(self) -> None:
        def on(name: str, path: str = ".git/hooks") -> str:
            return f"'{name}' on '{path}' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                # Past `--`, GNU and BSD both write into the last word.
                "cp -- -t out .git/hooks": on("cp"),
                "cp -- -tout .git/hooks": on("cp"),
                "cp -- --target-directory=out .git/hooks": on("cp"),
                "cp -- --t out .git/hooks": on("cp"),
                "cp -r -- -t out .git/hooks": on("cp"),
                'cp "--" -t out .git/hooks': on("cp"),
                "ln -- -t out .git/hooks": on("ln"),
                "ln -s -- -t out .git/hooks": on("ln"),
                "install -- -t out .git/hooks": on("install"),
                "install -- a -x/../.git/hooks": on("install", "-x/../.git/hooks"),
                "install a -- -x/../.git/hooks": on("install", "-x/../.git/hooks"),
                # GNU reads `--` as -S's suffix; BSD's -S takes no value, so
                # `--` ends its options.
                "cp -S -- -t out .git/hooks": on("cp"),
                "install -S -- -t out .git/hooks": on("install"),
                "install -S -- a -x/../.git/hooks": on("install", "-x/../.git/hooks"),
                # Here GNU writes into .git/hooks, its target.
                "cp -S -- -t .git/hooks x": on("cp"),
                # GNU writes out and BSD fails on the option: refused all the same.
                "cp --suffix -- -t out .git/config": on("cp", ".git/config"),
                "ln -S -- -t out .git/config": on("ln", ".git/config"),
                # A target option before `--` is GNU's destination, and BSD fails on it.
                "cp -t out -- .git/config": None,
                "cp -t out -- -x .git/config": None,
                "cp -t -- .git/config": None,
                "cp -t out .git/config --": None,
                # Past `--`, -t is a file and its git path a source.
                "cp -- -t .git/hooks x": None,
                "cp -- --target-directory=.git/hooks x": None,
                "cp a -- -t .git/hooks x": None,
                "ln -- -t .git/hooks x": None,
                # Past `--`, -S and -m are files too, and y the destination.
                "cp -- .git/config -S y": None,
                "install -- .git/config -m y": None,
                # The sources stay reads.
                "cp -- .git/config out": None,
                "cp --": None,
            },
        )

    def test_past_an_operand_bsd_writes_a_last_word_that_starts_with_a_dash(self) -> None:
        def on(path: str, name: str = "install") -> str:
            return f"'{name}' on '{path}' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                # BSD's getopt stops at a, and the last word is its destination.
                "install a -x/../.git/hooks": on("-x/../.git/hooks"),
                "install a b -x/../.git/hooks": on("-x/../.git/hooks"),
                "install -p a -x/../.git/hooks": on("-x/../.git/hooks"),
                "install a -x/../.git/config": on("-x/../.git/config"),
                # GNU reads these last words as -S or -g with a value, and fails
                # or writes b; BSD writes the last word.
                "install a -S/../.git/hooks": on("-S/../.git/hooks"),
                "install a b -S/../.git/hooks": on("-S/../.git/hooks"),
                "install a -g/../.git/hooks": on("-g/../.git/hooks"),
                # An upper-case git path has no t or S to send cp or ln down
                # the target option's branch.
                "cp a -x/../.GIT/hooks": on("-x/../.GIT/hooks", "cp"),
                "ln a -x/../.GIT/HOOKS": on("-x/../.GIT/HOOKS", "ln"),
                # x is -D's value to BSD and an operand to GNU: both fail.
                "install -D x -x/../.git/hooks": on("-x/../.git/hooks"),
                # BSD fails on --verbose, and GNU on -x.
                "install --verbose a -x/../.git/hooks": on("-x/../.git/hooks"),
                # GNU's target comes first, and BSD fails on -t.
                "install -t out a -x/../.git/hooks": None,
                # Only the last word: BSD's destination is -x, GNU's is b.
                "install .git/config b -x": None,
                # A word before the last that starts with `-` is a source.
                "install a -x/../.git/hooks b": None,
            },
        )

    def test_bsd_install_takes_the_target_option_as_a_value(self) -> None:
        def on(path: str = ".git/hooks") -> str:
            return f"'install' on '{path}' can disable the repository hooks." + HOOKS

        self.returns(
            "refused",
            {
                # BSD's -B, -D, -M and -T take -t as their value, and BSD
                # writes into the last word.
                "install -D -t out .git/hooks": on(),
                "install -Dt out .git/hooks": on(),
                "install -pD -t out .git/hooks": on(),
                "install -pDt out .git/hooks": on(),
                "install -B -t out .git/hooks": on(),
                "install -T -t out .git/hooks": on(),
                "install -M -t out .git/hooks": on(),
                "install -D -t out .git/config": on(".git/config"),
                "install -D --target-directory out .git/hooks": on(),
                "install -D --target-directory=out x .git/hooks": on(),
                "install -Dtout x .git/hooks": on(),
                # GNU reads -D as -S's suffix; BSD's -S is a flag.
                "install -S -D -t out .git/hooks": on(),
                # BSD rejects -t as the value, and GNU has no such letter.
                "install -l -t out .git/hooks": on(),
                "install -h -t out .git/hooks": on(),
                "install -f -t out .git/hooks": on(),
                # -D is -m's value; BSD then fails on the mode.
                "install -m -D -t out .git/hooks": on(),
                # One operand is left, and BSD fails.
                "install -D --target-directory=out .git/hooks": on(),
                "install -D --t=out .git/hooks": on(),
                "install -Dtout .git/hooks": on(),
                # Refused on main already: x is BSD's first operand.
                "install -D x -t out .git/hooks": on(),
                # The value takes a letter of its own, so BSD reads -t, and fails.
                "install -DD -t out .git/hooks": None,
                "install -Bx -t out .git/hooks": None,
                "install -D -p -t out .git/config": None,
                # GNU's target, and BSD fails on -t.
                "install -t out .git/hooks": None,
                "install -p -t out .git/config": None,
                # A BSD-valued letter in the target's value is no option.
                "install -tout .git/config": None,
                # BSD's cp and ln take no value.
                "cp -D -t out .git/hooks": None,
                "cp -Dt out .git/hooks": None,
                "ln -D -t out .git/hooks": None,
            },
        )


class Wrappers(Direct):
    """``skip_wrapper`` reads a wrapper's own options to find the command
    it runs."""

    def test_env_assignments_and_env_dash(self) -> None:
        self.returns(
            "refused",
            {
                "env - git push --force": FORCE,
                "env FOO=1 BAR=2 git push --force": FORCE,
                "env 'GIT_DIR=x' git status": INJECTS,
                "env 'FOO=1' 'GIT_DIR=x' git status": INJECTS,
                "env GIT_DIR=$X git status": INJECTS,
                "env $X=1 git status": "'$X=1'" + COMPUTED,
                "env =x git status": None,
                "env + git push --force": None,
                "env - -S x": SPLITS,
                # Only env reads them so.
                "nice - git push --force": None,
                "doas - git push --force": None,
                "nice 'GIT_DIR=x' git status": None,
                "doas 'GIT_DIR=x' git status": None,
            },
        )

    def test_options_and_their_values(self) -> None:
        self.returns(
            "refused",
            {
                "nice -n 5 git push --force": FORCE,
                "nice -n5 git push --force": FORCE,
                "nice -5 git push --force": FORCE,
                "nice -- git push --force": FORCE,
                "env --chdir /a git push --force": FORCE,
                "env --chdir=/a git push --force": FORCE,
                "timeout 5 git push --force": FORCE,
                "timeout -k 1 5 git push --force": FORCE,
                "timeout -s KILL 5 git push --force": FORCE,
                "caffeinate -t 60 git push --force": FORCE,
                "time -p git push --force": FORCE,
                "stdbuf -oL git push --force": FORCE,
                "exec -a x git push --force": FORCE,
                "command -v git push --force": FORCE,
                "if git push --force": FORCE,
                "sudo -C 3 git push --force": FORCE,
                "doas -C /a git push --force": FORCE,
                "sudo -u root git push --force": FORCE,
                "env --chdir": None,
                "env -u": None,
                "timeout": None,
                "env -C /a -C b git status": None,
                "env -uXY git status": None,
            },
        )

    def test_an_option_after_another_is_read_too(self) -> None:
        self.returns(
            "refused",
            {
                "env --chdir /a -S x": SPLITS,
                "env --null -S x": SPLITS,
                "env -C /a -S x": SPLITS,
                "env -S 'git push --force'": SPLITS,
                "env --split-string='x'": SPLITS,
                "nice -5 --frob git status": unknown("nice --frob"),
                # After `--` comes the command.
                "env -- -S x": None,
            },
        )

    def test_an_unknown_option_before_git_is_refused(self) -> None:
        self.returns(
            "refused",
            {
                "sudo -5 git push --force": unknown("sudo -5"),
                "env -5 git push --force": unknown("env -5"),
                "nice -+ git push --force": unknown("nice -+"),
                "nice -! git push --force": unknown("nice -!"),
                "env --frob git status": unknown("env --frob"),
                "env -X git status": unknown("env -X"),
                "env -X --no-verify": unknown("env -X"),
                "env -ab git status": unknown("env -ab"),
                "env --frob ls": None,
            },
        )

    def test_the_hook_selectors_env_drops(self) -> None:
        self.returns(
            "refused",
            {
                ("env -u GIT_DIR bash -c 'git status'", HOOK): LOST,
                ("env -uGIT_DIR bash -c 'git status'", HOOK): LOST,
                ("env -vuGIT_DIR bash -c 'git status'", HOOK): LOST,
                ("env --unset=GIT_DIR bash -c 'git status'", HOOK): LOST,
                ("env -u $X bash -c 'git status'", HOOK): LOST,
                ("env - bash -c 'git status'", HOOK): LOST,
                ("env -i bash -c 'git status'", HOOK): LOST,
                ("env -iu GIT_DIR bash -c 'git status'", HOOK): LOST,
                ("env --ignore-environment bash -c 'git status'", HOOK): LOST,
                ("env -u GIT_DIR ls git", HOOK): LOST,
                ("env -u GIT_DIR $X", HOOK): LOST,
                ("env -vuX GIT_DIR bash -c 'git status'", HOOK): None,
                ("env -vu GIT_DIR ls", HOOK): None,
                ("env -Xi $X", HOOK): None,
                ("env --null bash -c 'git status'", HOOK): None,
                ("env --debug bash -c 'git status'", HOOK): None,
                ("env -v bash -c 'git status'", HOOK): None,
                ("env -0 bash -c 'git status'", HOOK): None,
                ("env -C GIT_DIR bash -c 'git status'", HOOK): None,
                ("env ls git", HOOK): None,
                ("env -u GIT_DIR", HOOK): None,
                # git itself is refused where its configuration is read.
                ("env -u GIT_DIR git status", HOOK): None,
                ("env -u GIT_DIR git $X", HOOK): None,
                # sudo's and doas's -u name a user, and their -i is no env -i.
                ("sudo -u GIT_DIR bash -c 'git status'", HOOK): None,
                ("doas -u GIT_DIR bash -c 'git status'", HOOK): None,
                ("sudo -u root bash -c 'git status'", HOOK): None,
                ("sudo -i bash -c 'git status'", HOOK): None,
                ("caffeinate -i bash -c 'git status'", HOOK): None,
            },
        )

    def test_env_dash_c_moves_the_push(self) -> None:
        cases = {
            "env -C $D git push origin main": "cannot statically resolve the directory this push runs in.",
            "env -u $D -C $D git push origin main": "cannot statically resolve the directory this push runs in.",
            "sudo -C $D git push origin main": "the push configuration this push would follow could not be read.",
            "doas -C $D git push origin main": "the push configuration this push would follow could not be read.",
        }
        got = self.run_snippets(
            *(f"result = g.check({case!r}, __import__('os').getcwd(), read_config=True).splitlines()[0]" for case in cases)
        )
        self.assertEqual(got, [repr(value) for value in cases.values()])


class SetOptions(Direct):
    def test_allexport_on_and_off(self) -> None:
        on, off = ("/w", [], True, []), ("/w", [], False, [])
        self.returns(
            "scoped",
            {
                "set -a": on,
                "set +a": off,
                "set -a ; set +a": off,
                "set -e -a": on,
                "set $X": on,
                "set -o allexport": on,
                "set -eo allexport": on,
                "set -o $X": on,
                "set +o allexport": off,
                "set -a +o allexport": off,
                "set -a -o pipefail": on,
                "set -o pipefail -a": on,
                "set -o pipefail": off,
                "set -o a": off,
                "set -o": off,
                # Options end at `--`, `-` or an operand.
                "set -- -a": off,
                "set - -a": off,
                "set x -a": off,
            },
        )


class Injection(Direct):
    def test_an_injected_variable_is_refused_before_git_or_a_computed_command(self) -> None:
        self.returns(
            "refused",
            {
                "GIT_DIR=x git": INJECTS,
                "GIT_DIR=x /usr/bin/git status": INJECTS,
                "GIT_DIR=x $X": INJECTS,
                "GIT_DIR=x ls git": None,
                "GIT_DIR=x ls $X": None,
                "GIT_DIR=x cat": None,
            },
        )


class ShellOptions(Direct):
    """``shell`` reads a shell's options up to its first operand."""

    def test_dash_c_makes_the_operand_the_program(self) -> None:
        self.returns(
            "refused",
            {
                "bash -c 'git push --force'": FORCE,
                "bash -ec 'git push --force'": FORCE,
                "bash -s -c 'git push --force'": FORCE,
                "bash -c -- 'git push --force'": FORCE,
                "bash -o pipefail -c 'git push --force'": FORCE,
                "bash +o pipefail -c 'git push --force'": FORCE,
                "bash -O extglob -c 'git push --force'": FORCE,
                "bash --rcfile x -c 'git push --force'": FORCE,
                "bash --init-file x -c 'git push --force'": FORCE,
                "bash --norc -c 'git push --force'": FORCE,
                LONG + " ; bash " + "-x " * 300 + "-c 'git push --force'": FORCE,
                "bash +c 'git push --force'": None,
                "bash -- -c 'git push --force'": None,
                "bash -c": None,
                "bash -o": None,
                "bash x": None,
                "bash -s": None,
            },
        )

    def test_stdin_is_the_program_without_an_operand_or_with_dash_s(self) -> None:
        program = "echo 'git push --force' | "
        self.returns(
            "refused",
            {
                program + "bash": FORCE,
                program + "bash -s": FORCE,
                program + "bash -x": FORCE,
                program + "bash +s": FORCE,
                program + "bash -s x": FORCE,
                program + "bash +s x": None,
                program + "bash -c ls": None,
                program + "bash -- x": None,
            },
        )

    def test_a_computed_option_before_git_is_refused(self) -> None:
        computed = "a shell whose options are computed at run time cannot be verified"
        self.returns(
            "refused",
            {
                "bash $X -c 'git push --force'": computed,
                "bash $X git": computed,
                "bash $X ls": None,
                "bash $X": None,
                "bash $(echo git) x": None,
            },
        )


def chain(depth: int, wrap) -> str:
    """``true`` inside ``depth`` programs, each built by ``wrap(inner, n)``."""
    program = "true"
    for n in range(1, depth + 1):
        program = wrap(program, n)
    return program


PIPE = "a shell reading its program from a pipe cannot be verified"
SUBSTITUTED = "a shell running a process substitution's output cannot be verified"
HOOKS_PATH = "'-c core.hooksPath=...' repoints the repository hooks." + HOOKS
NO_VERIFY = "--no-verify is forbidden on all git commands." + HOOKS


class ShellPrograms(Direct):
    """``source`` and ``shell_program``: what a shell runs, and where."""

    def test_source_runs_stdin_in_this_shell(self) -> None:
        self.returns(
            "refused",
            {
                "source /dev/stdin <<E\ngit push --force\nE": FORCE,
                ". /dev/stdin <<E\ngit push --force\nE": FORCE,
                "source -- /dev/stdin <<E\ngit push --force\nE": FORCE,
                "source /dev/stdin <<< 'git push --force'": FORCE,
                "source /dev/fd/0 <<< 'git push --force'": FORCE,
                "source <(echo x)": SUBSTITUTED,
                "source -- <(echo x)": SUBSTITUTED,
                # `source -` reads a file named "-"; only the first operand counts.
                "source - <<E\ngit push --force\nE": None,
                "source -- <<E\ngit push --force\nE": None,
                "source - /dev/stdin <<E\ngit push --force\nE": None,
                "source + /dev/stdin <<E\ngit push --force\nE": None,
                "source x /dev/stdin <<E\ngit push --force\nE": None,
                "source x <(echo x)": None,
                "source file": None,
                "source": None,
            },
        )
        self.returns(
            "scoped",
            {
                "source /dev/stdin <<E\ncd /a\nE": ("/a", [], False, []),
                "source /dev/stdin <<< 'export GIT_DIR'": ("/w", ["GIT_DIR"], False, []),
                "bash <<E\ncd /a\nE": ("/w", [], False, []),
            },
        )

    def test_what_a_shell_runs(self) -> None:
        self.returns(
            "refused",
            {
                "bash -c 'git push --force' x": FORCE,
                'bash -c "$(git push --force)"': FORCE,
                'bash -c "x$(git push --force)"': FORCE,
                'bash -c "$X"': "a nested shell program built at run time cannot be verified",
                # A substitution's body is read, and then the program refused.
                'bash -c "$(true)"': "a nested shell program built at run time cannot be verified",
                'bash -c "echo $(true)"': "a nested shell program built at run time cannot be verified",
                "bash <<E\ngit push --force\nE": FORCE,
                "bash <<< 'git push --force'": FORCE,
                "bash <<< $X": "a shell reading a computed here-string cannot be verified",
                "bash <(echo x)": SUBSTITUTED,
                "echo 'git push --force' | bash - x": FORCE,
                "echo 'git push --force' | bash /dev/stdin x": FORCE,
                # A script file is committed code.
                "bash -c x 'git push --force'": None,
                "bash x <(echo x)": None,
                "echo 'git push --force' | bash x -": None,
            },
        )

    def test_what_echo_or_printf_pipe_into_a_shell(self) -> None:
        self.returns(
            "refused",
            {
                "echo 'git push --force' | bash": FORCE,
                "echo -e 'git push \\x2d-force' | bash": FORCE,
                "echo -n 'git push --force' | bash": FORCE,
                "printf 'git push --force' | bash": FORCE,
                "printf '%s' 'git push --force' | bash": FORCE,
                '$"echo" ls | bash': None,
                "printf '%q' x | bash": "a shell reading printf output in a format this guard cannot render cannot be verified",
                "echo $X | bash": PIPE,
                "cat x | bash": PIPE,
                "ls | bash": PIPE,
            },
        )

    def test_each_kind_of_nested_program_counts_towards_the_limit(self) -> None:
        def quoted(prefix: str, suffix: str = ""):
            return lambda inner, n: prefix + shlex.quote(inner) + suffix

        def heredoc(head: str):
            return lambda inner, n: f"{head} <<E{n}\n{inner}\nE{n}"

        cases = {}
        for wrap in (
            quoted("bash -c "),
            quoted("bash <<< "),
            quoted("echo ", " | bash"),
            quoted("printf %s ", " | bash"),
            heredoc("bash"),
            heredoc("source /dev/stdin"),
        ):
            cases[chain(6, wrap)] = None
            cases[chain(7, wrap)] = TOO_DEEP
        cases["xargs " * 5 + "bash -c true"] = None
        cases["xargs " * 6 + "bash -c true"] = TOO_DEEP
        cases["find . " + "-exec find . " * 4 + "-exec bash -c true"] = None
        cases["find . " + "-exec find . " * 5 + "-exec bash -c true"] = TOO_DEEP
        self.returns("refused", cases)


class XargsAndFind(Direct):
    def test_xargs_runs_the_command_after_its_options(self) -> None:
        computed = (
            "the refspec '$XARGS' is computed at run time and could carry a forcing '+'. Push a literal refspec "
            "(e.g. HEAD).\n" + FORCE.split("\n", 1)[1]
        )
        self.returns(
            "refused",
            {
                "xargs git push --force": FORCE,
                "xargs -n 1 git push --force": FORCE,
                "xargs -n1 git push --force": FORCE,
                "xargs -0 git push --force": FORCE,
                "xargs -I {} git push --force": FORCE,
                "xargs --max-args 1 git push --force": FORCE,
                "xargs env git push --force": FORCE,
                # Words from stdin are appended, computed.
                "xargs git push": computed,
                "xargs git status": None,
                "xargs -n": None,
                "xargs": None,
            },
        )

    def test_find_runs_each_exec_up_to_its_terminator(self) -> None:
        self.returns(
            "refused",
            {
                "find . -exec git push --force \\;": FORCE,
                "find . -execdir git push --force +": FORCE,
                "find . -ok git push --force \\;": FORCE,
                "find . -okdir git push --force \\;": FORCE,
                "find . -exec ls \\; -exec git push --force \\;": FORCE,
                "find . -exec git status \\; --no-verify": None,
                "find . -exec \\;": None,
                "find . -name x": None,
            },
        )


class Directories(Direct):
    def test_resolve_dir(self) -> None:
        unresolved = ("\0unresolved", [], False, [])
        self.returns(
            "scoped",
            {
                "cd a": ("/w/a", [], False, []),
                "cd /a ; cd b": ("/a/b", [], False, []),
                "cd ~x": unresolved,
                "cd $X": unresolved,
                "cd $X ; cd b": unresolved,
                "cd $X ; cd /b": ("/b", [], False, []),
            },
        )

    def test_a_relative_directory_with_no_base_is_read_from_the_guards_own(self) -> None:
        analyzer = "g.Analyzer({base!r}, read_config=False, paired_changes=(), tolerate_detection=False)"
        got = self.run_snippets(
            f"scope = g.Scope(cwd=None); {analyzer.format(base='/w')}.script('cd x', None, 0, scope); result = scope.cwd",
            f"import os; scope = g.Scope(cwd=None); {analyzer.format(base=None)}.script('cd x', None, 0, scope); "
            "result = scope.cwd == os.path.join(os.getcwd(), 'x')",
        )
        self.assertEqual(got, ["'/w/x'", "True"])

    def test_a_directory_that_must_be_read_must_be_literal(self) -> None:
        analyzer = "g.Analyzer('/w', read_config=False, paired_changes=(), tolerate_detection=False)"
        got = self.run_snippets(
            *(
                f"result = {analyzer}.resolve_dir(g.parse({('x ' + text)!r})[0].words[1], '/w', {strict})"
                for text, strict in (("$D", True), ("~x", True), ("$D", False), ("a", True))
            )
        )
        remedy = (
            "This guard must read the target repository's push config to prove the push is not forced, and a "
            "shell-expanded path cannot be resolved statically.\nRe-run it with a literal path (or from inside the "
            "target repo) so the check can see the right repository."
        )
        self.assertEqual(
            got,
            [
                "raised Blocked: cannot statically resolve the directory '$D'.\n" + remedy,
                "raised Blocked: cannot statically resolve the directory '~x'.\n" + remedy,
                repr("\0unresolved"),
                repr("/w/a"),
            ],
        )


class GitOptions(Direct):
    """git's own options before its subcommand, with their values."""

    def test_config_overrides(self) -> None:
        self.returns(
            "refused",
            {
                "git -ccore.hooksPath=/dev/null commit": HOOKS_PATH,
                "git -c core.hooksPath=/dev/null commit": HOOKS_PATH,
                "git -ccore.hooksPath": HOOKS_PATH,
                "git -cx=y -c core.hooksPath=/dev/null commit": HOOKS_PATH,
                "git -C /a -c core.hooksPath=x commit": HOOKS_PATH,
                "git -p -c alias.x=y status": "'-c alias.x=...' defines an alias this guard cannot see through." + HOOKS,
                "git --config-env=core.hooksPath=X commit": "'--config-env core.hooksPath=...' repoints the repository hooks." + HOOKS,
                "git --config-env core.hooksPath=X commit": "'--config-env core.hooksPath=...' repoints the repository hooks." + HOOKS,
                "git -c$K=x status": "'-c $K=x' computes its configuration key in the shell, so it cannot be verified." + HOOKS,
                "git -c -C /a commit": None,
                "git -cX": None,
                "git -c": None,
                "git --config-env": None,
            },
        )

    def test_the_subcommand_comes_after_every_option_and_value(self) -> None:
        self.returns(
            "refused",
            {
                "git -cuser.name=x commit --no-verify": NO_VERIFY,
                "git -c user.name=x commit --no-verify": NO_VERIFY,
                "git --config-env= commit --no-verify": NO_VERIFY,
                "git -C /a commit --no-verify": NO_VERIFY,
                "git -C=/a commit --no-verify": NO_VERIFY,
                "git --git-dir=/a commit --no-verify": NO_VERIFY,
                "git --git-dir /a commit --no-verify": NO_VERIFY,
                "git --bare commit --no-verify": NO_VERIFY,
                "git -C": None,
                "git --git-dir": None,
            },
        )


RUNTIME = (
    "a word expanded at run time sits in an option position of git commit, where it could become --no-verify. "
    "Write the flags literally." + HOOKS
)
DASH_N = "'git commit -n' is --no-verify." + HOOKS
CHOSEN = "may be an alias of a repository chosen at run time, which cannot be read." + HOOKS
REMEDY = (
    " Stage the required change with it, running git from inside that repository. If this change truly needs "
    "none, ask the user before committing it alone."
)


class GitSubcommands(Direct):
    """``git``'s dispatch once its options are read: overrides, a computed
    subcommand, and --no-verify on the rest."""

    def test_the_subcommands_and_their_checks(self) -> None:
        self.returns(
            "refused",
            {
                "git $X --force": "a computed git subcommand with hook or push overrides cannot be verified." + HOOKS,
                "git $X --no-ver": "a computed git subcommand with hook or push overrides cannot be verified." + HOOKS,
                "git $X status": None,
                "git config core.hooksPath /dev/null": "changing core.hooksPath repoints the repository hooks." + HOOKS,
                "git status --no-verify": NO_VERIFY,
                "git log - --no-verify": NO_VERIFY,
                "git log -- --no-verify": None,
                "git log x -- --no-verify": None,
                # Only commit reads -n as --no-verify.
                "git add -n x": None,
                "git clone -n x": None,
                "git am -n": None,
            },
        )
        self.returns(
            "expansions",
            {
                'git tag -m "a`b`"': [("git tag", "-m", "backticks", "`b`", True)],
                'git worktree -m "a`b`"': [],
                'git status -m "a`b`"': [],
            },
        )

    def test_configuration_overrides(self) -> None:
        def why(option: str, key: str, what: str) -> str:
            return f"'{option} {key}=...' {what}." + HOOKS

        self.returns(
            "refused",
            {
                "git -c $K=x status": "'-c $K=x' computes its configuration key in the shell, so it cannot be verified." + HOOKS,
                "git -c 'X$K=x' status": None,
                "git -c core.hookspath=x status": why("-c", "core.hookspath", "repoints the repository hooks"),
                "git -c CORE.HOOKSPATH=x status": why("-c", "CORE.HOOKSPATH", "repoints the repository hooks"),
                "git -c ' core.hooksPath'=x status": why("-c", " core.hooksPath", "repoints the repository hooks"),
                "git -c alias.x=y status": why("-c", "alias.x", "defines an alias this guard cannot see through"),
                "git -c ALIAS.x=y status": why("-c", "ALIAS.x", "defines an alias this guard cannot see through"),
                "git -c include.path=x status": why("-c", "include.path", "includes configuration this guard cannot read"),
                "git -c includeIf.gitdir:x.path=y status": why(
                    "-c", "includeIf.gitdir:x.path", "includes configuration this guard cannot read"
                ),
                "git -c includeIf.x status": None,
                "git -c x.path=y status": None,
            },
        )

    def test_push_refspec_overrides(self) -> None:
        unread = "sets a push refspec from a value this guard cannot read, so it cannot be proven non-forcing.\n"
        rest = FORCE.split("\n", 1)[1]
        self.returns(
            "refused",
            {
                "git -c remote.origin.push=+HEAD:main push origin": "'-c remote.origin.push=+HEAD:main' sets a forcing '+' push refspec.\n" + rest,
                "git -c 'remote.origin.push= +HEAD' push origin main": "'-c remote.origin.push= +HEAD' sets a forcing '+' push refspec.\n" + rest,
                "git --config-env=remote.origin.push=X push origin main": "'--config-env remote.origin.push=...' " + unread + rest,
                "git -c remote.origin.push=$X push origin main": "'-c remote.origin.push=...' " + unread + rest,
                "git -c remote.origin.push=HEAD:main push origin main": None,
                "git -c remote.origin.pushx=+a push origin main": None,
            },
        )


class Commit(Direct):
    """``commit``: a hook bypass among git commit's options, past their values."""

    def test_dash_n_anywhere_among_the_flags(self) -> None:
        self.returns(
            "refused",
            {
                "git commit -n": DASH_N,
                "git commit -an": DASH_N,
                "git commit -m x -n": DASH_N,
                "git commit - -n": DASH_N,
                "git commit -m$X -n": DASH_N,
                "git commit -S -n": DASH_N,
                "git commit -u -n": DASH_N,
                "git commit -v -n": DASH_N,
                "git commit --author=x -n": DASH_N,
                "git commit --author x -n": DASH_N,
                "git commit x -n": DASH_N,
                # A value, or past `--`, is no flag.
                "git commit -m -n": None,
                "git commit -mn": None,
                "git commit -F -n": None,
                "git commit -C -n": None,
                "git commit -c -n": None,
                "git commit -t -n": None,
                "git commit -Sn": None,
                "git commit -un": None,
                "git commit --message -n": None,
                "git commit --mes -n": None,
                "git commit --m -n": None,
                "git commit -- -n": None,
                "git commit -m": None,
                "git commit --message": None,
                "git commit -": None,
            },
        )

    def test_long_no_verify(self) -> None:
        self.returns(
            "refused",
            {
                "git commit --no-verify": NO_VERIFY,
                "git commit --no-ver": NO_VERIFY,
                "git commit --message=x --no-verify": NO_VERIFY,
                "git commit --no-verify=$X": NO_VERIFY,
                "git commit --message=$X": None,
                "git commit -- --no-verify": None,
            },
        )

    def test_a_computed_word_in_an_option_position(self) -> None:
        self.returns(
            "refused",
            {
                "git commit -$X": RUNTIME,
                "git commit -x$X": RUNTIME,
                "git commit $X": RUNTIME,
                "git commit $X -- -n": RUNTIME,
                'git commit $"--" -n': RUNTIME,
                "git commit -m$X": None,
                "git commit -S$X": None,
            },
        )

    def test_whether_tracked_changes_are_staged_too(self) -> None:
        cases = ["-a", "--all", "--al", "-m -a", "", "-- -a", "-Sa", "--amend", "--author=y"]
        got = self.run_snippets(
            *(
                f"result = g.Analyzer('/w', read_config=False, paired_changes=(), tolerate_detection=False)"
                f".commit(g.parse({('x ' + case)!r})[0].words[1:])"
                for case in cases
            )
        )
        self.assertEqual(got, ["True", "True", "False", "False", "False", "False", "False", "False", "False"])

    def test_the_messages_it_reads(self) -> None:
        def noted(flag: str) -> list:
            return [("git commit", flag, "backticks", "`b`", True)]

        self.returns(
            "expansions",
            {
                'git commit -m "a`b`"': noted("-m"),
                'git commit -m"a`b`"': noted("-m"),
                'git commit -am"a`b`"': noted("-m"),
                'git commit -am "a`b`"': noted("-m"),
                'git commit -vam"x`b`"': noted("-m"),
                'git commit -m x -m "a`b`"': noted("-m"),
                'git commit --message "a`b`"': noted("--message"),
                'git commit --mes "a`b`"': noted("--message"),
                'git commit --message="a`b`"': noted("--message"),
                'git commit --mess="a`b`"': noted("--message"),
                # A whole substitution loses nothing; other options carry no message.
                'git commit -m"`b`"': [],
                'git commit -vam"`b`"': [],
                'git commit --message="`b`"': [],
                'git commit -mX "a`b`"': [],
                'git commit --amend="a`b`"': [],
                'git commit -F "a`b`"': [],
                'git commit -F"a`b`"': [],
                'git commit -t "a`b`"': [],
                'git commit -t"a`b`"': [],
                'git commit --author "a`b`"': [],
                'git commit -- -m "a`b`"': [],
            },
        )


class Tag(Direct):
    """``tag``: the expansions in git tag's message values."""

    def test_the_messages_it_reads(self) -> None:
        def noted(flag: str, fragment: str = "`b`") -> list:
            return [("git tag", flag, "backticks", fragment, True)]

        self.returns(
            "expansions",
            {
                'git tag -m"a`b`"': noted("-m"),
                'git tag -am"a`b`"': noted("-m"),
                'git tag -asm"x`b`"': noted("-m"),
                'git tag -xm "a`b`"': noted("-m"),
                'git tag -m$X"a`b`"': noted("-m"),
                'git tag - -m "a`b`"': noted("-m"),
                'git tag -m x -m "a`b`"': noted("-m"),
                'git tag --message "a`b`"': noted("--message"),
                'git tag --message "a`b`" x': noted("--message"),
                'git tag --message="a`b`"': noted("--message"),
                'git tag --mes "a`b`"': noted("--message"),
                'git tag --$X -m "a`b`"': noted("-m"),
                'git tag --file=x -m "a`b`"': noted("-m"),
                'git tag -u "a`b`" -m "c`d`"': noted("-m", "`d`"),
                'git tag --file "a`b`" -m "c`d`"': noted("-m", "`d`"),
                'git tag --fi "a`b`" -m "c`d`"': noted("-m", "`d`"),
                'git tag -m"`b`"': [],
                'git tag -asm"`b`"': [],
                'git tag --message="`b`"': [],
                'git tag -mX "a`b`"': [],
                'git tag -mxm "a`b`"': [],
                'git tag -$Xm "a`b`"': [],
                'git tag -u"a`b`"': [],
                'git tag -F"a`b`"': [],
                'git tag -F "a`b`"': [],
                'git tag --f -m "a`b`"': [],
                'git tag --x "a`b`"': [],
                'git tag -- -m "a`b`"': [],
                "git tag --file": [],
                "git tag -m": [],
                "git tag --message": [],
                "git tag --message=$X": [],
            },
        )


def git_here(where: Path, *args: str) -> None:
    env = dict(ENV, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", *args], cwd=where, env=env, check=True, capture_output=True, timeout=60)


class Aliases(Direct):
    """``alias``: a git alias is read from the repository git will use, and
    its expansion is judged."""

    def setUp(self) -> None:
        self.root = outside(self)
        self.repo = self.root / "aliases"
        (self.repo / "sub").mkdir(parents=True)
        git_here(self.repo, "init", "-q", ".")
        aliases = {
            "pub": "push --force", "bang": "!git push --force", "st": "status", "nv": "commit --no-verify",
            "say": "!echo", "cm": "!git commit",
            **{f"a{n}": f"a{n + 1}" for n in range(1, 7)}, "a7": "status",
            **{f"b{n}": f"b{n + 1}" for n in range(1, 6)}, "b6": "status",
        }
        for name, value in aliases.items():
            git_here(self.repo, "config", f"alias.{name}", value)

    def judged(self, cases: dict) -> None:
        self.returns("checked", {(text, str(self.repo if where is None else where), *more): value for (text, where, *more), value in cases.items()})

    def test_an_alias_is_expanded_and_judged(self) -> None:
        self.judged(
            {
                ("git pub", None): FORCE,
                ("git bang", None): FORCE,
                ("git nv", None): NO_VERIFY,
                ("git st", None): None,
                ("git nope", None): None,
                ("git -c remote.origin.push=+HEAD:main pub", None): "'-c remote.origin.push=+HEAD:main' sets a forcing '+' push refspec.\n" + FORCE.split("\n", 1)[1],
            },
        )

    def test_an_alias_chain_counts_towards_the_limit(self) -> None:
        self.judged({("git a1", None): TOO_DEEP, ("git b1", None): None})

    def test_an_alias_past_the_limit_is_refused_unread(self) -> None:
        # A script past the limit is refused first; alias holds its own limit.
        call = "g.Analyzer({repo!r}, read_config={read}, paired_changes=(), tolerate_detection=False).alias('pub', [], g.Scope(cwd={repo!r}), [], g.MAX_DEPTH{more})"
        got = self.run_snippets(
            *(
                "result = " + call.format(repo=str(self.repo), read=read, more=more)
                for read, more in ((True, " + 1"), (True, ""), (False, " + 1"))
            )
        )
        self.assertEqual(
            got,
            ["raised Blocked: 'git pub' is an alias chain too deep to verify." + HOOKS, "raised Blocked: " + TOO_DEEP, "None"],
        )

    def test_arguments_that_could_be_flags_stay_computed(self) -> None:
        self.judged(
            {
                ("git cm -*", None): RUNTIME,
                ("git cm $X", None): RUNTIME,
                ("git say --force", None): None,
                ("git say *x", None): None,
            },
        )

    def test_the_repository_is_the_one_git_will_use(self) -> None:
        self.judged(
            {
                ("git -C aliases pub", self.root): FORCE,
                ("git -C ./aliases/sub pub", self.root): FORCE,
                ("git -C sub pub", None): FORCE,
                ("git --git-dir=aliases/.git pub", self.root): FORCE,
                ("git --git-dir=.git pub", None): FORCE,
                ("cd sub && git pub", None): FORCE,
                ("cd $X && git pub", None): FORCE,
                ("git -C $D pub", None): "'git pub' " + CHOSEN,
                ("git -C ~x pub", None): "'git pub' " + CHOSEN,
                ("git --git-dir=$D pub", None): "'git pub' " + CHOSEN,
                ("git --git-dir=~x pub", None): "'git pub' " + CHOSEN,
                ("env -u GIT_DIR git pub", None, (("GIT_DIR", "/h"),)): LOST,
            },
        )


class EnvChdirPairedChanges(Direct):
    """``env_chdir_paired``: a commit `env -C` moves is judged in the
    repository git will really use."""

    def setUp(self) -> None:
        self.root = outside(self)
        self.repo = self.root / "paired"
        (self.repo / "db" / "changesets").mkdir(parents=True)
        (self.root / "other").mkdir()
        git_here(self.root / "other", "init", "-q", ".")
        git_here(self.repo, "init", "-q", ".")
        (self.repo / "db" / "schema.sql").write_text("x\n", encoding="utf-8")
        (self.repo / "db" / "changesets" / "1.sql").write_text("x\n", encoding="utf-8")
        git_here(self.repo, "add", "db/changesets/1.sql")
        git_here(self.repo, "commit", "-q", "-m", "init")
        # A tracked changeset changed but unstaged, and the schema staged alone.
        (self.repo / "db" / "changesets" / "1.sql").write_text("y\n", encoding="utf-8")
        git_here(self.repo, "add", "db/schema.sql")

    def judged(self, cases: dict) -> None:
        self.returns("checked", {(text, str(where), None, paired): value for (text, where, paired), value in cases.items()})

    def test_the_index_of_the_repository_it_moves_into(self) -> None:
        unpaired = (
            "'schema.sql' is staged without a path containing 'changesets/' in the repository 'env -C' moves this "
            "commit into: it needs a changeset." + REMEDY
        )
        chosen = "'env -C' runs this commit in a repository chosen at run time, whose index cannot be read." + REMEDY
        unread = "the index of the repository 'env -C' moves this commit into could not be read." + REMEDY
        self.judged(
            {
                ("env -C . git commit -m x", self.repo, True): unpaired,
                ("env -C . git --git-dir=.git commit -m x", self.repo, True): unpaired,
                # -a stages the tracked changeset too.
                ("env -C . git commit -a -m x", self.repo, True): None,
                ("env -C ../other git commit -m x", self.repo, True): None,
                ("env -C . git -C ../other commit -m x", self.repo, True): None,
                ("env -C $D git commit -m x", self.repo, True): chosen,
                ("env -C . git -C $D commit -m x", self.repo, True): chosen,
                ("env -C . git --git-dir=$D commit -m x", self.repo, True): chosen,
                ("env -C .. git commit -m x", self.repo, True): unread,
                ("env -C nonexistent-sub git commit -m x", self.repo, True): unread,
                # No paired change, or no env -C: the rule is bash_guard.py's.
                ("env -C . git commit -m x", self.repo, False): None,
                ("git commit -m x", self.repo, True): None,
            },
        )


class GhBodies(Direct):
    """``gh``: the expansions in the body of a gh pull request or issue."""

    def test_the_bodies_it_reads(self) -> None:
        def noted(flag: str, program: str = "gh pr create") -> list:
            return [(program, flag, "backticks", "`b`", True)]

        self.returns(
            "expansions",
            {
                'gh pr create --body "a`b`"': noted("--body"),
                'gh pr create -b "a`b`"': noted("-b"),
                'gh pr create -b"a`b`"': noted("-b"),
                'gh pr create --body="a`b`"': noted("--body"),
                'gh -R x/y pr create --body "a`b`"': noted("--body"),
                'gh --repo x/y pr create --body "a`b`"': noted("--body"),
                'gh pr -R x/y create --body "a`b`"': noted("--body"),
                'gh pr --x create --body "a`b`"': noted("--body"),
                'gh issue comment --body "a`b`"': noted("--body", "gh issue comment"),
                'gh pr create x --body "a`b`"': noted("--body"),
                'gh pr create - --body "a`b`"': noted("--body"),
                'gh pr create --body "a`b`" x': noted("--body"),
                'gh pr create --title "x`y`" --body "a`b`"': noted("--body"),
                'gh pr create -t "x`y`" -b "a`b`"': noted("-b"),
                'gh pr create --title=x --body "a`b`"': noted("--body"),
                'gh pr create --title$X --body "a`b`"': noted("--body"),
                'gh pr create --title$"" "x`y`" --body "a`b`"': noted("--body"),
                # A body that is only a substitution, or none.
                'gh pr create -b"`b`"': [],
                'gh pr create --body="`b`"': [],
                'gh pr create --body "`b`"': [],
                "gh pr create --body": [],
                "gh pr create -b": [],
                "gh pr create --body=$X": [],
                "gh pr create --title": [],
                # The repository option takes `pr` as its value, so `create` is the group.
                'gh -R pr create --body "a`b`"': [],
                'gh pr checkout -b "a`b`"': [],
                "gh pr": [],
                "gh": [],
                'gh pr create -- --body "a`b`"': [],
                # A title option takes the body option as its value.
                'gh pr create --title --body "a`b`"': [],
                'gh pr create --body$X "a`b`"': [],
                'gh pr create -b$X "a`b`"': [],
            },
        )


FORCE_TAIL = FORCE.split("\n", 1)[1]
PUSH_F = "'git push -f' is forbidden.\n" + FORCE_TAIL
PLUS = "a '+' refspec on git push forces the update.\n" + FORCE_TAIL
EDITS = "editing git configuration can repoint the hooks or add an alias unseen." + HOOKS
HOOKS_KEY = "changing core.hooksPath repoints the repository hooks." + HOOKS
FORCING_KEY = "a forcing '+' push refspec rewrites the remote on every push.\n" + FORCE_TAIL


def refspec(text: str) -> str:
    return f"the refspec '{text}' is computed at run time and could carry a forcing '+'. Push a literal refspec (e.g. HEAD).\n" + FORCE_TAIL


def push_option(text: str) -> str:
    return f"the push option '{text}' is completed at run time and could become --force.\n" + FORCE_TAIL


def config_unknown(text: str) -> str:
    return f"git config '{text}' is an option this guard does not know, so what it writes cannot be verified." + HOOKS


class Push(Direct):
    """``push``: forcing options and refspecs, git's configuration unread."""

    def test_forcing_options(self) -> None:
        self.returns(
            "refused",
            {
                "git push --force": FORCE,
                "git push -f": PUSH_F,
                "git push -uf": PUSH_F,
                "git push -fu": PUSH_F,
                "git push -u -f": PUSH_F,
                "git push --verbose -f": PUSH_F,
                "git push --mirror": "'git push --mirror' force-updates and deletes remote refs.\n" + FORCE_TAIL,
                "git push --mi": "'git push --mirror' force-updates and deletes remote refs.\n" + FORCE_TAIL,
                "git push --force-with-lease": "'git push --force-with-lease' is forbidden.\n" + FORCE_TAIL,
                "git push --no-verify": NO_VERIFY,
                "git push --no-ver": NO_VERIFY,
                "git push -u origin": None,
                "git push -d origin x": None,
                "git push - origin": None,
                "git push origin main": None,
            },
        )

    def test_options_that_take_a_value(self) -> None:
        self.returns(
            "refused",
            {
                # -o takes the rest of its cluster, or the next word.
                "git push -of x": None,
                "git push -o -f": None,
                "git push -uo -f": None,
                "git push -o": None,
                "git push -o x -f": PUSH_F,
                "git push -uo x -f": PUSH_F,
                "git push -ou -f": PUSH_F,
                "git push --push-option -f": None,
                "git push --push-option x -f": PUSH_F,
                "git push --repo -f": None,
            },
        )

    def test_refspecs(self) -> None:
        self.returns(
            "refused",
            {
                "git push -- -f": None,
                "git push -- +main": PLUS,
                "git push origin +main": PLUS,
                "git push origin a +main": PLUS,
                "git push origin 'a +b'": PLUS,
                "git push origin 'a+b'": None,
                "git push origin $X": refspec("$X"),
                "git push origin *x": refspec("*x"),
                "git push $X=1 origin": refspec("$X=1"),
            },
        )

    def test_options_completed_at_run_time(self) -> None:
        self.returns(
            "refused",
            {
                "git push -$X": push_option("-$X"),
                "git push --$X": push_option("--$X"),
                "git push -o$X": push_option("-o$X"),
                "git push --x=$X": None,
            },
        )


class PushConfig(Direct):
    """``push``: a forcing push refspec in the configuration of the
    repository git will push from."""

    def setUp(self) -> None:
        self.root = outside(self)
        self.repo = self.root / "remotes"
        (self.repo / "sub").mkdir(parents=True)
        git_here(self.repo, "init", "-q", ".")
        git_here(self.repo, "remote", "add", "origin", "https://example.com/o.git")
        git_here(self.repo, "remote", "add", "up", "https://example.com/u.git")
        git_here(self.repo, "config", "remote.up.push", "+refs/heads/main:refs/heads/main")
        git_here(self.repo, "config", "--add", "remote.origin.push", "refs/heads/main:refs/heads/main")
        self.lone = self.root / "lone"
        self.lone.mkdir()
        git_here(self.lone, "init", "-q", ".")

    def judged(self, cases: dict) -> None:
        self.returns("checked", {(text, str(where), *more): value for (text, where, *more), value in cases.items()})

    def test_the_remote_it_pushes_to(self) -> None:
        forced = "remote.up.push is configured with a forcing '+' refspec, so even a plain `git push` rewrites the remote.\n" + FORCE_TAIL
        unread = "the push configuration this push would follow could not be read.\n"
        remedy = (
            "This guard must read the target repository's push config to prove the push is not forced, and a "
            "shell-expanded path cannot be resolved statically.\nRe-run it with a literal path (or from inside the "
            "target repo) so the check can see the right repository."
        )
        self.judged(
            {
                ("git push origin main", self.repo): None,
                ("git push up main", self.repo): forced,
                # No remote named: every remote's configuration counts.
                ("git push", self.repo): forced,
                ("git push x main", self.repo): forced,
                ("git push main up", self.repo): forced,
                ("git push origin", self.lone): None,
                ("git push", self.lone): None,
                ("git -C sub push origin main", self.repo): None,
                ("git -C sub push up main", self.repo): forced,
                ("git --git-dir=.git push up main", self.repo): forced,
                ("git -C ../lone --git-dir=../remotes/.git push up main", self.repo): forced,
                ("git -C $D push origin main", self.repo): "cannot statically resolve the directory '$D'.\n" + remedy,
                ("git --git-dir=$D push origin main", self.repo): "cannot statically resolve the directory '$D'.\n" + remedy,
                ("cd $X && git push origin main", self.repo): "cannot statically resolve the directory this push runs in.\n" + remedy,
                ("cd /nonexistent-x && git push origin main", self.repo): "cannot inspect the target directory '/nonexistent-x'.\n" + remedy,
                ("git -C nonexistent push origin main", self.repo): f"cannot inspect the target directory '{self.repo / 'nonexistent'}'.\n" + remedy,
                ("env -u GIT_DIR git push origin main", self.repo, HOOK): LOST,
                ("git push origin main", self.root): unread + remedy,
            },
        )

    def test_a_push_from_no_directory_or_with_unreadable_configuration(self) -> None:
        remedy = (
            "This guard must read the target repository's push config to prove the push is not forced, and a "
            "shell-expanded path cannot be resolved statically.\nRe-run it with a literal path (or from inside the "
            "target repo) so the check can see the right repository."
        )
        unread = "the push configuration this push would follow could not be read.\n" + remedy
        got = self.run_snippets(
            # The test child runs outside any repository.
            "result = checked('git push origin main', None)",
            # The remotes are listed, but a remote's push configuration is no answer.
            "real = g.git_read\n"
            "g.git_read = lambda args, cwd, git_dir: 'origin\\n' if args == ['remote'] else None\n"
            "try:\n    result = checked('git push origin main', '/')\nfinally:\n    g.git_read = real",
        )
        self.assertEqual(got, [repr(unread), repr(unread)])


class GitConfig(Direct):
    """``config``: writes that repoint the hooks, add an alias or include,
    or force pushes, and every spelling of edit mode."""

    def test_edit_mode(self) -> None:
        self.returns(
            "refused",
            {
                "git config edit": EDITS,
                "git config --edit": EDITS,
                "git config --ed": EDITS,
                "git config --e": EDITS,
                "git config -e": EDITS,
                "git config -ze": EDITS,
                "git config - -e": EDITS,
                # -f takes the rest of its cluster as its file.
                "git config -fe x core.hooksPath y": config_unknown("-fe"),
                "git config x edit": None,
                "git config -- -e": None,
                "git config core.editor x": None,
                "git config --$X": "a git config option completed at run time could be --edit." + HOOKS,
                "git config -$X": "a git config option completed at run time could be --edit." + HOOKS,
            },
        )

    def test_the_hooks_path(self) -> None:
        self.returns(
            "refused",
            {
                "git config core.hooksPath /dev/null": HOOKS_KEY,
                "git config --global core.hooksPath /dev/null": HOOKS_KEY,
                "git config set core.hooksPath x": HOOKS_KEY,
                "git config unset core.hooksPath": HOOKS_KEY,
                "git config -f x core.hooksPath y": HOOKS_KEY,
                "git config --file -x core.hooksPath": HOOKS_KEY,
                "git config --unset core.hooksPath": HOOKS_KEY,
                "git config --local --unset-all core.hooksPath": HOOKS_KEY,
                "git config -- core.hooksPath --list": HOOKS_KEY,
                "git config --global -- core.hooksPath x": HOOKS_KEY,
                # Reads.
                "git config core.hooksPath": None,
                "git config --get core.hooksPath": None,
                "git config --list": None,
                "git config -l": None,
                "git config get core.hooksPath": None,
                "git config list": None,
                "git config -- --list": None,
                "git config --file x core.hooksPath": None,
                "git config --file=x core.hooksPath": None,
                "git config --type=bool core.hooksPath": None,
                "git config --bool core.hooksPath": None,
                "git config --path --global core.hooksPath": None,
                "git config --null --includes core.hooksPath": None,
                "git config --default x core.hooksPath": None,
                "git config --worktree core.hooksPath": None,
                "git config": None,
                "git config --global": None,
                "git config --show-origin": None,
                "git config --file": None,
            },
        )

    def test_options_it_does_not_know(self) -> None:
        self.returns(
            "refused",
            {
                "git config --typ path core.hooksPath /dev/null": config_unknown("--typ"),
                "git config --=x core.hooksPath": config_unknown("--=x"),
            },
        )

    def test_computed_words(self) -> None:
        computed_key = "git config with a computed key cannot be verified." + HOOKS
        lone = "a git config word computed at run time could be --edit." + HOOKS
        self.returns(
            "refused",
            {
                "git config $X": lone,
                "git config --global $X": lone,
                "git config $X x": computed_key,
                "git config $X core.hooksPath": computed_key,
                "git config -- $X": None,
            },
        )

    def test_keys_it_refuses(self) -> None:
        alias = "a git alias can hide --no-verify or --force from this guard." + HOOKS
        include = "an included config file can repoint the hooks unseen." + HOOKS
        self.returns(
            "refused",
            {
                "git config alias.x y": alias,
                "git config ALIAS.x y": alias,
                "git config include.path x": include,
                "git config includeIf.gitdir:x.path y": include,
                "git config includeIf.x y": None,
                "git config x.path y": None,
                "git config user.name x": None,
                "git config remote.origin.push +HEAD": FORCING_KEY,
                "git config remote.origin.push ' +HEAD'": FORCING_KEY,
                "git config remote.origin.push $X": FORCING_KEY,
                "git config --add remote.origin.push +HEAD": FORCING_KEY,
                "git config remote.origin.push HEAD": None,
                "git config remote.origin.push": None,
                "git config set remote.origin.push": None,
                "git config --add remote.origin.push": None,
            },
        )


class PrintfEscapes(Direct):
    """``printf_unescape``: printf's escapes as bash decodes them."""

    def test_hex_unicode_and_octal(self) -> None:
        self.returns(
            "g.printf_unescape",
            {
                "\\x2dn": "-n",
                "\\x41": "A",
                "\\x4": "\x04",
                "\\xff": "\xff",
                "\\u00e9": "\xe9",
                "\\U0010FFFF": "\U0010ffff",
                "\\U0010FFFE": "\U0010fffe",
                "\\U00110000": "�",
                "\\101": "A",
                "\\0101": "A",
                "\\0": "\x00",
                "\\7": "\x07",
                "\\777": "\xff",
            },
        )

    def test_named_and_unknown_escapes(self) -> None:
        self.returns(
            "g.printf_unescape",
            {
                # x, u and U with no digit, and 8, are no escape.
                "\\x": "\\x",
                "\\u": "\\u",
                "\\U": "\\U",
                "\\8": "\\8",
                "\\q": "\\q",
                "\\n": "\n",
                "a\\tb": "a\tb",
            },
        )

    def test_any_character_follows_a_backslash(self) -> None:
        self.returns("g.printf_unescape", {"a\\\nb": "a\\\nb", "\\": "\\"})


class PrintfRendering(Direct):
    """``render_printf``: what `printf WORDS` writes into a pipe."""

    def test_options_before_the_format(self) -> None:
        self.returns(
            "printf",
            {
                ("--",): "",
                ("--", "x%s", "y"): "xy",
                ("--", "x"): "x",
                ("--", "--", "x"): "--",
                ("-v", "x"): "",
                ("-v",): "",
                ("-v", "x", "y"): "",
                ("x", "-v"): "x",
                ("-x", "y"): "-x",
                (): "",
            },
        )

    def test_the_format_is_reused_while_arguments_are_left(self) -> None:
        self.returns(
            "printf",
            {
                ("%s",): "",
                ("x%s",): "x",
                ("x%sy",): "xy",
                ("%s", "a"): "a",
                ("%s", "a", "b"): "ab",
                ("%s,", "a", "b", "c"): "a,b,c,",
                ("%s %s", "a"): "a ",
                ("%s %s", "a", "b", "c"): "a bc ",
                ("%s%s%s", "a"): "a",
                ("%s%s%s", "a", "b", "c", "d"): "abcd",
                ("%s%s%s%s", "a", "b", "c", "d", "e"): "abcde",
                # A format that takes no argument is written once.
                ("x", "a", "b"): "x",
                ("x\\n", "a"): "x\n",
                ("%%", "a"): "%",
                ("%%",): "%",
                ("a%%b",): "a%b",
                ("%%%s", "a", "b"): "%a%b",
                ("%s%%", "a", "b"): "a%b%",
                ("%",): "%",
                ("%s%",): "%",
                ("%s %b %d %i", "a", "b", "1", "2", "c"): "a b 1 2c  0 0",
            },
        )

    def test_integers_and_escapes(self) -> None:
        self.returns(
            "printf",
            {
                ("%d", "5"): "5",
                ("%d",): "0",
                ("%d", ""): "0",
                ("%d", " -3"): "-3",
                ("%d", "\t+7"): "7",
                ("%d", "007"): "7",
                ("%i", "+7"): "7",
                ("%i", "-0"): "0",
                # Anything but a plain integer is refused, in any pass.
                ("%d", "x"): None,
                ("%d", "'x"): None,
                ("%d", "1x"): None,
                ("%d %s", "1", "a", "x"): None,
                ("%s %d", "a", "1", "b", "x"): None,
                # %b decodes its argument, %s writes it as it is.
                ("%b", "\\x41"): "A",
                ("%s", "\\x41"): "\\x41",
                ("\\x41%s", "b"): "Ab",
                ("%b%s", "\\t", "\\t"): "\t\\t",
                ("%5s", "a"): None,
                ("%q", "a"): None,
            },
        )

    def test_a_pipe_into_a_shell_runs_what_printf_writes(self) -> None:
        self.returns(
            "refused",
            {
                "printf '%s ' git push --force | bash": FORCE,
                "printf 'git push %s' --force | bash": FORCE,
                "printf '%s' 'git push -f' x | bash": PUSH_F,
                "printf 'echo %s\\n' a b | bash": None,
                "printf -v x 'git push -f' | bash": None,
                "printf '%5s' 'git push -f' | bash": "a shell reading printf output in a format this guard cannot render cannot be verified",
            },
        )


class GitRead(Direct):
    """``git_read``: the configuration git will act on, or None when it
    could not be read."""

    def setUp(self) -> None:
        self.root = outside(self)
        self.repo = self.root / "aliases"
        (self.repo / "sub").mkdir(parents=True)
        git_here(self.repo, "init", "-q", ".")
        git_here(self.repo, "config", "alias.pub", "push --force")
        git_here(self.repo, "remote", "add", "origin", "https://example.com/o.git")

    def read(self, cases: dict) -> None:
        got = self.run_snippets(
            *(f"result = quietly(lambda: g.git_read(list({args!r}), {cwd!r}, {git_dir!r}))" for args, cwd, git_dir in cases)
        )
        self.assertEqual(dict(zip(cases, got)), {case: repr(value) for case, value in cases.items()})

    def test_a_directory_not_made_yet_is_read_from_its_nearest_ancestor(self) -> None:
        repo = str(self.repo)
        alias = ["config", "--get", "alias.pub"]
        self.read(
            {
                (tuple(alias), repo, None): "push --force\n",
                (("config", "--get", "alias.nope"), repo, None): "",
                (tuple(alias), repo + "/sub", None): "push --force\n",
                (tuple(alias), repo + "/new", None): "push --force\n",
                (tuple(alias), repo + "/new/deeper", None): "push --force\n",
                (tuple(alias), repo + "/new/deeper/still", None): "push --force\n",
                (tuple(alias), "/", repo + "/.git"): "push --force\n",
                (tuple(alias), "/nonexistent-root-x", repo + "/.git"): "push --force\n",
                (("remote",), repo, None): "origin\n",
                # An error status is no answer, but an unset config key is.
                (("config", "--bad-option-x"), repo, None): None,
                (("nope-subcommand-x",), repo, None): None,
            },
        )

    def test_with_no_directory_git_runs_in_the_guards_own(self) -> None:
        # The test child runs outside any repository: the key is unset.
        got = self.run_snippets(
            "result = quietly(lambda: g.git_read(['config', '--get', 'alias.pub'], None, None))",
            "result = quietly(lambda: g.git_read(['config', '--get', 'alias.pub'], '', None))",
        )
        self.assertEqual(got, ["''", "''"])

    def test_what_each_status_answers(self) -> None:
        self.returns(
            "stubbed",
            {
                (("config",), 0): "out",
                (("config",), 1): "",
                (("config",), 2): None,
                (("config",), 128): None,
                (("config",), -9): None,
                (("remote",), 0): "out",
                (("remote",), 1): None,
                (("branch",), 1): None,
                (("remote",), -1): None,
            },
        )

    def test_a_git_that_cannot_start_or_finish_is_no_answer(self) -> None:
        got = self.run_snippets(
            "result = stubbed(['config'], raises=OSError('x'))",
            "result = stubbed(['config'], raises=g.subprocess.TimeoutExpired('git', 10))",
            "result = stubbed(['config'], raises=g.subprocess.CalledProcessError(1, 'git'))",
            "result = stubbed(['config'], raises=ValueError('x'))",
        )
        self.assertEqual(got, ["None", "None", "None", "raised ValueError: x"])

    def test_the_hook_input_stays_out_of_gits_environment(self) -> None:
        self.returns("stubbed", {(("config", "x"), 0, None, True): [(["git", "config", "x"], None, False, True, 10)]})


class EntryPoints(Direct):
    """``check``, ``analyse`` and ``analysed``: git's configuration is read
    unless asked not to, and their options are named."""

    def setUp(self) -> None:
        self.repo = outside(self) / "aliases"
        self.repo.mkdir()
        git_here(self.repo, "init", "-q", ".")
        git_here(self.repo, "config", "alias.pub", "push --force")

    def test_git_configuration_is_read_by_default(self) -> None:
        repo = str(self.repo)
        got = self.run_snippets(
            f"result = quietly(lambda: g.check('git pub', {repo!r}))",
            f"result = quietly(lambda: g.analyse('git pub', {repo!r})[0])",
            f"result = quietly(lambda: g.analysed('git pub', {repo!r})[0])",
            f"result = quietly(lambda: g.check('git pub', {repo!r}, read_config=False))",
        )
        self.assertEqual(got, [repr(FORCE)] * 3 + ["None"])

    def test_options_are_named(self) -> None:
        self.returns(
            "g.check",
            {("x", "/w", False): "raised TypeError: check() takes 2 positional arguments but 3 were given"},
        )
        self.returns(
            "g.analyse",
            {("x", "/w", False): "raised TypeError: analyse() takes 2 positional arguments but 3 were given"},
        )
        self.returns(
            "g.analysed",
            {("x", "/w", False): "raised TypeError: analysed() takes 2 positional arguments but 3 were given"},
        )

    def test_a_detection_error_is_raised_unless_tolerated(self) -> None:
        self.returns(
            "untolerated",
            {
                'git commit -m "a`b`"': "raised LookupError: broken",
                'git commit -m "ab"': (None, []),
            },
        )
        got = self.run_snippets("result = untolerated('git commit -m \"a`b`\"', tolerate_detection=True)")
        self.assertEqual(got, [repr((None, ["LookupError"]))])


class HookInput(Direct):
    """``read_hook_input``: the command and its directory, and a refusal for
    anything malformed."""

    def test_malformed_input_is_refused(self) -> None:
        def refused(why: str) -> tuple:
            return (2, f"BLOCKED: malformed hook input ({why}).\n")

        unparsed = (2, "BLOCKED: malformed hook input (not JSON); refusing to run the command unchecked.\n")

        self.returns(
            "hooked",
            {
                "x": unparsed,
                "[" * 100000: unparsed,
                "[]": refused("expected a JSON object"),
                '{"tool_input": 1}': refused("tool_input is not an object"),
                '{"tool_input": {"command": 1}}': refused("command is not a string"),
            },
        )

    def test_the_command_and_its_directory(self) -> None:
        got = self.run_snippets(
            """result = hooked('{"tool_input": {"command": "ls"}, "cwd": "/a"}')""",
            """import os; result = hooked('{"tool_input": {"command": "ls"}, "cwd": "a"}') == ("ls", os.getcwd())""",
            """import os; result = hooked('{"tool_input": {"command": "ls"}, "cwd": 1}') == ("ls", os.getcwd())""",
            """import os; result = hooked('{"tool_input": {}}') == ("", os.getcwd())""",
        )
        self.assertEqual(got, [repr(("ls", "/a")), "True", "True", "True"])


class HookMain(Direct):
    """``hook_main``: a refusal blocks; the shell-expansion rule warns or
    refuses as its mode says."""

    def outcome(self, *calls: str) -> list:
        # Each call's exit code, the start of its stdout and stderr, and the
        # rule and mode of each fire.
        return self.run_snippets(
            *(f"r = {call}; result = (r[0], r[1][:55], r[2][:41], [fire[:2] for fire in r[3]])" for call in calls)
        )

    def test_the_verdicts(self) -> None:
        warned = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", '
        rule = "commit-message-shell-expansion"
        got = self.outcome(
            "hooking('ls')",
            "hooking('')",
            "hooking('git push --force')",
            "hooking('git commit -m \"a`b`\"')",
            "hooking('git commit -m \"a`b`\"', 'warn')",
            "hooking('git commit -m \"a`b`\"', 'refuse')",
            "hooking('git commit -m \"a`b`\"', 'other')",
            "hooking('git commit -m \"ab\"', 'refuse')",
        )
        self.assertEqual(
            got,
            [
                repr((0, "", "", [])),
                repr((0, "", "", [])),
                repr((2, "", "BLOCKED: 'git push --force' is forbidden.", [])),
                repr((0, warned, "", [(rule, "warn")])),
                repr((0, warned, "", [(rule, "warn")])),
                repr((2, "", "BLOCKED: the shell expands the backticks ", [(rule, "refuse")])),
                repr((0, warned, "", [(rule, "other")])),
                repr((0, "", "", [])),
            ],
        )

    def test_a_broken_detection_allows_while_the_rule_warns(self) -> None:
        failed = (
            "the shell-expansion check failed (LookupError), so it did not judge this command; the call was allowed."
        )
        rule = "commit-message-shell-expansion"
        command = 'git commit -m "a`b`"'
        got = self.run_snippets(
            f"result = hooking({command!r}, 'warn', 'shell_expansion_message')",
            f"result = hooking({command!r}, 'warn', 'Expansion')",
            f"result = hooking({command!r}, 'warn', 'Expansion', heard=False)",
            f"result = hooking({command!r}, 'refuse', 'shell_expansion_message')",
            f"result = hooking({command!r}, 'refuse', 'Expansion')",
        )
        self.assertEqual(
            got,
            [
                repr((0, "", "", [(rule, "warn", failed)])),
                repr((0, "", "", [(rule, "warn", failed)])),
                repr((0, "", "", [])),
                "raised LookupError: broken",
                "raised LookupError: broken",
            ],
        )

    def test_a_reason_names_its_way_out(self) -> None:
        plain = (
            ". Run the git command as a plain command of its own, with literal words: no eval, `bash -c`, pipe into a "
            "shell or wrapper option around it, and nothing computed at run time."
        )
        self.returns("g.with_way_out", {"x.": "x" + plain, "x": "x" + plain, "x." + HOOKS: "x." + HOOKS})

    def test_the_warning(self) -> None:
        def answer(when: str) -> str:
            return json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "additionalContext": f"kavach warning ({when}): m This call still runs while the rule is on trial: "
                        "check the text it wrote and correct it.",
                    }
                }
            )

        self.returns(
            "g.warning",
            {("m", ""): answer("refuses after its trial"), ("m", "2026-12-01"): answer("refuses from 2026-12-01")},
        )
