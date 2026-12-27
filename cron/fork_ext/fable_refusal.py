"""A cron run never runs on a flagship model (Fable, Mythos, Astra), as primary or as fallback (owner rulings
2026-12-22: Fable t_b91d9547, Mythos and Astra t_3aba59ec). The families are ``model_policy.FLAGSHIP_MODEL_SUBSTRINGS``,
the one list the hermes-home cron lint reads too; the next flagship is one word there.

2026-12-21 19:24: review-disposition-failsafe pinned claude-dtlr/claude-opus-5-5 and declared no fallback. Its
chain came from the main config, whose claude-dtlr entries start with Fable, so a 503 on Opus ran the job on Fable.

``admit`` is called once per run, on the whole route (primary model + fallback chain), before anything resolves a
provider. Flagship steps are dropped; a flagship primary moves to the next step, or fails the run by name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from hermes_cli.model_policy import flagship_model_match

logger = logging.getLogger(__name__)

REASON = "crons never run on a flagship model"


class CronFlagshipRefused(RuntimeError):
    """The run's own model is a flagship."""


@dataclass
class CronRoute:
    chain: Optional[list]
    primary_refused: Optional[CronFlagshipRefused] = None
    refused: list[str] = field(default_factory=list)

    def failure_note(self) -> str:
        """Suffix for a failed run's error: the steps it was not allowed to take."""
        return f" [cron_flagship_refused: {', '.join(self.refused)}; {REASON}]" if self.refused else ""


def is_flagship(model: object) -> bool:
    """By name or slot. ``{}``: a kanban config that narrows the worker ban does not open crons."""
    return bool(flagship_model_match(str(model or ""), {}))


def admit(job_id: str, model: str, chain: Optional[list]) -> CronRoute:
    """The route this run may use. Raises :class:`CronFlagshipRefused` when no step is left."""
    kept: list = []
    refused: list[str] = []
    for entry in chain or []:
        if isinstance(entry, dict) and is_flagship(entry.get("model")):
            refused.append(f"{entry.get('provider')}/{entry.get('model')}")
        else:
            kept.append(entry)
    route = CronRoute(chain=(kept or None) if refused else chain, refused=refused)
    if is_flagship(model):
        refused.insert(0, str(model))
        route.primary_refused = CronFlagshipRefused(f"model {model} refused: {REASON}")
        if not kept:
            raise CronFlagshipRefused(
                f"model {model} refused: {REASON}, and the job has no other step to fall to. "
                f"Set one with `hermes cron edit {job_id} --model <name>`.")
    if refused:
        logger.warning("Job '%s': refused %s: %s", job_id, ", ".join(refused), REASON)
    return route


def admission_error(job: dict) -> Optional[str]:
    """Why a job about to be stored would be refused at its first run, or None. Told at create and update time, so
    the caller learns it in the same turn (t_ca7c591a: a chat promised a time, and the run was refused at that time).
    The model is the one a run would resolve now, so a job without its own is checked on the default it inherits."""
    if job.get("no_agent") or not job.get("enabled", True):
        return None
    from cron.jobs import _apply_a_lane_default_fallback
    from cron.scheduler import _job_fallback_chain, _load_cron_job_config  # the scheduler imports this module
    job_id = str(job.get("id") or "new")
    try:
        config = _load_cron_job_config(job, job_id, str(job.get("name") or job_id))
    except RuntimeError:  # no model is configured at all: not a flagship, and the run says so
        return None
    if not is_flagship(config.model):
        return None
    if not job.get("id"):  # create_job gives a new A-lane job this chain, in place of the global one
        job = dict(job)
        _apply_a_lane_default_fallback(job)
    try:
        admit(job_id, config.model, _job_fallback_chain(job, config.cfg))
    except CronFlagshipRefused:
        return (f"Model '{config.model}' cannot run this job: {REASON}, and the job has no other model to fall back to. "
                "Nothing was saved. Pass a model that is not a flagship; 'auto' means this session's own model.")
    return None
