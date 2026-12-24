"""Import a real messaging SDK, or say why the test cannot run."""

from __future__ import annotations

import importlib
import os
from typing import Any

import pytest


def require_sdk(name: str) -> Any:
    """The real ``name`` module. The e2e CI job owns these tests and installs the `messaging` extra, so there
    (``HERMES_E2E_REQUIRE_TUI=1``, as for tmux) a missing SDK fails; any other environment skips."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or os.environ.get("HERMES_E2E_REQUIRE_TUI") == "1":
            raise
        pytest.skip(f"{name} is not installed (the `messaging` extra); the e2e CI job runs this")
