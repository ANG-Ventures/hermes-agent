"""Run the vault page operations below the fork's page binding.

``browser_vault_fill``, ``browser_vault_save_login`` and ``browser_vault_enter_code`` run only on a document the
navigation driver owns (``tools.browser_vault_tool._bound_page``). Tests that stand in for the page itself (a fake
supervisor, stubbed page IO) have no such document: they import this fixture and test what lies below the binding.
The binding has its own tests against a real Chromium in ``tests/tools/test_browser_vault_target.py``.
"""

import pytest


@pytest.fixture(autouse=True)
def unbound_vault_page(monkeypatch):
    from tools import browser_vault_tool

    for name in ("browser_vault_fill", "browser_vault_save_login", "browser_vault_enter_code"):
        monkeypatch.setattr(browser_vault_tool, name, getattr(browser_vault_tool, name).__wrapped__)
