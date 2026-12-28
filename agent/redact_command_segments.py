"""Quote-aware pipeline/sequence splitting for agent.redact's command classifiers (moved from agent.redact)."""

import re

# ``ssh [options] host [options] command``. Possessive runs keep it linear.
_SSH_WORD = r"""(?:'[^']*'|"[^"]*"|[^\s'"])++"""
_SSH_OPTIONS = rf"(?:\s++-(?:[46AaCfGgKkMNnqsTtVvXxYy]*+[BbcDEeFIiJLlmOoPpQRSWw]\s*+{_SSH_WORD}|[46AaCfGgKkMNnqsTtVvXxYy-]++(?=\s)))*+"
_SSH_RE = re.compile(rf"(?:\S*/)?ssh{_SSH_OPTIONS}\s++(?!-){_SSH_WORD}{_SSH_OPTIONS}\s++(.+)", re.DOTALL)


def _command_segments(command: str) -> list[str]:
    """Pipeline/sequence segments, split only on unquoted ``| ; &`` so an
    ``awk '{print $1; print $2}'`` program or ``grep 'foo|bar'`` pattern stays one
    segment. Backslash is not an escape (Windows ``C:\\Users\\...``)."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in command:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            continue
        if ch in "|;&":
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


def ssh_remote_command(segment: str) -> str:
    """The command an ``ssh`` segment runs on the remote host, without its local quoting; ``""`` when
    the segment's executable is not ``ssh`` or it names no command."""
    match = _SSH_RE.match(segment)
    if not match:
        return ""
    remote = match.group(1)
    quote = remote[0]
    if quote not in "'\"":
        return remote
    remote = remote[1:remote.rfind(quote)]
    return re.sub(r'\\(["$])', r"\1", remote) if quote == '"' else remote
