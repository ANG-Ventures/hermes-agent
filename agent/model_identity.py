"""One answer to "is this model id built-in" (one-row rollout, design note t_c8bc2df3, PR1).

The registry view (``<root>/config/model-meta.json``, :func:`hermes_cli.model_registry.model_meta_view`)
lets a NEW id ship with no runtime release. It must never change an id the runtime already knows:
before this module each table read the row on its own and a row for ``claude-opus-5-5`` replaced its
built-in price and window.

:func:`model_identity` is the one place that decides. Every reader of a registry row goes through it:

- ``builtin`` -> the built-in tables only; ``row`` is None, so the row is never read.
- not ``builtin`` -> ``row`` is the id's registry row (or None), read once, so every fact in one call
  comes from the same snapshot of the view.

Built-in means the canonical id is an EXACT key of the union of the per-fact tables. A prefix or a
substring match (``gpt-6.2-astra-2027-01-01``, ``glm-5.3-cyber``) is not built-in, so a row still
decides that id's facts. Any exception while classifying returns ``builtin=True`` / ``row=None``: every
fact falls back to the built-in tables together.
"""
from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import Mapping, Optional

__all__ = ["ModelIdentity", "builtin_model_ids", "model_identity"]


@dataclass(frozen=True)
class ModelIdentity:
    #: The slot resolved, lane/vendor prefix dropped, lower-cased, then the declared spelling aliases.
    canonical: str
    #: ``canonical`` is an exact key of a built-in table; the registry row is then never read.
    builtin: bool
    #: The registry row for a non-built-in id, else None.
    row: Optional[Mapping]


@functools.lru_cache(maxsize=1)
def builtin_model_ids() -> frozenset[str]:
    """Every model key of the built-in per-fact tables (price, API and Codex window, Fast, effort family),
    lower-cased. Built once per process; the tables are module constants."""
    from agent.model_metadata import (
        _ANTHROPIC_FAST_MODE_MODELS,
        _CODEX_900K_ELIGIBLE_BASES,
        _CODEX_OAUTH_CONTEXT_FALLBACK,
        _CODEX_OAUTH_STALE_ADVERTISED_EXACT,
        _CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_EXACT,
        DEFAULT_CONTEXT_LENGTHS,
    )
    from agent.reasoning_effort import ASTRA_BASE_IDS, DAYBREAK_MODEL_IDS
    from agent.usage_pricing import _OFFICIAL_DOCS_PRICING
    from hermes_cli.fast_mode_contracts import FAST_MODE_CAPABILITY_CATALOG
    from hermes_cli.models_catalog_static import _OPENAI_ULTRAFAST_MODELS

    ids: set[str] = {model for _provider, model in _OFFICIAL_DOCS_PRICING}
    for table in (
        _CODEX_OAUTH_CONTEXT_FALLBACK, _CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_EXACT,
        _CODEX_OAUTH_STALE_ADVERTISED_EXACT, _CODEX_900K_ELIGIBLE_BASES, DEFAULT_CONTEXT_LENGTHS,
        _ANTHROPIC_FAST_MODE_MODELS, _OPENAI_ULTRAFAST_MODELS, ASTRA_BASE_IDS, DAYBREAK_MODEL_IDS,
    ):
        ids.update(table)
    for contract in FAST_MODE_CAPABILITY_CATALOG.values():
        ids.update(contract["models"])
    return frozenset(str(i).strip().lower() for i in ids if str(i).strip())


_ANTHROPIC_RELEASE_DATE_RE = re.compile(r"^(claude-.+)-\d{8}$")
_CLAUDE_DOTTED_RE = re.compile(r"(\d)\.(\d)")


def _spellings(bare: str) -> list[str]:
    """``bare`` then its declared spelling aliases, in order. No prefix or substring matching."""
    out = [bare]
    if bare.startswith("claude-"):
        hyphen = _CLAUDE_DOTTED_RE.sub(r"\1-\2", bare)  # claude-opus-5.5 -> claude-opus-5-5
        out.append(hyphen)
        dated = _ANTHROPIC_RELEASE_DATE_RE.match(hyphen)  # claude-haiku-4-5-20251001 -> claude-haiku-4-5
        if dated:
            out.append(dated.group(1))
    from agent.model_metadata import _CODEX_900K_SNAPSHOT_BASES, _CODEX_900K_SNAPSHOT_RE, _codex_variant_base

    base = _codex_variant_base(bare)  # a VALID -900k picker alias -> its base
    if base:
        out.append(base)
    for slug in (bare, base or ""):
        for snap in _CODEX_900K_SNAPSHOT_BASES:  # gpt-5.6-sol-2026-07-09 -> gpt-5.6-sol
            if slug.startswith(snap + "-") and _CODEX_900K_SNAPSHOT_RE.match(slug[len(snap) + 1:]):
                out.append(snap)
    return out


def model_identity(model: Optional[str]) -> ModelIdentity:
    """Classify ``model`` once: canonical id, built-in or not, and its registry row when not built-in.

    A slot name resolves first (``astra`` answers as the id the slot points at). Never raises: an error
    anywhere in here is ``builtin=True`` with no row, so every fact falls back to the built-in tables.
    """
    raw = model.strip() if isinstance(model, str) else ""
    try:
        if not raw:
            return ModelIdentity(canonical="", builtin=False, row=None)
        from hermes_cli.model_registry import _split_prefixed, model_meta_view, slot_resolve

        resolved = slot_resolve(raw)[0] or ""
        bare = resolved.strip().lower().rsplit("/", 1)[-1]
        known = builtin_model_ids()
        for spelling in _spellings(bare):
            if spelling in known:
                return ModelIdentity(canonical=spelling, builtin=True, row=None)
        view = model_meta_view()
        row = view.get(resolved.lower()) or view.get(_split_prefixed(resolved)[1].lower())
        return ModelIdentity(canonical=bare, builtin=False, row=row if isinstance(row, Mapping) else None)
    except Exception:
        return ModelIdentity(canonical=raw.lower(), builtin=True, row=None)
