"""Colon-config secret-name vocabulary and the labelled field-dump shape.

A script that prints secret records one field per line (``field password: CONCEALED = "v"``,
the usual 1Password Connect dump) puts a label before the key and a type between the colon and
the value, so the line-anchored YAML pass never sees the value (#157615). Only the explicit
``field`` / ``db field`` label is accepted; the YAML pass's prose anchor stays strict. The pass
runs outside the source-code and URL gates of the assignment passes: a script that prints the
dump runs as ``python dump.py``, whose output takes the ``code_file`` path.
"""

import re

from agent.redact_credential_stores import _LINE_NUMBER_GUTTER
from agent.redact_db_url import _DSN_PW_PLACEHOLDER_RE

_YAML_CFG_NAMES = (
    r"(?:api[ _.\-]?key|token|secret|passwd|password|credential"
    r"|client[ _.\-]?key[ _.\-]?data|(?:private|signing|encryption|master|hmac)[ _.\-]?key)"
)

# YAML / colon config: bare-key quoted scalars cannot match agent.redact's _JSON_FIELD_RE.
# Match escaped double quotes, doubled single quotes, or an unquoted token.
# An unterminated quote masks to end-of-line; no branch crosses LF or CRLF.
# NOTE(perf): atomic up to the LAST name of the key. An earlier one ends in the same run, so it cannot
# match where the last one fails, and trying each made a line of ``token_token_...`` quadratic.
_YAML_ASSIGN = (
    rf"(^[ \t]*+{_LINE_NUMBER_GUTTER}(?>[A-Za-z0-9_.\-]*{_YAML_CFG_NAMES})[A-Za-z0-9_.\-]*+)(:[ \t]*+)"
    r"(\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:''|[^'\r\n])*'|['\"][^\r\n]*|"
)
_YAML_ASSIGN_RE = re.compile(_YAML_ASSIGN + r"[^\s&]++)", re.IGNORECASE | re.MULTILINE)
# In a secret file an unquoted value is the whole plain scalar: every space (a nonbreaking one too)
# belongs to it, up to `` #`` or the line end. A comment after an unset key is no value.
_YAML_FILE_ASSIGN_RE = re.compile(
    _YAML_ASSIGN + r"(?!(?<=[ \t])#(?:[ \t\r\n]|\Z))[^ \t\r\n](?:[^ \t\r\n]|[ \t]++(?![#\r\n]|\Z))*+)",
    re.IGNORECASE | re.MULTILINE)

_LABELLED_FIELD_RE = re.compile(
    rf"(^[ \t]{{0,64}}{_LINE_NUMBER_GUTTER}(?:db[ \t]{{1,8}})?field[ \t]{{1,8}}"
    rf"[A-Za-z0-9_.\-]{{0,64}}{_YAML_CFG_NAMES}[A-Za-z0-9_.\-]{{0,64}})"
    r"(:[ \t]{0,16}(?:[A-Za-z][A-Za-z0-9_\[\],.]{0,63}[ \t]{0,16}=[ \t]{0,16}|(?=['\"])))"
    r"(\"(?:\\[^\r\n]|[^\"\\\r\n])*+\"|'(?:''|[^'\r\n])*+'|['\"][^\r\n]*+"
    r"|<[^<>\r\n]{1,128}>|\$\{[^}\r\n]{1,128}\}|[^\s&]++)",
    re.IGNORECASE | re.MULTILINE,
)


def redact_labelled_fields(text: str, mask, key_has_secret_keyword, has_password_keyword,
                           should_redact_assignment) -> str:
    """Mask the value of each labelled field dump whose key names a secret; keep the rest verbatim.

    The key/value policy helpers are agent.redact's own, passed in by its caller so this module
    never imports the facade back.
    """
    if ":" not in text or not _LABELLED_FIELD_RE.search(text):
        return text

    def _sub(m: "re.Match[str]") -> str:
        key, sep, value = m.groups()
        quote = value[0] if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0] else ""
        inner = value[1:-1] if quote else value
        # Empty, docs-placeholder and Helm/Jinja values are not credentials (the YAML pass's rule).
        if not inner or _DSN_PW_PLACEHOLDER_RE.fullmatch(inner) or (inner.startswith("{{") and inner.endswith("}}")):
            return m.group(0)
        if not key_has_secret_keyword(key):
            return m.group(0)
        # A typed dump's ``= value`` is judged as a token value, whatever its key's name exemptions.
        policy_key = "api_token" if "=" in sep and not has_password_keyword(key) else key
        if not should_redact_assignment(policy_key, inner, check_keyword=True):
            return m.group(0)
        return f"{key}{sep}{quote}{mask(inner)}{quote}"

    return _LABELLED_FIELD_RE.sub(_sub, text)
