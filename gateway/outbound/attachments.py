"""The attachments a ``hermes send`` message asks for: each one is delivered, or the command fails.

``BasePlatformAdapter.extract_media`` takes only absolute, ``~/`` and drive-letter paths and leaves every other tag in
the text, because a model's relative path has no known base. A command has one, its working directory.
"""

import os
import re

from gateway.platforms.base import (
    _MEDIA_EXT_ALTERNATION, _code_spans, _extensionless_media_matches, _mask_media_scan_text, _media_tag_matches)
from gateway.platforms.media_tag_names import MEDIA_CJK_TERMINATORS, media_path_readings, normalize_media_tag_path

# A tag may be glued to the file name before it, as ``extract_media`` allows: "a.pdfMEDIA:b.pdf".
_AFTER_EXT = "|".join(rf"(?<=\.\w{{{length}}})" for length in range(1, 11))
# Upper case only, as documented: "media: see a.png" is prose.
_TAG_RE = re.compile(rf"""(?:(?<![\w/])|{_AFTER_EXT})"""
                     r"""MEDIA:(?P<gap>[^\S\n]*)(?P<quote>[`"']?)"""
                     r"""(?P<token>(?!MEDIA:)[^\s`"'<{$*](?:(?!MEDIA:)[^\s`"'])*)(?=(?P<rest>[^\n]*))""")
# A line that begins with the tag, or with a delivery directive and the tag, asks for a file whatever follows.
_LINE_TAG_RE = re.compile(r"^(?:[^\S\n]|\[\[(?:as_document|audio_as_voice)\]\])*(?P<tag>MEDIA:)[^\S\n]*(?P<path>(?:[^\n]*\S)?)", re.MULTILINE)
# What ends the path of a tag that begins a line, other than the end of the line: the next tag or a directive.
_LINE_PATH_END_RE = re.compile(r"MEDIA:|\[\[(?:as_document|audio_as_voice)\]\]")
_ABSOLUTE_RE = re.compile(r"~?/|[A-Za-z]:[/\\]")
_URL_RE = re.compile(r"\w+://")
_PATH_LIKE_RE = re.compile(rf"\.\.?\\|(?:(?!MEDIA:)[^`\"])*?(?:/|\.(?:{_MEDIA_EXT_ALTERNATION})(?:(?!\w)|(?=(?-i:MEDIA:))))", re.IGNORECASE)
_KNOWN_EXT_RE = re.compile(rf"\.(?:{_MEDIA_EXT_ALTERNATION})(?!\.?\w)", re.IGNORECASE)
_GLUED_NAME_RE = re.compile(r"(?:(?!MEDIA:).)*\.\w{1,10}(?=MEDIA:)")
_WORD_END_RE = re.compile(rf"\S(?=[\s{MEDIA_CJK_TERMINATORS}]|$)")
_MAX_PATH_CHARS = 4096
_ANY_EXT_RE = re.compile(r"\w\.[A-Za-z]\w{0,9}$")

# How the bundled senders word an attachment they did not deliver beside text that they did.
_UNDELIVERED_WARNINGS = (
    "Failed to send media", "Failed to send Telegram photo", "Media file not found", "Some media files were skipped",
    "Signal rate-limited", "Discord did not confirm all attachments", "MEDIA attachments were omitted")


class UnquotablePath(ValueError):
    """``extract_media`` does not read a tag's path back as written, because of the quotes or backticks in it."""


def _is_file(name: str, base_dir: str) -> bool:
    return os.path.isfile(os.path.join(base_dir, os.path.expanduser(name) if name.startswith("~/") else name))


def _quoted(path: str) -> str:
    quote = next((mark for mark in "\"'`" if mark not in path), "")
    return quote + path + quote


def _existing_name(match: re.Match, base_dir: str) -> str:
    """The longest text from the tag's path on that names a file on disk, "" when none does. Unquoted, the name may
    have spaces and a caption may follow it, so every place it can end is tried. A name is tried as written before
    its closing punctuation is dropped, as the delivery check does. A name glued to the next tag has no caption, so it is
    returned whole even when it is missing."""
    line = (match["token"] + match["rest"])[:_MAX_PATH_CHARS]
    glued = _GLUED_NAME_RE.match(line)
    ends = [len(line.partition(match["quote"])[0])] if match["quote"] else [glued.end()] if glued else sorted(
        {end.end() for pattern in (_KNOWN_EXT_RE, _WORD_END_RE) for end in pattern.finditer(line)}, reverse=True)
    names = (name for end in ends for name in media_path_readings(line[:end]))
    return next((name for name in names if _is_file(name, base_dir)), glued.group() if glued and not match["quote"] else "")


def _names_file(match: re.Match, base_dir: str) -> bool:
    """True when the tag names a file, False for text such as ``/mnt/MEDIA:92% full``."""
    token, line = match["token"], match["token"] + match["rest"]
    if _PATH_LIKE_RE.match(line):
        return True
    name = normalize_media_tag_path(line.partition(match["quote"])[0] if match["quote"] else token)
    asks = not match["gap"] and (match["quote"] or _ANY_EXT_RE.search(name))
    return bool(asks or _ABSOLUTE_RE.match(token) or _existing_name(match, base_dir))


def _requested(text: str, base_dir: str) -> list[re.Match]:
    """The tags in ``text`` that ask for a file. One in code, a quote or a JSON string is an example: the masks
    judge that on absolute paths, so they are asked about the text with every tag under ``base_dir``. They let a
    code span that is one deliverable tag through, a habit of models; a relative one there stays text."""
    code = _code_spans(text)
    tags = [match for match in _TAG_RE.finditer(text) if _names_file(match, base_dir) and (
        _ABSOLUTE_RE.match(match["token"]) or not any(start <= match.start() < end for start, end in code))]
    probe, last, starts = "", 0, []
    for match in tags:
        probe += text[last:match.start("token")]
        starts.append(len(probe))
        probe += "" if _ABSOLUTE_RE.match(match["token"]) else os.path.join(base_dir, "")
        last = match.start("token")
    masked = _mask_media_scan_text(probe + text[last:])
    return [match for match, start in zip(tags, starts) if masked[start] != " "]


def _read_at(message: str) -> dict[int, str]:
    """The path ``extract_media`` reads for each tag of ``message``, by the offset where the tag's path begins."""
    masked = _mask_media_scan_text(message)
    return {match.start("path"): os.path.expanduser(path)
            for matches in (_media_tag_matches, _extensionless_media_matches) for match, path, _ in matches(masked)
            if path and "\x00" not in path}


def _reads_back(path: str, read: str | None) -> bool:
    """True when ``read``, what ``extract_media`` took from the tag, is ``path`` as written. It resolves some paths, so a
    file is compared resolved; only a missing one may lose its closing punctuation, to be reported as not found."""
    if read is None or read == os.path.expanduser(path):
        return read is not None
    if _is_file(path, ""):
        return os.path.realpath(os.path.expanduser(path)) == os.path.realpath(read)
    return read == os.path.expanduser(normalize_media_tag_path(_quoted(path)))


def _bind_line_tags(message: str, base_dir: str) -> str:
    """``message`` with the path of every tag that begins a line in quotes, absolute under ``base_dir``. Unquoted, the
    path is the whole rest of the line: ``quarterly`` is not sent for a missing ``quarterly report.pdf``.
    ``extract_media`` takes any quoted path, so a missing one is reported. It also blanks code spans and guesses where
    a path without quotes ends, so a path it does not give back raises ``UnquotablePath``: it would send a shorter file."""
    code, paths = _code_spans(message), []
    for line in reversed(list(_LINE_TAG_RE.finditer(message))):
        if any(start <= line.start("tag") < end for start, end in code):
            continue
        raw = line["path"]
        quote = raw[0] if raw[:1] in ("`", '"', "'") else ""
        if not quote or _is_file(raw, base_dir):
            written = _LINE_PATH_END_RE.split(raw, maxsplit=1)[0].rstrip()
            shortest = len(written.rstrip(MEDIA_CJK_TERMINATORS))
            readings = (name for end in range(len(written), shortest - 1, -1) for name in media_path_readings(written[:end]))
            name = raw if raw and _is_file(raw, base_dir) else next((name for name in readings if _is_file(name, base_dir)), written)
            end = line.start("path") + len(name)
        else:
            tag, inside = _TAG_RE.match(message, line.start("tag")), raw[1:].partition(quote)[0]
            name = tag and _existing_name(tag, base_dir) or inside
            end = min(line.start("path") + len(inside) + 2, line.end())
        path = name if _ABSOLUTE_RE.match(name) or _URL_RE.match(name) else os.path.join(base_dir, name)
        message = message[:line.end("tag")] + _quoted(path) + message[end:]
        paths.append((path, len(message) - line.end("tag")))  # Counted from the end: a line above may still grow.
    read = _read_at(message) if paths else {}
    for path, from_end in paths:
        if not _reads_back(path, read.get(len(message) - from_end)):
            raise UnquotablePath(f"Nothing was sent: cannot attach {path} (the quotes or backticks on its line hide where "
                                 "it ends). Rename the file, or put a caption on another line.")
    return message


def bind_relative_media_tags(message: str, base_dir: str) -> str:
    """``message`` with every relative ``MEDIA:`` path made absolute under ``base_dir``, and in quotes when the file
    exists: ``extract_media`` would otherwise guess again where an unquoted name with spaces ends."""
    message = _bind_line_tags(message, base_dir)
    for match in reversed(_requested(message, base_dir)):
        start, absolute = match.start("token"), _ABSOLUTE_RE.match(match["token"])
        # An absolute path is left to ``extract_media``, which would take a shorter file for a name glued to a tag.
        glued = not match["quote"] and _GLUED_NAME_RE.match(message, start)
        if not _URL_RE.match(match["token"]) and (glued or not absolute):
            name = "" if match["quote"] else _existing_name(match, base_dir)
            path = name if absolute else os.path.join(base_dir, name)
            message = message[:start] + (_quoted(path) if name else path) + message[start + len(name):]
    return message


def bind_to_cwd(message: str, *, required: bool) -> str:
    """The message of a command that must deliver its attachments (``required``), bound to its working directory."""
    return bind_relative_media_tags(message, os.getcwd()) if required and "MEDIA:" in message else message


def unsent_media_tags(cleaned: str) -> list[str]:
    """The tags ``extract_media`` left in ``cleaned`` that ask for a file: they would go out as text."""
    if "MEDIA:" not in cleaned:
        return []
    # Where an unquoted name with spaces ends is not known: name the whole line, unless its first word is a file name.
    return [normalize_media_tag_path(
        (match["token"] + match["rest"]).partition(match["quote"])[0] if match["quote"]
        else match["token"] if _ANY_EXT_RE.search(normalize_media_tag_path(match["token"]))
        else match["token"] + match["rest"]) for match in _requested(cleaned, os.getcwd())]


def _quoted_form(path: str) -> str:
    """How to write the tag for ``path``, without the caption an unquoted path may have run into."""
    ends = [match.end() for match in _KNOWN_EXT_RE.finditer(path)]
    return f"MEDIA:{_quoted(path[:ends[-1]] if ends else path)}"


def refusal(platform_name: str, media_files: list, dropped: list[dict], cleaned: str, *,
            required: bool) -> str | None:
    """Why a message whose attachments are ``required`` cannot go out with all of them; None when it can."""
    if not required:
        return None
    from gateway.outbound.send import _standalone_send_policy
    problems = [f"{item['path']} ({item['reason']})" for item in dropped]
    unsent = unsent_media_tags(cleaned)
    problems += [f"{tag} (not a file that can be attached)" for tag in unsent]
    policy = _standalone_send_policy(platform_name)
    if media_files and policy is not None and policy.text_direct and not policy.media:
        problems += [f"{os.path.basename(path)} ({platform_name} sends are text only)" for path, _ in media_files]
    if not problems:
        return None
    missing = [item["path"] for item in dropped if item["reason"].startswith("not found")] + unsent
    example = next((f"To attach a file, put its exact path in quotes: {_quoted_form(path)}. " for path in missing
                    if not _URL_RE.match(path)), "")
    return (f"Nothing was sent: cannot attach {'; '.join(problems)}. {example}"
            "To send a MEDIA: tag as plain text, put it in backticks.")


def fail_if_incomplete(result: dict, media_files: list, dropped: list[dict]) -> None:
    """Turn a success that delivered the text but lost an attachment into a failure: a script reading ``success`` /
    exit 0 must not book a delivery that never happened (#115908). A sender may only warn about the attachment; one
    that may still arrive is no failure, because the caller would send it twice."""
    if dropped:
        lost = f"{len(dropped)} requested MEDIA attachment(s) dropped before delivery (see media_dropped)"
    elif media_files and any(str(warning).startswith(_UNDELIVERED_WARNINGS) and not str(warning).endswith("do not resend)")
                             for warning in result.get("warnings") or ()):
        lost = "an attachment was not delivered (see warnings)"
    else:
        return
    result.update(success=False, partial_success=True, error=f"Delivery incomplete: {lost}")
