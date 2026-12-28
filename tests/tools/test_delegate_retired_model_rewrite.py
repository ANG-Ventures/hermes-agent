"""G7 (t_1e1450d1): delegate_task rewrites a RETIRED model id to its successor.

Six subagent turns went to ``gpt-6.1-sol`` after its retirement because long-lived
sessions copied ``{"model": "gpt-6.1-sol", "provider": "cpa"}`` out of their own context.
"""
import json

import pytest

from agent.subagents import spawn as delegate_tool
from hermes_cli.model_registry import retired_resolve

RETIRED = (
    "# GENERATED from config/model-registry.json\n"
    "gpt-5.6-sol cutover=2026-09-23T07:20-07:00\n"
    "gpt-6-sol cutover=2026-10-02T11:36-07:00\n"
    "gpt-6.1-sol cutover=2026-11-18T21:52-08:00  # trailing comment\n"
)
SUCCESSORS = {"_comment": "x", "successors": {"gpt-6.1-sol": "gpt-6.2-sol", "gpt-5.6-sol": "gpt-6-sol"}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    (root / "config" / "model-retired-ids.txt").write_text(RETIRED, encoding="utf-8")
    (root / "config" / "model-successors.json").write_text(json.dumps(SUCCESSORS), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def test_retired_id_rewritten_with_note(home):
    new, note, refusal = retired_resolve("gpt-6.1-sol")
    assert refusal is None
    assert new == "gpt-6.2-sol"
    assert "gpt-6.1-sol -> gpt-6.2-sol" in note and "retired" in note and "2026-11-18T21:52-08:00" in note


def test_lane_prefix_is_kept(home):
    assert retired_resolve("cpa/gpt-6.1-sol")[0] == "cpa/gpt-6.2-sol"


def test_live_id_untouched(home):
    assert retired_resolve("gpt-6.2-sol") == ("gpt-6.2-sol", None, None)
    assert retired_resolve("claude-opus-5-5") == ("claude-opus-5-5", None, None)


def test_chain_ending_on_a_retired_id_without_successor_is_not_rewritten(home):
    # gpt-5.6-sol -> gpt-6-sol, which is itself retired with no successor: never hand back a retired id.
    model, note, refusal = retired_resolve("gpt-5.6-sol")
    assert (model, note) == ("gpt-5.6-sol", None)
    assert "gpt-6-sol is retired with no successor" in refusal


@pytest.mark.parametrize("missing", ["model-retired-ids.txt", "model-successors.json"])
def test_missing_file_fails_open(home, missing):
    (home / "config" / missing).unlink()
    assert retired_resolve("gpt-6.1-sol") == ("gpt-6.1-sol", None, None)


def test_unreadable_successors_fails_open(home):
    (home / "config" / "model-successors.json").write_text("{not json", encoding="utf-8")
    assert retired_resolve("gpt-6.1-sol") == ("gpt-6.1-sol", None, None)


def _capture(monkeypatch, result):
    seen = {}

    def fake_impl(*args, **kwargs):
        seen.update(kwargs)
        return result

    monkeypatch.setattr(delegate_tool, "_delegate_task_impl", fake_impl)
    return seen


def test_delegate_task_rewrites_and_notes_the_result(home, monkeypatch):
    seen = _capture(monkeypatch, json.dumps({"status": "dispatched"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-6.1-sol", provider="cpa", parent_agent=object()))
    assert seen["model"] == "gpt-6.2-sol" and seen["provider"] == "cpa"
    assert out["status"] == "dispatched"
    assert out["model_rewritten"].startswith("model rewritten: gpt-6.1-sol -> gpt-6.2-sol")


def test_delegate_task_non_json_result_gets_a_note_line(home, monkeypatch):
    _capture(monkeypatch, "plain text")
    out = delegate_tool.delegate_task(goal="g", model="gpt-6.1-sol", parent_agent=object())
    assert out.splitlines()[0] == "plain text"
    assert out.splitlines()[1].startswith("model rewritten: gpt-6.1-sol -> gpt-6.2-sol")


def test_delegate_task_live_id_untouched(home, monkeypatch):
    seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-6.2-sol", parent_agent=object()))
    assert seen["model"] == "gpt-6.2-sol" and "model_rewritten" not in out


def test_delegate_task_force_model_keeps_the_retired_id(home, monkeypatch):
    seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-6.1-sol", force_model="prism re-cert",
                                                 parent_agent=object()))
    assert seen["model"] == "gpt-6.1-sol" and "model_rewritten" not in out


def test_delegate_task_missing_files_fail_open(home, monkeypatch):
    (home / "config" / "model-retired-ids.txt").unlink()
    seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-6.1-sol", parent_agent=object()))
    assert seen["model"] == "gpt-6.1-sol" and "model_rewritten" not in out


def test_live_agent_dispatch_forwards_force_model(monkeypatch):
    """Prism 9dbbad0141a8: the inline dispatch path (run_agent._dispatch_delegate_task) must pass force_model."""
    import run_agent

    seen = {}
    monkeypatch.setattr(delegate_tool, "delegate_task", lambda **kw: seen.update(kw) or "{}")
    run_agent.AIAgent._dispatch_delegate_task(object.__new__(run_agent.AIAgent),
                                              {"goal": "g", "model": "gpt-6.1-sol", "force_model": "prism re-cert"})
    assert seen["force_model"] == "prism re-cert"


# ── t_af1571d1: spawn resolves a literal retired id to the chain end, or refuses on a broken chain ──

def _write_successors(home, successors):
    (home / "config" / "model-successors.json").write_text(json.dumps({"successors": successors}), encoding="utf-8")


FULL_CHAIN = {"gpt-5.6-sol": "gpt-6-sol", "gpt-6-sol": "gpt-6.1-sol", "gpt-6.1-sol": "gpt-6.2-sol"}


def test_spawn_dispatches_the_chain_end_and_manifest_records_both_ids(home, tmp_path, monkeypatch):
    from agent.subagents import live_log as dll

    _write_successors(home, FULL_CHAIN)
    seen = _capture(monkeypatch, json.dumps({"status": "dispatched"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-5.6-sol", provider="openai-codex",
                                                 parent_agent=object()))
    assert (seen["model"], seen["provider"], seen["_model_requested"]) == ("gpt-6.2-sol", "openai-codex", "gpt-5.6-sol")
    assert out["model_rewritten"].startswith("model rewritten: gpt-5.6-sol -> gpt-6.2-sol")
    # The manifest the impl writes from those kwargs carries both ids; a detached re-write keeps the requested one.
    monkeypatch.setattr(dll, "live_transcript_root", lambda home=None: tmp_path / "live")
    deleg_id, _w, _p = dll.create_live_transcripts([{"goal": "g"}], model=seen["model"], provider=seen["provider"],
                                                   model_requested=seen["_model_requested"])
    manifest_path = tmp_path / "live" / deleg_id / "manifest.json"
    assert (json.loads(manifest_path.read_text())["model"],
            json.loads(manifest_path.read_text())["model_requested"]) == ("gpt-6.2-sol", "gpt-5.6-sol")
    dll.create_live_transcripts([{"goal": "g"}], model="gpt-6.2-sol", delegation_id=deleg_id)
    assert json.loads(manifest_path.read_text())["model_requested"] == "gpt-5.6-sol"


@pytest.mark.parametrize("action", ["list", "steer", "stop"])
def test_control_actions_never_look_at_model(home, monkeypatch, action):
    # Prism 63c932d646e5: a broken chain (gpt-6-sol has no successor here) must not block list/steer/stop,
    # and a retired id there is neither rewritten nor noted.
    for model in ("gpt-5.6-sol", "gpt-6.1-sol"):
        seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
        out = json.loads(delegate_tool.delegate_task(action=action, subagent_id="s1", message="m", model=model,
                                                     parent_agent=object()))
        assert seen["model"] == model and seen["action"] == action
        assert "_model_requested" not in seen and out == {"status": "ok"}


def test_alias_and_provider_colon_strings_pass_untouched(home, monkeypatch):
    # Literal ids only: no alias expansion, no provider:model re-encoding (Prism 034916cf1b96).
    import hermes_cli.model_switch as ms

    monkeypatch.setattr(ms, "resolve_model_pair_for_storage", lambda m, p=None: ("gpt-6.1-sol", "cpa"))
    for given in ("oldsol", "openai-codex:gpt-5.6-sol"):
        seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
        out = json.loads(delegate_tool.delegate_task(goal="g", model=given, parent_agent=object()))
        assert seen["model"] == given and "model_rewritten" not in out and "_model_requested" not in seen


@pytest.mark.parametrize("successors,why", [
    ({"gpt-5.6-sol": "gpt-6-sol"}, "gpt-6-sol is retired with no successor"),
    ({"gpt-5.6-sol": "gpt-6-sol", "gpt-6-sol": "gpt-5.6-sol"}, "gpt-5.6-sol loops back"),
])
def test_broken_chain_refuses_spawn_only(home, monkeypatch, successors, why):
    _write_successors(home, successors)
    seen = _capture(monkeypatch, json.dumps({"status": "dispatched"}))
    out = json.loads(delegate_tool.delegate_task(goal="g", model="gpt-5.6-sol", provider="openai-codex",
                                                 parent_agent=object()))
    assert not seen
    assert "model_retired: gpt-5.6-sol is retired" in out["error"] and why in out["error"]
    # The same model string on a control action is not refused.
    seen = _capture(monkeypatch, json.dumps({"status": "ok"}))
    assert json.loads(delegate_tool.delegate_task(action="stop", subagent_id="s1", model="gpt-5.6-sol",
                                                  parent_agent=object())) == {"status": "ok"}
