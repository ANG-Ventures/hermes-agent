"""Tests for agent/subagents/live_log.py — live subagent transcripts.

Covers:
- writer event rendering + truncation + append/flush semantics
- failure-swallowing when the target dir is unwritable
- the tool_progress_callback observe() demux (assistant/tool events in order)
- dispatch-time creation: paths pre-created with a header, manifest written
- retention pruning of stale live dirs
- delegate_task return-shape: live_transcripts in sync + background dispatch
"""

import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent.subagents import live_log as dll
from agent.subagents.live_log import (
    LiveTranscriptWriter,
    create_live_transcripts,
    live_transcript_root,
    prune_stale_live_dirs,
    update_manifest_statuses,
    wrap_progress_callback,
)


# ---------------------------------------------------------------------------
# Writer unit tests
# ---------------------------------------------------------------------------


def test_writer_precreates_file_with_header():
    w = LiveTranscriptWriter("deleg_test1", 0, "do the thing", context="some ctx")
    assert w.path is not None and w.path.exists()
    text = w.path.read_text(encoding="utf-8")
    assert "Hermes subagent live transcript" in text
    assert "delegation: deleg_test1" in text
    assert "goal: do the thing" in text
    assert "kickoff" in text
    assert "some ctx" in text
    # Lives under the hermes cache/delegation/live root, named task-<n>.log
    assert w.path.name == "task-0.log"
    assert w.path.parent.name == "deleg_test1"
    assert w.path.parent.parent == live_transcript_root()


def test_stream_deltas_buffer_and_flush_as_one_line():
    w = LiveTranscriptWriter("deleg_stream", 0, "g")
    w.add_stream_delta("Hello ")
    w.add_stream_delta("world, ")
    w.add_stream_delta("streaming.")
    # Not yet flushed
    assert "Hello world" not in w.path.read_text(encoding="utf-8")
    w.flush_stream()
    text = w.path.read_text(encoding="utf-8")
    assert "Hello world, streaming." in text
    # tool_start also flushes pending stream text first
    w.add_stream_delta("more text")
    w.tool_start("read_file", "foo.py")
    text = w.path.read_text(encoding="utf-8")
    assert text.index("more text") < text.index("-> read_file")


# ---------------------------------------------------------------------------
# observe() demux — the tool_progress_callback seam
# ---------------------------------------------------------------------------


def test_observe_maps_child_callback_events_to_lines():
    w = LiveTranscriptWriter("deleg_observe", 0, "g")
    w.observe("subagent.start", preview="kick off the goal")
    w.observe("_thinking", "first line of thinking")
    w.observe("reasoning.available", "_thinking", "deep reasoning text", None)
    w.observe("tool.started", "terminal", "ls /tmp", {"command": "ls /tmp"})
    w.observe("tool.completed", "terminal", None, None,
              duration=0.5, is_error=False, result="ok output")
    w.observe("subagent.text", preview="final reply ")
    w.observe("subagent.text", preview="streamed in parts")
    w.observe("subagent.complete", preview="short", status="completed",
              duration_seconds=3.2, summary="did the thing")
    text = w.path.read_text(encoding="utf-8")
    assert "kick off the goal" in text
    assert "first line of thinking" in text
    assert "deep reasoning text" in text
    assert "-> terminal(ls /tmp)" in text
    assert "terminal ok 0.5s: ok output" in text
    assert "final reply streamed in parts" in text
    assert "status=completed" in text
    assert "did the thing" in text


def test_finalize_records_budget_exhaustion_and_errors():
    w = LiveTranscriptWriter("deleg_final", 0, "g")
    w.finalize({"status": "failed", "exit_reason": "max_iterations",
                "error": "Subagent did not produce a response."})
    text = w.path.read_text(encoding="utf-8")
    assert "end status=failed" in text
    assert "exit_reason=max_iterations" in text
    assert "iteration budget exhausted" in text
    assert "did not produce a response" in text


def test_wrap_progress_callback_tees_and_preserves_inner():
    w = LiveTranscriptWriter("deleg_wrap", 0, "g")
    seen = []

    def inner(event_type, tool_name=None, preview=None, args=None, **kw):
        seen.append((event_type, tool_name))

    inner_flushed = []
    inner._flush = lambda: inner_flushed.append(True)

    cb = wrap_progress_callback(inner, w)
    cb("tool.started", "terminal", "echo hi", None)
    cb("_thinking", "pondering")
    assert seen == [("tool.started", "terminal"), ("_thinking", "pondering")]
    text = w.path.read_text(encoding="utf-8")
    assert "-> terminal(echo hi)" in text and "pondering" in text
    # _flush contract preserved
    cb._flush()
    assert inner_flushed == [True]


def test_wrap_progress_callback_writer_failure_does_not_block_inner():
    w = LiveTranscriptWriter("deleg_wfail", 0, "g")
    w.observe = MagicMock(side_effect=RuntimeError("disk on fire"))
    seen = []
    cb = wrap_progress_callback(lambda *a, **k: seen.append(a), w)
    cb("tool.started", "terminal", "x", None)  # must not raise
    assert len(seen) == 1


# ---------------------------------------------------------------------------
# Dispatch-time creation + manifest + retention
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delegate_task return-shape integration
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Credential redaction
# ---------------------------------------------------------------------------
#
# These transcripts land under ``cache/delegation``, which delegate_tool mounts
# READ-ONLY into remote terminal backends — so a line written here is readable
# from inside the sandbox. The rendered events are exactly the secret-bearing
# surfaces (tool args, tool results, streamed assistant text), and every other
# sink for that data already routes through the canonical redactor.

_BEARER = "sk-ant-api03-" + "R" * 24
_ENV_KEY = "sk-proj-" + "L" * 24
_AWS = "wJalrXUtnFEMIK7MDENG" + "bPxRfiCY"


def test_tool_args_are_redacted_before_hitting_disk():
    w = LiveTranscriptWriter("deleg_redact_args", 0, "g")
    w.observe(
        "tool.started",
        "terminal",
        f'curl -H "Authorization: Bearer {_BEARER}" https://api.internal',
        None,
    )
    body = w.path.read_text(encoding="utf-8")
    assert _BEARER not in body
    assert "terminal" in body, "redaction must not gut the operational detail"


def test_tool_results_are_redacted_before_hitting_disk():
    w = LiveTranscriptWriter("deleg_redact_result", 0, "g")
    w.observe(
        "tool.completed",
        "terminal",
        None,
        None,
        result=f"OPENAI_API_KEY={_ENV_KEY}\nAWS_SECRET_ACCESS_KEY={_AWS}",
        duration=0.4,
    )
    body = w.path.read_text(encoding="utf-8")
    assert _ENV_KEY not in body
    assert _AWS not in body
    assert "OPENAI_API_KEY" in body, "key NAMES stay — only the values are masked"


def test_streamed_assistant_text_is_redacted():
    w = LiveTranscriptWriter("deleg_redact_stream", 0, "g")
    w.observe("subagent.text", None, f"the key is {_ENV_KEY}")
    w.flush_stream()
    assert _ENV_KEY not in w.path.read_text(encoding="utf-8")


def test_goal_header_is_redacted():
    """The header bypasses event(); a pasted key in the goal must not survive."""
    w = LiveTranscriptWriter("deleg_redact_goal", 0, f"deploy using {_BEARER}")
    body = w.path.read_text(encoding="utf-8")
    assert _BEARER not in body
    assert "deploy using" in body


def test_manifest_goal_is_redacted():
    """manifest.json shares the mounted dir with the .log files.

    Redacting the log header while ``_write_manifest`` serialises the same goal
    verbatim would leave the credential exposed one file over — both sinks in
    ``cache/delegation/live/<id>/`` are readable from inside a sandbox.
    """
    delegation_id, _writers, _paths = create_live_transcripts(
        [{"goal": f"deploy using {_BEARER}"}]
    )

    manifest = json.loads(
        (live_transcript_root() / delegation_id / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    goal = manifest["tasks"][0]["goal"]

    assert _BEARER not in goal
    assert "deploy using" in goal, "redaction must not blank the goal entirely"


# ---------------------------------------------------------------------------
# Explicit profile home (#91996)
# ---------------------------------------------------------------------------

def test_explicit_home_pins_transcripts_across_raw_thread_boundary(tmp_path, monkeypatch):
    """Ambient resolve falls through to process HERMES_HOME when the session's
    ContextVar override is dropped by a raw threading.Thread boundary; an
    explicit home keeps transcripts + manifest under the originating profile."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    process_home = tmp_path / "process-default"
    session_home = tmp_path / "session-profile"
    process_home.mkdir()
    session_home.mkdir()

    monkeypatch.setenv("HERMES_HOME", str(process_home))
    token = set_hermes_home_override(session_home)
    out = {}
    try:
        def worker():
            _id, _writers, paths = create_live_transcripts(
                [{"goal": "profile-pinned repro"}], home=session_home,
            )
            out["paths"] = paths

        t = threading.Thread(target=worker)
        t.start()
        t.join()
    finally:
        reset_hermes_home_override(token)

    expected_root = session_home / "cache" / "delegation" / "live"
    assert out["paths"], "transcripts were created"
    for p in out["paths"]:
        assert Path(p).is_relative_to(expected_root), p
    deleg_dir = Path(out["paths"][0]).parent
    manifest = json.loads((deleg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["task_count"] == 1


def test_manifest_update_uses_same_explicit_home(tmp_path, monkeypatch):
    """update_manifest_statuses must resolve the manifest through the same
    explicit home create used, or the status write is silently lost."""
    ambient_home = tmp_path / "other-profile"
    ambient_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(ambient_home))

    home = tmp_path / "own-profile"
    home.mkdir()

    deleg_id, _writers, paths = create_live_transcripts(
        [{"goal": "pin me"}], home=home,
    )
    update_manifest_statuses(
        deleg_id,
        [{"task_index": 0, "status": "completed"}],
        home=home,
    )
    manifest = json.loads(
        (Path(paths[0]).parent / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["tasks"][0]["status"] == "completed"


def test_a_reused_id_keeps_the_id_but_not_the_other_calls_files(tmp_path):
    """A second call drawing an ID whose directory exists keeps the ID for the admission check and gets no
    writers, so neither its header nor its refusal can replace the first call's progress."""
    deleg_id, _writers, paths = create_live_transcripts([{"goal": "original"}], delegation_id="deleg_reused", home=tmp_path)
    directory = Path(paths[0]).parent
    before = {p.name: p.read_bytes() for p in directory.iterdir()}

    assert create_live_transcripts([{"goal": "duplicate"}], delegation_id=deleg_id, home=tmp_path) == (
        deleg_id, [None], [])
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before


@pytest.mark.parametrize("handed_over", [True, False], ids=["own process", "re-run after a restart"])
def test_a_unit_run_by_another_process_settles_the_folder_its_dispatch_made(tmp_path, monkeypatch, handed_over):
    """A background unit runs in its own process, after its dispatch made the live folder. It must stream into that
    folder and settle it there: the parent can read the outcome before its own turn ends."""
    from agent.subagents import routes, spawn

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # The parent's copy is cut to 2,000 characters and not redacted; its tail starts right after the field name.
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: False)
    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {"max_summary_chars": 2000})
    opaque = "q7Zr2Lm9" * 3
    tail = f"{opaque} " + "z" * (499 - len(opaque))
    answer = f"Finding 1: wrong press.\nFinding 2: {_ENV_KEY}\n" + "detail\n" * 700 + "MY_SERVICE_TOKEN=" + tail
    deleg_id, _writers, (log,) = create_live_transcripts([{"goal": "review it"}], model_requested="old-id")
    dispatched = Path(log).read_text(encoding="utf-8")

    def run_child(_index, _goal, child, _parent, **_kw):
        child.tool_progress_callback("tool.started", "read_file", "src/parser.py", None)
        return {"task_index": 0, "status": "completed", "exit_reason": "completed", "api_calls": 1,
                "duration_seconds": 1.0, "summary": answer}

    child = MagicMock(tool_progress_callback=lambda *_a, **_kw: None, _delegate_role="leaf", _subagent_id="sa-0")
    monkeypatch.setattr(spawn, "_build_child_agent", lambda **_kw: child)
    monkeypatch.setattr(spawn, "_run_single_child", run_child)
    creds = dict.fromkeys(("provider", "base_url", "api_key", "api_mode", "command", "args"), None) | {"model": "m"}
    for owner in (routes, spawn):
        monkeypatch.setattr(owner, "_resolve_delegation_credentials", lambda *_a, **_kw: creds)
    parent = MagicMock(_delegate_depth=0, session_id="parent", _interrupt_requested=False, _active_children=[],
                       _active_children_lock=None)
    record = {"delegation_id": deleg_id, "live_delegation_id": deleg_id if handed_over else None,
              "execution": {"fallback_chain": []}}
    out = json.loads(spawn.delegate_task(tasks=[{"goal": "review it"}], parent_agent=parent, _recovery_spec=record))
    assert out["results"][0]["status"] == "completed", out
    assert out["results"][0]["summary_truncated"] and opaque in out["results"][0]["summary"]

    directory = Path(log).parent
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    (task,) = manifest["tasks"]
    assert task["status"] == "completed" and manifest["completed"]
    assert manifest["model_requested"] == "old-id"
    transcript = Path(log).read_text(encoding="utf-8")
    assert transcript.startswith(dispatched), "what the dispatch (or an earlier attempt) wrote is kept"
    assert "-> read_file(src/parser.py)" in transcript and "end status=completed" in transcript
    result = Path(task["result"])
    assert result.parent == directory
    text = result.read_text(encoding="utf-8")
    assert "status: completed" in text and "Finding 1: wrong press.\nFinding 2: " in text
    assert text.count("detail\n") == 700, "the whole answer, not the parent's excerpt"
    assert _ENV_KEY not in text and opaque not in text


@pytest.mark.parametrize("finalized", [True, False], ids=["whole answer passed in", "entry only"])
def test_a_structured_result_file_masks_numbers_and_claims_no_schema_pass(tmp_path, monkeypatch, finalized):
    """The file holds a redacted copy, so the parent's verdict on its own copy says nothing about it."""
    from agent.subagents.results import _finalize_child_results

    monkeypatch.setattr("agent.redact._redact_enabled", lambda: False)
    deleg_id, _writers, (log,) = create_live_transcripts([{"goal": "a"}], home=tmp_path)
    data = {"api_key": 123456789012345678, "password": "q7Zr2Lm9" * 3, "count": 42, "note": 'KEY=a, "b"'}
    entry = {"task_index": 0, "status": "completed", "summary": json.dumps(data), "schema_valid": True}
    answers = _finalize_child_results([entry], [{"goal": "a"}], [], None) if finalized else None

    def written():
        update_manifest_statuses(deleg_id, [entry], home=tmp_path, answers=answers)
        return (Path(log).parent / "task-0.result.md").read_text(encoding="utf-8")

    text = written()
    saved = json.loads(text[text.index("{"):])
    assert saved["api_key"] == "***" and saved["password"] != data["password"] and saved["count"] == 42
    assert "schema_valid" not in text
    assert json.loads(entry["summary"]) == data and entry["schema_valid"] is True, "the parent's copy is unchanged"
    entry["schema_valid"] = False
    assert "schema_valid: False" in written()


def test_a_child_still_running_past_its_wait_has_no_result_file(tmp_path):
    """``timed_out_running`` is not an end: only the child's late completion writes the result."""
    deleg_id, _writers, (log,) = create_live_transcripts([{"goal": "slow"}], home=tmp_path)

    def task():
        return json.loads((Path(log).parent / "manifest.json").read_text(encoding="utf-8"))["tasks"][0]

    update_manifest_statuses(deleg_id, [{"task_index": 0, "status": "timed_out_running", "error": "still working"}],
                             home=tmp_path)
    assert "result" not in task()
    update_manifest_statuses(deleg_id, [{"task_index": 0, "status": "completed", "summary": "late answer"}], home=tmp_path)
    assert "late answer" in Path(task()["result"]).read_text(encoding="utf-8")


def test_manifest_records_inherited_child_model(tmp_path):
    """With delegation.model blank the dispatch-time model is None; the manifest must still name what ran (#123452)."""
    deleg_id, _writers, paths = create_live_transcripts([{"goal": "a"}, {"goal": "b"}], home=tmp_path)
    update_manifest_statuses(deleg_id, [{"task_index": 0, "status": "completed", "model": "parent/model"},
                                        {"task_index": 1, "status": "completed", "model": "parent/model"}], home=tmp_path)
    manifest = json.loads((Path(paths[0]).parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["model"] == "parent/model"
    assert [t["model"] for t in manifest["tasks"]] == ["parent/model", "parent/model"]


def test_parent_without_session_db_warns_and_skips_pin(caplog):
    """A parent with no persistence handle cannot be pinned; the skip must be
    observable (ambient fallback is the #91996 failure mode), not silent."""
    import logging as _logging

    from agent.subagents.spawn import _parent_live_home

    parent = MagicMock(spec=[])  # no persistence attribute at all

    with caplog.at_level(_logging.WARNING, logger="agent.subagents.spawn"):
        assert _parent_live_home(parent) is None
    assert any("home pinning skipped" in r.getMessage() for r in caplog.records), (
        "the ambient fallback must leave a warning trace"
    )


def test_parent_session_db_pins_home():
    from agent.subagents.spawn import _parent_live_home

    parent = MagicMock(spec=["persistence"])
    parent.persistence.scope.profile_dir = Path("/prof")

    assert _parent_live_home(parent) == Path("/prof")


def test_prune_sweeps_the_pinned_root_not_ambient(tmp_path, monkeypatch):
    """Retention must clean where the dispatch writes: stale dirs under the
    pinned home are removed by that home's dispatches; a stale dir under the
    ambient root is NOT this dispatch's business."""
    ambient_home = tmp_path / "ambient"
    pinned_home = tmp_path / "pinned"
    ambient_home.mkdir()
    pinned_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(ambient_home))

    stale_age = time.time() - (dll.LIVE_RETENTION_DAYS + 1) * 86400
    stale_pinned = pinned_home / "cache" / "delegation" / "live" / "old-deleg"
    stale_pinned.mkdir(parents=True)
    os.utime(stale_pinned, (stale_age, stale_age))
    stale_ambient = (
        ambient_home / "cache" / "delegation" / "live" / "other-profile-deleg"
    )
    stale_ambient.mkdir(parents=True)
    os.utime(stale_ambient, (stale_age, stale_age))

    create_live_transcripts([{"goal": "sweep my own root"}], home=pinned_home)

    assert not stale_pinned.exists(), "pinned home's own stale dir must be pruned"
    assert stale_ambient.exists(), "ambient root is not this dispatch's root"


def test_stale_dirs_are_swept_once_an_hour_not_at_every_start(tmp_path, monkeypatch):
    """t_a915cd39: 18,810 folders were checked before every helper start, about 12 s each time."""
    import agent.subagents.live_log as dll

    now = [1000.0]
    monkeypatch.setattr(dll.time, "monotonic", lambda: now[0])
    swept = []
    prune = dll.prune_stale_live_dirs
    monkeypatch.setattr(dll, "prune_stale_live_dirs", lambda *a, **kw: swept.append(kw["root"]) or prune(*a, **kw))
    roots = [dll.live_transcript_root(tmp_path), dll.results_folder.root(tmp_path)]

    create_live_transcripts([{"goal": "first"}], home=tmp_path)
    now[0] += 3599
    create_live_transcripts([{"goal": "second"}], home=tmp_path)
    assert swept == roots, "the second start inside the hour swept again"

    create_live_transcripts([{"goal": "another profile"}], home=tmp_path / "other")
    assert len(swept) == 4, "each home has its own hour"
    now[0] += 1
    create_live_transcripts([{"goal": "third"}], home=tmp_path)
    assert swept[4:] == roots


def test_manifest_includes_model_and_provider():
    """The manifest.json should record the model and provider used for the delegation."""
    delegation_id, _writers, _paths = create_live_transcripts(
        [{"goal": "task 1"}, {"goal": "task 2"}],
        model="openrouter/gpt-4o",
        provider="openrouter",
    )

    manifest = json.loads(
        (live_transcript_root() / delegation_id / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["model"] == "openrouter/gpt-4o"
    assert manifest["provider"] == "openrouter"
    # tasks array should not be affected
    assert len(manifest["tasks"]) == 2




def test_no_file_in_the_dispatch_directory_carries_the_raw_key():
    """Whole-directory sweep: every artefact dispatch writes is covered."""
    delegation_id, _writers, _paths = create_live_transcripts(
        [{"goal": f"deploy using {_BEARER}"}, {"goal": "second task"}]
    )

    directory = live_transcript_root() / delegation_id
    written = sorted(p.name for p in directory.iterdir())

    assert "manifest.json" in written
    assert any(name.endswith(".log") for name in written)
    for path in directory.iterdir():
        assert _BEARER not in path.read_text(encoding="utf-8"), (
            f"{path.name} leaked the credential"
        )


def test_redaction_covers_every_helper_via_the_event_chokepoint():
    """Any helper that reaches disk goes through event(), so all are covered."""
    w = LiveTranscriptWriter("deleg_redact_all", 0, "g")
    w.assistant_text(f"a {_ENV_KEY}")
    w.thinking(f"b {_ENV_KEY}")
    w.tool_start("terminal", f"c {_ENV_KEY}")
    w.tool_result("terminal", result=f"d {_ENV_KEY}")
    w.marker(f"e {_ENV_KEY}")
    w.finalize({"status": "error", "error": f"f {_ENV_KEY}"})
    body = w.path.read_text(encoding="utf-8")
    assert _ENV_KEY not in body, "a write path escaped the redactor"


def test_benign_transcript_content_is_untouched():
    """Redaction must not mangle ordinary transcript text."""
    w = LiveTranscriptWriter("deleg_redact_benign", 0, "refactor the parser")
    w.observe("tool.started", "read_file", "src/parser.py", None)
    w.observe("tool.completed", "read_file", None, None, result="def parse(x): ...", duration=1.5)
    body = w.path.read_text(encoding="utf-8")
    assert "src/parser.py" in body
    assert "def parse(x)" in body
    assert "refactor the parser" in body
