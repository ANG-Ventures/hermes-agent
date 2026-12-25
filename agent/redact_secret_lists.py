"""String items of a list under a credential key: ``{"api_key": ["…", ["…"]]}`` as JSON text, JSON inside a JSON
string (any depth) or Python repr (lists and tuples), inside any surrounding text.

A regex finds the ``"key": [`` opener, then one forward scan reads the list. The scan never goes back, so the cost
stays linear. It stops at the first thing that is not JSON or repr of plain values: what follows a cut-off list is
unrelated text.
"""

import re
from typing import Callable, Iterator, NamedTuple, Optional

# Which items of a list are masked depends on the key's NAME. The two sets are the line.
# Everyday words that also name ordinary data (``{"pass": ["test_a"]}``, ``{"secrets": ["prod-db"]}``): an item is
# masked only when it looks like a credential itself. A short password under the bare word ``pass`` stays readable.
# ``key`` and ``keys`` are not here: they name no credential, and their lists hold cache keys, hashes and ids.
EVERYDAY_LIST_KEYS = frozenset({
    "pass", "token", "tokens", "cookie", "cookies", "secrets", "credentials"})
# Names that can only hold a credential: every item is masked, like a single value. Compared without ``_``, ``-``, ``.``.
# The secret headers count too, and so does any other credential key with a strong word in it (``x_api_key``,
# ``DB_PASSWORD``, ``webhook_secrets``: ``_STRONG_KEY_KEYWORD_RE`` in agent/redact.py). A credential key on neither
# side (``github_token``, ``eos_token``) follows the everyday rule.
CREDENTIAL_LIST_KEYS = frozenset({
    "apikey", "secret", "clientsecret", "password", "passwd", "accesstoken", "refreshtoken", "authtoken",
    "accesstokens", "refreshtokens", "authtokens", "bearer", "privatekey", "keymaterial", "clientkeydata",
    "credential", "passkey", "mamid", "cfclearance"})

_OPENER_RE = re.compile(
    r"""(?<!\\)\\*+(?P<quote>["'])(?P<key>[A-Za-z0-9_.\-]{1,128}+)\\*+(?P=quote)\s*+:\s*+(?=[\[(])""")
# Between strings and brackets: whitespace (also an escaped newline of an indented document), separators, plain values.
_FILLER_RE = re.compile(
    r"(?:[\s,:]|\\++[nrt]|-?\d[\w.+\-]*+|(?:true|false|null|None|True|False|NaN|-?Infinity)\b)*+")
_STRING_OPEN_RE = re.compile(r"""[bB]?(\\*+)(["'])""")
# A whole backslash run with the quote after it, or the line end no string crosses.
_STRING_STOP_RE = {q: re.compile(rf"(?<!\\)(\\*+){q}|\n") for q in "\"'"}
_COLON_RE = re.compile(r"\s*+:")
_WORD_SEPARATOR_RE = re.compile(r"[\s_\-./:,()\[\]]+")
# A word, a camelCase name (either with a short number: ``py3``), a version or size (``v2``, ``70b``), a date.
_WORD_RE = re.compile(
    r"(?:[A-Z]{1,15}|[A-Z]?[a-z]{1,15}|[A-Z]?[a-z]{2,15}(?:[A-Z][a-z]{2,15}){1,5})\d{0,2}|[vV]?\d{1,3}[a-z]?|\d{1,8}")


def is_everyday_list_key(key: str) -> bool:
    return key.casefold() in EVERYDAY_LIST_KEYS


def is_credential_list_key(key: str) -> bool:
    return re.sub(r"[_.\-]", "", key.casefold()) in CREDENTIAL_LIST_KEYS


def is_plain_words(value: str) -> bool:
    """A test id, file name, model name or phrase: every part between separators is a word or a short number."""
    return all(_WORD_RE.fullmatch(part) for part in _WORD_SEPARATOR_RE.split(value) if part)


class ListItem(NamedTuple):
    key: str  # the key the outermost list sits under
    quote: str  # the quote around that key: ``"`` JSON, ``'`` Python repr
    opener: int  # where that key starts
    start: int  # the item's text, without its quotes
    end: int


class _Frame(NamedTuple):
    is_dict: bool
    key: Optional[str]  # None: items of this list are not credentials
    quote: str = ""
    opener: int = 0


def _string_end(text: str, start: int, depth: int, quote: str) -> "tuple[int, int] | None":
    """``(end of the text, end of the closing quote)`` of a string opened by ``depth`` backslashes and ``quote``.
    Each encoding level doubles the backslashes before a quote, so a run closes the string only when it is ``depth``
    plus whole escaped backslashes (``2 * depth + 2`` each)."""
    for m in _STRING_STOP_RE[quote].finditer(text, start):
        if m.group(1) is None:
            return None
        if len(m.group(1)) % (2 * depth + 2) == depth:
            return m.end() - 1 - depth, m.end()
    return None


def secret_list_items(text: str, is_secret_key: Callable[[str, str], bool]) -> Iterator[ListItem]:
    """Every non-empty string item of a list whose key passes ``is_secret_key(key, quote)``, nested lists included.
    An object inside the list goes by its own keys."""
    pos = 0
    while (m := _OPENER_RE.search(text, pos)) is not None:
        pos = m.end()
        if not is_secret_key(m.group("key"), m.group("quote")):
            continue
        frames = [_Frame(False, m.group("key"), m.group("quote"), m.start())]
        field = frames[0]  # the field a list opened inside the current object belongs to
        pos += 1
        while frames:
            pos = _FILLER_RE.match(text, pos).end()
            char = text[pos:pos + 1]
            if char and char in "[(":
                frames.append(field if frames[-1].is_dict else frames[-1])
                pos += 1
            elif char == "{":
                frames.append(_Frame(True, None))
                pos += 1
            elif char and char in "])}":
                frames.pop()
                pos += 1
            else:
                opened = _STRING_OPEN_RE.match(text, pos)
                closed = opened and _string_end(text, opened.end(), len(opened.group(1)), opened.group(2))
                if not closed:
                    break
                start, end = opened.end(), closed[0]
                if not frames[-1].is_dict:
                    if frames[-1].key is not None and end > start:
                        yield ListItem(frames[-1].key, frames[-1].quote, frames[-1].opener, start, end)
                elif _COLON_RE.match(text, closed[1]):
                    key = text[start:end]
                    field = _Frame(False, key if is_secret_key(key, opened.group(2)) else None, opened.group(2), pos)
                pos = closed[1]


def redact_secret_lists(text: str, is_secret_key: Callable[[str, str], bool],
                        redact_item: Callable[[str, str, str], str]) -> str:
    """``text`` with each item replaced by ``redact_item(key, quote, item)``."""
    parts, done = [], 0
    for item in secret_list_items(text, is_secret_key):
        parts += text[done:item.start], redact_item(item.key, item.quote, text[item.start:item.end])
        done = item.end
    return "".join(parts) + text[done:] if parts else text
