"""The admission media rules the store applies when it releases settled admissions: the native references a payload holds and the retained documents a hosted prompt names; and the archive (spillover and prune-original) references a transcript row points at, which a delete records as retirement candidates.

``hosted_document_references`` takes the profile's retained media root as ``media_root``. Standard library only.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Iterable


_API_IMAGE_NAME = re.compile(r'api_[0-9a-f]{32}\.(png|jpg|gif|webp)')
_SHA256_NAME = re.compile(r'[0-9a-f]{64}')


# A hosted room's non-image document is retained under ``native-inputs/<sha256>/<name>`` like any
# other input, but rides in the committed prompt as a path line (``session_hosted_attachments``),
# not as a structured reference. Same literal the hosted payload builders append.
HOSTED_DOCUMENT_LINE = '\n[Shared attachment] file: '
_HOSTED_DOCUMENT_RE = re.compile(re.escape(HOSTED_DOCUMENT_LINE) + r'([^\n]+)\n')


def hosted_document_references(request_id, payload, media_root):
    """Retained document references a hosted admission's prompt names (``[]`` for other rows).

    Only content-addressed names under this profile's retained root count, and never an API
    image name: those are held by ``api_turn_v1`` in every status, so a member's prompt text
    can name one without gaining deletion authority over it."""
    if not str(request_id).startswith('hosted:') or not isinstance(payload.get('text'), str):
        return []
    root = Path(media_root)
    references = []
    for value in _HOSTED_DOCUMENT_RE.findall(payload['text']):
        path = Path(value)
        if (path.is_absolute() and path.parent.parent == root and _SHA256_NAME.fullmatch(path.parent.name)
                and not _API_IMAGE_NAME.fullmatch(path.name)):
            references.append({'path': value, 'sha256': path.parent.name})
    return references


def admission_media_references(payload):
    """Native references eligible as deletion candidates after terminal settlement."""
    return list(payload.get('attachments_v1', {}).get('media', ())) + list(
        payload.get('native_text_v1', {}).get('media', ()))


# Every pointer form of a spill archive (host path, ``~``-relative, in-container mount) carries the
# ``spillover/<name>`` segment, with either separator (Windows paths are backslashed, JSON-escaped inside
# structured content); sandbox-fallback ``hermes-results/<name>`` pointers do not. Prune stubs always
# render ``cache/pruned/<name>`` (posix display path), so that segment is required.
SPILLOVER_SUBDIR = 'cache/spillover'
PRUNED_SUBDIR = 'cache/pruned'  # originals of tool results the proactive prune shortened
_ARCHIVE_NAME_RES = {
    SPILLOVER_SUBDIR: re.compile(r"spillover(?:/|\\+)([A-Za-z0-9_.-]+)"),
    PRUNED_SUBDIR: re.compile(r"cache/pruned/([A-Za-z0-9_.-]+)"),
}
# The substrings every row holding an archive pointer contains: the store's prefilter.
ARCHIVE_POINTER_MARKERS = ('spillover', 'cache/pruned/')


def archive_refs_in_text(*texts) -> set:
    """``"<subdir>/<name>"`` keys (``cache/spillover/x.txt``, ``cache/pruned/y.json``) of every archive
    the transcript text points at (empty set on none)."""
    refs: set = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        for subdir, pattern in _ARCHIVE_NAME_RES.items():
            refs.update(f"{subdir}/{name}" for name in pattern.findall(text))
    return refs


def retirement_candidates_in_text(*texts) -> set:
    """The retirement-candidate values of the archives *texts* point at: a spillover archive by its
    basename (the form every store recorded before prune originals), a prune original by its
    ``cache/pruned/<name>`` reference."""
    spill = SPILLOVER_SUBDIR + "/"
    return {ref.removeprefix(spill) for ref in archive_refs_in_text(*texts)}


#: Stands in a copied message for the path of a file that went with the chat the message was copied from.
FILE_GONE = '[file deleted with the original chat]'
_KEPT_FILE_RE = re.compile(  # not the tail of another folder's name (``backup-native-inputs``)
    r"(?<![\w.+@-])(?:spillover(?:/|\\+)(?P<spilled>[A-Za-z0-9_.-]+)|cache/pruned/(?P<pruned>[A-Za-z0-9_.-]+)"
    r"|native-inputs(?:/|\\+)(?P<digest>[0-9a-f]{64})(?:/|\\+)(?P<input>[^\s/\\\"'\]|,]+))")
# Where something says how far a name with spaces goes: a note of ours (``[The user sent ... saved at: <path>. Its``;
# a full stop in the name does not end it, the note's next words do), or quotes, where a colon starts what is said of the file.
_NOTE_BEFORE_PATH = re.compile(
    r"\[(?:Shared attachment\] file|(?:The user|User|Replied-to|Image|Audio|Video|image|audio|video|document|voice message|"
    r"If you need|Examine it)\b[^\n\[\]]*\b(?:at|file|audio|image|video|image_url)): $")
_NAME_IN_NOTE = re.compile(r"[^\n/\\\]]+?(?=\]| ~\]| \| |\. (?:Its|Do not) | instead of asking |\.?(?:\n|$))")
_NAME_IN_QUOTES = re.compile(r"[^\n/\\\"'`:]+(?=\\*[\"'`])")
_KEPT_FILE_MARKERS = (*ARCHIVE_POINTER_MARKERS, 'native-inputs')
_NOT_IN_A_PATH = frozenset(' \t\r\n"\'`<>()[]|')


def without_gone_files(content: Any, exists: Callable[[str], bool], inputs: Callable[[str], Iterable[str]]) -> Any:
    """*content* of a message with ``FILE_GONE`` for each path of an archive or a retained input that *exists* denies. It is
    asked with the path below the profile home, ``cache/spillover/x.txt``; *inputs* gives the names kept of the input with a
    digest: chats can hold the same bytes under names of their own. Of a list of parts only the texts change: an image
    part holds the bytes or an address of its own."""
    if isinstance(content, list):
        return [without_gone_files(part, exists, inputs) if isinstance(part, dict) else part for part in content]
    if isinstance(content, dict):
        return {**content, 'text': without_gone_files(content['text'], exists, inputs)} if isinstance(content.get('text'), str) else content
    if not isinstance(content, str) or not any(marker in content for marker in _KEPT_FILE_MARKERS):
        return content
    kept, at, before = [], 0, 0  # *before*: the end of the path before this one
    for match in _KEPT_FILE_RE.finditer(content):
        start, floor, end = match.start(), before, match.end()
        while start > floor and content[start - 1] not in _NOT_IN_A_PATH:
            start -= 1
        if match['digest']:  # a name can have spaces, and a full stop after it
            whole = (_NAME_IN_NOTE if _NOTE_BEFORE_PATH.search(content[max(0, start - 600):start]) else
                     _NAME_IN_QUOTES if content[start - 1:start] in ('"', "'", '`') else None)
            whole = whole and whole.match(content, match.start('input'))
            length = len(whole[0]) if whole else 0
            named = content[match.start('input'):]
            there = any(len(name) >= length and re.match(re.escape(name) + r'(?![\w-]|\.\w)', named)
                        for name in inputs(match['digest']))
            end = max(end, match.start('input') + length)
        else:  # a full stop may end the sentence, not the name
            path = f"{SPILLOVER_SUBDIR}/{match['spilled']}" if match['spilled'] else f"{PRUNED_SUBDIR}/{match['pruned']}"
            there = exists(path) or exists(path.rstrip('.'))
        before = end
        if there:
            continue
        if re.match(r'https?://', content[start:]):  # a web page's path that looks like one of ours
            continue
        if start == floor and content[start] in ',;':
            start += 1
        kept += [content[at:start], FILE_GONE]
        at = end
    return ''.join(kept) + content[at:]


def spillover_names_in_text(*texts) -> set:
    """Spillover archive basenames referenced by transcript message text (empty set on none)."""
    prefix = SPILLOVER_SUBDIR + "/"
    return {ref[len(prefix):] for ref in archive_refs_in_text(*texts) if ref.startswith(prefix)}
