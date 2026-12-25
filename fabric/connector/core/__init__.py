"""The connector side of the relay contract, for any platform.

- ``contract``: the pinned contract version, the frame encoding and the inbound event's wire form.
- ``auth``: checks the per-gateway secret on a dialled link.
- ``media``: files a session host may fetch by reference.
- ``server``: the listening end of ``gateway.relay_url``: handshake, live links, delivery, frame dispatch.
"""

from .auth import LinkRefused, SecretsFor, verify_token
from .contract import CONTRACT_COMMIT, CONTRACT_VERSION, MAX_FRAME_BYTES, FrameTooLarge, encode_frame, event_to_wire
from .media import MediaShelf
from .server import ConnectorServer, Link

__all__ = [
    "CONTRACT_COMMIT",
    "CONTRACT_VERSION",
    "MAX_FRAME_BYTES",
    "ConnectorServer",
    "FrameTooLarge",
    "Link",
    "LinkRefused",
    "MediaShelf",
    "SecretsFor",
    "encode_frame",
    "event_to_wire",
    "verify_token",
]
