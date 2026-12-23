"""Run the vault page operations below the fork's page binding.

``browser_vault_fill``, ``browser_vault_save_login`` and ``browser_vault_enter_code`` run only on a document the
navigation driver owns (``tools.browser_vault_tool._bound_page``). Tests that stand in for the page itself (a fake
supervisor, stubbed page IO) have no such document: they import this fixture and test what lies below the binding.
The binding has its own tests against a real Chromium in ``tests/tools/test_browser_vault_target.py``.
"""

import pytest

from agent.vault_backends.base import LoginBackend


@pytest.fixture(autouse=True)
def unbound_vault_page(monkeypatch):
    from tools import browser_vault_tool

    for name in ("browser_vault_fill", "browser_vault_save_login", "browser_vault_enter_code"):
        monkeypatch.setattr(browser_vault_tool, name, getattr(browser_vault_tool, name).__wrapped__)


class SyntheticBackend(LoginBackend):
    """A backend holding one item, ``meta``; assign ``resolve_secret`` to run a race while it resolves."""

    name = display_name = "fixture"
    prefix = "fixture-"

    def __init__(self, meta, secret):
        self.meta, self.secret = meta, secret

    def list_items(self):
        return [self.meta]

    def get_meta(self, handle):
        return self.meta

    def resolve_password(self, handle):
        raise AssertionError("not a login")

    def resolve_secret(self, handle):
        return self.secret
