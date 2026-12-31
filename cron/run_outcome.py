"""How one script run of a cron job ended, as a typed record instead of a sentence (ontology A1, fault 8).

The script runner knows the exit code, both output streams and why a process died. It used to return only
``(ok, text)``, and later code read the exit code back out of the text. ``RunOutcome`` keeps the facts;
``sentence`` renders the text, byte for byte what the runner always wrote, because pages and incident
signatures are built from it.

Stored without any output text: ``outcome_kind`` / ``exit_code`` / ``cut_by`` on the execution row, and
``to_row`` as the job's run field ``last_outcome``, with ``at`` = the ``last_run_at`` of its run. A run that ran no
script (an agent job) has neither. Read the job's field through ``job_row`` / ``of_job``.

``scope`` carries the outcome of the run in progress from the runner to the two writers (``jobs.mark_job_run``,
``executions.finish_execution``), whose callers pass only ``(success, error)``.

Standard library only.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Optional

KINDS = ("ok", "findings", "deferred", "failed", "timed_out", "cut_off", "not_started", "cancelled")
CUT_BY = ("shutdown", "code_skew", "owner_lost")
ROW_VERSION = 1

# hermes-home scripts/lib/cron_exit_contract.py: 76 = the job did not run (host in its other OS, outside its window).
DEFERRED_RC = 76
# Never a finding, whatever the row declares: success, a Python traceback, "blind", and deferred.
_NEVER_FINDINGS = frozenset({0, 1, 2, DEFERRED_RC})
_TRACEBACK = "Traceback (most recent call last)"

_SHUTDOWN_LINE = "Killed by gateway shutdown mid-run; eligible for one re-fire after restart."
_SKEW_HEAD = "Script interrupted by the cron script runner's code-skew drain"
_OWNER_LOST_REASON = "cron fire ownership was lost"  # cancellation.cancel_reason without a recorded reason


@dataclass(frozen=True)
class RunOutcome:
    """``exit_code``: negative = killed by that signal, None = no exit status of the script's own.
    ``refire``: the runner asked for one more run and cron accepts it. ``stdout``/``stderr``: already redacted,
    in memory only.
    ``cut_s``: a code-skew cut's run time, with the attempts cut in a row before it (``cron/skew_cuts.py``).
    ``detail``: the whole text when ``exit_code`` is None, else what follows the exit clause on its line."""

    kind: str
    exit_code: Optional[int] = None
    cut_by: Optional[str] = None  # only with kind "cut_off"
    refire: bool = False
    stdout: str = ""
    stderr: str = ""
    detail: str = ""
    cut_s: int = 0

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown run outcome kind {self.kind!r}")
        if not (self.cut_by in CUT_BY if self.kind == "cut_off" else self.cut_by is None):
            raise ValueError(f"cut_by {self.cut_by!r} does not fit run outcome kind {self.kind!r}")


def _is_findings(code: int, stdout: str, stderr: str, findings_rc: Any) -> bool:
    """The rule of ``jobs.is_declared_findings_exit``, read from the exit code itself."""
    declared = findings_rc if isinstance(findings_rc, list) else [findings_rc]
    codes = {c for c in declared if isinstance(c, int) and not isinstance(c, bool)} - _NEVER_FINDINGS
    return code > 0 and code in codes and _TRACEBACK not in stdout and _TRACEBACK not in stderr


def from_exit(code: int, stdout: str, stderr: str, *, findings_rc: Any) -> RunOutcome:
    """The outcome of a script that ended on its own. ``findings_rc``: the job row's declaration (int or list)."""
    if code == 0:
        kind = "ok"
    elif code == DEFERRED_RC:
        kind = "deferred"
    else:
        kind = "findings" if _is_findings(code, stdout, stderr, findings_rc) else "failed"
    return RunOutcome(kind, code, stdout=stdout, stderr=stderr)


def sentence(outcome: RunOutcome) -> str:
    """The text the runner returns: stdout of a clean run, else the error text."""
    if outcome.kind == "ok":
        return outcome.stdout
    if outcome.exit_code is None:
        return outcome.detail
    detail = f" {outcome.detail}" if outcome.detail else ""
    if outcome.cut_by == "code_skew":  # stdout was never quoted here
        lines = [f"{_SKEW_HEAD} (exit {outcome.exit_code}).{detail}"]
    else:
        lines = [f"Script exited with code {outcome.exit_code}{detail}"]
        if outcome.cut_by == "shutdown":
            lines.append(_SHUTDOWN_LINE)
    if outcome.stderr:
        lines.append(f"stderr:\n{outcome.stderr}")
    if outcome.stdout and outcome.cut_by != "code_skew":
        lines.append(f"stdout:\n{outcome.stdout}")
    return "\n".join(lines)


def to_row(outcome: RunOutcome) -> dict[str, Any]:
    """The stored form. Never output text."""
    row = {"v": ROW_VERSION, "kind": outcome.kind, "rc": outcome.exit_code, "cut_by": outcome.cut_by,
           "refire": outcome.refire}
    return {**row, "cut_s": outcome.cut_s} if outcome.cut_by == "code_skew" else row


_EXIT_RE = re.compile(r"Script exited with code (-?\d+)\b ?")
_SKEW_RE = re.compile(re.escape(_SKEW_HEAD) + r" \(exit (-?\d+)\)\. ?")
_FINDINGS_PREFIX = "findings: "  # executions.finish_execution puts it before a findings run's text


def _split_text(text: str) -> tuple[str, list[str], str, str]:
    """``(first line, other head lines, stdout, stderr)`` of a stored error text."""
    first, *rest = text.splitlines() or [""]
    parts: dict[str, list[str]] = {"head": [], "stdout": [], "stderr": []}
    current = "head"
    for line in rest:
        # stderr is written before stdout, so a "stderr:" line inside stdout is the script's own output.
        if (line == "stdout:" and current != "stdout") or (line == "stderr:" and current == "head"):
            current = line[:-1]
        else:
            parts[current].append(line)
    return first, parts["head"], "\n".join(parts["stdout"]), "\n".join(parts["stderr"])


def _from_text(error_text: Optional[str]) -> Optional[RunOutcome]:
    """The one parse of the sentence, for a run recorded before the row existed. The head of the text only:
    the same words further down are the script's own output. Without the job's ``findings_rc`` a findings exit
    is recognised only by the ledger's prefix."""
    text = error_text or ""
    declared = text.startswith(_FINDINGS_PREFIX)
    first, head, stdout, stderr = _split_text(text[len(_FINDINGS_PREFIX):] if declared else text)
    if m := _EXIT_RE.match(first):
        code, detail = int(m.group(1)), first[m.end():]
        if _SHUTDOWN_LINE in head:
            return RunOutcome("cut_off", code, "shutdown", True, stdout, stderr, detail)
        return replace(from_exit(code, stdout, stderr, findings_rc=code if declared else None), detail=detail)
    if m := _SKEW_RE.match(first):
        detail = first[m.end():]
        return RunOutcome("cut_off", int(m.group(1)), "code_skew", detail.startswith("It will re-run once"),
                          stdout, stderr, detail)
    if first.startswith("Script timed out after "):
        return RunOutcome("timed_out", detail=text)
    if first.startswith("Script cancelled: "):
        if first.endswith(_OWNER_LOST_REASON):
            return RunOutcome("cut_off", cut_by="owner_lost", detail=text)
        return RunOutcome("cancelled", detail=text)
    return None


def from_row(row: Any, error_text: Optional[str]) -> Optional[RunOutcome]:
    """The outcome of a recorded run; None = not a script outcome. A readable ``to_row`` dict decides what
    happened and ``error_text`` only supplies the text parts; without one the text is parsed."""
    text = error_text or ""
    if not isinstance(row, dict) or row.get("v") != ROW_VERSION:
        return _from_text(text)
    code = row.get("rc")
    try:
        known = RunOutcome(str(row.get("kind")), code, row.get("cut_by"), bool(row.get("refire")))
    except ValueError:
        return _from_text(text)
    if known.exit_code is None:
        return replace(known, detail=text)
    first, _head, stdout, stderr = _split_text(text.removeprefix(_FINDINGS_PREFIX))
    m = _EXIT_RE.match(first) or _SKEW_RE.match(first)
    return replace(known, stdout=stdout, stderr=stderr, detail=first[m.end():] if m else "")


def job_row(job: dict[str, Any]) -> Optional[dict[str, Any]]:
    """*job*'s ``last_outcome`` when it describes the job's last recorded run, else None. Code from before the
    field records a run and leaves the field as it was, so it can be about an earlier run."""
    row = job.get("last_outcome")
    if not isinstance(row, dict):
        return None
    if "at" in row:
        return row if row["at"] == job.get("last_run_at") else None
    # Written before rows carried ``at``: stale when the job's other fields contradict it.
    error = job.get("last_error")
    if (said := _from_text(error)) is not None:
        code = row.get("rc")
        stale = said.exit_code != code or (code is not None and said.cut_by != row.get("cut_by"))
    elif row.get("kind") == "ok":
        stale = job.get("last_status") == "error"
    else:
        stale = not error and job.get("last_status") in ("ok", "delivery_failed")
    return None if stale else row


def of_job(job: dict[str, Any]) -> Optional[RunOutcome]:
    """The outcome of *job*'s last recorded run; None = not a script outcome."""
    return from_row(job_row(job), job.get("last_error"))


# --- the run in progress ------------------------------------------------------------------------


class _Run:
    def __init__(self, job_id: str, execution_id: Optional[str]) -> None:
        self.job_id = str(job_id)
        self.execution_id = str(execution_id) if execution_id else None
        self.outcome: Optional[RunOutcome] = None


_run: ContextVar[Optional[_Run]] = ContextVar("cron_run_outcome", default=None)


@contextlib.contextmanager
def scope(job_id: str, execution_id: Optional[str] = None) -> Iterator[None]:
    """One run of ``job_id``: the outcome ``note``d inside is stored by this run's own two writes only."""
    token = _run.set(_Run(job_id, execution_id))
    try:
        yield
    finally:
        _run.reset(token)


def note(outcome: RunOutcome) -> None:
    """The runner's result for the run in progress (no-op outside a ``scope``)."""
    if (run := _run.get()) is not None:
        run.outcome = outcome


def note_shutdown_cut() -> None:
    """The run stopped because this process is going away. The runner saw only a cancel without a reason,
    which it reads as a lost claim."""
    run = _run.get()
    if run is not None and run.outcome is not None and run.outcome.cut_by == "owner_lost":
        run.outcome = replace(run.outcome, cut_by="shutdown")


def noted(job_id: Any) -> Optional[RunOutcome]:
    """What the runner ``note``d for the run in progress, when that is a run of ``job_id``."""
    run = _run.get()
    return run.outcome if run is not None and run.job_id == str(job_id) else None


def stamp_job(job: dict[str, Any]) -> None:
    """Set ``last_outcome`` for the run being recorded on ``job``, whose ``last_run_at`` is already this run's;
    a run without one clears the previous."""
    if (outcome := noted(job.get("id"))) is not None:
        job["last_outcome"] = {**to_row(outcome), "at": job.get("last_run_at")}
    else:
        job.pop("last_outcome", None)


def execution_columns(execution_id: str) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """``(outcome_kind, exit_code, cut_by)`` for that execution's row."""
    run = _run.get()
    if run is None or run.outcome is None or run.execution_id != str(execution_id):
        return None, None, None
    return run.outcome.kind, run.outcome.exit_code, run.outcome.cut_by
