"""How a gateway and its Discord holder prove themselves to each other, and every line of their link after that.

Both have ``GATEWAY_RELAY_SECRET`` (``.env``, mode 0600). The bearer of the upgrade proves little: the gateway shows
it to whoever listens on the port it dials, and it is good for 300 s. So, on the socket itself:

1. holder -> gateway: ``link_challenge`` with a nonce.
2. gateway -> holder: ``link_proof`` with a nonce of its own, the connection it is on, and its proof.
3. holder -> gateway: ``link_proven`` with the holder's proof. Until then the gateway takes and sends nothing else.

The proofs are made with a key for this one connection: the secret over both nonces, the gateway's id and the
connection. From then on each line carries a number and a seal of that key, for its direction. Whoever passes the
login on between the two has no such key: it can write no line, change none, and repeat none.

**The connection** is the two ends of the TCP connection as each side sees them (:func:`tcp_link`). A program that
took the gateway's port and dials the holder itself is two connections, which differ, so the holder refuses it. An
ssh forward and a TLS proxy are two connections as well, and nothing on the wire tells them from that program:
with one of them both sides set ``platforms.discord.holder.forwarded``, and say :data:`FORWARDED` instead. Then
whoever carries the link can still READ it, and cut it. Nothing here encrypts.

**Files** travel beside the link, over plain HTTP at the same address, where none of this covers them. So the line that
names a file, either way, has the file's SHA-256, and the side that takes the file refuses other bytes. The gateway
gives a file only while its link is up: without one, nothing says who listens there.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from gateway.relay.auth import sign

#: What a holder's challenge says it speaks. 2: every file is named with its SHA-256. An older holder names no version.
LINK_VERSION = 2
FORWARDED = "forwarded"
GATEWAY, HOLDER = "gateway", "holder"
#: How long each side waits for the other's proof.
PROOF_WAIT_S = 10.0
#: The most bytes :meth:`LinkSeal.seal` adds to a line.
SEAL_BYTES = 128
_MARK = ', "seal": "'


class NotSealed(ConnectionError):
    """A line that the other end of this link did not write, or not here and now: the link is over."""


def tcp_link(client: Any, server: Any) -> str:
    """The TCP connection from the socket address *client* to *server*. No two connections of one computer that are
    open at the same time have the same. An end that is gone has no address, and matches nothing."""
    if not client or not server:
        return ""
    return f"{client[0]}:{client[1]}>{server[0]}:{server[1]}"


class LinkSeal:
    """One side (*mine*: :data:`GATEWAY` or :data:`HOLDER`) of one link."""

    def __init__(self, secret: str, gateway_id: str, holder_nonce: str, gateway_nonce: str, link: str, mine: str) -> None:
        # Ends in a bracket, so it is no bearer's ``gateway:expiry`` whatever the other side chose as its nonce.
        about = "hermes-link:" + json.dumps([gateway_id, holder_nonce, gateway_nonce, link])
        self._key = sign(about, secret)
        self._mine, self._theirs = mine, HOLDER if mine == GATEWAY else GATEWAY
        self._sent = self._taken = 0

    def _mac(self, side: str, what: str) -> str:
        return sign(f"{side}:{what}", self._key)

    def proof(self) -> str:
        """This side's proof that it has the secret."""
        return self._mac(self._mine, "proof")

    def proves(self, proof: object) -> bool:
        """Whether *proof* is the other side's."""
        return isinstance(proof, str) and _same(proof, self._mac(self._theirs, "proof"))

    def vouch(self, what: str) -> str:
        """This side's word for *what* it says during the login, where no line has a seal yet."""
        return self._mac(self._mine, f"about:{what}")

    def vouches(self, what: object, mac: object) -> bool:
        """Whether the other side said *what*."""
        return isinstance(mac, str) and _same(mac, self._mac(self._theirs, f"about:{what}"))

    def seal(self, line: str) -> str:
        """*line*, a JSON object with at least one field, with its seal as its last field. Write it at once: the
        other side takes the lines in the order of their numbers."""
        self._sent += 1
        return f'{line[:-1]}{_MARK}{self._sent}.{self._mac(self._mine, f"{self._sent}:{line[:-1]}")}"}}'

    def open(self, line: str) -> str:
        """*line* without its seal. Raises :class:`NotSealed`. A number may be missing (a write that was cut short
        never left), never come twice or late."""
        body, _, seal = line.rstrip().rpartition(_MARK)
        number, _, mac = seal.removesuffix('"}').partition(".")
        if not body or not number.isdecimal() or not _same(mac, self._mac(self._theirs, f"{number}:{body}")):
            raise NotSealed("a line without the seal of this link")
        if int(number) <= self._taken:
            raise NotSealed("a line of this link that came before")
        self._taken = int(number)
        return body + "}"


def _same(given: str, right: str) -> bool:
    return secrets.compare_digest(given.encode("utf-8", "replace"), right.encode("ascii"))
