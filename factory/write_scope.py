"""The write scope's path matcher, which the worker job's collect step runs. Importable alone (the standard library
only): the job loads this file by itself, and a repo the factory serves has no other factory module. The contract is
parsed in issue_contract.py; the job gets the granted patterns from the dispatcher as JSON.

match(path, pattern) is the collect step's test of one changed path against one granted pattern: `*` is one path
segment's characters, `?` one character, `**` any run of characters across segments; `[`, `]` are literal. A
pattern ending in `/**` or `/` with no wildcard before it is a directory prefix (the parser refuses a wildcard one
ending in `/`); any other pattern, a bare literal included, is matched whole (`docs` grants the path `docs` only,
never docs/x.txt).
"""
from __future__ import annotations

import re


def parse(description: str | None):
    """issue_contract.parse_scope(), under the name operator tools call; needs the whole factory package."""
    from factory.issue_contract import parse_scope
    return parse_scope(description)


def match(path: str, pat: str) -> bool:
    """Does the changed `path` fall under the granted pattern `pat` (one of the parsed patterns)?"""
    if pat.endswith("/") and not re.search(r"[*?\[\]]", pat):   # a literal directory only
        pat += "**"
    if pat.endswith("/**") and not re.search(r"[*?\[\]]", pat[:-3]):
        return path.startswith(pat[:-2])
    if "*" in pat or "?" in pat:
        rx = re.sub(r"\\\*\\\*|\\\*|\\\?", lambda m: {"\\*\\*": ".*", "\\*": "[^/]*", "\\?": "[^/]"}[m[0]],
                    re.escape(pat))
        return re.fullmatch(rx, path, re.S) is not None   # re.S: `**` spans a newline git allows in a name
    return path == pat
