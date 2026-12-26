"""A stand-in ``approve.py`` in a temp root and an owner id, for the open-asks note (``gateway.owner_inbox_note``)."""

import json
from types import SimpleNamespace

from gateway import owner_inbox_note, owner_reach
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource

OWNER = "42"
CHAT = "777"
TWO_ASKS = [{"id": "A47", "problem": "Which plan do we buy?"}, {"id": "A52", "problem": "Restart the box?"}]

_SCRIPT = """import json, pathlib, sys
here = pathlib.Path(__file__).parent
with (here / "calls").open("a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
"""


class Inbox:
    def __init__(self, root, monkeypatch):
        self.dir = root / "scripts" / "approvals"
        self.dir.mkdir(parents=True)
        self.config = root / "config.yaml"
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setattr("gateway.run._hermes_home", root)
        ids = {name: frozenset({OWNER}) for name in ("discord", "telegram")}
        monkeypatch.setattr(owner_reach, "_active", SimpleNamespace(owner_ids=ids, saw=lambda *a: None,
                                                                   is_owner=lambda *a: False, gap=lambda *a: None))
        # A busy test machine may need seconds to start Python; the cap has its own test.
        monkeypatch.setattr(owner_inbox_note, "LOOKUP_CAP_S", 60)

    def runs(self, body):
        (self.dir / "approve.py").write_text(_SCRIPT + body, encoding="utf-8")

    def holds(self, asks):
        self.runs(f"print({json.dumps(asks)!r})")

    @property
    def calls(self):
        log = self.dir / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def message(text="B please", *, user=OWNER, platform=Platform.DISCORD, chat=CHAT, **fields):
    source = SessionSource(platform=platform, chat_id=chat, chat_type="group", user_id=user)
    return MessageEvent(text=text, source=source, message_id="m1", **fields)
