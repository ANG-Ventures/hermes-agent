"""Embeddings for mem0_remember's duplicate check."""
from __future__ import annotations

import json
import logging

from agent.secret_scope import UnscopedSecretError, get_secret

logger = logging.getLogger("plugins.memory.mem0")


def dedup_embed(config, texts):
    """Embed texts with the SAME model the store uses (text-embedding-3-small, 1536d).

    Returns a list of vectors aligned to ``texts``, or None on any failure (the
    caller fails-open to WRITE). Posts to the fleet embeddings door when the profile sets
    both OPENAI_ELR_BASE_URL and OPENAI_ELR_KEY, else to api.openai.com. A door failure is
    never retried direct: that would move the spend back onto the shared OpenAI key.
    """
    import urllib.request as _u
    # Profile-scoped (multiplex: never the launch profile's key); no key -> caller's fallback.
    try:
        door = (get_secret("OPENAI_ELR_BASE_URL", "") or "").strip().rstrip("/").removesuffix("/v1")
        door_key = (get_secret("OPENAI_ELR_KEY", "") or "").strip()
        key = get_secret("OPENAI_API_KEY", "") or ""
    except UnscopedSecretError:
        door = door_key = key = ""
    via_door = bool(door and door_key)
    url, send = "https://api.openai.com/v1/embeddings", _u.urlopen
    if via_door:
        from agent.fork_ext.relay_headers import require_loopback_lane
        from hermes_cli.urllib_security import open_credentialed_url as send  # no proxy to loopback, no key on a redirect
        try:
            require_loopback_lane(door, "openai-elr")
        except ValueError as e:
            logger.warning("mem0: embeddings door refused (%s); duplicate check compared text only", e)
            return None
        url, key = f"{door}/c/dedup/v1/embeddings", door_key
    else:
        key = key or (config.get("openai_api_key", "") if config else "")
    if not key or not texts:
        return None
    model = (config.get("dedup_embed_model") if config else None) or "text-embedding-3-small"
    body = json.dumps({"model": model, "input": list(texts)}).encode("utf-8")
    try:
        req = _u.Request(url, data=body, method="POST",
                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with send(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [d["embedding"] for d in data.get("data", [])]
    except Exception as e:  # health: allow BLE001 -- fails open to the write; a traceback could quote the key
        if via_door:  # type and status only: an invalid-header error's text quotes the key
            logger.warning("mem0: embeddings door failed (%s %s); duplicate check compared text only",
                           type(e).__name__, getattr(e, "code", ""))
        return None
