"""Private-key armor for agent.redact: whole blocks, and ``head``/``tail`` prints that keep one armor line."""

import re

_PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN[A-Z ]*PRIVATE KEY-----")
_PRIVATE_KEY_END_RE = re.compile(r"-----END[A-Z ]*PRIVATE KEY-----")
_PGP_PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN PGP PRIVATE KEY BLOCK-----")
_PGP_PRIVATE_KEY_END_RE = re.compile(r"-----END PGP PRIVATE KEY BLOCK-----")

# A BEGIN header with no END after it (tool output truncated mid-block) is still
# a key: redact the header and its key body, i.e. the contiguous lines after it
# that look like key material (optional header and blank lines, then base64
# lines; a cut last line may end at a JSON string's closing quote). It
# stops at the first other line, and a header with no such line after it
# (source, regex, docs, grep hits) is left alone. An escaped newline
# (backslash-n inside a JSON string, escaped once or more) counts as a line break. With an END line
# the behaviour is unchanged (t_7c575aa0).
_PEM_NL = r"(?:\r?\n|(?:\\++r)?\\++n)"
# A cut can fall inside a line break. An escaped or single quote closes a string only before punctuation or a line's end.
_PEM_LINE_END = (
    rf"[ \t]*+(?={_PEM_NL}|\"|(?:\r|\\++r)?\\*+\Z"
    rf"|\\*+[\"'`][ \t]*+(?:[,}}\])]|{_PEM_NL}|\\*+\Z))"
)
# A short line can be a word of the output after the key, so it counts only when its case is mixed inside
# (``Zm9vYm``; ``done``, ``0`` or ``note`` stays) and only at plain breaks. PGP's has its checksum line as proof.
_PEM_SHORT_NL = r"(?:\r?\n|(?:\\r)?\\n)"
_PEM_SHORT_LINE = (
    rf"{_PEM_SHORT_NL}[ \t]*+(?=[A-Za-z0-9+/]{{0,14}}[a-z0-9][A-Z])[A-Za-z0-9+/]{{1,15}}+={{0,2}}+"
    rf"[ \t]*+(?={_PEM_SHORT_NL}|\Z|\")"
)
# One body line. An all-hex line is a digest in docs.
_PEM_CUT_LINE = (
    rf"(?:{_PEM_NL}[ \t]*+(?![0-9A-Fa-f]++{_PEM_LINE_END})[A-Za-z0-9+/=]{{16,}}+{_PEM_LINE_END}"
    rf"|(?(pgp)(?!)|{_PEM_SHORT_LINE}))"
)
# A PGP header value may hold backslashes and quotes (``C:\new``, ``"old" key``). In escaped text a break has one run
# of backslashes (``esc``), a literal backslash twice that run, and a quote of the value at least that run. A quote
# with fewer closes the string, and the value with it; so does an apostrophe outside a word.
_PGP_HEADER = "(?:Version|Comment|Charset|MessageID|Hash):"
_PEM_HEADER_LINE = (
    rf"(?:{_PEM_NL}(?:Proc-Type|DEK-Info):[^\r\n\\\"]*+|(?(pgp)(?:\r?\n{_PGP_HEADER}[^\r\n]*+"
    rf"|(?:\\++r)?(?P<esc>\\++)n{_PGP_HEADER}"
    r"(?:[^\r\n\\\"'`]++|(?:(?P=esc){2})++|(?P=esc)\\*+[\"'`]|(?<=\w)'(?=\w)|\\++(?![rn\"'`]))*+)|(?!)))"
)
_PEM_CUT_BODY = (
    rf"(?:(?:{_PEM_HEADER_LINE}|(?:{_PEM_NL}[ \t]*+(?={_PEM_NL}|\Z))++)(?={_PEM_NL}|\Z)){{0,30}}+"  # capped: a BEGIN in every header value is quadratic
    rf"{_PEM_CUT_LINE}++(?:{_PEM_NL}[ \t]*+[A-Za-z0-9+/]{{0,15}}+={{1,2}}{_PEM_LINE_END})?"
    # PGP's checksum line proves that a short line right before it is the key's last one.
    rf"(?(pgp)(?:(?:{_PEM_NL}[ \t]*+[A-Za-z0-9+/]{{1,15}}+[ \t]*+)?{_PEM_NL}[ \t]*+=[A-Za-z0-9+/]{{4}}{_PEM_LINE_END})?)"
)
_PRIVATE_KEY_CUT_RE = re.compile(rf"-----BEGIN[A-Z ]*PRIVATE KEY(?P<pgp> BLOCK)?-----{_PEM_CUT_BODY}")

# A partial print keeps only one armor line: ``head`` of a key file has BEGIN + body, ``tail``
# has body + END. The full-block pattern needs both, so those body lines leaked verbatim.
_PRIVATE_KEY_ARMOR_RE = re.compile(r"-----(BEGIN|END)[A-Z ]*PRIVATE KEY( BLOCK)?-----")
# Real line breaks, or JSON-escaped once or more. The lookbehind keeps a long backslash run linear.
_LINE_BREAK_RE = re.compile(r"(\r?\n|(?<!\\)(?:\\++r)?\\++n)")
# A pure-hex line is a digest in docs, not key material: a base64 body line is never all hex.
_PEM_BODY_LINE_RE = re.compile(r"[ \t]*(?![0-9A-Fa-f]+[ \t]*$)[A-Za-z0-9+/=]{16,}[ \t]*")
_PEM_TRAILER_RE = re.compile(r"[ \t]*(?:[A-Za-z0-9+/]{1,15}={0,2}|==?)[ \t]*")  # ecdsa can end on a bare ``==``
_PGP_CHECKSUM_RE = re.compile(r"[ \t]*=[A-Za-z0-9+/]{4}[ \t]*")
_BASE64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="


def _is_body(line: str) -> bool:
    return bool(_PEM_BODY_LINE_RE.fullmatch(line.rstrip("\r")))


def _before_quoted_body(line: str, short: bool = False) -> str | None:
    """What stands before a body line that opens a string (``{"output": "MIIE...``), else None.

    ``short``: a checksum line follows, so a line of any length is the key's.
    """
    line = line.rstrip(" \t\r")
    stem = line.rstrip(_BASE64_CHARS)
    body = line[len(stem):]
    return stem if stem.endswith(('"', "'", "`")) and (_is_body(body) or short and _PEM_TRAILER_RE.fullmatch(body)) else None


def _sub_armor_blocks(begin: "re.Pattern[str]", end: "re.Pattern[str]", mask: str, text: str) -> str:
    """``re.sub`` of ``begin[\\s\\S]*?end`` in linear time: once a BEGIN has no END after it, no later one has."""
    parts, pos = [], 0
    while (head := begin.search(text, pos)) and (tail := end.search(text, head.end())):
        parts += text[pos:head.start()], mask
        pos = tail.end()
    return "".join(parts) + text[pos:]


def _redact_partial_private_keys(text: str) -> str:
    """Mask the base64 body run next to a lone BEGIN (forward) or END (backward) armor line.

    Walks lines instead of regex-backtracking over the run, so a megabyte base64 blob with a
    stray armor line elsewhere stays linear. A body slice with no armor at all is invisible to
    any shape rule; secret-source values cover that case through exact-line registration.
    """
    parts = _LINE_BREAK_RE.split(text)
    lines, breaks = parts[::2], [*parts[1::2], ""]
    drop: set[int] = set()
    for i, line in enumerate(lines):
        m = _PRIVATE_KEY_ARMOR_RE.search(line)
        if not m:
            continue
        step = 1 if m.group(1) == "BEGIN" else -1
        between = line[m.end():] if step > 0 else line[:m.start()]
        if any(quote in between for quote in "\"'`") and (m.group(2) or breaks[min(i, i + step)].startswith("\\")):
            continue  # the next line is in another string (``{"a": "...\\n", "b": "<armor>"}``), not in the armor's
        j = i + step
        checksum = m.group(2) and step < 0 <= j and _PGP_CHECKSUM_RE.fullmatch(lines[j].rstrip("\r"))
        if checksum:
            drop.add(j)
            j -= 1
        if step < 0 <= j and _PEM_TRAILER_RE.fullmatch(lines[j].rstrip("\r")) and (
                checksum or j > 0 and (_is_body(lines[j - 1]) or _before_quoted_body(lines[j - 1]) is not None)):
            drop.add(j)
            j -= 1  # a key's last body line can be short: ed25519 with a 30-35 char comment ends on ``QFBgc=``
        while 0 <= j < len(lines) and j not in drop and _is_body(lines[j]):
            drop.add(j)
            j += step
        # Forward, only a padded line: an unpadded short word after the run is output (``echo $?``, ``done``).
        if step > 0 and i + 1 < j < len(lines) and _PEM_TRAILER_RE.fullmatch(lines[j].rstrip("\r")) \
                and lines[j].rstrip().endswith("="):
            drop.add(j)
        opening = _before_quoted_body(lines[j], bool(checksum) and j == i - 2) if step < 0 <= j and j not in drop else None
        if opening is not None:
            lines[j] = opening
            breaks[j] = ""
        if j != i + step or opening is not None:
            # Text around the armor on its line stays: it can be the JSON the print is wrapped in.
            lines[i] = (line[:m.start()] if step > 0 else "") + "[REDACTED PRIVATE KEY]" + (line[m.end():] if step < 0 else "")
    if not drop and lines == parts[::2]:
        return text
    kept = [k for k in range(len(lines)) if k not in drop]
    if kept and kept[-1] != len(lines) - 1:
        breaks[kept[-1]] = ""
    return "".join(lines[k] + breaks[k] for k in kept)
