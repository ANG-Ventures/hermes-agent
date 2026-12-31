"""Blackbox plugin — shared data contract.

This module defines the TurnRecord dataclass and the canonical field set that
every other blackbox module (store, cost, card, commands, hooks) builds to.
Workers MUST import from here rather than redefining the shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import logging
from typing import Any, Dict, List, Optional


logger = logging.getLogger(__name__)


@dataclass
class TurnRecord:
    """One conversational turn's telemetry (or one subagent run)."""
    turn_id: str                                   # "turn_" + ULID
    parent_turn_id: Optional[str] = None           # set for subagents; None at top level
    is_subagent: bool = False
    depth: Optional[int] = None                    # 0=parent, 1=child, 2=grandchild, ...
    ts_start: float = 0.0
    ts_end: float = 0.0
    profile: str = ""                              # agent identity, e.g. "aegis"
    provider: str = ""
    model: str = ""
    platform: str = ""
    chat_id: str = ""
    chat_name: str = ""
    api_calls: int = 0
    tools: List[str] = field(default_factory=list)  # ["exec","exec","read"]
    input_tokens: int = 0
    output_tokens: int = 0
    # UNKNOWN != 0. True when the provider explicitly declined to measure this
    # turn's output (null count + discriminator flag — see
    # agent.usage_pricing.CanonicalUsage.output_tokens_unknown). ``output_tokens``
    # stays an int for arithmetic; renderers MUST consult this flag and show
    # "unknown" rather than presenting the 0 as a measurement.
    output_tokens_unknown: bool = False
    input_tokens_unknown: bool = False
    cache_read_tokens_unknown: bool = False
    cache_write_tokens_unknown: bool = False
    usage_unknown: bool = False
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    idle_compaction_fired: Optional[bool] = None
    compaction_tokens_before: Optional[int] = None
    compaction_tokens_after: Optional[int] = None
    compaction_cost_usd: Optional[float] = None
    reasoning_tokens: int = 0
    # Reasoning EFFORT the turn ran at (``xhigh``/``medium``/...; ``none`` when
    # reasoning was disabled) — distinct from ``reasoning_tokens`` above. The
    # resolved label the runtime footer printed, taken from the live agent
    # config at turn end (session ``/reasoning`` override included), never the
    # config default. None on rows that predate the column or whose turn
    # carried no reasoning config at all.
    reasoning_effort: Optional[str] = None
    context_used: int = 0
    context_length: int = 0
    # Last-call cache split — decomposes the context WINDOW (occupancy), as
    # opposed to the cache_*_tokens above which are whole-turn billing sums.
    # These three sum to the final call's prompt_tokens == context_used.
    # Nullable in the store (old rows predate the columns → None).
    last_cache_read_tokens: Optional[int] = None
    last_cache_write_tokens: Optional[int] = None
    last_uncached_tokens: Optional[int] = None
    # Discriminator for the three columns ABOVE and for ``context_used`` — all
    # four describe the FINAL call only. The turn-level ``*_unknown`` flags are
    # absorbing (`any()` across every call, agent/turn_finalizer.py), so they
    # cannot answer "was the last call measured?": a 5-call turn whose call #2
    # returned no usage sets them even when the final call is fully measured.
    # Renderers of last-call data must gate on THIS flag (r6 finding 9).
    last_call_prompt_unknown: bool = False
    # Context-size correction (t_5918f6f7): NULL unless the final call carries
    # the relay's usage_invariant_violation. Written by the store's
    # _refresh_context_invariant (never by the turn upsert); insert_turn copies
    # it back onto the record so the spend card renders the corrected size.
    corrected_context_used: Optional[int] = None
    # Request composition of the FINAL call (char/4 fixed vs non-fixed buckets).
    # Distinct from the cache split above: this decomposes the request PAYLOAD
    # by source (system / tool schemas / history / tool results / tool args),
    # not by cache state. Nullable: old rows / blackbox-pre-composition → None.
    comp_sys_tokens: Optional[int] = None
    comp_tool_schema_tokens: Optional[int] = None
    comp_history_tokens: Optional[int] = None
    comp_history_message_count: Optional[int] = None
    comp_tool_result_tokens: Optional[int] = None
    comp_tool_arg_tokens: Optional[int] = None
    comp_tool_result_count: Optional[int] = None
    # System-prompt sub-split (identity/rules vs skill-index catalog) and the
    # per-message wire-framing estimate. comp_skills_tokens is a subset of
    # comp_sys_tokens; comp_framing_tokens is part of the non-fixed subtotal.
    comp_skills_tokens: Optional[int] = None
    comp_skills_count: Optional[int] = None
    comp_framing_tokens: Optional[int] = None
    # Per-call composition history JSON. OLD rows contain a list of composition
    # dicts. NEW rows contain {composition, output_tokens, reasoning_tokens} so
    # finished/unfinished output can be derived without a schema migration.
    comp_calls_json: Optional[str] = None
    cost_usd: Optional[float] = None
    cost_status: str = "unknown"                   # actual|estimated|included|unknown|partial
    # Per-class cost breakdown (SPEC-C). Sum to cost_usd for a cleanly-priced
    # turn; all None for partial/unknown (the split is withheld, D-9). Persisted
    # as REAL columns so tokens.ace can show WHY a turn cost what it did.
    cost_uncached_usd: Optional[float] = None
    cost_cache_read_usd: Optional[float] = None
    cost_cache_write_usd: Optional[float] = None
    cost_output_usd: Optional[float] = None
    interrupted: bool = False
    alerted: bool = False
    user_text: str = ""
    final_text: str = ""
    # CLI correlation (Phase 3: ccusage ↔ Hermes correlation).
    # Populated only for turns that spawn a CLI subprocess (Codex, Claude Code, etc.).
    # Enables deduplication: ccusage records with this invocation_id are already
    # counted in turns.db and should not be double-counted in the ccusage panel.
    cli_invocation_id: Optional[str] = None
    # Terminal-error marker: the turn_exit_reason of a turn that ended FAILED
    # (fallback chain exhausted, raised); None for a turn that ended normally.
    terminal_error: Optional[str] = None
    # Which box ran this turn's terminal/file tools (t_c9fc6c9f): the pool host
    # name of a spilled kanban worker (``KANBAN_WORKER_PLACEMENT``), or
    # ``studio-local`` for a worker that runs on the dispatcher host. None for a
    # turn that is not a dispatcher-owned kanban worker's.
    placement_host: Optional[str] = None
    # Model slot the turn asked for (``sol``, ``cpa/sol``; t_5c87d313): ``model`` above is the id it
    # resolved to and is what the turn is priced by. ``''`` when a literal id was asked for; None
    # on rows written before the column existed.
    model_slot: Optional[str] = None
    # How a delegated subagent got its parent's context (t_8e5ac5a5): ``fork`` (the parent's exact
    # request prefix) or ``none`` (a fresh child on its brief; t_cbd87e59 deleted the history fold).
    # None for a turn that is not a delegated child.
    inherit_route: Optional[str] = None
    # The route the child ASKED for (t_81c46ea5): ``fork`` | ``none``; None when not a delegated child.
    inherit_route_requested: Optional[str] = None
    # A fork child's parent call at the fork (fork_floor.parent_facts), persisted as turns.fork_parent_json.
    fork_parent: Optional[Dict[str, Any]] = None
    # Dollar receipts of the turn's claude-duet/duet calls (agent/duet_receipt.py, t_2fd76742), persisted as
    # turns.cost_receipts_json; None for every other route.
    cost_receipts: Optional[List[Dict[str, Any]]] = None
    # The agent's session. Stored only for a turn id that does not name it (store._session_of_turn).
    session_id: Optional[str] = None
    # Not persisted on the main row — written to the side table:
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)  # {name,args_preview,result_preview}

    @property
    def latency_s(self) -> float:
        return max(0.0, self.ts_end - self.ts_start)

    def to_row(self) -> Dict[str, Any]:
        """Dict for the `turns` table (excludes tool_calls side-table data)."""
        d = asdict(self)
        d.pop("tool_calls", None)
        return d


def _normalize_call(entry):
    # NEW shape: {"composition": {...}, "output_tokens": int, "reasoning_tokens": int}.
    # The NEW comprehension always writes top-level "output_tokens" (even when 0),
    # so its presence is a total, unambiguous OLD/NEW discriminator. Do NOT compound
    # it with "composition"/"fixed_tokens" tests.
    if isinstance(entry, dict) and "output_tokens" in entry:
        return entry.get("composition"), entry.get("output_tokens"), entry.get("reasoning_tokens")
    # OLD shape: the entry IS the composition dict (or None) → no per-call output known.
    return entry, None, None


def turn_output_split(comp_calls, output_billed, *, turn_id: str | None = None):
    """Return (finished, unfinished) or (None, None) if the split is unknown."""
    if not comp_calls:
        return (None, None)
    per_call = [_normalize_call(e) for e in comp_calls]
    outs = [o for (_c, o, _r) in per_call]
    if any(o is None for o in outs):
        return (None, None)
    try:
        int_outs = []
        for o in outs:
            if o is None:
                return (None, None)
            int_outs.append(int(o))
        billed = int(output_billed or 0)
    except (TypeError, ValueError):
        return (None, None)
    finished = int_outs[-1]
    if billed < finished:
        logger.warning(
            "blackbox output split clamp turn_id=%s output_billed=%s finished=%s",
            turn_id or "",
            billed,
            finished,
        )
    unfinished = max(0, billed - finished)
    return (finished, unfinished)


def tools_summary(tools: List[str]) -> str:
    """Render ["exec","exec","exec","read"] -> "exec×3, read" preserving order."""
    if not tools:
        return "none"
    out: List[str] = []
    counts: Dict[str, int] = {}
    order: List[str] = []
    for t in tools:
        if t not in counts:
            order.append(t)
        counts[t] = counts.get(t, 0) + 1
    for t in order:
        out.append(f"{t}×{counts[t]}" if counts[t] > 1 else t)
    return ", ".join(out)


def effective_context_used(rec: Any) -> tuple[int, int | None]:
    """(context size to display, raw context_used when it was corrected else None).

    One callable for every context-occupancy reader (``/context``, the spend
    card): a stored ``corrected_context_used`` (set only when the final call
    carries the relay's usage_invariant_violation, claude-bpx#397) wins. A raw
    value over ``context_length`` alone is left as is: context_length can be
    the harness's configured length rather than the model window (t_5918f6f7).
    """
    get = rec.get if isinstance(rec, dict) else (lambda k, d=None: getattr(rec, k, d))
    raw = int(get("context_used", 0) or 0)
    corrected = get("corrected_context_used", None)
    if corrected is not None:
        return int(corrected), raw
    return raw, None
