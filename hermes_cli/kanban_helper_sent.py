"""What of its profile a card-event helper in a box is sent (``kanban_helper_stub``, ``kanban_helper_box``).

Such a helper reads text people outside the fleet wrote, so what it is sent is named here and the rest is left out. A
filter that looks for credentials misses the ones in a command, a prompt or a URL's path; a list of what is needed does not.

- Of the config: every number and switch, and as text only the model route's own block, the hook of the host's tool gate
  and :data:`TEXTS`. No MCP server, no plugin, no prompt, no command.
- Of the files: the model providers' plugins, for the route's address. No enabled plugin, no ``SOUL.md``.
- :func:`check` then looks for the profile's known credentials in all of it, and one found there starts no helper.
"""
from __future__ import annotations

import io
import tarfile
from typing import Any, Collection, Optional

#: Config texts that change what a turn does or costs, each one of a few words the code knows.
TEXTS = (("approvals", "mode"), ("prompt_caching", "cache_ttl"))
#: Directories of the providers' plugins that are for people and tests.
NOT_CODE = frozenset({"tools", "tests_e2e", "state"})


def _plain(value: dict) -> dict:
    """The numbers and switches of a config block, by name; what stands under a credential's name is none."""
    from hermes_cli.config import _is_secret_config_key
    out = {}
    for key, v in value.items():
        if isinstance(v, dict):
            v = _plain(v) or None
        if isinstance(v, (bool, int, float, dict)) and not _is_secret_config_key(str(key)):
            out[key] = v
    return out


def config(derived: dict, provider: str) -> dict:
    """Of the worker loop's derived config, what a boxed helper on ``provider`` is sent."""
    from hermes_cli.config_providers import find_provider_entry
    sent = _plain({k: v for k, v in derived.items() if k not in ("mcp_servers", "providers", "auxiliary", "platform_toolsets")})
    for block, name in TEXTS:
        if isinstance(text := (derived.get(block) or {}).get(name), str):
            sent.setdefault(block, {})[name] = text
    stored, entry = find_provider_entry(derived.get("providers"), provider)
    sent["providers"] = {stored: entry} if entry else {}
    sent["hooks"] = derived["hooks"]
    sent["terminal"] = {**sent.get("terminal", {}), "backend": "local"}
    sent["plugins"] = {**sent.get("plugins", {}), "enabled": []}
    return sent


def check(home: str, packed: bytes, texts: dict[str, str], given: Collection[str]) -> Optional[str]:
    """Why this is not sent, or None: which file of ``packed`` (the home) or which of ``texts`` holds a credential that
    stands in a credential file of ``home`` or of the fleet's root, but those ``given`` to the helper to log in with."""
    from agent.redact_home_files import home_file_values
    view = home_file_values(home)
    if not view.sizes:
        return "the profile's credentials could not be read, so what is sent could not be checked for them"
    known = [value.encode() for value in view.strong if value not in given]
    parts = {name: text.encode() for name, text in texts.items()}
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        for member in tar.getmembers():
            if member.isfile() and (file := tar.extractfile(member)):
                parts[member.name] = file.read()
    held = sorted(name for name, data in parts.items() if any(value in data for value in known))
    return f"a credential of the profile is written out in {', '.join(held)}" if held else None
