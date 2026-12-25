"""The session host's side of what it and a chat's holder say to each other (fabric spec v2.1, 4.3 and 4.6).

Off unless the profile's ``placement.sessions`` reads ``fabric``: ``holder_link`` then returns None, the relay
adapter has no link, and every frame leaves as it does today.

* **The frame header.** With a link, each outbound action carries ``frame_header``: the session, the epoch of its
  lease and the frame's key (``fabric.contracts.wire``). The holder refuses a frame below the epoch it has seen,
  and sends a keyed frame once.
* **The hold.** ``hold`` shows the holder the grants of the sessions that may work, every few seconds. Its answer
  is what the holder last told this computer; ``word`` gives it to the lease client (``LeaseClient``'s
  ``holder_word``). No answer for 30 s, or a hold the holder refused, reads LOST: the session stops and its lease
  is released (``LeaseClient.stop``, then ``ended`` and ``release``).
* **"Coordinator unreachable" is for a session in a chat only**: one whose hold in force named its chat and was
  accepted. The coordinator asks the holder only before it takes a session that is in a chat; a session in no chat
  it gives to another computer after the 75 s alone, so that one is told NOTHING and stops at 45 s.

What the caller must keep (the lease wiring):

* A hold lists ONLY the sessions for which ``LeaseClient.may_work`` is true. Each hold is the holder hearing this
  computer for that session, so a stopped session that is still shown keeps the holder's quiet time near 0 and its
  chat can never move to another computer.
* A hold names a chat only for a session whose lease was asked for with ``chat: true``; the grant does not carry
  that, so nothing here can check it.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from fabric.contracts import wire
from fabric.lease import HolderWord, sleep_counting_clock

HOLD_OP = "fabric_hold"
#: Spec 4.3: a session host that loses the holder link for this long stops and releases its lease.
HOLDER_LOST_S = 30.0

#: Sends one outbound action to the holder and returns its result.
Send = Callable[[dict], Awaitable[dict]]
#: The session, its lease's epoch, the turn's row and the part number an action belongs to; None for an action
#: that is no session's (it then leaves without a header, and a holder that checks refuses it).
FrameOf = Callable[[Mapping[str, Any]], Optional[tuple[str, int, str, int]]]


class HolderLink:
    def __init__(self, send: Send, frame_of: FrameOf, *, clock: Optional[Callable[[], float]] = None) -> None:
        self._send, self._frame_of, self._clock = send, frame_of, clock or sleep_counting_clock()
        self._answered_at = self._clock()
        self._word = HolderWord.NOTHING
        self._held: dict[str, str] = {}  # session id -> "" or why the holder refused its hold
        self._in_chat: frozenset[str] = frozenset()  # sessions whose hold in force named a chat and was accepted

    def header(self, action: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        frame = self._frame_of(action)
        if frame is None:
            return None
        session_id, epoch, message_uid, part = frame
        return {"v": wire.VERSION, "session_id": session_id, "epoch": epoch,
                "key": wire.frame_key(session_id, message_uid, part)}

    async def hold(self, holds: Sequence[Mapping[str, Any]], release: Sequence[Mapping[str, Any]] = ()) -> dict:
        """Show the holder ``{"grant", "chat": {"scope_id", "chat_id"} or None}`` for each session that may work,
        and the grants of sessions whose loop has ended. A failed call changes nothing: the 30 s keep counting."""
        result = await self._send({"op": HOLD_OP, "holds": list(holds), "release": list(release)})
        if result.get("success"):
            self._answered_at, self._held = self._clock(), dict(result.get("held") or {})
            self._in_chat = frozenset(
                hold["grant"]["session_id"] for hold in holds
                if hold.get("chat") is not None and self._held.get(hold["grant"]["session_id"]) == "")
            self._word = (HolderWord.COORDINATOR_UNREACHABLE
                          if result.get("word") == HolderWord.COORDINATOR_UNREACHABLE.value else HolderWord.NOTHING)
        return result

    def word(self, session_id: str) -> HolderWord:
        if self._clock() - self._answered_at >= HOLDER_LOST_S or self._held.get(session_id):
            return HolderWord.LOST
        return self._word if session_id in self._in_chat else HolderWord.NOTHING


def framed(adapter: Any, action: dict) -> dict:
    """*action* as *adapter* sends it: itself, or with the frame header when the adapter has a holder link."""
    link = getattr(adapter, "holder_link", None)
    header = link.header(action) if link is not None else None
    return action if header is None else {**action, "frame_header": header}


def holder_link(profile_config: Any, send: Send, frame_of: FrameOf, **options: Any) -> Optional[HolderLink]:
    """The link for a profile whose ``placement.sessions`` reads ``fabric``; None for any other value. The caller
    sets it as the relay adapter's ``holder_link``."""
    if wire.read_switch("placement.sessions", profile_config) != "fabric":
        return None
    return HolderLink(send, frame_of, **options)
