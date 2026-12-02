"""Git hook-bypass and history-rewrite analysis for the command guard.

``command_guard.py`` runs two checks and the command runs only when both allow
it: ``bash_guard.py`` first (the protected-variable refusal, the paired-change
index model and its own hook-bypass and force-push rules), then ``hook_main``
here. The paired-change rule is ``bash_guard.py``'s, except for a commit moved
by ``env -C``, which that module's model does not follow
(``env_chdir_paired``). The guard is run against a shared adversarial corpus
(``corpus/``), whose every row is executed against real bash and git; this
module exists because the text-matching guards were bypassable in the same
ways:

* ``git -c core.hooksPath=/dev/null commit`` (the catalogue example),
  ``--config-env``, ``GIT_CONFIG_*`` in the environment, a persisted
  ``git config core.hooksPath`` and ``-c alias.x='commit --no-verify'``;
* ``'--no-verify'`` in quotes (the old guard deleted quoted text before
  looking), ``$'--no-verify'``, ``--no-veri`` (git accepts an unambiguous
  abbreviation);
* the command inside ``bash -c``, ``eval``, ``$(...)``, backticks, a heredoc
  or a pipe into a shell.

What it does NOT claim, stated so nobody reads more into a green corpus:

* Commands that never run hooks by design (``commit-tree``, ``cherry-pick``,
  ``rebase``) and edits to the tracked hook files themselves are out of
  scope: pre-push and CI still run on everything a push carries.
* A script FILE executed by name (``bash scripts/x.sh``) is committed code
  that pre-commit and review see; only programs written inline are analysed.
* Code inside a non-shell interpreter (``python3 -c``) is scanned for the
  telltale words only; the worktree guard (``worktree_guard.py``) refuses
  inline interpreter programs outright.

Exit contract (``hook_main``): SystemExit(2) = block with a reason on stderr,
SystemExit(0) = allow. Malformed hook input is a refusal, never a pass.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

MAX_DEPTH = 6

HOOK_REMEDY = (
    "Hooks auto-validate every commit and push; fix what they report instead "
    "of bypassing them."
)
FORCE_REMEDY = (
    "Never rewrite a pushed branch. To refresh it against main, merge instead:\n"
    "  git fetch origin main && git merge origin/main\n"
    "then resolve any conflicts, commit, and `git push` normally.\n"
    "If a history rewrite is genuinely unavoidable, stop and ask the user to run it."
)
AMBIGUOUS_REMEDY = (
    "This guard must read the target repository's push config to prove the push "
    "is not forced, and a shell-expanded path cannot be resolved statically.\n"
    "Re-run it with a literal path (or from inside the target repo) so the check "
    "can see the right repository."
)
PAIRED_REMEDY = (
    "Stage the required change with it, running git from inside that repository. "
    "If this change truly needs none, ask the user before committing it alone."
)


class Blocked(Exception):
    """Raised with the reason a command is refused."""


class DetectionError(Exception):
    """The shell-expansion detection failed while lexing a message word;
    its text is the type of the error the lexer met."""


# ---------------------------------------------------------------------------
# Lexing: the subset of bash that decides which words a command receives.
# ---------------------------------------------------------------------------


@dataclass
class Word:
    """One shell word after quote removal.

    ``dynamic`` means the shell would compute part of it at run time
    (a parameter, a substitution, an unquoted glob or brace expansion), so its
    final value is unknowable here. ``bodies`` are the programs of the command
    substitutions inside it, which run no matter where the word lands.
    """

    text: str = ""
    dynamic: bool = False
    quoted: bool = False
    bodies: list[str] = field(default_factory=list)
    started: bool = False
    # Offset in ``text`` of the first quoted or escaped character: bash treats
    # ``NAME=value`` as an assignment only when nothing before ``=`` is quoted.
    first_quoted: int | None = None
    # Offset of the first character computed at run time.
    first_dynamic: int | None = None
    glob: bool = False
    glob_leading: bool = False
    # An unquoted `{a,b}` / `{1..3}`: bash turns the word into several.
    braces: bool = False
    # What the shell replaces in this word that a message's author likely
    # meant as text (Analyzer.shell_expansion): (kind, the fragment as typed).
    # Kinds: "backticks", "substitution" (`$(...)`), "history" (`!word`).
    hazards: list[tuple[str, str]] = field(default_factory=list)

    def could_be_flag(self) -> bool:
        """Might the shell turn this word into something starting with '-'/'+'?"""

        return self.dynamic or self.glob_leading or (self.glob and self.text[:1] in "-+")

    def is_assignment(self) -> str | None:
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\+?=.*", self.text, re.S)
        if match is None:
            return None
        if self.first_quoted is not None and self.first_quoted <= self.text.index("="):
            return None
        return match.group(1)


@dataclass
class Command:
    """A simple command: its words, the programs it feeds a shell, its scope."""

    words: list[Word] = field(default_factory=list)
    redirect_targets: list[Word] = field(default_factory=list)
    # `< file` and `<& fd`: read, never written.
    input_targets: list[Word] = field(default_factory=list)
    heredocs: list[str] = field(default_factory=list)
    # $(…) and `…` bodies inside heredocs whose delimiter is unquoted.
    expanded_bodies: list[str] = field(default_factory=list)
    herestrings: list[Word] = field(default_factory=list)
    piped_from: Command | None = None
    # Parenthesised subshell depth, so `( cd x && ... ); git push` scopes cd.
    depth: int = 0
    # The operator that ended the command before this one ('' for the first):
    # `&&` means this one runs only if that one succeeded.
    follows: str = ""


ANSI_SIMPLE = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def decode_ansi_c(text: str, start: int) -> tuple[str, int]:
    """Decode a ``$'...'`` body starting after the quote; return (value, end)."""

    out: list[str] = []
    index = start
    while index < len(text):
        char = text[index]
        if char == "'":
            # Bash ends the expansion at its first NUL: $'--force\000x' is --force.
            value = "".join(out)
            # The end is just past the quote, matched so no mutant moves it back.
            return value.partition("\0")[0], re.compile("'").match(text, index).end()
        # Anything but a backslash with a character after it is itself.
        if not text.startswith("\\", index, len(text) - 1):
            out.append(char)
            index += len(char)
            continue
        code = text[index + 1]
        index += 2
        if code in ANSI_SIMPLE:
            out.append(ANSI_SIMPLE[code])
        elif code in "01234567":
            # The code and up to two more octal digits; bash keeps 8 bits: \455 is "-".
            digits = re.compile("[0-7]{1,3}").match(text, index - 1).group()
            index += len(digits) - 1
            out.append(chr(int(digits, 8) & 0xFF))
        elif code in "xuU":
            # Up to `limit` hex digits; with none, the escape stays as typed.
            limit = {"x": 2, "u": 4, "U": 8}[code]
            digits = re.compile("[0-9a-fA-F]*").match(text, index, index + limit).group()
            index += len(digits)
            # bash takes `\U00110000`, past what a character can hold.
            point = int(digits, 16) if digits else None
            out.append("\\" + code if point is None else chr(point) if point <= 0x10FFFF else "�")
        elif code == "c" and text[index:]:
            out.append(chr(ord(text[index]) & 0x1F))
            index += 1
        else:
            out.append("\\" + code)
    raise Blocked("unterminated $'...' quoting")


HEREDOC_OPEN = re.compile(r"<<(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z0-9_.-]+))")


def skip_heredoc_bodies(text: str, index: int, pending: list[tuple[str, bool]]) -> int:
    """From just after a newline, skip the bodies of ``pending`` heredocs."""

    cursor = index
    for delimiter, strip in pending:
        while cursor < len(text):
            end = text.find("\n", cursor)
            end = len(text) if end < 0 else end
            line = text[cursor:end]
            cursor = end + 1
            if (line.lstrip("\t") if strip else line) == delimiter:
                break
    pending.clear()
    return min(cursor, len(text))


def substitutions_in(text: str) -> list[str]:
    """The ``$(…)`` and backquote bodies an expanding heredoc runs.

    Only a backslash escapes here: quotes in a heredoc body are literal text,
    so ``'$(x)'`` still runs ``x``. ``$((…))`` is arithmetic, not a command.
    """

    bodies: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if text.startswith("$((", index):
            index += len("$((")
            continue
        if text.startswith("$(", index):
            end = matching_close(text, index + 2, "(", ")")
            bodies.append(text[index + 2 : end - 1])
            index = end
            continue
        if char == "`":
            found = re.compile(r"`([^`]*)`").match(text, index)
            if found is None:
                raise Blocked("unterminated backquote in a heredoc")
            bodies.append(found.group(1))
            index = found.end()
            continue
        # A step no mutant can make zero, which would loop forever.
        index += len(char)
    return bodies


def matching_close(text: str, start: int, opener: str, closer: str) -> int:
    """Index just past the ``closer`` that balances an ``opener`` before ``start``.

    Quotes and nested substitutions inside are respected, so
    ``$(echo ")")`` closes at the second parenthesis.
    """

    depth = 1
    index = start
    quote = ""
    heredocs: list[tuple[str, bool]] = []
    while index < len(text):
        char = text[index]
        if char == "\n" and not quote and heredocs:
            index = skip_heredoc_bodies(text, index + 1, heredocs)
            continue
        if quote.startswith("'"):
            if char == "'":
                quote = ""
        elif char == "\\":
            index += 2
            continue
        elif quote.startswith('"'):
            if char == '"':
                quote = ""
            elif char == "$" and text[index + 1 : index + 2] == "(":
                index = matching_close(text, index + 2, "(", ")")
                continue
        elif char in "'\"":
            quote = char
        elif text.startswith("<<", index) and not text.startswith("<<<", index):
            # A heredoc body is data: an apostrophe in `$(cat <<'EOF' ... EOF)`
            # must not open a quote that swallows the closing parenthesis.
            match = HEREDOC_OPEN.match(text, index)
            if match is None:
                index += len("<<")
                continue
            delimiter = next(group for group in match.groups()[1:] if group is not None)
            heredocs.append((delimiter, bool(match.group(1))))
            index = match.end()
            continue
        elif char == "`":
            found = re.compile(r"`[^`]*`").match(text, index)
            if found is None:
                raise Blocked("unterminated backquote")
            index = found.end()
            continue
        elif char in opener:
            depth += 1
        elif char in closer:
            depth -= 1
        # Past the character with no arithmetic a mutant could turn back,
        # which would send the lexer round the same text forever.
        index += len(char)
        if not depth:
            return index
    raise Blocked(f"unbalanced '{opener}'")


OPERATORS = ("&&", "||", "|&", ";;", ";&", "|", "&", ";", "(", ")", "\n")
REDIRECTS = ("&>>", "<<<", "<<-", ">>", "<<", "<>", ">&", "<&", ">|", "&>", "<", ">")
NAME_CHAR = re.compile(r"[A-Za-z0-9_]")


class Lexer:
    """Turn a script into Commands, following bash closely where it matters."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.index = 0
        self.commands: list[Command] = []
        self.current = Command()
        self.word = Word()
        self.depth = 0
        # (delimiter, strip tabs, command, body expands: delimiter unquoted)
        self.pending_heredocs: list[tuple[str, bool, Command, bool]] = []
        self.expect: str | None = None  # "redirect" | "heredoc" | "herestring"
        # Set with `expect = "heredoc"`, and read only then.
        self.heredoc_strip: bool

    # -- word assembly -----------------------------------------------------

    def add(self, text: str, dynamic: bool = False, quoted: bool = False) -> None:
        if (quoted or dynamic) and self.word.first_quoted is None:
            self.word.first_quoted = len(self.word.text)
        if dynamic and self.word.first_dynamic is None:
            self.word.first_dynamic = len(self.word.text)
        self.word.text += text
        self.word.dynamic = self.word.dynamic or dynamic
        self.word.quoted = self.word.quoted or quoted
        self.word.started = True

    def finish_word(self) -> None:
        if not self.word.started:
            return
        word = self.word
        self.word = Word()
        if self.expect == "redirect":
            self.current.redirect_targets.append(word)
        elif self.expect == "input":
            self.current.input_targets.append(word)
        elif self.expect == "herestring":
            self.current.herestrings.append(word)
        elif self.expect == "heredoc":
            self.pending_heredocs.append((word.text, self.heredoc_strip, self.current, not word.quoted))
        else:
            self.current.words.append(word)
        self.expect = None

    def finish_command(self, operator: str) -> None:
        self.finish_word()
        if (
            self.current.words
            or self.current.redirect_targets
            or self.current.input_targets
            or self.current.herestrings
        ):
            self.commands.append(self.current)
            previous: Command | None = self.current
        else:
            previous = None
        # A newline (the only blank operator) after `&&`, `||` or `|`
        # continues the list (`a &&\n b`).
        follows = operator
        # The pipe's source rolls across the newline with it: in
        # `printf 'git push -f' |\n bash` bash still reads printf's program.
        piped_from: Command | None = None
        if previous is None and operator.isspace() and self.current.follows in ("&&", "||", "|", "|&"):
            follows = self.current.follows
            piped_from = self.current.piped_from
        self.current = Command(depth=self.depth, follows=follows, piped_from=piped_from)
        if operator in ("|", "|&") and previous is not None:
            self.current.piped_from = previous

    # -- expansions ----------------------------------------------------------

    def hazard(self, find: Callable[[], tuple[str, str] | None]) -> None:
        """Note what ``find`` finds the shell would change in this word. The
        finding is the shell-expansion rule's alone, so an error in it never
        stops the lexing the other checks need: it is noted as an ("error",
        <type>) hazard, which the rule turns into its own failure if the word
        is a message (Analyzer.message_value)."""

        try:
            found = find()
        except Exception as error:
            found = ("error", type(error).__name__)
        if found is not None:
            self.word.hazards.append(found)

    def history(self, index: int) -> None:
        """Note a `!` at ``index`` that an interactive shell's history
        expansion would replace: one followed by a word, not by a blank, `=`,
        `(`, a closing quote or the end (`fix!`, `a != b` stay text)."""

        def find() -> tuple[str, str] | None:
            following = self.text[index + 1 : index + 2]
            if not following or following in " \t\n=(\"":
                return None
            fragment = re.match(r"![^\s\"';&|()<>]*", self.text[index:])
            return ("history", fragment.group(0) if fragment else "!")

        self.hazard(find)

    def dollar(self, in_double: bool) -> None:
        text, index = self.text, self.index
        following = text[index + 1 : index + 2]
        if following == "(":
            # `$((...))` arithmetic closes the same way; its body, analysed as
            # a program, is a harmless subshell unless it nests a `$(...)`.
            end = matching_close(text, index + 2, "(", ")")
            body = text[index + 2 : end - 1]
            # Arithmetic gives a number, never lost text; a heredoc read by
            # `cat` is how a message is meant to be substituted.
            self.hazard(
                lambda: None
                if body.startswith("(") or heredoc_message(body)
                else ("substitution", text[index:end])
            )
            self.word.bodies.append(body)
            self.add(text[index:end], dynamic=True)
            self.index = end
            return
        if following == "{":
            end = matching_close(text, index + 2, "{", "}")
            inner = text[index + 2 : end - 1]
            self.word.bodies.extend(substitution_bodies(inner))
            self.add(text[index:end], dynamic=True)
            self.index = end
            return
        if not in_double and following == "'":
            value, end = decode_ansi_c(text, index + 2)
            self.add(value, quoted=True)
            self.index = end
            return
        if not in_double and following == '"':
            # $"..." is looked up in the TEXTDOMAIN message catalog, which can
            # map it to any text (a `+main` refspec included): dynamic. The
            # string itself still lexes as double-quoted for its bodies.
            self.add("", dynamic=True)
            self.index += len("$")
            return
        if following and (NAME_CHAR.match(following) or following in "@*#?$!-"):
            # A name runs over its name characters; a digit or a special
            # parameter is one character.
            end = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[\s\S])").match(text, index).end()
            self.add(text[index:end], dynamic=True)
            self.index = end
            return
        self.add("$")
        self.index += len("$")

    def backquote(self) -> None:
        # Up to the first backquote after this one with no backslash before it.
        found = re.compile(r"`(.*?)(?<!\\)`", re.S).match(self.text, self.index)
        if found is None:
            raise Blocked("unterminated backquote")
        close = found.end()
        body = found.group(1).replace("\\`", "`")
        fragment = found.group()
        self.hazard(lambda: ("backticks", fragment))
        self.word.bodies.append(body)
        self.add(fragment, dynamic=True)
        self.index = close

    # -- heredocs ------------------------------------------------------------

    def read_heredocs(self) -> None:
        """At a newline, consume the bodies of the heredocs opened on the line."""

        for delimiter, strip, command, expands in self.pending_heredocs:
            lines: list[str] = []
            # Each line up to the end marker's, or to the text's end.
            for line in self.text[self.index :].split("\n"):
                self.index += len(line) + 1
                check = line.lstrip("\t") if strip else line
                if check == delimiter:
                    break
                lines.append(check)
            body = "\n".join(lines)
            command.heredocs.append(body)
            if expands:
                # An unquoted delimiter expands the body before the recipient
                # runs: `cat <<EOF` with `$(git commit -n)` inside commits.
                command.expanded_bodies.extend(substitutions_in(body))
        self.pending_heredocs = []

    # -- main loop -------------------------------------------------------------

    def run(self) -> list[Command]:
        text = self.text
        # One character is stepped over by len(char), and a quote's end is
        # matched: no mutant can turn a step into zero and loop forever.
        while self.index < len(text):
            char = text[self.index]
            if char == "\\":
                following = text[self.index + 1 : self.index + 2]
                if following == "\n":
                    self.index += 2
                    continue
                if not following:
                    raise Blocked("trailing backslash")
                self.add(following, quoted=True)
                self.index += 2
                continue
            if char == "'":
                found = re.compile(r"'([^']*)'").match(text, self.index)
                if found is None:
                    raise Blocked("unterminated single quote")
                self.add(found.group(1), quoted=True)
                self.index = found.end()
                continue
            if char == '"':
                self.double_quoted()
                continue
            if char == "$":
                self.dollar(in_double=False)
                continue
            if char == "`":
                self.backquote()
                continue
            if char == "#" and not self.word.started:
                # A comment runs to its newline, or to the end.
                self.index = re.compile(r"[^\n]*").match(text, self.index).end()
                continue
            if char in " \t":
                self.finish_word()
                self.index += len(char)
                continue
            if char in "<>" and text[self.index + 1 : self.index + 2] == "(":
                end = matching_close(text, self.index + 2, "(", ")")
                self.word.bodies.append(text[self.index + 2 : end - 1])
                self.add(text[self.index : end], dynamic=True)
                self.index = end
                continue
            redirect = next((r for r in REDIRECTS if text.startswith(r, self.index)), None)
            if redirect:
                # A digit-only word just before a redirect is its fd, not an argument.
                if self.word.started and self.word.text.isdigit() and not self.word.quoted:
                    self.word = Word()
                self.finish_word()
                self.index += len(redirect)
                if redirect in ("<<", "<<-"):
                    self.expect = "heredoc"
                    self.heredoc_strip = redirect.endswith("-")
                elif redirect == "<<<":
                    self.expect = "herestring"
                elif redirect in ("<", "<&"):
                    self.expect = "input"
                else:
                    self.expect = "redirect"
                continue
            operator = next((o for o in OPERATORS if text.startswith(o, self.index)), None)
            if operator:
                self.finish_command(operator)
                self.index += len(operator)
                if operator == "(":
                    self.depth += 1
                    self.current.depth = self.depth
                elif operator == ")":
                    self.depth = max(0, self.depth - 1)
                    self.current.depth = self.depth
                if operator.isspace() and self.pending_heredocs:
                    self.read_heredocs()
                continue
            if char in "*?[" or (char == "{" and self.brace_expands()):
                # Pathname or brace expansion: the LITERAL prefix survives, so
                # only a word that starts with one could turn into a flag.
                if not self.word.started:
                    self.word.glob_leading = True
                self.word.glob = True
                if char not in "*?[":  # so `{`
                    self.word.braces = True
                self.add(char)
                self.index += len(char)
                continue
            if char == "!":
                self.history(self.index)
            self.add(char)
            self.index += len(char)
        self.finish_command(";")
        if self.pending_heredocs:
            # A heredoc with no body line yet: treat what follows as empty.
            for _delimiter, _strip, command, _expands in self.pending_heredocs:
                command.heredocs.append("")
        return self.commands

    def brace_expands(self) -> bool:
        # Up to the first `}`; the `{` it keeps is neither a comma, a dot nor a blank.
        inner, close, _ = self.text[self.index :].partition("}")
        if not close:
            return False
        # A list `{a,b}` or a sequence expression `{1..3}`; not a path.
        listed = "," in inner or re.search(r"\.\.", inner) is not None
        return listed and not re.search(r"[\s;&|]", inner)

    def double_quoted(self) -> None:
        text = self.text
        self.index += 1
        self.word.quoted = True
        self.word.started = True
        while self.index in range(len(text)):
            char = text[self.index]
            if char == '"':
                self.index += 1
                return
            if char == "\\" and text[self.index + 1 : self.index + 2] in ('$', '`', '"', "\\", "\n"):
                if text[self.index + 1] in "$`\"\\":  # not the newline
                    self.add(text[self.index + 1], quoted=True)
                self.index += 2
                continue
            if char == "\\" and text[self.index + 1 : self.index + 2] == "!":
                # `\!` stops history expansion; bash keeps the backslash.
                self.add("\\!", quoted=True)
                self.index += 2
                continue
            if char == "$":
                self.dollar(in_double=True)
                continue
            if char == "`":
                self.backquote()
                continue
            if char == "!":
                self.history(self.index)
            self.add(char, quoted=True)
            self.index += len(char)
        raise Blocked("unterminated double quote")


def substitution_bodies(text: str) -> list[str]:
    """Programs of the ``$(...)`` and backquotes inside ``${...}`` text."""

    try:
        lexer = Lexer(f"_ {text}")
        commands = lexer.run()
    except Blocked:
        return [text]
    return [body for command in commands for word in command.words for body in word.bodies]


def parse(script: str) -> list[Command]:
    return Lexer(script).run()


def heredoc_message(body: str) -> bool:
    """Whether a `$(...)` body is the heredoc idiom for a message,
    `cat <<'EOF' ... EOF`: one plain `cat` reading one heredoc whose body
    runs nothing. Its text arrives whole; that is what the idiom is for. With
    an unquoted delimiter a `$(...)` or backtick in the body still runs, so
    that body is no exemption."""

    try:
        commands = parse(body)
    except Blocked:
        return False
    if len(commands) != 1:
        return False
    (command,) = commands
    return (
        [(word.text, word.dynamic, word.quoted) for word in command.words] == [("cat", False, False)]
        and len(command.heredocs) == 1
        and not command.expanded_bodies
        and not command.redirect_targets
        and not command.input_targets
        and not command.herestrings
    )


# ---------------------------------------------------------------------------
# Analysis.
# ---------------------------------------------------------------------------

SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish"}
# Script operands that name the shell's own stdin.
STDIN_SCRIPTS = {"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
# `source -` reads a file named "-": only a shell takes a lone - as stdin.
SOURCED_STDIN = {"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
INLINE_INTERPRETERS = {
    "python", "python2", "python3", "node", "nodejs", "bun", "deno", "perl",
    "ruby", "php", "lua", "osascript", "pwsh", "tsx", "ts-node",
}
WRAPPERS = {
    "command", "builtin", "exec", "nohup", "time", "nice", "sudo", "doas",
    "env", "timeout", "stdbuf", "caffeinate", "noglob", "then", "do", "else",
    "elif", "if", "while", "until", "!", "{", "}",
}
CONTROL_WORDS = {"fi", "done", "esac", "in"}
# Reserved words take no options: `if -x` runs a command named -x.
KEYWORD_WRAPPERS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}"}
# Each wrapper's (flags, value-taking options), so the command it runs is
# found past its options' values (`caffeinate -t 60 git …`).
WRAPPER_OPTIONS: dict[str, tuple[set[str], set[str]]] = {
    "command": ({"-p", "-v", "-V"}, set()),
    "exec": ({"-c", "-l"}, {"-a"}),
    "time": (
        {"-p", "-l", "-h", "-a", "-v", "-q", "--portability", "--verbose", "--quiet", "--append"},
        {"-o", "-f", "--output", "--format"},
    ),
    "nice": (set(), {"-n", "--adjustment"}),
    "sudo": (
        {
            "-A", "-b", "-B", "-E", "-e", "-H", "-i", "-K", "-k", "-l", "-N", "-n", "-P", "-S", "-s", "-V", "-v",
            "--askpass", "--background", "--bell", "--preserve-env", "--edit", "--set-home", "--login",
            "--remove-timestamp", "--reset-timestamp", "--list", "--no-update", "--non-interactive",
            "--preserve-groups", "--stdin", "--shell", "--version", "--validate",
        },
        {
            "-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-T", "--user", "--group",
            "--close-from", "--host", "--prompt", "--other-user", "--role", "--type", "--chdir",
            "--chroot", "--command-timeout",
        },
    ),
    "doas": ({"-n", "-s", "-L"}, {"-u", "-C"}),
    "env": (
        {"-i", "-0", "-v", "--ignore-environment", "--null", "--debug"},
        {"-u", "-C", "-S", "-P", "-L", "-U", "--unset", "--chdir", "--split-string"},
    ),
    "timeout": (
        {"-f", "-p", "-v", "--foreground", "--preserve-status", "--verbose"},
        {"-k", "-s", "--kill-after", "--signal"},
    ),
    "stdbuf": (set(), {"-i", "-o", "-e", "--input", "--output", "--error"}),
    "caffeinate": ({"-d", "-i", "-m", "-s", "-u"}, {"-t", "-w"}),
}
# Words a git flag scan never needs to see: they only appear as the program
# of opaque interpreters, where a textual scan is all that is possible.
RISKY_TEXT = re.compile(
    r"no-verify|hookspath|core\.hooks|--force|--mirror|git_config|alias\.|\+refs/|remote\.[^\s=]*\.push",
    re.IGNORECASE,
)
# `git` as a word of its own (a program name or path), not `.git` or `digit`.
GIT_WORD = re.compile(r"(?<![\w.-])git(?![\w.-])")
GIT_ENV_INJECTION = re.compile(
    r"^(GIT_CONFIG(_[A-Z0-9_]*)?|GIT_EXEC_PATH|GIT_DIR|GIT_COMMON_DIR|GIT_WORK_TREE)$"
)
# Any case: macOS's default filesystem reads `.GIT/Config` as `.git/config`.
GIT_CONFIG_FILE = re.compile(
    r"(^|/)(\.git/(config|config\.worktree|hooks(/|$))|config\.worktree$)", re.IGNORECASE
)


# The writers that take a target directory (GNU coreutils' cp, ln and install):
# each one's short options that take a value, and its long options that take
# one, each by the shortest prefix GNU reads as that option.
TARGET_DIRECTORY_WRITERS = {
    "cp": ("St", {"--no-preserve": "--no-p", "--sparse": "--sp", "--suffix": "--su", "--target-directory": "--t"}),
    "ln": ("St", {"--suffix": "--su", "--target-directory": "--t"}),
    "install": (
        "Sgmot",
        {
            "--group": "--g",
            "--mode": "--m",
            "--owner": "--o",
            "--strip-program": "--strip-",
            "--suffix": "--su",
            "--target-directory": "--t",
        },
    ),
}

# The short options that take a value in BSD's (macOS's) install, from its
# install(1). BSD's cp and ln have none.
BSD_VALUED_OPTIONS = {"install": "BDfghlMmoT"}


def writes_git_config(path: str) -> bool:
    """Whether a literal write target names git's config or hooks, as written or
    with `.`, `..` and doubled slashes resolved (`.git/./config`, `.git//config`,
    `.git/hooks/../config`). Both forms count, so normalising never drops one."""
    return any(GIT_CONFIG_FILE.search(form) for form in (path, posixpath.normpath(path)))
GIT_GLOBAL_VALUE_OPTS = {
    "-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace",
    "--exec-path", "--super-prefix", "--attr-source", "--list-cmds",
}
REMOTE_PUSH_KEY = re.compile(r"(?i)^remote\..+\.push$")
UNRESOLVABLE = re.compile(r"[$`*?\[]|^~")
KNOWN_SUBCOMMANDS = {
    "add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch",
    "bundle", "cat-file", "check-attr", "check-ignore", "check-ref-format",
    "checkout", "cherry", "cherry-pick", "clean", "clone", "commit",
    "commit-graph", "commit-tree", "config", "count-objects", "describe",
    "diff", "diff-files", "diff-index", "diff-tree", "difftool", "fetch",
    "for-each-ref", "format-patch", "fsck", "gc", "grep", "hash-object", "help",
    "init", "log", "ls-files", "ls-remote", "ls-tree", "maintenance", "merge",
    "merge-base", "merge-file", "merge-tree", "mergetool", "mv", "name-rev",
    "notes", "pack-refs", "prune", "pull", "push", "range-diff", "read-tree",
    "rebase", "reflog", "remote", "repack", "replace", "reset", "restore",
    "rev-list", "rev-parse", "revert", "rm", "shortlog", "show", "show-branch",
    "show-ref", "sparse-checkout", "stash", "status", "submodule", "switch",
    "symbolic-ref", "tag", "update-index", "update-ref", "var", "verify-commit",
    "verify-pack", "verify-tag", "version", "whatchanged", "worktree",
    "write-tree",
}


def is_no_verify(word: str) -> bool:
    """``--no-verify`` or an abbreviation git could resolve to it."""

    name = word.partition("=")[0]
    return name.startswith("--no-v") and "--no-verify".startswith(name)


DANGEROUS_LONG = ("--force", "--force-with-lease", "--mirror")


def dangerous_long(word: str) -> str | None:
    # The option as typed, which git accepts as any unambiguous abbreviation.
    typed = word.partition("=")[0]
    if not typed.startswith("--") or len(typed) < 3:
        return None
    for full in DANGEROUS_LONG:
        if full.startswith(typed):
            return full
    return None


# The shell-expansion rule (`command.shellExpansion` in config.py): a message
# given on the command line in double quotes (or none) loses what the shell
# expands in it. `git commit -m "fix `parse`"` runs `parse` and commits "fix ";
# `!word` is replaced by an interactive shell's history. commitlint reads only
# the header, so the loss ships. A message from a file (`-F`, `--body-file`),
# in single quotes, or read by `$(cat <<'EOF' ... EOF)` arrives whole.
SHELL_EXPANSION_RULE = "commit-message-shell-expansion"
SHELL_EXPANSION_MODES = ("warn", "refuse")
# gh's commands whose `--body`/`-b` is the text written; elsewhere `-b` may
# mean another thing (`gh pr checkout -b <branch>`).
GH_BODY_COMMANDS = {
    ("pr", "create"), ("pr", "comment"), ("pr", "edit"), ("pr", "review"),
    ("issue", "create"), ("issue", "comment"), ("issue", "edit"),
}
# Their other options that take a value, so a value is never read as `-b`.
GH_VALUE_OPTIONS = {
    "-t", "--title", "-B", "--base", "-H", "--head", "-a", "--assignee", "-l", "--label",
    "-m", "--milestone", "-p", "--project", "-r", "--reviewer", "-R", "--repo", "-F",
    "--body-file", "-T", "--template", "--add-label", "--remove-label", "--add-assignee",
    "--remove-assignee", "--add-reviewer", "--remove-reviewer", "--add-project", "--remove-project",
}
# git tag's long options that take the next word as their value.
TAG_VALUE_LONG = {
    "--file", "--local-user", "--cleanup", "--sort", "--format", "--contains", "--no-contains",
    "--points-at", "--merged", "--no-merged", "--trailer",
}
EXPANSION_KINDS = {
    "backticks": "the backticks {}",
    "substitution": "the command substitution {}",
    "history": "the history expansion {}",
}
FRAGMENT_LIMIT = 60


def is_message_option(name: str) -> bool:
    """`--message` or an abbreviation git resolves to it (`--mes`)."""

    return len(name) > 2 and "--message".startswith(name)


@dataclass(frozen=True)
class Expansion:
    """One expansion the shell makes in a message value: the program
    (`git commit`, `gh pr create`), the option, what is expanded (a kind of
    EXPANSION_KINDS and the text as typed), and whether the value was quoted."""

    program: str
    flag: str
    kind: str
    fragment: str
    quoted: bool


def shell_expansion_message(found: Sequence[Expansion]) -> str:
    """The rule's reason, naming each expansion of the first option found."""

    first = found[0]
    named: list[str] = []
    for item in found:
        if (item.program, item.flag) != (first.program, first.flag):
            continue
        fragment = item.fragment.replace("\n", " ")
        if len(fragment) > FRAGMENT_LIMIT:
            fragment = fragment[: FRAGMENT_LIMIT - 3] + "..."
        named.append(EXPANSION_KINDS[item.kind].format(fragment))
    # "A", "A and B", "A, B and C": with one name, the empty list before it drops out.
    what = " and ".join(filter(None, [", ".join(named[:-1]), named[-1]]))
    quoting = "double-quoted" if first.quoted else "unquoted"
    tool = first.program.partition(" ")[0]
    remedy = {
        "git commit": "Write the message to a file and use `git commit -F <file>` (or `gh ... --body-file <file>`).",
        "git tag": "Write the message to a file and use `git tag -F <file>`.",
    }.get(first.program, f"Write the body to a file and use `{first.program} --body-file <file>`.")
    return (
        f"the shell expands {what} inside this {quoting} {first.flag} before {tool} sees it, "
        f"so that text silently disappears from the message. {remedy}"
    )


@dataclass
class Scope:
    """What earlier commands in the same script changed for later ones."""

    cwd: str | None
    # Git-configuration variables exported to every later command.
    env_injected: frozenset[str] = frozenset()
    # `set -a`: every later assignment is exported.
    allexport: bool = False
    # Git-configuration variables `unset` or `export -n` took from every later
    # command; "*" stands for all of them.
    env_dropped: frozenset[str] = frozenset()


BRACE_LIMIT = 256


def brace_alternatives(text: str) -> list[str] | None:
    """The words bash's brace expansion makes of ``text`` (`--{force,x}` is
    `--force --x`), or None when this reader cannot expand it faithfully."""

    for start, char in enumerate(text):
        if char != "{" or text[start - 1 : start] == "$":
            continue
        depth = 0
        commas: list[int] = []
        end: int | None = None
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if not depth:
                    end = index
                    break
            elif text[index] == "," and depth == 1:
                commas.append(index)
        if end is None:
            return [text]
        inner = text[start + 1 : end]
        # No arithmetic on the suffix: a mutant that kept the whole text there
        # would expand the same group again and again until memory ran out.
        prefix, suffix = text[:start], text[end:].removeprefix("}")
        if commas:
            cuts = [start, *commas, end]
            parts = [text[cuts[i] + 1 : cuts[i + 1]] for i in range(len(cuts) - 1)]
        else:
            sequence = re.fullmatch(r"(-?\d+|[A-Za-z])\.\.(-?\d+|[A-Za-z])(?:\.\.(-?\d+))?", inner)
            if sequence is None:
                continue  # `{x}` is literal; a later group may still expand
            first, last, step_text = sequence.groups()
            step = abs(int(step_text)) if step_text else 1
            digits = first.lstrip("-").isdigit()
            if first.lstrip("-").isdigit() != last.lstrip("-").isdigit() or step == 0:
                return None
            low, high = (int(first), int(last)) if digits else (ord(first), ord(last))
            values = range(low, high + (1 if high >= low else -1), step if high >= low else -step)
            # A range is judged before it is built, and built no further than
            # the limit: `{1..1000000000}` would exhaust memory or time, and
            # len() of one past sys.maxsize raises; a slice of it never does.
            if values[BRACE_LIMIT:]:
                return None
            parts = [str(value) if digits else chr(value) for value in values[:BRACE_LIMIT]]
        out: list[str] = []
        for part in parts:
            expanded = brace_alternatives(prefix + part + suffix)
            if expanded is None:
                return None
            out.extend(expanded)
            if len(out) > BRACE_LIMIT:
                return None
        return out
    return [text]


def expand_braces(words: list[Word]) -> list[Word]:
    """Each brace-expanded word as the words bash makes of it. One this
    reader cannot expand (a quoted part, too many results) becomes a computed
    word, which every check treats as possibly anything."""

    out: list[Word] = []
    for word in words:
        if not word.braces or word.is_assignment() is not None:
            out.append(word)
            continue
        alternatives = None if word.first_quoted is not None else brace_alternatives(word.text)
        if alternatives is None:
            out.append(
                Word(
                    text=word.text, dynamic=True, quoted=word.quoted, bodies=word.bodies, started=True,
                    first_dynamic=0, hazards=word.hazards,
                )
            )
            continue
        for index, text in enumerate(alternatives):
            out.append(
                Word(
                    text=text,
                    dynamic=word.dynamic,
                    quoted=word.quoted,
                    # A substitution marks its word quoted, which never expands.
                    bodies=[],
                    started=True,
                    first_dynamic=word.first_dynamic,
                    glob=any(char in text for char in "*?["),
                    glob_leading=text[:1] in ("*", "?", "["),
                    hazards=[] if index else word.hazards,
                )
            )
    return out


class Analyzer:
    def __init__(
        self,
        base_cwd: str | None,
        read_config: bool,
        paired_changes: Sequence[Any],
        tolerate_detection: bool,
    ) -> None:
        self.base_cwd = base_cwd
        # The shell-expansion rule on trial ("warn") must not stop a call by
        # failing: an error in its detection is then noted in
        # `detection_failures` (the error's type) and the analysis goes on.
        # Refusing, it fails closed like every other check: the error
        # propagates and the entry blocks.
        self.tolerate_detection = tolerate_detection
        self.detection_failures: list[str] = []
        self.read_config = read_config
        # The consumer's paired changes (config.PairedChange: `changes`,
        # `requires`, `reason`); empty turns the env -C half of that rule off.
        self.paired_changes = tuple(paired_changes)
        # A git-configuration variable the current nested program inherits.
        self.inherited: str | None = None
        # The git-configuration variables this guard's own lookups inherit
        # (`git_read` runs with the hook's environment), so a command that
        # drops one runs a git that reads another repository or configuration.
        self.hook_selectors = frozenset(name for name in os.environ if GIT_ENV_INJECTION.match(name))
        # The current command (or a program it runs) was moved by `env -C`,
        # which bash_guard.py's paired-change model does not follow.
        self.chdir_by_env = False
        # Messages the shell would change before git or gh reads them, in the
        # order found, each once (a program may be read twice).
        self.expansions: list[Expansion] = []

    def detect(self, step: Callable[[], None]) -> None:
        """Run one step of the shell-expansion detection, which is nothing
        the other checks rely on; see ``tolerate_detection``."""

        try:
            step()
        except Exception as error:
            if not self.tolerate_detection:
                raise
            name = str(error) if isinstance(error, DetectionError) else type(error).__name__
            self.detection_failures.append(name)

    def message_value(
        self, program: str, flag: str, word: Word, value: str | None = None, option: str | None = None
    ) -> None:
        """Note what the shell expands in ``word``, the value of ``flag``;
        ``value`` is the value's text when the word also holds the option
        (`-m"$(x)"`, `--body=$(x)`). With ``option``, only when that option
        is `--message` (or git's abbreviation of it).

        A value that is wholly one command substitution (`"$(cat file)"`,
        `` "`git log -1`" ``) is the author's own choice: its output is the
        message, and nothing is lost. One inside other text is the slip."""

        def step() -> None:
            if option is not None and not is_message_option(option):
                return
            text = word.text if value is None else value
            for kind, fragment in word.hazards:
                if kind == "error":
                    raise DetectionError(fragment)
                if kind not in ("substitution", "backticks") or text != fragment:
                    found = Expansion(program, flag, kind, fragment, word.quoted)
                    if found not in self.expansions:
                        self.expansions.append(found)

        self.detect(step)

    # -- entry -------------------------------------------------------------

    def script(self, text: str, cwd: str | None, depth: int = 0, into: Scope | None = None) -> None:
        """Analyse ``text`` as a shell program run in ``cwd``. ``into`` is the
        scope of a caller whose own shell runs it (`eval`, `source` of a
        heredoc): its cd, exports and `set -a` then hold for the caller's
        later commands too, as they do in bash."""

        if depth > MAX_DEPTH:
            raise Blocked("nested shell programs too deep to verify")
        try:
            commands = parse(text)
        except Blocked as error:
            # Bash runs every complete line before the one it cannot parse, so
            # an unparseable script that runs git at all (`git push -f` on a
            # line of its own, then an unterminated quote) is refused whole.
            if RISKY_TEXT.search(text) or GIT_WORD.search(text):
                raise Blocked(f"the command cannot be parsed ({error}) and runs git or mentions a hook or push override") from None
            return
        scope = into or Scope(
            cwd=cwd,
            env_injected=frozenset({self.inherited}) if self.inherited else frozenset(),
        )
        # The directory each open subshell started in, outermost first:
        # entering one saves it, leaving it restores it. No loop, so no
        # mutant spins here forever.
        stack: list[str | None] = []
        for command in commands:
            if stack[command.depth :]:
                scope.cwd = stack[command.depth]
            del stack[command.depth :]
            stack.extend([scope.cwd] * (command.depth - len(stack)))
            self.command(command, scope, depth)

    # -- one command -----------------------------------------------------------

    def command(self, command: Command, scope: Scope, depth: int) -> None:
        # Programs this command runs in a nested shell (bash -c, eval, xargs,
        # find -exec, aliases) inherit its environment, so a git configuration
        # injected here -- by an earlier export or by this command's own
        # NAME=value prefix -- reaches the git inside them too.
        saved = self.inherited
        saved_chdir = self.chdir_by_env
        try:
            # A command xargs, find -exec or eval runs keeps what the command
            # that ran it was given (`GIT_CONFIG_COUNT=1 xargs git commit`).
            self.inherited = min(scope.env_injected) if scope.env_injected else saved
            self.one_command(command, scope, depth)
        finally:
            self.inherited = saved
            self.chdir_by_env = saved_chdir

    def one_command(self, command: Command, scope: Scope, depth: int) -> None:
        for word in [
            *command.words,
            *command.redirect_targets,
            *command.input_targets,
            *command.herestrings,
        ]:
            for body in word.bodies:
                self.script(body, scope.cwd, depth + 1)
        for body in command.expanded_bodies:
            self.script(body, scope.cwd, depth + 1)
        for target in command.redirect_targets:
            if not target.dynamic and writes_git_config(target.text):
                raise Blocked(f"writing '{target.text}' directly can disable the repository hooks. {HOOK_REMEDY}")

        # `git push --{force,verbose}` is `git push --force --verbose`.
        words = expand_braces(list(command.words))
        assignments: list[str] = []
        chdirs: list[Word] = []
        # Variables `env -u NAME` or `env -i` ("*") take from the command.
        drops: list[str] = []
        words = self.command_words(words, assignments, chdirs, drops)
        if chdirs:
            # `env -C DIR cmd` runs cmd in DIR: its git reads DIR's config.
            cwd = scope.cwd
            for chdir in chdirs:
                cwd = self.resolve_dir(chdir, cwd, strict=False)
            scope = Scope(
                cwd=cwd, env_injected=scope.env_injected, allexport=scope.allexport, env_dropped=scope.env_dropped
            )
            self.chdir_by_env = True
        if drops:
            # `env -u NAME` / `env -i` drop NAME for this command only.
            scope = Scope(
                cwd=scope.cwd,
                env_injected=scope.env_injected,
                allexport=scope.allexport,
                env_dropped=scope.env_dropped | frozenset(drops),
            )
        self.dropped_selector(scope, words)
        for name in assignments:
            if GIT_ENV_INJECTION.match(name):
                if not words:
                    # `NAME=value` alone sets a shell variable, which git sees
                    # only once it is exported: by `set -a`, by an earlier
                    # export, or by the environment this shell started with.
                    if scope.allexport or name in scope.env_injected or name in os.environ:
                        scope.env_injected = scope.env_injected | {name}
                else:
                    self.injected(name, words)
                    self.inherited = name
        if not words:
            return
        head = words[0]
        name = os.path.basename(head.text)
        if head.dynamic:
            # A computed command may be a wrapper (`$W git push -f`, W=env):
            # its arguments are then a command of their own.
            if any(RISKY_TEXT.search(word.text) or is_no_verify(word.text) or GIT_WORD.search(word.text) for word in words[1:]):
                raise Blocked(f"'{head.text}' is computed at run time and its arguments run git or override hooks or pushes. {HOOK_REMEDY}")
            return
        if name in ("export", "declare", "typeset", "readonly", "local"):
            # `export -n NAME` keeps the variable but stops exporting it. Any
            # other declaration of a git-configuration name is read as an
            # export, which fails closed for `local` and plain `declare`.
            unexport = name == "export" and any(
                not word.dynamic and re.fullmatch(r"-[a-z]*n[a-z]*", word.text) for word in words
            )
            for word in words[1:]:  # the command's own word can start with a name: `GIT_DIR/export`
                match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", word.text)
                if match and GIT_ENV_INJECTION.match(match.group()):
                    if unexport:
                        scope.env_injected = scope.env_injected - {match.group()}
                        scope.env_dropped = scope.env_dropped | {match.group()}
                    else:
                        scope.env_injected = scope.env_injected | {match.group()}
            return
        if name == "unset":
            # `unset NAME` takes the variable from every later command (`-f`
            # is read the same way, as bash_guard.py does). A computed
            # name may be any variable.
            for word in words:  # `unset` itself is no variable
                if word.dynamic:
                    scope.env_dropped = scope.env_dropped | {"*"}
                elif GIT_ENV_INJECTION.match(word.text):
                    scope.env_dropped = scope.env_dropped | {word.text}
            return
        if name == "set":
            self.set_options(words[1:], scope)
            return
        if name == "cd" and words[1:]:
            scope.cwd = self.resolve_dir(words[1], scope.cwd, strict=False)
            return
        if name in CONTROL_WORDS:
            return
        if name in SHELLS:
            self.shell(command, words, scope, depth)
            return
        if name in ("source", "."):
            self.source(command, words, scope, depth)
            return
        if name == "eval":
            if any(word.dynamic for word in words):
                raise Blocked("eval of a computed string cannot be verified")
            self.script(" ".join(word.text for word in words[1:]), scope.cwd, depth + 1, scope)
            return
        if name == "xargs":
            self.xargs(words, scope, depth)
            return
        if name == "find":
            self.find_exec(words, scope, depth)
            return
        if name in INLINE_INTERPRETERS or re.fullmatch(r"python\d+(\.\d+)*", name):
            for word in words[1:]:
                if RISKY_TEXT.search(word.text):
                    raise Blocked(f"an inline {name} program mentions a hook or push override. {HOOK_REMEDY}")
            return
        if name in ("tee", "cp", "mv", "ln", "install", "dd", "sed", "perl", "truncate"):
            for word in self.written_operands(name, words[1:]):
                if not word.dynamic and writes_git_config(word.text.removeprefix("of=")):
                    if name != "sed" or any(w.text.startswith("-i") or w.text.startswith("--in-place") for w in words[1:]):
                        raise Blocked(f"'{name}' on '{word.text}' can disable the repository hooks. {HOOK_REMEDY}")
        if name == "git":
            self.git(words, scope, depth)
        elif name == "gh":
            self.detect(lambda: self.gh(words))

    def command_words(self, words: list[Word], assignments: list[str], chdirs: list[Word], drops: list[str]) -> list[Word]:
        """The words of the command a simple command runs, past leading
        NAME=value words, then wrappers and their own options. Each is taken
        off the front, and what is left is handed back by `return`, so no
        mutant can make the loop stand on a word."""

        rest = list(words)
        while rest:
            word = rest[0]
            assigned = word.is_assignment()
            if assigned is not None:
                assignments.append(assigned)
                rest.pop(0)
                continue
            name = os.path.basename(word.text) if not word.dynamic else word.text
            # Quoting a wrapper's name does not stop bash running it:
            # `'env' git push --force` is env running git.
            if name in WRAPPERS:
                self.skip_wrapper(rest, assignments, chdirs, drops)
                continue
            if name == "function" and not word.dynamic:
                # `function NAME { …; }` runs the body after its NAME.
                del rest[:2]
                continue
            if name == "coproc" and not word.dynamic:
                # `coproc [NAME] { …; }` runs the body that follows: a NAME is
                # skipped only before a group, since `coproc NAME cmd` runs
                # the simple command NAME.
                rest.pop(0)
                if [later.text for later in rest][1:2] in (["{"], ["("]):
                    rest.pop(0)
                continue
            return rest
        return rest

    @staticmethod
    def written_operands(name: str, operands: list[Word]) -> list[Word]:
        """The operands ``name`` may write. cp, ln and install write only their
        destination (the last operand, or the target directory), so copying
        .git/config out is a read; every other writer is judged on all its
        operands.

        The target directory is given as GNU reads it: ``-t DIR``, ``-tDIR``,
        the last letter of a cluster (``-rt DIR``), or ``--target-directory``
        with its value attached or next, by any prefix that names it
        (``--target=DIR``, ``--t DIR``).

        Every other option that takes a value takes it the same way, so its
        value is no operand: in ``cp -S -t x .git/hooks``, ``-t`` is the
        suffix and ``.git/hooks`` the destination. A reader that stops at the
        first operand, as BSD's does, takes the last word that is no option
        instead, so that word is judged too: ``cp a -S .git/hooks``.

        BSD has no target directory option: past an operand it reads ``-t``
        as a file, so with an operand before the target option the last word,
        BSD's destination, is judged beside it: ``cp a -t out .git/hooks``.

        Past ``--`` both read every word as an operand: ``cp -- -t out
        .git/hooks`` copies into ``.git/hooks``. BSD's ``-S`` takes no value,
        so a ``--`` GNU reads as the suffix ends BSD's options all the same:
        ``cp -S -- -t out .git/hooks``. Once BSD's options have ended, its
        destination is the last word, whatever it starts with:
        ``install a -x/../.git/hooks``.

        BSD's install has options GNU's lacks or reads as flags, such as
        ``-D``, that take a value. When one takes the target option as its
        value, BSD reads on and writes the last word:
        ``install -D -t out .git/hooks``."""

        if name not in TARGET_DIRECTORY_WRITERS:
            return operands
        shorts, longs = TARGET_DIRECTORY_WRITERS[name]
        plain: list[Word] = []
        rest = enumerate(operands)
        for index, word in rest:
            option, equals, value = word.text.partition("=")
            named = next((full for full, shortest in longs.items() if option.startswith(shortest) and full.startswith(option)), "")
            # Past a short option that takes a value, the rest of the cluster
            # is that value: `cp -Stmp` sets a suffix, and has no -t.
            cluster = re.fullmatch(rf"-[^-{shorts}]*([{shorts}])(.*)", word.text, re.S)
            if named:
                target = named.endswith("target-directory")
                # An empty --target-directory= reads the next word.
                attached = bool(value) or bool(equals) and not target
            elif cluster:
                target = cluster.group(1).endswith("t")
                value = cluster.group(2)
                attached = bool(value)
            else:
                if not word.text.startswith("-"):
                    plain.append(word)
                elif re.fullmatch("--", word.text):
                    # Past `--`, every word is an operand.
                    plain += [later for _, later in rest]
                continue
            given = Word(text=value, dynamic=word.dynamic) if attached else next(rest, (index, None))[1]
            if target and given:
                # BSD's getopt stops at the first word that is no option, a
                # lone `-` included, or at a `--` GNU took as a value, and
                # reads every word after it as a file.
                operand = any(not re.match("-(?!-\\Z).", earlier.text, re.S) for earlier in operands[:index])
                # BSD's install takes the target option as the value of a
                # letter that ends the word before it (`-D -t`), or that comes
                # before it in its own cluster (`-Dt`), and reads on.
                valued = BSD_VALUED_OPTIONS.get(name, "")
                taken = bool(valued) and (
                    any(re.fullmatch(rf"-[^-{valued}]*[{valued}]", earlier.text) for earlier in operands[:index][-1:])
                    # The cluster has no t before its target letter.
                    or bool(re.search(rf"[{valued}]", word.text.partition("t")[0]))
                )
                return [given, *operands[-1:]] if operand or taken else [given]
        if any(word.dynamic for word in operands):
            return operands
        last = [word for word in operands if not word.text.startswith("-")][-1:]
        # BSD's getopt stops at the first word that is no option, or at a
        # `--` GNU took as a value (`install -S --`), and BSD's destination is
        # then the last word, whatever it starts with: `install a -x/../d`.
        stopped = any(not re.match("-(?!-\\Z).", word.text, re.S) for word in operands[:-1])
        return plain[-1:] + last + (operands[-1:] if stopped else []) if plain else operands

    def skip_wrapper(self, rest: list[Word], assignments: list[str], chdirs: list[Word], drops: list[str]) -> None:
        """Take a wrapper and its own options off the front of ``rest``,
        leaving the command it runs.

        Each wrapper's options are read from WRAPPER_OPTIONS, values included
        (`caffeinate -t 60 git …`: 60 is no command). An option this table does
        not know may take a value, so the command is unknown: refused when
        what follows mentions git or a hook or push override.
        """

        name = os.path.basename(rest.pop(0).text)
        if name in KEYWORD_WRAPPERS:
            return
        rest[:] = self.wrapper_operands(name, rest, assignments, chdirs, drops)
        # timeout's first operand is its duration.
        if name in {"timeout"} and rest:
            rest.pop(0)

    def wrapper_operands(
        self, name: str, words: list[Word], assignments: list[str], chdirs: list[Word], drops: list[str]
    ) -> list[Word]:
        """The words after a wrapper's own options. Every pass takes a word
        and the command's first word is handed back by `return`, so no
        mutant can make the loop spin."""

        flags, values = WRAPPER_OPTIONS.get(name, (set(), set()))
        rest = list(words)
        while rest:
            word = rest.pop(0)
            text = word.text
            if name == "env" and text == "-":
                drops.append("*")  # `env -` is `env -i`
                continue
            if name == "env" and not text.startswith("-"):
                # env takes every NAME=VALUE argument as an assignment, quoted
                # or not (`env 'X=y' git …`), up to its first command word.
                literal = text if word.first_dynamic is None else text[: word.first_dynamic]
                if "=" in literal and not literal.startswith("="):
                    assignments.append(literal.partition("=")[0])
                    continue
                return [word, *rest]
            # Not an option: `-` alone, a word without a dash, a computed one.
            if not text.startswith("-") or not text[1:] or word.dynamic:
                return [word, *rest]
            if text == "--":
                return rest
            option, has_value, attached = text.partition("=")
            if option.startswith("--"):
                if option in values:
                    if has_value:
                        value = Word(text=attached, dynamic=word.dynamic)
                    else:
                        value = rest.pop(0) if rest else Word(text="")
                    self.wrapper_value(name, option, value, chdirs, drops)
                    continue
                if option in flags:
                    # env's alone.
                    if option == "--ignore-environment":
                        drops.append("*")
                    continue
            elif name == "nice" and re.fullmatch(r"-\d+", text):
                continue
            else:
                known = True
                for position, letter in enumerate(text[1:], start=1):
                    short = f"-{letter}"
                    if short in values:
                        if text[position + 1 :]:
                            value = Word(text=text[position + 1 :], dynamic=word.dynamic)
                        else:
                            value = rest.pop(0) if rest else Word(text="")
                        self.wrapper_value(name, short, value, chdirs, drops)
                        break
                    if short not in flags:
                        known = False
                        break
                    if name == "env" and short == "-i":
                        drops.append("*")
                if known:
                    continue
            if any(RISKY_TEXT.search(w.text) or GIT_WORD.search(w.text) or is_no_verify(w.text) for w in rest):
                raise Blocked(f"'{name} {text}' is an option this guard does not know, so the command it runs cannot be verified")
        return rest

    @staticmethod
    def wrapper_value(name: str, option: str, value: Word, chdirs: list[Word], drops: list[str]) -> None:
        # env's alone; -C and -u are sudo's and doas's too.
        if option in ("-S", "--split-string"):
            raise Blocked("env -S splits a string into a command that cannot be verified")
        if name == "env" and option in ("-C", "--chdir"):
            chdirs.append(value)
        if name == "env" and option in ("-u", "--unset"):
            drops.append("*" if value.dynamic else value.text)

    def lost_selectors(self, scope: Scope) -> frozenset[str]:
        """The hook's git-configuration variables this command runs without.

        The guard's lookups (`git_read`) inherit the hook's environment, so
        when `env -u`/`env -i` or an earlier `unset`/`export -n` drops the
        hook's own `GIT_DIR` or `GIT_CONFIG_*`, the command's git reads another
        repository or configuration than the one the lookup checked.
        """

        if "*" in scope.env_dropped:
            return self.hook_selectors
        return self.hook_selectors & scope.env_dropped

    def refuse_lost(self, scope: Scope) -> None:
        lost = self.lost_selectors(scope)
        if lost:
            raise Blocked(
                f"'{min(lost)}' is set for this guard, and the command runs git without it, so git would "
                f"read a repository or configuration the guard did not check. {HOOK_REMEDY}"
            )

    def dropped_selector(self, scope: Scope, words: list[Word]) -> None:
        """Another program run without a hook selector may run git in a nested
        program, whose lookups this guard makes with the hook's environment.
        Git itself is refused only where its configuration is read."""

        if not words or (not words[0].dynamic and os.path.basename(words[0].text) == "git"):
            return
        if any(word.dynamic or GIT_WORD.search(word.text) for word in words):
            self.refuse_lost(scope)

    @staticmethod
    def set_options(args: list[Word], scope: Scope) -> None:
        """`set -a` and `set -o allexport` export every later assignment;
        `+a` and `+o allexport` stop it. A cluster with `o` takes the next
        word as an option name (`set -eo allexport`). Options end at `--`,
        `-` or the first operand. A computed word may be any of them, so it
        turns the export on."""

        words = iter(args)
        for word in words:
            if word.dynamic:
                scope.allexport = True
                return
            text = word.text
            if text in ("--", "-") or not re.fullmatch(r"[-+][A-Za-z]+", text):
                return
            on = text.startswith("-")
            if "a" in text:
                scope.allexport = on
            if "o" in text:
                option = next(words, None)
                if option is not None and (option.dynamic or option.text == "allexport"):
                    scope.allexport = on or option.dynamic

    def injected(self, name: str, words: list[Word]) -> None:
        if os.path.basename(words[0].text) == "git" or words[0].dynamic:
            raise Blocked(
                f"'{name}' injects git configuration or repository selection through the "
                f"environment, which this guard cannot verify. {HOOK_REMEDY}"
            )

    # -- nested programs ---------------------------------------------------------

    def shell(self, command: Command, words: list[Word], scope: Scope, depth: int) -> None:
        # bash reads options up to its first operand: `-c` anywhere among them
        # makes that operand the program. `-o`/`-O` and the rc-file options
        # take a value, which is no operand (`bash -o pipefail -c '...'`).
        # Every pass takes a word off the front, and the first operand is
        # handed back by `return`, so no mutant can make the loop spin.
        command_flag = False
        stdin_flag = False

        def operands_after_options(rest: list[Word]) -> list[Word]:
            nonlocal command_flag, stdin_flag
            while rest:
                word = rest.pop(0)
                text = word.text
                if word.dynamic:
                    # A computed word could be `-c`: then a later word is a program.
                    if any(RISKY_TEXT.search(w.text) or GIT_WORD.search(w.text) or is_no_verify(w.text) for w in rest):
                        raise Blocked("a shell whose options are computed at run time cannot be verified")
                    return [word, *rest]
                if text == "--":
                    return rest
                if text in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                    if rest:
                        rest.pop(0)  # its value
                    continue
                if re.fullmatch(r"[-+][A-Za-z]+", text):
                    if text.startswith("-") and "c" in text:
                        command_flag = True
                    if text.startswith("-") and "s" in text:
                        stdin_flag = True
                    continue
                if text.startswith("--"):
                    continue
                return [word, *rest]
            return rest

        operands = operands_after_options(words[1:])
        self.shell_program(command, operands, command_flag, stdin_flag, scope, depth)

    def source(self, command: Command, words: list[Word], scope: Scope, depth: int) -> None:
        """`source FILE` / `. FILE` runs FILE in this shell: a committed file is
        out of scope, but stdin or a process substitution is the command's own."""
        operands = words[1:]
        if operands and operands[0].text == "--":
            operands = operands[1:]
        if operands and operands[0].text.startswith("<("):
            raise Blocked("a shell running a process substitution's output cannot be verified")
        if operands and operands[0].text in SOURCED_STDIN:
            # `source` of a heredoc or here-string runs it in this shell.
            self.stdin_program(command, scope, depth, scope)

    def shell_program(
        self, command: Command, operands: list[Word], command_flag: bool, stdin_flag: bool, scope: Scope, depth: int
    ) -> None:
        if operands and operands[0].text.startswith("<("):
            raise Blocked("a shell running a process substitution's output cannot be verified")
        if not command_flag and (stdin_flag or (operands and operands[0].text in STDIN_SCRIPTS)):
            # `bash -s args`, `bash /dev/stdin`, `bash -`: the program is stdin,
            # the operands only its positional arguments.
            operands = []
        if command_flag:
            if not operands:
                return
            program = operands[0]
            # The literal parts and substitutions are analysed first, for the
            # most specific refusal; a program with any computed part is then
            # refused anyway, since the computed part is code this guard never
            # sees (`bash -c "$P # --force"` runs whatever P holds).
            inner = depth + 1
            self.script(program.text, scope.cwd, inner)
            for body in program.bodies:
                self.script(body, scope.cwd, inner)
            if program.dynamic:
                raise Blocked("a nested shell program built at run time cannot be verified")
            return
        if operands:
            return  # a script file: committed code, out of this guard's scope
        # Every `bash` runs its stdin in a subshell.
        self.stdin_program(command, scope, depth, None)

    def stdin_program(self, command: Command, scope: Scope, depth: int, into: Scope | None) -> None:
        """The program a shell reads on stdin: a heredoc, a here-string, or
        what echo or printf pipe into it. ``into`` is the caller's scope when
        the shell is the caller's own (`source`)."""

        inner = depth + 1
        for body in command.heredocs:
            self.script(body, scope.cwd, inner, into)
        for word in command.herestrings:
            if word.dynamic:
                raise Blocked("a shell reading a computed here-string cannot be verified")
            self.script(word.text, scope.cwd, inner, into)
        source = command.piped_from
        if source is not None:
            head = os.path.basename(source.words[0].text) if source.words else ""
            if head in ("echo", "printf") and not any(w.dynamic for w in source.words[1:]):
                if head == "echo":
                    texts = [w.text for w in source.words[1:] if not re.fullmatch(r"-[neE]+", w.text)]
                    raw = " ".join(texts)
                    # Whether echo decodes escapes depends on -e, xpg_echo and
                    # which shell's echo runs, and either reading can hide a
                    # command from the other (`\x27` is a quote only once
                    # decoded), so both are analysed.
                    for program in dict.fromkeys((raw, printf_unescape(raw))):
                        self.script(program, scope.cwd, inner)
                    return
                rendered = render_printf([w.text for w in source.words[1:]])
                if rendered is None:
                    raise Blocked("a shell reading printf output in a format this guard cannot render cannot be verified")
                self.script(rendered, scope.cwd, inner)
                return
            raise Blocked("a shell reading its program from a pipe cannot be verified")

    def xargs(self, words: list[Word], scope: Scope, depth: int) -> None:
        value_options = {"-I", "-i", "-n", "-L", "-l", "-P", "-s", "-d", "-E", "-e", "-a", "--arg-file", "--delimiter", "--max-args", "--max-procs"}
        # Options taken off the front, a value with its option: every pass
        # takes a word, so no mutant can make the loop spin.
        rest = words[1:]
        while rest and rest[0].text.startswith("-"):
            if rest.pop(0).text in value_options and rest:
                rest.pop(0)
        if rest:
            # xargs runs the rest as a command of its own -- wrappers and all
            # (`xargs env git push --force`) -- with words read from stdin
            # appended: an unknown, possibly a flag.
            self.command(Command(words=[*rest, Word(text="$XARGS", dynamic=True)]), scope, depth + 1)

    def find_exec(self, words: list[Word], scope: Scope, depth: int) -> None:
        for index, word in enumerate(words):
            if word.text in ("-exec", "-execdir", "-ok", "-okdir"):
                inner: list[Word] = []
                for item in words[index + 1 :]:
                    if item.text in (";", "+"):
                        break
                    inner.append(item)
                if inner:
                    self.command(Command(words=inner), scope, depth + 1)

    # -- git -----------------------------------------------------------------------

    def resolve_dir(self, word: Word, base: str | None, strict: bool) -> str | None:
        if word.dynamic or UNRESOLVABLE.search(word.text):
            if strict:
                raise Blocked(f"cannot statically resolve the directory '{word.text}'.\n{AMBIGUOUS_REMEDY}")
            return "\0unresolved"
        if os.path.isabs(word.text):
            return word.text
        # Relative to an unresolved directory, it is unresolved too.
        if base == "\0unresolved":
            return base
        return os.path.join(base or self.base_cwd or os.getcwd(), word.text)

    def git(self, words: list[Word], scope: Scope, depth: int) -> None:
        injected = min(scope.env_injected) if scope.env_injected else self.inherited
        if injected:
            raise Blocked(
                f"'{injected}' was set earlier in this command and injects git "
                f"configuration through the environment. {HOOK_REMEDY}"
            )
        overrides: list[tuple[str, Word]] = []
        cds: list[Word] = []
        git_dir: Word | None = None
        # git's own options, taken off the front with their values: every
        # pass takes a word, so no mutant can make the loop spin.
        rest = words[1:]
        while rest and rest[0].text.startswith("-"):
            word = rest.pop(0)
            option, _, attached = word.text.partition("=")
            key = word.text.removeprefix("-c")
            if word.text.startswith("-c") and key and not word.text.startswith("--"):
                overrides.append(("-c", Word(text=key, dynamic=word.dynamic)))
                continue
            if option in GIT_GLOBAL_VALUE_OPTS:
                if attached or "=" in word.text:
                    value = Word(text=attached, dynamic=word.dynamic)
                else:
                    # A missing value reads as empty: no command follows it.
                    value = rest.pop(0) if rest else Word(text="")
                if option == "-C":
                    cds.append(value)
                elif option == "--git-dir":
                    git_dir = value
                elif option in ("-c", "--config-env"):
                    overrides.append((option, value))
        for option, value in overrides:
            self.override(option, value)
        if not rest:
            return
        sub = rest[0]
        args = rest[1:]
        if sub.dynamic:
            if any(is_no_verify(w.text) or RISKY_TEXT.search(w.text) for w in args):
                raise Blocked(f"a computed git subcommand with hook or push overrides cannot be verified. {HOOK_REMEDY}")
            return
        name = sub.text
        if name not in KNOWN_SUBCOMMANDS:
            self.alias(name, args, scope, cds, depth, git_dir, overrides)
        if name == "commit":
            stages_all = self.commit(args)
            if self.chdir_by_env and self.paired_changes:
                self.env_chdir_paired(stages_all, scope, cds, git_dir)
        elif name == "push":
            self.push(args, scope, cds, git_dir, overrides)
        elif name == "config":
            self.config(args)
        else:
            if name == "tag":
                self.detect(lambda: self.tag(args))
            for word in args:
                if word.text == "--":
                    break
                if is_no_verify(word.text):
                    raise Blocked(f"--no-verify is forbidden on all git commands. {HOOK_REMEDY}")

    def override(self, option: str, value: Word) -> None:
        key, _, setting = value.text.partition("=")
        lowered = key.strip().lower()
        if value.dynamic and not re.fullmatch(r"[a-z0-9._-]+", lowered):
            # `K=core.hooksPath; git -c "$K=/dev/null"`: the key is only known
            # once the shell expands it, so no literal-key rule can apply.
            raise Blocked(f"'{option} {value.text}' computes its configuration key in the shell, so it cannot be verified. {HOOK_REMEDY}")
        if lowered == "core.hookspath":
            raise Blocked(f"'{option} {key}=...' repoints the repository hooks. {HOOK_REMEDY}")
        if lowered.startswith("alias."):
            raise Blocked(f"'{option} {key}=...' defines an alias this guard cannot see through. {HOOK_REMEDY}")
        if lowered in ("include.path",) or (lowered.startswith("includeif.") and lowered.endswith(".path")):
            raise Blocked(f"'{option} {key}=...' includes configuration this guard cannot read. {HOOK_REMEDY}")

    def push_override(self, option: str, value: Word) -> None:
        """A `-c remote.<r>.push=+...` forces this invocation alone.

        Verified against git: a plain push rejected as non-fast-forward
        succeeds with `(forced update)` under this override. Only judged once
        the command is known to be a push, so `git -c ... config --list` is
        untouched.
        """

        key, _, setting = value.text.partition("=")
        if REMOTE_PUSH_KEY.match(key.strip()):
            if option.startswith("--") or value.dynamic:  # --config-env, or a computed value
                raise Blocked(
                    f"'{option} {key}=...' sets a push refspec from a value this guard cannot read, "
                    f"so it cannot be proven non-forcing.\n{FORCE_REMEDY}"
                )
            if setting.strip().startswith("+"):
                raise Blocked(f"'{option} {value.text}' sets a forcing '+' push refspec.\n{FORCE_REMEDY}")

    def alias(
        self,
        name: str,
        args: list[Word],
        scope: Scope,
        cds: list[Word],
        depth: int,
        git_dir: Word | None = None,
        overrides: list[tuple[str, Word]] | None = None,
    ) -> None:
        if not self.read_config:
            return
        # Past the limit the alias is neither read nor judged, so its command
        # is refused, never let through unchecked.
        if depth > MAX_DEPTH:
            raise Blocked(f"'git {name}' is an alias chain too deep to verify. {HOOK_REMEDY}")
        cwd = self.base_cwd if scope.cwd in (None, "", "\0unresolved") else scope.cwd
        for cd in cds:
            if cd.dynamic or UNRESOLVABLE.search(cd.text):
                # `git -C "$D" publish`: D's repository may define publish.
                raise Blocked(f"'git {name}' may be an alias of a repository chosen at run time, which cannot be read. {HOOK_REMEDY}")
            cwd = os.path.join(cwd or os.getcwd(), cd.text)  # an absolute cd.text wins
        # The alias is read from the repository git will use: `--git-dir`
        # selects one whose aliases the current checkout does not have.
        selected = None
        if git_dir is not None:
            if git_dir.dynamic or UNRESOLVABLE.search(git_dir.text):
                raise Blocked(f"'git {name}' may be an alias of a repository chosen at run time, which cannot be read. {HOOK_REMEDY}")
            selected = os.path.join(cwd or os.getcwd(), git_dir.text)
        self.refuse_lost(scope)
        read = git_read(["config", "--get", f"alias.{name}"], cwd, selected)
        if read is None:
            raise Blocked(f"the configuration that says whether 'git {name}' is an alias could not be read. {HOOK_REMEDY}")
        expansion = read.strip()
        if not expansion:
            return
        def spelled(word: Word) -> str:
            # A word the shell computes stays computed in the re-read: quoting
            # its text would turn `"$FLAG"` (maybe --no-verify) into a literal.
            return '"$GIT_ALIAS_ARG"' if word.dynamic or word.could_be_flag() else shlex.quote(word.text)

        rest = " ".join(spelled(word) for word in args)
        inner = depth + 1
        if expansion.startswith("!"):
            self.script(f"{expansion[1:]} {rest}", cwd, inner)
        else:
            # git keeps this invocation's `-c` settings for the expansion:
            # `git -c remote.origin.push=+HEAD:main publish` pushes with them.
            # (-C and --git-dir already chose `cwd`.)
            carried = " ".join(f"{option} {spelled(value)}" for option, value in overrides or [])
            self.script(f"git {carried} {expansion} {rest}", cwd, inner)

    def env_chdir_paired(self, stages_all: bool, scope: Scope, cds: list[Word], git_dir: Word | None) -> None:
        """Refuse a commit moved by `env -C` that would record a paired
        change's `changes` path without its `requires` path. bash_guard.py
        owns this rule but reads the index of the directory the command
        starts in, so `env -C sub git commit` is judged here, in the
        repository git will really use. A repository chosen at run time, or
        an index that cannot be read, is refused: no answer is not "no
        change"."""

        run_in = scope.cwd or os.getcwd()  # set: `env -C` moved it
        for cd in cds:
            run_in = self.resolve_dir(cd, run_in, strict=False)
        selected: str | None = None
        if git_dir is not None:
            selected = self.resolve_dir(git_dir, run_in, strict=False)
        if "\0unresolved" in (run_in, selected):
            raise Blocked(f"'env -C' runs this commit in a repository chosen at run time, whose index cannot be read. {PAIRED_REMEDY}")
        staged = git_read(["diff", "--cached", "--name-only"], run_in, selected)
        tracked = git_read(["diff", "--name-only"], run_in, selected) if stages_all else ""
        if staged is None or tracked is None or not os.path.isdir(run_in):
            raise Blocked(f"the index of the repository 'env -C' moves this commit into could not be read. {PAIRED_REMEDY}")
        paths = [*staged.splitlines(), *tracked.splitlines()]
        for pair in self.paired_changes:
            if any(path.endswith(pair.changes) for path in paths) and not any(pair.requires in path for path in paths):
                raise Blocked(
                    f"'{pair.changes}' is staged without a path containing '{pair.requires}' in the "
                    f"repository 'env -C' moves this commit into: {pair.reason.rstrip('.')}. {PAIRED_REMEDY}"
                )

    def commit(self, args: list[Word]) -> bool:
        """Refuse a hook bypass among git commit's options, and return whether
        they stage tracked changes too (`-a`, `--all`). Option values
        (`-m '-n'`, `-m '-a'`) are skipped, so they are never read as options."""

        stages_all = False
        value_long = {
            "--message", "--file", "--reuse-message", "--reedit-message", "--fixup",
            "--squash", "--author", "--date", "--template", "--cleanup", "--trailer",
            "--pathspec-from-file",
        }
        runtime = Blocked(
            "a word expanded at run time sits in an option position of git commit, "
            f"where it could become --no-verify. Write the flags literally. {HOOK_REMEDY}"
        )
        # Each word is taken off the front, a value with its option: every
        # pass takes a word, so no mutant can make the loop spin.
        rest = list(args)
        while rest:
            word = rest.pop(0)
            text = word.text
            literal = text if word.first_dynamic is None else text[: word.first_dynamic]
            if text == "--" and not word.could_be_flag():
                return stages_all
            if literal.startswith("--") and "=" in literal:
                # `--message="$MSG"`: the option NAME is literal, only its value is not.
                if is_no_verify(literal):
                    raise Blocked(f"--no-verify is forbidden on all git commands. {HOOK_REMEDY}")
                self.message_value(
                    "git commit", "--message", word, text.partition("=")[2], option=literal.partition("=")[0]
                )
                continue
            if literal.startswith("-") and not literal.startswith("--"):  # a lone - has no flags
                cluster = literal[1:]
                consumed = False
                for position, flag in enumerate(cluster):
                    if flag == "n":
                        raise Blocked(f"'git commit -n' is --no-verify. {HOOK_REMEDY}")
                    if flag == "a":
                        stages_all = True
                    if flag in "mFCct":
                        consumed = True
                        if not cluster[position + 1 :] and not text[len(literal) :]:
                            # The value is the next word.
                            value = rest.pop(0) if rest else None
                            if flag == "m" and value is not None:
                                self.message_value("git commit", "-m", value)
                        elif flag == "m":
                            self.message_value("git commit", "-m", word, text[position + 2 :])
                        break
                    if flag in "Su":
                        consumed = True
                        break
                if text[len(literal) :] and not consumed:
                    raise runtime
                continue
            if word.could_be_flag():
                raise runtime
            if text.startswith("--"):
                if is_no_verify(text):
                    raise Blocked(f"--no-verify is forbidden on all git commands. {HOOK_REMEDY}")
                stages_all = stages_all or text == "--all"
                # git takes any unambiguous abbreviation (`--mes '-n'` is a
                # message); an ambiguous one is an error and nothing runs.
                takes_value = any(option.startswith(text) for option in value_long)  # never `--`, which ended above
                if takes_value and rest:
                    self.message_value("git commit", "--message", rest.pop(0), option=text)
        return stages_all

    def tag(self, args: list[Word]) -> None:
        """Note the shell's expansions in git tag's message values."""

        # Each word is taken off the front, a value with its option: every
        # pass takes a word, so no mutant can make the loop spin.
        rest = list(args)
        while rest:
            word = rest.pop(0)
            text = word.text
            literal = text if word.first_dynamic is None else text[: word.first_dynamic]
            if text == "--":
                return
            if literal.startswith("--"):
                name, attached, _value = literal.partition("=")
                if is_message_option(name):
                    if attached:
                        self.message_value("git tag", "--message", word, text.partition("=")[2])
                    elif rest:
                        self.message_value("git tag", "--message", rest.pop(0))
                elif not attached and name[2:] and any(option.startswith(name) for option in TAG_VALUE_LONG):
                    if rest:
                        rest.pop(0)
                continue
            if literal.startswith("-"):  # a lone - has no flags
                cluster = literal[1:]
                for position, flag in enumerate(cluster):
                    if flag not in "mFu":
                        continue
                    last = not cluster[position + 1 :] and not text[len(literal) :]
                    if flag == "m" and not last:
                        self.message_value("git tag", "-m", word, text[position + 2 :])
                    if last and rest:
                        value = rest.pop(0)
                        if flag == "m":
                            self.message_value("git tag", "-m", value)
                    break

    def gh(self, words: list[Word]) -> None:
        """Note the shell's expansions in the body of a gh pull request or
        issue, created, edited, reviewed or commented on."""

        # Words are taken off the front, a value with its option: every pass
        # takes a word, so no mutant can make a loop spin.
        command: list[str] = []
        rest = words[1:]
        while rest and not command[1:]:
            text = rest.pop(0).text
            if text in ("-R", "--repo"):
                if rest:
                    rest.pop(0)
            elif not text.startswith("-"):
                command.append(text)
        if tuple(command) not in GH_BODY_COMMANDS:
            return
        program = "gh " + " ".join(command)
        # The whole text is read: every option it names is literal, so a
        # computed part changes none of these readings.
        while rest:
            word = rest.pop(0)
            text = word.text
            if text == "--":
                return
            if text in ("-b", "--body"):
                if rest:
                    self.message_value(program, text, rest.pop(0))
            elif text.startswith("--body="):
                self.message_value(program, "--body", word, text.partition("=")[2])
            elif text.startswith("-b") and not text.startswith("--"):
                self.message_value(program, "-b", word, text[2:])
            elif text in GH_VALUE_OPTIONS and rest:
                rest.pop(0)

    def push(
        self,
        args: list[Word],
        scope: Scope,
        cds: list[Word],
        git_dir: Word | None,
        overrides: list[tuple[str, Word]],
    ) -> None:
        for option, value in overrides:
            self.push_override(option, value)
        value_options = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
        positionals: list[Word] = []
        # Words are taken off the front, a value with its option: every pass
        # takes a word, so no mutant can make the loop spin.
        rest = list(args)
        while rest:
            word = rest.pop(0)
            text = word.text
            if text == "--":
                positionals.extend(rest)
                break
            if text in value_options:
                if rest:
                    rest.pop(0)
                continue
            literal = text if word.first_dynamic is None else text[: word.first_dynamic]
            if literal.startswith("-") and text[len(literal) :] and "=" not in literal:
                raise Blocked(f"the push option '{text}' is completed at run time and could become --force.\n{FORCE_REMEDY}")
            if text.startswith("--"):
                if is_no_verify(text):
                    raise Blocked(f"--no-verify is forbidden on all git commands. {HOOK_REMEDY}")
                danger = dangerous_long(text)
                if danger == "--mirror":
                    raise Blocked(f"'git push --mirror' force-updates and deletes remote refs.\n{FORCE_REMEDY}")
                if danger:
                    raise Blocked(f"'git push {danger}' is forbidden.\n{FORCE_REMEDY}")
                continue
            if text.startswith("-") and not word.dynamic:  # a lone - has no flags
                for flag in text:  # the dash is neither o nor f
                    if flag == "o":
                        # The value is the next word.
                        if text.endswith("o") and rest:
                            rest.pop(0)
                        break
                    if flag == "f":
                        raise Blocked(f"'git push -f' is forbidden.\n{FORCE_REMEDY}")
                continue
            positionals.append(word)
        for word in positionals:
            if word.could_be_flag():
                raise Blocked(
                    f"the refspec '{word.text}' is computed at run time and could carry a forcing '+'. "
                    f"Push a literal refspec (e.g. HEAD).\n{FORCE_REMEDY}"
                )
            if word.text.startswith("+") or re.search(r"(^|[\s])\+", word.text):
                raise Blocked(f"a '+' refspec on git push forces the update.\n{FORCE_REMEDY}")
        if not self.read_config:
            return
        cwd = scope.cwd
        if cwd == "\0unresolved":
            raise Blocked(f"cannot statically resolve the directory this push runs in.\n{AMBIGUOUS_REMEDY}")
        for cd in cds:
            cwd = self.resolve_dir(cd, cwd, strict=True)
        directory = None
        if git_dir is not None:
            directory = self.resolve_dir(git_dir, cwd, strict=True)
        target = cwd or self.base_cwd
        if target and not os.path.isdir(target):
            raise Blocked(f"cannot inspect the target directory '{target}'.\n{AMBIGUOUS_REMEDY}")
        unread = f"the push configuration this push would follow could not be read.\n{AMBIGUOUS_REMEDY}"
        self.refuse_lost(scope)
        listed = git_read(["remote"], target, directory)
        if listed is None:
            raise Blocked(unread)
        remotes = set(listed.split())
        named = next((w.text for w in positionals if w.text in remotes), None)
        for remote in [named] if named else sorted(remotes) or ["origin"]:
            values = git_read(["config", "--get-all", f"remote.{remote}.push"], target, directory)
            if values is None:
                raise Blocked(unread)
            if any(line.strip().startswith("+") for line in values.splitlines()):
                raise Blocked(
                    f"remote.{remote}.push is configured with a forcing '+' refspec, so even a "
                    f"plain `git push` rewrites the remote.\n{FORCE_REMEDY}"
                )

    def config(self, args: list[Word]) -> None:
        readers = {
            "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l",
            "--show-origin", "--show-scope", "--name-only", "get", "list",
            "--get-color", "--get-colorbool",
        }
        # Edit mode names no key yet opens the whole file, and GIT_EDITOR can
        # write core.hooksPath or an alias into it unseen. Every spelling is
        # refused: `edit`, `--edit` and its abbreviations, `-e` in a short
        # cluster (`-ze`; `-f` takes the rest of the cluster as its file).
        edits = Blocked(f"editing git configuration can repoint the hooks or add an alias unseen. {HOOK_REMEDY}")
        if args and args[0].text == "edit":
            raise edits
        for word in args:
            if word.text == "--" and not word.dynamic:
                break
            literal = word.text if word.first_dynamic is None else word.text[: word.first_dynamic]
            if literal.startswith("-") and word.text[len(literal) :]:
                raise Blocked(f"a git config option completed at run time could be --edit. {HOOK_REMEDY}")
            if literal.startswith("--"):
                name = literal.partition("=")[0]
                # `--e` is ambiguous (with --expiry-date) and errors; refused anyway.
                if name[2:] and "--edit".startswith(name):
                    raise edits
            elif literal.startswith("-"):
                cluster = literal.partition("f")[0]  # its dash is no e
                if "e" in cluster:
                    raise edits
        value_options = {"--file", "-f", "--blob", "--type", "-t", "--default", "--comment", "--value", "--url"}
        # Every option git config takes without a value. git also takes any
        # unique prefix of a long option and a separate value for it, so
        # `--typ path core.hooksPath /dev/null` sets the hooks path: an option
        # outside these two sets is refused, never skipped.
        flag_options = {
            "--global", "--system", "--local", "--worktree",
            "--replace-all", "--add", "--unset", "--unset-all", "--rename-section", "--remove-section",
            "-e", "--edit", "--no-type", "--bool", "--int", "--bool-or-int", "--bool-or-str", "--path",
            "--expiry-date", "--fixed-value", "-z", "--null", "--includes", "--no-includes",
            "--all", "--regexp", "--show-names", "--no-show-names", "--append",
        }
        positionals: list[Word] = []
        subcommand_style = bool(args) and args[0].text in (
            "set", "unset", "get", "list", "rename-section", "remove-section",
        )
        rest = list(args)
        if subcommand_style:
            if args[0].text in ("get", "list"):
                return
            rest.pop(0)
        # The words before `--`, options, their values and positionals alike.
        before: list[Word] = []
        dashes = False
        # After `--` every word is a key or value: `git config -- core.hooksPath
        # --list` SETS the hooks path to `--list`. Words are taken off the
        # front, a value with its option: every pass takes a word, so no
        # mutant can make the loop spin.
        while rest:
            word = rest.pop(0)
            if word.text == "--" and not word.dynamic:
                dashes = True
                positionals.extend(rest)
                break
            before.append(word)
            if word.text in readers:
                return
            if word.text in value_options:
                if rest:
                    before.append(rest.pop(0))
                continue
            if word.text.startswith("-"):
                name, attached = word.text.partition("=")[0], "=" in word.text
                if word.dynamic or name not in (value_options if attached else flag_options):
                    raise Blocked(
                        f"git config {word.text!r} is an option this guard does not know, so what it writes cannot be verified. {HOOK_REMEDY}"
                    )
                continue
            positionals.append(word)
        if not positionals:
            return
        # `git config KEY` alone reads KEY: no value and only options that
        # select where to read (an unknown or abbreviated option may be a
        # write such as `--unset`, so it keeps the key judged).
        location_options = {
            "--global", "--local", "--system", "--worktree", "--file", "-f", "--blob",
            "--type", "--bool", "--int", "--bool-or-int", "--path", "--expiry-date",
            "--null", "-z", "--includes", "--no-includes", "--default",
        }
        options = [word.text for word in before if word.text.startswith("-")]
        # A lone computed word before `--` may itself be `--edit`.
        if not dashes and [word.could_be_flag() for word in positionals] == [True]:
            raise Blocked(f"a git config word computed at run time could be --edit. {HOOK_REMEDY}")
        if (
            not subcommand_style
            and not positionals[1:]
            and all(option.partition("=")[0] in location_options for option in options)
        ):
            return
        key = positionals[0]
        if key.dynamic:
            raise Blocked(f"git config with a computed key cannot be verified. {HOOK_REMEDY}")
        lowered = key.text.lower()
        if lowered == "core.hookspath":
            raise Blocked(f"changing core.hooksPath repoints the repository hooks. {HOOK_REMEDY}")
        if lowered.startswith("alias."):
            raise Blocked(f"a git alias can hide --no-verify or --force from this guard. {HOOK_REMEDY}")
        if lowered == "include.path" or (lowered.startswith("includeif.") and lowered.endswith(".path")):
            raise Blocked(f"an included config file can repoint the hooks unseen. {HOOK_REMEDY}")
        if REMOTE_PUSH_KEY.match(key.text):
            value = positionals[1] if positionals[1:] else None
            if value is not None and (value.dynamic or value.text.strip().startswith("+")):
                raise Blocked(f"a forcing '+' push refspec rewrites the remote on every push.\n{FORCE_REMEDY}")


PRINTF_DIRECTIVE = re.compile(r"%(.)", re.DOTALL)
PRINTF_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", "r": "\r", "a": "\a", "v": "\v", "f": "\f", "'": "'", '"': '"'}


def printf_unescape(text: str) -> str:
    """Decode printf's escapes as bash does: named ones, `\\xHH`, `\\uHHHH`,
    `\\UHHHHHHHH` and octal `\\NNN` (and `%b`'s `\\0NNN`), so `\\x2dn` is `-n`."""

    def decode(match: re.Match[str]) -> str:
        escape = match.group(1)
        if escape[0] in "xuU" and escape[1:]:
            code = int(escape[1:], 16)
            return chr(code) if code <= 0x10FFFF else "�"
        if escape[:1] in "01234567":  # an escape is never empty
            return chr(int(escape, 8) & 0xFF)
        return PRINTF_ESCAPES.get(escape, "\\" + escape)

    return re.sub(
        r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|0[0-7]{0,3}|[1-7][0-7]{0,2}|.)",
        decode,
        text,
        flags=re.DOTALL,
    )


def render_printf(words: list[str]) -> str | None:
    """What `printf WORDS` writes: the program a `printf … | bash` runs.

    The format is reused until the arguments run out, as printf does, so
    `printf '%s ' git push --force` writes `git push --force `. Only %s, %b,
    %d, %i and %% are rendered; any other directive (widths included) is
    None, and the caller refuses.
    """

    if words[:1] == ["--"]:
        words = words[1:]
    if not words:
        return ""
    if words[0] == "-v":
        return ""  # printf -v writes to a variable, not the pipe
    fmt, args = words[0], words[1:]
    if any(directive not in "sbdi%" for directive in PRINTF_DIRECTIVE.findall(fmt)):
        return None
    # Literal text and directives alternate. printf decodes escapes in the
    # format and in %b arguments only: a %s argument is written as it is, so
    # `printf '%s' 'echo \x27; git push -f #\x27'` writes the backslashes and
    # bash runs the push. Decoding it would turn them into quotes and hide it.
    pieces = PRINTF_DIRECTIVE.split(fmt)
    # The format is written once, and again while arguments are left: each
    # pass takes one argument per directive that takes one. Counting the
    # passes first leaves no loop for a mutant to keep running.
    taking = sum(piece in "sbdi" for piece in pieces[1::2])
    passes = -(-len(args) // taking) if taking and args else 1
    out: list[str] = []
    used = 0
    for _ in range(passes):
        for position, piece in enumerate(pieces):
            if not position % 2:
                out.append(printf_unescape(piece))
            elif piece in "sbdi":
                value = args[used] if used < len(args) else ""
                used += 1
                if piece in "di":
                    # bash converts: `%d` of `'x` writes 120, never the quote.
                    # Only a plain integer is rendered; anything else refuses.
                    if not value:
                        value = "0"
                    elif re.fullmatch(r"[ \t]*[+-]?\d+", value) is None:
                        return None
                    else:
                        value = str(int(value))
                out.append(printf_unescape(value) if piece in "b" else value)
            else:
                out.append("%")  # `%%`
    return "".join(out)


def git_read(args: list[str], cwd: str | None, git_dir: str | None) -> str | None:
    """Configuration git will act on, or None when it could not be read.

    A timeout, a crash or an error status is no answer: a guard reading "no alias" or "no forcing refspec" from a failed lookup
    would allow exactly what the lookup exists to find. `git config --get`'s
    status 1 means the key is unset, which is an answer. A directory that
    does not exist yet (made later in the same command) is read from its
    nearest existing ancestor: git finds a repository by walking up, so
    `mkdir plain; git -C plain publish` uses the enclosing repository's
    aliases.
    """

    # Up to the nearest existing ancestor, one step per part of the path at
    # most: the walk ends however its test reads, and stays put once there.
    for _ in cwd.split(os.sep) if cwd else ():
        if not os.path.isdir(cwd):
            cwd = os.path.dirname(cwd)
    prefix = [f"--git-dir={git_dir}"] if git_dir else []
    # The hook's input stays out of git's environment: over the platform's
    # exec cap git would not start, and the guard would refuse for want of
    # an answer.
    env = dict(os.environ)
    env.pop("HOOK_INPUT", None)
    try:
        result = subprocess.run(
            ["git", *prefix, *args],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=cwd or None,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 1 and args[:1] == ["config"]:
        return ""
    return None


def check(
    command: str, cwd: str | None, *, read_config: bool = True, paired_changes: Sequence[Any] = ()
) -> str | None:
    """The reason ``command`` must be refused, or None when it may run.
    ``paired_changes`` are the consumer's (config.PairedChange); none turns
    that rule off."""

    return analyse(command, cwd, read_config=read_config, paired_changes=paired_changes)[0]


def analyse(
    command: str, cwd: str | None, *, read_config: bool = True, paired_changes: Sequence[Any] = ()
) -> tuple[str | None, list[Expansion]]:
    """``check``'s reason, and the expansions the shell would make in the
    command's messages (the shell-expansion rule, judged by ``hook_main``)."""

    reason, analyzer = analysed(command, cwd, read_config=read_config, paired_changes=paired_changes)
    return reason, analyzer.expansions


def analysed(
    command: str,
    cwd: str | None,
    *,
    read_config: bool = True,
    paired_changes: Sequence[Any] = (),
    tolerate_detection: bool = False,
) -> tuple[str | None, Analyzer]:
    """``check``'s reason and the Analyzer that read the command, whose
    ``expansions`` and ``detection_failures`` the shell-expansion rule reads."""

    analyzer = Analyzer(
        cwd, read_config=read_config, paired_changes=paired_changes, tolerate_detection=tolerate_detection
    )
    try:
        analyzer.script(command, cwd)
    except Blocked as reason:
        return str(reason), analyzer
    return None, analyzer


# ---------------------------------------------------------------------------
# command_guard.py entry point.
# ---------------------------------------------------------------------------


def block(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def read_hook_input(raw: str) -> tuple[str, str]:
    """The Bash command from a PreToolUse payload and the directory its shell
    runs in; refuse anything malformed.

    The directory is the payload's ``cwd`` when it is absolute: hooks run from
    the main checkout, so a subagent's command in its own worktree would
    otherwise be judged against the wrong repository (bash_guard.py reads it
    the same way). Without one, the hook process's own directory.
    """

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        block("BLOCKED: malformed hook input (not JSON); refusing to run the command unchecked.")
    if not isinstance(data, dict):
        block("BLOCKED: malformed hook input (expected a JSON object).")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        block("BLOCKED: malformed hook input (tool_input is not an object).")
    command = tool_input.get("command", "")
    if not isinstance(command, str):
        block("BLOCKED: malformed hook input (command is not a string).")
    cwd = data.get("cwd")
    return command, cwd if isinstance(cwd, str) and os.path.isabs(cwd) else os.getcwd()


# The way out for a refusal that names none: what this guard can read is a
# git command written out plainly.
PLAIN_REMEDY = (
    "Run the git command as a plain command of its own, with literal words: no eval, "
    "`bash -c`, pipe into a shell or wrapper option around it, and nothing computed at run time."
)
REMEDIES = (HOOK_REMEDY, FORCE_REMEDY, AMBIGUOUS_REMEDY, PAIRED_REMEDY, "Write the flags literally")


def with_way_out(reason: str) -> str:
    """``reason``, ending in the way out when it names none of its own."""

    if any(remedy in reason for remedy in REMEDIES):
        return reason
    return f"{reason.rstrip('.')}. {PLAIN_REMEDY}"


def warning(message: str, refuses_from: str) -> str:
    """The PreToolUse answer that allows the call and puts ``message`` in
    front of the agent: one JSON object, the whole of stdout."""

    when = f"refuses from {refuses_from}" if refuses_from else "refuses after its trial"
    context = (
        f"kavach warning ({when}): {message} This call still runs while the rule is on trial: "
        "check the text it wrote and correct it."
    )
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}})


def hook_main(settings: Any = None, fired: Any = None) -> None:
    """command_guard.py's second check: the hook input is in ``HOOK_INPUT``,
    ``settings`` the consumer's config.Config (None: no paired changes, the
    shell-expansion rule warns).

    Always ends in SystemExit(0) or SystemExit(2); the entry blocks on any
    other end, an exception included. The paired-change rule is
    bash_guard.py's, whose index model the command-guard suite holds, except
    for commits moved by `env -C` (Analyzer.env_chdir_paired).

    The shell-expansion rule runs in the mode ``settings`` gives it: "refuse"
    blocks, "warn" allows with the warning (``warning``) on stdout. Any other
    refusal comes first. ``fired(rule, mode, message)``, when given, hears of
    each fire before the verdict, so the entry can log it.

    While it warns, the rule cannot stop a call by failing: an error in its
    detection (finding message values and what the shell expands in them,
    building its reason) allows the call and is reported to ``fired`` as a
    warning that names the error's type, so the trial's log shows it. Every
    other check fails closed as before, and so does the rule once it refuses.
    """

    paired = tuple(getattr(settings, "paired_changes", ()))
    mode = getattr(settings, "shell_expansion", "warn")
    refuses_from = getattr(settings, "shell_expansion_refuses_from", "")
    tolerate = mode not in {"refuse"}
    command, cwd = read_hook_input(os.environ.get("HOOK_INPUT", ""))
    if command.strip():
        reason, analyzer = analysed(command, cwd, paired_changes=paired, tolerate_detection=tolerate)
        if reason is not None:
            block(f"BLOCKED: {with_way_out(reason)}")
        failures = list(analyzer.detection_failures)
        message = None
        if analyzer.expansions:
            try:
                message = shell_expansion_message(analyzer.expansions)
            except Exception as error:
                if not tolerate:
                    raise
                failures.append(type(error).__name__)
        if failures and fired is not None:
            named = ", ".join(dict.fromkeys(failures))
            fired(
                SHELL_EXPANSION_RULE,
                mode,
                f"the shell-expansion check failed ({named}), so it did not judge this command; the call was allowed.",
            )
        if message is not None:
            if fired is not None:
                fired(SHELL_EXPANSION_RULE, mode, message)
            if mode in {"refuse"}:
                block(f"BLOCKED: {message}")
            print(warning(message, refuses_from))
    raise SystemExit(0)
