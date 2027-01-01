"""Masks credential-named query and fragment parameters of non-public URLs in tool output (t_47734a2a).

``CLANKER_WARM_WS_URL=ws://host/warm?token=…`` carries a live token under a variable name with no
secret word in it, so no name-based filter sees it. Terminal output, execute_code output and file
content run this pass (the last through ``redact_sensitive_text(file_read=True)``), as does every other tool result
(``mask_cards_for_tool``) and the script output in a cron job's prompt. It masks every scheme but http(s), and
http(s) when the host is not a public name. Sign-in links and pre-signed downloads on public hosts
stay: agents read them in tool output and then open them (#34029). ``redact_sensitive_text`` without
``file_read`` does not run this pass at all, so replies and cron deliveries keep every link.
"""

import ipaddress
import json
import re
from collections.abc import Iterator

from agent.redact_db_url import _is_template_value, _is_userinfo_placeholder

# From ``://`` (``:\/\/`` in PHP's JSON, with more backslashes when that JSON is quoted in a string, as in an MCP
# result) to the end of the URL; a NUL separates /proc/<pid>/environ entries. A separator (``\n`` is JSON's newline)
# ends it only before the next ``scheme://``, or a Markdown link to it: each URL of a list is judged alone, and a
# separator inside a credential leaves no tail of it behind.
_ESCAPED_END = r"\\++u00(?i:0[09a-d]|2[02]|3[ce])"  # NUL, whitespace, ``"``, ``<`` or ``>`` as a JSON escape
# A Markdown label; a quote that ends a string is none of it: what follows is the next field, not a link.
_LABEL = r"""\[(?:[^\n\[\]"'\\]|'(?![,:}])|\\++(?!u0022))*+\]\("""
_NEXT_URL = r"(?:[,;|'`\[\]]|\\++[nrt]|(?:[,;|]!?)?" + _LABEL + r")[\w+.-]++:(?:\\*+/){2}"
_URL_REST_RE = re.compile(
    r":(?:\\*+/){2}[^\s\"<>\x00,;|'`\[\]\\]*+"
    r"(?:(?!" + _NEXT_URL + "|" + _ESCAPED_END + r")(?:[,;|'`\[\]]|\\++)[^\s\"<>\x00,;|'`\[\]\\]*+)*+")
# After such an escape, up to the next URL: ``?expr=up\u003e0\u0026token=…`` in Go's JSON is still one URL.
_AFTER_ESCAPED_END_RE = re.compile(
    _ESCAPED_END + r"(?:(?!" + _NEXT_URL + r"|:(?:\\*+/){2})(?:\\++|[^\s\"<>\x00\\]))*+")
_SEPARATORS = ",;|'`[]\\"  # what can stand where such a URL ends
_NAME = (r"(?:[?&;#]|\\u0026)(?:token|key|secret|password|auth|api[_-]?key|access[_-]?token|refresh[_-]?token"
         r"|client[_-]?secret|sig|signature)(?:=|\\++u003d)")
_PARAMS_RE = re.compile(r"[?#]")  # where a URL's parameters begin
# ``\u0026`` is ``&`` in Go's JSON, ``\u003d`` is ``=`` in Gson's. A backslash ends the value (an escaped quote
# follows) unless it escapes a slash or, as ``\uXXXX``, any character but a control, a space or one of ``"#&<>\``;
# apostrophes, escaped (``\u0027``) or not, end it unless a token character or such an escape follows them.
_VALUE_ESCAPE = r"\\++(?:/|u(?!00(?:[01]|2[02367]|3[ce]|5c))[0-9a-f]{4})"
_SECRET_PARAM_RE = re.compile(_NAME + r"((?:[^&#\\']|" + _VALUE_ESCAPE + r"|(?:'|\\++u0027)++(?=[\w~+%-]|" + _VALUE_ESCAPE
                              + r"))*+)", re.IGNORECASE)
_CUT_PARAM_RE = re.compile(_NAME + r"([^&#]*+)", re.IGNORECASE)  # what follows the cut is unknown, so to its end
_TRAILING_PUNCTUATION = ")]}`,.:;"  # Markdown and prose around the URL
_MIN_VALUE_CHARS = 8  # ``token=true`` is a flag
# ``$hub_token``, ``%(token)s``, ``$(cmd)`` in source; the last alternative is an earlier pass's mask.
_REFERENCE_RE = re.compile(r"\$[a-z]+(?:_[a-z]+)*|%\(.*|\$\(.*|«redacted.*")
_AUTHORITY_RE = re.compile(r":(?:\\*+/){2}(?=([^\s\"<>\x00/?#\\]*+))")  # the next URL may start inside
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
    if not _PARAMS_RE.search(text, start, end):
        return -1
    for m in _AUTHORITY_RE.finditer(text, start, end):
        before = text[max(0, m.start() - 10):m.start()].lower()
        public_scheme = before.endswith(("http", "https")) and not before.endswith(("+http", "+https"))
        if not public_scheme or _is_non_public_host(m.group(1)):
            return params.start() if (params := _PARAMS_RE.search(text, m.start(), end)) else -1
    return -1


def _secret_urls(text: str, start: int = 0) -> Iterator[tuple[int, int, int]]:
    """Each URL whose credentials are masked, as ``(the colon of the URL they belong to, where its query begins, where
    it ends)``. In a list, a parameter before any ``?`` or ``#`` of its own URL (``ws://h/p?u=a,https://b.example&token=…``)
    belongs to the URL before it."""
    after_secret, last, owner = False, -1, -1
    for url in _URL_REST_RE.finditer(text, start):
        begin, end = url.span()
        after_secret = after_secret and text[last] in _SEPARATORS
        if rest := _AFTER_ESCAPED_END_RE.match(text, end):
            end = rest.end()
        query = _secret_query(text, begin, end)
        own = _PARAMS_RE.search(text, begin, end)
        if after_secret and _SECRET_PARAM_RE.search(text, begin, own.start() if own else end):
            query = begin
        elif query >= 0:
            owner = begin
        if query >= 0:
            yield owner, query, end
        after_secret, last = not rest and (query >= 0 or (after_secret and not own)), end


_SCHEME_RE = re.compile(r"[\w+.-]*+")


def _scheme_end(text: str, at: int) -> int:
    return _SCHEME_RE.match(text, at).end()  # ty: ignore[missing-union-attribute] -- the pattern matches anywhere


def _secret_spans(text: str, cut: int = 0) -> Iterator[tuple[int, int]]:
    """Each credential-named query value of a non-public URL in ``text``, as ``(start, end)``. With a ``cut``, only
    those of a URL that begins before it."""
    last_colon = _scheme_end(text, cut - 1) if cut else len(text)
    for owner, query, url_end in _secret_urls(text):
        if owner > last_colon:
            return
        for m in _SECRET_PARAM_RE.finditer(text, query, url_end):
            value = m.group(1).rstrip(_TRAILING_PUNCTUATION)
            if not (len(m.group(1)) < _MIN_VALUE_CHARS or _is_template_value(m.group(1)) or _REFERENCE_RE.fullmatch(value)):
                yield m.start(1), m.start(1) + len(value)


def _masked(text: str, mask: str, cut: int = 0) -> str:
    """``text[cut:]`` with each credential replaced by ``mask``; one that ``cut`` lands inside is dropped."""
    parts, at = [], cut
    for start, end in _secret_spans(text, cut):
        if end > cut:
            parts += (text[at:start], mask) if start >= cut else ()
            at = end
    return "".join(parts) + text[at:]


def mask_url_param_secrets(text: str, mask: str) -> str:
    """Replace each credential-named query value of a non-public URL with ``mask``; the rest stays."""
    return _masked(text, mask) if "://" in text or ":\\" in text else text


def _enabled() -> bool:
    from agent.redact import _redact_enabled  # agent.redact imports this module
    return _redact_enabled()


def _with_distinct_keys(text: str, masked: str) -> str:
    """``masked``, and if it is JSON in which the mask made keys of one object equal, those numbered (``…=***#2``), as in
    agent.redact: a parser keeps only the last. A key that ``text`` itself repeats stays one key."""
    from agent.redact import _json_dumps_literals, _json_layout, _JsonNumberLiteral
    body = masked.strip()
    if body[:1] not in ("{", "["):
        return masked
    objects, collided = [], False  # the keys of each object of ``text``, in the order the parser closes them

    def numbered(pairs):
        nonlocal collided
        out, names, counts, taken = {}, {}, {}, {key for key, _ in pairs}
        for original, (key, value) in zip(next(originals), pairs, strict=True):
            name = names.get(original, key)
            while original not in names and (name in out or (name != key and name in taken)):
                collided, counts[key] = True, counts.get(key, 1) + 1
                name = f"{key}#{counts[key]}"
            names[original] = name
            out[name] = value
        return out
    try:
        json.loads(text.strip(), object_pairs_hook=lambda pairs: objects.append([key for key, _ in pairs]), parse_int=str)
        originals = iter(objects)
        doc = json.loads(body, object_pairs_hook=numbered, parse_float=_JsonNumberLiteral, parse_int=_JsonNumberLiteral)
        return _json_dumps_literals(doc, ensure_ascii=False, **_json_layout(doc, body)) if collided else masked
    except (ValueError, RecursionError):  # no JSON
        return masked


def url_masked(text: str) -> str:
    """``text`` as the model may see it, for a caller that runs no other pass; the opt-out holds."""
    masked = mask_url_param_secrets(text, "***") if _enabled() else text
    return masked if masked == text else _with_distinct_keys(text, masked)


_URL_END_RE = re.compile(r"[\s\"<>\x00]")


def _cut_url_start(text: str, cut: int) -> int:
    """Where the unbroken run of text that ``cut`` lands in begins, or -1 when no URL can start before the cut."""
    start = max(text.rfind(end, 0, cut) for end in " \n\r\t\"<>\0") + 1
    colon = text.find(":", start, _scheme_end(text, cut) + 1)  # the cut can land inside the scheme
    return start if start < cut and colon >= 0 else -1


_SCHEME_AFTER_CUT_RE = re.compile(r"[\w+.-]*+:(?=//)")
# Userinfo with nothing after it, so no ``@`` tells it from a host: what follows a colon, or a run that is no
# dotted name. In a database URL a password can hold ``/``, ``?`` and ``#``.
_OPEN_USERINFO_RE = re.compile(r"//(?:[^/\s?#@\":]*+:([^/\s?#@\"]*+)|([^/\s?#@\":.]{8,}+))\Z")
# A bare token whose ``@`` is the last character kept: agent.redact's pattern needs one more after it.
_OPEN_BARE_TOKEN_RE = re.compile(r"(?:https?|wss?|git|ssh|ftps?|sftp)://([^\s:@/\"]{8,}+)@\Z", re.I)
# As agent.redact's pattern, a password runs through a quote, unless the quote ends a JSON string: a comma or colon
# and the next string, object or array follow it (``"redis://h:6379","k":``). After a port, a number or a literal
# may follow too (``"redis://h:6379",123``).
_IN_DB_USERINFO = r'(?:[^{}\s"]|"(?![}}\]]*+[,:]\\*+["\[{{]))*+'
_OPEN_DB_USERINFO_RE = re.compile(
    r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://"
    + _IN_DB_USERINFO.format(":") + r':(?!\d{1,5}(?:/\w*+)?\\*+"[}\]]*+[,:][-\dtfn])(' + _IN_DB_USERINFO.format("@") + r")\Z", re.I)


def _cut_userinfo(text: str, cut: int, *, open_ended: bool = False) -> tuple[int, int] | None:
    """The password or bare token before the ``@`` of the URL that ``cut`` lands in, as the passes of agent.redact
    find it. ``open_ended``: the text may stop inside it."""
    from agent.redact import _DB_CONNSTR_RE, _URL_BARE_TOKEN_RE, _URL_USERINFO_PAIR_RE
    in_scheme = _scheme_end(text, cut - 1) >= cut  # a URL that begins at the cut is not cut
    scheme = _SCHEME_AFTER_CUT_RE.match(text, cut) if in_scheme else None
    slashes = scheme.end() if scheme else text.rfind("://", 0, cut + 2) + 1
    if slashes <= 0:
        return None
    starts = range(max(0, slashes - 12), slashes)  # the patterns name their schemes; the longest has 11 characters
    for pattern in (_DB_CONNSTR_RE, _URL_BARE_TOKEN_RE, *((_OPEN_DB_USERINFO_RE, _OPEN_BARE_TOKEN_RE) if open_ended else ())):
        if m := next(filter(None, (pattern.match(text, at) for at in starts)), None):
            return m.span(min(2, pattern.groups))
    if m := _URL_USERINFO_PAIR_RE.match(text, slashes):
        user, colon, password = m.group(2).partition(":")
        return (m.end(2) - len(password), m.end(2)) if colon and not _is_userinfo_placeholder(password) else None
    m = _OPEN_USERINFO_RE.match(text, slashes) if open_ended else None
    return m.span(m.lastindex or 0) if m else None


def url_masked_tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``text``, for a caller that redacts after the cut. A cut inside a URL
    drops the scheme or the parameter name the pass needs, so that one URL is masked before it is cut; a URL that
    begins at the cut or after it stays as it is."""
    cut = len(text) - limit
    if cut <= 0:
        return text
    if not _enabled():
        return text[cut:]
    if (userinfo := _cut_userinfo(text, cut)) and cut < userinfo[1]:
        begin, end = userinfo
        text = text[:begin] + ("***"[:end - begin] if cut <= begin else "") + text[end:]
        cut = min(cut, begin)
    if (start := _cut_url_start(text, cut)) < 0:
        return text[cut:]
    end = _URL_END_RE.search(text, cut)
    stop = end.start() if end else len(text)
    return _masked(text[start:stop], "***", cut - start) + text[stop:]


def url_masked_head(text: str, limit: int) -> str:
    """The first ``limit`` characters of ``text``, for a caller that redacts after the cut. The start of a
    credential can be too short for the pass to mask, so one that the cut lands inside is dropped."""
    head = text[:limit]
    if len(text) < limit or not _enabled():
        return head
    # ``+ 1``: a bare token is masked only with a character after its ``@``
    if (userinfo := _cut_userinfo(text, limit, open_ended=True)) and userinfo[0] < limit <= userinfo[1] + 1:
        head = text[:userinfo[0]]
    if (start := _cut_url_start(head, len(head))) < 0:
        return head
    for _, query, url_end in _secret_urls(head, start):
        if url_end == len(head):
            for m in _CUT_PARAM_RE.finditer(head, query):
                if m.end() == len(head):
                    return head[:m.start(1)]
    return head
