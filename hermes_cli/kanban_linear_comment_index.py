"""Compact, versioned, lossless wire form of a Linear metadata record's comment index (t_eb9d3edf).

The index ``{local_id: {"id": uuid, "1": sha256-b64url[, "a": label, "t": epoch]}}`` (``comment_entry``) travels as
one ASCII string ``"ci2:" + urlsafe-b64(payload)`` on boards that opted in; every other board keeps the plain dict.
Payload: version(1) flags(1) [label table] count entries. Entries sorted by numeric local id: varint id delta,
16 B uuid, 32 B digest, [varint label index, zigzag varint created_at delta]. No compression.

Both directions refuse (``IndexRefused``) anything they cannot reproduce exactly: never truncates, never drops an
attribution, never merges duplicates. The encoder self-checks the roundtrip.
"""
from __future__ import annotations

import base64
import re
import uuid

PREFIX, VERSION = "ci2:", 2
F_ATTR = 1
F_MIXED = 4  # For mixed approval history only: len(table) denotes a plain entry with no timestamp.
MAX_ENTRIES = 100_000
MAX_LABELS = 64                  # distinct attribution labels per record; checked before any enrollment write
MAX_ENCODED = 1_000_000          # chars, checked before any decode work
AUTHOR_MAX = 64
_AUTHOR = re.compile(r"(?=[^A-Za-z]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_.:/-]{0,%d}" % (AUTHOR_MAX - 1))
_LOCAL = re.compile(r"0|[1-9][0-9]{0,19}")
_B64 = re.compile(r"[A-Za-z0-9_-]*")
CREATED_AT_MAX = 4_102_444_800
_KEYS_PLAIN, _KEYS_ATTR = ["id", "1"], ["id", "1", "a", "t"]


class IndexRefused(ValueError):
    pass


class LabelLimitExceeded(IndexRefused):
    """A growing record exceeded the per-card attribution label budget."""


def is_encoded(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def _uv(n: int, out: bytearray) -> None:
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return


def _ruv(buf: bytes, i: int) -> tuple[int, int]:
    n = s = 0
    while True:
        if i >= len(buf) or s > 70:
            raise IndexRefused("truncated_varint")
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << s
        s += 7
        if not b & 0x80:
            if b == 0 and s > 7:
                raise IndexRefused("noncanonical_varint")
            return n, i


def _digest_bytes(d) -> bytes:
    if not isinstance(d, str) or len(d) != 43 or not _B64.fullmatch(d):
        raise IndexRefused("digest")
    raw = base64.urlsafe_b64decode(d + "=")
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != d:
        raise IndexRefused("digest")
    return raw


def _uuid_bytes(s) -> bytes:
    if not isinstance(s, str):
        raise IndexRefused("uuid")
    try:
        u = uuid.UUID(s)
    except ValueError:
        raise IndexRefused("uuid") from None
    if str(u) != s:
        raise IndexRefused("uuid_noncanonical")
    return u.bytes


def _flags(index: dict) -> int:
    shapes = {tuple(e) if isinstance(e, dict) else None for e in index.values()}
    if shapes <= {tuple(_KEYS_PLAIN)}:
        return 0
    if shapes == {tuple(_KEYS_ATTR)}:
        return F_ATTR
    if shapes == {tuple(_KEYS_ATTR), tuple(_KEYS_PLAIN)}:
        return F_ATTR | F_MIXED
    raise IndexRefused("entry_shape")


def labels(index: dict) -> set:
    return {e.get("a") for e in index.values() if isinstance(e, dict) and "a" in e}


def encode(index: dict, *, max_labels: int = MAX_LABELS) -> str:
    if not isinstance(index, dict) or len(index) > MAX_ENTRIES:
        raise IndexRefused("index_shape")
    flags = _flags(index)
    attributed = bool(flags & F_ATTR)
    keys = []
    for k in index:
        if not isinstance(k, str) or not _LOCAL.fullmatch(k):
            raise IndexRefused("local_id")
        keys.append(int(k))
    keys.sort()
    table, lab_ix = [], {}
    for k in keys:
        e = index[str(k)]
        if "a" in e:
            a, t = e["a"], e["t"]
            if not isinstance(a, str) or not _AUTHOR.fullmatch(a):
                raise IndexRefused("author")
            if type(t) is not int or not 0 < t <= CREATED_AT_MAX:
                raise IndexRefused("created_at")
            if a not in lab_ix:
                lab_ix[a] = len(table)
                table.append(a)
    if len(table) > max_labels:
        raise LabelLimitExceeded(f"too_many_labels ({len(table)} > {max_labels})")
    out = bytearray([VERSION, flags])
    if attributed:
        _uv(len(table), out)
        for a in table:
            out.append(len(a))
            out += a.encode("ascii")
    _uv(len(keys), out)
    prev_id = prev_t = 0
    for k in keys:
        e = index[str(k)]
        _uv(k - prev_id, out)
        prev_id = k
        out += _uuid_bytes(e["id"])
        out += _digest_bytes(e["1"])
        if attributed:
            if "a" not in e:
                _uv(len(table), out)
                continue
            _uv(lab_ix[e["a"]], out)
            d = e["t"] - prev_t
            prev_t = e["t"]
            _uv((d << 1) ^ (d >> 63), out)
    enc = PREFIX + base64.urlsafe_b64encode(bytes(out)).rstrip(b"=").decode("ascii")
    if len(enc) > MAX_ENCODED:
        raise IndexRefused("encoded_too_large")
    back = decode(enc, max_labels=max_labels)
    if back != index or any(list(back[k]) != list(index[k]) for k in index):
        raise IndexRefused("roundtrip")
    return enc


def decode(s, *, max_labels: int = MAX_LABELS) -> dict:
    if not isinstance(s, str) or len(s) > MAX_ENCODED or not s.startswith(PREFIX):
        raise IndexRefused("encoded_shape")
    b64 = s[len(PREFIX):]
    if not _B64.fullmatch(b64) or len(b64) % 4 == 1:
        raise IndexRefused("encoded_alphabet")
    buf = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
    if base64.urlsafe_b64encode(buf).rstrip(b"=").decode() != b64:
        raise IndexRefused("encoded_noncanonical")
    if len(buf) < 2 or buf[0] != VERSION:
        raise IndexRefused("unsupported_version")
    if buf[1] not in (0, F_ATTR, F_ATTR | F_MIXED):
        raise IndexRefused("unsupported_flags")
    attributed = bool(buf[1] & F_ATTR)
    i, table = 2, []
    if attributed:
        nl, i = _ruv(buf, i)
        if nl > max_labels:
            raise IndexRefused("too_many_labels")
        for _ in range(nl):
            if i >= len(buf):
                raise IndexRefused("truncated")
            ln = buf[i]
            i += 1
            if i + ln > len(buf):
                raise IndexRefused("truncated")
            try:
                a = buf[i:i + ln].decode("ascii")
            except UnicodeDecodeError:
                raise IndexRefused("label") from None
            i += ln
            if not _AUTHOR.fullmatch(a) or a in table:
                raise IndexRefused("label")
            table.append(a)
    n, i = _ruv(buf, i)
    if n > MAX_ENTRIES:
        raise IndexRefused("count")
    res, cur, t = {}, 0, 0
    for j in range(n):
        dlt, i = _ruv(buf, i)
        if j and dlt == 0:
            raise IndexRefused("duplicate_id")
        cur += dlt
        if not _LOCAL.fullmatch(str(cur)):
            raise IndexRefused("local_id")
        if i + 48 > len(buf):
            raise IndexRefused("truncated")
        e: dict = {"id": str(uuid.UUID(bytes=buf[i:i + 16])),
             "1": base64.urlsafe_b64encode(buf[i + 16:i + 48]).rstrip(b"=").decode()}
        i += 48
        if attributed:
            li, i = _ruv(buf, i)
            if buf[1] & F_MIXED and li == len(table):
                res[str(cur)] = e
                continue
            zz, i = _ruv(buf, i)
            t += (zz >> 1) ^ -(zz & 1)
            if li >= len(table) or not 0 < t <= CREATED_AT_MAX:
                raise IndexRefused("attr")
            e["a"], e["t"] = table[li], t
        res[str(cur)] = e
    if i != len(buf):
        raise IndexRefused("trailing")
    if _flags(res) != buf[1]:
        raise IndexRefused("noncanonical_flags")
    if attributed and set(table) != labels(res):
        raise IndexRefused("unused_label")
    return res
