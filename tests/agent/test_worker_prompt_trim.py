"""A worker's prompt leaves out text it cannot use (t_1993506d).

1. Folded skill stubs (``metadata.hermes.redirect_to``) are not in the skills index; they still load by
   name and skill_search still finds them.
2. The KANBAN_GUIDANCE "Orchestrator mode" block goes only to a card that decomposes.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

import tools.skill_search as ss
import tools.skills_tool as st
from agent import prompt_builder as pb

STUB_DESC = "Folded into fd-leaks (gateway zebrafish leak)."


def _skill(root, name, description, *, redirect=None, body="", category="ops"):
    d = root / category / name
    d.mkdir(parents=True, exist_ok=True)
    meta = f"metadata:\n  hermes:\n    redirect_to: {redirect}\n" if redirect is not None else ""
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {json.dumps(description)}\n{meta}---\n# {name}\n{body}\n", encoding="utf-8")


def _write_config(home, text):
    cfg = home / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    stamp = time.time() + 1  # a new stat signature, so no config cache serves the previous body
    os.utime(cfg, (stamp, stamp))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "skills").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(h))

    def clear():
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        ss.clear_cache()
        st._SKILLS_CACHE.clear()
    clear()
    yield h
    clear()


@pytest.fixture
def local_stub(home):
    root = home / "skills"
    _skill(root, "fd-leaks", "Attribute and fix an fd leak", body="The current procedure.")
    _skill(root, "gateway-fd-leak", STUB_DESC, redirect="fd-leaks",
           body="Folded into `fd-leaks`. Load the `fd-leaks` skill.")
    for i in range(8):
        _skill(root, f"filler-{i}", f"generic helper number {i}")
    return home


# ── 1. skills index ──────────────────────────────────────────────────────────

def test_index_leaves_out_local_stub_on_scan_and_on_snapshot(local_stub):
    scanned = pb.build_skills_system_prompt()
    assert "fd-leaks" in scanned
    assert "gateway-fd-leak" not in scanned
    assert (local_stub / ".skills_prompt_snapshot.json").exists()
    pb.clear_skills_system_prompt_cache()  # keep the disk snapshot: the next build reads it
    assert pb.build_skills_system_prompt() == scanned


def test_index_leaves_out_stub_in_external_dir(home, tmp_path):
    ext = tmp_path / "shared"
    _skill(ext, "fd-leaks", "Attribute and fix an fd leak")
    _skill(ext, "gateway-fd-leak", STUB_DESC, redirect="fd-leaks")
    _write_config(home, f"skills:\n  external_dirs:\n    - {ext}\n")
    first = pb.build_skills_system_prompt()
    pb.clear_skills_system_prompt_cache()  # second build reads the per-file parse cache
    for index in (first, pb.build_skills_system_prompt()):
        assert "fd-leaks" in index
        assert "gateway-fd-leak" not in index


def test_snapshot_written_before_this_change_is_rebuilt(local_stub):
    pb.build_skills_system_prompt()
    path = local_stub / ".skills_prompt_snapshot.json"
    old = json.loads(path.read_text())
    old["version"] = 3
    for entry in old["skills"]:
        entry.pop("redirect_to", None)
    path.write_text(json.dumps(old))
    pb.clear_skills_system_prompt_cache()
    assert "gateway-fd-leak" not in pb.build_skills_system_prompt()


@pytest.mark.parametrize("value", ["''", "null"])
def test_empty_redirect_is_not_a_stub(home, value):
    _skill(home / "skills", "plain", "A normal skill", redirect=value)
    assert "plain" in pb.build_skills_system_prompt()


def test_kill_switch_lists_stubs_again_without_a_cache_clear(local_stub):
    assert "gateway-fd-leak" not in pb.build_skills_system_prompt()
    _write_config(local_stub, "skills:\n  index_hide_redirects: false\n")
    assert STUB_DESC in pb.build_skills_system_prompt()


def test_stub_still_loads_by_name_and_names_its_target(local_stub):
    view = json.loads(st.skill_view("gateway-fd-leak"))
    assert view["success"] is True
    assert "Load the `fd-leaks` skill" in view["content"]
    assert json.loads(st.skill_view("fd-leaks"))["success"] is True


def test_skill_search_still_matches_the_stub_and_returns_its_target(local_stub):
    """"zebrafish" is only in the stub: a hit proves the stub is still indexed, and the row is its target."""
    entries = {e["name"]: e for e in st.find_all_skills()}
    assert entries["gateway-fd-leak"]["description"] == STUB_DESC
    found = json.loads(ss.skill_search("zebrafish"))
    assert [r["name"] for r in found["results"]] == ["fd-leaks"]


# ── 2. orchestrator block ────────────────────────────────────────────────────

def _card(**kw):
    return SimpleNamespace(**{"title": "Fix a bug", "body": "Repo: x/y", "assignee": "coder", "skills": None, **kw})


@pytest.mark.parametrize("card, cfg, expected", [
    (_card(), {}, False),
    (_card(body=None, title=None), {}, False),
    (_card(assignee="planner"), {"orchestrator_profile": "planner"}, True),
    (_card(assignee="planner"), {"orchestrator_profile": ""}, False),
    (_card(assignee=None), {"orchestrator_profile": None}, False),
    (_card(skills=["kanban-orchestrator"]), {}, True),
    (_card(title="Decompose the billing PRD"), {}, True),
    (_card(body="This is a decomposition card."), {}, True),
    (_card(body="Do not mint a card of your own."), {}, False),
])
def test_which_cards_decompose(card, cfg, expected):
    from hermes_cli.kanban_worker_policy import card_decomposes
    assert card_decomposes(card, cfg) is expected


def test_guidance_without_the_block_is_the_full_text_minus_the_block(monkeypatch):
    monkeypatch.setenv(pb.KANBAN_DECOMPOSES_ENV, "0")
    worker = pb.kanban_guidance()
    assert "Orchestrator mode" not in worker and "Decision ownership" not in worker
    assert pb.KANBAN_ORCHESTRATOR_GUIDANCE.startswith("## Orchestrator mode\n")
    assert pb.KANBAN_GUIDANCE.replace(pb.KANBAN_ORCHESTRATOR_GUIDANCE, "", 1) == worker
    assert "\n\n## Reference details that change outcomes\n" in worker


@pytest.mark.parametrize("stamp", [None, "", "1"])
def test_decomposing_or_unstamped_worker_gets_the_full_text(monkeypatch, stamp):
    """No stamp = a dispatcher that predates the change, or the kill switch: never drop text on a guess."""
    if stamp is None:
        monkeypatch.delenv(pb.KANBAN_DECOMPOSES_ENV, raising=False)
    else:
        monkeypatch.setenv(pb.KANBAN_DECOMPOSES_ENV, stamp)
    assert pb.kanban_guidance() == pb.KANBAN_GUIDANCE


@pytest.mark.parametrize("stamp, has_block", [("0", False), ("1", True)])
def test_both_prompt_paths_follow_the_stamp(monkeypatch, stamp, has_block, kanban_worker):
    import model_tools
    from agent.agent_init import _load_tools
    from agent.system_prompt import _tool_guidance_block

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    monkeypatch.setenv(pb.KANBAN_DECOMPOSES_ENV, stamp)
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr(model_tools, "get_tool_definitions", lambda **_kw: [{"function": {"name": "kanban_show"}}])
    agent = SimpleNamespace(quiet_mode=True)
    _load_tools(agent, enabled_toolsets=["kanban"], disabled_toolsets=None)
    fallback = _tool_guidance_block(SimpleNamespace(valid_tool_names={"kanban_show"}))
    for text in (agent._kanban_worker_guidance, fallback):
        assert "# Kanban task execution protocol" in text
        assert ("## Orchestrator mode" in text) is has_block


@pytest.mark.parametrize("title, config, expected", [
    ("Fix a bug", "", "0"),
    ("Decompose the billing PRD", "", "1"),
    ("Fix a bug", "kanban:\n  orchestrator_guidance_gate: false\n", None),
])
def test_dispatcher_stamps_the_worker(home, tmp_path, monkeypatch, title, config, expected):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_workspace as kbw

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs.get("env", {})
        return SimpleNamespace(pid=99999)

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    # A dispatcher running inside a worker must not hand its own stamp on.
    monkeypatch.setenv(pb.KANBAN_DECOMPOSES_ENV, "inherited")
    _write_config(home, config)
    kb.init_db()
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, kb.create_task(conn, title=title, assignee="some-profile"))
        kbd._default_spawn(task, str(kbw.resolve_workspace(task)))
    assert captured["env"].get(pb.KANBAN_DECOMPOSES_ENV) == expected
