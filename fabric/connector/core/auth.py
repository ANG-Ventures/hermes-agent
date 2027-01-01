"""Checks the per-gateway secret that authenticates the connector link (contract section 6.1).

The secret proves which session host dialled, and nothing else: it is not a platform credential and grants no chat.
"""

from __future__ import annotations

import base64
import hmac
import time
from typing import Callable, Iterable

from gateway.relay.auth import link_proof, sign

#: Every secret now valid for a gateway id (several during a rotation); none for an unknown or revoked one.
SecretsFor = Callable[[str], Iterable[str]]

UNAUTHORIZED = "unauthorized"
#: The gateway reads this close reason as "mint a new token", not as a revoked secret.
EXPIRED = "expired"


class LinkRefused(Exception):
    """The caller did not prove it is a known session host. ``args[0]`` is the close reason."""


def verify_token(authorization: str | None, secrets_for: SecretsFor, now: Callable[[], float] = time.time) -> str:
    """The gateway id an ``Authorization: Bearer`` value proves; raises :class:`LinkRefused`."""
    scheme, _, token = (authorization or "").partition(" ")
    try:
        if scheme != "Bearer":
            raise ValueError(scheme)
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
        gateway_id, expires, signature = raw.rsplit(":", 2)
        expires_at = int(expires)
    except ValueError:
        raise LinkRefused(UNAUTHORIZED) from None
    signed, given = f"{gateway_id}:{expires}", signature.encode("utf-8")
    if not any(secret and hmac.compare_digest(sign(signed, secret).encode("ascii"), given)
               for secret in secrets_for(gateway_id)):
        raise LinkRefused(UNAUTHORIZED)
    if expires_at and expires_at < now():  # 0 = no expiry
        raise LinkRefused(EXPIRED)
    return gateway_id


def proves_link(gateway_id: str, nonce: str, proof: object, secrets_for: SecretsFor) -> bool:
    """Whether *proof* answers the challenge *nonce* with a secret of *gateway_id*."""
    return isinstance(proof, str) and any(
        secret and hmac.compare_digest(link_proof(nonce, secret).encode("ascii"), proof.encode("utf-8"))
        for secret in secrets_for(gateway_id))
