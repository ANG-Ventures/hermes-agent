"""Who asked for a cancel: the caller frames stamped on a cancelled delegation record."""
from __future__ import annotations

import traceback
from pathlib import Path

# Caller-stack frames captured for cancel attribution (innermost frames).
MAX_ATTRIBUTION_FRAMES = 12


def capture_caller_stack(*, skip_frames: int = 3) -> list[str]:
    """Innermost caller frames as compact ``file:line:func`` strings.

    ``skip_frames`` drops this helper, ``_stamp_cancel_attribution``, and
    the store-internal cancel writer (``cancel_matching`` /
    ``transition_owned``) so the trail starts at the runtime code that
    requested the cancellation — the WHO for Phase-0 cancel forensics.
    """
    try:
        frames = traceback.extract_stack()
        if skip_frames:
            frames = frames[:-skip_frames]
        return [
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
            for frame in frames[-MAX_ATTRIBUTION_FRAMES:]
        ]
    except Exception:  # pragma: no cover - forensics must never break a cancel
        return []
