"""A cron run never runs on Fable, as primary or as fallback (owner ruling 2026-12-22, t_b91d9547).

2026-12-21 19:24: review-disposition-failsafe pinned claude-dtlr/claude-opus-5-5 and declared no fallback. Its
chain came from the main config, whose claude-dtlr entries start with Fable, so a 503 on Opus ran the job on Fable.

``admit`` is called once per run, on the whole route (primary model + fallback chain), before anything resolves a
provider. Fable steps are dropped; a Fable primary moves to the next step, or fails the run by name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

REASON = "crons never run on Fable"


class CronFableRefused(RuntimeError):
    """The run's own model is Fable."""


@dataclass
class CronRoute:
    chain: Optional[list]
    primary_refused: Optional[CronFableRefused] = None
    refused: list[str] = field(default_factory=list)

    def failure_note(self) -> str:
        """Suffix for a failed run's error: the steps it was not allowed to take."""
        return f" [cron_fable_refused: {', '.join(self.refused)}; {REASON}]" if self.refused else ""


def is_fable(model: Any) -> bool:
    """True for any Fable id or slot. By name, so a retired, new or lane-only id (``fable-t``) counts too."""
    from hermes_cli.model_registry import slot_resolve

    name = str(model or "")
    return "fable" in name.lower() or "fable" in str(slot_resolve(name)[0] or "").lower()


def admit(job_id: str, model: str, chain: Optional[list]) -> CronRoute:
    """The route this run may use. Raises :class:`CronFableRefused` when no step is left."""
    kept: list = []
    refused: list[str] = []
    for entry in chain or []:
        if isinstance(entry, dict) and is_fable(entry.get("model")):
            refused.append(f"{entry.get('provider')}/{entry.get('model')}")
        else:
            kept.append(entry)
    route = CronRoute(chain=(kept or None) if refused else chain, refused=refused)
    if is_fable(model):
        refused.insert(0, str(model))
        route.primary_refused = CronFableRefused(f"model {model} refused: {REASON}")
        if not kept:
            raise CronFableRefused(
                f"model {model} refused: {REASON}, and the job has no other step to fall to. "
                f"Set one with `hermes cron edit {job_id} --model <name>`.")
    if refused:
        logger.warning("Job '%s': refused %s: %s", job_id, ", ".join(refused), REASON)
    return route
