"""Settings config.yaml may name but this version refuses: ``group_sessions.recall_scope: sender``.

It cannot be enforced yet, so a profile that asks for it is refused where an invalid config is, instead of
running as if the limit held, and a write that would put it in a config is refused too. The code that honours
it stays for the version that lifts this refusal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Optional

SENDER_RECALL_UNAVAILABLE = (
    "group_sessions.recall_scope: sender is not available in this version. It will return when it can be "
    "enforced. Until then recall is not limited by sender, so do not put this agent in a chat with people "
    "who must not reach the operator's history. Remove the setting, or set it to shared.")


def sender_recall_enabled(config: dict[str, Any]) -> bool:
    """``group_sessions.recall_scope: sender`` (default ``shared``), as every reader of the setting judges it."""
    from hermes_cli.config import cfg_get
    return str(cfg_get(config, "group_sessions", "recall_scope") or "shared").strip().lower() == "sender"


def refuse_unavailable_settings(*, home: Optional[Path] = None, ignore_user_config: bool = False) -> None:
    """Raise ``InvalidUserConfigError`` when the effective config (managed overlay, ``${VAR}`` expansion) of
    *home*, default the active profile, asks for a setting this version refuses. Without the user layer
    (*ignore_user_config*) the managed one is still judged: it still applies."""
    from hermes_cli.config import InvalidUserConfigError
    from hermes_cli.config_store import ConfigLayer, ConfigStore
    from hermes_cli.managed_scope import apply_managed_overlay

    if ignore_user_config:
        config = apply_managed_overlay({})
    else:
        store = ConfigStore.active() if home is None else ConfigStore.for_home(home)
        config = store.read(ConfigLayer.EFFECTIVE, backup=False)
    if sender_recall_enabled(config):
        where = "" if home is None else f"{store.config_path}: "
        raise InvalidUserConfigError(where + SENDER_RECALL_UNAVAILABLE)


def refuse_unavailable_document(new: Any, read_old: Callable[[], Any]) -> None:
    """Raise ``ConfigValueError`` when saving *new* would add a refused setting. One the config on disk
    (``read_old()``, read only then) already has does not block an unrelated save. A ``${VAR}`` is judged where
    the config is loaded: its value can change after the write."""
    if not isinstance(new, dict) or not isinstance(new.get("group_sessions"), dict):
        return  # no hermes_cli.config import for other writes (PM runtime)
    if sender_recall_enabled(new) and not sender_recall_enabled(read_old()):
        from hermes_cli.config_backend import ConfigValueError
        raise ConfigValueError(SENDER_RECALL_UNAVAILABLE)


def refuse_unavailable_sets(sets: Mapping[str, Any]) -> None:
    """:func:`refuse_unavailable_document` for dotted keys. Naming the setting is always refused, even when the
    config on disk already has it."""
    for key, value in sets.items():
        section, _, leaf = key.partition(".")
        if section == "group_sessions":
            refuse_unavailable_document({section: {leaf: value} if leaf else value}, dict)


def exit_on_unavailable_settings(served_homes: Iterable[Path] = ()) -> None:
    """Exit EX_CONFIG (the generated units park on it) when the launch profile or one of *served_homes* asks for
    a refused setting, before ``--replace`` stops a running gateway for a launch that cannot start."""
    import logging
    import sys

    from hermes_cli.config import InvalidUserConfigError
    try:
        for home in (None, *served_homes):
            refuse_unavailable_settings(home=home)
    except InvalidUserConfigError as exc:
        from gateway.restart import GATEWAY_FATAL_CONFIG_EXIT_CODE
        logging.getLogger("gateway.run").error("Gateway exiting %d: %s", GATEWAY_FATAL_CONFIG_EXIT_CODE, exc)
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(GATEWAY_FATAL_CONFIG_EXIT_CODE) from None
