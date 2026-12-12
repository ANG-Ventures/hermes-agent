"""One ``(provider, model)`` resolver for every writer that persists a model id.

Incident t_d564a8dd (2026-10-11): a card carried ``model_override=claude-sonnet-4-8``,
an id no fleet lane serves. Nothing checked it at write time, so for 8 hours every
dispatch got ``HTTP 404: model: claude-sonnet-4-8`` and the card looked healthy. The
same morning a cron job was minted with the same id as its primary AND in its derived
fallback chain. Kanban cards, cron jobs, ``delegate_task`` and the dispatcher's
pre-spawn check all resolve through :func:`resolve` so an unknown id is refused once,
at the writer, with the lane's real list — or deliberately forced with a reason.

The catalog is the same source ``/model`` lists: :func:`hermes_cli.models.
cached_provider_model_ids` (the lane's live ``/v1/models`` behind the 10-minute
in-process memo below and the shared disk cache). A lane whose list cannot be read
(relay down, provider unknown here, no credentials) is **unverifiable** and the write
is admitted — refusing would strand every card behind a transient outage — but the
verdict says so, and the dispatcher re-checks on every tick.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

#: In-process memo of a lane's catalog; the disk cache under it has the same TTL.
CATALOG_TTL_SECONDS = 600

_memo: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_memo_lock = threading.Lock()


class UnknownModel(ValueError):
    """``model`` is not on ``provider``'s live model list."""

    def __init__(self, provider: str, model: str, valid_ids: tuple[str, ...], *, flag: str = "--force-model"):
        self.provider = provider
        self.model = model
        self.valid_ids = valid_ids
        self.flag = flag
        valid = ", ".join(valid_ids) if valid_ids else "(empty)"
        super().__init__(
            f"unknown model {model!r} on {provider}: not on the lane's model list "
            f"[{valid}]; pass {flag} <reason> to pin it anyway"
        )


@dataclass(frozen=True)
class ModelResolution:
    ok: bool
    provider: Optional[str]
    model: Optional[str]
    #: ``known`` (on the list) · ``unknown`` (refused) · ``unverifiable`` (no list for
    #: this lane) · ``no_provider`` (nothing to check against) · ``forced`` (bypassed)
    #: · ``empty`` (no model given)
    reason: str
    valid_ids: tuple[str, ...] = field(default_factory=tuple)
    force_reason: Optional[str] = None

    @property
    def verified(self) -> bool:
        return self.reason == "known"


def _memo_key(provider: str) -> tuple[str, str]:
    try:
        from hermes_constants import hermes_home_key

        home = str(hermes_home_key())
    except Exception:
        home = ""
    return home, provider


def _split_prefixed(model_id: str) -> tuple[str, str]:
    prefix, sep, rest = model_id.partition("/")
    return (prefix, rest) if sep and rest else ("", model_id)


def _bare_id(provider: str, model_id: str) -> str:
    """``claude-alr/claude-sonnet-5-5`` → ``claude-sonnet-5-5`` when the prefix is the lane."""
    prefix, rest = _split_prefixed(model_id)
    return rest if prefix and prefix.lower() == provider.lower() else model_id


def clear_catalog_memo() -> None:
    with _memo_lock:
        _memo.clear()


def _fetch_catalog(provider: str, *, force_refresh: bool = False) -> tuple[str, ...]:
    """Live/disk-cached catalog read. Tests of the writers patch THIS seam.

    Inside pytest the lookup is skipped (every writer test would otherwise probe real
    relays and depend on their state); ``HERMES_MODEL_REGISTRY_LIVE=1`` re-enables it.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("HERMES_MODEL_REGISTRY_LIVE"):
        return ()
    try:
        from hermes_cli.models import CuratedFallbackModels, cached_provider_model_ids

        ids = cached_provider_model_ids(provider, force_refresh=force_refresh, ttl_seconds=CATALOG_TTL_SECONDS)
        # A curated placeholder (the live probe failed; the plugin's offline snapshot) is not the
        # lane's list: refusing against it refused every id the snapshot omits (t_cf4c6032).
        if isinstance(ids, CuratedFallbackModels):
            return ()
        return tuple(str(m) for m in ids if m)
    except Exception:
        return ()


def catalog_for(provider: str, *, force_refresh: bool = False) -> tuple[str, ...]:
    """The lane's model ids (bare and ``provider/``-prefixed as served). Empty when unknown."""
    provider = (provider or "").strip().lower()
    if not provider:
        return ()
    key = _memo_key(provider)
    now = time.monotonic()
    if not force_refresh:
        with _memo_lock:
            hit = _memo.get(key)
        if hit is not None and now - hit[0] < CATALOG_TTL_SECONDS:
            return hit[1]
    ids = _fetch_catalog(provider, force_refresh=force_refresh)
    if ids:
        with _memo_lock:
            _memo[key] = (now, ids)
    return ids


def _matches(provider: str, model: str, catalog: tuple[str, ...]) -> bool:
    wanted = {model.lower(), _bare_id(provider, model).lower()}
    try:
        from agent.model_metadata import strip_codex_context_variant_suffix

        stripped = strip_codex_context_variant_suffix(model)
        if stripped:
            wanted.add(stripped.lower())
            wanted.add(_bare_id(provider, stripped).lower())
    except Exception:
        pass
    for cid in catalog:
        low = cid.lower()
        if low in wanted or _bare_id(provider, cid).lower() in wanted:
            return True
    return False


def resolve(
    provider: Optional[str],
    model: Optional[str],
    *,
    force_reason: Optional[str] = None,
    resolve_aliases: bool = True,
) -> ModelResolution:
    """Resolve ``(provider, model)`` against the lane's model list.

    Config ``model_aliases`` / ``provider/model`` forms are expanded first (the same
    write-time resolution kanban and cron already apply), so the pair checked is the
    pair that will be persisted. ``force_reason`` admits an unknown id and is recorded
    on the verdict so the writer can leave the audit comment.
    """
    model = (model or "").strip() or None
    provider = (provider or "").strip().lower() or None
    if not model:
        return ModelResolution(True, provider, None, "empty")
    if resolve_aliases:
        try:
            from hermes_cli.model_switch import resolve_model_pair_for_storage

            model, provider = resolve_model_pair_for_storage(model, provider)
            model = (model or "").strip() or None
            provider = (provider or "").strip().lower() or None
        except Exception:
            pass
    force = (force_reason or "").strip() or None
    if model and not provider:
        # ``lane/model`` with the lane unknown to the alias resolver (a plugin provider
        # not loaded here): split it the way the dispatcher does (kanban_provider_health).
        prefix, rest = _split_prefixed(model)
        if prefix and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", prefix) and "/" not in rest:
            provider, model = prefix.lower(), rest
    if not provider or not model:
        return ModelResolution(True, provider, model, "no_provider", force_reason=force)
    catalog = catalog_for(provider)
    if not catalog:
        return ModelResolution(True, provider, model, "unverifiable", force_reason=force)
    if _matches(provider, model, catalog):
        return ModelResolution(True, provider, model, "known", catalog, force)
    if force:
        return ModelResolution(True, provider, model, "forced", catalog, force)
    return ModelResolution(False, provider, model, "unknown", catalog, None)


def require(
    provider: Optional[str],
    model: Optional[str],
    *,
    force_reason: Optional[str] = None,
    flag: str = "--force-model",
) -> ModelResolution:
    """:func:`resolve`, raising :class:`UnknownModel` on a refused id.

    A slot (``sol``) is checked as the id it resolves to; writers still store the slot."""
    verdict = resolve(provider, slot_resolve(model)[0], force_reason=force_reason)
    if not verdict.ok:
        raise UnknownModel(verdict.provider or "", verdict.model or "", verdict.valid_ids, flag=flag)
    return verdict


def invalid_pin_reason(provider: Optional[str], model: Optional[str]) -> Optional[str]:
    """``model_override_invalid: <id> not on <lane>`` for a stored pin, else None.

    The dispatcher's pre-spawn form: a row written by hand or before the writers
    validated is caught here, every tick, without ever raising.
    """
    # A slot pin (``sol``) is valid when the id it resolves to is; the row keeps the slot.
    model = slot_resolve(model)[0]
    try:
        verdict = resolve(provider, model, resolve_aliases=False)
    except Exception:
        return None
    if verdict.ok:
        return None
    return f"model_override_invalid: {verdict.model} not on {verdict.provider}"


def retired_rewrite(model: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(successor, note)`` when ``model`` is RETIRED on this home, else ``(model, None)``.

    G7 (t_1e1450d1): long-lived sessions copied a retired id (``gpt-6.1-sol``) out of their
    own old context into ``delegate_task``; the lane still served it, so nothing refused.
    Retired ids are ``<root>/config/model-retired-ids.txt`` (``<id> cutover=...``) and the
    successor is ``<root>/config/model-successors.json`` ``successors``; a chain of retired
    ids is followed to the first live one. A ``lane/`` prefix is kept. Any missing or
    unreadable file, or a retired id with no successor, means no rewrite (fail open).
    """
    if not isinstance(model, str) or not model.strip():
        return model, None
    try:
        import json
        from hermes_constants import get_default_hermes_root

        cfg = get_default_hermes_root() / "config"
        retired: dict[str, str] = {}
        for line in (cfg / "model-retired-ids.txt").read_text(encoding="utf-8-sig").splitlines():
            parts = line.split("#", 1)[0].split()
            if parts:
                retired[parts[0]] = next((p[8:] for p in parts[1:] if p.startswith("cutover=")), "")
        successors = json.loads((cfg / "model-successors.json").read_text(encoding="utf-8-sig"))["successors"]
        prefix, bare = _split_prefixed(model.strip())
        current, hops = bare, 0
        while current in retired and isinstance(successors.get(current), str) and hops < 8:
            current, hops = successors[current].strip(), hops + 1
        if not hops or not current or current in retired:
            return model, None
    except Exception:
        return model, None
    new = f"{prefix}/{current}" if prefix else current
    cutover = retired.get(bare) or "?"
    return new, (f"model rewritten: {model} -> {new} ({bare} is retired, cutover {cutover}, "
                 f"per config/model-retired-ids.txt + model-successors.json)")


def retired_resolve(model: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """``(model, note, refusal)`` for a delegate_task spawn (t_af1571d1).

    Like :func:`retired_rewrite` (same files, read on every call; same ``lane/`` prefix kept), but a
    retired id whose successor chain is broken (no successor, a loop, more than 8 hops) returns
    ``refusal`` instead of the id as given: 8 subagent turns ran on ``gpt-5.6-sol`` because
    ``gpt-6-sol`` had no successor. Only the literal id is checked: an alias or a ``provider:model``
    string passes untouched. A missing or unreadable file means no rewrite and no refusal.
    """
    if not isinstance(model, str) or not model.strip():
        return model, None, None
    try:
        import json
        from hermes_constants import get_default_hermes_root

        cfg = get_default_hermes_root() / "config"
        retired: dict[str, str] = {}
        for line in (cfg / "model-retired-ids.txt").read_text(encoding="utf-8-sig").splitlines():
            parts = line.split("#", 1)[0].split()
            if parts:
                retired[parts[0]] = next((p[8:] for p in parts[1:] if p.startswith("cutover=")), "")
        successors = json.loads((cfg / "model-successors.json").read_text(encoding="utf-8-sig"))["successors"]
        prefix, bare = _split_prefixed(model.strip())
    except Exception:
        return model, None, None
    if bare not in retired:
        return model, None, None
    cutover = retired.get(bare) or "?"
    chain = [bare]
    while chain[-1] in retired:
        nxt = successors.get(chain[-1]) if isinstance(successors, dict) else None
        nxt = nxt.strip() if isinstance(nxt, str) else ""
        if not nxt or nxt in chain or len(chain) > 8:
            why = (f"{chain[-1]} is retired with no successor" if not nxt else
                   f"{nxt} loops back" if nxt in chain else "more than 8 hops")
            path = " -> ".join(chain + ([nxt] if nxt in chain else []))
            return model, None, (
                f"model_retired: {bare} is retired (cutover {cutover}) and its successor chain is broken "
                f"({path}: {why} in config/model-successors.json). Pass a live model id, or "
                f"force_model=<reason> to run {model} as given.")
        chain.append(nxt)
    new = f"{prefix}/{chain[-1]}" if prefix else chain[-1]
    return new, (f"model rewritten: {model} -> {new} ({bare} is retired, cutover {cutover}, "
                 f"per config/model-retired-ids.txt + model-successors.json)"), None


#: ``path -> (stamp, settled, parsed view)``; one entry per home and view file, re-read when it changes.
#: ``stamp`` is (mtime_ns, size, ino, ctime_ns): an atomic-rename writer changes the inode, an in-place
#: write changes ctime. ``settled`` is False while the stamp is within ``_VIEW_RACY_NS`` of the read:
#: a coarse-clock filesystem (ZFS on Linux 6.12 measured ~98% equal mtime+ctime across back-to-back
#: in-place rewrites) can give a later same-size write the same four values, so such a hit is re-read.
_view_memo: dict[str, tuple[tuple[int, int, int, int], bool, Any]] = {}
_VIEW_RACY_NS = 2_000_000_000
_view_lock = threading.Lock()


def _drop_view(key: str) -> None:
    """A missing file evicts its cached view, so a torn re-create cannot fall back to it."""
    with _view_lock:
        _view_memo.pop(key, None)


def _cached_view(filename: str, parse: Callable[[Any], Any], empty: Any) -> Any:
    """``parse(json)`` of ``<root>/config/<filename>``, stat-cached (see ``_view_memo``).

    A missing file means ``empty`` (fail open); a file that cannot be read or parsed (a
    checkout rewriting it mid-read) keeps the last good parse.
    """
    hit = None
    try:
        import json
        from hermes_constants import get_default_hermes_root

        path = get_default_hermes_root() / "config" / filename
        key = str(path)
        with _view_lock:
            hit = _view_memo.get(key)
        read_at = time.time_ns()
        try:
            st = path.stat()
        except FileNotFoundError:
            _drop_view(key)
            return empty
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
        if hit is not None and hit[1] and hit[0] == stamp:
            return hit[2]
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:  # deleted between stat and read: missing, not torn
            _drop_view(key)
            return empty
        view = parse(json.loads(text))
        with _view_lock:
            _view_memo[key] = (stamp, max(st.st_mtime_ns, st.st_ctime_ns) < read_at - _VIEW_RACY_NS, view)
        return view
    except Exception:
        return hit[2] if hit is not None else empty


def _parse_slot_view(data: Any) -> dict[str, str]:
    table = data.get("slots") if isinstance(data.get("slots"), dict) else data
    return {
        str(k).strip(): v.strip()
        for k, v in table.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
        and not k.startswith("_") and k != "rendered_from"
    }


def slot_view() -> dict[str, str]:
    """``{slot: id}`` from ``<root>/config/model-slots.json`` (rendered by ``model-registry.py``).

    Accepts ``{"slots": {...}, ...}`` or a flat ``{slot: id, ...}`` (keys starting with ``_``
    and ``rendered_from`` are metadata). mtime-cached, so a re-render is seen on the next call
    with no restart. A missing file means ``{}`` (fail open: names pass through); a file that
    cannot be read or parsed (a checkout rewriting it mid-read) keeps the last good parse.
    """
    return _cached_view("model-slots.json", _parse_slot_view, {})


def slot_resolve(model: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(id, slot)`` when ``model`` names a slot in :func:`slot_view`, else ``(model, None)``.

    A ``lane/`` prefix is kept on both (``cpa/sol`` -> ``cpa/gpt-6.2-sol``, slot ``cpa/sol``), so
    re-resolving the slot later lands on the same lane. Literal ids, unknown names and a missing
    view pass through unchanged.
    """
    if not isinstance(model, str) or not model.strip():
        return model, None
    spec = model.strip()
    prefix, bare = _split_prefixed(spec)
    target = slot_view().get(bare)
    if not target or target == bare:
        return model, None
    # ``google/gemini`` with target ``google/gemini-2.5-pro``: the target already carries it.
    if prefix and not target.startswith(f"{prefix}/"):
        target = f"{prefix}/{target}"
    return target, spec


def slot_canonicalise(
    model: Optional[str], provider: Optional[str] = None, *, exact: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """``(slot, note)`` when ``model`` is exactly a slot's CURRENT id, else ``(model, None)``.

    Slot aliases P6 (t_efde9d1a): a writer that stores a model (``/model``, a cron job, a card
    pin) stores the slot name instead of the id the slot points at today, so the next rollout
    moves it with no sweep. The note is the writer's one confirmation line. A ``lane/`` prefix is
    kept (``cpa/gpt-6.2-sol`` -> ``cpa/sol``). Untouched: ``exact`` (the writer's opt-out), an id
    no slot points at (a retired id keeps its successor rewrite), an id two slots share, a value
    that already is a slot, and a lane whose readable model list lacks the id (the lane does not
    serve it) or a forced pin. A missing view stores the literal (fail open).
    """
    if exact or not isinstance(model, str) or not model.strip():
        return model, None
    spec = model.strip()
    prefix, bare = _split_prefixed(spec)
    view = slot_view()
    if not view or bare in view:
        return model, None
    # A bare id passed with its lane separately matches a lane-qualified target
    # (``sol: cpa/gpt-6.2-sol`` with provider ``cpa``; Prism 7c7a0c08ca9d).
    laned = f"{provider.strip()}/{spec}" if isinstance(provider, str) and provider.strip() and not prefix else None
    names = sorted(name for name, target in view.items() if target in (bare, spec, laned))
    if len(names) != 1:
        return model, None
    # An explicit lane prefix stays on the slot (``cpa/gpt-6.2-sol`` on cpa -> ``cpa/sol``), so a
    # later rollout to an unqualified target keeps the caller's lane (Prism 7c7a0c08ca9d).
    on_lane = bool(prefix) and isinstance(provider, str) and prefix.lower() == provider.strip().lower()
    keep = prefix and (on_lane or view[names[0]] not in (spec, laned))
    slot = f"{prefix}/{names[0]}" if keep else names[0]
    if slot_resolve(slot)[0] not in (spec, laned):
        return model, None
    try:
        verdict = resolve(provider, spec, resolve_aliases=False)
    except Exception:
        return model, None
    if verdict.reason in ("unknown", "forced"):
        return model, None
    return slot, f"stored as slot {slot}, currently id {spec}"


def slot_store_note(requested: Optional[str], stored: Optional[str]) -> Optional[str]:
    """The confirmation line for a writer whose store rewrote ``requested`` to the slot
    ``stored`` (:func:`slot_canonicalise` ran below the caller), else None."""
    if not isinstance(requested, str) or not isinstance(stored, str) or stored == requested.strip():
        return None
    resolved, slot = slot_resolve(stored)
    return f"stored as slot {slot}, currently id {resolved}" if slot else None


def _parse_meta_view(data: Any) -> dict[str, dict]:
    table = data.get("models") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return {}
    return {k.strip().lower(): v for k, v in table.items() if isinstance(k, str) and isinstance(v, dict)}


def model_meta_view() -> dict[str, dict]:
    """``{id: {"context": int, "pricing": {...}}}`` from ``<root>/config/model-meta.json``.

    Slot aliases P7 (t_efde9d1a): the registry row carries the context window and price of an
    id; ``model-registry.py render`` writes this view and the runtime reads it before its
    built-in tables, so a new id needs no runtime release. Keys are lower-cased ids. A missing
    view is ``{}``: every lookup falls back to the built-in tables.
    """
    return _cached_view("model-meta.json", _parse_meta_view, {})


def _meta_row(model: Optional[str]) -> Optional[dict]:
    if not isinstance(model, str) or not model.strip():
        return None
    resolved = slot_resolve(model.strip())[0] or ""
    view = model_meta_view()
    return view.get(resolved.lower()) or view.get(_split_prefixed(resolved)[1].lower())


def registry_context_length(model: Optional[str]) -> Optional[int]:
    """The registry's context window for ``model`` (a slot resolves first), else None."""
    row = _meta_row(model)
    ctx = row.get("context") if row else None
    return ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None


#: registry pricing keys (USD per million tokens); ``input`` and ``output`` are required.
PRICING_KEYS = ("input", "output", "cache_read", "cache_write")


def registry_pricing(model: Optional[str]) -> Optional[dict[str, str]]:
    """``{input, output[, cache_read, cache_write]}`` USD per million tokens as decimal strings,
    from the registry view, else None (also None when ``input`` or ``output`` is missing or any
    rate is not a non-negative number)."""
    row = _meta_row(model)
    return _pricing_rates(row.get("pricing") if row else None)


def registry_pricing_tier(model: Optional[str]) -> Optional[tuple[int, dict[str, str]]]:
    """``(above_input_tokens, rates)`` from the row's ``pricing.tiers``, else None.

    Only when :func:`registry_pricing` has a row for ``model``. The runtime's price entry holds one
    tier, so the lowest-threshold valid tier is the one read; ``rates`` follows :func:`registry_pricing`
    (``input`` and ``output`` required, decimal strings). A malformed tier is skipped.
    """
    if registry_pricing(model) is None:
        return None
    row = _meta_row(model)
    tiers = row.get("pricing", {}).get("tiers") if row else None
    if not isinstance(tiers, list):
        return None
    best: Optional[tuple[int, dict[str, str]]] = None
    for tier in tiers:
        if not isinstance(tier, dict):
            continue
        threshold = tier.get("above_input_tokens")
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
            continue
        rates = _pricing_rates(tier)
        if rates is not None and (best is None or threshold < best[0]):
            best = (threshold, rates)
    return best


def _pricing_rates(pricing: Any) -> Optional[dict[str, str]]:
    """Validated ``{input, output[, cache_read, cache_write]}`` decimal strings of one rates dict, else None."""
    if not isinstance(pricing, dict):
        return None
    out: dict[str, str] = {}
    for key in PRICING_KEYS:
        value = pricing.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        # Decimal, not float: a huge JSON integer must not raise OverflowError, and a
        # non-finite rate (Infinity, NaN, or past float range) is no row (Prism c-61c5c01d036c6b97).
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return None
        if not number.is_finite() or number < 0 or not math.isfinite(float(number)):
            return None
        out[key] = str(value)
    return out if "input" in out and "output" in out else None


#: Hermes-side picker alias of a Codex id; it shares its base id's row for family, efforts,
#: lane windows and speed tiers (pricing and the API context keep their exact-id lookup).
_PICKER_ALIAS_SUFFIX = "-900k"


def _meta_row_or_base(model: Optional[str]) -> Optional[dict]:
    row = _meta_row(model)
    if row is None and isinstance(model, str) and model.strip().lower().endswith(_PICKER_ALIAS_SUFFIX):
        row = _meta_row(model.strip()[: -len(_PICKER_ALIAS_SUFFIX)])
    return row


def registry_family(model: Optional[str]) -> Optional[str]:
    """The row's ``family`` (lower-cased), else None. A ``-900k`` alias reads its base id's row."""
    row = _meta_row_or_base(model)
    family = row.get("family") if row else None
    return family.strip().lower() if isinstance(family, str) and family.strip() else None


def registry_efforts(model: Optional[str]) -> Optional[tuple[str, ...]]:
    """The row's ``efforts`` list as given (lower-cased strings), else None. The caller drops the
    levels it does not know; an empty or malformed list is None."""
    row = _meta_row_or_base(model)
    efforts = row.get("efforts") if row else None
    if not isinstance(efforts, list):
        return None
    out = tuple(e.strip().lower() for e in efforts if isinstance(e, str) and e.strip())
    return out or None


def registry_default_effort(model: Optional[str]) -> Optional[str]:
    """The row's ``default_effort`` (lower-cased), else None."""
    row = _meta_row_or_base(model)
    value = row.get("default_effort") if row else None
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def registry_lane_context(model: Optional[str], lane: str) -> dict[str, int]:
    """``{"advertised": int, "verified": int}`` (each optional) from the row's ``lane_context[lane]``.
    Non-positive or non-integer values are dropped; no row is ``{}``."""
    row = _meta_row_or_base(model)
    lanes = row.get("lane_context") if row else None
    entry = lanes.get(lane) if isinstance(lanes, dict) else None
    if not isinstance(entry, dict):
        return {}
    return {
        key: value for key in ("advertised", "verified")
        if isinstance(value := entry.get(key), int) and not isinstance(value, bool) and value > 0
    }


def registry_speed_tiers(model: Optional[str]) -> Optional[frozenset[str]]:
    """The row's ``speed_tiers`` (lower-cased), else None. A row that lists ``[]`` is an empty set:
    the id has no fast tier; a non-empty list with no usable string is None (built-in tables)."""
    row = _meta_row_or_base(model)
    tiers = row.get("speed_tiers") if row else None
    if not isinstance(tiers, list):
        return None
    out = frozenset(t.strip().lower() for t in tiers if isinstance(t, str) and t.strip())
    return out if out or not tiers else None  # ``[]`` opts out; a list with no usable word is unreadable


__all__ = [
    "CATALOG_TTL_SECONDS",
    "PRICING_KEYS",
    "model_meta_view",
    "registry_context_length",
    "registry_default_effort",
    "registry_efforts",
    "registry_family",
    "registry_lane_context",
    "registry_pricing",
    "registry_pricing_tier",
    "registry_speed_tiers",
    "slot_canonicalise",
    "slot_resolve",
    "slot_store_note",
    "slot_view",
    "ModelResolution",
    "UnknownModel",
    "catalog_for",
    "clear_catalog_memo",
    "invalid_pin_reason",
    "require",
    "resolve",
    "retired_resolve",
    "retired_rewrite",
]
