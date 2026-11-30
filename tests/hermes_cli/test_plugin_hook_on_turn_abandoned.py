"""on_turn_abandoned is a known plugin hook (t_c9a3fed9).

The runtime fires it (agent/turn_finalizer.py, cli.py, hermes_cli/cron.py) and the blackbox plugin registers
for it, but VALID_HOOKS lacked the name, so every agent start logged "Plugin 'blackbox' registered unknown hook
'on_turn_abandoned'". Unknown hooks were still stored and delivered; the warning was the only fault.
"""
from __future__ import annotations

import logging

from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest


def test_registering_on_turn_abandoned_logs_no_warning_and_the_hook_is_delivered(caplog, tmp_path):
    manager = PluginManager()
    ctx = PluginContext(PluginManifest(name="probe", source="user", path=str(tmp_path)), manager)
    seen: list[dict] = []

    with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
        ctx.register_hook("on_turn_abandoned", lambda **kw: seen.append(kw))
    assert not [r for r in caplog.records if "unknown hook" in r.getMessage()]

    manager.invoke_hook("on_turn_abandoned", session_id="s1", turn_id="t1", reason="shutdown")
    assert len(seen) == 1
    assert (seen[0]["session_id"], seen[0]["turn_id"], seen[0]["reason"]) == ("s1", "t1", "shutdown")
