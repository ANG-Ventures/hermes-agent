from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("execution_from_env")  # the tests play a worker by its variables

class _DummyCLI:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.session_id = "session-123"
        self.system_prompt = "base prompt"
        self.preloaded_skills = []

    def show_banner(self):
        return None

    def show_tools(self):
        return None

    def show_toolsets(self):
        return None

    def run(self):
        return None

    def start_preloaded_skills(self):
        # The real method: main() calls it to start the background preload (t_ecfd5591).
        return _REAL_START(self)

def _real_finalize(cli_obj):
    """Call the real HermesCLI.finalize_preloaded_skills on a dummy object."""
    return _REAL_FINALIZE(cli_obj)

def _capture_real_finalize():
    import cli as cli_mod
    return cli_mod.HermesCLI.__dict__["finalize_preloaded_skills"]

_REAL_FINALIZE = _capture_real_finalize()

def _capture_real_start():
    import cli as cli_mod
    return cli_mod.HermesCLI.__dict__["start_preloaded_skills"]

_REAL_START = _capture_real_start()

def test_main_applies_preloaded_skills_to_system_prompt(monkeypatch):
    import cli as cli_mod

    created = {}

    def fake_cli(**kwargs):
        created["cli"] = _DummyCLI(**kwargs)
        return created["cli"]

    monkeypatch.setattr(cli_mod, "HermesCLI", fake_cli)
    monkeypatch.setattr(
        cli_mod,
        "build_preloaded_skills_prompt",
        lambda skills, task_id=None, excluded_loaded_names=None: ("skill prompt", ["hermes-agent-dev", "github-auth"], []),
    )

    with pytest.raises(SystemExit):
        cli_mod.main(skills="hermes-agent-dev,github-auth", list_tools=True)

    cli_obj = created["cli"]
    # The preload now runs in a background thread and is folded in at agent
    # init via finalize_preloaded_skills() (startup-latency change). Drive
    # the finalize explicitly — the same call _init_agent makes.
    _real_finalize(cli_obj)
    assert cli_obj.system_prompt == "base prompt\n\nskill prompt"
    assert cli_obj.preloaded_skills == ["hermes-agent-dev", "github-auth"]

def test_main_raises_for_unknown_preloaded_skill(monkeypatch):
    import cli as cli_mod

    created = {}

    def fake_cli(**kwargs):
        created["cli"] = _DummyCLI(**kwargs)
        return created["cli"]

    monkeypatch.setattr(cli_mod, "HermesCLI", fake_cli)
    monkeypatch.setattr(
        cli_mod,
        "build_preloaded_skills_prompt",
        lambda skills, task_id=None, excluded_loaded_names=None: ("", [], ["missing-skill"]),
    )

    with pytest.raises(SystemExit):
        cli_mod.main(skills="missing-skill", list_tools=True)

    # The all-skills-unknown hard failure now surfaces when the preload is
    # finalized (agent init), preserving the fail-loud contract.
    with pytest.raises(ValueError, match=r"Unknown skill\(s\): missing-skill"):
        _real_finalize(created["cli"])


@pytest.mark.parametrize("task", ["t_00000000", None])
def test_kanban_worker_builds_the_in_process_agent(monkeypatch, task):
    """Operator ruling 2026-12-22: a dispatcher-spawned worker keeps its own process, store and agent;
    every other classic CLI is a viewer of the shared gateway."""
    import cli as cli_mod
    import run_agent
    from hermes_cli import worker_session_store
    from hermes_cli import gateway_agent, gateway_session_store, gateway_tools, mcp_startup

    built = []

    def fake(kind):
        def build(**kwargs):
            built.append((kind, kwargs))
            raise RuntimeError("stop after construction")
        return build

    local_store = object()
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    if task:
        monkeypatch.setenv("HERMES_KANBAN_TASK", task)
    monkeypatch.setattr(run_agent, "AIAgent", fake("in_process"))
    monkeypatch.setattr(gateway_agent, "GatewayAgent", fake("gateway"))
    monkeypatch.setattr(gateway_tools, "bind", lambda _agent: None)
    monkeypatch.setattr(worker_session_store, "WorkerSessionStore", lambda *_a, **_k: local_store)
    monkeypatch.setattr(mcp_startup, "ensure_mcp_discovery_before_agent_build", lambda **_k: None)
    monkeypatch.setattr(cli_mod.HermesCLI, "_ensure_runtime_credentials", lambda self: True)
    monkeypatch.setattr(cli_mod.HermesCLI, "_ensure_gateway_session", lambda self: None)

    cli_obj = cli_mod.HermesCLI(model="m", toolsets=["terminal"])
    assert (cli_obj._session_db is local_store) is bool(task)
    assert isinstance(cli_obj._session_db, gateway_session_store.GatewaySessionStore) is not bool(task)
    assert cli_obj._init_agent() is False  # the fake constructor stops here

    [(kind, kwargs)] = built
    assert kind == ("in_process" if task else "gateway")
    assert ("model_confirm_callback" in kwargs) is not bool(task)  # AIAgent has no such parameter
