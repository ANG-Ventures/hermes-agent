"""What the independent read of hermes-agent#2312 found on the gate of a placed chat (card t_0147a99f, round three):
a hook that only looks like the fleet's gate (P2-4), and a forced plugin reload in the session process (P2-5)."""
import pytest

from fabric.session import host as session_host
from tests.fabric.test_session_host import Computer, Placed, _gate, off_host


def _installed(root):
    """The fleet's hook tree as it is installed below *root*; the command that runs its gate."""
    release = root / "hooks-installed" / "d-a394fdc25b88" / "hooks"
    release.mkdir(parents=True)
    (release / "gate.py").write_text("")
    (root / "hooks-installed" / "current").symlink_to("d-a394fdc25b88")
    return f"/usr/bin/python3 {root}/hooks-installed/current/hooks/gate.py"


def _own_gate(root, where):
    (root / where).parent.mkdir(parents=True, exist_ok=True)
    (root / where).write_text("")
    return f"/usr/bin/python3 {root / where}"


def _relinked(root, name, to):
    """*name* of the installed tree is a link to *to*, a guard that is not the fleet's."""
    guard = root / "guards" / to
    guard.parent.mkdir(parents=True, exist_ok=True)
    if to.endswith(".py"):
        guard.write_text("")
    else:
        (guard / "hooks").mkdir(parents=True)
        (guard / "hooks" / "gate.py").write_text("")
    link = root / "hooks-installed" / name
    link.unlink()
    link.symlink_to(guard)


def _moved_out(root):
    """The whole installed tree is a link to a folder outside the root (Prism 4137bde6a05b)."""
    outside = root.parent / "outside"
    (root / "hooks-installed").rename(outside)
    (root / "hooks-installed").symlink_to(outside)


@pytest.mark.parametrize("lookalike", [
    lambda root, gate: _own_gate(root, "profiles/p1/hooks/gate.py"),
    lambda root, gate: _own_gate(root, "workspace/any/hooks/gate.py"),
    lambda root, gate: _own_gate(root, "hooks/gate.py"),
    lambda root, gate: _relinked(root, "d-a394fdc25b88/hooks/gate.py", "other.py") or gate,
    lambda root, gate: _relinked(root, "current", "elsewhere") or gate,
    lambda root, gate: _moved_out(root) or gate,
    lambda root, gate: gate.replace("python3 ", "python3 -c'import guard' "),
    lambda root, gate: gate + " --rules=/x",
    lambda root, gate: gate.replace("python3 ", "python3 -I "),
    lambda root, gate: gate.replace("/usr/bin/python3", "/usr/local/bin/python-guard"),
    lambda root, gate: gate.replace("hooks-installed/current", "hooks-installed/d-a394fdc25b88"),
], ids=["a profile's own hooks/gate.py", "a hooks/gate.py of a workspace", "hooks/gate.py of the root",
        "gate.py is a link to another guard", "current is a link out of the installed tree", "hooks-installed is a link out of the root", "python runs other code first",
        "an argument of the profile's own", "an option its config does not have", "an interpreter of another name",
        "a release that is not the current one"])
def test_a_hook_that_only_looks_like_the_fleets_gate_refuses_placement(tmp_path, monkeypatch, lookalike):
    """P2-4 of the independent read: any ``hooks/gate.py`` below the root passed, links were not followed, and
    an argument that starts with "-" was not looked at. The pool host's gate would still have run; what was
    lost without a word was the rule of the profile's own hook."""
    root = tmp_path / "root"
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: root)
    command = lookalike(root, _installed(root))
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed, config={"hooks": {"pre_tool_call": [_gate("x", command=command)]}})
    assert placed.asked == [] and "other than the fleet's tool gate" in result["final_response"]


def test_a_forced_plugin_reload_in_the_session_process_keeps_the_gate_and_the_lease_checks(tmp_path, monkeypatch):
    """P2-5 of the independent read. A tool that does not find its provider plugin asks for a forced reload
    (image and video generation do). That emptied the hook table: the lease checks and the block on board tools
    were gone, and the gate came back from the home's config.yaml, which the placed agent can edit by shell."""
    from hermes_cli.kanban_loop_stub import derive_config
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    import yaml
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(derive_config({})))
    session_host.register_gate()
    manager, fence = get_plugin_manager(), Computer().fence
    try:
        fence.install()
        before = {event: list(hooks) for event, hooks in manager._hooks.items() if hooks}
        assert fence.before_tool_call in before["pre_tool_call"] and len(before["pre_tool_call"]) == 2
        assert before["pre_api_request"] == [fence.before_model_call]
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "m"}}))     # the agent's `sed`
        discover_plugins(force=True)
        assert {event: list(hooks) for event, hooks in manager._hooks.items() if hooks} == before
    finally:
        vars(manager).pop("discover_and_load", None)
