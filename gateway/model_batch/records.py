"""A batch and its rows, one JSON file per batch under ``<HERMES_HOME>/gateway/model-batches``."""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from utils import atomic_json_write

logger = logging.getLogger(__name__)

State = Literal[
    "planned",    # dry run only
    "skipped",    # not eligible; ``note`` says why
    "waiting",    # to be switched, at once or when its turn ends
    "switched",
    "failed",     # the switch did not land; the chat keeps what it had
    "reverting",  # to be put back, at once or when its turn ends
    "reverted",
    "kept",       # somebody changed the model after the batch, so the revert left it alone
    "cancelled",  # reverted or replaced before it was switched
]
OPEN_STATES = frozenset({"waiting", "reverting"})


@dataclass
class Row:
    session_key: str
    session_id: str
    title: str
    platform: str
    profile: str
    acting_user: str = ""  # the user the commands run as in this chat
    from_model: str = ""
    from_provider: str = ""
    to_model: str = ""
    to_provider: str = ""
    to_alias: str = ""  # the alias /model saved with the switch: it can name another endpoint of the same lane
    serving: str = ""  # its fallback lane, when the move only takes the chat from there back to its own lane
    command: str = ""  # the /model line that moves the chat; ``to_*`` is what that line resolves to
    state: State = "planned"
    note: str = ""
    mid_turn: bool = False
    others: int = 0  # sessions not in this batch that share the chat's one model choice, so they move with it
    #: The chat's saved choice before the switch: None = it had none and followed the configuration.
    prior: Optional[dict[str, Any]] = None
    prior_effort: str = ""  # the /reasoning argument that restores the effort; "" = this batch sets none
    prior_saved: bool = False
    landed_effort: str = ""
    #: The chat's pin before the switch and as the switch left it (``ChatModelPins.revision``); "" = not known.
    prior_revision: str = ""
    landed_revision: str = ""
    compressed: str = ""  # "" = not asked, else what the compaction did
    tokens_before: Optional[int] = None
    tokens_after: Optional[int] = None

    @property
    def move(self) -> tuple[str, ...]:
        return self.session_key, self.from_model, self.from_provider, self.to_model, self.to_provider

    @property
    def stuck(self) -> bool:
        """A revert did not put the chat back; ``note`` says why, and it can be reverted again."""
        return self.state == "switched" and bool(self.note)

    @property
    def in_hand(self) -> bool:
        """Being worked on now; an open row that is not waits for its chat (``mid_turn``, ``note``)."""
        return self.state in OPEN_STATES and not self.mid_turn and not self.note


@dataclass
class Batch:
    id: str
    created_at: float
    actor: str
    reason: str
    effort: str = ""
    compress: bool = False
    until: Optional[float] = None  # the next automatic revert
    until_tries: int = 0
    reverted_by: str = ""
    revert_reason: str = ""
    rows: list[Row] = field(default_factory=list)

    @property
    def open_rows(self) -> list[Row]:
        return [row for row in self.rows if row.state in OPEN_STATES]

    @property
    def revertable(self) -> list[Row]:
        return [row for row in self.rows if row.state in ("switched", "waiting")]


def new_id() -> str:
    return time.strftime("mb-%m%d-%H%M-", time.localtime()) + uuid.uuid4().hex[:8]


class BatchFiles:
    def __init__(self, home: Path):
        self._dir = home / "gateway" / "model-batches"

    def save(self, batch: Batch) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        atomic_json_write(self._dir / f"{batch.id}.json", asdict(batch), mode=0o600)

    def load(self) -> dict[str, Batch]:
        batches = []
        for path in self._dir.glob("mb-*.json"):
            try:
                data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8-sig"))
                data["rows"] = [Row(**row) for row in data["rows"]]
                batches.append(Batch(**data))
            except (OSError, ValueError, TypeError, KeyError):
                logger.warning("Model batch record %s could not be read; its chats will not be reverted", path.name)
        return {batch.id: batch for batch in sorted(batches, key=lambda b: b.created_at)}
