"""Masks credential-named query parameters of any URL in tool output (t_47734a2a).

``CLANKER_WARM_WS_URL=ws://host/warm?token=…`` carries a live token under a variable name with no
secret word in it, so no name-based filter sees it. Terminal output, execute_code output and file
content run this pass whatever the scheme. The shared ``redact_sensitive_text`` does not: replies and
browser results must keep the sign-in and pre-signed links a user or a page still has to open.
"""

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


def mask_url_param_secrets(text: str, mask: str) -> str:
    """Replace the value of each credential-named query parameter with ``mask``; the rest stays."""
    if "://" not in text and ":\\/" not in text:
        return text

    def param(m: re.Match) -> str:
        value = m.group(2).rstrip(_TRAILING_PUNCTUATION)
        if len(value) < _MIN_VALUE_CHARS or _is_template_value(m.group(2)) or _REFERENCE_RE.fullmatch(value):
            return m.group(0)
        return m.group(1) + mask + m.group(2)[len(value):]

    def url(m: re.Match) -> str:
        rest = m.group(0)
        query = rest.find("?")
        return rest if query < 0 else rest[:query] + _SECRET_PARAM_RE.sub(param, rest[query:])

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
