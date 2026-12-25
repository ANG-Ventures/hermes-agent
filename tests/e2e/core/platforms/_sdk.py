"""Import a real messaging SDK, or say why the test cannot run."""

from __future__ import annotations

import importlib
import os
from types import ModuleType
from typing import Any

import pytest

_DIST = {"discord": "discord.py", "telegram": "python-telegram-bot", "slack_bolt": "slack-bolt"}


def require_sdk(name: str) -> Any:
    """The real ``name`` module. The e2e CI job owns these tests and installs the `messaging` extra, so there
    (``HERMES_E2E_REQUIRE_TUI=1``, as for tmux) a missing SDK fails; any other environment skips."""
    try:
        module = importlib.import_module(name)
        if not isinstance(module, ModuleType):  # the MagicMock tests/e2e/conftest.py loads when the SDK is absent
            raise ModuleNotFoundError(f"No module named {name!r} (a test stand-in is loaded)", name=name)
        return module
    except ModuleNotFoundError as exc:
        if exc.name != name or os.environ.get("HERMES_E2E_REQUIRE_TUI") == "1":
            raise
        pytest.skip(f"{_DIST.get(name, name)} not installed (the `messaging` extra); the e2e CI job runs this")
