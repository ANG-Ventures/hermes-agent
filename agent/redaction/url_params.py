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

from agent.redact_db_url import _is_template_value

# From ``://`` (``:\/\/`` in PHP's JSON) to the end of the URL; a NUL separates /proc/<pid>/environ entries.
_URL_REST_RE = re.compile(r":(?:\\?/){2}[^\s\"<>\x00]*+")
# ``\u0026`` is ``&`` in Go's JSON. A backslash ends the value (an escaped quote follows) unless it escapes a
# slash; an apostrophe ends it unless a token character follows, as in agent.redact._STRICT_URL_PARAM_RE. A ``;``
# ends it only before a sibling ``name=``: a WebSocket query may hold one inside the credential.
_SECRET_PARAM_RE = re.compile(
    r"((?:[?&;]|\\u0026)(?:token|key|secret|password|auth|api[_-]?key|access[_-]?token|signature)=)"
    r"((?:[^&;#\\']|;(?![a-z_][\w.-]*=)|\\/|'(?=[A-Za-z0-9_~+%-]))*+)", re.IGNORECASE)
_TRAILING_PUNCTUATION = ")]}`,.:;"  # Markdown and prose around the URL
_MIN_VALUE_CHARS = 8  # ``token=true`` is a flag
# ``$hub_token``, ``%(token)s``, ``$(cmd)`` in source; the last alternative is an earlier pass's mask.
_REFERENCE_RE = re.compile(r"\$[a-z]+(?:_[a-z]+)*|%\(.*|\$\(.*|«redacted.*")
_AUTHORITY_RE = re.compile(r":(?:\\?/){2}([^\s\"<>\x00/?#\\]*+)")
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


def _masked_from(text: str, start: int, end: int) -> int:
    """Where the first URL whose credentials are masked begins in ``text[start:end]``, or -1. One run can hold
    several (a redirect target, a comma list); a parameter after a non-public URL may belong to it."""
    for m in _AUTHORITY_RE.finditer(text, start, end):
        before = text[max(0, m.start() - 10):m.start()].lower()
        public_scheme = before.endswith(("http", "https")) and not before.endswith(("+http", "+https"))
        if not public_scheme or _is_non_public_host(m.group(1)):
            return m.start()
    return -1


def mask_url_param_secrets(text: str, mask: str) -> str:
    """Replace each credential-named query value of a non-public URL with ``mask``; the rest stays."""
    if "://" not in text and ":\\/" not in text:
        return text

    def param(m: re.Match) -> str:
        value = m.group(2).rstrip(_TRAILING_PUNCTUATION)
        if len(m.group(2)) < _MIN_VALUE_CHARS or _is_template_value(m.group(2)) or _REFERENCE_RE.fullmatch(value):
            return m.group(0)
        return m.group(1) + mask + m.group(2)[len(value):]

    def url(m: re.Match) -> str:
        if text.find("?", m.start(), m.end()) < 0 or (first := _masked_from(text, m.start(), m.end())) < 0:
            return m.group(0)
        query = text.find("?", first, m.end())
        return m.group(0) if query < 0 else text[m.start():query] + _SECRET_PARAM_RE.sub(param, text[query:m.end()])

    return _URL_REST_RE.sub(url, text)


_URL_END_RE = re.compile(r"[\s\"<>\x00]")


def url_masked_tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``text``, for a caller that redacts after the cut. A cut inside a URL
    drops the scheme or the parameter name the pass needs, so that one URL is masked before it is cut."""
    start = len(text) - limit
    if start <= 0:
        return text
    from agent.redact import _redact_enabled  # agent.redact imports this module
    head = max(text.rfind(end, 0, start) for end in " \n\r\t\"<>\0") + 1
    if not _redact_enabled() or text.find(":", head, start) < 0:
        return text[start:]
    end = _URL_END_RE.search(text, start)
    stop = end.start() if end else len(text)
    url, before = mask_url_param_secrets(text[head:stop], "***"), mask_url_param_secrets(text[head:start], "***")
    return url[len(before):] + text[stop:]
