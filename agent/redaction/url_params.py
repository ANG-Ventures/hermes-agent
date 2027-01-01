"""Masks credential-named query parameters of non-public URLs in tool output (t_47734a2a).

``CLANKER_WARM_WS_URL=ws://host/warm?token=…`` carries a live token under a variable name with no
secret word in it, so no name-based filter sees it. Terminal output, execute_code output and file
content run this pass (the last through ``redact_sensitive_text(file_read=True)``). It masks every scheme but
http(s), and http(s) when the host is not a public name. Sign-in links and pre-signed downloads on public hosts
stay: agents read them in tool output and then open them (#34029). ``redact_sensitive_text`` without
``file_read`` does not run this pass at all, so replies and browser results keep every link.
"""

import ipaddress
import re
from collections.abc import Iterator

from agent.redact_db_url import _is_template_value

# From ``://`` (``:\/\/`` in PHP's JSON) to the end of the URL; a NUL separates /proc/<pid>/environ entries. A
# separator (``\n`` is JSON's newline) ends it only before the next ``scheme://``: each URL of a list is judged
# alone, and a separator inside a credential leaves no tail of it behind.
_URL_REST_RE = re.compile(
    r":(?:\\?/){2}[^\s\"<>\x00,;|'`\[\]\\]*+"
    r"(?:(?!(?:[,;|'`\[\]]|\\[nrt])[\w+.-]++:(?:\\?/){2})[,;|'`\[\]\\][^\s\"<>\x00,;|'`\[\]\\]*+)*+")
_NAME = r"(?:[?&;]|\\u0026)(?:token|key|secret|password|auth|api[_-]?key|access[_-]?token|signature)="
# ``\u0026`` is ``&`` in Go's JSON. A backslash ends the value (an escaped quote follows) unless it escapes a
# slash; an apostrophe ends it unless a token character follows, as in agent.redact._STRICT_URL_PARAM_RE.
_SECRET_PARAM_RE = re.compile(_NAME + r"((?:[^&#\\']|\\/|'(?=[A-Za-z0-9_~+%-]))*+)", re.IGNORECASE)
_CUT_PARAM_RE = re.compile(_NAME + r"([^&#]*+)", re.IGNORECASE)  # what follows the cut is unknown, so to its end
_TRAILING_PUNCTUATION = ")]}`,.:;"  # Markdown and prose around the URL
_MIN_VALUE_CHARS = 8  # ``token=true`` is a flag
# ``$hub_token``, ``%(token)s``, ``$(cmd)`` in source; the last alternative is an earlier pass's mask.
_REFERENCE_RE = re.compile(r"\$[a-z]+(?:_[a-z]+)*|%\(.*|\$\(.*|«redacted.*")
_AUTHORITY_RE = re.compile(r":(?:\\?/){2}(?=([^\s\"<>\x00/?#\\]*+))")  # the next URL may start inside
_NON_PUBLIC_SUFFIXES = (".ace", ".local", ".lan", ".internal", ".ts.net", ".localhost")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale; ``is_private`` leaves it out


def _is_non_public_host(authority: str) -> bool:
    host = authority.rpartition("@")[2]
    host = host[1:].partition("]")[0] if host.startswith("[") else host.partition(":")[0]
    host = host.rstrip(".").lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(_NON_PUBLIC_SUFFIXES)
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip in _CGNAT


def _secret_query(text: str, start: int, end: int) -> int:
    """Where the query whose credentials are masked begins in the URL ``text[start:end]``, or -1. A URL can carry
    another (a redirect target); a parameter after a non-public one may belong to it."""
    if text.find("?", start, end) < 0:
        return -1
    for m in _AUTHORITY_RE.finditer(text, start, end):
        before = text[max(0, m.start() - 10):m.start()].lower()
        public_scheme = before.endswith(("http", "https")) and not before.endswith(("+http", "+https"))
        if not public_scheme or _is_non_public_host(m.group(1)):
            return text.find("?", m.start(), end)
    return -1


def _secret_spans(text: str) -> Iterator[tuple[int, int]]:
    """Each credential-named query value of a non-public URL in ``text``, as ``(start, end)``."""
    for url in _URL_REST_RE.finditer(text):
        if (query := _secret_query(text, url.start(), url.end())) < 0:
            continue
        for m in _SECRET_PARAM_RE.finditer(text, query, url.end()):
            value = m.group(1).rstrip(_TRAILING_PUNCTUATION)
            if not (len(m.group(1)) < _MIN_VALUE_CHARS or _is_template_value(m.group(1)) or _REFERENCE_RE.fullmatch(value)):
                yield m.start(1), m.start(1) + len(value)


def _masked(text: str, mask: str, cut: int = 0) -> str:
    """``text[cut:]`` with each credential replaced by ``mask``; one that ``cut`` lands inside is dropped."""
    parts, at = [], cut
    for start, end in _secret_spans(text):
        if end > cut:
            parts += (text[at:start], mask) if start >= cut else ()
            at = end
    return "".join(parts) + text[at:]


def mask_url_param_secrets(text: str, mask: str) -> str:
    """Replace each credential-named query value of a non-public URL with ``mask``; the rest stays."""
    return _masked(text, mask) if "://" in text or ":\\/" in text else text


_URL_END_RE = re.compile(r"[\s\"<>\x00]")


def _cut_url_start(text: str, cut: int) -> int:
    """Where the unbroken run of text that ``cut`` lands in begins, or -1 when no URL can start before the cut."""
    from agent.redact import _redact_enabled  # agent.redact imports this module
    start = max(text.rfind(end, 0, cut) for end in " \n\r\t\"<>\0") + 1
    return start if _redact_enabled() and text.find(":", start, cut) >= 0 else -1


def url_masked_tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``text``, for a caller that redacts after the cut. A cut inside a URL
    drops the scheme or the parameter name the pass needs, so that one URL is masked before it is cut."""
    cut = len(text) - limit
    if cut <= 0:
        return text
    if (start := _cut_url_start(text, cut)) < 0:
        return text[cut:]
    end = _URL_END_RE.search(text, cut)
    stop = end.start() if end else len(text)
    return _masked(text[start:stop], "***", cut - start) + text[stop:]


def url_masked_head(text: str, limit: int) -> str:
    """The first ``limit`` characters of ``text``, for a caller that redacts after the cut. The start of a
    credential can be too short for the pass to mask, so one that the cut lands inside is dropped."""
    head = text[:limit]
    if len(text) < limit or (start := _cut_url_start(head, len(head))) < 0:
        return head
    for url in _URL_REST_RE.finditer(head, start):
        if url.end() == len(head) and (query := _secret_query(head, url.start(), url.end())) >= 0:
            for m in _CUT_PARAM_RE.finditer(head, query):
                if m.end() == len(head):
                    return head[:m.start(1)]
    return head
