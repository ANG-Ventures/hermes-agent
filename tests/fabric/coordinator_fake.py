"""The coordinator the session-placement tests ask for a lease: the real one's grant rule, on the test's clock."""

import io
import json
import urllib.error

from fabric.contracts import wire


class Coordinator:
    """The grant rule of hermes-home ``scripts/allocd.py`` ``SessionLeases.grant`` and ``release``, on the test's
    clock: another computer gets the session when its holder released it, or 75 s after the holder's last renewal
    with ``holder_quiet_s`` >= 45 in the ask. A chat with no row needs the same 45 s, as the coordinator that
    holds the allocator role asks: it may be a new one that has yet to hear of the computer the chat runs on. A
    refusal names the holder, as the coordinator's 409 does, and None for a chat with no row. *grant* signs one:
    ``grant(host, epoch)``."""

    def __init__(self, now, grant):
        self.now, self.grant, self.row, self.asked = now, grant, None, []

    def post(self, path, body):
        if path == "/session/release":
            return self.release(body)
        self.asked.append(dict(body))
        row, at, host, quiet = self.row, self.now[0], body["host"], body.get("holder_quiet_s")
        if row is None:
            if body["chat"] and (quiet is None or quiet < 45):
                self.refuse(None, 0, "a chat with no lease row is granted only after 45 s of the chat's holder "
                                     "hearing no computer on it (holder_quiet_s)")
            row = {"host": host, "epoch": 1}
        elif row["host"] != host:
            if not row.get("released") and (at - row["at"] < 75 or quiet is None or quiet < 45):
                self.refuse(row["host"], row["epoch"], f"{row['host']} holds it")
            row = {"host": host, "epoch": row["epoch"] + 1}
        self.row = {"host": row["host"], "epoch": row["epoch"], "at": at}
        return {"grant": self.grant(host, row["epoch"])}

    def release(self, call):
        """A grant that is not the row's current one releases nothing."""
        assert wire.validate("renew_call", call) == []
        released = [shown["session_id"] for shown in call["grants"] if not self.row.get("released")
                    and (shown["host"], shown["epoch"]) == (self.row["host"], self.row["epoch"])]
        if released:
            self.row["released"] = True
        return {"released": released, "refused": {}}

    @staticmethod
    def refuse(holder, epoch, reason):
        said = json.dumps({"refused": True, "holder": holder, "epoch": epoch, "reason": reason}).encode()
        raise urllib.error.HTTPError("u", 409, "refused", {}, io.BytesIO(said))
