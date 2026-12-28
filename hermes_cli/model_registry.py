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

import functools
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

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
    # Share the parser's lane boundary, not its normalization or slot lookup:
    # catalog and wire ids must retain case, window suffix and malformed input.
    from hermes_cli.model_ref import _split_lane

    given = provider.lower()
    prefix, rest = _split_lane(model_id, given)
    return rest if prefix and prefix == given and rest else model_id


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


def routing_lanes_for(model: Optional[str], config: Optional[dict] = None) -> tuple[str, ...]:
    """Lanes the routing config names for ``model``: every ``model_aliases`` / ``model.aliases``
    entry whose target (a slot resolves to its id) is ``model``. ``config`` is the profile config
    to read (default: the active profile's, read now). Sorted, no duplicates."""
    bare = _split_prefixed(str(model or "").strip())[1].lower()
    if not bare:
        return ()
    from hermes_cli.model_switch import _load_direct_aliases

    aliases, _ok = _load_direct_aliases(config)
    lanes = set()
    for alias in aliases.values():
        lane = str(getattr(alias, "provider", "") or "").strip().lower()
        if not lane or lane in ("custom", "auto") or getattr(alias, "base_url", ""):
            continue
        target = str(slot_resolve(str(alias.model or "").strip())[0] or "")
        if _split_prefixed(target)[1].lower() == bare:
            lanes.add(lane)
    return tuple(sorted(lanes))


def unpinned_lane_refusal(model: Optional[str], lane: Optional[str], *, config: Optional[dict] = None) -> Optional[str]:
    """Refusal text for a model named WITHOUT a provider that would run on ``lane``, else ``None``.

    Refused only when all hold: ``lane`` is not shown to serve the model (its list is readable and
    lacks it, or cannot be read); the routing config (``model.aliases`` / ``model_aliases``, slots
    resolved; ``config`` default: the active profile's, read now) does not name ``lane`` for it;
    and at least one other lane the routing config names has a readable list containing it. The
    text names the model, ``lane`` and those lanes. It never picks a lane (t_91d3ca1d:
    ``gpt-6.2-sol`` on claude-alr died as a false context-length error). A spelling the runtime
    normalizes later (``claude-sonnet-4.6``) is compared as given. delegate_task does not call it
    when delegation.base_url is set, with credentials_cfg, or on a recovery replay: those paths
    are not covered.
    """
    model = str(model or "").strip()
    lane = str(lane or "").strip().lower()
    if not model or not lane:
        return None
    # A slot name (``sol``) is checked as its current id (Prism d0bf9d95e728).
    model = str(slot_resolve(model)[0] or model)
    verdict = resolve(lane, model, resolve_aliases=False)
    if verdict.ok and verdict.reason != "unverifiable":
        return None
    routed = routing_lanes_for(model, config)
    if lane in routed:
        return None
    serving = [o for o in routed if resolve(o, model, resolve_aliases=False).reason == "known"]
    if not serving:
        return None
    why = (f"{lane}'s model list cannot be read" if verdict.ok
           else f"{model} is not on {lane}'s model list")
    return (
        f"{why}. No provider was given, so {model} would run on {lane}; lanes that list it: "
        f"[{', '.join(serving)}]. Pass provider=<lane>."
    )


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


@functools.lru_cache(maxsize=32)
def _view_path(root: Path, filename: str) -> Path:
    """Joined once per root: a card's flagship check reads two views, and joining costs as much as the stat."""
    return root / "config" / filename


def _cached_view(filename: str, parse: Callable[[Any], Any], empty: Any, root: Optional[Path] = None) -> Any:
    """``parse(json)`` of ``<root>/config/<filename>``, stat-cached (see ``_view_memo``). ``root`` is for a
    caller that already has the default root.

    A missing file means ``empty`` (fail open); a file that cannot be read or parsed (a
    checkout rewriting it mid-read) keeps the last good parse.
    """
    hit = None
    try:
        import json
        from hermes_constants import get_default_hermes_root

        path = _view_path(root or get_default_hermes_root(), filename)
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


def slot_store_note(requested: Optional[str], stored: Optional[str],
                    keep: str = "--force-model <reason>") -> Optional[str]:
    """The confirmation line for a writer whose store rewrote ``requested`` to the slot
    ``stored`` (:func:`slot_canonicalise` ran below the caller), else None. ``keep`` is what the
    reader of the line can use to keep the id: a flag of the CLI verb that printed it, or, from a
    tool, the tool's own field or a full CLI command."""
    if not isinstance(requested, str) or not isinstance(stored, str) or stored == requested.strip():
        return None
    resolved, slot = slot_resolve(stored)
    return (f"stored as slot {slot}, currently id {resolved}"
            f" ({keep} keeps the literal id)") if slot else None


#: ``home root -> {row key: tier}``, the last tiers read well. Unlike ``_view_memo`` a missing or misshapen file
#: leaves it: a bad registry must not lift a ban (t_e2ff2e1c).
_tier_memo: dict[str, dict[str, str]] = {}


def _remember_tiers(table: Any) -> None:
    """Record the tier of each row in ``_tier_memo``. A row whose tier cannot be read keeps its last one; a
    ``table`` with no rows changes nothing."""
    from hermes_constants import get_default_hermes_root

    if not isinstance(table, dict) or not table:
        return
    root = str(get_default_hermes_root())
    last, tiers = _tier_memo.get(root, {}), {}
    for key, row in table.items():
        key = key.strip().lower()
        if isinstance(row, dict) and "tier" not in row:
            continue
        tier = row["tier"] if isinstance(row, dict) else None
        if isinstance(tier, str) and tier.strip():
            tiers[key] = tier.strip().lower()
        elif key in last:
            tiers[key] = last[key]
    _tier_memo[root] = tiers


def _parse_meta_view(data: Any) -> dict[str, dict]:
    table = data.get("models") if isinstance(data, dict) else None
    _remember_tiers(table)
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
    """The registry row of ``model`` (a slot resolves first), or None. A built-in id has no row: the
    built-in tables answer for it alone (:func:`agent.model_identity.model_identity`, t_856b2f96)."""
    from agent.model_identity import model_identity

    return model_identity(model).row


def registry_context_length(model: Optional[str]) -> Optional[int]:
    """The registry's context window for ``model`` (a slot resolves first), else None."""
    row = _meta_row(model)
    ctx = row.get("context") if row else None
    return ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None


#: registry pricing keys (USD per million tokens); ``input`` and ``output`` are required.
PRICING_KEYS = ("input", "output", "cache_read", "cache_write")
#: ``pricing.tiers``: ``[{above_input_tokens, input, output[, cache_read, cache_write]}]`` (hermes-home
#: ``model-registry.py``). The runtime prices one tier: above the threshold its rates replace the base rates for
#: the whole request, as a built-in tiered entry does (``agent.usage_pricing.estimate_usage_cost``).
PRICING_TIERS_KEY = "tiers"
TIER_THRESHOLD_KEY = "above_input_tokens"

#: (model, reason) pairs already logged, so an invalid row price logs one line per process, not one per turn.
_pricing_logged: set[tuple[str, str]] = set()


def _rates(block: Any) -> Optional[dict[str, str]]:
    """The PRICING_KEYS of ``block`` as decimal strings, or None when ``input`` or ``output`` is missing or any
    rate present is not a non-negative finite number. An omitted optional rate is fine; an explicit null is not."""
    if not isinstance(block, dict):
        return None
    out: dict[str, str] = {}
    for key in PRICING_KEYS:
        if key not in block:
            continue
        value = block[key]
        if value is None:
            return None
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


def _ignore_pricing(model: Optional[str], reason: str) -> None:
    key = (str(model), reason)
    if key not in _pricing_logged:
        _pricing_logged.add(key)
        logger.warning("model registry: ignoring the pricing row of %s: %s", model, reason)
    return None


def registry_pricing(model: Optional[str]) -> Optional[dict[str, str]]:
    """``{input, output[, cache_read, cache_write]}`` USD per million tokens as decimal strings,
    from the registry view, else None (also None when ``input`` or ``output`` is missing or any
    rate is not a non-negative number).

    A valid ``pricing.tiers`` of one tier adds ``tier_threshold_tokens`` and ``<rate>_above`` keys. An invalid
    price (base or tier, including an explicit null ``pricing``, ``tiers`` or rate) is ignored whole with one log
    line: never base rates without the tier the row names. Omitted optional rates and ``tiers: []`` are valid.
    """
    row = _meta_row(model)
    if not row or "pricing" not in row:
        return None
    pricing = row["pricing"]
    out = _rates(pricing)
    if out is None:
        return _ignore_pricing(model, "no valid input and output rates (an explicit null rate is invalid)")
    if PRICING_TIERS_KEY not in pricing or pricing[PRICING_TIERS_KEY] == []:
        return out
    tiers = pricing[PRICING_TIERS_KEY]
    if not isinstance(tiers, list) or len(tiers) != 1:
        return _ignore_pricing(model, "pricing.tiers must be a list of at most one tier")
    tier = tiers[0]
    above = _rates(tier)
    threshold = tier.get(TIER_THRESHOLD_KEY) if isinstance(tier, dict) else None
    if above is None or isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
        return _ignore_pricing(model, "pricing.tiers[0] needs a positive above_input_tokens and valid rates")
    out["tier_threshold_tokens"] = str(threshold)
    out.update({f"{k}_above": v for k, v in above.items()})
    return out


#: Hermes-side picker alias of a Codex id; for ``family`` it reads its base id's row.
_PICKER_ALIAS_SUFFIX = "-900k"


def registry_family(model: Optional[str]) -> Optional[str]:
    """The row's ``family`` (lower-cased), else None. A ``-900k`` alias reads its base id's row."""
    row = _meta_row(model)
    if row is None and isinstance(model, str) and model.strip().lower().endswith(_PICKER_ALIAS_SUFFIX):
        row = _meta_row(model.strip()[: -len(_PICKER_ALIAS_SUFFIX)])
    family = row.get("family") if row else None
    return family.strip().lower() if isinstance(family, str) and family.strip() else None


def _provider_spellings(model: str, provider: Optional[str]) -> list[str]:
    """``model`` as ``provider`` sends it; without a provider, as each known provider would. ``glm-5.3`` is
    ``z-ai/glm-5.3`` on nvidia: the agent rewrites the id after the ban was checked."""
    from hermes_cli import models
    from hermes_cli.model_normalize import normalize_model_for_provider

    named = (provider or "").strip().lower()
    routes = {named} if named and named != "auto" else {models.normalize_provider(p) for p in models._KNOWN_PROVIDER_NAMES}
    return sorted({normalize_model_for_provider(model, route).lower() for route in routes})


def _tier_names(model: str, provider: Optional[str]) -> list[str]:
    """Every row key ``model`` may be listed under, the most specific first. A ``:`` splits off a provider only
    where ``/model`` does, else it starts the id's tag. Only the id is looked up, with and without it."""
    from agent.model_identity import _spellings
    from agent.model_metadata import strip_codex_context_variant_suffix
    from hermes_cli.models import parse_model_input

    ids: list[str] = []
    for given in dict.fromkeys((model, parse_model_input(model, "")[1].lower())):
        ids += [given] + [given[i + 1:] for i, char in enumerate(given) if char == "/"]
        ids += _provider_spellings(ids[-1], provider)
    names: list[str] = []
    for name in dict.fromkeys(ids):
        vendor, slash, last = name.rpartition("/")
        base, colon, tag = last.partition(":")
        bases = [*_spellings(base), strip_codex_context_variant_suffix(base)]
        names += [f"{vendor}{slash}{b}{end}" for end in (colon + tag, "") for b in bases]
    return names


#: ``bound home -> (state, {(model, provider): tier})``: :func:`registry_tier` runs for every candidate card of a
#: dispatcher tick, and spelling one name for every provider takes milliseconds. ``state`` is what the answers were
#: made from: the tiers read, the home's provider plugins and the provider tables. A change in any of them starts an
#: empty dict. Config decides only where a ``custom:<name>:`` prefix ends, so just those keys carry its version.
_tier_answers: dict[str, tuple[tuple, dict[tuple, Optional[str]]]] = {}
_TIER_ANSWERS_MAX = 1024


def registry_tier(model: Optional[str], provider: Optional[str] = None) -> Optional[str]:
    """The ``tier`` of the row of ``model``, a slot already resolved (:func:`slot_resolve`), else None.
    Remembered in ``_tier_answers``; the rules are in :func:`_read_tier`."""
    from hermes_cli import provider_seam
    from hermes_constants import get_default_hermes_root
    from providers import bound_registry_key

    root = get_default_hermes_root()
    _cached_view("model-meta.json", _parse_meta_view, {}, root)  # reads the file when it changed: updates _tier_memo
    rows = _tier_memo.get(str(root))
    if not rows or not isinstance(model, str) or not model.strip():
        return None
    name = model.strip().lower()
    key: tuple = (name, provider)
    if ":" in name:
        prefix = name.partition(":")[0].strip()
        provider_seam.refresh("typed", prefix or None)  # a plugin may publish this provider now, as when it is typed
        if prefix == "custom":
            from hermes_cli.config import _load_config_cache_sig, get_config_path

            key += (_load_config_cache_sig(get_config_path())[1],)
    home, plugins = bound_registry_key()
    state = (rows, plugins, provider_seam.current())
    seen = _tier_answers.get(home)
    if seen is None or seen[0] != state:
        seen = _tier_answers[home] = (state, {})
    answers = seen[1]
    if key in answers:
        return answers[key]
    if len(answers) >= _TIER_ANSWERS_MAX:
        answers.clear()
    answers[key] = tier = _read_tier(rows, name, provider)
    return tier


def _read_tier(rows: dict[str, str], model: str, provider: Optional[str]) -> Optional[str]:
    """The row's ``tier`` (lower-cased; ``flagship`` is the only one rendered), else None.

    Unlike the facts above, a BUILT-IN id's row counts: no built-in table holds a tier, so skipping the
    row would lift the ban on the day the id gets a built-in price. A ``lane/`` or ``provider:`` prefix may
    be there or not; the declared spellings of an id (dotted, dated, ``-900k``) and the id ``provider``
    turns it into (any provider when None) read its row. A ``:tag`` is a price plan of the
    same model, so it counts neither in ``model`` nor in a row key; when rows disagree, ``flagship`` wins.
    A view gone bad keeps the last tiers this process read (``_tier_memo``)."""
    from agent.model_identity import _CLAUDE_DOTTED_RE

    def undotted(name: str) -> str:  # a row key may be the dotted spelling too
        return _CLAUDE_DOTTED_RE.sub(r"\1-\2", name) if "claude-" in name else name

    names = set(map(undotted, _tier_names(model, provider)))
    found = [tier for key, tier in rows.items()
             if not names.isdisjoint((undotted(key), undotted(re.sub(r":[^/]*$", "", key))))]
    return "flagship" if "flagship" in found else next(iter(found), None)


__all__ = [
    "CATALOG_TTL_SECONDS",
    "PRICING_KEYS",
    "model_meta_view",
    "registry_context_length",
    "registry_family",
    "registry_pricing",
    "registry_tier",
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
    "routing_lanes_for",
    "unpinned_lane_refusal",
]
