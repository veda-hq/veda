"""The shared deterministic shell/path boundary behind the Claude worktree guard.

``worktree_guard.py`` (beside this file) loads this module for its parsing and
checkout classification. It has no entry point of its own, and it reads no
settings file: what a consumer trusts (``trusted_request``) is handed in by
the caller, so the module imports and tests without any configuration.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import os
import pwd
import re
import shlex
import socket
import stat
import subprocess
import sys
from pathlib import Path, PurePath
from typing import Any, Mapping, NamedTuple, Optional, Protocol, Sequence


# Admission to this set means one thing: NO invocation of the command mutates
# anything -- no option and no operand can name a file it writes, and none
# changes system state. That is the whole test. `sort` and `uniq` are absent
# because `sort -o out` and `uniq in out` name an output; `hostname name` and
# `date -s` set state, and `date` earns a parser below rather than a place
# here. Membership is not "feels harmless": a command missing from this set is
# not refused outright, it falls through to operand analysis, and a command
# with no parser there fails closed with the misleading "mutation targets could
# not be resolved". That message, not a boundary hole, is what kept `date +%F`
# unusable from a worktree.
#
# A member is read-only whatever its words are, expansions
# included, so `find` (`-delete`), `rg` (`--pre`), `file` (`-C` compiles a
# magic file) and `printf` (`-v` assigns a variable, PATH among them) moved to
# parsers of their own in `segment_is_read_only`.
READ_COMMANDS = {
    "[",
    "[[",
    "basename",
    "cmp",
    "cut",
    "diff",
    "dirname",
    "grep",
    "head",
    "id",
    "jq",
    "ls",
    "nl",
    "printenv",
    # Process listings: sessions check for a quiet machine before a heavy
    # emulator run (`pgrep -fl qemu-system`). pkill stays unproven.
    "pgrep",
    "ps",
    "pwd",
    "readlink",
    "realpath",
    "rev",
    "seq",
    # macOS's Perl shasum: its GetOptions lists no option that writes, and it
    # opens its operands and a --check list read-only (read 2026-11-16).
    "shasum",
    "shellcheck",
    "sleep",
    "stat",
    "tail",
    "test",
    "tr",
    "true",
    "type",
    "uname",
    "uptime",
    "wc",
    "which",
    "whoami",
}
READ_GIT = {
    "blame",
    "diff",
    "diff-tree",
    "for-each-ref",
    "log",
    "ls-files",
    "merge-base",
    "rev-list",
    "rev-parse",
    "show",
    "show-ref",
    "status",
}
# The READ_GIT verbs (and `stash show`) whose -S and -G are the diff pickaxe,
# a value git takes attached (`-Sneedle`). Elsewhere -S is not that: blame's
# names a file, and the others have none.
GIT_PICKAXE_VERBS = frozenset({"diff", "diff-tree", "log", "rev-list", "show"})
# A READ_GIT verb's own flags, read for that verb alone. `merge-base`'s each
# print commits or set the exit status; `--fork-point` reads the reflog
# (veda#749).
GIT_VERB_FLAGS: dict[str, frozenset[str]] = {
    "merge-base": frozenset({"--is-ancestor", "--fork-point", "--octopus", "--independent"}),
}
SHELL_OPERATORS ={";", "&&", "||", "|", "|&", "&", "(", ")"}
SHELL_COMMAND_WRAPPERS = {
    "builtin",
    "command",
    "env",
    "exec",
    "nice",
    "noglob",
    "time",
}
SHELL_INTERPRETERS = {"bash", "dash", "ksh", "sh", "zsh"}
NON_SHELL_INLINE_INTERPRETERS = {
    "bun": {"e", "p"},
    "lua": {"e"},
    "node": {"e", "p"},
    "nodejs": {"e", "p"},
    "perl": {"e", "E"},
    "php": {"r"},
    "ruby": {"e"},
}
GENERIC_SCOPED_COMMANDS = {
    "bun",
    "bundle",
    "cargo",
    "cmake",
    "curl",
    "eslint",
    "gem",
    "gh",
    "go",
    "gradle",
    "java",
    "jest",
    "make",
    "mise",
    "mvn",
    "npm",
    "npx",
    "pnpm",
    "pod",
    "prettier",
    "rsync",
    "tar",
    "tsc",
    "turbo",
    "vitest",
    "yarn",
}
# These reviewed build/package runners intentionally execute repository code.
# This parser cannot see what their child processes write; it confines only the
# path operands declared on their command line, and only from an owned worktree.
#
# The toolchain managers -- `bundle`, `gem`, `mise`, `pod` -- belong HERE and
# not in READ_COMMANDS, and the difference is not a matter of degree.
# Membership above asserts that no invocation writes, so it short-circuits the
# worktree gate entirely; membership here asserts only that the command is a
# reviewed runner, and leaves the gate standing. `mise install` and
# `pod install` plainly write, so the first claim would be false for both. What
# being listed here buys them is narrower and is the whole fix: an executable
# absent from every set is treated as a possible interpreter by
# `has_inline_interpreter_program`, so its targets are unprovable and
# `mise --version` is refused with a message about mutation targets. Naming
# them makes their command lines parseable, which is what lets them run from an
# owned worktree with their declared path operands confined.
#
# mise pins Node, pnpm and Python; it replaced fnm, which is no longer
# listed, so an fnm command is refused again as an unknown executable.
# No mise subcommand earns a read-only parser the way `node --version` does:
# measured on 2026-11-08, the first command to read a config file (`ls`,
# `current`, `which`) records it under `~/.local/state/mise/tracked-configs`,
# `--version` refreshes a latest-version cache, and `ls-remote` a remote
# version cache. Each writes state outside any worktree, so each stays behind
# the worktree gate.
#
# State the limit of this set out loud, because it is easy to read the
# inline-interpreter refusals below as stronger than they are. A reviewed
# runner can invoke an interpreter as its OWN argument. Since #243 an inline
# program it hands one (`pnpm exec node -e`, `npx node -p`,
# `mise exec -- python3 -c`, or no script, read from standard input) is
# refused (`runner_runs_inline_program`), as the bare spelling is. A script
# file it runs (`pnpm exec node x.js`), or a `make` recipe, is not seen
# through. The refusals therefore constrain the inline spellings, not the
# capability; what bounds the capability is the worktree gate, which still
# applies to every command here.
READ_ONLY_COMMANDS = {"cat", "echo", "printf"}
READ_COMMANDS |= {"cat", "echo"}  # not printf, whose `-v` assigns
SHELL_CONTROL_WORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done"}
NAVIGATION_COMMANDS = {"cd", "pushd", "popd"}
ALL_OPERAND_MUTATORS = {
    "mkdir",
    "mkfifo",
    "mv",
    "rm",
    "rmdir",
    "touch",
    "unlink",
}
# The other mutators with a parser of their own here (`mutation_path_operands`).
PARSED_MUTATORS = {
    "adb", "chgrp", "chmod", "chown", "cp", "dd", "find", "git", "install",
    "kill", "ln", "sed", "tee", "truncate",
}


def git_environment() -> dict[str, str]:
    """Keep caller-supplied Git plumbing from redirecting repository checks.

    Dropping the `GIT_*` prefix covers every environment vector, the config
    injectors (`GIT_CONFIG`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT` and
    its key/value family) included. It deliberately stops there: unlike the
    throwaway fixtures in `test_boundary.py`, these commands inspect the
    REAL checkout, where the machine's configuration — `safe.directory`,
    `core.excludesfile` behind `status --untracked-files=all` — is part of the
    answer the guard is asked for. Nothing here creates a commit, so the
    fixture-teardown race that `hermetic_git_env` exists for cannot start here.
    """

    return {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }


def run_git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=git_environment(),
    )
    return result.stdout.strip() if result.returncode == 0 else None


# The probes `checkout_state` needs answered, in the order it needs them.
# `checkout_failure` walks the SAME tuple, which is the point of naming it: an
# earlier version of that function re-ran only the first probe, so a failure in
# any later one was reported as the first one's successful output.
#
# One rev-parse answers all three paths, one line each, and runs alongside the
# worktree listing: this guard gates every Bash, Edit and Write call, and each
# git start costs ~50-70 ms on a loaded host. The answers are
# git's own, unchanged; only the number and order of processes moved.
CHECKOUT_PROBES = (
    (
        "rev-parse", "--path-format=absolute",
        "--show-toplevel", "--git-dir", "--git-common-dir",
    ),
    ("worktree", "list", "--porcelain"),
)


def run_git_all(calls: list[tuple[Path, tuple[str, ...]]]) -> list[str | None]:
    """`run_git` for each (cwd, probe), all started before any is waited on."""

    started: list[subprocess.Popen[str]] = []
    try:
        for cwd, probe in calls:
            started.append(
                subprocess.Popen(
                    ["git", *probe],
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=git_environment(),
                )
            )
    except BaseException:
        # A launch that fails (no git, a vanished cwd) must not leave the
        # probes already started running unreaped; the error still propagates.
        for process in started:
            try:
                process.kill()
            except ProcessLookupError:
                pass  # already exited; communicate() still reaps it
            process.communicate()
        raise
    answers: list[str | None] = []
    for process in started:
        stdout, _ = process.communicate()
        answers.append(stdout.strip() if process.returncode == 0 else None)
    return answers


# The checkout, read from git's own files. Asking git costs two
# process starts on every Bash, Edit and Write call, one of them listing every
# worktree to read the first; the three facts the guard needs are written down
# where git keeps them. Every layout this reader does not model raises
# GitMustAnswer and the caller asks git, so a file answer is git's answer or
# none at all.
#
# Modelled, after git's discovery: from the physical cwd, each directory's
# `.git` is examined before stepping up, and the walk never steps onto another
# filesystem (`git_environment` drops GIT_DISCOVERY_ACROSS_FILESYSTEM and
# GIT_CEILING_DIRECTORIES, so git stops there too, as "not a git repository").
# A `.git` file names the git dir on its first line, relative to its own
# directory; the git dir's `commondir` names the common dir. The top level is
# the directory holding `.git`; the primary checkout, git's first worktree, is
# the common dir's parent.
#
# Asked of git instead: a symlinked or special `.git`; a directory holding a
# `HEAD` before any `.git` (it may itself be a git dir); a git dir without
# `HEAD`, or a common dir without `objects` and `refs`; a cwd inside a git dir;
# any path owned by another user (`safe.directory`); a common dir not named
# `.git` (bare repositories, submodules); and repository config that sets
# `core.worktree` or a true `core.bare`, includes other files, continues a
# line, or declares a format or extension this reader does not know.
#
# Accepted, checked: discovery reads `core.worktree` from the repository's own
# config files only. Set in a global config file it moves nothing (git 2.54,
# 2026-10-06), so global and system config are not read here.
class GitMustAnswer(Exception):
    """The files do not settle where this checkout is; git must answer."""


GIT_EXTENSIONS_READ = frozenset(
    {
        "compatobjectformat",
        "noop",
        "noop-v1",
        "objectformat",
        "partialclone",
        "preciousobjects",
        "refstorage",
        "relativeworktrees",
        "worktreeconfig",
    }
)
GIT_FILE_LIMIT = 1024 * 1024
FALSE_WORDS = {"false", "no", "off", "0"}


def read_git_file(path: Path) -> str | None:
    """A small text file git keeps, or None when it is absent."""

    try:
        status = path.stat()
        # A FIFO or device would block the read: only a regular file is read.
        if not stat.S_ISREG(status.st_mode):
            raise GitMustAnswer(f"{path} is not a regular file")
        if status.st_size > GIT_FILE_LIMIT:
            raise GitMustAnswer(f"{path} is larger than this reader reads")
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise GitMustAnswer(f"{path}: {error}") from error


def check_repository_config(path: Path) -> None:
    """Raise GitMustAnswer if this config can move the top level or the format.

    Section-aware on purpose: `extensions.worktreeConfig` and branch names
    contain "worktree", and only `core.worktree` moves the top level.
    """

    text = read_git_file(path)
    if text is None:
        return
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.endswith("\\"):
            raise GitMustAnswer(f"{path} continues a line")
        if line.startswith("["):
            header, closed, rest = line[1:].partition("]")
            if not closed:
                raise GitMustAnswer(f"{path} has an unclosed section header")
            if not header.strip():
                raise GitMustAnswer(f"{path} has an empty section header")
            # `[branch "x"]` -> branch, `[includeIf "..."]` -> includeif, and
            # the old `[core.sub]` spelling -> core (read as core: stricter).
            section = header.split()[0].partition('"')[0]
            section = section.partition(".")[0].lower()
            if section.startswith("include"):
                raise GitMustAnswer(f"{path} includes other config")
            # The section is set before the rest of the line is read, so a
            # comment after `]` (`[core] # x`) still leaves it core.
            line = rest.strip()
            if not line or line[0] in "#;":
                continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        value = value.partition("#")[0].partition(";")[0].strip().strip('"').lower()
        if section == "core" and key == "worktree":
            raise GitMustAnswer(f"{path} sets core.worktree")
        # A key with no `=` is git's true.
        if section == "core" and key == "bare" and value not in FALSE_WORDS:
            raise GitMustAnswer(f"{path} sets core.bare")
        if section == "core" and key == "repositoryformatversion" and value not in {"0", "1"}:
            raise GitMustAnswer(f"{path} declares format {value}")
        if section == "extensions" and key not in GIT_EXTENSIONS_READ:
            raise GitMustAnswer(f"{path} declares extensions.{key}")


def owned_by_this_user(path: Path) -> None:
    if path.stat().st_uid != os.geteuid():
        raise GitMustAnswer(f"{path} is owned by another user")


def found_checkout(start: Path, top: Path, dot_git: Path, is_file: bool) -> tuple[Path, Path, Path]:
    if is_file:
        text = read_git_file(dot_git) or ""
        first = text.partition("\n")[0].rstrip()
        if not first.startswith("gitdir: "):
            raise GitMustAnswer(f"{dot_git} does not name a git dir")
        git_dir = top / first.removeprefix("gitdir: ")
    else:
        git_dir = dot_git
    git_dir = git_dir.resolve(strict=True)
    pointer = read_git_file(git_dir / "commondir")
    if pointer is not None and not pointer.strip():
        raise GitMustAnswer(f"{git_dir}/commondir is empty")
    common = (git_dir / pointer.strip()).resolve(strict=True) if pointer else git_dir
    if not (git_dir / "HEAD").is_file():
        raise GitMustAnswer(f"{git_dir} has no HEAD")
    if not ((common / "objects").is_dir() and (common / "refs").is_dir()):
        raise GitMustAnswer(f"{common} is not a repository")
    if common.name != ".git":
        raise GitMustAnswer(f"{common} is not a checkout's .git")
    for path in (top, dot_git, git_dir, common):
        owned_by_this_user(path)
    if is_inside(start, git_dir) or is_inside(start, common):
        raise GitMustAnswer(f"{start} is inside a git dir")
    check_repository_config(common / "config")
    check_repository_config(common / "config.worktree")
    check_repository_config(git_dir / "config.worktree")
    return top, git_dir, common


def checkout_from_files(cwd: Path) -> tuple[Path, Path, Path] | None:
    """(top level, git dir, common dir) for `cwd`, or None outside any checkout.

    Raises GitMustAnswer for every layout the comment above hands to git.
    """

    try:
        start = cwd.resolve(strict=True)
        if not start.is_dir():
            raise GitMustAnswer(f"{start} is not a directory")
        device = start.stat().st_dev
        # Up to the root, and never onto another filesystem.
        for directory in (start, *start.parents):
            if directory.stat().st_dev != device:
                return None
            dot_git = directory / ".git"
            try:
                mode = dot_git.lstat().st_mode
            except FileNotFoundError:
                mode = None
            if mode is not None:
                if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
                    return found_checkout(start, directory, dot_git, stat.S_ISREG(mode))
                raise GitMustAnswer(f"{dot_git} is neither a file nor a directory")
            if os.path.lexists(directory / "HEAD"):
                raise GitMustAnswer(f"{directory} may itself be a git dir")
        return None
    except OSError as error:
        raise GitMustAnswer(str(error)) from error


def checkout_state(cwd: Path) -> tuple[Path, bool, Path] | None:
    try:
        found = checkout_from_files(cwd)
    except GitMustAnswer:
        return checkout_state_from_git(cwd)
    if found is None:
        return None
    top, git_dir, common = found
    return top, git_dir != common, common.parent


def checkout_state_from_git(cwd: Path) -> tuple[Path, bool, Path] | None:
    paths, listing = run_git_all([(cwd, probe) for probe in CHECKOUT_PROBES])
    if not paths or not listing:
        return None
    lines = paths.splitlines()
    # Exactly one non-empty line per path asked for; anything else (a path with
    # a newline in it, a git that answers differently) is not read as one.
    if len(lines) != 3 or not all(lines):
        return None
    root, git_dir, common = lines
    first = next(
        (
            line.removeprefix("worktree ")
            for line in listing.splitlines()
            if line.startswith("worktree ")
        ),
        "",
    )
    if not first:
        return None
    return (
        Path(root).resolve(),
        Path(git_dir).resolve() != Path(common).resolve(),
        Path(first).resolve(),
    )


def is_inside(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def is_session_target(target: Path, root: Path, primary: Path) -> bool:
    """Tracked edits stay local; a linked ``.local`` exposes shared documents.

    Besides the worktree itself, one directory outside it is a session target:
    the primary checkout's own ``.local`` (a real directory, not a symlink),
    and only when this worktree's ``.local`` is a symlink resolving to it.
    That is how documents shared across a repository's worktrees are linked
    into each one; a link aimed anywhere else exposes nothing.
    """
    target, root, primary = target.resolve(), root.resolve(), primary.resolve()
    if is_inside(target, root):
        return True
    shared = (primary / ".local").resolve()
    link = root / ".local"
    return (
        (primary / ".local").is_dir()
        and not (primary / ".local").is_symlink()
        and link.is_symlink()
        and link.resolve() == shared
        and is_inside(target, shared)
    )


def is_claude_managed(root: Path, primary: Path) -> bool:
    return is_inside(root.resolve(), (primary / ".claude" / "worktrees").resolve())


def owns_plain_checkout(
    own: Any, root: Path, environ: Mapping[str, str]
) -> bool:
    """Whether the plain (unlinked) checkout at ``root`` is this session's own.

    Only with the consumer's `worktree.ownCheckout`, only where the hook's own
    environment holds one of its values for every variable it names, and only
    for the checkout the session was started in (``CLAUDE_PROJECT_DIR``), so a
    session that changes directory into another clone gains nothing there. The
    environment is the hook's, which no tool call can change.
    """

    if own is None:
        return False
    if not all(environ.get(name) in values for name, values in own.env):
        return False
    project = environ.get("CLAUDE_PROJECT_DIR", "")
    if not project:
        return False
    try:
        return Path(project).resolve(strict=True) == root.resolve()
    except OSError:
        return False


def ownable_checkout(
    folder: Path, own: Any, environ: Mapping[str, str]
) -> Path | None:
    """The checkout holding ``folder`` when the worktree guard would take it as
    a session's own: a linked worktree under its repository's
    ``.claude/worktrees``, or the plain clone `worktree.ownCheckout` names.
    ``None`` for any other checkout, and for a folder in none."""

    state = checkout_state(folder)
    if state is None:
        return None
    root, linked, primary = state
    if linked:
        return root if is_claude_managed(root, primary) else None
    return root if owns_plain_checkout(own, root, environ) else None


# A Claude Code session id, as the PreToolUse payload's `session_id` carries
# it, and a desktop app session (`CLAUDE_CODE_HOST_SESSION_ID`). Each is
# matched whole before it names a folder, so neither can carry a `..` or a `/`.
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HOST_SESSION = re.compile(r"local_" + SESSION_ID.pattern)
# The desktop app's record of a session is a few hundred KB; past this it is
# not read.
RECORD_LIMIT = 8 * 1024 * 1024
# How much of a record `worktree_owners` reads before deciding whether to read
# it all.
RECORD_HEAD = 4096


def top_level_string(text: str, key: str) -> str | None:
    """The raw (still escaped) string value of ``key`` in the top-level
    object that ``text`` opens, when ``text`` holds it whole; else ``None``.

    ``text`` may be only a JSON document's start. A ``key`` inside a nested
    object or array, a value that is not a string, and one cut off by the end
    of ``text`` give ``None``, so a caller that reads on gives no false skip.
    """

    index = len(text) - len(text.lstrip())
    if not text.startswith("{", index):
        return None
    # Past the top-level `{`: depth 0 is that object's own level.
    index += 1
    depth = 0
    while index in range(len(text)):
        char = text[index]
        if char in "{[":
            depth += 1
        elif char in "}]":
            if not depth:
                return None
            depth -= 1
        elif text.startswith('"', index):
            end = string_end(text, index)
            if end is None:
                return None
            if not depth and text[index + 1 : end] == key:
                after = len(text) - len(text[end + 1 :].lstrip())
                if text.startswith(":", after):
                    value = len(text) - len(text[after + 1 :].lstrip())
                    if not text.startswith('"', value):
                        return None
                    close = string_end(text, value)
                    return None if close is None else text[value + 1 : close]
            index = end
        index += 1
    return None


# A string from its opening quote: any character but a quote or a backslash,
# or a backslash and the one character after it, then the closing quote.
QUOTED_STRING = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"', re.DOTALL)


def string_end(text: str, start: int) -> int | None:
    """The index of the quote closing the JSON string opened at ``start``,
    or ``None`` when ``text`` ends first."""

    match = QUOTED_STRING.match(text, start)
    return None if match is None else match.end(1)


def claude_app_root() -> Path:
    """The desktop app's support folder, where it keeps session notes."""

    return Path.home() / "Library" / "Application Support" / "Claude"


def session_record(app: Path, host: str) -> dict[str, Any] | None:
    """The desktop app's record of session ``host``, when exactly one is
    found (``claude-code-sessions/<account>/<org>/<host>.json``)."""

    found = list((app / "claude-code-sessions").glob(f"*/*/{host}.json"))
    if len(found) != 1:
        return None
    (path,) = found
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > RECORD_LIMIT:
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("sessionId") != host:
        return None
    return record


def recorded_folder(session_id: object, environ: Mapping[str, str]) -> Optional[Path]:
    """The folder the desktop app's record of this session names, or ``None``.

    The record counts only when the hook's environment names the app session
    (``CLAUDE_CODE_HOST_SESSION_ID``) and its ``cliSessionId`` is the payload's
    ``session_id``: the checks the side-session notes folders pass. Its
    ``worktreePath`` names the folder, or, where a record has none, its
    ``cwd``, the folder the session started in (``shellFolders``, not
    ``cwd``, follows the shell). The path counts only when it is absolute and
    a real directory, not a symlink. May raise; its callers do not."""

    host = environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return None
    if not HOST_SESSION.fullmatch(host):
        return None
    app = claude_app_root()
    if app.is_symlink():
        return None
    record = session_record(app, host)
    if record is None or record.get("cliSessionId") != session_id:
        return None
    named = record.get("worktreePath") or record.get("cwd")
    if not isinstance(named, str) or not named.startswith("/"):
        return None
    path = Path(named)
    if path.is_symlink() or not path.is_dir():
        return None
    return path


def session_worktree(session_id: object, own: Any, environ: Mapping[str, str]) -> Optional[Path]:
    """The worktree the desktop app records as this session's, or ``None``.

    The record's folder (``recorded_folder``) counts only when it is the root
    of a checkout a session can own (``ownable_checkout``), so a record naming
    ``/``, a subfolder or a main checkout names nothing. Never raises:
    anything that does not fit is ``None``, and the caller keeps its behaviour
    without a record."""

    try:
        path = recorded_folder(session_id, environ)
        if path is None:
            return None
        root = ownable_checkout(path, own, environ)
        # `samefile`, not an ordering a mutant could keep: the root is the
        # path or a folder above it.
        if root is None or not root.samefile(path):
            return None
        return root
    except Exception:
        return None


def session_main_checkout(session_id: object, own: Any, environ: Mapping[str, str]) -> Optional[Path]:
    """The main checkout the desktop app records as this session's, or
    ``None`` (veda#641).

    A scheduled task's record names the main checkout it started in: the task
    makes its own worktree later. The record's folder (``recorded_folder``)
    counts only when it is the root of a main (not linked) checkout that
    ``ownable_checkout`` does not take, so a record naming a worktree, a
    subfolder, ``/`` or the plain clone `worktree.ownCheckout` names gives
    ``None``. Never raises, as ``session_worktree`` does not."""

    try:
        path = recorded_folder(session_id, environ)
        if path is None:
            return None
        state = checkout_state(path)
        if state is None:
            return None
        root, linked, _primary = state
        if linked or not root.samefile(path):
            return None
        # What `ownable_checkout` takes of a main checkout: the plain clone
        # `worktree.ownCheckout` names.
        if owns_plain_checkout(own, root, environ):
            return None
        return root
    except Exception:
        return None


class OwnerScan(NamedTuple):
    """What ``worktree_owners`` found. ``owners`` is ``None`` when the scan
    as a whole failed, so the caller can tell that from "no owner";
    ``skipped`` counts the records it could not read (veda#588)."""

    owners: tuple[str, ...] | None
    skipped: int = 0
    # Why the whole scan failed, when it did.
    failure: str = ""


def worktree_owners(root: Path, host: str) -> OwnerScan:
    """The desktop app sessions, other than ``host``, whose record names
    ``root`` as their ``cwd`` and is not archived (veda#363).

    Every record is looked at, for each call whose shell is in a worktree
    that this session's record does not name: a subagent's ``agent-*``
    worktree or one the session made, as well as another session's. A
    session whose record names a main checkout (a scheduled task's) makes
    its own worktree, so the scan runs for each of its calls in one
    (veda#641). So only
    each record's head is read first (``RECORD_HEAD``): the app writes
    ``cwd`` third. A head whose top-level ``cwd`` is another folder is
    skipped. The whole record is read and parsed only when that ``cwd`` is
    the worktree, or when the head holds no complete top-level ``cwd`` and the
    text holds the worktree's folder name.

    A record that is a symlink, not a file or of the wrong shape names
    nobody. One that could name the worktree but is too large, or cannot be
    read, parsed or resolved (one the app is part way through writing, say),
    names nobody either, and is counted in ``skipped``. One whose head or text
    shows it cannot name the worktree is never parsed, so it is not counted. A missing or symlinked records folder, or any
    other error, fails the whole scan: ``owners`` is ``None`` and
    ``failure`` says why. Never raises, so the caller decides what a failure
    means (veda#588: it allows the call and logs a row)."""

    try:
        app = claude_app_root()
        sessions = app / "claude-code-sessions"
        if app.is_symlink() or sessions.is_symlink():
            return OwnerScan(None, failure="the app's records folder is a symlink")
        if not sessions.is_dir():
            return OwnerScan(None, failure="the app's records folder is missing")
        wanted = root.resolve()
        # The app writes JSON as JavaScript does, non-ASCII unescaped.
        needle = json.dumps(wanted.name, ensure_ascii=False)[1:-1]
        owners: list[str] = []
        skipped = 0
        for path in sorted(sessions.glob("*/*/local_*.json")):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as handle:
                    head = handle.read(RECORD_HEAD).decode("utf-8", errors="replace")
                raw = top_level_string(head, "cwd")
                if raw is not None:
                    named = json.loads(f'"{raw}"')
                    if not (
                        isinstance(named, str)
                        and named.startswith("/")
                        and Path(named).name == wanted.name
                        and Path(named).resolve() == wanted
                    ):
                        continue
                # Only a record that could name the worktree gets this far, so
                # only such a one counts as skipped (veda#588).
                if path.stat().st_size > RECORD_LIMIT:
                    skipped += 1
                    continue
                text = path.read_text(encoding="utf-8")
                if needle not in text:
                    continue
                record = json.loads(text)
                if not isinstance(record, dict):
                    continue
                name, cwd = record.get("sessionId"), record.get("cwd")
                if not isinstance(name, str) or not HOST_SESSION.fullmatch(name) or name == host:
                    continue
                if record.get("isArchived") is True:
                    continue
                if not isinstance(cwd, str) or not cwd.startswith("/"):
                    continue
                if Path(cwd).resolve() == wanted:
                    owners.append(name)
            except (OSError, ValueError, RecursionError, RuntimeError):
                # One record that cannot be read, parsed or resolved is
                # skipped, never the whole scan.
                skipped += 1
                continue
        return OwnerScan(tuple(dict.fromkeys(owners)), skipped)
    except Exception as error:
        return OwnerScan(None, failure=type(error).__name__)


def deny(message: str) -> None:
    print(f"BLOCKED: {message}", file=sys.stderr)
    raise SystemExit(2)


def run_git_result(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=git_environment(),
    )


def checkout_failure(cwd: Path) -> str:
    """Why `checkout_state` could not answer, in git's own words.

    `run_git` reports failure as None and drops stderr. That is right for the
    callers who treat "not a repository" as an ordinary answer, and wrong for a
    denial. When git fails for a reason that has nothing to do with worktrees
    -- an unaccepted Xcode licence on macOS exits 69 before git does any work,
    a corrupt index, an unreadable object store -- the session is told it
    cannot determine its repository checkout, reads that as an ownership
    problem, and goes looking for the wrong thing entirely. The real cause was
    on stderr the whole time.

    This re-runs the probes purely to quote them, on the denial path only, so no
    successful call pays for the diagnosis.

    It walks ALL of them and reports the FIRST that fails, naming it. Re-running
    only the first probe was the original bug and it recreated the very
    confusion this function exists to remove: when `--show-toplevel` succeeds
    and a later probe does not -- a corrupt `.git/worktrees`, an unreadable
    common dir -- falling back to stdout returned the resolved toplevel PATH,
    so the denial read "cannot determine this session's repository checkout:
    /repo/path" and presented a successful answer as the cause. Never report
    stdout as a failure reason; an empty answer counts as a failure here
    because `checkout_state` treats it as one.
    """

    for probe in CHECKOUT_PROBES:
        result = run_git_result(cwd, *probe)
        if result.returncode == 0 and result.stdout.strip():
            continue
        spelling = " ".join(probe)
        detail = result.stderr.strip().splitlines()
        if detail:
            return f"`git {spelling}` failed: {detail[0]}"
        return (
            f"`git {spelling}` exited {result.returncode} with no message"
            if result.returncode
            else f"`git {spelling}` answered nothing"
        )
    return (
        "every git probe answered on re-run, so the earlier failure did not "
        "reproduce; `git worktree list --porcelain` naming no worktree is the "
        "remaining way this can happen"
    )


class ShellWord(str):
    """Decoded shell text with per-character expansion protection.

    Keep ordinary string comparisons for command parsers, but preserve this
    metadata explicitly whenever extracting a path from an option value.
    Operators are syntax only when emitted outside quotes by the scanner.
    """

    protected: tuple[bool, ...]
    operator: bool
    quote_start: int | None

    def __new__(
        cls, value: str, protected: tuple[bool, ...], *, operator: bool = False,
        quote_start: int | None = None,
    ) -> ShellWord:
        word = super().__new__(cls, value)
        word.protected = protected
        word.operator = operator
        word.quote_start = quote_start
        return word


def shell_slice(word: str, start: int, end: int | None = None) -> str:
    value = word[start:end]
    if isinstance(word, ShellWord):
        return ShellWord(value, word.protected[start:end])
    return value


def shell_option_value(word: str) -> str:
    return shell_slice(word, word.index("=") + 1)


def shell_suffixed(word: str, suffix: str) -> str:
    """``word`` with literal ``suffix`` text after it, its quoting kept."""
    if isinstance(word, ShellWord):
        return ShellWord(word + suffix, (*word.protected, *(True,) * len(suffix)))
    return word + suffix


def has_dynamic_markers(word: str) -> bool:
    return any(
        character in "$`*?[{}"
        and (not isinstance(word, ShellWord) or not word.protected[index])
        for index, character in enumerate(word)
    )


def is_shell_operator(word: str) -> bool:
    return isinstance(word, ShellWord) and word.operator and word in SHELL_OPERATORS


# Characters that end an unquoted redirection target.
REDIRECTION_DELIMITERS = " \t\n;&|)"
# A target ends at one of them or at the end of the command.
TARGET_END = f"(?=[{re.escape(REDIRECTION_DELIMITERS)}]|\\Z)"
# A duplicated or closed descriptor (`&1`, `&-`), from after the `&`.
DESCRIPTOR_TARGET = re.compile(f"(?:[0-9]+|-){TARGET_END}")
# The null device, after any blanks.
NULL_TARGET = re.compile(f"[ \\t]*{re.escape(os.devnull)}{TARGET_END}")


def fd_prefix(text: list[str], protected: list[bool], quote_start: int | None) -> bool:
    """Whether the word scanned so far is an unquoted file-descriptor number."""

    return (
        bool(text)
        and quote_start is None
        and not any(protected)
        # ASCII only: str.isdigit() accepts `²`, which every shell reads as
        # an argument before the redirection.
        and re.fullmatch(r"[0-9]+", "".join(text)) is not None
    )


def redirection_end(command: str, start: int, *, duplicate: bool) -> int | None:
    """The end of a reviewed output redirection whose operator ends at ``start``.

    Two forms open no file in any checkout, so they contribute nothing to the
    mutation targets and are dropped from the words: duplicating or
    closing a descriptor (`2>&1`, `>&2`, `>&-`) and writing to /dev/null
    (`2>/dev/null`, `>>/dev/null`, `>|/dev/null`, `&>/dev/null`). Every other
    output target, a here-document and an output process substitution still
    fail closed: a file target is a write this scanner does not resolve. Input
    redirection is read in ``tokenize_command``.
    """

    index = start
    following = command[index : index + 1]
    if duplicate and following == "&":
        # `>&word` with a non-numeric word redirects both streams to a file.
        # bash, zsh and sh all read digits alone as a descriptor (a closed one
        # is "Bad file descriptor", never a file named after it). The move form
        # `>&3-` is not accepted: zsh, the Bash tool's shell here, writes a
        # file named `3-`.
        match = DESCRIPTOR_TARGET.match(command, index + 1)
        return None if match is None else match.end()
    if following in {">", "|"}:
        index += 1
    match = NULL_TARGET.match(command, index)
    return None if match is None else match.end()


def substitution_end(command: str, start: int) -> int | None:
    """Index of the `)` closing a `$(` or `<(` whose body starts at ``start``.

    Quotes, backslashes and nested parentheses are followed as bash and zsh
    follow them. Anything whose end those shells could place differently is
    refused rather than guessed: backticks, `$'` and `$"` quoting, here
    documents, `case` (its patterns end in a bare `)`) and comments.
    """

    depth = 0
    index = start
    quote = ""
    word_start = True
    while index < len(command):
        character = command[index]
        following = command[index + 1 : index + 2]
        if quote == "'":
            if character == "'":
                quote = ""
            index += len(character)
            continue
        if character == "\\":
            index += 2
            word_start = False
            continue
        if character == "`":
            return None
        if character == "$" and following in {"'", '"'} and not quote:
            return None
        if character == "$" and following == "(":
            end = substitution_end(command, index + 2)
            if end is None:
                return None
            # On past its `)`.
            index = end
            index += 1
            word_start = False
            continue
        # A single quote was read above, so this is a double quote.
        if quote:
            if character == '"':
                quote = ""
            index += len(character)
            continue
        if character in {"'", '"'}:
            quote = character
            word_start = False
            index += 1
            continue
        if character == "#" and word_start:
            return None
        if character == "<" and following == "<":
            return None
        if word_start and command.startswith("case", index) and (
            command[index + 4 : index + 5] in {"", " ", "\t", "\n", ";"}
        ):
            return None
        if character == "(":
            depth += 1
        elif character == ")":
            if not depth:
                return index
            depth -= 1
        word_start = character in " \t\n;&|()"
        index += len(character)
    return None


# The commands whose output can never begin with `-` or hold a blank, a glob
# or a quote: object names and ref names (git refuses a ref name starting with
# `-` or holding `..`, a blank, `*`, `?` or `[`). Their substitution stands for
# a plain word, so `git log $(git merge-base HEAD main)..HEAD` reads like the
# same command with the hash typed out. An argument that is not a literal
# revision (no option but these) makes the output unknown again.
OPTION_FREE_GIT = {"rev-parse", "merge-base"}
OPTION_FREE_FLAGS = {"--verify", "--short", "-q", "--quiet", "--abbrev-ref", "--symbolic-full-name"}
REVISION_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/@^~{}:-]*")


def substitution_is_option_free(body: str) -> bool:
    """Whether a read-only substitution prints only object or ref names."""

    segments = split_commands(body)
    if segments is None or len(segments) != 1:
        return False
    (words,) = segments
    if len(words) < 3:
        return False
    program, subcommand, *arguments = words
    if program != "git" or subcommand not in OPTION_FREE_GIT:
        return False
    for word in arguments:
        if has_dynamic_markers(word):
            return False
        if word in OPTION_FREE_FLAGS or re.fullmatch(r"--short=[0-9]{1,2}", word):
            continue
        if REVISION_WORD.fullmatch(word) is None:
            return False
    return True


# Any run of line continuations, none included: it always matches.
LINE_CONTINUATIONS = re.compile(r"(?:\\\n)*")
# A comment, from its `#` to the end of its line.
COMMENT = re.compile(r"#[^\n]*")
# `<&N` or `<&-`: an input descriptor duplicated or closed, which opens no file.
INPUT_DUPLICATE = re.compile("<&" + DESCRIPTOR_TARGET.pattern)
# A newline ends a command as `;` does.
NEWLINE_OPERATOR = {"\n": ";"}


# What a read-only substitution leaves in the word: an object name when its
# output is option-free, otherwise an expansion this parser cannot read.
OPTION_FREE_STAND_IN = "0" * 40
SUBSTITUTION_DEPTH_LIMIT = 8


def tokenize_command(command: str, depth: int = 0) -> list[str] | None:
    """Scan the reviewed shell subset without evaluating any expansions.

    Reject redirections other than the reviewed ones in ``redirection_end``
    and the input forms below, and unsupported quoting, rather than guessing
    their effects. Nested shell programs are scanned afresh.

    A command substitution `$(...)` or an input process substitution `<(...)`
    is admitted only when its body is itself read-only (``shell_is_read_only``):
    it then writes nothing, and the word it sits in is an expansion whose value
    is unknown (the `$` stays unprotected, so ``has_dynamic_markers`` sees it)
    or, for `<(...)`, the `/dev/fd` path bash passes. A body that may write
    makes the whole command unresolved, as before.

    Input redirection opens a file for reading only, so `< file`, `N< file`,
    `<<< word`, `<&N` and `<&-` drop their target. `<<` (a here document) and
    `<>` (which creates its file) stay unresolved.
    """
    if "\0" in command or depth > SUBSTITUTION_DEPTH_LIMIT:
        return None
    tokens: list[str] = []
    text: list[str] = []
    protected: list[bool] = []
    quote = ""
    quote_start: int | None = None
    started = False
    drop_next = False
    index = 0

    def finish() -> None:
        nonlocal started, quote_start, drop_next
        if started:
            if drop_next:
                drop_next = False
            else:
                tokens.append(ShellWord("".join(text), tuple(protected), quote_start=quote_start))
        text.clear()
        protected.clear()
        started = False
        quote_start = None

    def substituted(body_start: int, quoted: bool, process: bool) -> int | None:
        """Admit one read-only substitution into the current word."""
        nonlocal started
        end = substitution_end(command, body_start)
        if end is None:
            return None
        body = command[body_start:end]
        if not shell_is_read_only(body, depth=depth + 1):
            return None
        if process:
            stand_in = "/dev/fd/63"
            guards = [True] * len(stand_in)
        elif substitution_is_option_free(body):
            stand_in = OPTION_FREE_STAND_IN
            guards = [True] * len(stand_in)
        else:
            stand_in = "$(" + body + ")"
            guards = [False] + [quoted] * (len(stand_in) - 1)
        text.extend(stand_in)
        protected.extend(guards)
        started = True
        # On past its `)`.
        end += 1
        return end

    while index in range(len(command)):
        character = command[index]
        following = command[index + 1 : index + 2]
        if quote == "'":
            if character == "'":
                quote = ""
            else:
                text.append(character)
                protected.append(True)
            index += len(character)
            continue
        if character == "\\":
            if not following:
                return None
            if following == "\n":
                index += 2
                continue
            if not quote or following in '$`"\\':
                if quote_start is None:
                    quote_start = len(text)
                text.append(following)
                protected.append(True)
                started = True
                index += 2
                continue
            # In double quotes a backslash before other characters is literal.
            text.append(character)
            protected.append(True)
            index += len(character)
            continue
        # Line continuations can join a dollar to substitution/quote syntax.
        # Inspect the effective next character without rewriting literal text.
        continuation = LINE_CONTINUATIONS.match(command, index + 1)
        lookahead = continuation.end()
        effective_next = command[lookahead : lookahead + 1]
        if character == "`" or (
            character == "$" and effective_next == "(" and continuation.group()
        ):
            return None
        if character == "$" and following == "(":
            if command[index + 2 : index + 3] == "(":
                # `$((...))` is arithmetic, which may assign; still unproven.
                return None
            # A single quote was read above: `quote` is none or a double quote.
            resumed = substituted(index + 2, quoted=bool(quote), process=False)
            if resumed is None:
                return None
            index = resumed
            continue
        if not quote and character == "$" and effective_next in {"'", '"'}:
            return None
        if quote:  # a double quote
            if character == '"':
                quote = ""
            else:
                text.append(character)
                protected.append(character != "$")
            index += len(character)
            continue
        if character in {"'", '"'}:
            if quote_start is None:
                quote_start = len(text)
            quote = character
            started = True
        elif character in " \t":
            finish()
        elif character == "#" and not started:
            index = COMMENT.match(command, index).end()
            continue
        elif character == ">" or (character == "&" and following == ">"):
            # `>` may follow a descriptor and duplicate one; `&>` does neither.
            plain = command.startswith(">", index)
            if drop_next and not started:
                return None
            if plain and fd_prefix(text, protected, quote_start):
                # `2>`: an unquoted all-digit word right before `>` is the
                # descriptor, not an argument.
                text.clear()
                protected.clear()
                started = False
                quote_start = None
            else:
                finish()
            end = redirection_end(
                command, index + (1 if plain else 2),
                duplicate=plain,
            )
            if end is None:
                return None
            index = end
            continue
        elif character == "<" and following == "(":
            # `< <(cmd)`: the substitution is the input redirection's target.
            resumed = substituted(index + 2, quoted=bool(quote), process=True)
            if resumed is None:
                return None
            index = resumed
            continue
        elif character == "<":
            if drop_next and not started:
                return None
            if fd_prefix(text, protected, quote_start):
                # `2<file`: the digits are the descriptor, not an argument.
                text.clear()
                protected.clear()
                started = False
                quote_start = None
            else:
                finish()
            rest = command[index + 1 :]
            if rest.startswith("<<"):
                # `<<< word`: the word is the input, as with `< file`.
                index += 3
            elif rest.startswith(("<", ">")):
                return None
            elif rest.startswith("&"):
                match = INPUT_DUPLICATE.match(command, index)
                if match is None:
                    return None
                index = match.end()
                continue
            else:
                index += 1
            drop_next = True
            continue
        elif character in ";&|()\n":
            if drop_next and not started:
                return None
            finish()
            operator = NEWLINE_OPERATOR.get(character, character)
            if character + following in {"&&", "||", "|&"}:
                operator += following
                index += 1
            elif character + following in {";;", ";&"}:
                return None
            tokens.append(ShellWord(operator, (False,) * len(operator), operator=True))
        else:
            text.append(character)
            protected.append(False)
            started = True
        index += len(character)
    if quote:
        return None
    finish()
    if drop_next:
        return None
    return tokens


def split_commands(command: str, depth: int = 0) -> list[list[str]] | None:
    tokens = tokenize_command(command, depth)
    if tokens is None:
        return None
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if is_shell_operator(token):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def effective_segment(words: list[str]) -> tuple[list[str], bool, bool] | None:
    """Return the command plus wrapper and executable-lookup metadata."""

    index = 0
    wrapped = False
    lookup_modified = False
    assignments_allowed = True
    # Every pass takes one word or more, so the passes never run short.
    for _ in words:
        if index not in range(len(words)):
            return words[index:], wrapped, lookup_modified
        name = os.path.basename(words[index])
        if words[index] != name and (
            name in SHELL_CONTROL_WORDS
            or name in SHELL_COMMAND_WRAPPERS
            or name == "!"
        ):
            # Wrapper and control semantics belong only to the reviewed bare
            # shell token. A path-qualified lookalike is arbitrary executable
            # code and must not be stripped before executable validation.
            return None
        if name in {*SHELL_CONTROL_WORDS, "!", "noglob"}:
            if wrapped or (
                isinstance(words[index], ShellWord)
                and words[index].quote_start is not None
            ):
                # These words are shell syntax only in an unquoted prefix.
                # After an executable wrapper they instead name a program.
                return None
            if name in SHELL_CONTROL_WORDS:
                index += 1
                continue
        if name in {*SHELL_COMMAND_WRAPPERS, "!"}:
            assignments_allowed = False
        assignment = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=.*", words[index])
        if assignment:
            word = words[index]
            if (
                not assignments_allowed or (
                    isinstance(word, ShellWord)
                    and word.quote_start is not None
                    and word.quote_start <= word.index("=")
                )
            ):
                # Quoting in the name or equals sign makes this an executable
                # word, even when the quoted fragment is empty.
                return None
            wrapped = True
            lookup_modified = lookup_modified or assignment.group(1) == "PATH"
            index += 1
            continue
        if name == "!":
            wrapped = True
            index += 1
            continue
        if name == "command":
            wrapped = True
            index += 1
            if index in range(len(words)) and words[index] in {"-v", "-V"}:
                return ["true"], False, lookup_modified
            for option in words[index:]:
                if option == "-p":
                    lookup_modified = True
                elif option != "--":
                    break
                index += 1
            continue
        if name == "env":
            wrapped = True
            index += 1
            options = iter(words[index:])
            for option in options:
                if option in {"-u", "--unset"}:
                    unset = next(options, None)
                    if unset is None:
                        return None
                    lookup_modified = lookup_modified or unset == "PATH"
                    index += 2
                    continue
                if option in {"-i", "--ignore-environment"}:
                    lookup_modified = True
                    index += 1
                    continue
                if option == "--":
                    index += 1
                    continue
                if option.startswith("--unset="):
                    lookup_modified = (
                        lookup_modified or option.split("=", 1)[1] == "PATH"
                    )
                    index += 1
                    continue
                assignment = re.fullmatch(
                    r"([A-Za-z_][A-Za-z0-9_]*)=.*", option
                )
                if assignment:
                    lookup_modified = (
                        lookup_modified or assignment.group(1) == "PATH"
                    )
                    index += 1
                    continue
                # Any other option is refused: `-C`/`--chdir` moves the command
                # and `-S`/`--split-string` hides one.
                if option.startswith("-"):
                    return None
                break
            continue
        if name == "exec":
            wrapped = True
            index += 1
            options = iter(words[index:])
            for option in options:
                if option == "-a":
                    if next(options, None) is None:
                        return None
                    index += 2
                    continue
                if option in {"-c", "-l", "--"}:
                    lookup_modified = lookup_modified or option == "-c"
                    index += 1
                    continue
                if option.startswith("-"):
                    return None
                break
            continue
        if name == "time":
            wrapped = True
            index += 1
            for option in words[index:]:
                if option in {"-p", "--"}:
                    index += 1
                    continue
                if option.startswith("-"):
                    return None
                break
            continue
        if name == "nice":
            wrapped = True
            index += 1
            options = iter(words[index:])
            for option in options:
                if option == "--":
                    index += 1
                    break
                if option in {"-n", "--adjustment"}:
                    adjustment = next(options, None)
                    if adjustment is None or re.fullmatch(r"[+-]?\d+", adjustment) is None:
                        return None
                    index += 2
                    continue
                if option.startswith("--adjustment="):
                    if re.fullmatch(r"[+-]?\d+", option.partition("=")[2]) is None:
                        return None
                    index += 1
                    continue
                if re.fullmatch(r"-\d+", option):
                    index += 1
                    continue
                if option.startswith(("-", "+")):
                    return None
                break
            continue
        if name in {"builtin", "noglob"}:
            wrapped = True
            index += 1
            if index in range(len(words)) and words[index] == "--":
                index += 1
            continue
        return words[index:], wrapped, lookup_modified
    return words[index:], wrapped, lookup_modified


def contains_nested_git_c(words: list[str]) -> bool:
    """Whether a `git` after the first word has a `-C` somewhere after it."""

    _program, *arguments = words
    # From the end: a `git` with a `-C` already seen is one.
    c_seen = False
    for word in reversed(arguments):
        if word == "-C":
            c_seen = True
        elif c_seen and os.path.basename(word) == "git":
            return True
    return False


def git_is_read_only(words: list[str]) -> bool:
    _program, *arguments = words
    if any(
        word in {"-c", "--config-env"}
        or word.startswith("--config-env=")
        for word in arguments
    ):
        return False
    index, _target = git_command(words, None)
    if index is None:
        return False
    if index not in range(len(words)):
        return True
    verb = words[index]
    args = words[index + 1 :]
    if verb == "branch":
        return branch_is_read_only(args)
    if verb == "remote":
        return remote_is_read_only(args)
    if verb == "tag":
        return tag_is_read_only(args)
    if verb == "stash" and args[:1] in (["list"], ["show"]):
        # Only push, pop, apply, drop, clear, store and create change state;
        # list and show take log and diff options, read like those.
        return git_inspection_outputs([*words[:index], *words[index + 1 :]], index) == []
    if verb in READ_GIT:
        return git_inspection_outputs(words, index) == []
    if verb in GIT_LISTING_OPTIONS:
        return git_globals_are_inert(words, index) and git_options_are_listed(
            args, *GIT_LISTING_OPTIONS[verb]
        )
    if verb == "config":
        return git_globals_are_inert(words, index) and git_config_is_read(args)
    return (
        verb == "worktree"
        and bool(args)
        and args[0] == "list"
    )


def git_globals_are_inert(words: list[str], command_index: int) -> bool:
    """Only `-C` and the reviewed display switches come before the subcommand."""

    options = iter(words[1:command_index])
    for option in options:
        if option == "-C":
            next(options, None)  # its folder
        elif option not in {"--no-pager", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"}:
            return False
    return True


# The options of a `git config` read other than the readers
# (GIT_CONFIG_READERS): where to read, how to type the value and what to
# show with it. None of them writes. Exact names only: git takes a unique
# prefix of a long option, and `--unset` and `--edit` are words away.
GIT_CONFIG_READ_FLAGS = frozenset({
    "--global", "--system", "--local", "--worktree", "--includes", "--no-includes",
    "--no-type", "--bool", "--int", "--bool-or-int", "--bool-or-str", "--path", "--expiry-date",
    "--all", "--regexp", "--fixed-value", "--null", "-z", "--name-only",
    "--show-names", "--no-show-names", "--show-origin", "--show-scope",
})
GIT_CONFIG_READ_VALUES = frozenset({
    "--file", "-f", "--blob", "--type", "-t", "--default", "--value", "--url",
})


def git_config_is_read(args: list[str]) -> bool:
    """Whether `git config <args>` only reads, wherever it runs (veda#436).

    A read is the `get` or `list` subcommand, a reader option (`--get`,
    `--get-all`, `--get-regexp`, `--list` ...), or one lone key, with every
    other word an option of GIT_CONFIG_READ_FLAGS or GIT_CONFIG_READ_VALUES
    or a key or pattern. Anything else is no read: a writer (`--unset`,
    `--add`, `--edit`, `set`), a second word after a lone key (`key value`),
    `--` (after it, `--list` is a value), an abbreviation or short cluster,
    and a word the shell computes, which could be any of those.
    """

    if any(has_dynamic_markers(word) for word in args):
        return False
    subcommand = bool(args) and args[0] in GIT_CONFIG_SUBCOMMANDS
    if subcommand and args[0] not in {"get", "list"}:
        return False
    reads = subcommand
    positionals = 0
    # A `get` or `list` subcommand counts as a positional below, which
    # changes nothing: `reads` already holds.
    words = iter(args)
    for word in words:
        name, equals, _value = word.partition("=")
        if word in GIT_CONFIG_READERS:
            reads = True
        elif word in GIT_CONFIG_READ_FLAGS:
            continue
        elif word in GIT_CONFIG_READ_VALUES:
            value = next(words, None)
            if value is None or value.startswith("-"):
                return False
        elif word.startswith("--") and equals and name in GIT_CONFIG_READ_VALUES:
            continue
        elif word.startswith("-"):
            return False
        else:
            positionals += 1
    return reads or positionals == 1


# Git subcommands that list or search what a repository holds, and write
# nothing: (short flags, short options taking a value, long flags, long
# options taking a value, long options whose value is optional). Exact names
# only, since git takes an abbreviation of a long option (`--open` for
# --open-files-in-pager). Left out on purpose: `grep -O` and
# `--open-files-in-pager`, which run a program on the matches, and
# `--textconv` and `--filters`, which run the repository's configured
# drivers. `-c` alone is refused before these tables, as git's `-c <config>`.
GIT_LISTING_OPTIONS: dict[str, tuple[str, str, frozenset[str], frozenset[str], frozenset[str]]] = {
    "grep": (
        "aiIvwrhHnlLzcopWFEGPq",
        "efABCm",
        frozenset({
            "--cached", "--no-index", "--index", "--recursive", "--no-recursive",
            "--untracked", "--exclude-standard",
            "--no-exclude-standard", "--recurse-submodules", "--text",
            "--no-textconv", "--ignore-case", "--word-regexp", "--invert-match",
            "--full-name", "--extended-regexp", "--basic-regexp", "--fixed-strings",
            "--perl-regexp", "--line-number", "--column", "--files-with-matches",
            "--name-only", "--files-without-match", "--null", "--only-matching",
            "--count", "--no-color", "--break", "--heading", "--show-function",
            "--function-context", "--and", "--or", "--not", "--all-match", "--quiet",
        }),
        frozenset({
            "--max-depth", "--threads", "--context", "--after-context",
            "--before-context", "--max-count",
        }),
        frozenset({"--color"}),
    ),
    "ls-tree": (
        "drtlz",
        "",
        frozenset({
            "--long", "--name-only", "--name-status", "--object-only",
            "--full-name", "--full-tree",
        }),
        frozenset({"--format"}),
        frozenset({"--abbrev"}),
    ),
    "cat-file": (
        "tsepZ",
        "",
        frozenset({
            "--batch-all-objects", "--buffer", "--follow-symlinks", "--unordered",
            "--allow-unknown-type", "--mailmap", "--no-mailmap", "--use-mailmap",
            "--no-use-mailmap",
        }),
        frozenset(),
        frozenset({"--batch", "--batch-check", "--batch-command"}),
    ),
}


def git_options_are_listed(
    args: list[str],
    short: str,
    short_values: str,
    long: frozenset[str],
    long_values: frozenset[str],
    long_optional: frozenset[str],
) -> bool:
    """Every option before `--` is one of the subcommand's listed ones.

    A short cluster (`-niE`) may end in one option that takes a value,
    attached or as the next word; a bare number (`-3`) is grep's context.
    Words that are not options (patterns, revisions, paths) read nothing but
    the repository. Unknown options fail closed.
    """

    words = iter(args)
    for word in words:
        if word == "--":
            return True
        if word.startswith("--"):
            name, equals, _value = word.partition("=")
            if name in long and not equals or name in long_optional:
                continue
            if name in long_values:
                if not equals and next(words, None) is None:
                    return False
                continue
            return False
        # A word that is not an option reads nothing; `-` alone has no
        # letters below, so it passes too.
        if not word.startswith("-"):
            continue
        letters = word[1:]
        if letters.isdigit() and "C" in short_values:
            continue
        for position, letter in enumerate(letters):
            if letter in short_values:
                # The value is the rest of the word, or the next word.
                if not letters[position + 1 :] and next(words, None) is None:
                    return False
                break
            if letter not in short:
                return False
    return True


def git_inspection_outputs(words: list[str], command_index: int) -> list[str] | None:
    """Classify reviewed inspection flags and collect every explicit output.

    Unknown options fail closed, including Git's abbreviated long options.
    A pathspec after -- is data, even when it looks like an unsafe option.
    """
    if not git_globals_are_inert(words, command_index):
        return None
    # Exact names only: never accept --out as an abbreviation of --output.
    flags = {
        "--all", "--binary", "--cached", "--check", "--count", "--compact-summary",
        "--date-order", "--decorate", "--exit-code", "--first-parent", "--follow",
        "--full-history", "--full-index", "--graph", "--header", "--left-right",
        "--name-only", "--name-status", "--no-abbrev", "--no-color", "--no-decorate",
        # Negates the revisions after it (`HEAD --not origin/main`); names no file.
        "--not",
        "--no-ext-diff", "--no-merges", "--no-patch", "--no-renames", "--no-textconv",
        "--numstat", "--objects", "--oneline", "--parents", "--patch", "--porcelain",
        "--quiet", "--raw", "--relative", "--reverse", "--short", "--shortstat",
        "--show-toplevel", "--git-dir", "--git-common-dir", "--show-prefix",
        "--is-inside-work-tree", "--is-bare-repository", "--symbolic-full-name",
        "--abbrev-ref", "--verify", "--staged", "--stat", "--summary", "--topo-order",
        "--unmerged", "--deleted", "--modified", "--others", "--exclude-standard",
        "--recurse-submodules", "--text", "--ignore-all-space", "--ignore-space-change",
        # `git status` display options; none names an output.
        "--branch", "--ahead-behind", "--no-ahead-behind", "--show-stash",
        "--untracked-files",
        # Pickaxe switches: which matches -S and -G count, and what is shown.
        "--pickaxe-all", "--pickaxe-regex",
        # git 2.54's log and show options that choose commits, or how they
        # and their diffs are shown, and name no file (veda#404). Each one
        # was run as `git log -1` and `git show` here. Those with an
        # optional value take it attached (`--notes=<ref>`), as git does;
        # `--min-parents`/`--max-parents` take only that form. Left out:
        # `--ext-diff`, `--textconv` and `--show-signature`, which run
        # programs; `--remerge-diff` and `--diff-merges` (`remerge`), which
        # write objects; and `--output`, read above as a write.
        "--regexp-ignore-case", "--extended-regexp", "--fixed-strings", "--perl-regexp",
        "--basic-regexp", "--all-match", "--invert-grep", "--merges", "--min-parents",
        "--max-parents", "--no-min-parents", "--no-max-parents", "--exclude-first-parent-only",
        "--branches", "--tags", "--remotes", "--reflog", "--alternate-refs",
        "--single-worktree", "--ignore-missing", "--cherry-mark", "--cherry-pick",
        "--left-only", "--right-only", "--cherry", "--walk-reflogs", "--boundary",
        "--simplify-by-decoration", "--ancestry-path", "--dense", "--sparse",
        "--simplify-merges", "--show-pulls", "--no-walk", "--do-walk", "--author-date-order",
        "--abbrev-commit", "--no-abbrev-commit", "--expand-tabs", "--no-expand-tabs",
        "--notes", "--no-notes", "--show-notes", "--relative-date", "--log-size", "--source",
        "--use-mailmap", "--mailmap", "--no-mailmap", "--no-use-mailmap", "--full-diff",
        "--clear-decorations", "--show-linear-break", "--cc", "--dd", "--no-diff-merges",
        "--combined-all-paths", "--word-diff", "--color-words", "--color-moved",
        "--no-color-moved", "--ignore-blank-lines", "--ignore-cr-at-eol",
        "--ignore-space-at-eol", "--minimal", "--patience", "--histogram",
        "--indent-heuristic", "--no-indent-heuristic", "--function-context", "--dirstat",
        "--cumulative", "--dirstat-by-file", "--patch-with-stat", "--patch-with-raw",
        "--submodule", "--no-prefix", "--default-prefix", "--irreversible-delete",
        "--break-rewrites", "--find-copies-harder", "--rename-empty", "--no-rename-empty",
        "--ignore-submodules", "--ita-invisible-in-index", "--ita-visible-in-index",
        "--no-relative",
    }
    values = {
        "--abbrev", "--author", "--before", "--after", "--since", "--until",
        "--color", "--date", "--decorate", "--diff-filter", "--diff-algorithm",
        "--format", "--pretty", "--grep", "--max-count", "--skip", "--sort",
        "--path-format", "--unified", "--find-renames", "--find-copies",
        "--output-indicator-new", "--output-indicator-old", "--output-indicator-context",
        # git 2.54's, as above: each one's value is a name, a pattern or a
        # number, never a file.
        "--committer", "--encoding", "--glob", "--exclude", "--exclude-hidden",
        "--grep-reflog", "--decorate-refs", "--decorate-refs-exclude", "--word-diff-regex",
        "--color-moved-ws", "--anchored", "--src-prefix", "--dst-prefix", "--line-prefix",
        "--skip-to", "--rotate-to", "--inter-hunk-context", "--ws-error-highlight",
        "--since-as-filter", "--stat-width", "--stat-name-width", "--stat-count",
        "--stat-graph-width", "--max-age", "--min-age",
    }
    outputs: list[str] = []
    verb, *rest = words[command_index:]
    flags |= GIT_VERB_FLAGS.get(verb, frozenset())
    options = iter(rest)
    for option in options:
        if option == "--":
            break
        if option == "--output" or option.startswith("--output="):
            if "=" in option:
                value = shell_option_value(option)
            else:
                value = next(options, None)
                if value is None:
                    return None
            if not value or value.startswith("-"):
                return None
            outputs.append(value)
        elif option in flags:
            pass
        elif option in values or option in {"-n", "-L", "-S", "-G", "-O"}:
            value = next(options, None)
            if value is None or value.startswith("-"):
                return None
        elif "=" in option and option.partition("=")[0] in values | flags:
            pass
        elif option[:2] in {"-S", "-G"} and verb in GIT_PICKAXE_VERBS:
            # `-S<string>`, `-G<regex>`: git reads the rest of the word as
            # the pickaxe, whatever it spells (`-S--output=x` searches for
            # that text), so nothing after the letter is an option. A bare
            # `-S` or `-G` took the next word above.
            pass
        elif re.fullmatch(r"-(?:[0-9]+|[purszabwiEFPmtRDWgMCB]+|[UMCBnl][0-9]+)", option):
            # Short switches, none naming a file: diff's (`-p`, `-R`, `-W`,
            # bare `-M`/`-C`/`-B`), log's search ones (`-i`, `-E`, `-F`,
            # `-P`, veda#404), `-m`, `-t` and `-g` (reflogs); and the
            # counted ones (`-U3`, `-M50`, `-l5`).
            pass
        elif option.startswith("-"):
            return None
    return outputs


def git_output_options(words: list[str], command_index: int) -> list[str] | None:
    """Collect every ``--output`` a git subcommand outside READ_GIT names.

    diff-files, diff-index, range-diff, shortlog, whatchanged, format-patch,
    stash show and others take Git's diff option ``--output=<file>``. Their
    other options are not reviewed here, so this reads only that one: a
    missing or option-like value and any abbreviation (``--outp``) fail
    closed. A pathspec after -- is data.
    """
    outputs: list[str] = []
    _verb, *rest = words[command_index:]
    options = iter(rest)
    for option in options:
        if option == "--":
            break
        name, has_value, value = option.partition("=")
        if name == "--output":
            if not has_value:
                following = next(options, None)
                if following is None:
                    return None
                value = following
            else:
                value = shell_option_value(option)
            if not value or value.startswith("-"):
                return None
            outputs.append(value)
        elif name.startswith("--o") and "--output".startswith(name):
            # An abbreviation of `--output` (`--o` to `--outpu`).
            return None
    return outputs


def git_destination_operands(words: list[str], command_index: int) -> list[str] | None:
    """Collect what format-patch, archive, bundle, clone and init write.

    Each names its destination its own way, so each is read exactly: ``-o``
    means other things on other verbs (``git grep -o``, ``git push -o``).
    Anything the reader cannot place fails closed. ``--output`` itself is
    read by ``git_output_options``.
    """
    verb = words[command_index]
    args = words[command_index + 1 :]
    if verb == "format-patch":
        return git_dash_o_outputs(args, ("--output-directory", "--output"))
    if verb == "archive":
        return git_dash_o_outputs(args, ())
    if verb == "bundle":
        return git_bundle_outputs(args)
    if verb == "clone":
        return git_repository_destinations(args, GIT_CLONE_OPTIONS, max_operands=2)
    if verb == "init":
        return git_repository_destinations(args, GIT_INIT_OPTIONS, max_operands=1)
    if verb in {"bugreport", "diagnose"}:
        # `-o`/`--output-directory`; git 2.54 writes `--suffix -- -o <dir>`
        # and `--suffix -- --outp <dir>`.
        return git_dash_o_outputs(
            args, ("--output-directory",), abbreviated="--output-directory"
        )
    if verb == "index-pack":
        return git_index_pack_outputs(args)
    if verb == "config":
        return git_config_file_outputs(args)
    if verb == "merge-file":
        return git_merge_file_outputs(args)
    if verb == "fast-import":
        return git_fast_import_outputs(args)
    if verb == "credential-store":
        return git_credential_store_outputs(args)
    if verb == "mailsplit":
        return git_mailsplit_outputs(args)
    if verb == "mailinfo":
        return git_mailinfo_outputs(args)
    if verb == "maintenance":
        # `register`, `unregister`, `start` and `stop` write the global
        # config (or `--config-file`) and schedule launchd, systemd or cron
        # jobs; `run` works in the repository.
        return [] if args[:1] == ["run"] else None
    return []


def git_long_option(name: str, options: frozenset[str]) -> str | None:
    """The one option of ``options`` that ``name`` spells or abbreviates,
    as parse-options takes it; an unknown or ambiguous name is None."""
    if name in options:
        return name
    matches = [option for option in options if option.startswith(name)]
    if LONG_OPTION_NAME.match(name) is None or len(matches) != 1:
        return None
    (match,) = matches
    return match


# A long option's name: `--` and at least one character more.
LONG_OPTION_NAME = re.compile(r"--.", re.DOTALL)


def shell_option_word(word: str) -> bool:
    """Whether ``word`` is an option: `-` and at least one character more."""

    return word.startswith("-") and bool(word[1:])


# `git merge-file` options, from git 2.54's `git merge-file -h`.
GIT_MERGE_FILE_FLAGS = frozenset({
    "--stdout", "--object-id", "--diff3", "--zdiff3", "--ours", "--theirs",
    "--union", "--quiet",
})
GIT_MERGE_FILE_VALUES = frozenset({"--diff-algorithm", "--marker-size"})
GIT_MERGE_FILE_OPTIONS = frozenset({*GIT_MERGE_FILE_FLAGS, *GIT_MERGE_FILE_VALUES})


def git_merge_file_outputs(args: list[str]) -> list[str] | None:
    """``git merge-file <current> <base> <other>`` writes ``<current>``,
    resolved from the folder git runs in, unless ``-p``/``--stdout``
    prints it or ``--object-id`` names objects. Git permutes options, and
    ``-L`` takes the next word, ``--`` too (git 2.54 writes
    ``merge-file -L -- <current> base other``). An option the reader does
    not know, or other than three operands, fails closed."""
    operands: list[str] = []
    prints = False
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
        elif word.startswith("--"):
            name, has_value, _ = word.partition("=")
            option = git_long_option(name, GIT_MERGE_FILE_OPTIONS)
            if option is None:
                return None
            if option in GIT_MERGE_FILE_VALUES:
                if not has_value and next(words, None) is None:
                    return None
            elif has_value:
                return None
            prints = prints or option in {"--stdout", "--object-id"}
        elif shell_option_word(word):
            letters = word[1:]
            for position, letter in enumerate(letters):
                if letter == "L":
                    # Its label is the rest of the word, or the next word.
                    if not letters[position + 1 :] and next(words, None) is None:
                        return None
                    break
                if letter == "p":
                    prints = True
                elif letter != "q":
                    return None
        else:
            operands.append(word)
    if len(operands) != 3:
        return None
    return [] if prints else operands[:1]


def git_fast_import_outputs(args: list[str]) -> list[str] | None:
    """The marks and pack-edges files ``git fast-import`` writes.

    fast-import reads its own arguments: exact names, values only with
    ``=``, resolved from the folder git runs in. ``--allow-unsafe-features``
    lets the stream itself name files to write (``feature export-marks=``),
    and ``--relative-marks`` moves them into the repository's own folder,
    so both fail closed, as does ``--export-marks`` without ``=``."""
    outputs: list[str] = []
    for word in args:
        name, has_value, _ = word.partition("=")
        if name in {"--export-marks", "--export-pack-edges"}:
            if not has_value:
                return None
            value = shell_option_value(word)
            if not value or value.startswith("-"):
                return None
            outputs.append(value)
        elif name in {"--allow-unsafe-features", "--relative-marks"}:
            return None
    return outputs


def git_credential_store_outputs(args: list[str]) -> list[str] | None:
    """The file ``git credential-store --file <f> store`` writes, with any
    abbreviation of ``--file``. Without one, ``store`` and ``erase`` write
    ``~/.git-credentials``, outside any worktree: unproven."""
    files: list[str] = []
    words = iter(args)
    for word in words:
        name, has_value, _ = word.partition("=")
        if name.startswith("--f") and "--file".startswith(name):
            if has_value:
                value = shell_option_value(word)
            else:
                following = next(words, None)
                if following is None:
                    return None
                value = following
            if not value or value.startswith("-"):
                return None
            files.append(value)
    if not files and any(word in {"store", "erase"} for word in args):
        return None
    return files


def git_long_prefix(word: str, option: str) -> bool:
    """Whether ``word`` (before any ``=``) is ``option`` or an abbreviation
    of it, from three characters on (``--e`` for ``--exec``). An ambiguous
    abbreviation counts too: that only refuses more."""
    name = word.partition("=")[0]
    return LONG_OPTION_NAME.match(name) is not None and option.startswith(name)


# Options that make git run a program, per verb: the remote side of a
# transport runs through the shell (git 2.54 runs `git push --e <cmd>` and
# `git fetch . --upload-pack=<cmd>`, an option after the operand). `clone`'s
# `-u`/`--upload-pack` are read by GIT_CLONE_OPTIONS. Every word is read, past
# `--` and as an option's value too, which only refuses more.
GIT_PROGRAM_OPTIONS: dict[str, tuple[str, ...]] = {
    "fetch": ("--upload-pack",),
    "pull": ("--upload-pack",),
    "fetch-pack": ("--upload-pack", "--exec"),
    "ls-remote": ("--upload-pack", "--exec"),
    "push": ("--receive-pack", "--exec"),
    "send-pack": ("--receive-pack", "--exec"),
    "archive": ("--exec",),
    "grep": ("--open-files-in-pager",),
}


# Options that let a listed verb write outside the work tree, each with the
# shortest spelling read as it: `apply --unsafe-paths` applies `../` paths and
# `--directory=<outside>` (git 2.54 writes both), `repack --filter-to` and
# `--expire-to` write packs at the prefix they name, as does gc's
# `--expire-to`. `--filter-` keeps `repack --filter=blob:none` placed.
GIT_ELSEWHERE_OPTIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "apply": (("--unsafe-paths", "--uns"),),
    "repack": (("--filter-to", "--filter-"), ("--expire-to", "--ex")),
    "gc": (("--expire-to", "--ex"),),
}


def git_runs_program(verb: str, args: list[str]) -> bool:
    """Whether a word of ``git <verb> <args>`` names a program for git to
    run (an option of GIT_PROGRAM_OPTIONS, or grep's ``-O<pager>`` alone or
    in a cluster of short flags, ``-iO``), or lets it write where no reader
    here places (GIT_ELSEWHERE_OPTIONS)."""
    options = GIT_PROGRAM_OPTIONS.get(verb, ())
    elsewhere = GIT_ELSEWHERE_OPTIONS.get(verb, ())
    for word in args:
        if any(git_long_prefix(word, option) for option in options):
            return True
        name = word.partition("=")[0]
        if any(
            git_long_prefix(word, option) and len(name) >= len(shortest)
            for option, shortest in elsewhere
        ):
            return True
        if verb == "grep" and word.startswith("-") and not word.startswith("--") and "O" in word:
            return True
    return False


def git_trailer_outputs(args: list[str]) -> list[str] | None:
    """``git interpret-trailers --in-place`` rewrites every file it names.
    Every word that is not an option counts, a ``--trailer`` value too,
    which only refuses more; without ``--in-place`` (or ``--in``, ``--in-p``)
    it prints and writes nothing."""
    if not any(git_long_prefix(word, "--in-place") for word in args):
        return []
    return git_operands(args)


def git_operands(args: list[str]) -> list[str]:
    """Every word that is not an option, and every word after the first `--`."""

    dashes = False
    outputs: list[str] = []
    for word in args:
        if word == "--" and not dashes:
            dashes = True
        elif dashes or not shell_option_word(word):
            outputs.append(word)
    return outputs


def git_object_dir_outputs(args: list[str]) -> list[str] | None:
    """``--object-dir`` of commit-graph and multi-pack-index, and any
    abbreviation (``--obj=``), before or after the subcommand: each writes
    its graph or index into that folder. A missing or option-like value is
    unproven."""
    outputs: list[str] = []
    words = iter(args)
    for word in words:
        if not git_long_prefix(word, "--object-dir"):
            continue
        if "=" in word:
            value = shell_option_value(word)
        else:
            following = next(words, None)
            if following is None:
                return None
            value = following
        if not value or value.startswith("-"):
            return None
        outputs.append(value)
    return outputs


def git_mailsplit_outputs(args: list[str]) -> list[str] | None:
    """``git mailsplit -o<dir>`` writes a numbered file per message into
    ``<dir>``. Git 2.54 takes the folder only attached, and options only
    before the first operand or ``--``: ``-o <dir>`` and ``-bo<dir>`` are
    unknown options to it. Without ``-o`` it writes in the folder it runs
    in. An option this reader does not know is unproven."""
    outputs: list[str] = []
    for word in args:
        if word == "--" or not shell_option_word(word):
            break
        if word.startswith("-o"):
            value = shell_slice(word, 2)
            if not value:
                return None
            outputs.append(value)
        elif word not in {"-b", "--keep-cr", "--mboxrd"} and not re.fullmatch(r"-[df][0-9]*", word):
            return None
    return outputs


def git_mailinfo_outputs(args: list[str]) -> list[str] | None:
    """``git mailinfo <msg> <patch>`` writes both. Every word that is not
    an option counts, an ``--encoding`` or ``--quoted-cr`` value too, which
    only refuses more."""
    return git_operands(args)


# The option fast-export and read-tree write with, and its shortest spelling.
GIT_TOP_RELATIVE_OPTIONS = {
    "fast-export": ("--export-marks", "--export-marks"),
    "read-tree": ("--index-output", "--i"),
}


def git_top_relative_outputs(verb: str, args: list[str]) -> list[str] | None:
    """What fast-export, pack-objects, read-tree, interpret-trailers,
    commit-graph and multi-pack-index write. Git resolves these from the top
    of the work tree, not from the folder it runs in: from `git -C sub`,
    `--export-marks=m` writes `<top>/m`, and `interpret-trailers --in-place t`
    reads and writes `<top>/t` (git 2.54).

    - ``fast-export --export-marks`` exactly, anywhere. Git 2.54 calls
      ``--export-m=`` ambiguous, so an abbreviation is unproven.
    - ``pack-objects <base>`` writes ``<base>-<hash>.pack`` and its
      ``.idx`` and ``.rev``. Every word that is not an option counts as a
      base, so a value an option takes counts too: that only refuses more.
    - ``read-tree --index-output`` and each abbreviation from ``--i`` on
      (git 2.54 takes ``--i=``), anywhere, past ``--`` too.
    """
    outputs: list[str] = []
    if verb == "interpret-trailers":
        return git_trailer_outputs(args)
    if verb in {"commit-graph", "multi-pack-index"}:
        return git_object_dir_outputs(args)
    if verb == "pack-objects":
        return [shell_suffixed(word, "-pack") for word in git_operands(args)]
    option, shortest = GIT_TOP_RELATIVE_OPTIONS[verb]
    words = iter(args)
    for word in words:
        name, has_value, _ = word.partition("=")
        if not git_long_prefix(name, option):
            continue
        if not name.startswith(shortest):
            return None
        if has_value:
            value = shell_option_value(word)
        else:
            following = next(words, None)
            if following is None:
                return None
            value = following
        if not value or value.startswith("-"):
            return None
        outputs.append(value)
    return outputs


# `git index-pack` reads its own arguments, not through parse-options: exact
# names, options anywhere, and only `-o` and `--progress-title` take the next
# word. Optional values come with `=`.
GIT_INDEX_PACK_FLAGS = frozenset({
    "-v", "--stdin", "--fix-thin", "--verify", "--verify-stat", "--verify-stat-only",
    "--rev-index", "--no-rev-index", "--check-self-contained-and-connected",
    "--report-end-of-input", "--keep", "--strict", "--fsck-objects", "--promisor",
})
GIT_INDEX_PACK_ATTACHED = frozenset({
    "--keep", "--strict", "--fsck-objects", "--promisor", "--threads", "--pack_header",
    "--index-version", "--max-input-size", "--object-format",
})
# The options that take the next word, and whether git writes to it.
GIT_INDEX_PACK_VALUES = {"-o": True, "--progress-title": False}


def git_index_pack_outputs(args: list[str]) -> list[str] | None:
    """The index ``-o`` names, and the pack file: git writes its ``.idx``,
    ``.rev`` and ``.keep`` beside it, and with ``--stdin`` the pack itself."""
    outputs: list[str] = []
    pack: list[str] = []
    words = iter(args)
    for word in words:
        writes = GIT_INDEX_PACK_VALUES.get(word)
        if writes is not None:
            value = next(words, None)
            if value is None or value.startswith("-"):
                return None
            if writes:
                outputs.append(value)
        elif word in GIT_INDEX_PACK_FLAGS:
            continue
        elif word.startswith("-"):
            name, has_value, _ = word.partition("=")
            if not has_value or name not in GIT_INDEX_PACK_ATTACHED:
                return None
        elif pack:
            return None
        else:
            pack.append(word)
    return outputs + pack


# `git config` options, from git 2.54's `git config -h` (both the legacy
# form and the subcommands). Long options may be abbreviated, and one that
# takes a value can swallow the next word (`--comm --list` sets a comment),
# so where a file option is given, a word outside these sets fails closed.
GIT_CONFIG_VALUES = frozenset({
    "--file", "--blob", "--type", "--default", "--comment", "--value", "--url",
})
GIT_CONFIG_FLAGS = frozenset({
    "--local", "--worktree", "--replace-all", "--add", "--unset", "--unset-all",
    "--rename-section", "--remove-section", "--edit", "--no-type", "--bool", "--int",
    "--bool-or-int", "--bool-or-str", "--path", "--expiry-date", "--fixed-value",
    "--null", "--includes", "--no-includes", "--all", "--regexp", "--show-names",
    "--no-show-names", "--append", "--show-origin", "--show-scope", "--name-only",
})
GIT_CONFIG_READERS = frozenset({
    "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l",
    "--get-color", "--get-colorbool",
})
GIT_CONFIG_WRITERS = frozenset({
    "--add", "--replace-all", "--unset", "--unset-all", "--rename-section",
    "--remove-section", "--edit", "-e",
})
GIT_CONFIG_SUBCOMMANDS = frozenset({
    "get", "list", "set", "unset", "rename-section", "remove-section", "edit",
})
# The short options that take a value, and whether it is the file written.
GIT_CONFIG_SHORT_VALUES = {"f": True, "t": False}


# Keys `git config` may set in the repository's own config: each names no
# program and no file, and moves nothing git writes. Any other key is
# unproven, since a list of the keys that run a program could not be
# finished: core.fsmonitor, core.hooksPath, core.sshCommand, core.pager,
# core.editor, core.worktree, alias.*, include.path, includeIf.*, filter.*,
# diff.external, diff.<driver>.textconv, merge.<driver>.driver,
# credential.helper, remote.<name>.uploadpack, protocol.*.allow and more.
# Section and name are matched lowercased, as git reads them; a subsection
# (`branch.<name>.remote`) may be anything.
GIT_CONFIG_INERT_KEYS = frozenset({
    "user.name", "user.email", "user.useconfigonly",
    "push.default", "push.autosetupremote", "push.followtags",
    "pull.rebase", "pull.ff", "fetch.prune", "fetch.prunetags",
    "rebase.autostash", "rebase.autosquash", "rebase.updaterefs",
    "merge.conflictstyle", "init.defaultbranch", "color.ui",
})
GIT_CONFIG_INERT_SUBSECTION_KEYS = {
    "branch": frozenset({"remote", "merge", "rebase", "description", "pushremote"}),
    "remote": frozenset({"url", "pushurl", "fetch", "push", "tagopt", "prune"}),
}


def git_config_key_is_inert(key: str) -> bool:
    """Whether ``key`` is one git config may set without making git run a
    program or write elsewhere (GIT_CONFIG_INERT_KEYS, ``advice.*``)."""
    # A key with no dot or nothing after it has an empty name, which no
    # inert key and no `advice.*` name is.
    if has_dynamic_markers(key):
        return False
    section, _, rest = key.partition(".")
    section = section.lower()
    subsection, dot, name = rest.rpartition(".")
    name = name.lower()
    if not dot:
        return f"{section}.{name}" in GIT_CONFIG_INERT_KEYS or (
            section == "advice" and re.fullmatch(r"[a-z0-9-]+", name) is not None
        )
    return bool(subsection) and name in GIT_CONFIG_INERT_SUBSECTION_KEYS.get(section, frozenset())


def git_config_names_destination(key: str) -> bool:
    """Whether a repository config ``key`` names where a push goes: a
    remote's `url` or `pushurl`, or a branch's `remote` or `pushRemote`."""
    section, _, rest = key.partition(".")
    _subsection, _, name = rest.rpartition(".")
    return (section.lower(), name.lower()) in {
        ("remote", "url"), ("remote", "pushurl"), ("branch", "remote"), ("branch", "pushremote"),
    }


def git_config_file_outputs(
    args: list[str], urls: list[tuple[str, str]] | None = None
) -> list[str] | None:
    """The file ``git config -f <file>`` writes; ``--global`` and
    ``--system`` write outside any worktree and fail closed.

    Without them git config writes the repository's own config, where a
    value is placed only for a key `git_config_key_is_inert` takes, and an
    unset or removed section always is. A read writes nothing: ``get``, ``list``,
    ``--get``, ``--list``, or a lone key with no action
    (``git config --global user.name``). Anything else with a file option
    is a write, and an option the reader does not know fails closed.
    """
    files: list[str] = []
    elsewhere = False
    unplaced = False
    writes = False
    subcommand = bool(args) and args[0] in GIT_CONFIG_SUBCOMMANDS
    reads = subcommand and args[0] in {"get", "list"}
    # What a write does to the repository's own config: `set` (a value),
    # `unset`, or `other` (rename a section, or open an editor).
    action = (
        {"set": "set", "unset": "unset", "remove-section": "unset"}.get(args[0], "other")
        if subcommand else "set"
    )
    # The words that are not options; after `--`, every word.
    keys: list[str] = []
    words = iter(args)
    if subcommand:
        next(words)
    for word in words:
        if word == "--":
            keys.extend(words)
        elif not shell_option_word(word):
            keys.append(word)
        elif word in GIT_CONFIG_READERS:
            reads = True
        elif word in GIT_CONFIG_WRITERS:
            writes = True
            if word in {"--unset", "--unset-all", "--remove-section"}:
                # Renaming a section or opening an editor stays as it is.
                if action in {"set", "unset"}:
                    action = "unset"
            elif word not in {"--add", "--replace-all"}:
                action = "other"
        elif word.startswith("--"):
            name, has_value, _ = word.partition("=")
            if name.startswith("--fil") and "--file".startswith(name):
                if has_value:
                    value = shell_option_value(word)
                else:
                    following = next(words, None)
                    if following is None:
                        return None
                    value = following
                files.append(value)
            elif name.startswith("--gl") and "--global".startswith(name):
                elsewhere = True
            elif name.startswith("--sy") and "--system".startswith(name):
                elsewhere = True
            elif name in GIT_CONFIG_VALUES:
                if not has_value:
                    next(words, None)
            elif name not in GIT_CONFIG_FLAGS or has_value:
                unplaced = True
        else:
            letters = word[1:]
            for position, letter in enumerate(letters):
                takes_file = GIT_CONFIG_SHORT_VALUES.get(letter)
                if takes_file is not None:
                    # Its value is the rest of the word, or the next word.
                    if letters[position + 1 :]:
                        value = shell_slice(word, position + 2)
                    else:
                        following = next(words, None)
                        if following is None:
                            return None
                        value = following
                    if takes_file:
                        files.append(value)
                    break
                if letter == "l":
                    reads = True
                elif letter == "e":
                    writes = True
                    action = "other"
                elif letter != "z":
                    unplaced = True
    if unplaced:
        # An abbreviated value option swallows the next word: git 2.54
        # writes `git config --comm -- -f <file> core.x y`, where this read
        # stopped at the `--`. git_safety refuses these options too.
        return None
    if not subcommand and len(keys) == 1 and not writes:
        reads = True
    if reads and not writes:
        return []
    if not files and not elsewhere:
        # The repository's own config (the main checkout's `.git/config`
        # for a linked worktree) or `config.worktree`. Unsetting a key or
        # removing a section runs nothing new; setting a value is placed
        # only for a key in GIT_CONFIG_INERT_KEYS.
        match action:
            case "unset":
                return []
            case "set" if keys and git_config_key_is_inert(keys[0]):
                if urls is not None and git_config_names_destination(keys[0]):
                    # The value a push may later go to (`git_remote_url_writes`).
                    if len(keys) < 2:
                        return None
                    urls.append((keys[0], keys[1]))
                return []
        return None
    if elsewhere or any(not value or value.startswith("-") for value in files):
        return None
    return files


def git_checkout_index_prefixes(args: list[str]) -> list[str] | None:
    """Every ``--prefix`` of ``git checkout-index``, or any abbreviation
    (``--pre=``) git takes; a missing value fails closed. Read past ``--``,
    as `git_dash_o_outputs` is: that only refuses more. A word after
    ``--stage`` is read too, for the same reason."""
    prefixes: list[str] = []
    words = iter(args)
    for word in words:
        if git_long_prefix(word, "--prefix"):
            if "=" in word:
                value = shell_option_value(word)
            else:
                following = next(words, None)
                if following is None:
                    return None
                value = following
            prefixes.append(value)
    return prefixes


def git_dash_o_outputs(
    args: list[str], long_options: tuple[str, ...], abbreviated: str = ""
) -> list[str] | None:
    """``-o <v>``, ``-o<v>`` and each of ``long_options`` with ``=<v>`` or ``<v>``.

    Where ``abbreviated`` names the verb's only long option that starts
    with ``--o``, every prefix of it from ``--o`` on is read as that option:
    after a swallowed ``--``, git 2.54 writes
    ``bugreport --suffix -- --o=<dir>``, where `git_output_options` has
    stopped reading.

    Git permutes options, so every word is read, not only those before the
    first operand. A ``--`` does not end the read: an option that takes the
    next word takes ``--`` too, and git 2.54 then still writes
    ``format-patch -1 --subject-prefix -- -o <dir>``. Reading past it
    only refuses more. A short cluster that hides ``o`` (format-patch takes
    ``-ko <dir>``), a strict prefix of ``--output-directory`` longer than
    ``--output``, and a missing or option-like value fail closed.
    """
    outputs: list[str] = []
    words = iter(args)
    for word in words:
        name, has_value, _ = word.partition("=")
        if (
            word == "-o"
            or name in long_options
            or (abbreviated and git_long_prefix(name, abbreviated))
        ):
            # `-o` itself holds no `=`: its value is the next word.
            if has_value:
                value = shell_option_value(word)
            else:
                following = next(words, None)
                if following is None:
                    return None
                value = following
        elif word.startswith("-o"):
            value = shell_slice(word, 2)
        elif word.startswith("-") and not word.startswith("--") and "o" in word:
            return None
        elif (
            "--output-directory" in long_options
            and name.startswith("--output-")
            and "--output-directory".startswith(name)
        ):
            return None
        else:
            continue
        if not value or value.startswith("-"):
            return None
        outputs.append(value)
    return outputs


def git_bundle_outputs(args: list[str]) -> list[str] | None:
    """``git bundle create [options] <file> <rev-list args>``: the first word
    after create's own options is the file. Other bundle verbs read a bundle
    or write into the repository."""
    if args[:1] != ["create"]:
        return []
    flags = {
        "-q", "--quiet", "--progress", "--no-progress", "--all-progress",
        "--all-progress-implied",
    }
    _create, *rest = args
    words = iter(rest)
    for word in words:
        if word == "--version":
            next(words, None)
        elif word.startswith("-"):
            if word not in flags and not word.startswith("--version="):
                return None
        else:
            return [word]
    return None


# Options of `git clone` and `git init` the destination reader knows. Git
# takes abbreviations of long options here and lets options follow operands,
# so a word outside these tables fails closed: it could take the next word
# and shift which operand is the destination. `-c`/`--config`,
# `-u`/`--upload-pack` and `--template` are left out: they run or install
# programs. Optional values (`--shared`, `--recurse-submodules`) are taken
# only with `=`, as git does.
GitOptionTable = tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]
GIT_CLONE_OPTIONS: GitOptionTable = (
    frozenset("qvnls"),
    frozenset("obj"),
    frozenset({
        "--quiet", "--verbose", "--progress", "--no-progress", "--no-checkout",
        "--bare", "--mirror", "--local", "--no-local", "--no-hardlinks",
        "--shared", "--dissociate", "--single-branch", "--no-single-branch",
        "--no-tags", "--tags", "--shallow-submodules", "--no-shallow-submodules",
        "--remote-submodules", "--no-remote-submodules", "--sparse",
        "--also-filter-submodules", "--reject-shallow", "--no-reject-shallow",
        "--recurse-submodules", "--recursive", "--no-recurse-submodules",
    }),
    frozenset({
        "--origin", "--branch", "--revision", "--reference", "--reference-if-able",
        "--depth", "--shallow-since", "--shallow-exclude", "--jobs", "--filter",
        "--bundle-uri", "--server-option", "--ref-format", "--separate-git-dir",
    }),
)
GIT_INIT_OPTIONS: GitOptionTable = (
    frozenset("q"),
    frozenset("b"),
    frozenset({"--quiet", "--bare", "--shared"}),
    frozenset({
        "--initial-branch", "--object-format", "--ref-format", "--separate-git-dir",
    }),
)
GIT_OPTIONAL_VALUES = {"--shared", "--recurse-submodules", "--recursive"}


def git_repository_destinations(
    args: list[str], table: GitOptionTable, max_operands: int
) -> list[str] | None:
    """The directory `git clone <repo> [<dir>]` or `git init [<dir>]` makes,
    and its ``--separate-git-dir``.

    The directory is the last of ``max_operands`` operands. Without it git
    writes under the folder it runs in, which the guard already counts.
    clone's repository is read, never resolved: it may be a URL.
    """
    short_flags, short_values, long_flags, long_values = table
    outputs: list[str] = []
    operands: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
        elif not shell_option_word(word):
            operands.append(word)
        elif word.startswith("--"):
            name, has_value, _ = word.partition("=")
            if name in long_flags:
                if has_value and name not in GIT_OPTIONAL_VALUES:
                    return None
            elif name not in long_values:
                return None
            else:
                if has_value:
                    value = shell_option_value(word)
                else:
                    following = next(words, None)
                    if following is None:
                        return None
                    value = following
                if not value or value.startswith("-"):
                    return None
                if name == "--separate-git-dir":
                    outputs.append(value)
        else:
            for position, letter in enumerate(word[1:], start=1):
                if letter in short_flags:
                    continue
                if letter not in short_values:
                    return None
                # Its value is the rest of the word, or the next word.
                if not word[position + 1 :]:
                    following = next(words, None)
                    if following is None or following.startswith("-"):
                        return None
                break
    if len(operands) > max_operands:
        return None
    # The directory is the last operand, when there are as many as can be.
    outputs.extend(operands[max_operands - 1 :])
    return outputs


def git_negatable(*names: str) -> frozenset[str]:
    """Each long option and its ``--no-`` form, as git 2.54's ``-h`` lists
    them (``--[no-]thin``)."""
    return frozenset({*names, *(f"--no-{name[2:]}" for name in names)})


# `git push` and `git send-pack` options, from git 2.54's `-h`: (short flags,
# short options taking a value, long flags, long options taking the next word
# or `=<value>`, long options whose value comes only with `=`). Exact names
# only: an abbreviation (`--forc`), an option off these tables or a missing
# value fails closed, since an option that takes the next word moves which
# word is the repository. `--receive-pack` and `--exec` are refused before
# this read (GIT_PROGRAM_OPTIONS).
GitTransportTable = tuple[str, str, frozenset[str], frozenset[str], frozenset[str]]
GIT_PUSH_OPTIONS: GitTransportTable = (
    "vqdnfu46",
    "o",
    frozenset({
        *git_negatable(
            "--verbose", "--quiet", "--all", "--branches", "--mirror", "--delete",
            "--tags", "--dry-run", "--porcelain", "--force", "--force-if-includes",
            "--thin", "--set-upstream", "--progress", "--prune", "--follow-tags",
            "--atomic", "--force-with-lease", "--signed", "--repo", "--push-option",
            "--recurse-submodules",
        ),
        "--verify", "--ipv4", "--ipv6",
    }),
    frozenset({"--repo", "--push-option", "--recurse-submodules"}),
    frozenset({"--force-with-lease", "--signed"}),
)
GIT_SEND_PACK_OPTIONS: GitTransportTable = (
    "vqnf",
    "",
    git_negatable(
        "--verbose", "--quiet", "--all", "--dry-run", "--mirror", "--force",
        "--progress", "--thin", "--atomic", "--stateless-rpc", "--stdin",
        "--helper-status", "--signed", "--force-with-lease", "--remote",
        "--push-option",
    ),
    frozenset({"--remote", "--push-option"}),
    frozenset({"--signed", "--force-with-lease"}),
)


# Each transport verb's option table, and whether it is push, which reads
# `--repo`, `--recurse-submodules` and the config.
GIT_TRANSPORT_VERBS = {
    "push": (GIT_PUSH_OPTIONS, True),
    "send-pack": (GIT_SEND_PACK_OPTIONS, False),
}


def git_transport_operands(
    args: list[str], table: GitTransportTable
) -> tuple[list[str], list[tuple[str, str]]] | None:
    """The operands of ``git push`` or ``git send-pack``, and each value
    option with its value, in order. Git permutes options, so an option may
    follow an operand; after ``--`` every word is an operand. ``--no-repo``
    is kept with an empty value: it drops an earlier ``--repo``."""
    short_flags, short_values, long_flags, long_values, long_optional = table
    operands: list[str] = []
    values: list[tuple[str, str]] = []
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
        elif not shell_option_word(word):
            operands.append(word)
        elif word.startswith("--"):
            name, has_value, _ = word.partition("=")
            if name in long_values:
                if has_value:
                    value = shell_option_value(word)
                else:
                    following = next(words, None)
                    if following is None:
                        return None
                    value = following
                values.append((name, value))
            elif name in long_optional or (name in long_flags and not has_value):
                if name == "--no-repo":
                    values.append(("--repo", ""))
            else:
                return None
        else:
            for position, letter in enumerate(word[1:], start=1):
                if letter in short_flags:
                    continue
                if letter not in short_values:
                    return None
                # Its value is the rest of the word, or the next word.
                if word[position + 1 :]:
                    values.append((f"-{letter}", shell_slice(word, position + 1)))
                else:
                    following = next(words, None)
                    if following is None:
                        return None
                    values.append((f"-{letter}", following))
                break
    return operands, values


# The URL schemes a push may name without writing on this machine (git's
# native transports over the network, and curl's); scp-like `host:path` is
# ssh too. Any other scheme starts a remote helper (git 2.54 ran one for
# `FILE://`), as `<helper>::<address>` does, so it is unproven.
GIT_REMOTE_SCHEMES = re.compile(r"(?:https?|ssh|git)://[^/]")
GIT_HELPER_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*::")
GIT_SCHEME_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
# A URL's authority: everything up to a `/`, `?` or `#`.
URL_AUTHORITY = re.compile(r"[^/?#]*")


# The hosts a push may go to when the settings list none
# (`worktree.pushHosts`).
DEFAULT_PUSH_HOSTS: tuple[str, ...] = ("github.com",)


def git_url_local_path(url: str, hosts: Sequence[str] = DEFAULT_PUSH_HOSTS) -> str | None:
    """The local path a push URL names: ``""`` for a remote URL, None where
    git's reading of it is not placed here.

    As git 2.54's transport reads it: `file://<host><path>` is `<path>`
    (any host: `file://../a` pushed to `/a`), a word with no colon, or with a
    slash before its first colon, is a path, and `host:path` is ssh. A `%`
    in a `file://` URL is decoded by git, and a leading `~` is expanded by
    the receiving side, so both fail closed.

    A network URL is remote only when its host is one of ``hosts``
    (`git_url_host`, matched exactly) and is not this machine: a name may
    reach this machine through DNS (`localtest.me`), `/etc/hosts` or an ssh
    config alias, none of which is read here.
    """
    if not url or GIT_HELPER_URL.match(url):
        return None
    if GIT_REMOTE_SCHEMES.match(url):
        # `/`, `?` and `#` each end the authority (`http://localhost#x/r`).
        authority = URL_AUTHORITY.match(url.partition("://")[2]).group()
        return "" if git_host_is_listed(authority, hosts) else None
    if url.startswith("file://"):
        rest = url.removeprefix("file://")
        _host, slash, path = rest.partition("/")
        return None if not slash or "%" in rest else slash + path
    if GIT_SCHEME_URL.match(url):
        return None
    before, colon, _ = url.partition(":")
    if colon and "/" not in before:
        # scp-like `[user@]host:path`, or `[user@][host]:path` for IPv6,
        # whose authority runs to the first `]` (or is all of it).
        if url.startswith("[") or "@[" in before:
            head, closing, _ = url.partition("]")
            authority = head + closing
        else:
            authority = before
        return "" if git_host_is_listed(authority, hosts) else None
    return None if url.startswith("~") else url


def git_url_host(authority: str) -> str | None:
    """The host of a URL's ``[user@]host[:port]``, lower case and without a
    trailing dot or IPv6 brackets; None when it is empty or holds a `%`,
    which git decodes (`%6cocalhost`)."""
    host = authority.rpartition("@")[2]
    if "%" in host:
        return None
    if host.startswith("["):
        host = host[1:].partition("]")[0]
    elif host.count(":") < 2:
        # A port, or none; two colons or more are an IPv6 address.
        host = host.partition(":")[0]
    host = host.rstrip(".").lower()
    return host or None


def git_host_is_listed(authority: str, hosts: Sequence[str]) -> bool:
    """Whether a push to ``authority`` goes to one of ``hosts``, and not to
    this machine: a listed `localhost` is still this machine."""
    host = git_url_host(authority)
    listed = {each.rstrip(".").lower() for each in hosts}
    return host is not None and host in listed and not git_host_is_this_machine(authority)


def git_host_is_this_machine(authority: str) -> bool:
    """Whether a URL's ``[user@]host[:port]`` names this machine, read from
    the text alone: `localhost` or a `.localhost` name, this machine's
    hostname (with or without `.local`), or a loopback or unspecified
    address in any spelling `inet_aton` takes (`127.1`, `0x7f.0.0.1`,
    `2130706433`), IPv6 too (`[::1]`, `::ffff:127.0.0.1`). A push there
    writes a repository on this machine through sshd, `git daemon` or a
    local web server. No DNS is asked and no ssh config is read, so a name
    that reaches this machine only through either is not seen."""
    host = git_url_host(authority)
    if host is None:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    name = socket.gethostname().lower().rstrip(".")
    bare = name.removesuffix(".local")
    if host in {name, bare, f"{bare}.local"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_loopback or address.is_unspecified


def git_is_this_repository(path: str, top: Path, primary: Path) -> bool:
    """Whether a push to ``path``, read from the top of the work tree as git
    reads it, lands in the repository the session works in: the work tree
    itself (`.`), the main checkout, or its `.git`. Anywhere else, inside the
    worktree too, is not placed: git follows a `.git` file there
    (`gitdir: <elsewhere>`), a `<path>.git` link or a `<path>.git/.git` file
    (git 2.54 pushed through each)."""
    target = (Path(path) if os.path.isabs(path) else top / path).resolve()
    return target in {top.resolve(), primary.resolve(), (primary / ".git").resolve()}


def git_remote_nick(name: str) -> bool:
    """Whether git looks ``name`` up as a remote before reading it as a URL:
    a name with no slash, other than `.` and `..`."""
    return bool(name) and name not in {".", ".."} and "/" not in name


# What a push may go through, read in one `git config` call: each remote's
# URLs, each `url.<base>.insteadOf` and `pushInsteadOf` rewrite, and the
# names a push with no repository picks among.
GIT_PUSH_CONFIG = (
    r"^remote\..+\.(url|pushurl)$|^url\..+\.(insteadof|pushinsteadof)$"
    r"|^branch\..+\.(remote|pushremote)$|^remote\.pushdefault$"
)


class GitPushConfig(NamedTuple):
    remotes: dict[str, list[str]]
    rewrites: list[tuple[str, str]]
    defaults: list[str]


def git_push_config(cwd: Path) -> GitPushConfig | None:
    """The config a push from ``cwd`` reads, as git itself answers (every
    scope and include); None where git does not answer."""
    try:
        result = subprocess.run(
            ["git", "config", "-z", "--get-regexp", GIT_PUSH_CONFIG],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            env=git_environment(),
        )
    except (OSError, UnicodeDecodeError):
        return None
    config = GitPushConfig({}, [], [])
    if result.returncode == 1 and not result.stdout:
        return config
    if result.returncode != 0 or not result.stdout.endswith("\0"):
        return None
    for entry in result.stdout[:-1].split("\0"):
        key, newline, value = entry.partition("\n")
        if not newline:
            return None
        section, _, rest = key.partition(".")
        subsection, _, name = rest.rpartition(".")
        if section == "url":
            config.rewrites.append((subsection, value))
        elif section == "remote" and subsection:
            config.remotes.setdefault(subsection, []).append(value)
        else:
            # `remote.pushDefault`, or a branch's `remote`/`pushRemote`.
            config.defaults.append(value)
    return config


def git_rewritten_urls(url: str, rewrites: list[tuple[str, str]]) -> list[str]:
    """``url`` and every rewrite of it a `url.<base>.insteadOf` or
    `pushInsteadOf` makes. Git applies only the longest match; reading each
    one only refuses more."""
    return [url] + [base + url[len(prefix):] for base, prefix in rewrites if url.startswith(prefix)]


def git_legacy_remotes(primary: Path) -> bool:
    """Whether the repository keeps remotes in `.git/remotes` or
    `.git/branches` files, which git reads beside the config."""
    for folder in ("remotes", "branches"):
        try:
            if any((primary / ".git" / folder).iterdir()):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


# Verbs that may come before a push on its line (`mutation_directories`):
# each writes only objects, refs and the index, never a config or a work-tree
# file a push reads. A push's own `-u` records the destination it was just
# placed for. `fetch` is left out: `fetch --set-upstream <path>` makes
# `<path>` the branch's remote, which a later bare `git push` pushes to.
GIT_CONFIG_FREE_VERBS = frozenset({"add", "commit", "push", "tag"})


# `git remote add` options, from git 2.54's `git remote add -h`; exact names.
GIT_REMOTE_ADD_FLAGS = frozenset({"-f", "--fetch", "--no-fetch", "--tags", "--no-tags", "--mirror"})
GIT_REMOTE_ADD_VALUES = frozenset({"-t", "--track", "-m", "--master"})


class GitRemoteUrlOptions(NamedTuple):
    """The options of a `git remote` subcommand that writes a URL."""

    flags: frozenset[str]
    # Taking the next word.
    values: frozenset[str]
    # Taking `=<value>`.
    attached: frozenset[str]
    # Dropping a URL rather than writing one.
    drop: frozenset[str]


GIT_REMOTE_URL_OPTIONS = {
    "add": GitRemoteUrlOptions(
        GIT_REMOTE_ADD_FLAGS, GIT_REMOTE_ADD_VALUES,
        frozenset({"--mirror", "--track", "--master"}), frozenset(),
    ),
    "set-url": GitRemoteUrlOptions(
        frozenset({"--push", "--add"}), frozenset(), frozenset(), frozenset({"--delete"}),
    ),
}


class GitConfigWrites(NamedTuple):
    """What a git command writes into the config that a push reads
    (`git_remote_url_writes`)."""

    # URLs written as a remote's `url` or `pushurl`.
    urls: list[str]
    # Repositories written as a branch's remote, each maybe a remote's name.
    repositories: list[str]
    # Remotes whose URLs move to another name (`git remote rename`).
    renamed: list[str]


def git_remote_url_writes(verb: str, args: list[str]) -> GitConfigWrites | None:
    """What a git command writes into the config that a later push may go
    to: `remote add` and `remote set-url` (not `--delete`), a value
    `git config` sets for a remote's `url`/`pushurl` or a branch's
    `remote`/`pushRemote`, the repository `fetch --set-upstream` makes the
    branch's remote, and the remote `remote rename` moves. Another
    session shares the main checkout's config, so a local URL written there
    could take its push between its check and its run. An option the reader
    does not know fails closed. For fetch, every word that is not an option
    counts, an option's value too, which only refuses more."""
    if verb == "config":
        settings: list[tuple[str, str]] = []
        if git_config_file_outputs(args, settings) is None:
            return None
        # Each setting is a remote's URL or a branch's remote.
        branch = [value for key, value in settings if key.lower().startswith("branch.")]
        urls = [value for key, value in settings if not key.lower().startswith("branch.")]
        return GitConfigWrites(urls, branch, [])
    if verb in {"fetch", "pull"}:
        # `--set-upstream`, abbreviated to `--set` at the shortest.
        upstream = [
            word for word in args
            if git_long_prefix(word, "--set-upstream") and word.startswith("--set")
        ]
        if not upstream:
            return GitConfigWrites([], [], [])
        # With `--set-upstream`, any other option fails closed: one that
        # takes the next word would move which word is the repository.
        if any(word.startswith("-") and word not in upstream for word in args):
            return None
        first = next((word for word in args if not word.startswith("-")), None)
        return GitConfigWrites([], [] if first is None else [first], [])
    if verb != "remote":
        return GitConfigWrites([], [], [])
    # `git remote -v add`: only `-v`/`--verbose` may come before the
    # subcommand (git 2.54); any other option there is not read.
    words = iter(args)
    subcommand = next((word for word in words if word not in {"-v", "--verbose"}), None)
    if subcommand is None:
        return GitConfigWrites([], [], [])
    if subcommand.startswith("-"):
        return None
    if subcommand == "rename":
        # `git remote rename [--[no-]progress] <old> <new>` moves <old>'s
        # URLs to <new> (git 2.54 moved `../backup` into `remote.origin.url`),
        # so another session's `git push <new>` goes where <old> did.
        names = [word for word in words if word not in {"--progress", "--no-progress"}]
        if any(word.startswith("-") for word in names):
            return None
        return GitConfigWrites([], [], names[:1])
    options = GIT_REMOTE_URL_OPTIONS.get(subcommand)
    if options is None:
        return GitConfigWrites([], [], [])
    operands: list[str] = []
    for word in words:
        if word == "--":
            operands.extend(words)
        elif not word.startswith("-"):
            operands.append(word)
        elif word in options.drop:
            return GitConfigWrites([], [], [])
        elif word in options.values:
            next(words, None)
        elif word not in options.flags and word.partition("=")[0] not in options.attached:
            return None
    # `<name> <url>`: the URL is the second operand.
    return GitConfigWrites(operands[1:2], [], [])


def git_destination_is_placed(
    url: str,
    top: Path,
    primary: Path,
    remotes: dict[str, list[str]] | None = None,
    hosts: Sequence[str] = DEFAULT_PUSH_HOSTS,
) -> bool:
    """Whether a push to ``url`` stays off every other repository on this
    machine: a URL on a listed host, or this repository itself. With
    ``remotes``, a configured remote's name counts as placed too: its own
    URLs are read when it is pushed to."""
    if remotes is not None and git_remote_nick(url) and url in remotes:
        return True
    path = git_url_local_path(url, hosts)
    return path is not None and (not path or git_is_this_repository(path, top, primary))


def git_push_destinations(
    verb: str, args: list[str], cwd: Path, hosts: Sequence[str] = DEFAULT_PUSH_HOSTS
) -> list[Path] | None:
    """What ``git push`` and ``git send-pack`` write besides the repository
    they run in: nothing, or None where the destination may be another
    repository on this machine.

    The repository is the first operand, or push's last ``--repo`` when
    there is none (git 2.54 pushes to the operand when both are given). A
    push resolves a remote name through its URLs and push URLs and every
    rewrite; git reads a name the config does not hold as a URL, a path
    from the top, unless a legacy `.git/remotes` file names it, which fails
    closed. Without a repository, push picks among the branch's
    `pushRemote`, `remote.pushDefault`, the branch's `remote` and `origin`:
    every configured remote and each of those names is read. send-pack
    reads no config. A path is read from the top of the work tree, after
    `git -C sub` too (git 2.54), and placed only when it is this repository
    (`git_is_this_repository`); a network URL only when its host is one of
    ``hosts`` (`git_destination_is_placed`).
    """
    table, push = GIT_TRANSPORT_VERBS[verb]
    parsed = git_transport_operands(args, table)
    if parsed is None:
        return None
    operands, values = parsed
    repository: str | None = operands[0] if operands else None
    if push:
        for name, value in values:
            if name == "--recurse-submodules" and value not in {"check", "no"}:
                # `on-demand` and `only` push each submodule to its own remote.
                return None
            if name == "--repo" and not operands:
                repository = value or None
    elif repository is None:
        return []
    if repository is not None and has_dynamic_markers(repository):
        return None
    state = checkout_state(cwd)
    if state is None:
        return None
    top, _linked, primary = state
    if not push:
        # send-pack reads no config.
        urls = [str(repository)]
    else:
        config = git_push_config(cwd)
        if config is None:
            return None
        if repository is None:
            if git_legacy_remotes(primary):
                return None
            names = [*config.defaults, "origin"]
            urls = [url for each in config.remotes.values() for url in each]
            urls += [name for name in names if name not in config.remotes]
        elif git_remote_nick(repository) and str(repository) in config.remotes:
            urls = config.remotes[str(repository)]
        elif git_remote_nick(repository) and git_legacy_remotes(primary):
            return None
        else:
            urls = [str(repository)]
        urls = [each for url in urls for each in git_rewritten_urls(url, config.rewrites)]
    if not all(git_destination_is_placed(url, top, primary, hosts=hosts) for url in urls):
        return None
    return []


# Git's global options, before the subcommand, as git 2.54 reads them: exact
# names, no abbreviations (`--git-d=x` is refused). Those in
# GIT_GLOBAL_VALUES take the next word or `=<value>`; `--exec-path` and
# `--list-cmds` take a value only with `=`. Any other word fails closed: a
# global that takes the next word moves which word is the subcommand, and
# `git --namespace x init <dir>` once read `x` as the verb.
GIT_GLOBAL_FLAGS = frozenset({
    "-p", "--paginate", "-P", "--no-pager", "--no-replace-objects",
    "--no-lazy-fetch", "--no-optional-locks", "--no-advice", "--bare",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs", "--exec-path", "--html-path", "--man-path",
    "--info-path", "-v", "--version", "-h", "--help",
})
GIT_GLOBAL_VALUES = frozenset({
    "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--attr-source",
})
GIT_GLOBAL_ATTACHED = frozenset({
    *(name for name in GIT_GLOBAL_VALUES if name.startswith("--")),
    "--exec-path", "--list-cmds",
})

# The git verbs this guard places, from git 2.54's `git --list-cmds=main`.
# Each writes only into the repository and its work tree, or names what else
# it writes in words a reader here places (`git_destination_operands`,
# `git_top_relative_outputs`, the runners and program options). Any other
# verb is unproven: an alias (`!` runs a shell command), a `git-<name>` on
# PATH, and the verbs left out on purpose:
# - servers and transports: daemon, shell, upload-pack, receive-pack,
#   upload-archive, http-backend, http-fetch, http-push, remote-* (each
#   serves or writes a repository it is pointed at, or runs a command);
# - mail and foreign tools: send-email, imap-send, p4, quiltimport and
#   subtree;
# - credential, credential-cache and credential-osxkeychain, which run the
#   configured helper or keep secrets outside;
# - hook, whose `run` starts a hook by name, from a folder the session may
#   have written (a `core.hooksPath` inside the worktree);
# - for-each-repo, which runs git in every repository a config list names;
# - merge-index and the merge-* strategy programs, which run a program;
# - init-db (init's old name, which `git_repository_destinations` does not
#   read) and the runners in GIT_UNPLACED_RUNNERS.
GIT_KNOWN_VERBS = frozenset({
    "add", "am", "annotate", "apply", "archive", "backfill", "bisect", "blame",
    "branch", "bugreport", "bundle", "cat-file", "check-attr", "check-ignore",
    "check-mailmap", "check-ref-format", "checkout", "checkout-index", "cherry",
    "cherry-pick", "clean", "clone", "column", "commit", "commit-graph",
    "commit-tree", "config", "count-objects", "credential-store",
    "describe", "diagnose", "diff", "diff-files", "diff-index", "diff-pairs",
    "diff-tree", "fast-export", "fast-import", "fetch", "fetch-pack",
    "fmt-merge-msg", "for-each-ref", "format-patch", "fsck", "fsck-objects",
    "gc", "get-tar-commit-id", "grep", "hash-object", "help", "history",
    "index-pack", "init", "interpret-trailers", "last-modified", "log",
    "ls-files", "ls-remote", "ls-tree", "mailinfo", "mailsplit", "maintenance",
    "merge", "merge-base", "merge-file", "merge-tree", "mktag", "mktree",
    "multi-pack-index", "mv", "name-rev", "notes", "pack-objects",
    "pack-redundant", "pack-refs", "patch-id", "pickaxe", "prune",
    "prune-packed", "pull", "push", "range-diff", "read-tree", "rebase",
    "reflog", "refs", "remote", "repack", "replace", "replay", "repo",
    "request-pull", "rerere", "reset", "restore", "rev-list", "rev-parse",
    "revert", "rm", "send-pack", "shortlog", "show", "show-branch",
    "show-index", "show-ref", "sparse-checkout", "stage", "stash", "status",
    "stripspace", "submodule", "switch", "symbolic-ref", "tag", "unpack-file",
    "unpack-objects", "update-index", "update-ref", "update-server-info", "var",
    "verify-commit", "verify-pack", "verify-tag", "version", "whatchanged",
    "worktree", "write-tree",
})

# The reviewed runners that can run a program named on their line
# (`pnpm exec git`, `npx git`, `mise exec -- git`). Git under one is refused
# in `mutation_path_operands`, as `clone_writers` does in an owned clone.
GIT_RUNNERS = frozenset({"pnpm", "npm", "npx", "yarn", "bun", "mise"})

# Verbs that run a command from a place the guard cannot read: filter-branch
# evals its filters in a temporary tree, difftool and mergetool run a tool
# (`-x <cmd>`, or the configured one) on temporary files. `submodule foreach`
# runs in each submodule and fails closed beside these.
GIT_UNPLACED_RUNNERS = frozenset({"filter-branch", "difftool", "mergetool"})

# Assignments before `git` that change where it writes or what it runs:
# every `GIT_*` name (GIT_DIR, GIT_INDEX_FILE, GIT_TRACE=<file>,
# GIT_CONFIG_COUNT, GIT_EXTERNAL_DIFF, ...), and the editors, pager and
# config homes git reads. All fail closed as unproven, as `--git-dir` does,
# except the names below, which name no file and run nothing, the editors
# as the literal `true` or `:`, and the pagers as `cat`.
GIT_STEERING_NAMES = frozenset({"EDITOR", "VISUAL", "PAGER", "HOME", "XDG_CONFIG_HOME"})
GIT_INERT_ASSIGNMENTS = frozenset({
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE",
    "GIT_TERMINAL_PROMPT",
})
GIT_INERT_VALUES: dict[str, frozenset[str]] = {
    **dict.fromkeys(
        ("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "EDITOR", "VISUAL"),
        frozenset({"true", ":"}),
    ),
    **dict.fromkeys(("GIT_PAGER", "PAGER"), frozenset({"cat"})),
}


def git_prefix_is_inert(prefix: list[str]) -> bool:
    """Whether every assignment before a `git` command, bare or through
    `env`, leaves where git writes and what it runs as they are."""
    for word in prefix:
        assignment = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=.*", word, re.DOTALL)
        if not assignment:
            continue
        name = assignment.group(1)
        if not name.startswith("GIT_") and name not in GIT_STEERING_NAMES:
            continue
        if name in GIT_INERT_ASSIGNMENTS:
            continue
        if shell_option_value(word) in GIT_INERT_VALUES.get(name, frozenset()):
            continue
        return False
    return True


# Variables that steer the git, ssh or curl a runner's own scripts start
# (`GIT_CONFIG_COUNT=1 … pnpm check`, #264), refused before any of
# GENERIC_SCOPED_COMMANDS as before `git` and `curl` themselves: those that
# choose a program, a repository, its index or objects, or a template
# folder (#934). Not every `GIT_*` name, as before `git`: builds have names
# of their own (`GIT_SHA=abc123 make`). `GIT_TRACE=<file>` is read as a path
# (`assigned_paths`), so `GIT_TRACE=1` runs.
RUNNER_STEERING = re.compile(
    r"(?:GIT_(?:CONFIG(?:_[A-Z0-9_]*)?|SSH|SSH_COMMAND|ASKPASS|PROXY_COMMAND|EXTERNAL_DIFF"
    r"|EXEC_PATH|TEMPLATE_DIR|DIR|WORK_TREE|COMMON_DIR|INDEX_FILE|OBJECT_DIRECTORY"
    r"|ALTERNATE_OBJECT_DIRECTORIES|EDITOR|SEQUENCE_EDITOR|PAGER)|CURL_HOME)="
)


def runner_prefix_is_inert(prefix: list[str]) -> bool:
    """Whether no word before a runner, bare or through `env`, assigns a
    variable of `RUNNER_STEERING`, but for the editors and pagers of
    `GIT_INERT_VALUES`."""
    return not any(
        RUNNER_STEERING.match(word)
        and shell_option_value(word) not in GIT_INERT_VALUES.get(word.partition("=")[0], ())
        for word in prefix
    )


# The runners whose assignments `assigned_paths` does not read: each only
# takes a setting or a token from them (`GH_TOKEN=$X gh pr list`).
UNREAD_ASSIGNMENTS = frozenset({"curl", "gh", "rsync", "tar"})


def assigned_paths(
    prefix: list[str], cwd: Path, read_namespaces: tuple[Path, ...] = ()
) -> list[Path] | None:
    """The paths the assignments before a runner name, bare or through `env`,
    read as the same words after `pnpm exec env` are (#934): `TMPDIR=<dir>
    pnpm check` and `NODE_V8_COVERAGE=<dir> make` write there. None when a
    value cannot be read (`TMPDIR=$X`). The shell expands no glob or brace in
    an assignment of its own, so one is the text it is (`DEBUG=* pnpm test`);
    in what `env` is given it does (`env TMPDIR={a,/b} make`). An assignment
    after `if` or `then` is one all the same (#937).

    A `~` in a value names a folder only at its start or right after a `:`,
    so `URL=https://example.com/~user/x` names none; a `~` right after a
    `:` or a later `=` stays unread (`X=a:~user/b`, `X=a=~b/c`). A value of exactly /dev/null writes
    nothing anywhere (`GIT_TRACE=/dev/null pnpm install`)."""
    assignments: list[str] = []
    bare = True
    for word in itertools.dropwhile(lambda word: word in SHELL_CONTROL_WORDS, prefix):
        if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word):
            bare = False
            continue
        if shell_option_value(word) in {"/dev/null"}:
            continue
        protected = word.protected if isinstance(word, ShellWord) else (False,) * len(word)
        literal = tuple(
            kept
            or (bare and character in "*?[{}")
            or (character in {"~"} and word[index - 1] not in {"=", ":"})
            for index, (kept, character) in enumerate(zip(protected, word))
        )
        assignments.append(ShellWord(word, literal))
    return generic_mutation_paths(
        "env", assignments, cwd, read_namespaces=read_namespaces, shell_cwd=cwd,
    )


def git_runner_programs(words: list[str], command_index: int) -> list[str] | None:
    """The commands ``git rebase -x`` and ``git bisect run`` run, as shell
    programs; None where one cannot be placed.

    rebase runs each ``-x``/``--exec`` value through the shell. Every word is
    read, so a value option that swallows ``--`` (``-X -- -x <cmd>``, which
    git 2.54 runs) does not hide one: ``-x <cmd>``, ``-x<cmd>``, an ``x``
    in a short cluster (``-qx``), and ``--exec`` with any abbreviation from
    ``--e`` on, ``=`` or the next word. Reading a value as ``-x`` only
    judges more. bisect runs the words after ``run`` as they are, with no
    shell, so they are quoted back into one program.
    """
    verb = words[command_index]
    args = words[command_index + 1 :]
    if verb == "bisect":
        if not args or args[0] != "run":
            return []
        if len(args) < 2:
            return None
        return [shlex.join(args[1:])]
    if verb != "rebase":
        return []
    programs: list[str] = []
    words = iter(args)
    for word in words:
        if git_long_prefix(word, "--exec"):
            if "=" in word:
                programs.append(shell_option_value(word))
                continue
        elif word.startswith("-") and not word.startswith("--") and "x" in word:
            position = word.index("x")
            # The program is the rest of the word, or the next word.
            if word[position + 1 :]:
                programs.append(shell_slice(word, position + 1))
                continue
        else:
            continue
        program = next(words, None)
        if program is None:
            return None
        programs.append(program)
    return programs


def git_command(words: list[str], cwd: Path | None) -> tuple[int | None, Path | None]:
    """Return the subcommand index and cumulative ``git -C`` directory.

    A global option outside the tables above fails closed, as ``(None, None)``.
    """

    index = 1
    target = cwd
    options = iter(words[1:])
    for option in options:
        if not option.startswith("-"):
            break
        if option == "-C":
            folder = next(options, None)
            if folder is None:
                return None, None
            if target is not None:
                target = resolve_shell_path(folder, target, empty_is_current=True)
                if target is None:
                    return None, None
            index += 2
        elif option in GIT_GLOBAL_VALUES:
            if next(options, None) is None:
                return None, None
            index += 2
        elif option in GIT_GLOBAL_FLAGS or option.partition("=")[0] in GIT_GLOBAL_ATTACHED:
            index += 1
        else:
            return None, None
    return index, target


def tilde_folder(name: str, shell_cwd: Path | None) -> str | None:
    """The folder the shell puts for `~<name>` (#937): the home folder for
    `~`, the shell's own folder for `~+`, that user's home for `~user`.
    None where it cannot be known here: `~+` with no ``shell_cwd``, `~-`
    (the folder before the last `cd`), the directory stack (`~+1`, `~-1`),
    a user this machine lacks (`~nosuchuser`), or a home that is not
    absolute."""
    if name in {"+"}:
        return None if shell_cwd is None else str(shell_cwd)
    if name[:1] in {"+", "-"}:
        return None
    if name:
        try:
            home = pwd.getpwnam(name).pw_dir
        except KeyError:
            return None
    else:
        home = os.path.expanduser("~")
    return home if os.path.isabs(home) else None


def resolve_shell_path(
    raw_value: str, base: Path, empty_is_current: bool = False, shell_cwd: Path | None = None
) -> Path | None:
    """Where ``raw_value`` points from ``base``, as the shell reads it; None
    where that cannot be known. A leading unquoted `~` prefix is expanded
    (`tilde_folder`; ``shell_cwd`` is the folder `~+` names), a quoted one
    is a folder named `~`, and any other unquoted `~` is unread."""
    if empty_is_current and not raw_value:
        return base.resolve()
    if not raw_value or raw_value == "-" or has_dynamic_markers(raw_value):
        return None
    protected = raw_value.protected if isinstance(raw_value, ShellWord) else (False,) * len(raw_value)
    text: str = raw_value
    if raw_value.startswith("~") and not protected[0]:
        prefix, slash, rest = raw_value.partition("/")
        folder = None if any(protected[: len(prefix)]) else tilde_folder(prefix[1:], shell_cwd)
        if folder is None:
            return None
        text = folder + slash + rest
        protected = protected[len(prefix) :]
        raw_value = raw_value[len(prefix) :]
    if any(character in {"~"} and not kept for kept, character in zip(protected, raw_value)):
        return None
    raw = Path(text)
    return (raw if raw.is_absolute() else base / raw).resolve()


def branch_is_read_only(args: list[str]) -> bool:
    if not args:
        return True
    if args == ["--show-current"]:
        return True
    safe_flags = {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "--list",
        "--no-color",
        "--ignore-case",
        "--omit-empty",
        "-v",
        "-vv",
        "--verbose",
    }
    value_options = {
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "--format",
        "--sort",
        "--color",
        "--column",
    }
    list_mode = any(
        arg in {"-a", "--all", "-r", "--remotes", "--list"}
        or any(arg == option or arg.startswith(f"{option}=") for option in value_options)
        for arg in args
    )
    return option_list_is_safe(args, safe_flags, value_options, list_mode)


def remote_is_read_only(args: list[str]) -> bool:
    # Only `-v`/`--verbose` come before the verb; with no verb, a listing.
    words = iter(args)
    verb = next((word for word in words if word not in {"-v", "--verbose"}), None)
    if verb is None:
        return True
    rest = list(words)
    if verb == "get-url":
        return bool(rest) and all(
            item in {"--all", "--push"} or not item.startswith("-") for item in rest
        )
    if verb == "show":
        return bool(rest) and all(
            item == "-n" or not item.startswith("-") for item in rest
        )
    return False


def tag_is_read_only(args: list[str]) -> bool:
    if not args:
        return True
    safe_flags = {
        "-l",
        "--list",
        "--ignore-case",
        "--omit-empty",
        "--no-column",
    }
    value_options = {
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "--format",
        "--sort",
        "--color",
        "--column",
    }
    list_mode = any(arg in {"-l", "--list"} for arg in args)
    return option_list_is_safe(args, safe_flags, value_options, list_mode)


def option_list_is_safe(
    args: list[str],
    safe_flags: set[str],
    value_options: set[str],
    allow_positionals: bool,
) -> bool:
    words = iter(args)
    for item in words:
        if item in safe_flags:
            continue
        if item in value_options:
            if next(words, None) is None:
                return False
            continue
        if any(item.startswith(f"{option}=") for option in value_options):
            continue
        if item.startswith("-") or not allow_positionals:
            return False
    return True


def date_is_read_only(args: list[str]) -> bool:
    """`date` reports a clock unless an argument sets one.

    It needs a parser rather than a place in READ_COMMANDS because two
    unrelated spellings set the system clock: GNU's `-s` / `--set=`, and BSD's
    bare operand (`date 202609121200`), which carries no option at all. Spotting
    the setters is therefore not enough -- an unrecognised word IS a setter --
    so admission is an allowlist and everything else fails closed.

    Deliberately narrow to the forms that mean the same thing on both GNU and
    BSD. `-d`, `-f`, `-j`, `-r` and `-v` are all excluded because they diverge:
    BSD's `-d` sets daylight saving and its `-f` parses a new date and then sets
    the clock, while GNU's `-d` merely displays a given date. The long
    `--date=` / `--reference=` spellings are GNU-only and unambiguous, so they
    stay. This is the same test that keeps `hostname` out.
    """

    flags = {
        "-u", "--utc", "--universal", "-R", "--rfc-email",
        "--help", "--version",
    }
    for item in args:
        if item.startswith("+"):
            continue
        if item in flags:
            continue
        if item == "-I" or re.fullmatch(r"--iso-8601(?:=\w+)?", item):
            continue
        if re.fullmatch(r"-I\w+|--rfc-(?:3339)=\w+", item):
            continue
        if re.fullmatch(r"--(?:date|reference)=.+", item):
            continue
        return False
    return True


SED_LONG_OPTIONS = {
    "expression": "program",
    "file": "unknown",
    "in-place": "writes",
    "line-length": "value",
    "null-data": "flag",
    "zero-terminated": "flag",
    "posix": "flag",
    "quiet": "flag",
    "silent": "flag",
    "regexp-extended": "flag",
    "separate": "flag",
    "sandbox": "flag",
    "unbuffered": "flag",
    "debug": "flag",
    "follow-symlinks": "flag",
    "binary": "flag",
    "help": "flag",
    "version": "flag",
}
SED_BARE_COMMANDS = set("=dDgGhHnNpPxzFlLqQ")
# The short options that take a value, and whether it is a program.
SED_SHORT_VALUES = {"e": True, "l": False}
# A bracket expression from its `[`: `]` first (after any `^`) is a member.
SED_BRACKET = re.compile(r"\[\^?\]?[^\]]*\]")


def sed_is_read_only(args: list[str]) -> bool:
    """Whether `sed` only prints: no in-place edit and no program that writes.

    A sed program writes files itself (`w`/`W`, the `w` flag of `s`) or runs
    commands (`e`, the `e` flag of `s`), so the program is parsed too. A
    script file (`-f`) is unseen code, and a program this parser cannot read
    is refused rather than guessed at.
    """
    programs: list[str] = []
    operands: list[str] = []
    words = iter(args)
    for item in words:
        if item == "--":
            operands.extend(words)
        elif item.startswith("--"):
            name, has_value, attached = item[2:].partition("=")
            kinds = {kind for option, kind in SED_LONG_OPTIONS.items() if option.startswith(name)}
            # An empty name abbreviates every option, `--in-place` among
            # them; no other prefix of `--expression` abbreviates another
            # option, so an ambiguous one never hides a program.
            if not kinds or kinds & {"writes", "unknown"}:
                return False
            if "program" in kinds or "value" in kinds:
                if has_value:
                    value = attached
                else:
                    following = next(words, None)
                    if following is None:
                        return False
                    value = following
                if "program" in kinds:
                    programs.append(value)
        elif shell_option_word(item):
            cluster = item[1:]
            for position, flag in enumerate(cluster):
                if flag in "iIf":
                    return False
                is_program = SED_SHORT_VALUES.get(flag)
                if is_program is not None:
                    # The value is the rest of the cluster, or the next word.
                    value = cluster[position + 1 :]
                    if not value:
                        following = next(words, None)
                        if following is None:
                            return False
                        value = following
                    if is_program:
                        programs.append(value)
                    break
                if flag not in "nsuzrEb":
                    return False
        else:
            operands.append(item)
    if not programs:
        if not operands:
            return False
        programs.append(operands[0])
    script = "\n".join(programs)
    # GNU sed ends a regex at the first unescaped delimiter; BSD sed skips
    # delimiters inside a bracket expression. Both readings must be safe.
    return all(sed_program_is_read_only(script, brackets) for brackets in (False, True))


def sed_delimited(script: str, index: int, delimiter: str, brackets: bool) -> int | None:
    """Index just past the part of `script` ending at `delimiter`, or None."""
    while index < len(script):
        char = script[index]
        if char == "\\":
            index += 2
            continue
        if char == "\n" and delimiter != "\n":
            return None
        if brackets and char == "[":
            bracket = SED_BRACKET.match(script, index)
            if bracket is None:
                return None
            index = bracket.end()
            continue
        index += len(char)
        if char == delimiter:
            return index
    return None


def sed_line_end(script: str, index: int) -> int:
    """Index of the end of a text argument, following `\\`-newline continuations."""
    while index < len(script):
        char = script[index]
        if char == "\\":
            index += 2
            continue
        if char == "\n":
            return index
        index += len(char)
    return index


# A regex address from its first character: `/`, or `\` and its delimiter.
SED_ADDRESS = re.compile(r"/|\\([\s\S])")
# What may follow a regex address, a bare command, and end a label.
SED_ADDRESS_FLAGS = re.compile(r"[IM]*")
SED_BARE_TAIL = re.compile(r"[ \t0-9]*")
SED_LABEL = re.compile(r"[^;\n}]*")
# `s` and `y`, and whether each is `s` (a pattern BSD reads brackets in, and
# flags after it).
SED_REPLACE_COMMANDS = {"s": True, "y": False}


def sed_program_is_read_only(script: str, brackets: bool) -> bool:
    index = 0
    while index < len(script):
        char = script[index]
        if char in " \t\n;{}!":
            index += len(char)
            continue
        if char == "#":
            index = sed_line_end(script, index)
            continue
        # Addresses: a line number, `$`, `first~step`, `+N`, or a regex.
        if char.isdigit() or char in "$,~+":
            index += len(char)
            continue
        address = SED_ADDRESS.match(script, index)
        if address:
            end = sed_delimited(script, address.end(), address.group(1) or "/", brackets)
            if end is None:
                return False
            index = SED_ADDRESS_FLAGS.match(script, end).end()
            continue
        index += len(char)
        if char in "wWe":
            return False
        if char in SED_BARE_COMMANDS:
            index = SED_BARE_TAIL.match(script, index).end()
            continue
        if char in "aicrR":
            index = sed_line_end(script, index)
            continue
        if char in ":bTtv":
            index = sed_label_end(script, index)
            continue
        substitute = SED_REPLACE_COMMANDS.get(char)
        if substitute is None:
            return False
        delimiter = script[index : index + 1]
        if not delimiter or delimiter in "\\\n":
            return False
        index += len(delimiter)
        # The pattern, then the replacement or the second set.
        end = sed_delimited(script, index, delimiter, brackets and substitute)
        if end is None:
            return False
        end = sed_delimited(script, end, delimiter, False)
        if end is None:
            return False
        index = end
        if substitute:
            for flag in script[index:]:
                if not (flag.isdigit() or flag in "gpiImMwe"):
                    break
                if flag in "we":
                    return False
                index += len(flag)
    return True


def sed_label_end(script: str, index: int) -> int:
    """End of a label: GNU stops at `;`, so the rest is parsed as commands."""
    return SED_LABEL.match(script, index).end()


def node_is_read_only(args: list[str]) -> bool:
    """Node asked only to identify itself.

    Node is an interpreter, and the guard already knows it:
    NON_SHELL_INLINE_INTERPRETERS denies `-e` and `-p`, and
    `mutation_path_operands` denies a script file because no parser can prove
    what opaque program text writes. Both denials are correct and both stay.
    This admits the version and help queries alone, which run no program, and
    requires at least one of them -- a bare `node` opens a REPL that can
    execute anything.

    The spellings are NOT shared with the shell interpreters below. For node
    `-v` is the version; for bash `-v` is verbose mode, which still executes
    every command. One set covering both would quietly allow `bash -v`.
    """

    return bool(args) and all(
        item in {"-v", "--version", "-h", "--help"} for item in args
    )


# Claude Code 2.1.326 prints its version and returns before it loads anything
# when its arguments are exactly one of these, alone or followed by
# `--verbose` (which adds the commit). Any other word, `--help` or a second
# `-v` included, starts the full CLI, which writes its config and logs.
CLAUDE_VERSION_FLAGS = frozenset({"--version", "-v", "-V"})


def claude_runtime_is_moved() -> bool:
    """Whether the hook's environment may load a program into `claude`.

    The hook's environment stands for the Bash tool's. The native build is a
    Bun executable, and `BUN_OPTIONS=--preload <file>` runs that file before
    the version prints (seen on 2.1.326); an npm install runs under node,
    where `NODE_OPTIONS=--require` does the same. Every `BUN_` variable
    counts, set to anything, refusing too much rather than too little.
    """

    return any(
        value and (key.startswith("BUN_") or key == "NODE_OPTIONS")
        for key, value in os.environ.items()
    )


CLAUDE_WORD = re.compile(r"(?<![\w-])claude(?![\w-])")
CLAUDE_RUNTIME_ASSIGNMENT = re.compile(r"(?<![\w-])(?:BUN_\w*|NODE_OPTIONS)\+?=")


def claude_environment_is_moved(command: str) -> bool:
    """Whether ``command`` runs claude and assigns a `BUN_` variable or
    `NODE_OPTIONS`, read off the whole text as `curl_environment_is_moved`
    is: an assignment the segment parser strips (`BUN_OPTIONS=x claude -v`)
    or one outside a `$(...)` or `bash -c` still meets the claude in it."""

    return bool(CLAUDE_WORD.search(command) and CLAUDE_RUNTIME_ASSIGNMENT.search(command))


def claude_is_read_only(args: list[str]) -> bool:
    """`claude` asked for its version, in the one form that loads nothing.

    With HOME, CLAUDE_CONFIG_DIR, TMPDIR, the XDG folders and the working
    directory empty, these forms left all of them empty (2.1.326). A
    variable set on the same line already leaves the line unproven.
    """

    return (
        len(args) in (1, 2)
        and args[0] in CLAUDE_VERSION_FLAGS
        and args[1:] in ([], ["--verbose"])
        and not claude_runtime_is_moved()
    )


def shell_interpreter_is_read_only(args: list[str]) -> bool:
    """A shell that reports itself, or parses a program without running it.

    `-n` is noexec: the shell reads its program, parses it, and never runs a
    command. That is the only way a session can syntax-check the shell
    libraries in the repository that it is editing, and it writes nothing.

    The exclusions carry the proof. Option scanning stops at the first
    operand, because a `-n` AFTER the script name is a positional parameter
    and the program then executes normally. `-i` is refused because an
    interactive shell IGNORES `-n`. `-o`, `+o`, `-O`, `+O` and every long
    option but the two queries are refused because their values name options
    this parser does not interpret, and `-c` is refused so that the reviewed
    spelling cannot become an arbitrary program if the noexec requirement is
    ever relaxed.

    Only `--version` and `--help` count as queries: bash's `-v` is verbose.
    """

    if args and all(item in {"--version", "--help"} for item in args):
        return True
    noexec = False
    for item in args:
        if item in {"--", "-"} or not item.startswith("-"):
            break
        if not re.fullmatch(r"-[nvx]+", item):
            return False
        noexec = noexec or "n" in item
    return noexec


# adb drives an Android device; it runs nothing on the host but itself. What
# it can do to the host is fixed by its subcommand, so it gets a parser of its
# own rather than a place in READ_COMMANDS or GENERIC_SCOPED_COMMANDS: the
# first would claim `adb pull` writes nothing, the second would read the
# device path in `adb push app.apk /data/local/tmp` as a host destination.
#
# Three tiers. `adb_is_read_only` admits what changes neither the host nor the
# device, from any checkout. `adb_mutation_paths` names what the rest write on
# the HOST -- `pull`'s local destination, a bugreport, a backup, a key pair --
# so those are confined like any other operand. Everything else it lists
# changes only the device (install, uninstall, push, `shell pm clear`, port
# forwards, reboot); those write nothing in any checkout, and run from this
# session's own worktree, which is where the reviewed runners run (a
# deliberate choice: a device is no checkout, but its writes stay behind the
# same ownership gate as every other runner's).
#
# Every adb client starts the adb server when none is running. Its state lives
# under ~/.android and $TMPDIR, never in a checkout, and no operand names it --
# but the environment can (ANDROID_USER_HOME, TMPDIR), which is why
# `mutation_directories` takes an adb behind an assignment or wrapper out of
# the read-only tier.
ADB_FLAGS = {"-d", "-e"}
ADB_VALUE_OPTIONS = {"-s", "-t", "-H", "-P"}
ADB_READ_SUBCOMMANDS = {
    "devices",
    "features",
    "get-devpath",
    "get-serialno",
    "get-state",
    "help",
    "host-features",
    "version",
}
ADB_WAIT = re.compile(
    r"wait-for(?:-(?:usb|local|any))?"
    r"-(?:device|recovery|rescue|sideload|bootloader|disconnect)"
)
# Subcommands whose only host effect is reading host files or talking to the
# server. `emu` and `ppp` are absent on purpose: the emulator console can
# write host files (`screenrecord start <file>`), and `ppp` runs a host pppd.
ADB_DEVICE_SUBCOMMANDS = {
    *ADB_READ_SUBCOMMANDS,
    "connect",
    "disable-verity",
    "disconnect",
    "enable-verity",
    "exec-in",
    "exec-out",
    "forward",
    "install",
    "install-multi-package",
    "install-multiple",
    "jdwp",
    "kill-server",
    "logcat",
    "mdns",
    "pair",
    "push",
    "reboot",
    "reboot-bootloader",
    "reconnect",
    "remount",
    "restore",
    "reverse",
    "root",
    "shell",
    "sideload",
    "start-server",
    "sync",
    "tcpip",
    "track-devices",
    "uninstall",
    "unroot",
    "usb",
}
# logcat options that leave the device's log buffers as they are. Mutators are
# absent and so refused: -c clears, -G and -P set the buffer size and prune
# list, -f/-r/-n write a file ON THE DEVICE (logcat runs there; it is not a
# host write). `-g` and `-p` only print what `-G` and `-P` would set.
LOGCAT_FLAGS = set("BDLSdgsp")
LOGCAT_VALUE_FLAGS = set("Tbemtv")
LOGCAT_LONG = re.compile(
    r"--(?:binary|dividers|last|print|statistics|wrap"
    r"|(?:buffer|format|max-count|pid|regex|uid)=.+)"
)
# The device's own shell re-parses `adb shell`'s words joined by spaces, with
# no escaping, so one quoted word can carry `;`, `|`, `>` or a newline to the
# device. A device command is read-only only when the joined line holds none of
# that: the reviewed characters plus the space, and nothing else.
DEVICE_LINE = re.compile(r"[A-Za-z0-9_.:/=,@%+ -]*")
PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
PM_LISTS = {
    "features",
    "instrumentation",
    "libraries",
    "packages",
    "permission-groups",
    "permissions",
    "users",
}


# Variables that move where the adb server writes on ANY call: its log and its
# key pair. A value given one of these is a destination like an operand.
ADB_STATE_ASSIGNMENT = re.compile(
    r"(?:TMPDIR|HOME|ANDROID_SDK_HOME|ANDROID_USER_HOME|ANDROID_PREFS_ROOT"
    r"|ANDROID_ADB_LOG_PATH)=(.*)",
    re.DOTALL,
)


def adb_state_paths(words: list[str], cwd: Path) -> list[Path] | None:
    """Destinations named by state-moving assignments among ``words``.

    Applied to an adb command's own prefix, and to an assignment-only segment
    whatever follows it: TMPDIR and HOME are already exported, so `TMPDIR=x;`
    reaches every later command on the line, nested shells included. A value
    that cannot be resolved (empty, or a `$VAR`) fails closed.
    """

    values = [
        match.group(1)
        for word in words
        if (match := ADB_STATE_ASSIGNMENT.fullmatch(word))
    ]
    return resolve_mutation_paths(values, cwd)


def adb_subcommand(args: list[str]) -> int | None:
    """Index of adb's subcommand past the reviewed global options, or None.

    `-L` (a server socket, which may be a host filesystem path) and `-a` (the
    server listens on every interface) are not reviewed, so they fail closed
    along with any other unrecognised option. So does an attached value
    (`-sSERIAL`): adb's own reading of `-s<word>` depends on the word, and a
    prefix match here would take `-shell` for `-s hell`.
    """

    index = 0
    words = iter(args)
    for item in words:
        if item in ADB_FLAGS:
            index += 1
        elif item in ADB_VALUE_OPTIONS:
            if next(words, None) is None:
                return None
            index += 2
        elif item.startswith("-") and item not in {"--version", "--help"}:
            return None
        else:
            return index
    return None


def logcat_is_read_only(args: list[str]) -> bool:
    """logcat asked to print, never to clear, resize, prune or write a file.

    An allowlist over each short-option cluster: `-dc` must not pass because
    its first letter does. A value option ends its cluster, taking the rest of
    the word or the next one. Positionals are filterspecs (`ReactNativeJS:V`,
    `*:S`); adb escapes each before the device shell sees it, so they carry no
    command.
    """

    words = iter(args)
    for item in words:
        if item.startswith("--"):
            if not LOGCAT_LONG.fullmatch(item):
                return False
        elif shell_option_word(item):
            for position, letter in enumerate(item[1:], start=1):
                if letter in LOGCAT_VALUE_FLAGS:
                    # Its value is the rest of the word, or the next word.
                    if not item[position + 1 :] and next(words, None) is None:
                        return False
                    break
                if letter not in LOGCAT_FLAGS:
                    return False
    return True


def dumpsys_is_read_only(args: list[str]) -> bool:
    """dumpsys listing services, or dumping one, without a service command.

    A service reads dumpsys's trailing words as its own arguments, and several
    act on them: `battery set level 5`, `battery unplug`, `deviceidle
    force-idle`, `gfxinfo <pkg> reset`, `batterystats --reset`. So past the
    service name only a package name and the plain dump options are admitted;
    any other word sends the command to the device-mutation tier.
    """

    if not args or args == ["-l"]:
        return True
    service, rest = args[0], args[1:]
    return not service.startswith("-") and all(
        PACKAGE_NAME.fullmatch(item) or item in {"-a", "-c", "-h", "--checkin"}
        for item in rest
    )


def device_command_is_read_only(line: str) -> bool:
    """A device shell command line that only reads.

    Split here exactly as the device shell will split it, which is only sound
    because `DEVICE_LINE` leaves nothing in the line but words and spaces.
    """

    if not DEVICE_LINE.fullmatch(line):
        return False
    words = line.split()
    if not words:
        return False
    name, args = words[0], words[1:]
    if name == "getprop":
        return len(args) <= 2
    if name == "pm":
        if args[:1] == ["path"]:
            return len(args) >= 2
        return args[:1] == ["list"] and len(args) >= 2 and args[1] in PM_LISTS
    if name == "dumpsys":
        return dumpsys_is_read_only(args)
    if name == "logcat":
        return logcat_is_read_only(args)
    return name in {"pidof", "ps"}


def adb_is_read_only(args: list[str]) -> bool:
    """adb that changes neither this host's files nor the device.

    `logcat` without `-d` streams until interrupted. That is a long command,
    not a mutation, so it is admitted; it is the caller's job not to wait on
    it.
    """

    index = adb_subcommand(args)
    if index is None:
        return False
    subcommand, *rest = args[index:]
    if subcommand in {"--version", "--help", "help", "version"}:
        return not rest
    if subcommand == "devices":
        return all(item == "-l" for item in rest)
    if subcommand in ADB_READ_SUBCOMMANDS or ADB_WAIT.fullmatch(subcommand):
        return not rest
    if subcommand == "logcat":
        return logcat_is_read_only(rest)
    options = ADB_SHELL_OPTIONS.get(subcommand)
    if options is not None:
        return device_command_is_read_only(" ".join(without_leading(rest, options)))
    return False


# `adb shell`'s own options before the device command (`exec-out` takes none).
ADB_SHELL_OPTIONS: dict[str, frozenset[str]] = {
    "shell": frozenset({"-n", "-T", "-t", "-x"}),
    "exec-out": frozenset(),
}


def without_leading(words: list[str], options: frozenset[str]) -> list[str]:
    """``words`` from the first one that is not among ``options``."""

    for position, word in enumerate(words):
        if word not in options:
            return words[position:]
    return []


def adb_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """HOST paths an adb command writes; None when it is not reviewed.

    Device paths are never resolved: `/sdcard/x` in `adb pull /sdcard/x` names
    the phone. The directory the command runs in is already counted by the
    caller, which covers every default destination (`pull` with one operand,
    a bare `bugreport`, `backup.ab`).
    """

    index = adb_subcommand(args)
    if index is None:
        return None
    subcommand, *rest = args[index:]
    if subcommand == "pull":
        # Only pull's own options, each with its arity: an unreviewed option
        # that took a value could hide the real destination among the
        # positionals, so it fails closed instead of being skipped.
        positionals: list[str] = []
        words = iter(rest)
        for item in words:
            if item == "-z":
                if next(words, None) is None:
                    return None
            elif item.startswith("-"):
                if item not in {"-a", "-Z"}:
                    return None
            else:
                positionals.append(item)
        # The destination is the last of two operands or more.
        return resolve_mutation_paths(positionals[1:][-1:], cwd)
    if subcommand == "bugreport":
        if len(rest) > 1 or any(item.startswith("-") for item in rest):
            return None
        return resolve_mutation_paths(rest, cwd)
    if subcommand == "backup":
        # `-f<file>` attached is not read.
        if any(item.startswith("-f") and item[2:] for item in rest):
            return None
        words = iter(rest)
        # The search takes the words up to the first `-f`.
        if "-f" not in words:
            return []
        file = next(words, None)
        if file is None:
            return None
        return resolve_mutation_paths([file], cwd)
    if subcommand == "keygen":
        if len(rest) != 1:
            return None
        (key,) = rest
        return resolve_mutation_paths([key, f"{key}.pub"], cwd)
    if subcommand in ADB_DEVICE_SUBCOMMANDS or ADB_WAIT.fullmatch(subcommand):
        return []
    return None


def segment_is_read_only(words: list[str]) -> bool:
    if not words:
        return True
    _program, *args = words
    name = os.path.basename(words[0])
    if words[0] != name:
        # A path-qualified executable may be a repository-controlled shim. It
        # cannot inherit any trusted bare command's read-only behavior.
        return False
    if has_dynamic_markers(words[0]) and words[0] not in {"[", "[["}:
        # `$cmd args` runs whatever the expansion names. A lone `[` or `[[`
        # opens no glob: the test builtin and keyword.
        return False
    if name in READ_COMMANDS:
        # No option and no operand of these writes, so no expansion can.
        return True
    if name not in OWN_EXPANSION_RULES and not expansions_are_inert(name, args):
        return False
    if name in {"awk", "gawk", "mawk", "nawk"}:
        return awk_is_read_only(args)
    if name == "sort":
        return sort_is_read_only(args)
    if name == "uniq":
        return uniq_is_read_only(args)
    if name == "xargs":
        return xargs_is_read_only(args)
    if name == "tee":
        return tee_is_read_only(args)
    if name == "gh":
        return gh_is_read_only(args)
    if name == "file":
        return file_is_read_only(args)
    if name == "base64":
        return base64_is_read_only(args)
    if name == "openssl":
        return openssl_is_read_only(args)
    if name == "curl":
        return curl_is_read_only(args)
    if name == "printf":
        return printf_is_read_only(args)
    if name == "cd":
        # One operand, after a `--` or not.
        match args:
            case ["--"]:
                return False
            case [_] | ["--", _]:
                return True
        return False
    if name == "git":
        return git_is_read_only(words)
    if name == "env":
        # Bare `env` prints the environment, as `printenv` does. With any
        # operand it is a wrapper that runs a program, which stays unproven.
        return not args
    if name == "find":
        write_actions = {
            "-delete",
            "-exec",
            "-execdir",
            "-ok",
            "-okdir",
            "-fls",
            "-fprint",
            "-fprint0",
            "-fprintf",
        }
        return not any(word in write_actions for word in args)
    if name == "rg":
        executable_options = {"--pre", "--hostname-bin"}
        return not any(
            word in executable_options
            or any(word.startswith(f"{option}=") for option in executable_options)
            for word in args
        )
    if name == "sed":
        return sed_is_read_only(args)
    if name == "date":
        return date_is_read_only(args)
    if name in {"node", "nodejs"}:
        return node_is_read_only(args)
    if name == "claude":
        return claude_is_read_only(args)
    if name == "adb":
        return adb_is_read_only(args)
    if name in SHELL_INTERPRETERS:
        return shell_interpreter_is_read_only(args)
    if name == "for":
        return for_header_is_read_only(words)
    if name == "read":
        return read_is_read_only(args)
    return False


# zsh's own lowercase parameters (`print -l ${(k)parameters}` with zsh/parameter
# and zsh/mapfile loaded). Several steer what runs or what is written: `path`
# and `commands` command lookup, `cdpath` where cd lands, `functions` and
# `aliases` what a word means, `mapfile` writes files.
SHELL_SPECIAL_LOWERCASE = frozenset(
    "_ aliases argv builtins cdpath commands dirstack dis_aliases dis_builtins "
    "dis_functions dis_functions_source dis_galiases dis_patchars dis_reswords "
    "dis_saliases fignore fpath funcfiletrace funcsourcetrace funcstack functions "
    "functions_source functrace galiases histchars history historywords jobdirs "
    "jobstates jobtexts keymaps mailpath manpath mapfile module_path modules "
    "nameddirs options parameters patchars path pipestatus prompt psvar reswords "
    "saliases signals status termcap terminfo userdirs usergroups watch widgets "
    "zsh_eval_context zsh_scheduled_events".split()
)


def assignable_name(name: str) -> bool:
    """A variable a loop or `read` may set without changing anything but itself.

    Lowercase only: bash's and zsh's lookup and repository variables (PATH,
    CDPATH, BASH_ENV, GIT_DIR) are uppercase. Not one of zsh's lowercase
    specials, and not exported here: an exported name (`npm_config_prefix`)
    reaches every child process. This hook cannot see what the Bash tool's
    shell exports, so `mutation_directories` also refuses any write on a
    line that sets one; only all-read lines rely on this check alone.
    """

    return (
        re.fullmatch(r"[a-z_][a-z0-9_]*", name) is not None
        and name not in SHELL_SPECIAL_LOWERCASE
        and name not in os.environ
        and not name.startswith(("npm_", "pnpm_"))
    )


def for_header_is_read_only(words: list[str]) -> bool:
    """`for NAME in WORDS` only sets a shell variable; the body is its own segments.

    The listed words are expanded, never run (backticks are refused by the
    scanner, and a `$(...)` it admits is read-only), so the header writes
    nothing. Only
    the bare unquoted keyword is syntax: `"for"` runs a program named for.
    The arithmetic form `for ((...))` stays unproven. The name must be
    `assignable_name`.
    """

    keyword = words[0]
    if not isinstance(keyword, ShellWord) or keyword.quote_start is not None:
        return False
    if len(words) < 2 or not assignable_name(words[1]):
        return False
    # `for NAME` alone, or `for NAME in ...`.
    return words[2:3] in ([], ["in"])


def read_is_read_only(args: list[str]) -> bool:
    """The `read` builtin reads stdin into `assignable_name` variables.

    Only `-r` and `-s`, the flags bash and zsh read alike and that take no
    value. The rest differ: zsh's `-p` reads the coprocess, so the next word
    is a name and not bash's prompt; its `-e` echoes instead of assigning;
    `-a` is bash's array and not a zsh option. With no name it sets REPLY.
    zsh's `read name?prompt` form is not an identifier, so it stays unproven.
    """

    names: list[str] = []
    words = iter(args)
    for option in words:
        if option == "--":
            break
        if not option.startswith("-"):
            names.append(option)
            break
        if re.fullmatch(r"-[rs]+", option) is None:
            return False
    names.extend(words)
    return all(assignable_name(name) for name in names)


def long_option_kinds(word: str, table: dict[str, str]) -> tuple[str, str | None] | None:
    """The kind of a GNU long option, its abbreviations included, and its value.

    GNU getopt accepts any unambiguous prefix (`--out` is `--output`), so a
    prefix of a writing option is refused even when it is ambiguous. None when
    the word names no option, more than one, or one that writes.
    """

    name, has_value, value = word[2:].partition("=")
    if not name:
        return None
    kinds = {kind for option, kind in table.items() if option.startswith(name)}
    exact = table.get(name)
    if "writes" in kinds or not kinds:
        return None
    if exact is not None:
        kind = exact
    else:
        try:
            # An abbreviation of options of one kind; of two kinds, unread.
            (kind,) = kinds
        except ValueError:
            return None
    return kind, value if has_value else None


def option_words_are_read_only(
    args: list[str],
    flags: str,
    values: str,
    writes: str,
    long_options: dict[str, str],
) -> list[str] | None:
    """Operands of a getopt command when no option it is given writes.

    ``flags`` take no value, ``values`` take one (attached or the next word),
    ``writes`` are refused. Long options map to `flag`, `value`, `optional`
    or `writes`.
    """

    operands: list[str] = []
    words = iter(args)
    for item in words:
        if item == "--":
            return operands + list(words)
        if item.startswith("--"):
            parsed = long_option_kinds(item, long_options)
            if parsed is None:
                return None
            # A value option with its value in the next word.
            if parsed == ("value", None) and next(words, None) is None:
                return None
        elif shell_option_word(item):
            cluster = item[1:]
            for position, flag in enumerate(cluster):
                if flag in writes:
                    return None
                if flag in values:
                    # getopt takes the rest of the word as the value, but a
                    # value that spells a writing option is refused anyway:
                    # no reading here rests on one getopt's choice. The
                    # letters before this one were flags, so any writing
                    # letter in the cluster is in the value.
                    if any(letter in writes for letter in cluster):
                        return None
                    if not cluster[position + 1 :] and next(words, None) is None:
                        return None
                    break
                if flag not in flags:
                    return None
        else:
            operands.append(item)
    return operands


# "writes" refuses the option. `--files0-from` is among them: the operands it
# reads from a file are words this parser never sees.
SORT_LONG_OPTIONS = {
    "batch-size": "value", "buffer-size": "value", "check": "optional",
    "compress-program": "writes", "debug": "flag", "dictionary-order": "flag",
    "field-separator": "value", "files0-from": "writes",
    "general-numeric-sort": "flag", "help": "flag", "human-numeric-sort": "flag",
    "ignore-case": "flag", "ignore-leading-blanks": "flag",
    "ignore-nonprinting": "flag", "key": "value", "merge": "flag",
    "month-sort": "flag", "numeric-sort": "flag", "output": "writes",
    "parallel": "value", "random-sort": "flag", "random-source": "value",
    "reverse": "flag", "sort": "value", "stable": "flag",
    "temporary-directory": "writes", "unique": "flag", "version": "flag",
    "version-sort": "flag", "zero-terminated": "flag",
}


def sort_is_read_only(args: list[str]) -> bool:
    """`sort` prints unless `-o` names an output, `-T` a directory it writes
    temporary files in, or `--compress-program` a program it runs. A short
    cluster is read as getopt reads it: in `-to` the `o` is `-t`'s value."""

    return (
        option_words_are_read_only(
            args, flags="bcCdfghiMmnRrsuVz", values="kSt", writes="oT",
            long_options=SORT_LONG_OPTIONS,
        )
        is not None
    )


UNIQ_LONG_OPTIONS = {
    "all-repeated": "optional", "check-chars": "value", "count": "flag",
    "group": "optional", "help": "flag", "ignore-case": "flag",
    "repeated": "flag", "skip-chars": "value", "skip-fields": "value",
    "unique": "flag", "version": "flag", "zero-terminated": "flag",
}


def uniq_is_read_only(args: list[str]) -> bool:
    """`uniq [input [output]]`: a second operand is the file it writes."""

    parsed = option_words_are_read_only(
        args, flags="cdDiuz", values="fsw", writes="", long_options=UNIQ_LONG_OPTIONS,
    )
    return parsed is not None and len(parsed) <= 1


XARGS_LONG_OPTIONS = {
    "arg-file": "value", "delimiter": "value", "eof": "optional", "exit": "flag",
    "help": "flag", "interactive": "flag", "max-args": "value",
    "max-chars": "value", "max-lines": "optional", "max-procs": "value",
    "no-run-if-empty": "flag", "null": "flag", "open-tty": "flag",
    "process-slot-var": "writes", "replace": "optional", "show-limits": "flag",
    "verbose": "flag", "version": "flag",
}


def xargs_is_read_only(args: list[str]) -> bool:
    """`xargs` runs one command with words from its input appended.

    Those words are unknown, so the command must be read-only whatever its
    words are: a bare member of READ_COMMANDS. With no command it runs echo.
    The value-taking options are read as GNU and BSD take them; `-i` and `-l`
    take theirs attached only.
    """

    def literal(word: str) -> bool:
        # `-I {}`: an empty brace pair is no brace expansion in bash or zsh.
        return not has_dynamic_markers(word.replace("{}", ""))

    command: str | None = None
    words = iter(args)
    for item in words:
        if not literal(item):
            return False
        if item == "--":
            command = next(words, None)
            break
        if item.startswith("--"):
            parsed = long_option_kinds(item, XARGS_LONG_OPTIONS)
            if parsed is None:
                return False
            # A value option with its value in the next word.
            if parsed == ("value", None):
                following = next(words, None)
                if following is None or not literal(following):
                    return False
        elif not shell_option_word(item):
            command = item
            break
        else:
            cluster = item[1:]
            for position, flag in enumerate(cluster):
                if flag in "nLPsdEIJRSa":
                    # Its value is the rest of the cluster, or the next word.
                    if not cluster[position + 1 :]:
                        following = next(words, None)
                        if following is None or not literal(following):
                            return False
                    break
                if flag in "il":
                    break
                if flag not in "0rtpxo":
                    return False
    if command is None:
        return True
    # A member of READ_COMMANDS is a bare name, never a path.
    return not has_dynamic_markers(command) and command in READ_COMMANDS


def tee_is_read_only(args: list[str]) -> bool:
    """`tee` with /dev/null as every file only copies stdin to stdout."""

    files: list[str] = []
    options = True
    for item in args:
        if options and item == "--":
            options = False
            continue
        if options and (
            item in {"--append", "--ignore-interrupts", "--output-error"}
            or item.startswith("--output-error=")
            or re.fullmatch(r"-[aip]+", item)
        ):
            continue
        # Any other option word is a file here, and no option is /dev/null.
        files.append(item)
    return all(item == os.devnull and expansion_risk(item) is None for item in files)


def file_is_read_only(args: list[str]) -> bool:
    """`file` reports types; `-C` compiles a magic file, which it writes."""

    for item in args:
        if item == "--":
            return True
        # `--` itself returned above; `--=x` names nothing but `--compile`'s prefix.
        if item.startswith("--") and "--compile".startswith(item.partition("=")[0]):
            return False
        if item.startswith("-") and not item.startswith("--") and "C" in item:
            return False
    return True


def base64_is_read_only(args: list[str]) -> bool:
    """`base64`, or `base64 -d`, from stdin or one input file to stdout.

    macOS's base64 writes a file with `-o`/`--output` and takes no operand;
    GNU's takes one input file. Any other option is refused.
    """

    operands = [word for word in args if word not in {"-d", "-D", "--decode"}]
    return len(operands) <= 1 and not any(shell_option_word(word) for word in operands)


# `openssl x509` options that only print what a certificate holds. Left out:
# `-out`, the signing and CA options, and `-engine`/`-provider*`, which load code.
OPENSSL_X509_FLAGS = frozenset({
    "-noout", "-text", "-subject", "-issuer", "-dates", "-startdate", "-enddate",
    "-serial", "-fingerprint", "-sha1", "-sha256", "-sha512", "-purpose",
    "-pubkey", "-modulus", "-hash", "-subject_hash", "-issuer_hash", "-email",
    "-ocsp_uri", "-ocspid", "-alias",
})
OPENSSL_X509_VALUES = frozenset({"-in", "-inform", "-nameopt", "-certopt", "-ext", "-checkend"})


def openssl_is_read_only(args: list[str]) -> bool:
    """`openssl x509` printing a certificate from stdin or `-in`."""

    if args[:1] != ["x509"]:
        return False
    words = iter(args[1:])
    for word in words:
        if word in OPENSSL_X509_FLAGS:
            continue
        if word not in OPENSSL_X509_VALUES or next(words, None) is None:
            return False
    return True


# curl options that only shape a request or what it prints, read 2026-11-17
# against curl 8.7.1. Every other option is refused, and so is any spelling
# but these exact ones (an abbreviation, a `--name=value`, `--`). Left out:
# every option that writes a file (`-o` but for /dev/null, `-O`, `-D`, `-c`,
# `--trace*`, `--stderr`, `--libcurl`, `--etag-save`, `--hsts`, `--alt-svc`),
# that sends a body (`-d`, `-F`, `-T`, `--json`), and `-K`/`--config`, whose
# file may set any of them.
CURL_SHORT_FLAGS = frozenset("sSfLIivkGgq46")
CURL_SHORT_VALUES = frozenset("HAemuXrwo")
CURL_LONG_FLAGS = frozenset({
    "--silent", "--show-error", "--fail", "--fail-with-body", "--location",
    "--head", "--include", "--verbose", "--insecure", "--get", "--globoff",
    "--disable", "--ipv4", "--ipv6", "--compressed", "--no-progress-meter",
    "--http1.1", "--http2",
})
CURL_LONG_VALUES = {
    "--header": "-H", "--user-agent": "-A", "--referer": "-e",
    "--max-time": "-m", "--user": "-u", "--request": "-X", "--range": "-r",
    "--write-out": "-w", "--output": "-o", "--connect-timeout": "",
    "--retry": "", "--retry-delay": "", "--retry-max-time": "",
    "--max-redirs": "", "--url": "",
}
CURL_URL = re.compile(r"(?:https?|file)://", re.IGNORECASE)


def curl_value_is_read_only(option: str, value: str) -> bool:
    """Whether ``value`` for curl's ``option`` (its short letter) writes nothing."""

    match option:
        case "-X":
            return value in {"GET", "HEAD"}
        case "-o":
            return value == "/dev/null"
        case "-w":
            return not curl_write_out_writes(value) and not has_dynamic_markers(value)
    return True


def curl_write_out_writes(value: str) -> bool:
    """A `-w` format that reads its format from a file or names one to write.

    `@file` reads the format from a file, which may hold `%output{}`.
    `%output{file}` (curl 8.3) sends the rest of the format to that file.
    """

    return value.startswith("@") or "%output" in value.lower()


def curl_default_configs() -> list[Path]:
    """Every file curl may read as its default config, generously.

    curl 8.7.1 looks in `$CURL_HOME/.curlrc`, `$XDG_CONFIG_HOME/curlrc` and
    `$HOME/.curlrc`, then the passwd home. Both names are tried under each
    folder, and `.config/curlrc` under each home, so a layout another release
    reads is counted too.
    """

    folders: list[Path] = []
    for name in ("CURL_HOME", "XDG_CONFIG_HOME", "HOME"):
        value = os.environ.get(name)
        if value:
            folders.append(Path(value))
    try:
        folders.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (KeyError, OSError):
        pass  # no passwd entry: curl finds no home there either
    files: list[Path] = []
    for folder in folders:
        files += [folder / ".curlrc", folder / "curlrc", folder / ".config" / "curlrc"]
    return files


def curl_inherits_writes(args: list[str]) -> bool:
    """Whether curl may write here for reasons this command line does not show.

    The hook's environment stands for the Bash tool's: `SSLKEYLOGFILE` or
    `QLOGDIR` set there names a file or folder curl writes, and a default
    config there may set `output`. `-q`/`--disable` first skips the config,
    not the variables.
    """

    if any(
        value and key.upper() in {"SSLKEYLOGFILE", "QLOGDIR"}
        for key, value in os.environ.items()
    ):
        return True
    if args[:1] in (["-q"], ["--disable"]):
        return False
    return any(os.path.lexists(path) for path in curl_default_configs())


def curl_is_read_only(args: list[str]) -> bool:
    """`curl` fetching URLs to stdout, with display options only.

    A short cluster may end in one letter that takes a value, attached or as
    the next word (`-sSo /dev/null`, `-HAccept:x`). Each URL operand starts
    with its scheme, so no operand can be an option. The default config
    curl reads (`$CURL_HOME/.curlrc`, `$XDG_CONFIG_HOME/curlrc`,
    `$HOME/.curlrc`) may set `output`: `curl_config_is_unproven` refuses
    a line that moves it, and `curl_inherits_writes` one where it exists
    and `-q` does not skip it.
    """

    if curl_inherits_writes(args):
        return False
    words = iter(args)
    for word in words:
        if word.startswith("--"):
            if word in CURL_LONG_FLAGS:
                continue
            if word not in CURL_LONG_VALUES:
                return False
            value = next(words, None)
            if value is None or not curl_value_is_read_only(CURL_LONG_VALUES[word], value):
                return False
        elif shell_option_word(word):
            for position, letter in enumerate(word[1:], start=1):
                if letter in CURL_SHORT_FLAGS:
                    continue
                if letter not in CURL_SHORT_VALUES:
                    return False
                # Its value is the rest of the word, or the next word.
                value = word[position + 1 :] or next(words, None)
                if value is None or not curl_value_is_read_only(f"-{letter}", value):
                    return False
                break
        elif CURL_URL.match(word) is None:
            return False
    return True


# The variables curl 8.7.1 reads that decide where it writes (its ENVIRONMENT
# docs, read 2026-11-17): CURL_HOME, XDG_CONFIG_HOME and HOME find the default
# config, which may set `output`; SSLKEYLOGFILE names a file it writes TLS
# secrets to, and QLOGDIR a folder it writes HTTP/3 logs in.
CURL_WRITE_VARIABLES = ("CURL_HOME", "XDG_CONFIG_HOME", "HOME", "SSLKEYLOGFILE", "QLOGDIR")
CURL_WORD = re.compile(r"(?<![\w-])curl(?![\w-])")
CURL_WRITE_ASSIGNMENT = re.compile(
    rf"(?<![\w-])(?:{'|'.join(CURL_WRITE_VARIABLES)})\+?=", re.IGNORECASE
)


def curl_environment_is_moved(command: str) -> bool:
    """Whether ``command`` runs curl and assigns a `CURL_WRITE_VARIABLES` name.

    Read off the whole text, so an assignment outside a `$(...)`, `<(...)` or
    `bash -c` meets a curl inside it (`HOME=.tmp; echo $(curl ...)`), and a
    `+=` or an `export` counts as any assignment does. A name in other text
    refuses too much, never too little.
    """

    return bool(CURL_WORD.search(command) and CURL_WRITE_ASSIGNMENT.search(command))


def curl_config_is_unproven(segments: list[list[str]]) -> bool:
    """Whether a line running curl lets a config or a format decide what it writes.

    A config may set `output`, so curl writes there with nothing on its
    command line to show it: `-K`/`--config` names one (`-K -` reads it from
    stdin). A `-w` that `curl_write_out_writes` writes too. Clusters and
    abbreviations are read loosely here, refusing too much rather than too
    little: any short cluster holding `K`, and any long option a prefix of
    `--config`. The variables that move the default config are
    `curl_environment_is_moved`'s.
    """

    for segment in segments:
        curl_at = next(
            (i for i, word in enumerate(segment) if os.path.basename(word) == "curl"),
            None,
        )
        if curl_at is None:
            continue
        _curl, *args = segment[curl_at:]
        for word, following in zip(args, [*args[1:], ""]):
            if word.startswith("--"):
                name = word[2:].partition("=")[0].lower()
                if name and "config".startswith(name):
                    return True
                # `--write-out` from `--wr`: `--w` is ambiguous to curl.
                if name[1:] and "write-out".startswith(name) and curl_write_out_writes(following):
                    return True
                continue
            if shell_option_word(word):
                if "K" in word:
                    return True
                # The `-w` value is the rest of the cluster, or the next word.
                _, w, attached = word.partition("w")
                if w and curl_write_out_writes(attached or following):
                    return True
            if "%output" in word.lower():
                return True
    return False


def printf_is_read_only(args: list[str]) -> bool:
    """`printf` prints, unless `-v name` assigns the result to a variable.

    `-v` is its only option, so any first word that is an option (a cluster
    such as `-xv` included) is refused; `--` before the format is fine.
    """

    if not args:
        return True
    first = args[0]
    return expansions_are_inert("printf", args[:1]) and not (
        first.startswith("-") and first not in {"-", "--"}
    )


AWK_KEYWORDS_BEFORE_OPERAND = {
    "print", "printf", "return", "in", "if", "while", "for", "do", "else",
    "delete", "case", "getline",
}


def awk_is_read_only(args: list[str]) -> bool:
    """`awk` with a program that writes no file and runs no command.

    `-F` and `-v` are the only options: `-f` is unseen code, and gawk's `-i`,
    `-l`, `-e` and long options load or add code (`-i inplace` rewrites its
    operands). Operands are input files or `name=value` assignments.
    """

    words = iter(args)
    for item in words:
        if expansion_risk(item) == "split":
            # It may become several words, `-f file` among them.
            return False
        if item == "--":
            # Not every awk reads `--` as the end of options; where the
            # program sits would then differ by implementation.
            return False
        if item in {"-F", "-v"}:
            value = next(words, None)
            if value is not None and expansion_risk(value) == "split":
                return False
        elif not item.startswith(("-F", "-v")):
            if shell_option_word(item):
                return False
            program = item
            break
    else:
        # No program.
        return False
    return not has_dynamic_markers(program) and awk_program_is_read_only(program)


def awk_program_is_read_only(program: str) -> bool:
    """Whether an awk program has no output redirection, pipe or `system`.

    It is lexed as awk lexes it: strings, regular expressions (a `/` where an
    operand is expected starts one, as gawk decides) and comments are skipped.
    Within a `print` or `printf` statement any `>` is refused, the
    redirections `>` and `>>` and a parenthesised comparison alike; elsewhere
    `>` compares. Any `|` but `||` is a pipe or a coprocess; `@` loads code in
    gawk; anything that does not close (a string, a regex, a parenthesis) is
    refused rather than guessed at.
    """

    index = 0
    operand = False
    in_print = False
    parens = 0
    braces = 0
    while index in range(len(program)):
        character = program[index]
        following = program[index + 1 : index + 2]
        if character == '"':
            string = AWK_STRING.match(program, index)
            if string is None:
                return False
            index = string.end()
            operand = True
            continue
        if character == "#":
            index = AWK_COMMENT.match(program, index).end()
            continue
        if character in " \t\r":
            index += len(character)
            continue
        if character == "/" and not operand:
            regex = AWK_REGEX.match(program, index)
            if regex is None:
                return False
            index = regex.end()
            operand = True
            continue
        if character.isalpha() or character == "_":
            end = AWK_WORD.match(program, index).end()
            word = program[index:end]
            if word == "system":
                return False
            if word in {"print", "printf"}:
                in_print = True
            operand = word not in AWK_KEYWORDS_BEFORE_OPERAND
            index = end
            continue
        if character.isdigit() or (character == "." and following.isdigit()):
            index = AWK_NUMBER.match(program, index).end()
            operand = True
            continue
        if character in "@`\\":
            return False
        if character == "|":
            if following != "|":
                return False
            index += 2
            operand = False
            continue
        if character == ">" and in_print:
            return False
        if character + following in {"++", "--"}:
            # `x++` keeps an operand before it; `++x` had none to keep.
            index += 2
            continue
        if character == "(":
            parens += 1
        elif character == ")":
            parens -= 1
            if parens < 0:
                return False
        elif character == "{":
            braces += 1
            in_print = False
        elif character == "}":
            braces -= 1
            if braces < 0:
                return False
            in_print = False
        elif character in ";\n":
            in_print = False
        operand = character in ")]"
        index += len(character)
    return not parens and not braces


# awk's tokens, each from its first character. A string or regex that does
# not close on its line (a newline escaped by `\` aside) does not match. In a
# regex, a bracket expression runs past the character after its `[` to the
# next `]`.
AWK_STRING = re.compile(r'"(?:[^"\\\n]|\\[\s\S])*"')
AWK_REGEX = re.compile(r"/(?:[^/\\\n\[]|\\[\s\S]|\[[\s\S][^\]]*\])*/")
AWK_COMMENT = re.compile(r"#[^\n]*")
# A name: its first character (a letter or `_`), then letters, digits and
# `_`. A number: its first character (a digit or `.`), then letters, digits
# and dots. Each takes its first character whatever it is.
AWK_WORD = re.compile(r".\w*", re.DOTALL)
AWK_NUMBER = re.compile(r".(?:[^\W_]|\.)*", re.DOTALL)


# `gh` subcommands that only read GitHub. An extension cannot shadow a built-in
# command, so the names mean these commands. `--web` opens a browser and is
# refused with them. gh's update check writes `~/.local/state/gh/state.yml`
# only on a terminal: measured 2026-11-08, `gh issue view` from the Bash tool
# left its mtime unchanged.
GH_READS = {
    "issue": {"list", "status", "view"},
    "label": {"list"},
    "pr": {"checks", "diff", "list", "status", "view"},
    "release": {"list", "view"},
    "repo": {"view"},
    "run": {"list", "view"},
    "search": {"code", "commits", "issues", "prs", "repos"},
    "secret": {"list"},
    "variable": {"list"},
    "workflow": {"list", "view"},
}


def gh_is_read_only(args: list[str]) -> bool:
    """`gh` asked only to read: a read subcommand, or `gh api` with GET."""

    if args in (["--version"], ["auth", "status"], ["status"]):
        return True
    if any(item in {"-w", "--web"} for item in args):
        return False
    if len(args) >= 2 and args[1] in GH_READS.get(args[0], set()):
        return True
    if args[:1] == ["api"]:
        return gh_api_is_read_only(args[1:])
    return False


def gh_api_is_read_only(args: list[str]) -> bool:
    """`gh api` with no method but GET, and no field (which makes it POST).

    `--cache` writes a cache directory, `--input` sends a body. A GraphQL
    request is a POST whatever it does, so `graphql` is read only for a
    literal query with no `mutation` in it and literal variables.
    """

    values = {
        "-H", "--header", "--hostname", "-p", "--preview", "-q", "--jq",
        "-t", "--template",
    }
    flags = {"--paginate", "--slurp", "-i", "--include", "--silent", "--verbose"}
    fields: list[str] = []
    endpoint: str | None = None
    words = iter(args)
    for item in words:
        if item in values:
            # A value option with nothing after it would take the next word
            # in another reading: refuse rather than guess the endpoint.
            if next(words, None) is None:
                return False
            continue
        name, equals, attached = item.partition("=")
        if item.startswith("--") and equals and name in values:
            continue
        if item in flags:
            continue
        if item in {"-X", "--method"} or item.startswith("--method="):
            method = attached if equals else next(words, "")
            if method.upper() != "GET":
                return False
            continue
        if item in {"-f", "-F", "--field", "--raw-field"}:
            field = next(words, None)
            if field is None:
                return False
            fields.append(field)
            continue
        if item.startswith("-"):
            return False
        if endpoint is not None:
            return False
        endpoint = item
    if endpoint is None:
        return False
    if not fields:
        return True
    if endpoint != "graphql":
        return False
    match [field for field in fields if field.startswith("query=")]:
        case [query]:
            # Its markers are read with every field's below.
            text = query.removeprefix("query=").lstrip()
        case _:
            return False
    return (
        (text.startswith("{") or text.startswith("query"))
        and "mutation" not in text
        and "subscription" not in text
        and all(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", field, re.DOTALL) is not None
            and not has_dynamic_markers(field)
            for field in fields
        )
    )


def shell_is_read_only(command: str, depth: int = 0) -> bool:
    """Whether no segment of ``command`` writes anything.

    Leading control words (`do`, `then`, `done`, ...) are syntax and are
    dropped first, so a loop or `if` whose every command reads is read-only
    from any checkout. Loop variables bound to literal words are read with
    each of their values (``bound_variants``).
    """

    if curl_environment_is_moved(command) or claude_environment_is_moved(command):
        return False
    segments = split_commands(command, depth)
    if segments is None or curl_config_is_unproven(segments):
        return False
    bindings: dict[str, tuple[str, ...]] = {}
    for raw in segments:
        words = without_control_words(raw)
        if words is None:
            return False
        if not segment_is_read_only_bound(words, bindings):
            return False
        update_bindings(words, bindings)
    return True


def without_control_words(words: list[str]) -> list[str] | None:
    """``words`` past its leading unquoted control words and `!`."""

    for index, word in enumerate(words):
        if word not in SHELL_CONTROL_WORDS and word != "!":
            return words[index:]
        if not isinstance(word, ShellWord) or word.quote_start is not None:
            # `"do"` runs a program named do.
            return None
    return []


# A loop value substituted for `$name` must mean the same quoted or not: no
# blank, glob, quote, tilde or expansion character.
LITERAL_VALUE = re.compile(r"[A-Za-z0-9._/,:+=@%^-]+")
VARIANT_LIMIT = 64


def update_bindings(words: list[str], bindings: dict[str, tuple[str, ...]]) -> None:
    """Record what a `for` header binds; forget whatever else a segment sets."""

    if not words:
        return
    if words[0] == "for" and for_header_is_read_only(words):
        values = tuple(words[3:])
        if values and all(
            not has_dynamic_markers(value) and LITERAL_VALUE.fullmatch(value)
            for value in values
        ):
            bindings[words[1]] = values
        else:
            bindings.pop(words[1], None)
        return
    if words[0] == "read":
        bindings.pop("REPLY", None)
    for word in words:
        assignment = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=", word)
        if assignment:
            bindings.pop(assignment.group(1), None)
        elif word in bindings:
            # `read name`, `unset name`, `export name`, ...: set elsewhere.
            bindings.pop(word, None)


def bound_variants(
    words: list[str], bindings: dict[str, tuple[str, ...]]
) -> list[list[str]] | None:
    """``words`` once per combination of the bound loop values they name.

    Only `$name` and `${name}` with an unprotected `$` are replaced, and only
    for names bound to literal words; anything else stays an expansion. None
    when the combinations exceed ``VARIANT_LIMIT``.
    """

    if not bindings:
        return [words]
    reference = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
    used: list[str] = []
    for word in words:
        for match in reference.finditer(word):
            name = match.group(1) or match.group(2)
            if name in bindings and name not in used and not (
                isinstance(word, ShellWord) and word.protected[match.start()]
            ):
                used.append(name)
    if not used:
        return [words]
    combinations = 1
    for name in used:
        combinations *= len(bindings[name])
    if combinations > VARIANT_LIMIT:
        return None

    def substitute(word: str, values: dict[str, str]) -> str:
        if not isinstance(word, ShellWord):
            return word
        text: list[str] = []
        guard: list[bool] = []
        position = 0
        for match in reference.finditer(word):
            name = match.group(1) or match.group(2)
            if name not in values or word.protected[match.start()]:
                continue
            text.extend(word[position : match.start()])
            guard.extend(word.protected[position : match.start()])
            text.extend(values[name])
            guard.extend([True] * len(values[name]))
            position = match.end()
        text.extend(word[position:])
        guard.extend(word.protected[position:])
        return ShellWord("".join(text), tuple(guard), quote_start=word.quote_start)

    choices: list[dict[str, str]] = [{}]
    for name in used:
        choices = [
            {**choice, name: value} for choice in choices for value in bindings[name]
        ]
    return [[substitute(word, choice) for word in words] for choice in choices]


def segment_is_read_only_bound(
    words: list[str], bindings: dict[str, tuple[str, ...]]
) -> bool:
    variants = bound_variants(words, bindings)
    return variants is not None and all(
        segment_is_read_only(variant) for variant in variants
    )


def expansion_risk(word: str) -> str | None:
    """How an expansion in ``word`` may change it: None, quoted, or split.

    `quoted`: every unprotected character is a `$` (`"$x"`, `"$(cmd)"`), so
    the word stays one word, though its value is unknown. `split`: an unquoted
    expansion or glob may become several words, each of them an option.
    """

    if not has_dynamic_markers(word):
        return None
    if not isinstance(word, ShellWord):
        return "split"
    if all(guard or character == "$" for character, guard in zip(word, word.protected)):
        return "quoted"
    return "split"


# Parsers that judge options: an unknown word could be any of them, so these
# take no expansion at all.
NO_EXPANSION_COMMANDS = {"adb", "date", "env", "node", "nodejs", *SHELL_INTERPRETERS}
# After a literal `--` these read every operand as a file or pathspec.
OPERANDS_AFTER_DASHES = {"git", "rg", "sed", "sort"}
# Parsers that know which of their words can be options and judge expansions
# there themselves: `cd` writes nothing whatever its operand, `printf` takes
# an option only first, awk none after its program, xargs none after its
# command.
OWN_EXPANSION_RULES = {
    "awk", "cd", "for", "gawk", "mawk", "nawk", "printf", "read", "xargs",
}
# Mutators whose operand parsers pass over a word they do not know, so an
# expansion there could be the option that writes (`find /x $X`, X=-delete;
# `cp "$x" a b`, x=-t<elsewhere>). The others refuse an expanded file operand
# by themselves, and a reviewed runner judges its own expansions
# (`generic_mutation_paths`).
OPTION_BLIND_MUTATORS = {"cp", "find", "git", "install", "ln", "mv", "sed"}


def glob_keeps_its_prefix(word: str) -> bool:
    """A glob or brace pattern with no variable, after a literal first character.

    Each word it expands to begins with that character, and it is not `-`, so
    none is an option. Splitting comes only from `$` expansions, refused here.
    """

    if not isinstance(word, ShellWord) or not word:
        return False
    if any(
        character in "$`" and not guard for character, guard in zip(word, word.protected)
    ):
        return False
    first = word[0]
    return first != "-" and (word.protected[0] or first not in "$`*?[{}~")


def expansions_are_inert(name: str, args: list[str]) -> bool:
    """Whether no expansion in ``args`` can become an option of ``name``.

    A parser judges the words it sees: `X=--output=/elsewhere; git log $X`
    reads as `git log` with a revision, yet git writes the file. So an
    expansion is admitted only where it cannot start a new option: inside
    double quotes and after a literal first character (`"HEAD..$x"`), or after
    a literal `--` for commands that read every later word as an operand.
    """

    if name in NO_EXPANSION_COMMANDS:
        return not any(expansion_risk(word) for word in args)
    for word in args:
        match expansion_risk(word):
            case None:
                if word == "--" and name in OPERANDS_AFTER_DASHES:
                    # Every later word is an operand.
                    return True
            case "split":
                # `codex/*`: every word it expands to starts `codex/`.
                if not glob_keeps_its_prefix(word):
                    return False
            case _:
                # Quoted, so a ShellWord whose every unprotected character
                # is `$`: an unprotected first character starts an expansion.
                if isinstance(word, ShellWord) and not word.protected[0]:
                    return False
    return True


def command_positionals(
    args: list[str],
    value_options: set[str] | None = None,
    target_options: set[str] | None = None,
) -> tuple[list[str], str | None] | None:
    """Return positional arguments and an optional explicit target directory."""

    values = value_options or set()
    targets = target_options or set()
    positionals: list[str] = []
    target_directory: str | None = None
    words = iter(args)
    for item in words:
        if item == "--":
            positionals.extend(words)
        elif item in targets:
            target_directory = next(words, None)
            if target_directory is None:
                return None
        elif item in values:
            if next(words, None) is None:
                return None
        elif item.startswith("-"):
            # Any other option word, a value option with its value attached
            # (`--suffix=x`, `-Sx`) among them: every option here starts `-`.
            attached = attached_target(item, targets)
            if attached is not None:
                target_directory = attached
        else:
            positionals.append(item)
    return positionals, target_directory


def attached_target(item: str, targets: set[str]) -> str | None:
    """The directory ``item`` names with one of ``targets`` attached:
    `--target-directory=dir`, `-t=dir` or `-tdir`."""

    name, equals, _value = item.partition("=")
    for option in targets:
        if equals and name == option:
            return shell_option_value(item)
        if not option.startswith("--") and item.startswith(option):
            return shell_slice(item, len(option))
    return None


def option_words(args: list[str], value_options: set[str]) -> tuple[set[str], list[str]]:
    """The short option letters and the long option names before ``--``,
    skipping each value ``value_options`` takes (``-S .bak`` or ``-S.bak``)."""

    letters: set[str] = set()
    longs: list[str] = []
    words = iter(args)
    for item in words:
        if item == "--":
            break
        if item.startswith("--"):
            option = item.partition("=")[0]
            longs.append(option)
            if option in value_options and "=" not in item:
                next(words, None)
        elif item.startswith("-"):
            flags = iter(item[1:])
            for letter in flags:
                letters.add(letter)
                if f"-{letter}" in value_options:
                    # The rest of the word is the value, or the next word is.
                    if next(flags, None) is None:
                        next(words, None)
                    break
    return letters, longs


# Options of `ln` and `cp` that take a value, which is never read as flags
# (`ln -ts/b/c` names the folder `s/b/c`).
LINK_VALUE_OPTIONS = {"-S", "--suffix", "-t", "--target-directory"}


NOT_AN_ENTRY = Path("/")


def link_location(raw: str, base: Path) -> Path | None:
    """Where a path names an entry, without following the entry itself: its
    folder resolved, then its own name. ``NOT_AN_ENTRY`` for a name no link
    can have (``.``, ``..``, a root); ``None`` when it cannot be read."""

    if "~" in raw or has_dynamic_markers(raw):
        return None
    pure = PurePath(raw)
    if pure.name in {"", ".", ".."}:
        return NOT_AN_ENTRY
    folder = resolve_shell_path(str(pure.parent), base)
    return None if folder is None else folder / pure.name


def abbreviates(longs: list[str], full: str) -> bool:
    """Whether a long option names ``full``, as getopt reads an abbreviation."""

    return any(len(option) >= 3 and full.startswith(option) for option in longs)


def link_modes(name: str, args: list[str]) -> set[str]:
    """How ``ln``, or ``cp`` in link mode, links (veda#110): ``symbolic``,
    ``hard``, ``relative`` (``ln -r``, read from the working directory).
    Empty for a command that makes no link."""

    if name not in {"ln", "cp"}:
        return set()
    letters, longs = option_words(args, LINK_VALUE_OPTIONS)
    modes: set[str] = set()
    match name:
        case "ln":
            symbolic = "s" in letters or abbreviates(longs, "--symbolic")
            modes.add("symbolic" if symbolic else "hard")
            if "r" in letters or abbreviates(longs, "--relative"):
                modes.add("relative")
        case _:
            if "s" in letters or abbreviates(longs, "--symbolic-link"):
                modes.add("symbolic")
            if "l" in letters or abbreviates(longs, "--link"):
                modes.add("hard")
    return modes


def link_sources(
    positionals: list[str], target_directory: str | None, cwd: Path, modes: set[str]
) -> list[Path] | None:
    """What the links a command makes lead to, as mutation targets.

    A link to a place makes every later write through it a write there, and
    a link the same command makes does not exist yet when the guard looks
    (veda#110): so each operand counts as written. A hard link's operand, and
    ``ln -r``'s, is read from the working directory; a symbolic link's from
    the folder the link lands in, which is the named folder or the
    destination's parent, both taken when the guard cannot tell which.
    ``None`` when an operand cannot be read.
    """

    folders: list[Path] = []
    if modes & {"hard", "relative"}:
        folders.append(cwd)
    if "symbolic" in modes:
        if target_directory is not None:
            places = [target_directory]
        elif len(positionals) >= 2:
            places = positionals[-1:]
        else:
            # `ln -s <source>` makes the link in the working directory.
            places = []
            folders.append(cwd)
        for raw in places:
            # The link lands in the named folder when it is one, else beside
            # the named entry (`ln -n`, `-T`, or a new name): both are read.
            place = resolve_shell_path(raw, cwd)
            beside = link_location(raw, cwd)
            if place is None or beside is None:
                return None
            folders.append(place)
            if beside not in {NOT_AN_ENTRY}:
                folders.append(beside.parent)
    sources = positionals if target_directory is not None else positionals[:-1] or positionals
    targets: list[Path] = []
    for raw in sources:
        for folder in folders:
            target = resolve_shell_path(raw, folder)
            if target is None:
                return None
            if target not in targets:
                targets.append(target)
    return targets


def relinked_locations(words: list[str], cwd: Path) -> list[Path] | None:
    """Entries an ``ln``, ``cp`` or ``mv`` segment may make into links.

    A later segment of the same command resolves through them as they are
    before the command runs, not as it leaves them (veda#110): ``ln -s ../..
    a && touch a/../x`` or a moved relative symlink, ``mv deep/S S && touch
    S/x``. ``ln`` always counts; ``cp`` when it makes links, copies a tree
    (``-R``, ``-r``, ``-a``) or keeps links (``-P``, ``-d``), or a source is
    a symlink or a folder; ``mv`` when a source is a symlink or a folder.
    ``None`` when a path cannot be read.
    """

    name = os.path.basename(words[0])
    if name not in {"ln", "cp", "mv"}:
        return []
    args = words[1:]
    parsed = command_positionals(
        args,
        value_options={"-S", "--suffix"},
        target_options={"-t", "--target-directory"},
    )
    if parsed is None:
        return None
    positionals, target_directory = parsed
    if target_directory is not None:
        sources = positionals
    elif len(positionals) >= 2:
        sources = positionals[:-1]
    else:
        sources = positionals
    if name != "ln":
        letters, longs = option_words(args, LINK_VALUE_OPTIONS)
        match name:
            case "cp":
                keeps_links = (
                    bool(link_modes(name, args))
                    or bool(letters & {"R", "r", "a", "P", "d"})
                    or any(
                        abbreviates(longs, full)
                        for full in ("--recursive", "--archive", "--no-dereference")
                    )
                )
            case _:
                keeps_links = False
        if not keeps_links:
            for raw in sources:
                place = link_location(raw, cwd)
                if place is None:
                    return None
                if place not in {NOT_AN_ENTRY} and (place.is_symlink() or place.is_dir()):
                    break
            else:
                return []
    named: list[str] = []
    if target_directory is not None:
        named = [f"{target_directory}/{PurePath(raw).name}" for raw in sources]
    elif len(positionals) >= 2:
        destination = positionals[-1]
        named = [destination, *(f"{destination}/{PurePath(raw).name}" for raw in sources)]
    else:
        named = [PurePath(raw).name for raw in sources]
    locations: list[Path] = []
    for raw in named:
        place = link_location(raw, cwd)
        if place is None:
            return None
        if place not in {NOT_AN_ENTRY}:
            locations.append(place)
    return locations


def goes_through(words: list[str], cwd: Path, relinked: list[Path]) -> bool:
    """Whether a word of the segment names a path at or through an entry an
    earlier segment of the same command may have made into a link."""

    for word in words[1:]:
        candidates = [word]
        if word.startswith("-") and "=" in word:
            candidates.append(word.split("=", 1)[1])
        for candidate in candidates:
            prefix = PurePath()
            for part in PurePath(candidate).parts:
                prefix = prefix / part
                place = link_location(str(prefix), cwd)
                if place is not None and place not in {NOT_AN_ENTRY} and place in relinked:
                    return True
    return False


def resolve_mutation_paths(
    raw_values: list[str], cwd: Path, shell_cwd: Path | None = None
) -> list[Path] | None:
    targets: list[Path] = []
    for raw_value in raw_values:
        target = resolve_shell_path(raw_value, cwd, shell_cwd=shell_cwd)
        if target is None:
            return None
        targets.append(target)
    return targets


def bun_run_is_package_script(words: list[str], cwd: Path) -> bool:
    """Whether ``bun run`` names a script in the current package manifest."""

    if words[:2] != ["bun", "run"] or len(words) < 3:
        return False
    script = words[2]
    if (
        script == "-"
        or script.startswith(("-", "."))
        or "/" in script
        or "\\" in script
    ):
        # Bun also accepts source files, stdin, project binaries, and system
        # commands. Only an unambiguous package.json script gets the reviewed
        # generic-runner contract.
        return False
    manifest_path = cwd / "package.json"
    try:
        if manifest_path.is_symlink():
            return False
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    return isinstance(scripts, dict) and isinstance(scripts.get(script), str)


EXEC_PROGRAM_AT = {
    ("pnpm", "exec"): 1, ("pnpm", "exec", "--"): 2, ("mise", "exec", "--"): 2, ("mise", "x", "--"): 2,
}


def exec_program_index(name: str, args: list[str]) -> int | None:
    """Where ``pnpm exec`` or ``mise exec`` names the program it runs, or None.

    Only the plain shapes, ``pnpm exec <program>``, ``pnpm exec -- <program>``
    and ``mise exec -- <program>`` (or ``mise x``; without the ``--``, mise
    reads a tool). Options before ``exec`` (``-C``, ``--filter``, ``-r``) or
    after it (``-c``, ``--shell-mode``) change what the next words mean, so
    any of them leaves every word confined, as before.
    """

    index = EXEC_PROGRAM_AT.get((name, *args[:2])) or EXEC_PROGRAM_AT.get((name, *args[:1]))
    if index is None:
        return None
    # No program reads as an option: nothing to run.
    program = next(iter(args[index:]), "-")
    if program.startswith("-") or "=" in program:
        return None
    return index


# Each selector option, and whether it names the folder itself (`--dir`)
# rather than a package (`--filter`).
PNPM_SELECTOR_OPTIONS = {"-C": True, "--dir": True, "-F": False, "--filter": False}

# What `pnpm_selected_directory` reads after the selector: the subcommands
# whose paths pnpm 12.9 reads from the selected folder (probed: `pnpm --dir
# <pkg> pack --pack-destination out` and `--out out/%s.tgz` wrote under
# `<pkg>`), with each one's own options beyond pnpm's shared ones (from its
# `--help`): (flags, options taking the next word). `exec`'s are
# `RUNNER_SHELL_MODES`' slot, `run`'s and `pack`'s their own.
PNPM_SELECTED_SUBCOMMANDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "exec": (frozenset(), frozenset()),
    "run": (frozenset({"--if-present", "-s", "--sequential", "--dry-run", "--json"}), frozenset()),
    "pack": (
        frozenset({"--dry-run", "--json", "--skip-manifest-obfuscation"}),
        frozenset({"--pack-destination", "--out", "--pack-gzip-level"}),
    ),
}
# Options in a subcommand's own slot that move where it runs or what it
# selects, or whose relative value pnpm reads from another folder. pnpm
# reads `-C`/`--dir` "anywhere on the command line, before or after the
# subcommand" (its `--help`), and the last one wins: `pnpm --dir A exec
# --dir B pwd` printed B, and B was read from the shell's folder, not from
# A. `-w`, `-r` and `--filter` there move it too (`pnpm --dir <pkg> exec -w
# pwd` printed the workspace root). `--store-dir` is read "from the
# workspace root, or from `--dir` outside a workspace"; `--state-dir`'s base
# is not documented.
PNPM_SLOT_MOVERS = frozenset({
    "-C", "--dir", "-w", "--workspace-root", "-r", "--recursive", "-F", "--filter",
    "--filter-prod", "--store-dir", "--state-dir",
})
# `pnpm_selected_directory`'s answer for a line whose selected folder its
# subcommand's slot may move: unresolved, never the selector's folder.
PNPM_UNPLACED = "unplaced"


def pnpm_slot_is_unplaced(verb: str, words: list[str]) -> bool:
    """Whether the words after ``verb`` may move it from the selected
    folder, or hold an option this reading does not know.

    ``exec`` and ``run`` read their own options up to the program or
    script; what follows goes to it (`pnpm --dir A run s --dir B` handed
    `--dir B` to the script). ``pack`` takes no operand and pnpm reads every
    word of it, so the whole line counts there, and a bare word is the value
    of an option this does not know.
    """

    _subcommands, _modes, flags, values = RUNNER_SHELL_MODES["pnpm"]
    own_flags, own_values = PNPM_SELECTED_SUBCOMMANDS[verb]
    items = iter(words)
    for word in items:
        if verb != "pack" and (word == "--" or not word.startswith("-")):
            return False
        option, attached, _value = word.partition("=") if word.startswith("--") else (word, "", "")
        if option in PNPM_SLOT_MOVERS:
            return True
        if option in values or option in own_values:
            if not attached:
                next(items, None)
        elif not (not attached and (option in flags or option in own_flags) or attached and option == "--color"):
            return True
    return False


def workspace_packages(root: Path) -> list[tuple[Path, str]] | None:
    """Each package of the pnpm workspace at ``root`` and its name, from
    ``pnpm-workspace.yaml``'s ``packages`` list; None when a pattern is one
    this reading does not follow (only a folder and ``folder/*`` are)."""

    try:
        lines = (root / "pnpm-workspace.yaml").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    patterns: list[str] = []
    listing = False
    for line in lines:
        if re.match(r"packages\s*:\s*$", line):
            listing = True
            continue
        if listing and re.match(r"\s+-\s", line):
            patterns.append(line.partition("-")[2].partition(" #")[0].strip().strip("'\""))
            continue
        if listing and line.strip() and not line.startswith((" ", "\t", "#")):
            listing = False
    folders: list[Path] = []
    for pattern in patterns:
        if pattern.startswith("!"):
            return None
        parts = pattern.rstrip("/").split("/")
        if any(re.search(r"[*?\[\]{}]", part) for part in parts[:-1]) or ".." in parts:
            return None
        last = parts[-1]
        if last == "*":
            base = root.joinpath(*parts[:-1])
            try:
                folders.extend(sorted(entry for entry in base.iterdir() if entry.is_dir()))
            except OSError:
                continue
        elif re.search(r"[*?\[\]{}]", last):
            return None
        else:
            folders.append(root.joinpath(*parts))
    found: list[tuple[Path, str]] = []
    for folder in folders:
        try:
            manifest = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
            found.append((folder, manifest["name"]))
    return found


def pnpm_is_dir_option(word: str) -> bool:
    """`-C`/`--dir` in any spelling pnpm takes: spaced, `--dir=…`, `-C…`."""

    return word in {"-C", "--dir"} or word.startswith(("--dir=", "-C"))


def pnpm_folder_unplaced(args: list[str], cwd: Path) -> bool:
    """Whether a pnpm line names a folder that this reading cannot place.

    That is a selected folder its subcommand's slot may move
    (`PNPM_UNPLACED`), or a `pack` whose `-C`/`--dir` is not one selector
    before it. pnpm reads `--dir` anywhere on a line and packs into the last
    one (`pnpm pack --dir .githooks`, `pnpm --dir a --dir .githooks pack`),
    while the command's folder is the only other one read; a bare folder
    name is not path-shaped, so it would read as no target at all.
    """

    selected = pnpm_selected_directory(args, cwd)
    if isinstance(selected, str):
        # The one string it answers: `PNPM_UNPLACED`.
        return True
    if isinstance(selected, tuple):
        return False
    _subcommands, _modes, flags, values = RUNNER_SHELL_MODES["pnpm"]
    words = iter(args)
    for word in words:
        if not word.startswith("-"):
            return word == "pack" and any(pnpm_is_dir_option(item) for item in args)
        option, attached, _value = word.partition("=")
        if option in values and not attached:
            next(words, None)
    return False


def pnpm_selected_directory(args: list[str], cwd: Path) -> tuple[Path, int] | str | None:
    """Where ``pnpm exec``/``pnpm run`` runs when one selector before the
    subcommand names exactly one folder, and the index of the subcommand;
    ``pnpm pack`` too, under ``--dir``/``-C`` alone.

    ``--dir``/``-C`` name the folder; ``--filter``/``-F`` name it by a path
    (``./apps/server``, ``{./apps/server}``) or by one package's name, with or
    without its scope, as pnpm matches it. Anything else before the
    subcommand, a second selector, a pattern (``@scope/*``, ``server...``) or
    a name more than one package has leaves the operands resolved from the
    command's own folder, as before. ``PNPM_UNPLACED`` when a folder is
    selected but the subcommand's own words may move it
    (`pnpm_slot_is_unplaced`): the line is then unresolved."""

    # The selector is the first word: a second one, or any other option
    # before the subcommand, is no subcommand below.
    item = next(iter(args), "")
    option, attached, _value = item.partition("=") if item.startswith("--") else (item, "", "")
    names_folder = PNPM_SELECTOR_OPTIONS.get(option)
    if names_folder is None:
        return None
    if attached:
        value, index = shell_option_value(item), 1
    else:
        value, index = next(iter(args[1:]), ""), 2
    if not value or has_dynamic_markers(value) and not re.fullmatch(r"\{\.{1,2}/[^{}$`*?\[]*\}", value):
        return None
    verb = next(iter(args[index:]), "")
    if verb not in PNPM_SELECTED_SUBCOMMANDS:
        return None
    rest = args[index + 1 :]
    if verb == "pack" and not names_folder:
        # `--filter <pkg> pack` was not probed: read from the command's
        # folder, as before.
        return None
    if names_folder or value.startswith(("./", "../", "{./", "{../")) or value in (".", ".."):
        relative = value[1:-1] if value.startswith("{") and value.endswith("}") else value
        target = resolve_shell_path(relative, cwd)
        if target is None or not target.is_dir():
            return None
        if not names_folder and not (target / "package.json").is_file():
            return None
        if pnpm_slot_is_unplaced(verb, rest):
            return PNPM_UNPLACED
        return target, index
    if re.search(r"[^A-Za-z0-9@/._-]", value) or value.startswith(("-", ".")):
        return None
    root = next((folder for folder in (cwd, *cwd.parents) if (folder / "pnpm-workspace.yaml").is_file()), None)
    packages = workspace_packages(root) if root is not None else None
    if not packages:
        return None
    exact = [folder for folder, package in packages if package == value]
    if not exact and "/" not in value:
        exact = [folder for folder, package in packages if package.startswith("@") and package.split("/", 1)[-1] == value]
    if len(exact) != 1:
        return None
    (package_folder,) = exact
    if pnpm_slot_is_unplaced(verb, rest):
        return PNPM_UNPLACED
    return package_folder.resolve(), index


# pariksha's checks that only read what their path options name, and those
# options (veda#404). Audited in pariksha 0.7.20's `src/cli.ts`: `boundary`
# reads its deny list and `git ls-files` under `--root`; `own-provenance`
# reads its settings, the lockfile and the trust anchor under `--root`, and
# fetches attestations from the registry. Neither writes a file, and
# `.pariksha.json` hands neither a flag (`FLAG_FIELDS`). Other checks write
# under `--root`: `codeql-baseline` its baseline by default, `doc-references`
# with `--write-baseline`; they are not listed, so they are read as any
# program is.
PARIKSHA_READING_CHECKS: dict[str, frozenset[str]] = {
    "boundary": frozenset({"--root", "--deny"}),
    "own-provenance": frozenset({"--config", "--root"}),
}
PARIKSHA_PACKAGE = "@veda-hq/pariksha"


def pariksha_cli_file(script: str, cwd: Path) -> bool:
    """Whether ``script`` (read from ``cwd``) is pariksha's command line: its
    package's `src/cli.ts`, or the file the package's `bin` names, in the
    nearest package whose manifest is named `@veda-hq/pariksha`."""

    if has_dynamic_markers(script):
        return False
    path = resolve_shell_path(script, cwd)
    if path is None or not path.is_file():
        return False
    path = path.resolve()
    for folder in path.parents:
        try:
            manifest = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeDecodeError):
            return False
        if not isinstance(manifest, dict) or manifest.get("name") != PARIKSHA_PACKAGE:
            return False
        bins = manifest.get("bin")
        named = bins.get("pariksha") if isinstance(bins, dict) else bins
        files = {"src/cli.ts", *([os.path.normpath(named)] if isinstance(named, str) else [])}
        return path.relative_to(folder).as_posix() in files
    return False


def pariksha_read_values(words: list[str], cwd: Path) -> frozenset[int]:
    """The indexes in ``words`` of the values a reading pariksha check only
    reads, when ``words`` is that check's whole line; none otherwise.

    The line is the bare program `pariksha` (a bin pnpm finds in its bin
    folders), or bare `node <file>` (a `.tmp/node` is no node) with
    pariksha's command line as the file
    (`pariksha_cli_file`), then a check of `PARIKSHA_READING_CHECKS`, then
    only that check's own options, each with its value as the next word, as
    pariksha reads them. Anything else (a node option, a second word, an
    option it does not take, an expansion) leaves every word read as any
    program's is.
    """

    if words[:1] == ["pariksha"]:
        at = 1
    elif words[:1] == ["node"] and pariksha_cli_file(next(iter(words[1:]), ""), cwd):
        at = 2
    else:
        return frozenset()
    check = next(iter(words[at:]), "")
    if check not in PARIKSHA_READING_CHECKS:
        return frozenset()
    allowed = PARIKSHA_READING_CHECKS[check]
    rest = words[at + 1 :]
    if len(rest) % 2 or any(has_dynamic_markers(word) for word in rest):
        return frozenset()
    values: set[int] = set()
    for offset in range(0, len(rest), 2):
        option, value = rest[offset : offset + 2]
        if option not in allowed or value.startswith("-"):
            return frozenset()
        values.add(at + 1 + offset + 1)
    return frozenset(values)


def generic_mutation_paths(
    name: str,
    args: list[str],
    cwd: Path,
    read_namespaces: tuple[Path, ...] = (),
    program_at: int | None = None,
    shell_cwd: Path | None = None,
) -> list[Path] | None:
    """Conservatively resolve path-like operands for an unknown mutator.

    ``shell_cwd`` is the shell's own folder, which `~+` names
    (`resolve_shell_path`); `cwd` is not, where pnpm runs in a package's.

    Every path-shaped operand counts as a destination, because argv semantics
    are command-specific and this parser cannot tell an input from an output.
    That is deliberately over-broad, and `read_namespaces` is the one exception:
    directories a PROVIDER has derived (never accepted from the event) and
    declared to hold no repository state, so an operand landing inside one is
    not read as a declared write.

    The exception is narrow in three ways worth keeping. It reaches only this
    unknown-mutator path, so `rm`, `cp`, `tee` and every other command with a
    real parser still confine such a path. It removes an operand from the
    destination list rather than adding an allowance, so it cannot widen any
    other check. And it applies after the dynamic-marker and attached-option
    refusals below, so an unexpandable operand still fails closed wherever it
    would have pointed.

    What it does NOT claim is that the command only reads there. Nothing on a
    command line can establish that; a scoped runner executes code whose writes
    this parser never sees, in a namespace or out of it. It claims only that the
    operand is not EVIDENCE of a write, which is all the operand check ever
    established for the paths it does confine.

    ``program_at`` is where the program a selected `pnpm exec` runs starts
    in ``args`` (its words after `exec`), so a reading pariksha check there
    is read as one (`pariksha_read_values`); the program word itself stays
    confined.
    """

    destinations: list[str] = []
    selected = pnpm_selected_directory(args, cwd) if name == "pnpm" else None
    if name == "pnpm" and pnpm_folder_unplaced(args, cwd):
        return None
    if isinstance(selected, tuple):
        # `pnpm --filter server exec tsx ../../.tmp/x.ts` runs in the
        # package's folder, so what follows the subcommand is read from
        # there; the selector itself is still read from the command's folder.
        # The program word stays confined, as for any shape but the plain
        # `pnpm exec <program>`. `pack` writes its tarball into the folder
        # itself unless told otherwise, so the folder is a target too
        # (`pnpm --dir .githooks pack`).
        folder, subcommand = selected
        verb, *after_words = args[subcommand:]
        match verb:
            case "exec":
                # `exec`'s program, when the slot is empty (`--` or nothing
                # before it); none when what follows reads as an option.
                program = 1 if after_words[:1] == ["--"] else 0
                if next(iter(after_words[program:]), "-").startswith("-"):
                    program = None
            case _:
                program = None
        before = generic_mutation_paths(
            name, args[:subcommand], cwd, read_namespaces=read_namespaces, shell_cwd=shell_cwd,
        )
        after = generic_mutation_paths(
            name, after_words, folder, read_namespaces=read_namespaces, program_at=program,
            shell_cwd=shell_cwd,
        )
        if before is None or after is None:
            return None
        return before + after + ([folder] if verb == "pack" else [])
    turbo_run = (name == "turbo" and args[:1] == ["run"]) or (
        name == "pnpm" and args[:2] == ["turbo", "run"]
    )
    program_index = exec_program_index(name, args)
    # A reading pariksha check's `--root`, `--config` and `--deny` name what
    # it reads, not what it writes (veda#404): `pnpm exec pariksha boundary
    # --root .` and `pnpm --dir packages/pariksha exec node src/cli.ts
    # boundary --root ../..` name the root, which the protected paths
    # otherwise refuse (`rm -rf .`). Only the values: the line is still a
    # program's, run in its folder, judged for ownership and the push.
    start = program_index if program_at is None else program_at
    read_values = (
        frozenset(start + value for value in pariksha_read_values(args[start:], cwd))
        if start is not None else frozenset()
    )
    for index, item in enumerate(args):
        if index in read_values or turbo_run and item.startswith("--filter="):
            # What a reading check reads; and Turbo filters are graph
            # selectors rather than filesystem paths.
            continue
        attached = "=" in item
        candidate = shell_option_value(item) if attached else item
        # The shell reads any word that starts with `~` as a folder
        # (`~user`, `~-`), not only `~` alone, and an assignment's `~`
        # after a `:` too (#937).
        path_like = (
            candidate in {".", ".."} or candidate.startswith("~") or ":~" in candidate or "/" in candidate
        )
        dynamic = has_dynamic_markers(candidate)
        if dynamic and (attached or path_like or not item.startswith("-")):
            return None
        if item.startswith("-") and not attached and path_like:
            # An attached short option such as curl -o/tmp/out or
            # tar -cf/tmp/out.tar embeds a destination whose option grammar is
            # command-specific. Never reinterpret the complete token as a safe
            # relative path under the worktree.
            return None
        if index in {program_index}:
            # The program pnpm runs, not a place the command writes: after the
            # dynamic-marker refusal above, `/bin/bash` reads as `bash` does.
            continue
        if path_like:
            destinations.append(candidate)
    resolved = resolve_mutation_paths(destinations, cwd, shell_cwd)
    folders = yarn_folders(args, cwd) if name in {"yarn"} else []
    if resolved is None or folders is None:
        return None
    resolved += folders
    return [
        target
        for target in resolved
        if not any(is_inside(target, space) for space in read_namespaces)
    ]


# Each runner's subcommand that runs a program (none for npx), the options
# in that subcommand's own slot that hand the rest to a shell, and the slot's
# other options, from its `--help` (pnpm 12.9, npm 11, mise): (subcommands,
# shell modes, flags, options taking the next word). pnpm 12.9 and npm 11
# ran each shell mode. yarn's and bun's `exec` run their argument as a shell
# command (unprobed: neither is installed here), so the subcommand alone is
# unproven.
RunnerSlot = tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]
NPM_EXEC_SLOT: RunnerSlot = (
    frozenset(),
    frozenset({"-c", "--call"}),
    frozenset({
        "-y", "--yes", "--no", "--workspaces", "--ws", "--include-workspace-root",
        "--strict-allow-scripts", "--dangerously-allow-all-scripts",
    }),
    frozenset({"--package", "-p", "-w", "--workspace", "--allow-scripts"}),
)
RUNNER_SHELL_MODES: dict[str, RunnerSlot] = {
    # `pnpm dlx -c` too, from its `--help` (#256); its own options that take
    # the next word are listed with the others.
    "pnpm": (
        frozenset({"exec", "dlx"}),
        frozenset({"-c", "--shell-mode"}),
        frozenset({
            "-y", "--yes", "--ignore-workspace", "--color", "--no-progress", "--stream",
            "--aggregate-output", "--use-stderr", "-r", "--recursive", "-w",
            "--workspace-root", "--fail-if-no-match", "--include-workspace-root",
            "--no-include-workspace-root", "--sort", "--no-sort", "--reverse", "--parallel",
            "-h", "--help", "-v", "--version",
        }),
        frozenset({
            "-C", "--dir", "--store-dir", "--state-dir", "--npmrc-auth-file", "--userconfig",
            "--workspace-packages", "--registry", "--https-proxy", "--http-proxy", "--no-proxy",
            "--reporter", "--loglevel", "-F", "--filter", "--filter-prod", "--test-pattern",
            "--changed-files-ignore-pattern", "--workspace-concurrency",
            "--package", "--allow-build", "--cpu", "--os", "--libc",
        }),
    ),
    "npm": (frozenset({"exec", "x"}), *NPM_EXEC_SLOT[1:]),
    "npx": NPM_EXEC_SLOT,
    "mise": (
        frozenset({"exec", "x"}),
        frozenset({"-c", "--command"}),
        frozenset({
            "--deny-all", "--deny-env", "--deny-net", "--deny-read", "--deny-write",
            "--fresh-env", "--no-deps", "--raw", "--secrets-all", "-q", "--quiet", "-v",
            "--verbose", "-y", "--yes", "--locked", "--silent", "-h", "--help", "-V", "--version",
        }),
        frozenset({
            "-j", "--jobs", "--allow-env", "--allow-net", "--allow-read", "--allow-write",
            "--secrets", "-C", "--cd", "-E", "--env",
        }),
    ),
    "yarn": (frozenset({"exec"}), frozenset(), frozenset(), frozenset()),
    "bun": (frozenset({"exec"}), frozenset(), frozenset(), frozenset()),
}


def runner_runs_shell_program(name: str, args: list[str]) -> bool:
    """Whether a runner's line may hand a shell program text: a shell word
    anywhere on it that reads `-c`, `-s` or its standard input
    (`pnpm exec env sh -c …`, `printf … | pnpm exec sh`), or the runner's
    own shell mode (`npx -c …`, `pnpm --reporter silent exec -c …`).

    The program is not read as a nested line: the runner puts its own bin
    folders first on `PATH` (the guard fails closed on a moved `PATH`), and
    `--dir` and `--filter` move the folder the shell runs in (pnpm 12.9 ran
    `pnpm --dir <pkg> exec sh -c` in `<pkg>`). A shell running a script file
    (`pnpm exec bash run.sh`, #116) is the runner limit the README names,
    and still runs. A shell mode is read only in the runner's own slot,
    against that slot's options: `npx vitest -c <file>` hands `-c` to
    vitest, and an option the slot does not list fails closed, since it may
    take the next word.
    """
    for index, word in enumerate(args):
        if os.path.basename(word) in SHELL_INTERPRETERS and shell_reads_program_text(args[index + 1 :]):
            return True
    if name not in RUNNER_SHELL_MODES:
        return False
    subcommands, shell_options, flags, values = RUNNER_SHELL_MODES[name]
    slot = args
    if subcommands:
        verb = next((index for index, word in enumerate(args) if word in subcommands), None)
        if verb is None:
            return False
        if not shell_options:
            return True
        slot = args[verb + 1 :]
    words = iter(slot)
    for word in words:
        if word == "--":
            return False
        if not word.startswith("-") or not word[1:]:
            match name:
                case "mise":
                    # `mise exec node@20 -c <cmd>`: tool versions come first.
                    continue
            return False
        option, attached, _ = word.partition("=")
        if option in shell_options:
            return True
        if option in values:
            if not attached:
                next(words, None)
            continue
        if option in flags:
            continue
        # A cluster of the slot's flags (`-yq`); a single letter is one of
        # them only as listed above, and `--` is no letter of any.
        if re.fullmatch(r"-[A-Za-z]+", option) and all(f"-{letter}" in flags for letter in option[1:]):
            continue
        return True
    return False


class InterpreterOptions(NamedTuple):
    """How a runner's interpreter reads its options (`runner_runs_inline_program`)."""

    # Inline program options: a short letter (`-e`, also last in `-pe`) or a
    # long name (`--eval`, `--eval=…`).
    inline_letters: frozenset[str]
    inline_long: frozenset[str]
    # Options that take nothing; letters may be clustered (`-IB`).
    flags: frozenset[str]
    flag_letters: frozenset[str]
    # Options that take the next word, unless given `=`. A value that is a
    # `data:` URL is program text (`--import data:text/javascript,…`).
    values: frozenset[str]
    # Options after which no program is read from standard input: they
    # print and exit (`--version`), or find their own files (`node --test`).
    no_stdin: frozenset[str]
    # Words that come before the script (`bun run <script>`).
    subcommands: frozenset[str]


NODE_OPTIONS = InterpreterOptions(
    frozenset("ep"),
    frozenset({"--eval", "--print"}),
    frozenset({
        "--experimental-strip-types", "--no-experimental-strip-types",
        "--experimental-transform-types", "--experimental-vm-modules",
        "--no-warnings", "--no-deprecation", "--throw-deprecation",
        "--pending-deprecation", "--trace-warnings", "--trace-uncaught",
        "--trace-deprecation", "--enable-source-maps", "--expose-gc",
        "--preserve-symlinks", "--watch", "--inspect", "--inspect-brk",
        # tsx's own, and ts-node's `--transpile-only`.
        "--no-cache", "--transpile-only", "-T",
    }),
    frozenset(),
    frozenset({
        "-r", "--require", "--import", "--loader", "--experimental-loader",
        "-C", "--conditions", "--input-type", "--env-file", "--tsconfig",
    }),
    frozenset({"-v", "--version", "-h", "--help", "--test"}),
    frozenset({"run"}),
)
# `-m` is not listed: `python3 -m timeit '<code>'` and `-m code` run text.
PYTHON_OPTIONS = InterpreterOptions(
    frozenset("c"),
    frozenset(),
    frozenset({"--version", "--help", "-h", "-?"}),
    frozenset("IBEOqsSuvVbdPRx"),
    frozenset({"-W", "-X", "--check-hash-based-pycs"}),
    frozenset({"-V", "--version", "-h", "--help", "-?"}),
    frozenset(),
)
RUNNER_INTERPRETERS: dict[str, InterpreterOptions] = {
    "node": NODE_OPTIONS,
    "nodejs": NODE_OPTIONS,
    "bun": NODE_OPTIONS,
    "tsx": NODE_OPTIONS,
    "ts-node": NODE_OPTIONS,
    "perl": InterpreterOptions(
        frozenset("eE"), frozenset(), frozenset({"-w"}), frozenset("w"),
        frozenset(), frozenset({"-v", "-V", "-h"}), frozenset(),
    ),
    "ruby": InterpreterOptions(
        frozenset("e"), frozenset(), frozenset({"-w"}), frozenset("w"),
        frozenset(), frozenset({"-v", "--version", "-h", "--help"}), frozenset(),
    ),
    "lua": InterpreterOptions(
        frozenset("e"), frozenset(), frozenset(), frozenset(),
        frozenset(), frozenset({"-v"}), frozenset(),
    ),
    "php": InterpreterOptions(
        frozenset("r"), frozenset(), frozenset(), frozenset(),
        frozenset(), frozenset({"-v", "--version", "-h", "--help"}), frozenset(),
    ),
}


def runner_interpreter(word: str) -> InterpreterOptions | None:
    """The option table of an interpreter word on a runner's line, with a
    package version dropped (`npx node@20`, `pnpm dlx tsx@4`)."""
    name = os.path.basename(word)
    # A leading `@` is a scope's, not a version's.
    name = name[:1] + name[1:].partition("@")[0]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name):
        return PYTHON_OPTIONS
    return RUNNER_INTERPRETERS.get(name)


# Each runner's subcommands whose operands name packages or tools, not a
# program to run, when the subcommand comes first (`pnpm add -D tsx`,
# `mise install node`); from each runner's `--help`.
RUNNER_PACKAGE_VERBS: dict[str, frozenset[str]] = {
    "pnpm": frozenset({
        "add", "install", "i", "remove", "rm", "uninstall", "un", "update", "up",
        "upgrade", "ls", "list", "ll", "la", "why", "outdated", "view", "info",
        "link", "unlink", "audit", "licenses",
    }),
    "npm": frozenset({
        "install", "i", "in", "ins", "add", "uninstall", "remove", "rm", "un", "r",
        "update", "up", "upgrade", "ls", "list", "ll", "la", "view", "info", "show",
        "v", "outdated", "why", "explain", "audit", "link", "ln",
    }),
    "yarn": frozenset({"add", "remove", "install", "up", "upgrade", "why", "info", "list", "outdated"}),
    "bun": frozenset({"add", "a", "install", "i", "remove", "rm", "update", "outdated", "pm", "link"}),
    "mise": frozenset({
        "install", "i", "uninstall", "use", "u", "unuse", "ls", "list", "ls-remote",
        "latest", "where", "which", "outdated", "upgrade", "up", "prune", "current",
    }),
}


def runner_verb_index(name: str, args: list[str]) -> int | None:
    """Where a runner's subcommand sits, past the global options its
    tables list (`pnpm --filter x add`), or None past one they do not, which
    may take the next word (`pnpm --dir add exec …` names the folder `add`)."""
    if name == "pnpm":
        _subcommands, _modes, flags, values = RUNNER_SHELL_MODES["pnpm"]
    elif name == "npm":
        flags, values = NPM_GLOBAL_FLAGS, NPM_GLOBAL_VALUES
    else:
        flags, values = frozenset(), frozenset()
    index = 0
    words = iter(args)
    for word in words:
        if not word.startswith("-"):
            break
        option, attached, _ = word.partition("=")
        if name == "pnpm" and option.startswith("--config.") and attached:
            index += 1
        elif option in values:
            index += 1 if attached else 2
            if not attached:
                next(words, None)
        elif option in flags:
            index += 1
        else:
            return None
    return index


def runner_runs_inline_program(name: str, args: list[str]) -> bool:
    """Whether a runner's line may hand an interpreter program text, not a
    script file: an interpreter word anywhere on it (`pnpm exec node`,
    `npx -p node node`, `pnpm exec env python3`) given an inline program
    (`-e`, `--eval=…`, `-pe`, `python3 -Ic`, `--import data:…`), or no
    script at all, when it reads its standard input
    (`printf … | pnpm exec node`, `node -`).

    Each interpreter's options are read against its table: an option the
    table does not list fails closed, unless it carries its value after `=`,
    since it may take the next word (`node -r ./x -e …`) or read standard
    input (`node -i`). The first word that is not an option is the script,
    and what follows it is the script's (`pnpm exec node x.js -e 1` runs
    `x.js`). Like a shell word (`runner_runs_shell_program`), the word is
    read wherever it sits, except after a subcommand that names packages
    (`pnpm add -D tsx`, `mise install node`), found past the runner's own
    global options (`pnpm --filter x add -D tsx`, #256); past an option its
    tables do not list, it is still read.
    """
    verb = runner_verb_index(name, args)
    if verb is not None and verb < len(args) and args[verb] in RUNNER_PACKAGE_VERBS.get(name, frozenset()):
        return False
    return any(
        (table := runner_interpreter(word)) is not None
        and interpreter_reads_program_text(table, args[index + 1 :])
        for index, word in enumerate(args)
    )


def interpreter_reads_program_text(table: InterpreterOptions, args: list[str]) -> bool:
    """Whether an interpreter given ``args`` runs program text (see
    `runner_runs_inline_program`)."""
    no_stdin = False
    subcommand = False
    words = iter(args)
    for word in words:
        if word == "--":
            # `node -- -` and `python3 -- -` read standard input too.
            return next(words, "-") == "-"
        if word == "-":
            return True
        if not word.startswith("-"):
            if not subcommand and word in table.subcommands:
                # `bun run -` reads standard input; `bun run x.ts` runs x.ts.
                subcommand = True
                continue
            return False
        option, attached, value = word.partition("=")
        if option in table.inline_long:
            return True
        if option.startswith("--"):
            if option in table.no_stdin:
                no_stdin = True
            elif option in table.values:
                if not attached:
                    value = next(words, "")
                if value.startswith("data:"):
                    return True
            elif option not in table.flags and not attached:
                # `--max-old-space-size=4096` cannot take the next word.
                return True
            continue
        if word in table.no_stdin:
            no_stdin = True
            continue
        if word in table.values:
            if next(words, "").startswith("data:"):
                return True
            continue
        if word in table.flags:
            continue
        if word[:2] in table.values:
            # `-Wignore::DeprecationWarning`, `-r./x`: the value is attached.
            if word[2:].startswith("data:"):
                return True
            continue
        letters = word[1:]
        if attached:
            return True
        if any(letter in table.inline_letters for letter in letters):
            return True
        if letters and all(letter in table.flag_letters for letter in letters):
            continue
        return True
    return not no_stdin


# Runner programs (#256). pnpm 12.9's own commands, with their aliases, from
# `pnpm --help`: a word on a pnpm line that is none of these and no package
# script is a program pnpm runs from its bin folders or `PATH`
# (`pnpm uname -s` ran `uname`).
PNPM_COMMANDS = frozenset({
    "access", "init", "recursive", "multi", "m", "add", "install", "i", "install-test", "it",
    "update", "up", "upgrade", "outdated", "audit", "change", "version", "lane", "bugs", "issues",
    "list", "ls", "ll", "la", "licenses", "licences", "why", "view", "info", "show", "v", "sbom",
    "whoami", "deprecate", "undeprecate", "unpublish", "star", "unstar", "stars", "dist-tag",
    "dist-tags", "ping", "doctor", "search", "s", "se", "find", "rebuild", "rb", "pack", "publish",
    "stage", "remove", "uninstall", "rm", "un", "uni", "patch", "patch-commit", "patch-remove",
    "peers", "set-script", "ss", "test", "t", "tst", "run", "run-script", "tasks", "pipeline",
    "exec", "dlx", "create", "completion", "start", "stop", "restart", "find-hash", "runtime", "rt",
    "env", "shim", "bin", "clean", "purge", "ci", "clean-install", "ic", "install-clean", "root",
    "prefix", "config", "c", "get", "set", "pkg", "pack-app", "store", "cache", "cat-file",
    "cat-index", "ignored-builds", "approve-builds", "link", "ln", "import", "dedupe", "deploy",
    "prune", "fetch", "unlink", "dislink", "docs", "home", "repo", "self-update", "setup", "login",
    "adduser", "team", "owner", "owners", "logout", "with", "edit", "profile", "token", "xmas", "help",
})
# Not `--userconfig`: npm reads node-options from the file it names (#277).
NPM_GLOBAL_VALUES = frozenset({"--prefix", "--loglevel", "-w", "--workspace"})
NPM_GLOBAL_FLAGS = frozenset({
    "-s", "--silent", "-q", "--quiet", "-y", "--yes", "--workspaces", "--ws", "-v", "--version", "-h", "--help",
})

# npm settings that run code, which npm also takes after its verb
# (`npm run x --userc <file>`) and from any unambiguous prefix (#277: npm 11
# expanded `--userc`, `--node-o`, `--scr` and `--globalc`, and ran each).
NPM_PROGRAM_CONFIG = ("node-options", "userconfig", "globalconfig", "script-shell")


def npm_sets_program_config(args: list[str]) -> bool:
    """Whether an npm or npx line, before a `--`, gives one of
    `NPM_PROGRAM_CONFIG` or a prefix of one, in any case, `-` or `_`."""
    for word in args:
        if word == "--":
            return False
        if word.startswith("--"):
            key = word[2:].partition("=")[0].lower().replace("_", "-")
            # `--global` is npm's own setting, not a prefix npm expands.
            if key != "global" and any(setting.startswith(key) for setting in NPM_PROGRAM_CONFIG):
                return True
    return False


# `mise exec`'s own options before its tool arguments, from mise's `--help`:
# those that take the next word, and the rest.
MISE_EXEC_VALUES = frozenset({
    "-c", "--command", "-j", "--jobs", "--allow-env", "--allow-net", "--allow-read", "--allow-write",
    "--secrets", "-C", "--cd", "-E", "--env",
})
MISE_EXEC_FLAGS = frozenset({
    "--deny-all", "--deny-env", "--deny-net", "--deny-read", "--deny-write", "--fresh-env", "--no-deps",
    "--raw", "--secrets-all", "-h", "--help", "-q", "--quiet", "--verbose", "-y", "--yes", "--locked",
    "--silent",
})


# yarn's commands, classic's (`src/cli/commands/index.js`) and the current
# one's (each plugin's `sources/commands/`), read 2026-12-04: any other word
# is a script or a bin. Then its options before that word, classic's from
# `src/cli/index.js` and its `install` and `add`, and the current one's
# `install`: those that take nothing, and those that take the next word
# unless it is an option (`--emoji [bool]` too). `--use-yarnrc` is left out
# on purpose: the file it names can name the yarn to run.
YARN_COMMANDS = frozenset({
    "access", "add", "audit", "autoclean", "bin", "cache", "check", "config", "constraints", "create",
    "dedupe", "dlx", "exec", "explain", "generate-lock-entry", "generateLockEntry",
    "global", "help", "import", "info", "init", "install", "licenses", "link", "list", "lockfile", "login",
    "logout", "node", "npm", "outdated", "owner", "pack", "patch", "patch-commit", "plugin", "policies",
    "prune", "publish", "rebuild", "remove", "run", "search", "set", "stage", "tag", "team", "unlink",
    "unplug", "up", "upgrade", "upgrade-interactive", "upgradeInteractive", "version", "versions", "why",
    "workspace", "workspaces",
})
YARN_GLOBAL_FLAGS = frozenset({
    "--check-cache", "--check-files", "--check-resolutions", "--disable-pnp", "--enable-pnp", "--flat",
    "--focus", "--force", "--frozen-lockfile", "--har", "--ignore-engines", "--ignore-optional",
    "--ignore-platform", "--ignore-scripts", "--immutable", "--immutable-cache", "--inline-builds", "--json",
    "--link-duplicates", "--no-bin-links", "--no-default-rc", "--no-lockfile", "--no-node-version-check",
    "--no-progress", "--non-interactive", "--offline", "--pnp", "--prefer-offline", "--pure-lockfile",
    "--refresh-lockfile", "-s", "--silent", "--skip-integrity-check", "--strict-semver", "--update-checksums",
    "--verbose", "-v", "--version", "-h", "--help",
    "-W", "--ignore-workspace-root-check", "-D", "--dev", "-P", "--peer", "-O", "--optional", "-E", "--exact",
    "-T", "--tilde", "-A", "--audit",
})
# Those that name a folder yarn writes in, read from `--cwd`'s.
YARN_FOLDERS = frozenset({
    "--cache-folder", "--global-folder", "--link-folder", "--modules-folder", "--preferred-cache-folder",
})
YARN_GLOBAL_VALUES = frozenset({
    *YARN_FOLDERS, "--cwd", "--emoji", "--https-proxy", "--mutex", "--network-concurrency",
    "--network-timeout", "--otp", "--prod", "--production", "--proxy", "--registry",
    "--scripts-prepend-node-path",
})


def yarn_command(args: list[str]) -> int:
    """Where yarn's command sits in ``args``: the first word that is neither
    an option nor the value of the option before it (`src/cli/index.js`);
    past the last when there is none, and yarn installs."""
    return next(
        (
            index
            for index, (before, word) in enumerate(zip(["", *args], args))
            if not word.startswith("-") and before not in YARN_GLOBAL_VALUES
        ),
        len(args),
    )


def yarn_option_paths(args: list[str], options: frozenset[str], cwd: Path) -> list[Path] | None:
    """The paths ``args`` gives the listed options, a bare name too; None when
    one has none, or cannot be read."""
    values: list[str] = []
    for word, following in zip(args, [*args[1:], ""]):
        option, attached, value = word.partition("=")
        if option in options:
            values.append(value if attached else following)
    return resolve_mutation_paths(values, cwd)


def yarn_folders(args: list[str], cwd: Path) -> list[Path] | None:
    """The folders yarn's options name, which `generic_mutation_paths` reads
    as paths only when they look like one (`--modules-folder vendor`); None
    when one cannot be read. yarn reads the others from the last `--cwd`."""
    moved = yarn_option_paths(args, frozenset({"--cwd"}), cwd)
    if moved is None:
        return None
    *_before, place = cwd, *moved
    read = yarn_option_paths(args, YARN_FOLDERS, place)
    return None if read is None else moved + read


class RunnerProgram(NamedTuple):
    """The program a runner's line starts (`runner_program`)."""

    # Where the program's word sits in the runner's arguments.
    index: int
    # The folder the runner runs it in.
    folder: Path
    # The `node_modules/.bin` folders the runner provably looks in first.
    bins: tuple[Path, ...]
    # A folder the program is read from too, when a selector runs it in
    # packages the guard does not place: the workspace root, from which a
    # path up and out is reached no later than from any package below it.
    also: Path | None = None
    # Whether a program not found in ``bins`` is a package the runner
    # fetches, whose bin is that package's code, whatever its name: `npx -p
    # <pkg> touch` runs the package's `touch`, not this machine's. npm 11
    # did not fall back to `PATH` (`npx --no -- uname -s` found nothing to
    # run), and `pnpm dlx` installs the package it names.
    fetched: bool = False
    # Whether the line names the package (`npx -p <pkg>`, `pnpm dlx
    # --package <pkg>`): then the program is one of its bins, and even a
    # shell's or an interpreter's name proves nothing.
    packaged: bool = False


def nearest_holding(folder: Path, name: str) -> Path | None:
    """The nearest of ``folder`` and its parents that holds ``name``."""
    return next((place for place in (folder, *folder.parents) if (place / name).exists()), None)


def package_scripts(folder: Path, moved: bool = False) -> frozenset[str]:
    """The script names of the package ``folder`` is in, or, when `--dir`
    moved pnpm there (``moved``), of ``folder``'s own manifest (as
    `pnpm_bins` reads it)."""
    # A moved folder with no manifest of its own fails to read (OSError).
    root = folder if moved else nearest_holding(folder, "package.json")
    try:
        manifest = json.loads((root / "package.json").read_text(encoding="utf-8")) if root else {}
    except (OSError, ValueError):
        # ValueError covers a bad manifest's UnicodeDecodeError too.
        return frozenset()
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    return frozenset(scripts) if isinstance(scripts, dict) else frozenset()


def pnpm_bins(folder: Path, recursive: bool, moved: bool) -> tuple[Path, ...]:
    """The bin folders `pnpm exec` looks in from ``folder``, and the
    workspace root's. Run from ``folder``, pnpm 12.9 looked in its nearest
    package's (from `packages/kavach/python`, kavach's `tsc`); moved there by
    `--dir` (``moved``), in that folder's own only (`--dir
    packages/kavach/python` ran the root's `tsc`, and outside a workspace
    `--dir sub` found none of its package's). A bin of an outer folder that
    is neither it did not find. Across every package (`-r`), only the
    workspace root's is looked in by all of them."""
    places: list[Path] = []
    package = folder if moved else nearest_holding(folder, "package.json")
    if package is not None and not recursive:
        places.append(package / "node_modules" / ".bin")
    workspace = nearest_holding(folder, "pnpm-workspace.yaml")
    if workspace is not None:
        places.append(workspace / "node_modules" / ".bin")
    return tuple(places)


def runner_program(name: str, args: list[str], cwd: Path) -> RunnerProgram | bool | None:
    """The program a runner's line starts, False when it starts none (a
    package script, a package or tool subcommand), or None when its slot
    cannot be read: an option the runner's tables do not list may take the
    next word.

    pnpm: `exec`, `dlx` and its implicit form (`pnpm uname`, for a word that
    is neither a pnpm command nor a script of the package), after its global
    options, and through `recursive` and `-r`. `pnpm with <version>` and
    `pnpm create` fail closed. npm: `exec` and `x`; npx. mise: `exec` and
    `x`, the program after `--`; a tool argument fails closed. yarn: its
    implicit form (`yarn <bin>`), from its source; `yarn dlx` fetches the
    package it runs and fails closed. bun's are not read here (unprobed: not
    installed). yarn's and bun's `exec` already fail closed.
    """
    if name == "yarn":
        # `dlx` anywhere before a `--` fails closed, since yarn takes a
        # command after `workspace <name>` and `workspaces foreach` too
        # (yarn's documentation), except as the script a leading `run`
        # names (`yarn run dlx`, Cubic on #285). A `run` later on the line
        # may be an option's value (`yarn --cwd run dlx`).
        words = args[: args.index("--")] if "--" in args else args
        if "dlx" in (words[2:] if words[:1] == ["run"] else words):
            return None
        index = yarn_command(words)
        leading = words[:index]
        if any(
            word.startswith("-") and word.partition("=")[0] not in {*YARN_GLOBAL_FLAGS, *YARN_GLOBAL_VALUES}
            for word in leading
        ):
            return None
        moved = yarn_option_paths(leading, frozenset({"--cwd"}), cwd)
        if moved is None:
            return None
        if not words[index:]:
            return False
        word = words[index]
        *_before, folder = cwd, *moved
        if word in YARN_COMMANDS or word in package_scripts(folder):
            return False
        # yarn runs only a script or a bin, in its package's or the
        # workspace root's folder, never a program on `PATH` (`run.js`): a
        # bin not found here is a package's code, as one `npx` fetches is.
        bins = tuple(place / "node_modules" / ".bin" for place in (folder, *folder.parents))
        return RunnerProgram(index, folder, bins, fetched=True)
    if name == "pnpm":
        _subcommands, _modes, flags, values = RUNNER_SHELL_MODES["pnpm"]
        recursive = False
        selectors: list[str] = []
        words = enumerate(args)
        for index, word in words:
            option, attached, _ = word.partition("=")
            if word.startswith("--config.") and attached:
                continue
            if option in values:
                if option in {"-C", "--dir", "-F", "--filter", "--filter-prod"}:
                    selectors.extend([word] if attached else args[index : index + 2])
                if not attached:
                    next(words, None)
            elif option in flags:
                # `--color=always` too.
                recursive = recursive or option in {"-r", "--recursive"}
                if option in {"-w", "--workspace-root"}:
                    selectors.append(option)
            elif word.startswith("-"):
                return None
            elif word in {"recursive", "multi", "m"}:
                recursive = True
            else:
                break
        else:
            return False
        verb = args[index]
        if verb in PNPM_COMMANDS and verb not in {"exec", "dlx", "with", "create", "set", "config", "c"}:
            return False
        # One `--dir` or `--filter` naming one folder moves it, and `-w` to
        # the workspace root; a filter that names several packages runs the
        # program in each. A `--dir` the guard cannot place, or two
        # selectors, fail closed.
        folder, moved, unplaced = cwd, False, False
        if selectors in (["-w"], ["--workspace-root"]):
            root = nearest_holding(cwd, "pnpm-workspace.yaml")
            if root is None:
                return None
            folder, moved = root, True
        elif selectors:
            selected = pnpm_selected_directory(selectors + ["run"], cwd)
            if isinstance(selected, tuple):
                folder, moved = selected[0], True
            elif selectors[0].partition("=")[0] in {"-C", "--dir"} or any(
                # The first is always an option: a second one follows.
                word.startswith("-") for word in selectors[1:]
            ):
                return None
            else:
                recursive, unplaced = True, True
        verb = args[index]
        if verb in {"with", "create"}:
            return None
        if verb == "set" or (verb in {"config", "c"} and args[index + 1 : index + 2] in (["set"], ["delete"])):
            # A setting pnpm reads on every later run (`node-options`,
            # `script-shell`), written where the guard does not read.
            return None
        if verb in {"exec", "dlx"}:
            # `values` lists what dlx's own slot takes too (`--package`, `--cpu`).
            fetched = verb in {"dlx"}
            unbinned, hidden, packaged, ended = fetched, False, False, False
            slot = enumerate(args[index + 1 :], index + 1)
            for index, word in slot:
                # The program is the first word that is no option, or the
                # word after `--`.
                if ended or not word.startswith("-"):
                    break
                if word == "--":
                    ended = True
                    continue
                option, attached, value = word.partition("=")
                if option in {"-F", "--filter", "--filter-prod", "-r", "--recursive", "-w", "--workspace-root"}:
                    # pnpm 12.9 applies a selector in the slot too
                    # (`pnpm exec --filter <pkg> tsc` ran the package's), so
                    # which bin folders it looks in is not read: the program
                    # is read as the bare line, from here and from the
                    # workspace root (`RunnerProgram.also`).
                    unbinned = hidden = True
                packaged = packaged or (fetched and option == "--package")
                if option in values:
                    if not attached:
                        _at, value = next(slot, (None, ""))
                    if option in {"-C", "--dir"}:
                        if moved:
                            # pnpm reads this `--dir` from the shell's
                            # folder, not the selected one, and it wins
                            # (`pnpm --dir A exec --dir B pwd` printed B).
                            return None
                        place = resolve_shell_path(value, folder)
                        if place is None:
                            return None
                        folder, moved = place, True
                elif option not in flags:
                    return None
            else:
                return False
            bins = () if unbinned else pnpm_bins(folder, recursive, moved)
            spread = recursive or hidden
            return RunnerProgram(
                index, folder, bins, nearest_holding(folder, "pnpm-workspace.yaml") if spread else None,
                fetched=fetched, packaged=packaged,
            )
        if verb in PNPM_COMMANDS:
            return False
        scripts = package_scripts(folder, moved)
        if recursive:
            # Across packages, pnpm 12.9 ran the script in each selected
            # package that has it and skipped the others (`pnpm -r uname`,
            # with `uname` a script of one); a word that is a script of no
            # selected package ran as a program (`--filter 'b...' uname`, the
            # script only in `a`, printed `Darwin`). So across every package
            # a script of any is a script; under a filter the guard cannot
            # resolve, only a script of every package is, and any other
            # word fails closed.
            root = nearest_holding(folder, "pnpm-workspace.yaml")
            packages = workspace_packages(root) if root is not None else []
            if packages is None:
                return None
            # Each package holds its manifest (`workspace_packages` read it).
            each = [package_scripts(package) for package, _name in packages]
            if unplaced and root is not None:
                # Outside a workspace, a filter has only this package to
                # select, read below as any line's is.
                if each and all(verb in found for found in each):
                    return False
                return None
            if root is not None:
                # The root is no package `-r` selects: with the script only
                # in the root's manifest, pnpm 12.9 ran `pnpm -r uname` as the
                # program in each package. `--include-workspace-root` adds it.
                scripts = (
                    package_scripts(root, True)
                    if "--include-workspace-root" in args[:index] else frozenset()
                )
            for found in each:
                scripts |= found
        if verb in scripts:
            return False
        return RunnerProgram(
            index, folder, pnpm_bins(folder, recursive, moved),
            nearest_holding(folder, "pnpm-workspace.yaml") if recursive else None,
        )
    if name in {"npm", "npx"}:
        if npm_sets_program_config(args):
            return None
        # Where npx's slot starts, and npm's after its verb.
        start, moved = 0, False
        match name:
            case "npm":
                words = enumerate(args)
                for index, word in words:
                    if not word.startswith("-"):
                        break
                    option, attached, _ = word.partition("=")
                    if option in NPM_GLOBAL_VALUES:
                        if not attached:
                            next(words, None)
                    elif option not in NPM_GLOBAL_FLAGS:
                        return None
                else:
                    # No verb.
                    return False
                moved = any(word.partition("=")[0] in {"--prefix", "-w", "--workspace"} for word in args[:index])
                verb = args[index]
                if verb in {"init", "create", "innit", "explore"} and any(
                    not word.startswith("-") for word in args[index + 1 :]
                ):
                    # `npm init <x>` runs `create-<x>`, a package it downloads;
                    # `npm explore <pkg> -- <cmd>` runs a command in its folder.
                    return None
                if verb == "set" or (verb in {"config", "c"} and args[index + 1 : index + 2] in (["set"], ["delete"])):
                    return None
                if verb not in {"exec", "x"}:
                    return False
                start = index + 1
        _subcommands, _modes, flags, values = NPM_EXEC_SLOT
        downloads, packaged, ended = moved, False, False
        slot = enumerate(args[start:], start)
        for index, word in slot:
            # The program is the first word that is no option, or the word
            # after `--`.
            if ended or not word.startswith("-"):
                break
            if word == "--":
                ended = True
                continue
            option, attached, _ = word.partition("=")
            if option in values:
                # A program from `--package` may be a bin of a package it
                # downloads; under `--prefix` or a workspace, npm looks in
                # another folder's bins.
                downloads = downloads or option in {"--package", "-p", "-w", "--workspace"}
                packaged = packaged or option in {"--package", "-p"}
                if not attached:
                    next(slot, None)
            elif option in flags:
                downloads = downloads or option in {"--workspaces", "--ws"}
            else:
                return None
        else:
            return False
        # npm 11 looks in every folder above, too (`npm exec` ran the
        # workspace root's bin from `packages/kavach`, and npx an outer
        # folder's from an inner package).
        bins = () if downloads else tuple(place / "node_modules" / ".bin" for place in (cwd, *cwd.parents))
        return RunnerProgram(index, cwd, bins, fetched=True, packaged=packaged)
    if name == "mise":
        _subcommands, _modes, flags, values = RUNNER_SHELL_MODES["mise"]
        folder, words = cwd, iter(args)
        for word in words:
            if not word.startswith("-"):
                break
            option, attached, value = word.partition("=")
            if option in values:
                if not attached:
                    value = next(words, "")
                if option in {"-C", "--cd"}:
                    place = resolve_shell_path(value, folder)
                    if place is None:
                        return None
                    folder = place
            elif option not in flags:
                return None
        else:
            return False
        if word not in {"exec", "x"}:
            return False
        rest = list(words)
        before = rest[: rest.index("--")] if "--" in rest else rest
        tools = iter(before)
        for word in tools:
            option, attached, value = word.partition("=")
            if option in MISE_EXEC_VALUES:
                if not attached:
                    value = next(tools, "")
                if option in {"-C", "--cd"}:
                    place = resolve_shell_path(value, folder)
                    if place is None:
                        return None
                    folder = place
            elif not (option in MISE_EXEC_FLAGS or re.fullmatch(r"-v+", option)):
                # A tool argument (`node@24`, `npm:cowsay`) puts that tool's
                # bins ahead of `PATH` (`mise exec node@24.21.0 -- which
                # node` printed mise's node), so the program's name, or a
                # `-c` command's, proves nothing, as under `npx -p <pkg>`. An
                # option the table does not list may take the next word.
                return None
        if "--" not in rest:
            return False
        # The program is the first word after `--`: as many words from the
        # end as follow the `--`.
        after = rest[rest.index("--") + 1 :]
        return RunnerProgram(len(args) - len(after), folder, ()) if after else False
    return False


def env_starts_interpreter(words: list[str]) -> bool:
    """Whether ``words`` are `env` setting variables before a listed
    interpreter (`env CI=1 node x.js`), which a runner starts as it would
    the interpreter alone (#264). `runner_runs_inline_program` has read the
    interpreter's own words. An `env` that moves `PATH`, or sets a variable
    a runner may not be given, is no such line."""
    if words[0] not in {"env"} or not runner_prefix_is_inert(words):
        return False
    parsed = effective_segment(words)
    if parsed is None:
        return False
    started, _wrapped, lookup_modified = parsed
    return not lookup_modified and any(runner_interpreter(word) is not None for word in started[:1])


def runner_program_targets(
    name: str,
    args: list[str],
    cwd: Path,
    *,
    read_namespaces: tuple[Path, ...] = (),
    push_hosts: Sequence[str] = DEFAULT_PUSH_HOSTS,
    nested_depth: int = 0,
) -> list[Path] | None:
    """What the program a runner starts writes, read as the same words
    without the runner, in the folder it runs in; None when that cannot be
    proven.

    A package bin, installed in a bin folder the runner looks in first
    (`pnpm exec niyam`, `npx vitest`), is the repository's code, which the
    README's runner limit already names, and so adds nothing. A shell or a
    listed interpreter is read by `runner_runs_shell_program` and
    `runner_runs_inline_program`, which still let a script file run. Any
    other program is read as it would be without the runner: `pnpm exec
    touch .tmp/x` writes `.tmp/x`, and `pnpm exec deno eval …`,
    `pnpm exec xargs …` or `npx -y <a package not installed>` are unproven,
    as `deno eval …` is.
    """
    found = runner_program(name, args, cwd)
    if found is None:
        return None
    if not found:
        return []
    word = args[found.index]
    base = os.path.basename(word)
    if found.packaged or found.fetched and word.startswith("/"):
        # `npx -p cowsay sh run.sh` runs cowsay's `sh`: the name proves
        # nothing, so no shell or interpreter is read from it. And `npx
        # /bin/bash run.sh` names a package by its path, not the machine's
        # bash (#116).
        return None
    if base in SHELL_INTERPRETERS or runner_interpreter(word) is not None:
        return []
    if "/" not in word and any((place / word).exists() for place in found.bins):
        return []
    if found.fetched:
        # A bin the runner fetches is the package's code, named as it
        # likes: unproven, whatever command its name matches.
        return None
    if env_starts_interpreter(args[found.index :]):
        return []
    program = word[0] + word[1:].partition("@")[0] if "/" not in word else word
    command = shlex.join([program, *args[found.index + 1 :]])
    nested: list[Path] = []
    for folder in dict.fromkeys(place for place in (found.folder, found.also) if place is not None):
        read = mutation_directories(
            command, folder, nested_depth=nested_depth + 1, read_namespaces=read_namespaces,
            push_hosts=push_hosts,
        )
        if read is None:
            return None
        nested.extend(read)
    # The folder the runner's own line runs in is counted by its caller; a
    # folder `--dir` moved the program to stays.
    # The workspace root a selector's program is read from is a place to
    # read from, not one it names.
    counted = {cwd.resolve(), *([found.also.resolve()] if found.also is not None else [])}
    return [target for target in nested if target.resolve() not in counted]


def shell_reads_program_text(args: list[str]) -> bool:
    """Whether a shell given ``args`` runs program text, not a script file:
    `-c`, `-s` (alone or in a cluster), or no script at all, when it reads
    its standard input. Only `--version` and `--help` run nothing. An
    option that takes the next word (`-o posix`, `-O extglob`,
    `--rcfile <f>`) skips it, so `bash -o posix -c …` is read to its `-c`;
    an option this reader does not know cannot hide one, since the `-c`
    after it is still read."""
    words = iter(args)
    for item in words:
        if item == "--":
            return next(words, None) is None
        if item in {"--version", "--help"}:
            continue
        if item in SHELL_VALUE_OPTIONS:
            next(words, None)
            continue
        if item.startswith(("-", "+")):
            if re.fullmatch(r"[-+][A-Za-z]*[cs][A-Za-z]*", item):
                return True
            if re.fullmatch(r"[-+][A-Za-z]*[oO]", item):
                next(words, None)
            continue
        return False
    return not args or not all(item in {"--version", "--help"} for item in args)


# Shell options that take the next word: `-o`/`+o` and bash's `-O`/`+O`
# name an option, `--rcfile` and `--init-file` a file.
SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})


def nested_shell_program(args: list[str]) -> str | None:
    """Return a shell interpreter's ``-c`` program, or fail closed."""

    words = iter(args)
    for item in words:
        if item == "--":
            return None
        if item == "-c" or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", item):
            return next(words, None)
        if not item.startswith(("-", "+")):
            # Executing a script delegates mutation semantics to file content
            # that is outside this command parser's proof boundary.
            return None
    return None


def has_inline_interpreter_program(name: str, args: list[str]) -> bool:
    """Whether a non-shell interpreter executes source from an option."""

    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name):
        # CPython accepts interpreter flags before ``-c`` in the same short
        # option word (for example ``-Ic``). ``-W`` and ``-X`` consume the
        # remainder as their own value, so a later c is not another option.
        words = iter(args)
        for item in words:
            if item == "--" or not item.startswith("-"):
                return False
            if item in {"-W", "-X"}:
                # The next word is the option's value.
                next(words, None)
                continue
            if item.startswith("--"):
                continue
            for option in item.removeprefix("-"):
                if option == "c":
                    return True
                if option in {"W", "X"}:
                    break
        return False

    short_options = NON_SHELL_INLINE_INTERPRETERS.get(name)
    if short_options is None:
        parsed_commands = {
            *PARSED_MUTATORS,
            *ALL_OPERAND_MUTATORS,
            *NAVIGATION_COMMANDS,
            *READ_ONLY_COMMANDS,
            *GENERIC_SCOPED_COMMANDS,
        }
        # An unrecognized executable may itself be an interpreter (for
        # example pwsh -Command). No option-name heuristic can prove opaque
        # program text safe, so only commands with an explicit parser or a
        # reviewed worktree-scoped contract reach generic operand analysis.
        return name not in parsed_commands
    long_options = (
        {"--eval", "--print"} if name in {"bun", "node", "nodejs"} else set()
    )
    for item in args:
        if item == "--" or not item.startswith("-"):
            return False
        if item in long_options or any(
            item.startswith(f"{option}=") for option in long_options
        ):
            return True
        if item.startswith("--"):
            continue
        short_word = item[1:]
        if short_word and (
            short_word[0] in short_options or short_word[-1] in short_options
        ):
            return True
    return False


class TrustedEntry(Protocol):
    """One trusted command, as `config.TrustedCommand` carries it.

    Typed structurally so this module needs no import of the settings loader:
    `script` is a path relative to the repository root, `pattern` must match
    the whole command line.
    """

    script: str
    pattern: re.Pattern[str]


TRUSTED_LINE_UNSAFE = re.compile(r"[^A-Za-z0-9 ._/=:,@+%-]")


def trusted_request(
    command: str, cwd: Path, root: Path, trusted: Sequence[TrustedEntry] = ()
) -> bool:
    """Recognize a consumer's trusted script command, and nothing else.

    Every other python script stays unprovable: its writes cannot be read off
    its command line, so ``mutation_path_operands`` refuses it. A consumer may
    name scripts whose writes it reviewed instead, each with the exact command
    lines that run it (the settings' ``worktree.trustedCommands``). A reviewed
    worktree-management script is the intended case: one whose every write is
    one this guard already permits from the owning worktree as a plain ``git``
    or ``gh`` command, and which refuses the primary checkout and unmanaged
    worktrees itself. No entries: no script is trusted.

    A pattern should accept no quoting and no shell metacharacter, so word
    splitting of any string it accepts yields exactly its words: nothing then
    needs parsing to prove what runs.

    The match is exact so nothing else inherits it: the whole command matches
    one entry's pattern (no extra words, no path-qualified or versioned
    interpreter, no environment prefix unless the pattern spells one), run from
    the worktree root, with that entry's script a regular file of the
    worktree's own reached through no symlink. Callers must establish
    ownership first.

    The command may also open the line and be followed only by reviewed
    redirections and read-only segments, which change nothing:
    ``... begin --branch claude/x 2>&1 | tail -5; git log -1``.
    First, so no `cd` before it can move which script runs.
    """

    if not trusted:
        return False
    line = ReviewedLine(command)
    for entry in trusted:
        if not line.matches(entry.pattern):
            continue
        resolved = root.resolve()
        script = resolved / entry.script
        if cwd.resolve() == resolved and script.is_file() and script.resolve() == script:
            return True
    return False


class ReviewedLine:
    """One command line, as a consumer's reviewed pattern is matched to it.

    A whole line of plain words matches when the pattern matches all of it. A
    loose pattern (`.*`) must not admit a line that hides another command, so
    any other line matches only by its first segment, as plain words, followed
    by nothing but read-only segments (reviewed redirections included). The
    parse is done once, for the first pattern that needs it.
    """

    def __init__(self, command: str) -> None:
        self.command = command
        self.plain = TRUSTED_LINE_UNSAFE.search(command) is None
        self.opening: tuple[str, list[list[str]]] | None = None
        self.rest_is_inert: bool | None = None

    def matches(self, pattern: re.Pattern[str]) -> bool:
        if self.plain and pattern.fullmatch(self.command):
            return True
        if self.opening is None:
            self.opening = trusted_opening(self.command)
        first, rest = self.opening
        if not first or not pattern.fullmatch(first):
            return False
        if self.rest_is_inert is None:
            self.rest_is_inert = all(segment_is_read_only(words) for words in rest)
        return self.rest_is_inert


class ReadOnlyEntry(Protocol):
    """One reviewed read-only command, as `config.ReadOnlyCommand` carries it:
    `pattern` must match the whole command line, and `env` pairs each
    variable with the values the hook's environment may hold for it."""

    pattern: re.Pattern[str]
    env: tuple[tuple[str, tuple[str, ...]], ...]


def read_only_request(
    command: str,
    cwd: Path,
    root: Path,
    entries: Sequence[ReadOnlyEntry],
    environ: Mapping[str, str],
) -> bool:
    """Recognize a command line the consumer reviewed as only reading.

    Such a command reads although this parser cannot prove it: a package
    runner's script, say, whose writes are the consumer's to review, not
    kavach's. It needs no owned worktree, so the match is held as tight as a
    trusted command's (``ReviewedLine``), and two more conditions apply:

    - It runs from the checkout's root (``root``), so a relative script or
      a package manifest means the root's own, never a subfolder's.
    - Every variable the entry names holds one of its listed values in
      ``environ``, the hook's own environment, which the command line cannot
      set.

    No entries: nothing is admitted here.
    """

    if not entries or cwd.resolve() != root.resolve():
        return False
    line = ReviewedLine(command)
    for entry in entries:
        if all(environ.get(name) in values for name, values in entry.env) and line.matches(
            entry.pattern
        ):
            return True
    return False


class ReviewedSubcommandEntry(Protocol):
    """One subcommand of a reviewed CLI, as `config.ReviewedSubcommand`
    carries it: its leading words, the options whose value is a path, and
    whether its operands are paths."""

    words: tuple[str, ...]
    path_options: tuple[str, ...]
    path_operands: bool


class ReviewedCLIEntry(Protocol):
    """One reviewed CLI, as `config.ReviewedCLI` carries it."""

    program: str
    subcommands: tuple[ReviewedSubcommandEntry, ...]


# What a bare (unquoted) word of a reviewed CLI's line may hold: characters no
# shell gives a meaning to, mid-word. Everything else -- an operator, a
# redirection, `$`, a backtick, a backslash, a glob, `~`, `#`, a brace --
# makes the line no reviewed CLI's at all.
REVIEWED_BARE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/=:,@+%-"
)
# Inside double quotes, the characters that still expand (`$`, a backtick) or
# escape (`\`).
REVIEWED_DOUBLE_QUOTED_UNSAFE = frozenset("$`\\")


def reviewed_cli_words(command: str) -> list[str] | None:
    """The words of ``command`` as the shell passes them, quotes removed; None
    unless every character is literal.

    The grammar is a small one, so nothing in it needs evaluating: words split
    by spaces and tabs, each made of bare characters (``REVIEWED_BARE``),
    single-quoted text (anything but a single quote) and double-quoted text
    holding no ``$``, backtick or backslash. An unquoted ``=`` may not start a
    word: zsh replaces ``=name`` with the path of the program ``name``. So a
    line with a redirection, a pipe, a chain, a newline outside quotes, a
    comment, a substitution, an expansion or a glob is no list of words here.
    """

    words: list[str] = []
    current: list[str] | None = None
    characters = iter(command)
    for character in characters:
        if character in " \t":
            if current is not None:
                words.append("".join(current))
                current = None
            continue
        if current is None:
            if character == "=":
                return None
            current = []
        if character == "'":
            for quoted in characters:
                if quoted == "'":
                    break
                current.append(quoted)
            else:
                return None
        elif character == '"':
            for quoted in characters:
                if quoted == '"':
                    break
                if quoted in REVIEWED_DOUBLE_QUOTED_UNSAFE:
                    return None
                current.append(quoted)
            else:
                return None
        elif character in REVIEWED_BARE:
            current.append(character)
        else:
            return None
    if current is not None:
        words.append("".join(current))
    return words


def judged_here(name: str) -> bool:
    """Whether this module reads ``name``'s writes itself (a reader, a
    mutator, a runner, a shell, a wrapper or an interpreter), so no consumer
    may list it as a reviewed CLI: its own parser keeps judging it."""

    return (
        name in READ_COMMANDS
        or name in READ_ONLY_COMMANDS
        or name in GENERIC_SCOPED_COMMANDS
        or name in SHELL_INTERPRETERS
        or name in SHELL_COMMAND_WRAPPERS
        or name in SHELL_CONTROL_WORDS
        or name in NAVIGATION_COMMANDS
        or name in ALL_OPERAND_MUTATORS
        or name in PARSED_MUTATORS
        or is_non_shell_interpreter(name)
    )


def declared_path_values(
    args: list[str], subcommand: ReviewedSubcommandEntry
) -> list[str] | None:
    """The values ``args`` gives the subcommand's declared paths; None when a
    declared option has no value.

    Every word is looked at, without knowing which other options take a
    value, so this finds every path the CLI could read the line as naming,
    and perhaps a few more: an operand that is really an option's value, or
    an option, is still confined when operands are paths. After a literal
    ``--`` every word is an operand.
    """

    values: list[str] = []
    options = subcommand.path_options
    operands_only = False
    words = iter(args)
    for word in words:
        if not operands_only:
            if word == "--":
                operands_only = True
                continue
            if word in options:
                path = next(words, None)
                if path is None:
                    return None
                values.append(path)
                continue
            attached = next(
                (
                    option
                    for option in options
                    if word.startswith(f"{option}=")
                    or (not option.startswith("--") and word.startswith(option))
                ),
                None,
            )
            if attached is not None:
                value = word[len(attached) :]
                values.append(value[1:] if value.startswith("=") else value)
                continue
        # An operand path is confined even when it starts with `-`: a CLI
        # may read `-x/../../r.md` as one, and `--lint` resolves inside.
        if subcommand.path_operands:
            values.append(word)
    return values


def reviewed_cli_paths(
    command: str, cwd: Path, root: Path, entries: Sequence[ReviewedCLIEntry]
) -> list[Path] | None:
    """The paths a reviewed CLI's command line declares, resolved; None when
    the line is no reviewed CLI's.

    Such a CLI writes off its command line, so this parser cannot follow it;
    the consumer reviewed what it writes instead (the settings'
    ``worktree.reviewedCLIs``): only under the git toplevel, and on the paths
    its options and operands declare. So the line is admitted only as tight
    as that review: one command of literal words (``reviewed_cli_words``),
    the program named bare first (no variable prefix, no path), one listed
    subcommand's words next, run from the worktree's root. What the caller
    confines is the returned paths; every other word is data, however it
    reads. Callers must establish ownership first.
    """

    if not entries or cwd.resolve() != root.resolve():
        return None
    words = reviewed_cli_words(command)
    if not words:
        return None
    for entry in entries:
        if words[0] != entry.program or judged_here(entry.program):
            continue
        for subcommand in entry.subcommands:
            end = 1 + len(subcommand.words)
            if tuple(words[1:end]) != subcommand.words:
                continue
            values = declared_path_values(words[end:], subcommand)
            if values is None or "" in values:
                continue
            return [
                (Path(value) if Path(value).is_absolute() else cwd / value).resolve()
                for value in values
            ]
    return None


def reviewed_cli_named(
    command: str, entries: Sequence[ReviewedCLIEntry]
) -> ReviewedCLIEntry | None:
    """The reviewed CLI whose program opens ``command``, admitted or not."""

    words = command.split()
    return next(
        (
            entry
            for entry in entries
            if words and words[0] == entry.program and not judged_here(entry.program)
        ),
        None,
    )


def trusted_opening(command: str) -> tuple[str, list[list[str]]]:
    """The first segment of ``command`` as plain words, and the segments after.

    The words are empty when the line does not parse or when any word of the
    first segment carries quoting: a pattern then has nothing to match.
    """

    segments = split_commands(command)
    if not segments:
        return "", []
    first, rest = segments[0], segments[1:]
    if not all(
        isinstance(word, ShellWord) and not any(word.protected) for word in first
    ):
        return "", []
    return " ".join(first), rest


def is_non_shell_interpreter(name: str) -> bool:
    """Whether an executable can run opaque source or script files directly."""

    return name in NON_SHELL_INLINE_INTERPRETERS or bool(
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name)
    )


def install_uses_directory_mode(args: list[str]) -> bool:
    """Recognize ``install -d`` without mistaking attached option values."""

    value_options = {"g", "m", "o", "S", "t", "Z"}
    for item in args:
        if item == "--":
            return False
        if item == "--directory":
            return True
        if item.startswith("--") or not item.startswith("-"):
            continue
        for option in item.removeprefix("-"):
            if option == "d":
                return True
            if option in value_options:
                break
    return False


def install_long_options_are_unambiguous(args: list[str]) -> bool:
    """Reject GNU long-option abbreviations and unsupported long options."""

    flags = {
        "--backup",
        "--compare",
        "--context",
        "--directory",
        "--help",
        "--no-target-directory",
        "--preserve-context",
        "--preserve-timestamps",
        "--strip",
        "--verbose",
        "--version",
    }
    values = {
        "--group",
        "--mode",
        "--owner",
        "--strip-program",
        "--suffix",
        "--target-directory",
    }
    words = iter(args)
    for item in words:
        if item == "--":
            return True
        if not item.startswith("--"):
            continue
        option, separator, value = item.partition("=")
        if option in flags:
            if separator and (
                option not in {"--backup", "--context"} or not value
            ):
                return False
            continue
        if option not in values:
            return False
        if separator:
            if not value:
                return False
            continue
        if next(words, None) is None:
            return False
    return True


def sed_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """Resolve input files for an in-place sed invocation."""

    positionals: list[str] = []
    program_from_option = False
    empty_suffix = False
    options = True
    words = iter(args)
    # The word after the one being read, so `-i` can see whether `''` follows.
    following = next(words, None)
    while following is not None:
        item, following = following, next(words, None)
        if options and item == "--":
            options = False
            continue
        if options and item in {"-e", "--expression", "-f", "--file"}:
            if following is None:
                return None
            program_from_option = True
            following = next(words, None)
            continue
        if options and any(
            item.startswith(prefix)
            for prefix in ("-e", "-f", "--expression=", "--file=")
        ):
            program_from_option = True
            continue
        if options and item == "-i" and following == "":
            empty_suffix = True
            following = next(words, None)
            continue
        if options and item.startswith("-"):
            continue
        positionals.append(item)
    # BSD sed reads `-i ''` as an empty suffix and the next positional as the
    # program; GNU sed reads `''` as the program and every positional as a
    # file. Which sed runs is unknown, so both readings' files are resolved.
    files = (
        positionals
        if program_from_option or empty_suffix
        else positionals[1:]
    )
    resolved = resolve_mutation_paths(files, cwd)
    if resolved and empty_suffix and not program_from_option:
        # The first positional is BSD's program and only GNU's file. sed -i
        # rewrites files it could open and creates none, so as a file it can
        # only be written if it exists: `sed -i '' '/^import/d' f` edits f
        # alone unless a file /^import/d exists.
        program = resolved[0]
        if not os.path.lexists(program):
            resolved = resolved[1:]
    return resolved


def find_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """Resolve paths changed by supported mutating ``find`` actions."""

    words = iter(args)
    # The first word not yet placed, or None once every word is.
    word: str | None
    for word in words:
        if word not in {"-H", "-L", "-P"}:
            break
    else:
        word = None
    if word == "-D":
        if next(words, None) is None:
            return None
        word = next(words, None)
    if word is not None and re.fullmatch(r"-O\d+", word):
        word = next(words, None)
    if word == "--":
        word = next(words, None)
    elif word is not None and word.startswith("-"):
        # An unknown leading option makes the path/expression boundary
        # ambiguous. A mutating invocation must therefore fail closed.
        return None

    rest = [] if word is None else [word, *words]
    roots: list[str] = []
    for item in rest:
        if item in {"!", "(", ")", ","} or item.startswith("-"):
            break
        roots.append(item)

    expression = rest[len(roots):]
    if any(
        action in expression
        for action in {"-exec", "-execdir", "-ok", "-okdir"}
    ):
        # The nested command can compute an arbitrary destination.
        return None

    destinations: list[str] = []
    if "-delete" in expression:
        destinations.extend(roots or ["."])

    output_action_values = {
        "-fls": 1,
        "-fprint": 1,
        "-fprint0": 1,
        "-fprintf": 2,
    }
    actions = iter(expression)
    for action in actions:
        value_count = output_action_values.get(action)
        if value_count is None:
            continue
        values = [next(actions, None) for _ in range(value_count)]
        if None in values:
            return None
        destinations.append(values[0])

    return resolve_mutation_paths(destinations, cwd)


# `kill`'s words, joined by spaces: a signal (`-9`, `-TERM`, `-s TERM`,
# `-n 9`), then each process, a pid above 0 or a job.
KILL_LINE = re.compile(r"(?:-(?:[sn] )?[A-Z0-9]+ )?(?:-- )?(?:(?:[1-9][0-9]*|%(?:[0-9]+|[%+-])?)(?: (?!$)|$))+")


def kill_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """No path, for a ``kill`` that names each process it signals.

    ``kill`` writes no file, so in an owned worktree a session may stop a
    program it started (veda#745). A process is a pid or a job (``%1``).
    Anything else fails closed: pid 0 and negative pids signal whole groups,
    ``-1`` every process of the user, and an expansion hides what it names.
    """

    return [] if KILL_LINE.fullmatch(" ".join(args)) else None


def truncate_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """Resolve files truncated by a supported GNU ``truncate`` invocation."""

    positionals: list[str] = []
    options = True
    words = iter(args)
    for item in words:
        if options and item == "--":
            options = False
            continue
        if options and item in {"-r", "--reference", "-s", "--size"}:
            if next(words, None) is None:
                return None
            continue
        if options and (
            re.fullmatch(r"-[rs].+", item)
            or item.startswith("--reference=")
            or item.startswith("--size=")
        ):
            continue
        if options and (
            item in {"--help", "--io-blocks", "--no-create", "--version"}
            or re.fullmatch(r"-[co]+", item)
        ):
            continue
        if options and item.startswith("-"):
            return None
        positionals.append(item)
    return resolve_mutation_paths(positionals, cwd)


def tee_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """Resolve output files for a supported GNU ``tee`` invocation."""

    positionals: list[str] = []
    options = True
    for item in args:
        if options and item == "--":
            options = False
            continue
        if options and (
            item in {
                "--append",
                "--help",
                "--ignore-interrupts",
                "--output-error",
                "--version",
            }
            or item.startswith("--output-error=")
            or re.fullmatch(r"-[aip]+", item)
        ):
            continue
        if options and item.startswith("-"):
            return None
        if item == os.devnull and expansion_risk(item) is None:
            # Writing /dev/null changes no file.
            continue
        positionals.append(item)
    return resolve_mutation_paths(positionals, cwd)


def dd_mutation_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """Resolve the output file for a supported GNU ``dd`` invocation."""

    operands = {
        "bs",
        "cbs",
        "conv",
        "count",
        "ibs",
        "if",
        "iflag",
        "obs",
        "of",
        "oflag",
        "oseek",
        "seek",
        "skip",
        "status",
    }
    destinations: list[str] = []
    for item in args:
        if item in {"--help", "--version"}:
            continue
        if "=" not in item:
            return None
        name, value = item.partition("=")[0], shell_option_value(item)
        if name not in operands:
            return None
        if name == "of":
            destinations.append(value)
    return resolve_mutation_paths(destinations, cwd)


def git_worktree_mutation_paths(
    words: list[str], command_index: int, cwd: Path
) -> list[Path] | None:
    args = words[command_index + 1 :]
    if not args:
        return []
    action = args[0]
    parsed = command_positionals(
        args[1:],
        value_options={"-b", "-B", "--reason"},
    )
    if parsed is None:
        return None
    positionals, _target_directory = parsed
    if action == "add":
        path_values = positionals[:1]
    elif action == "move":
        path_values = positionals[:2]
    elif action in {"lock", "remove", "unlock"}:
        path_values = positionals[:1]
    elif action == "repair":
        path_values = positionals
    else:
        return []
    return resolve_mutation_paths(path_values, cwd)


def git_checkout_index_paths(args: list[str], cwd: Path) -> list[Path] | None:
    """The folders ``git checkout-index --prefix=<p>`` writes into.

    Git prepends the prefix to each path as text and resolves the result
    from the top of the work tree, not from the folder it runs in:
    ``git -C sub checkout-index --prefix=../x/ ../a`` writes ``<top>/../x/a``
    (git 2.54). ``--prefix=../x`` writes ``<top>/../xa``, so the folder is
    the parent of the prefix with a name appended.
    """
    prefixes = git_checkout_index_prefixes(args)
    if prefixes is None:
        return None
    if not prefixes:
        return []
    state = checkout_state(cwd)
    if state is None:
        return None
    targets: list[Path] = []
    for prefix in prefixes:
        target = resolve_shell_path(shell_suffixed(prefix, "x"), state[0])
        if target is None:
            return None
        targets.append(target.parent)
    return targets


def metadata_mutation_paths(
    name: str, args: list[str], cwd: Path
) -> list[Path] | None:
    """Resolve files changed by chmod, chown, and chgrp."""

    # Each value option maps to whether it names a reference file, which
    # makes every positional a path.
    short_flags, value_options = {
        "chmod": (set("RfcvHLP"), {"--reference": True}),
        "chown": (set("RcfhvnHLPx"), {"--from": False, "--reference": True}),
        "chgrp": (set("RcfhvnHLPx"), {"--reference": True}),
    }[name]
    long_flags = {
        "--changes",
        "--dereference",
        "--help",
        "--no-dereference",
        "--no-preserve-root",
        "--preserve-root",
        "--quiet",
        "--recursive",
        "--silent",
        "--verbose",
        "--version",
    }

    positionals: list[str] = []
    reference_mode = False
    options = True
    chmod_mode = re.compile(
        r"[ugoa]*[-+=][rwxXstugo]*(?:,[ugoa]*[-+=][rwxXstugo]*)*"
    )
    words = iter(args)
    for item in words:
        if options and item == "--":
            options = False
            continue
        if options and name == "chmod" and chmod_mode.fullmatch(item):
            positionals.append(item)
            options = False
            continue
        matching_value = next(
            (
                option
                for option in value_options
                if item == option or item.startswith(f"{option}=")
            ),
            None,
        )
        if options and matching_value:
            reference_mode = reference_mode or value_options[matching_value]
            # `--reference r` takes the next word; `--reference=r` holds its
            # value (no option here has an `=` of its own).
            if "=" not in item and next(words, None) is None:
                return None
            continue
        if options and item in long_flags:
            continue
        if options and item.startswith("--"):
            return None
        if options and item.startswith("-"):
            if not item[1:] or not set(item[1:]).issubset(short_flags):
                return None
            continue
        positionals.append(item)

    path_values = positionals if reference_mode else positionals[1:]
    return resolve_mutation_paths(path_values, cwd)


def mutation_path_operands(
    words: list[str],
    cwd: Path,
    *,
    lookup_modified: bool = False,
    read_namespaces: tuple[Path, ...] = (),
    push_hosts: Sequence[str] = DEFAULT_PUSH_HOSTS,
    nested_depth: int = 0,
) -> list[Path] | None:
    """Resolve filesystem operands mutated by a simple command.

    ``push_hosts`` are the hosts a push, or a URL written for one, may name
    (the settings' ``worktree.pushHosts``); ``nested_depth`` is how many
    lines deep the command sits (a runner's program is read as a line of
    its own)."""

    name = os.path.basename(words[0])
    _program, *args = words
    if name in {*GENERIC_SCOPED_COMMANDS, *READ_ONLY_COMMANDS} and words[0] != name:
        # A path-qualified executable can be a repository-controlled shim, so
        # its behavior cannot inherit the reviewed command's basename contract.
        return None
    if is_non_shell_interpreter(name) and not (
        not lookup_modified and bun_run_is_package_script(words, cwd)
    ):
        # Script files and interpreter options execute code whose mutation
        # targets cannot be proven from command operands. Keep the contract
        # fail-closed for both inline programs and file-backed programs. Bun's
        # reviewed package-script form instead uses the generic runner contract;
        # a consumer's trusted commands are matched before this parser runs,
        # by `trusted_request`.
        return None
    if has_inline_interpreter_program(name, args):
        return None
    if name == "printf" and not printf_is_read_only(args):
        # `printf -v PATH ...` steers every later lookup.
        return None
    if name in READ_ONLY_COMMANDS:
        # Shell redirections are parsed separately. These commands do not
        # mutate their path-like operands, so external inputs remain readable.
        return []
    if name in NAVIGATION_COMMANDS:
        # Navigation semantics are handled by mutation_directories before this
        # operand-only fallback is reached.
        return []
    if name == "git":
        command_index, git_cwd = git_command(words, cwd)
        # git_command gives both or neither, and its index is never past the
        # words: past the last one, there is no verb.
        if git_cwd is None or command_index not in range(len(words)):
            return None
        verb, *verb_args = words[command_index:]
        if verb not in GIT_KNOWN_VERBS:
            return None
        if git_runs_program(verb, verb_args):
            return None
        if verb == "worktree":
            return git_worktree_mutation_paths(words, command_index, git_cwd)
        if verb == "checkout-index":
            return git_checkout_index_paths(verb_args, git_cwd)
        if verb in {"push", "send-pack"}:
            return git_push_destinations(verb, verb_args, git_cwd, push_hosts)
        if verb in {"remote", "config", "fetch", "pull"}:
            written = git_remote_url_writes(verb, verb_args)
            if written is None:
                return None
            urls, repositories, renamed = written
            if urls or repositories or renamed:
                state = checkout_state(git_cwd)
                config = (
                    git_push_config(git_cwd)
                    if repositories or renamed
                    else GitPushConfig({}, [], [])
                )
                if state is None or config is None:
                    return None
                if renamed and git_legacy_remotes(state[2]):
                    return None
                for name in renamed:
                    # The renamed remote's URLs, as a push to it reads them.
                    urls = urls + [
                        each
                        for url in config.remotes.get(name, [])
                        for each in git_rewritten_urls(url, config.rewrites)
                    ]
                remotes = config.remotes if verb in {"fetch", "pull"} else None
                for url in urls:
                    if not git_destination_is_placed(url, state[0], state[2], hosts=push_hosts):
                        return None
                for name in repositories:
                    # A branch's `remote` set to a name passes: that remote's
                    # URLs are read when the branch is pushed.
                    if (remotes is not None or not git_remote_nick(name)) and not (
                        git_destination_is_placed(
                            name, state[0], state[2], remotes, hosts=push_hosts
                        )
                    ):
                        return None
        if verb in GIT_UNPLACED_RUNNERS or (verb == "submodule" and "foreach" in verb_args):
            return None
        if verb in {
            "fast-export", "pack-objects", "read-tree", "interpret-trailers",
            "commit-graph", "multi-pack-index",
        }:
            top_relative = git_top_relative_outputs(verb, verb_args)
            state = checkout_state(git_cwd) if top_relative else None
            if top_relative is None or (top_relative and state is None):
                return None
            others = git_output_options(words, command_index)
            if others is None:
                return None
            written = resolve_mutation_paths(others, git_cwd)
            above = resolve_mutation_paths(top_relative, state[0]) if state else []
            if written is None or above is None:
                return None
            return written + above
        if verb in READ_GIT:
            outputs = git_inspection_outputs(words, command_index)
            return (
                resolve_mutation_paths(outputs, git_cwd)
                if outputs is not None else None
            )
        outputs = git_output_options(words, command_index)
        destinations = git_destination_operands(words, command_index)
        if outputs is None or destinations is None:
            return None
        return resolve_mutation_paths(outputs + destinations, git_cwd)
    reader = {
        "sed": sed_mutation_paths,
        "adb": adb_mutation_paths,
        "find": find_mutation_paths,
        "kill": kill_mutation_paths,
        "truncate": truncate_mutation_paths,
        "tee": tee_mutation_paths,
        "dd": dd_mutation_paths,
    }.get(name)
    if reader is not None:
        return reader(args, cwd)
    if name in {"chmod", "chown", "chgrp"}:
        return metadata_mutation_paths(name, args, cwd)
    if name in {"cp", "install", "ln"}:
        if name == "install" and not install_long_options_are_unambiguous(args):
            return None
        value_options = {
            "cp": {"-S", "--suffix"},
            "install": {
                "-g",
                "-m",
                "-o",
                "-S",
                "--group",
                "--mode",
                "--owner",
                "--strip-program",
                "--suffix",
            },
            "ln": {"-S", "--suffix"},
        }[name]
        parsed = command_positionals(
            args,
            value_options=value_options,
            target_options={"-t", "--target-directory"},
        )
        if parsed is None:
            return None
        positionals, target_directory = parsed
        directory_mode = name == "install" and install_uses_directory_mode(args)
        if target_directory is not None:
            destinations = [target_directory]
        elif directory_mode:
            destinations = positionals
        elif len(positionals) >= 2:
            destinations = positionals[-1:]
        else:
            destinations = []
        written = resolve_mutation_paths(destinations, cwd)
        modes = link_modes(name, args)
        if written is None or not modes:
            return written
        linked = link_sources(positionals, target_directory, cwd, modes)
        return None if linked is None else written + linked
    if name in GIT_RUNNERS and any(os.path.basename(word) == "git" for word in args):
        # `GIT_DIR=<outside> pnpm exec git init`, `npx git rebase -x <cmd>`:
        # what the runner hands git is read here only as an unknown
        # runner's path-like words, so none of git's own readers apply.
        return None
    if name in GIT_RUNNERS and runner_runs_shell_program(name, args):
        return None
    if name in GIT_RUNNERS and runner_runs_inline_program(name, args):
        return None
    if name in GIT_RUNNERS:
        program = runner_program_targets(
            name, args, cwd, read_namespaces=read_namespaces, push_hosts=push_hosts,
            nested_depth=nested_depth,
        )
        if program is None:
            return None
        operands = generic_mutation_paths(name, args, cwd, read_namespaces=read_namespaces, shell_cwd=cwd)
        return None if operands is None else operands + program
    if name in ALL_OPERAND_MUTATORS:
        value_options = {
            "mkdir": {"-m", "--mode"},
            "mkfifo": {"-m", "--mode"},
            "mv": {"-S", "--suffix"},
            "touch": {
                "-d",
                "-r",
                "-t",
                "--date",
                "--reference",
                "--time",
            },
        }.get(name, set())
        target_options = (
            {"-t", "--target-directory"}
            if name == "mv"
            else set()
        )
        parsed = command_positionals(
            args,
            value_options=value_options,
            target_options=target_options,
        )
        if parsed is None:
            return None
        positionals, target_directory = parsed
        path_values = positionals + (
            [target_directory] if target_directory is not None else []
        )
        return resolve_mutation_paths(path_values, cwd)
    return generic_mutation_paths(name, args, cwd, read_namespaces=read_namespaces, shell_cwd=cwd)


def mutation_directories(
    command: str,
    cwd: Path,
    *,
    nested_depth: int = 0,
    read_namespaces: tuple[Path, ...] = (),
    relinked: list[Path] | None = None,
    collected: list[tuple[tuple[str, ...], Path, tuple[str, ...], bool]] | None = None,
    alone: bool = True,
    push_order: dict[str, bool] | None = None,
    push_hosts: Sequence[str] = DEFAULT_PUSH_HOSTS,
) -> list[Path] | None:
    """Resolve the directory in which each mutating segment would run.

    ``push_hosts`` reaches `mutation_path_operands`, nested programs too.

    ``relinked`` holds the entries earlier segments may have made into links
    (`relinked_locations`), shared with a nested shell's program: a later
    write at or through one is unprovable.

    ``push_order``, shared the same way, holds whether a segment so far
    wrote something other than git's own objects and refs (`wrote`), ran a
    push (`pushed`), and whether the line has a `&` or `|` anywhere
    (`unordered`). A push is placed from the config as it is before the line
    runs, so `git remote set-url o <dir> && git push o`, or a `cp` over a
    nested repository's config, would push where the check never looked.
    Such a push after a write is unproven, and on a line where `&` or `|`
    runs commands side by side (`git push o & git remote set-url o <dir>`),
    so is a push beside any write. The verbs of GIT_CONFIG_FREE_VERBS do not
    count as writes.

    ``collected``, when given, receives each mutating segment as (its words
    after wrappers, the folder it runs in, the words before it, whether it is
    the only command on its line and on every line holding it), for the
    owned-clone check (`clone_writers`). ``alone`` says the line holding this
    one is a single command.
    """

    if nested_depth > 8:
        return None
    if relinked is None:
        relinked = []
    if push_order is None:
        push_order = {"wrote": False, "pushed": False, "unordered": False}
    tokens, segments = tokenize_command(command), split_commands(command)
    # Both are None for a line that cannot be read.
    if None in (tokens, segments):
        return None
    if any(is_shell_operator(token) and token in {"&", "|", "|&"} for token in tokens):
        push_order["unordered"] = True
    # The simple directory model below follows successful sequential `cd`
    # operations. Directory changes in failure branches or subshells require a
    # control-flow graph, so actual navigation commands in those forms fail
    # closed. Ordinary arguments named cd or -C remain valid.
    complex_control = any(
        is_shell_operator(token) and token in {"||", "(", ")"}
        for token in tokens
    )
    if curl_environment_is_moved(command) or curl_config_is_unproven(segments):
        # A config, a format or a variable decides what curl writes, out of
        # the command line's sight.
        return None
    if claude_environment_is_moved(command):
        # A program BUN_OPTIONS or NODE_OPTIONS loads runs inside claude.
        return None
    alone = alone and not segments[1:]
    # A loop body runs once per iteration while this model applies each `cd`
    # once, so `for n in a b; do cd ..; done` would be read one level short:
    # loops navigate under the same fail-closed rule.
    complex_control = complex_control or any(
        isinstance(first, ShellWord)
        and first.quote_start is None
        and first in {"for", "while", "until"}
        for first, *_rest in segments
    )
    current = cwd.resolve()
    mutations: list[Path] = []
    persistent_lookup_modified = False
    sets_variable = False
    bindings: dict[str, tuple[str, ...]] = {}
    for raw_words in segments:
        parsed = effective_segment(raw_words)
        if parsed is None:
            return None
        words, wrapped, lookup_modified = parsed
        prefix = raw_words[: len(raw_words) - len(words)]
        read_only = not words or segment_is_read_only_bound(words, bindings)
        update_bindings(without_control_words(raw_words) or [], bindings)
        if not words:
            persistent_lookup_modified = (
                persistent_lookup_modified or lookup_modified
            )
            state = adb_state_paths(prefix, current)
            if state is None:
                return None
            mutations.extend(state)
            continue
        lookup_modified = lookup_modified or persistent_lookup_modified
        name = os.path.basename(words[0])
        if words[0] != name:
            # The basename may match a parser below while the actual executable
            # is a repository-controlled shim with unrelated behavior.
            return None
        if lookup_modified:
            # A PATH-affecting wrapper or prior assignment-only segment can
            # resolve any reviewed basename to repository-controlled code.
            # Fail closed before applying command-specific semantics.
            return None
        if name in {"pushd", "popd"}:
            return None
        if relinked and (name == "cd" or not read_only) and goes_through(words, current, relinked):
            return None
        if name in {"for", "read"} and read_only:
            # The variable it sets may be exported in the Bash tool's shell,
            # which this hook's environment does not show, and so reach every
            # later child: reads still pass, any later write fails closed.
            sets_variable = True
        elif sets_variable and not read_only:
            return None
        if (
            not wrapped
            and name != "git"
            and not read_only
            and contains_nested_git_c(words)
        ):
            return None
        # Only `cd` moves `current`, and it fails closed here, so a `git -C`
        # under these forms resolves against the same directory as the plain
        # command and is judged like it: `git -C <own worktree>
        # commit --amend || true` passes, `-C <main checkout>` is still refused
        # as a mutation outside the worktree. No accepted wrapper changes
        # directory (`env -C` and `env -S` already fail closed).
        if complex_control and name == "cd":
            return None
        if wrapped and name == "cd":
            return None
        if name == "cd":
            if len(words) == 2 and words[1] != "--":
                raw_value = words[1]
            elif len(words) == 3 and words[1] == "--":
                raw_value = words[2]
            else:
                return None
            resolved = resolve_shell_path(raw_value, current)
            if resolved is None:
                return None
            current = resolved
            continue
        if name in SHELL_INTERPRETERS and read_only:
            # A shell under `-n`, or asked only for its version, runs no
            # command and so contributes no mutation. This has to be tested
            # BEFORE the nested-program branch below, which fails closed on any
            # shell that is not running a `-c` program. Without it a read-only
            # shell segment poisons every command it appears in: `rm -f x &&
            # bash -n y` was refused outright, even though each half is allowed
            # on its own, because `shell_is_read_only` needs EVERY segment to
            # be read-only and the whole command therefore arrives here.
            continue
        if name in {*GENERIC_SCOPED_COMMANDS, *SHELL_INTERPRETERS}:
            # A shell hands the variable on to the runner it starts.
            if not runner_prefix_is_inert(prefix):
                return None
            if name not in UNREAD_ASSIGNMENTS:
                assigned = assigned_paths(prefix, current, read_namespaces)
                if assigned is None:
                    return None
                mutations.extend(assigned)
        if name in SHELL_INTERPRETERS:
            program = nested_shell_program(words[1:])
            if program is None or has_dynamic_markers(program):
                return None
            nested = mutation_directories(
                program,
                current,
                nested_depth=nested_depth + 1,
                read_namespaces=read_namespaces,
                relinked=relinked,
                collected=collected,
                alone=alone,
                push_order=push_order,
                push_hosts=push_hosts,
            )
            if nested is None:
                return None
            mutations.extend(nested)
            continue
        target = current
        verb = ""
        if name == "git":
            # Given a folder, git_command returns both or neither.
            _index, git_target = git_command(words, current)
            if _index is None:
                return None
            target = git_target
            verb = words[_index] if _index in range(len(words)) else ""
            if verb in {"push", "send-pack"}:
                if push_order["wrote"]:
                    return None
                push_order["pushed"] = True
            # The options before the verb; `words[0]` is `git`, which matches
            # none of the forms below.
            if not read_only and any(
                option in {"-c", "--config-env", "--git-dir", "--work-tree"}
                or option.startswith(
                    ("--config-env=", "--git-dir=", "--work-tree=")
                )
                for option in words[:_index]
            ):
                return None
            # Above the read-only gate: `GIT_EXTERNAL_DIFF=<cmd> git diff`
            # runs the command, and `GIT_TRACE=<file> git status` writes.
            if not git_prefix_is_inert(prefix):
                return None
            # `--exec-path=<dir>` runs git's own helpers from <dir>: git 2.54
            # runs `<dir>/git` for the `gc --auto` after a commit. Bare
            # `--exec-path` only prints the folder.
            if any(word.startswith("--exec-path=") for word in words[:_index]):
                return None
            programs = (
                git_runner_programs(words, _index)
                if _index in range(len(words))
                else []
            )
            if programs is None:
                return None
            if programs:
                # git runs these from the top of the work tree, after
                # `git -C sub` too (git 2.54), once per commit.
                state = checkout_state(git_target)
                if state is None:
                    return None
                for program in programs:
                    if has_dynamic_markers(program):
                        return None
                    nested = mutation_directories(
                        program,
                        state[0],
                        nested_depth=nested_depth + 1,
                        read_namespaces=read_namespaces,
                        relinked=relinked,
                        collected=collected,
                        alone=False,
                        push_order=push_order,
                        push_hosts=push_hosts,
                    )
                    if nested is None:
                        return None
                    mutations.extend(nested)
        # A read-only adb stays read-only only bare: an assignment can move
        # the server it may start (ANDROID_USER_HOME, TMPDIR) into a checkout,
        # so the command needs an owned worktree and the moved state directory
        # is confined like any other destination.
        is_adb = name == "adb"
        if not read_only or (wrapped and is_adb):
            if has_dynamic_markers(words[0]) or (
                name in OPTION_BLIND_MUTATORS
                and not expansions_are_inert(name, words)
            ):
                # An expansion that may become an option makes the operands
                # unknown: `git log $X` with X=--output=<elsewhere> writes
                # there. `words[0]` is `name` itself, past the first test: no
                # expansion, and not `--`.
                return None
            if is_adb:
                state = adb_state_paths(prefix, current)
                if state is None:
                    return None
                mutations.extend(state)
            mutations.append(target)
            if collected is not None:
                collected.append((tuple(words), current, tuple(prefix), alone))
            operand_targets = mutation_path_operands(
                words, current,
                lookup_modified=lookup_modified,
                read_namespaces=read_namespaces,
                push_hosts=push_hosts,
                nested_depth=nested_depth,
            )
            if operand_targets is None:
                return None
            mutations.extend(operand_targets)
            made = relinked_locations(words, current)
            if made is None:
                return None
            relinked.extend(made)
            if verb not in GIT_CONFIG_FREE_VERBS:
                if push_order["pushed"] and push_order["unordered"]:
                    return None
                push_order["wrote"] = True
    return mutations


def tool_command(values: dict[str, object]) -> str:
    for key in ("command", "cmd", "input", "patch"):
        value = values.get(key)
        if isinstance(value, str):
            return value
    return ""


def read_input() -> dict[str, object]:
    try:
        value = json.load(sys.stdin)
    # ValueError covers undecodable bytes as well as bad JSON, and deep nesting
    # raises RecursionError: either escaping here exited 1, which hosts read as
    # "run the tool anyway".
    except (ValueError, TypeError, RecursionError, OSError):
        deny("invalid hook payload; refusing to run without isolation context")
    if not isinstance(value, dict):
        deny("invalid hook payload; expected a JSON object")
    for key, kind in (("cwd", str), ("tool_name", str), ("tool_input", dict)):
        field = value.get(key)
        if field is not None and not isinstance(field, kind):
            deny(f"invalid hook payload; {key} is not a {kind.__name__}")
    return value
