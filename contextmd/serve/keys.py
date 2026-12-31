"""Exact keys from structured tool input: command words, paths and error signatures.
Command keys keep unquoted words and quoted words whose dequoted value has no
whitespace, drop quoted prose and literal heredoc bodies, and scan executed
substitutions and dequoted shell ``-c`` scripts (toolboxmd/chromeria#232).
Shell names followed by ``-c`` options count anywhere, including a printed invocation
(``echo bash -c '...'``); Chromeria's ``Matcher.ts`` follows this rule and paths see raw words (#234).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

SHELL_TOOLS = {
    "Bash",
    "bash",
    "exec",
    "shell",
    "exec_command",
    "local_shell",
    "unified_exec",
    "run_terminal_command",
    "run_command",
}
PATH_FIELDS = ("file_path", "notebook_path", "path", "filePath", "target_file", "Path")
PATCH_FIELDS = ("patchText", "command", "patch", "input")
PATCH_TOOLS = {"apply_patch", "applypatch", "patch", "patch_file", "patchfile"}
WRITE_TOOLS = {
    "edit",
    "write",
    "multiedit",
    "multi_edit",
    "notebookedit",
    "notebook_edit",
    "edit_file",
    "editfile",
    "write_file",
    "writefile",
    "write_to_file",
    "create_file",
    "createfile",
    "delete_file",
    "deletefile",
    "patch",
    "patch_file",
    "patchfile",
    "apply_patch",
    "applypatch",
    "search_replace",
    "replace_file_content",
    "multi_replace_file_content",
    "replace_in_file",
    "str_replace_editor",
    "str_replace_based_edit_tool",
    "update_file",
    "insert_text",
}
SHELL_WRITE_COMMANDS = {
    "tee",
    "mv",
    "cp",
    "rm",
    "rmdir",
    "touch",
    "install",
    "chmod",
    "chown",
    "chgrp",
    "truncate",
    "ln",
    "mkdir",
    "mktemp",
    "dd",
    "rsync",
    "patch",
    "ed",
    "ex",
    "sponge",
}
SHELL_KEYWORDS = {"then", "do", "else", "elif", "!", "{"}
SHELL_WRAPPERS: dict[str, set[str]] = {
    "env": {"-u", "-C", "-S"},
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t"},
    "command": set(),
    "exec": {"-a"},
    "nohup": set(),
    "time": set(),
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "xargs": {"-I", "-L", "-n", "-P", "-d", "-E", "-s"},
}
DEST_ONLY_VALUE_FLAGS: dict[str, set[str]] = {
    "cp": {"-S", "--suffix"},
    "install": {
        "-g",
        "--group",
        "-m",
        "--mode",
        "-o",
        "--owner",
        "-S",
        "--suffix",
        "-Z",
        "--context",
    },
    "ln": {"-S", "--suffix"},
    "rsync": {
        "-e",
        "--rsh",
        "--exclude",
        "--include",
        "--exclude-from",
        "--include-from",
        "--files-from",
        "--filter",
        "-f",
        "--compare-dest",
        "--copy-dest",
        "--link-dest",
        "--backup-dir",
        "--suffix",
        "--bwlimit",
        "--chmod",
        "--chown",
        "--log-file",
        "--temp-dir",
        "-T",
    },
}
GIT_VALUE_FLAGS = {"-C", "-c", "--git-dir", "--work-tree"}
GIT_WRITE_SUBCOMMANDS = {"apply", "mv", "rm", "restore"}
PYTHON_WRITE_PATTERN = re.compile(
    r"\.write_(?:text|bytes)\b"
    r"|\.write(?:lines)?\s*\("
    r"|\bopen\s*\([^)]*,\s*(?:mode\s*=\s*)?['\"][rbtU]*[wa+x][rbtUwa+x]*['\"]"
    r"|\.open\s*\(\s*(?:mode\s*=\s*)?['\"][rbtU]*[wa+x][rbtUwa+x]*['\"]"
    r"|\b(?:os\.(?:unlink|remove|rename|replace|chmod|mkdir|makedirs|rmdir)"
    r"|shutil\.(?:copy|copy2|copyfile|copytree|move|rmtree))"
    r"|\.(?:unlink|rename|replace|touch)\s*\("
)
NODE_WRITE_PATTERN = re.compile(
    r"\b(?:writeFile|writeFileSync|appendFile|appendFileSync|createWriteStream|rmSync|unlinkSync|renameSync|copyFileSync|truncateSync|chmodSync|mkdirSync|writeSync)\b"
    r"|\bfs\.promises\.(?:writeFile|appendFile|rm|unlink|rename|copyFile|truncate|chmod|mkdir)\b"
    r"|\bBun\.write\b"
    r"|\bDeno\.write(?:Text|File)"
)
RUBY_WRITE_PATTERN = re.compile(
    r"\bFile\.(?:write|open|delete|unlink|rename|truncate|chmod)\b"
    r"|\bFileUtils\.(?:rm|mv|cp|touch|mkdir)"
)
PERL_WRITE_PATTERN = re.compile(
    r"\bopen\s*\([^)]*,\s*['\"]\+?>>?['\"]"
    r"|\b(?:unlink|rename|chmod|truncate)\b"
)
APPLY_PATCH_TARGET = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", re.MULTILINE)
# Chromeria's Matcher.ts uses the same ASCII whitespace set.
WHITESPACE = " \t\n\r\v\f"
HAS_WHITESPACE = re.compile("[" + WHITESPACE + "]")
WHITESPACE_RUN = re.compile("[" + WHITESPACE + "]+")
WORD_BREAK = re.compile("[" + WHITESPACE + r""";&|()<>`$"'\\{}]+""")


class Unsupported(ValueError):
    """Tool input whose shape the exact-key lane cannot read."""


@dataclass
class Keys:
    words: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    write_paths: list[str] = field(default_factory=list)
    is_write: bool = False
    error: str | None = None

    def has_command(self, key: list[str]) -> bool:
        """``key`` appears as consecutive words; its first word may be an executable path."""
        n = len(key)
        for i, w in enumerate(self.words):
            if (w == key[0] or os.path.basename(w) == key[0]) and self.words[i + 1:i + n] == key[1:]:
                return True
        return False


def normalize_error(text: str) -> str:
    """Error signature: lowercase, digits collapsed, whitespace collapsed."""
    text = re.sub(r"\d+", "#", text.lower())
    return WHITESPACE_RUN.sub(" ", text).strip(WHITESPACE)


def words(command: str) -> list[str]:
    return [w for w in WORD_BREAK.split(command) if w]


# Literal markers use the same ASCII shell boundaries in both languages, including Unicode.
HEREDOC_START = re.compile(
    r"""<<(-?)[""" + WHITESPACE[:2] + r"""]*(['"]?)([^""" + WHITESPACE +
    r""";&|()<>'"\\]+)\2(?=$|[""" + WHITESPACE + r""";&|()<>])"""
)
SHELL_BREAK = re.compile("[" + WHITESPACE + ";&|()<>]")
REDIRECTION = re.compile(r"(?:[0-9]+)?(<<<|[<>][&<>|]?)")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
ANSI_ESCAPES = {
    "a": "\x07", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\",
    "'": "'", '"': '"', "?": "?",
}
ANSI_NUMBER = re.compile(r"\\(?:([0-7]{1,3})|x([A-Fa-f0-9]{1,2})|u([A-Fa-f0-9]{1,4})|U([A-Fa-f0-9]{1,8}))")


def _quoted_end(text: str, start: int) -> int:
    """A quote inside an expansion belongs to that expansion, not the enclosing string."""
    quote, i = text[start], start + 1
    ansi = quote == "'" and start > 0 and text[start - 1] == "$"
    while i < len(text):
        if text[i] == quote:
            return i
        if (quote == '"' or ansi) and text[i] == "\\":
            i += 2
            continue
        expansion = _expansion_at(text, i) if quote == '"' else None
        i = expansion[1] if expansion else i + 1
    return i


def _expansion_end(text: str, start: int, close: str) -> int:
    """Find a balanced expansion boundary, ignoring delimiters in quotes or nested expansions."""
    i, depth = start, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if depth == 0 and text.startswith(close, i):
            return i
        # Legacy backtick boundaries are found before the body is parsed as shell code.
        if close == "`":
            i += 1
            continue
        if ch in "'\"":
            i = _quoted_end(text, i) + 1
            continue
        expansion = _expansion_at(text, i)
        if expansion:
            i = expansion[1]
            continue
        if ch == ("{" if close == "}" else "("):
            depth += 1
        elif depth > 0 and ch == close[0]:
            depth -= 1
        i += 1
    return len(text)


def _expansion_at(text: str, start: int) -> tuple[str, int, bool] | None:
    backtick = text.startswith("`", start)
    arithmetic = text.startswith("$((", start)
    parameter = text.startswith("${", start)
    if not backtick and not parameter and not text.startswith("$(", start):
        return None
    width = 1 if backtick else 3 if arithmetic else 2
    close = "`" if backtick else "}" if parameter else "))" if arithmetic else ")"
    stop = _expansion_end(text, start + width, close)
    body = text[start + width:stop]
    # Backticks remove one escape layer before the shell reads their command body.
    if backtick:
        body = re.sub(r"\\([$`\\])", r"\1", body)
    return body, min(stop + len(close), len(text)), not arithmetic and not parameter


def _substitutions(text: str) -> str:
    """Keep executable substitutions in expanded data; skip escape pairs to preserve parity."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        expansion = _expansion_at(text, i)
        if not expansion:
            i += 1
            continue
        body, i, command = expansion
        out.append(visible_command(body) if command else _substitutions(body))
    return " ; ".join(out)


def _shell_word(text: str, start: int) -> tuple[str, str, bool, str, list[str], int]:
    """One shell word: dequote its value, retaining unquoted fragments and substitutions."""
    i, quote, value, plain, runs, raw_runs = start, "", "", "", [], []
    quoted = False
    ansi_start = 0
    while i < len(text):
        ch = text[i]
        if not quote and SHELL_BREAK.fullmatch(ch):
            break
        if ch == quote or (quote == "$'" and ch == "'"):
            if quote == "$'":
                # Bash cannot keep a NUL in a word; only this ANSI-C segment ends there.
                nul = value.find("\0", ansi_start)
                if nul >= 0:
                    value = value[:nul]
            quote = ""
            i += 1
            continue
        if not quote and text.startswith("$'", i):
            quote = "$'"
            quoted = True
            ansi_start = len(value)
            i += 2
            continue
        if not quote and ch in "'\"":
            quote = ch
            quoted = True
            i += 1
            continue
        if ch == "\\" and quote != "'":
            next_char = text[i + 1:i + 2]
            if quote == "$'":
                numeric = ANSI_NUMBER.match(text, i)
                if numeric:
                    digits = next(group for group in numeric.groups() if group is not None)
                    code = int(digits, 8 if numeric.group(1) is not None else 16)
                    value += chr(code) if code <= 0x10ffff else numeric.group(0)
                    i = numeric.end()
                else:
                    value += ANSI_ESCAPES.get(next_char, ch + next_char)
                    i += 2
                continue
            if not quote or next_char in "$`\"\\\n":
                if next_char != "\n":
                    value += next_char
            else:
                value += ch + next_char
            if not quote and next_char != "\n":
                plain += next_char
            i += 2
            continue
        expansion = _expansion_at(text, i) if quote not in ("'", "$'") else None
        if expansion:
            body, end, command = expansion
            raw = text[i:end]
            value += raw
            if not quote and not command:
                plain += raw
            runs.append(visible_command(body) if command else _substitutions(body))
            if command:
                raw_runs.append(body)
            else:
                raw_runs.extend(_raw_substitutions(body))
            i = end
            continue
        value += ch
        if not quote:
            plain += ch
        i += 1
    return value, plain, quoted, " ; ".join(runs), raw_runs, i


def _raw_substitutions(text: str) -> list[str]:
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        expansion = _expansion_at(text, i)
        if not expansion:
            i += 1
            continue
        body, i, command = expansion
        if command:
            out.append(body)
        else:
            out.extend(_raw_substitutions(body))
    return out


def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _push_unique(target: list[str], items: list[str]) -> None:
    for item in items:
        if item != "" and item not in target:
            target.append(item)


def _redirect_path(target: str) -> list[str]:
    shaped = shell_paths([target])
    if shaped:
        return shaped
    if target != "" and "://" not in target and not target.startswith("-") and not target.startswith("$"):
        return [target]
    return []


def _destination_operands(args: list[str], value_flags: set[str]) -> list[str]:
    operands: list[str] = []
    target_dir: str | None = None
    after_double_dash = False
    i = 0
    while i < len(args):
        arg = args[i]
        if not after_double_dash and arg == "--":
            after_double_dash = True
            i += 1
            continue
        if not after_double_dash and arg.startswith("-"):
            if arg in ("-t", "--target-directory"):
                if i + 1 < len(args):
                    target_dir = args[i + 1]
                    i += 2
                else:
                    i += 1
                continue
            if arg.startswith("--target-directory="):
                target_dir = arg[len("--target-directory="):]
                i += 1
                continue
            if arg in value_flags and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        operands.append(arg)
        i += 1
    if target_dir is not None:
        return [target_dir]
    if len(operands) >= 2:
        return [operands[-1]]
    return operands


def _has_in_place_flag(args: list[str], script_flags: set[str]) -> bool:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return False
        if arg in script_flags:
            i += 2
            continue
        if arg == "--in-place" or arg.startswith("--in-place=") or re.match(r"^-[A-Za-z0-9]*i", arg):
            return True
        i += 1
    return False


def _segment_write_info(tokens: list[str], heredoc_bodies: list[str]) -> tuple[bool, list[str]]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in SHELL_KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        name = _basename(tok)
        value_flags = SHELL_WRAPPERS.get(name)
        if value_flags is not None:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                flag = tokens[i]
                i += 1
                if flag == "--":
                    break
                if flag in value_flags and i < len(tokens):
                    i += 1
            if name == "timeout" and i < len(tokens):
                i += 1
            continue
        if name == "uv" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            i += 2
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 1
            continue
        break
    if i >= len(tokens):
        return False, []
    cmd = _basename(tokens[i])
    args = tokens[i + 1:]
    if cmd == "dd":
        outputs: list[str] = []
        for arg in args:
            if arg.startswith("of="):
                _push_unique(outputs, _redirect_path(arg[3:]))
        return (True, outputs) if outputs else (False, [])
    dest_flags = DEST_ONLY_VALUE_FLAGS.get(cmd)
    if dest_flags is not None:
        return True, shell_paths(_destination_operands(args, dest_flags))
    if cmd in SHELL_WRITE_COMMANDS:
        return True, shell_paths(args)
    if cmd == "sed" and _has_in_place_flag(args, {"-e", "-f"}):
        return True, shell_paths(args)
    if cmd in ("perl", "ruby"):
        if _has_in_place_flag(args, {"-e", "-E"}):
            return True, shell_paths(args)
        segment_text = "\n".join([*args, *heredoc_bodies])
        pattern = RUBY_WRITE_PATTERN if cmd == "ruby" else PERL_WRITE_PATTERN
        if pattern.search(segment_text):
            return True, shell_paths(words(segment_text))
    if cmd == "git":
        j = 0
        while j < len(args) and args[j].startswith("-"):
            flag = args[j]
            j += 1
            if flag in GIT_VALUE_FLAGS and j < len(args):
                j += 1
        sub = args[j] if j < len(args) else None
        if sub is not None and sub in GIT_WRITE_SUBCOMMANDS:
            return True, shell_paths(args[j + 1:])
        if sub == "checkout":
            try:
                dash_dash = args.index("--", j + 1)
            except ValueError:
                dash_dash = -1
            if dash_dash >= 0:
                return True, shell_paths(args[dash_dash + 1:])
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", cmd):
        segment_text = "\n".join([*args, *heredoc_bodies])
        if PYTHON_WRITE_PATTERN.search(segment_text):
            return True, shell_paths(words(segment_text))
    if cmd in ("node", "bun", "deno"):
        segment_text = "\n".join([*args, *heredoc_bodies])
        if NODE_WRITE_PATTERN.search(segment_text):
            return True, shell_paths(words(segment_text))
    return False, []


def collect_shell_writes(command: str) -> tuple[bool, list[str]]:
    """Collect shell write intent and exact written paths using the same lexer as ``visible_command``."""
    text = command
    i = 0
    shell = "none"
    pending_redir: str | None = None
    has_write = False
    write_paths: list[str] = []
    segment: list[str] = []
    heredocs: list[tuple[str, bool, bool]] = []

    def merge_nested(nested: tuple[bool, list[str]]) -> None:
        nonlocal has_write
        nested_write, nested_paths = nested
        if nested_write:
            has_write = True
        _push_unique(write_paths, nested_paths)

    def flush_redir(target: str | None) -> None:
        nonlocal pending_redir, has_write
        if pending_redir is None:
            return
        op, pending_redir = pending_redir, None
        if op == ">&" and target is not None and (target == "-" or re.fullmatch(r"\d+", target)):
            return
        if target == "/dev/null":
            return
        if target is not None and target != "":
            has_write = True
            _push_unique(write_paths, _redirect_path(target))

    def flush_segment(heredoc_bodies: list[str] | None = None) -> None:
        nonlocal has_write
        if not segment:
            return
        is_write, paths = _segment_write_info(segment, heredoc_bodies or [])
        segment.clear()
        if is_write:
            has_write = True
            _push_unique(write_paths, paths)

    while i < len(text):
        ch = text[i]
        redirection = REDIRECTION.match(text, i)
        operator = redirection.end() - len(redirection.group(1)) if redirection else i
        opening = HEREDOC_START.match(text, operator) if redirection and redirection.group(1) == "<<" else None
        if opening:
            heredocs.append((opening.group(3), opening.group(2) == "", opening.group(1) == "-"))
            i = opening.end()
            continue
        if ch == "\n" and heredocs:
            flush_redir(None)
            shell = "none"
            j = i + 1
            bodies: list[str] = []
            for word, expands, strip_tabs in heredocs:
                tabs = r"\t*" if strip_tabs else ""
                end = re.compile(rf"(^|\n){tabs}{re.escape(word)}(?=\n|$)").search(text[j:])
                body_end = j + end.start() if end else len(text)
                body = text[j:body_end]
                bodies.append(body)
                if expands:
                    for sub in _raw_substitutions(body):
                        merge_nested(collect_shell_writes(sub))
                j = j + end.end() if end else len(text)
            heredocs = []
            flush_segment(bodies)
            i = j
            continue
        if HAS_WHITESPACE.fullmatch(ch):
            if ch == "\n":
                flush_redir(None)
                flush_segment()
                shell = "none"
            i += 1
            continue
        if ch == "&" and text[i + 1:i + 2] == ">":
            i += 1
            continue
        if ch in ";&|()":
            flush_redir(None)
            flush_segment()
            shell = "none"
            i += 1
            continue
        if redirection:
            flush_redir(None)
            op = redirection.group(1)
            if op in (">", ">>", ">|", "<>", ">&"):
                pending_redir = op
            i = redirection.end()
            continue
        value, _plain, quoted, _runs, raw_runs, end = _shell_word(text, i)
        for sub in raw_runs:
            merge_nested(collect_shell_writes(sub))
        if pending_redir is not None:
            flush_redir(value)
            i = end
            continue
        if shell == "script":
            shell = "none"
            merge_nested(collect_shell_writes(value))
            i = end
            continue
        if (not quoted or not HAS_WHITESPACE.search(value)) and _basename(value) in SHELLS:
            shell = "options"
        elif shell == "options" and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", value):
            shell = "script"
        segment.append(value)
        i = end
    flush_redir(None)
    flush_segment()
    return has_write, write_paths


def has_shell_write_intent(command: str) -> bool:
    """Return whether ``command`` has shell write intent."""
    return collect_shell_writes(command)[0]


def _apply_patch_paths(tool_input: dict) -> list[str]:
    patch = next(
        (tool_input.get(f) for f in PATCH_FIELDS if isinstance(tool_input.get(f), str) and tool_input.get(f)),
        None,
    )
    if patch is None:
        return []
    out: list[str] = []
    for m in APPLY_PATCH_TARGET.finditer(patch):
        file_path = m.group(1).strip()
        if file_path and file_path not in out:
            out.append(file_path)
    return out


def visible_command(command: str) -> str:
    """Keep single quoted tokens anywhere; only quoted text with whitespace is a mention.
    Shell names count anywhere; only the first script word after their ``-c`` options is scanned."""
    text, out, i, heredocs = command, "", 0, []
    shell = "none"
    while i < len(text):
        ch = text[i]
        redirection = REDIRECTION.match(text, i)
        operator = redirection.end() - len(redirection.group(1)) if redirection else i
        opening = HEREDOC_START.match(text, operator) if redirection and redirection.group(1) == "<<" else None
        if opening:
            heredocs.append((opening.group(3), opening.group(2) == "", opening.group(1) == "-"))
            out += " "
            i = opening.end()
            continue
        if ch == "\n" and heredocs:
            j, kept = i + 1, ""
            for word, expands, strip_tabs in heredocs:
                # Search the body itself, so ``^`` anchors at its start (an empty heredoc).
                tabs = r"\t*" if strip_tabs else ""
                end = re.compile(rf"(^|\n){tabs}{re.escape(word)}(?=\n|$)").search(text[j:])
                body_end = j + end.start() if end else len(text)
                if expands:
                    kept += f" {_substitutions(text[j:body_end])} "
                j = j + end.end() if end else len(text)
            heredocs = []
            out += kept + "\n"
            i = j
            continue
        if HAS_WHITESPACE.fullmatch(ch) or ch in ";&|()":
            if ch in "\n;&|()":
                shell = "none"
            out += ch
            i += 1
            continue
        if redirection:
            # A here-string consumes one word, without opening a body on following lines.
            out += redirection.group(0)
            i = redirection.end()
            continue
        value, plain, quoted, runs, _raw_runs, end = _shell_word(text, i)
        kept = ("" if HAS_WHITESPACE.search(value) else value) if quoted else plain
        if shell == "script":
            kept = visible_command(value)
            shell = "none"
        elif (not quoted or not HAS_WHITESPACE.search(value)) and value.rsplit("/", 1)[-1] in SHELLS:
            shell = "options"
        elif shell == "options" and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", value):
            shell = "script"
        out += f" {kept} {runs} "
        i = end
    return out


def shell_paths(ws: list[str]) -> list[str]:
    """Words of a shell command that name a file (as Chromeria's ``Matcher.ts``, #234): a
    ``/`` or leading ``~``, a ``file:`` URI without its query, ``VAR=path``, or a bare name
    with an extension. A word is a path by its shape; web URLs are not paths."""
    out: list[str] = []
    for word in ws:
        w = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*=", "", word)
        if w.startswith("file:"):
            w = re.sub(r"[?#].*$", "", re.sub(r"^file:(?://)?", "", w))
        elif "://" in w or w.startswith("-"):
            continue
        shaped = "/" in w or w.startswith("~") or re.fullmatch(r"[^/]+\.[A-Za-z0-9]{1,10}", w) is not None
        if shaped and w and w not in out:
            out.append(w)
    return out


def repo_relative(path: str, cwd: str | None) -> str:
    """A path relative to the repository holding it, else the absolute path."""
    if cwd and not os.path.isabs(path):
        path = os.path.join(cwd, path)
    path = os.path.normpath(path)
    d = os.path.dirname(path)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return os.path.relpath(path, d)
        parent = os.path.dirname(d)
        if parent == d:
            return path
        d = parent


def extract(tool: str, tool_input, cwd: str | None, error: str | None = None) -> Keys:
    """Keys for one tool call. Raises ``Unsupported`` for shapes it cannot read."""
    if not isinstance(tool_input, dict):
        raise Unsupported(f"{tool}: input is not an object")
    keys = Keys(error=normalize_error(error) if error else None)
    if tool in SHELL_TOOLS:
        command = tool_input.get("command")
        if command is None:
            command = tool_input.get("cmd")
        if command is None:
            command = tool_input.get("CommandLine")
        if not isinstance(command, str):
            raise Unsupported(f"{tool}: no command")
        is_write, raw_write_paths = collect_shell_writes(command)
        keys.words = words(visible_command(command))
        keys.paths = [repo_relative(os.path.expanduser(p), cwd) for p in shell_paths(words(command))]
        keys.write_paths = [repo_relative(os.path.expanduser(p), cwd) for p in raw_write_paths]
        keys.is_write = is_write
        return keys
    normalized_tool = tool.lower()
    field_paths = [
        value for name in PATH_FIELDS
        if isinstance((value := tool_input.get(name)), str) and value
    ]
    raw_paths = field_paths if field_paths else (
        _apply_patch_paths(tool_input) if normalized_tool in PATCH_TOOLS else []
    )
    keys.paths = [repo_relative(p, cwd) for p in raw_paths]
    keys.is_write = normalized_tool in WRITE_TOOLS
    keys.write_paths = list(keys.paths) if keys.is_write else []
    if not keys.paths and keys.error is None:
        raise Unsupported(f"{tool}: no command or path")
    return keys


def glob_regex(pattern: str) -> re.Pattern:
    """``**`` spans directories, ``*`` and ``?`` stay inside one path part."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")
