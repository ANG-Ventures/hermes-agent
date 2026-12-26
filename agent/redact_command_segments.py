"""Quote-aware command splitting and file-operand extraction for agent.redact's command classifiers."""

import posixpath
import re
from collections.abc import Iterator

# Commands that read file contents to stdout, plus the filter readers (``grep``/``awk``/``sed``)
# the model reaches for on config files.
_FILE_READ_COMMANDS = frozenset({
    "cat", "head", "tail", "type", "bat", "less", "more", "nl",
    "zcat", "tac", "view", "batcat", "grep", "awk", "sed", "get-content", "gc",
})
# PowerShell binds a parameter value with a colon: ``Get-Content -Path:~\_netrc`` (also via the
# ``cat``/``type``/``gc`` aliases). Not applied to the pattern-first filters, whose positional count matters.
_PS_COLON_PARAM_RE = re.compile(r"-[A-Za-z]+:(.+)")
# Filter readers take a PATTERN/program as their first positional; only the operands after
# it are files, so ``grep .bashrc app.py`` must not gate on the pattern.
_PATTERN_FIRST_COMMANDS = frozenset({"grep", "awk", "sed"})
# A path that ``cd`` does not prefix: absolute, home, variable or drive-letter.
_ROOTED_PATH_RE = re.compile(r"[/\\~$]|[A-Za-z]:")
_SSH_OPTIONS_WITH_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_MAX_SSH_HOPS = 3
# POSIX words. Not shlex: it is quadratic in the length of one quoted word, and a whole script can be one.
# An unbalanced quote (a heredoc body, an apostrophe in a comment) is an ordinary character.
_SHELL_WORD_RE = re.compile(r"""(?:[^\s'"\\]++|\\.|'[^']*+'|"(?:[^"\\]|\\.)*+"|['"\\])++""", re.DOTALL)
_SHELL_QUOTED_RE = re.compile(r"""'([^']*+)'|"((?:[^"\\]|\\.)*+)"|\\(.)""", re.DOTALL)
_DQUOTE_ESCAPE_RE = re.compile(r'\\([$`"\\])')


def _command_segments(command: str, *, posix: bool = False) -> list[str]:
    """Pipeline/sequence segments, split only on unquoted ``| ; &`` so an
    ``awk '{print $1; print $2}'`` program or ``grep 'foo|bar'`` pattern stays one
    segment. Backslash is not an escape (Windows ``C:\\Users\\...``) unless ``posix``, which
    also splits on unquoted newlines; the backslash is kept, except in a line continuation."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in command:
        if escaped or (posix and ch == "\\" and quote != "'"):
            if escaped and ch == "\n":  # line continuation
                buf[-1] = ch = " "
            escaped = not escaped
            buf.append(ch)
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            continue
        if ch in "|;&" or (posix and ch == "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            continue
        buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _unquote(m: re.Match) -> str:
    if m.group(1) is not None:
        return m.group(1)
    if m.group(2) is not None:
        return _DQUOTE_ESCAPE_RE.sub(r"\1", m.group(2))
    return m.group(3) or ""


def _ssh_remote_command(segment: str) -> str | None:
    """The command an ``ssh [options] host command`` segment runs remotely, with the local shell's
    quoting removed; None when the segment is not such a call."""
    words = iter(_SHELL_WORD_RE.findall(segment))
    if not any(word == "ssh" or word.endswith("/ssh") for word in words):  # leaves ``words`` after ssh
        return None
    host_seen = False
    for word in words:
        if word.startswith("-"):
            at = next((i for i, c in enumerate(word) if c in _SSH_OPTIONS_WITH_VALUE), 0)
            if at and at == len(word) - 1:
                next(words, None)  # ``-p 22``; ``-p22`` carries its value
        elif host_seen:
            return " ".join(_SHELL_QUOTED_RE.sub(_unquote, w) for w in (word, *words))
        else:
            host_seen = True
    return None


def read_file_operands(command: str, *, ssh_hops: int = _MAX_SSH_HOPS) -> Iterator[str]:
    """Every file operand of a known read command in ``command``, whatever its output is piped
    through. A relative operand is also given joined to the directory of an earlier ``cd`` (as written
    too: that directory may be an unresolvable ``$DIR``), and a command handed to ``ssh`` is read like a
    local one."""
    cwd = ""
    for seg in _command_segments(command, posix=True):
        # No ``continue``: in ``grep ssh ~/.zshrc ~/.bashrc`` the word is a pattern.
        if ssh_hops and "ssh" in seg and (remote := _ssh_remote_command(seg)):
            yield from read_file_operands(remote, ssh_hops=ssh_hops - 1)
        tokens = seg.split()  # not shlex: it mangles Windows paths (``C:\Users\...\.env``)
        reader = tokens[0].rsplit("/", 1)[-1].lower()
        if reader != "cd" and reader not in _FILE_READ_COMMANDS:
            continue
        positional = [
            arg if not arg.startswith("-") else m.group(1)
            for arg in tokens[1:]
            if not arg.startswith("-")
            or (reader not in _PATTERN_FIRST_COMMANDS and (m := _PS_COLON_PARAM_RE.fullmatch(arg)))
        ]
        if reader in _PATTERN_FIRST_COMMANDS:
            positional = positional[1:]
        paths = [arg.strip("\"'") for arg in positional]
        joined = [posixpath.normpath(f"{cwd}/{path}") for path in paths if cwd and not _ROOTED_PATH_RE.match(path)]
        if reader == "cd":
            cwd = (joined or paths or [""])[0]
        else:
            yield from (*paths, *joined)
