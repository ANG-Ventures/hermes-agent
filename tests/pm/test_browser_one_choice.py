"""agent-browser and Chromium are one opt-out on the fork (ruling R1, parity 2026-12-22).

Upstream retired agent-browser and made Chromium the browser default. The fork's built-in browser_*
tools still drive agent-browser, so both are defaults; ``--without`` of either skips both, also when an
older install recorded only one name, and installing either by name brings both back.
"""

import argparse
import json

import pytest

import pm.cli
from tests.pm.test_install_default_closure import _bare_install, install_spy as install_spy  # noqa: PLC0414 -- fixture re-export

BROWSER = {"agent-browser", "chromium"}


def test_a_fresh_install_carries_both(install_spy):
    assert BROWSER <= set(_bare_install(install_spy))


@pytest.mark.parametrize("name", sorted(BROWSER))
def test_either_name_declines_and_restores_both(install_spy, name):
    assert not BROWSER & set(_bare_install(install_spy, without=[name]))
    assert not BROWSER & set(_bare_install(install_spy))  # recorded: the updater's bare install keeps it
    assert pm.cli.cmd_install(argparse.Namespace(names=[name], tools_only=False)) == 0
    assert BROWSER <= set(_bare_install(install_spy))


@pytest.mark.parametrize("name", sorted(BROWSER))
def test_a_record_with_one_name_still_skips_both(install_spy, name):
    from pm.defaults import declined, declined_path

    declined_path().parent.mkdir(parents=True, exist_ok=True)
    declined_path().write_text(json.dumps({"schema": 1, "declined": [name]}), encoding="utf-8")
    assert declined() == BROWSER
    assert not BROWSER & set(_bare_install(install_spy))
