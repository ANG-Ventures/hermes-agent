"""One log line for a board write that waited for the write lock, or held it, for 1 s or more (t_49f10888).

Every worker writes through one lock, and nothing recorded who holds it for long. ``state.db`` has the same idea in
``persistence/sqlite/_state/lockowners.py``. A hold is a WARNING; a wait alone is INFO, because on a busy board most
writes wait, and errors.log keeps only a few hours.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

SLOW_S = 1.0


class TxnClock:
    """Times one ``write_txn``: enter it around BEGIN, call :meth:`ended` once COMMIT or ROLLBACK is done."""

    def __enter__(self) -> None:
        self._begun: Optional[float] = None
        self._asked = time.monotonic()

    def __exit__(self, failed, *_exc) -> None:
        if failed:
            self.ended()
        else:
            self._begun = time.monotonic()

    def ended(self) -> None:
        now = time.monotonic()
        wait_s = (self._begun or now) - self._asked
        hold_s = now - self._begun if self._begun else 0.0
        if wait_s < SLOW_S and hold_s < SLOW_S:
            return
        frame = sys._getframe(1)        # back to the function that holds the ``with write_txn(...)`` block
        while frame.f_back and (frame.f_code.co_filename in (__file__, contextlib.__file__)
                                or frame.f_code.co_name in ("write_txn", "heartbeat_txn")):
            frame = frame.f_back
        logger.log(logging.WARNING if hold_s >= SLOW_S else logging.INFO,
                   "kanban.db slow write: wait_s=%.1f hold_s=%.1f verb=%s.%s pid=%d%s", wait_s, hold_s,
                   Path(frame.f_code.co_filename).stem, frame.f_code.co_name, os.getpid(),
                   "" if self._begun else " (gave up waiting)")
