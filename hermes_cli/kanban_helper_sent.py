"""What of its profile a card-event helper in a box is sent (``kanban_helper_stub``, ``kanban_helper_box``).

Such a helper reads text people outside the fleet wrote, so what it is sent is named here and the rest is left out. A
filter that looks for credentials misses the ones in a command, a prompt or a URL's path; a list of what is needed does not.

- Of the config: every number and switch, and as text only the model route's own settings, the hook of the host's tool
  gate and :data:`TEXTS`. No MCP server, no plugin, no prompt, no command.
- Of the files: the model providers' plugins, for the route's address. No enabled plugin, no ``SOUL.md``.
- :func:`check` then looks for the profile's known credentials in all of it and in the helper's task, and one found
  there starts no helper. A credential file that is there and could not be read starts none either.

What that look does not find: a credential in another form than its file has it (base64, hex, percent-encoded, packed, cut
in two, without a slash the file has at its end), one of fewer than 8 characters, a word or a host name under a
credential's name, a value whose name in ``auth.json``, ``mem0.json`` or ``config.yaml`` does not say it is a credential, and
one that is in none of the profile's or the root's credential files. It is a net under the list above, not the limit.
"""
from __future__ import annotations

import io
import re
import tarfile
from typing import Any, Collection, Optional

#: Config texts that change what a turn does or costs, each one of a few words the code knows.
TEXTS = (("approvals", "mode"), ("prompt_caching", "cache_ttl"))
#: Of the config's ``model`` block: what is added to every call, and the address, wire and key of the provider it names.
MODEL_HEADERS = ("default_headers", "extra_headers")
MODEL_ROUTE = ("base_url", "api_mode", "api_key", "api")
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


def config(derived: dict, route: dict) -> dict:
    """Of the worker loop's derived config, what a boxed helper on ``route`` is sent. The caller then takes out of it
    every credential and header that route does not log in with (``kanban_loop_stub.home_tar``)."""
    from hermes_cli.config_providers import _CAMEL_ALIASES, _KNOWN_PROVIDER_KEYS, coerce_provider_id, find_provider_entry
    sent = _plain({k: v for k, v in derived.items()
                   if k not in ("model", "mcp_servers", "providers", "auxiliary", "platform_toolsets")})
    for block, name in TEXTS:
        if isinstance(text := (derived.get(block) or {}).get(name), str):
            sent.setdefault(block, {})[name] = text
    model = derived.get("model") if isinstance(derived.get("model"), dict) else {}
    # The profile's own address and wire are those of its own provider only; its headers go to every provider.
    names = MODEL_HEADERS + (MODEL_ROUTE if coerce_provider_id(model.get("provider")) == coerce_provider_id(route["provider"]) else ())
    sent["model"] = {k: model[k] for k in names if k in model} | {"provider": route["provider"], "default": route["model"]}
    stored, entry = find_provider_entry(derived.get("providers"), route["provider"])
    known = (_KNOWN_PROVIDER_KEYS | set(_CAMEL_ALIASES)) - {"key_cmd"}
    sent["providers"] = {stored: {k: v for k, v in entry.items() if k in known}} if entry else {}
    sent["hooks"] = derived["hooks"]
    sent["terminal"] = {**sent.get("terminal", {}), "backend": "local"}
    sent["plugins"] = {**sent.get("plugins", {}), "enabled": []}
    return sent


def check(home: str, packed: bytes, texts: dict[str, str], given: Collection[str]) -> Optional[str]:
    """Why this is not sent, or None: a credential file of ``home`` or of the fleet's root could not be read whole, or a
    credential in one stands in ``packed`` (the home: its files and their names) or in ``texts``. Those ``given`` to the
    helper to log in with do not count."""
    from agent.redact_home_files import read_credentials, whole_tokens
    strong, weak, unread = read_credentials(home)
    if unread:
        return f"{', '.join(unread)} could not be read, so what is sent could not be checked for the credentials in it"
    strong, token = strong.difference(given), whole_tokens(weak.difference(given))
    parts = dict(texts)
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        names = tar.getnames()
        parts["the names of its files"] = "\n".join([*names, *(word for name in names for word in re.split("[/.]", name))])
        for member in tar.getmembers():
            if member.isfile() and (file := tar.extractfile(member)):
                parts[member.name] = file.read().decode("utf-8", "replace")
    held = [name for name, text in parts.items() if any(value in text for value in strong) or token and token.search(text)]
    if "the names of its files" in held:
        return "a credential of the profile is the name of a file"      # and no name is said
    return f"a credential of the profile is written out in {', '.join(sorted(held))}" if held else None
