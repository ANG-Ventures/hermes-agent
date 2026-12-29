"""The attachments a ``hermes send`` message asks for: each one is delivered, or the command fails.

``BasePlatformAdapter.extract_media`` takes only absolute, ``~/`` and drive-letter paths and leaves every other tag in
the text, because a model's relative path has no known base. A command has one, its working directory.
"""

import os
import re

from gateway.platforms.base import (
    _MEDIA_CJK_TERMINATORS, _MEDIA_EXT_ALTERNATION, _code_spans, _mask_media_scan_text, _normalize_media_tag_path,
)

# Upper case only, as documented: "media: see a.png" is prose.
_TAG_RE = re.compile(r"""(?<![\w/])MEDIA:(?P<gap>[^\S\n]*)(?P<quote>[`"']?)"""
                     r"""(?P<token>(?!MEDIA:)[^\s`"'<{$*](?:(?!MEDIA:)[^\s`"'])*)(?=(?P<rest>[^\n]*))""")
_ABSOLUTE_RE = re.compile(r"~?/|[A-Za-z]:[/\\]")
_DOT_PATH_RE = re.compile(r"\.\.?[/\\]")
_URL_RE = re.compile(r"\w+://")
_KNOWN_FILE_RE = re.compile(rf"(?:(?!MEDIA:)[^`\"])+?\.(?:{_MEDIA_EXT_ALTERNATION})(?!\w)", re.IGNORECASE)
_KNOWN_EXT_RE = re.compile(rf"\.(?:{_MEDIA_EXT_ALTERNATION})(?!\w)", re.IGNORECASE)
_WORD_END_RE = re.compile(rf"\S(?=[\s{_MEDIA_CJK_TERMINATORS}]|$)")
_MAX_PATH_CHARS = 4096
_ANY_EXT_RE = re.compile(r"\w\.[A-Za-z]\w{0,9}$")

# How the bundled senders word an attachment they did not deliver beside text that they did.
_UNDELIVERED_WARNINGS = (
    "Failed to send media", "Failed to send Telegram photo", "Media file not found", "Some media files were skipped",
    "Signal rate-limited", "Discord did not confirm all attachments", "MEDIA attachments were omitted")


def _existing_name(match: re.Match, base_dir: str) -> str:
    """The longest text from the tag's path on that names a file on disk, "" when none does. Unquoted, the name may
    have spaces and a caption may follow it, so every place it can end is tried. A name is tried as written before
    its closing punctuation is dropped: the delivery check drops it too, so ``plan [final]`` is refused, not lost."""
    line = (match["token"] + match["rest"])[:_MAX_PATH_CHARS]
    ends = [len(line.partition(match["quote"])[0])] if match["quote"] else sorted(
        {end.end() for pattern in (_KNOWN_EXT_RE, _WORD_END_RE) for end in pattern.finditer(line)}, reverse=True)
    names = (name for end in ends for name in (line[:end], _normalize_media_tag_path(line[:end])))
    return next((name for name in names if name and os.path.isfile(os.path.join(base_dir, name))), "")


def _names_file(match: re.Match, base_dir: str) -> bool:
    """True when the tag names a file, False for text such as ``/mnt/MEDIA:92% full``."""
    token, line = match["token"], match["token"] + match["rest"]
    name = _normalize_media_tag_path(line.partition(match["quote"])[0] if match["quote"] else token)
    absolute, has_ext = _ABSOLUTE_RE.match(token) is not None, _ANY_EXT_RE.search(name) is not None
    if _DOT_PATH_RE.match(token) or _KNOWN_FILE_RE.fullmatch(name):
        return True
    url = _URL_RE.match(token)
    if match["gap"]:  # "MEDIA: /mnt/media 92%" and "MEDIA: https://example.com is down" are labels
        asks = absolute and has_ext or url is not None and not match["rest"].strip(" \t`\"'")
    else:
        asks = absolute or has_ext or match["quote"] or url or _KNOWN_FILE_RE.match(line)
    return bool(asks or _existing_name(match, base_dir))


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


def bind_relative_media_tags(message: str, base_dir: str) -> str:
    """``message`` with every relative ``MEDIA:`` path made absolute under ``base_dir``, and in quotes when the file
    exists: ``extract_media`` would otherwise guess again where an unquoted name with spaces ends."""
    for match in reversed(_requested(message, base_dir)):
        if not _ABSOLUTE_RE.match(match["token"]) and not _URL_RE.match(match["token"]):
            start = match.start("token")
            name = "" if match["quote"] else _existing_name(match, base_dir)
            path = os.path.join(base_dir, name)
            quote = next((mark for mark in "\"'`" if name and mark not in path), "")
            message = message[:start] + quote + path + quote + message[start + len(name):]
    return message


def bind_to_cwd(message: str, *, required: bool) -> str:
    """The message of a command that must deliver its attachments (``required``), bound to its working directory."""
    return bind_relative_media_tags(message, os.getcwd()) if required and "MEDIA:" in message else message


def unsent_media_tags(cleaned: str) -> list[str]:
    """The tags ``extract_media`` left in ``cleaned`` that ask for a file: they would go out as text."""
    if "MEDIA:" not in cleaned:
        return []
    return [_normalize_media_tag_path(match["token"]) for match in _requested(cleaned, os.getcwd())]


def refusal(platform_name: str, media_files: list, dropped: list[dict], cleaned: str, *,
            required: bool) -> str | None:
    """Why a message whose attachments are ``required`` cannot go out with all of them; None when it can."""
    if not required:
        return None
    from gateway.outbound.send import _standalone_send_policy
    problems = [f"{item['path']} ({item['reason']})" for item in dropped]
    problems += [f"{tag} (not a file that can be attached)" for tag in unsent_media_tags(cleaned)]
    policy = _standalone_send_policy(platform_name)
    if media_files and policy is not None and policy.text_direct and not policy.media:
        problems += [f"{os.path.basename(path)} ({platform_name} sends are text only)" for path, _ in media_files]
    if not problems:
        return None
    return (f"Nothing was sent: cannot attach {'; '.join(problems)}. "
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
