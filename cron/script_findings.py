"""The FINDINGS a no_agent script printed, and the "same error" key built from them (t_c7381202).

House scripts that exit 1 with a report often open with a routine status line and print the
actual finding further down, as a marker line plus items::

    bump: pin 8957e5f8 browsers main 8957e5f8 (no open PR) -> none      <- routine
    ...
    browsers-pin-follow: FINDINGS                                        <- marker (block form)
      - studio install deferred by an open lease                         <- item

or inline: ``host-lanes-drift: FINDINGS: ace-ai:K37, ace-media:K1``. Quoting line 1 as the cause
sent a reader after a healthy monitor, and keying "same error" on the whole output (or its first
200 chars) either split one finding across runs whose status lines changed or merged different
findings that shared a status line. Output without a marker is left to the callers' old rules.
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

from cron import run_outcome
from cron.run_outcome import RunOutcome

# "<who>: FINDINGS", "FINDINGS:", "x: FINDINGS: a, b". Uppercase word only, so prose such as
# "1 finding(s)" or "NEW FINDINGS (2 class(es), listed above)" (no items here) is not a marker.
_MARKER_RE = re.compile(r"^(?P<head>(?:.*?:\s*)?FINDINGS)\s*(?::\s*(?P<inline>.*))?$")
_ITEM_RE = re.compile(r"^(?:\s+\S|\s*[-•*·]\s+\S)")
_BULLET_RE = re.compile(r"^\s*[-•*·]\s+")


def script_exit(error: Optional[str], outcome: Optional[RunOutcome] = None) -> Optional[RunOutcome]:
    """How the script ended, when ERROR is the runner's report of its nonzero exit; else None.

    ``outcome``: the recorded outcome of the run ERROR came from; without one ERROR is parsed. ERROR is
    checked first even so: a run can fail for another reason after its script ended (a crash while
    delivering, a shutdown), and that error is not about the exit code."""
    said = run_outcome.from_row(None, error)
    if said is None or said.exit_code is None:
        return None
    # A code-skew drain names an exit code too, but its text was never read as an exit.
    if not (error or "").startswith(run_outcome.sentence(RunOutcome("failed", said.exit_code))):
        return None
    ended = outcome or said
    return ended if ended.exit_code else None


def _sections(error: str) -> dict:
    out: dict = {"head": [], "stderr": [], "stdout": []}
    cur = "head"
    for ln in (error or "").splitlines()[1:]:
        if ln in ("stdout:", "stderr:"):
            cur = ln[:-1]
            continue
        out[cur].append(ln)
    return out


def findings_in_lines(lines) -> Optional[tuple]:
    """``(text, n_lines)`` for the first FINDINGS marker in LINES and its items, else None.

    TEXT is one line: ``<marker>: <item>; <item>`` (block form) or the marker line as printed
    (inline form). N_LINES is how many non-empty input lines it consumed."""
    lines = list(lines)
    for i, raw in enumerate(lines):
        m = _MARKER_RE.match(raw.strip())
        if not m:
            continue
        inline = (m.group("inline") or "").strip()
        if inline:
            return re.sub(r"\s+", " ", raw.strip()), 1
        items = []
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                continue
            if not _ITEM_RE.match(nxt):
                break
            items.append(_BULLET_RE.sub("", nxt).strip())
        if items:
            text = f"{m.group('head').strip()}: " + "; ".join(items)
            return re.sub(r"\s+", " ", text), 1 + len(items)
    return None


def script_findings(error: Optional[str], outcome: Optional[RunOutcome] = None) -> Optional[str]:
    """The finding text of a ``script_exit`` error (stdout first, then stderr)."""
    if not error or script_exit(error, outcome) is None:
        return None
    sec = _sections(error)
    for name in ("stdout", "stderr"):
        hit = findings_in_lines(sec[name])
        if hit:
            return hit[0]
    return None


def _stderr_tail_fingerprint(error: str) -> Optional[str]:
    """12-hex fingerprint of stderr's last non-empty line (incident normalising), else None."""
    tail = [ln for ln in _sections(error)["stderr"] if ln.strip()]
    if not tail:
        return None
    from cron.incidents import _normalize_error

    return hashlib.sha256(_normalize_error(tail[-1]).encode()).hexdigest()[:12]


def failure_key_parts(error: Optional[str], outcome: Optional[RunOutcome] = None) -> tuple:
    """``(body, stderr_tail)``: BODY is exit line + findings when the script printed FINDINGS, else
    the error unchanged; STDERR_TAIL is the fingerprint of stderr's last line beside a FINDINGS
    block (t_7597d9ad), else None. Kept apart so the incident signature can bound BODY and still
    sign the whole fingerprint (Prism 3fdd9cca7a72)."""
    found = script_findings(error, outcome)
    if found is None:
        return error, None
    return f"{error.splitlines()[0]}\n{found}", _stderr_tail_fingerprint(error)


def persisted_error(error: Optional[str], outcome: Optional[RunOutcome] = None) -> Optional[str]:
    """ERROR as jobs.json stores it: upstream's scrubbed, bounded text (cron/jobs_error_text.py). The
    bound cuts from the end and the runner prints stderr first, so a long output would lose the
    FINDINGS its ``failure_key`` is built from; such an error is condensed to exit line, last stderr
    line and findings before the bound is applied. Idempotent."""
    from cron.jobs_error_text import MAX_PERSISTED_ERROR_CHARS, sanitize_persisted_error

    if error and len(error) > MAX_PERSISTED_ERROR_CHARS:
        found = script_findings(error, outcome)
        if found is not None:
            tail = [ln for ln in _sections(error)["stderr"] if ln.strip()][-1:]
            # Findings first: they are the diagnosis, and a long last stderr line must not cut them.
            error = "\n".join([error.splitlines()[0], "stdout:", found, *(["stderr:", *tail] if tail else [])])
    return sanitize_persisted_error(error)


def failure_key(error: Optional[str], outcome: Optional[RunOutcome] = None) -> Optional[str]:
    """What "the same error" compares: exit line + findings (+ a fingerprint of stderr's last line,
    so a new crash beside an unchanged finding is a new error, t_7597d9ad) when the script printed
    FINDINGS, else the error unchanged (byte equality, as before). Keyed on the persisted form, so a
    fresh error matches the scrubbed, bounded copy of itself in ``last_error``."""
    error = persisted_error(error, outcome)
    body, tail = failure_key_parts(error, outcome)
    return f"{body}\nstderr-tail:{tail}" if tail else body
