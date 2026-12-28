"""An operator's ``hermes kanban complete`` is refused while a follow-up of the card's last handback has no card and no
reason (t_0dd59243). The rule, its cutoff and its text are hermes-home's ``scripts/lib/close_receipts.py``, which the
automatic closers ask too. Never asked of a worker (he may not create cards), a cron script (the closers ask for
themselves) or a caller whose operator name is unproven (his comment would not count as an answer).

Switch: ``close_followups`` in ``config/landing-policy.json``. Fail-open: a missing, broken or slow script holds nothing.
"""
from __future__ import annotations

import logging
import subprocess
import sys
from typing import Optional

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_identity import is_operator_label
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)
TIMEOUT_S = 2.0


def refusal(task_id: str, author: str) -> Optional[str]:
    """The text to print instead of closing ``task_id``, or None. ``author``: the caller's verified name."""
    if (kb.landing_policy_knob("close_followups") != "on" or not is_operator_label(author)
            or kb.classify_create_origin() in (kb.CREATE_ORIGIN_WORKER, kb.CREATE_ORIGIN_CRON)):
        return None
    script = get_default_hermes_root() / "scripts" / "lib" / "close_receipts.py"
    argv = [sys.executable, str(script), "check", "--db", str(kb.kanban_db_path()), task_id]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                              timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("follow-ups of %s not checked: %s", task_id, exc)
        return None
    if proc.returncode:
        logger.warning("follow-ups of %s not checked: rc %s %s", task_id, proc.returncode, proc.stderr[-300:])
        return None
    if not proc.stdout.strip():
        return None
    return (f"cannot complete {task_id}: {proc.stdout.strip()}\n"
            f"Answer as the operator: hermes kanban comment {task_id} \"<line> <ending>\", then complete it again.")
