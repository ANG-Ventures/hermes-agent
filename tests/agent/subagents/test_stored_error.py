"""A unit's error is stored without the credentials of any URL it names, whichever path writes it.

One function does it, ``agent.subagents.redaction.stored_error``; the last test reads the source for a write of a
unit's outcome that goes around it.
"""

import ast
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent.subagents import background, live_log
from agent.subagents.redaction import read_log_tail, redact_child_result, stored_error
from tools import async_delegation_store as store
from tools import delegate_detached, delegation_unit_worker
from tools.delegation_store import spill

REPO = Path(__file__).resolve().parents[3]
# Values no credential pattern knows: only dropping the whole query and userinfo removes them.
URL = "https://hunteruser:hunterpass@llm-proxy.example:8443/v1/chat?route=hunterquery&region=us#hunterfrag"
SHOWN = "https://llm-proxy.example:8443/v1/chat"
ERROR = f"Cannot resolve a key for delegation.base_url: no route to {URL}. Set delegation.api_key."


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    background._reset_for_tests()
    yield root
    background._reset_for_tests()


@pytest.mark.parametrize("text,stored", [
    (URL, SHOWN),
    (f"'{URL}': bad", f"'{SHOWN}': bad"),
    (f"(see {URL}).", f"(see {SHOWN})."),
    ("HTTPS://U:hunter@H.example?hunter", "HTTPS://H.example"),
    ("http://u:hunter@[::1]:8080/v1?k=hunter", "http://[::1]:8080/v1"),
    ("https://h.example/v1?k=hunt'hunter\"hunter", "https://h.example/v1"),
    ("['https://h.example?k=hunter','https://u:hunter@i.example/v1']", "['https://h.example"),
    ("https://a.example/v1,https://u:hunter@b.example/v1", "https://a.example/v1,https://b.example/v1"),
    ("GET 'https://h.example/?token=hunt'hunter': refused", "GET 'https://h.example/': refused"),
    ("GET 'https://h.example/?token=';(hunter)': refused", "GET 'https://h.example/)': refused"),
    ('{"url":"https://h.example/v1?k=hunter","code":"refused"} x', '{"url":"https://h.example/v1"} x'),
    ('{"url": "https://h.example/v1", "code": "refused"}', '{"url": "https://h.example/v1", "code": "refused"}'),
    ("https://u:hunter/hunter@h.example/v1", "(unparseable url)"),
    ("https://hunter:1234/hunter@h.example/v1", "(unparseable url)"),
    ("https://hunter:1234?hunter@h.example/v1", "(unparseable url)"),
    ("https://u:p@hunter:1234/hunter@h.example/v1", "(unparseable url)"),
    ("https://u:hunter?hunter@h.example/v1", "(unparseable url)"),
    ("https://u:h@hunter/hunter@h.example/v1", "(unparseable url)"),
    ("[https://h.example:80] http://localhost:8080/v1, a?b=c", "[https://h.example:80] http://localhost:8080/v1, a?b=c"),
    ("HTTP 404 at https://h.example/@scope/pkg@1.2", "HTTP 404 at https://h.example/@scope/pkg@1.2"),
])
def test_a_url_keeps_scheme_host_and_path(text, stored):
    assert stored_error(text) == stored
    assert stored_error(stored) == stored


def test_only_the_error_of_a_stored_result_is_cut():
    result = {"summary": f"read {SHOWN}?page=2", "error": {"message": ERROR}, "results": [{"error": ERROR}]}
    stored = redact_child_result(result)
    assert stored["summary"] == result["summary"]
    assert "hunter" not in json.dumps(stored)


# ── each write path ─────────────────────────────────────────────────────────


def _dispatch(did="deleg_u1"):
    spec = {"profile": "default", "source": {"kind": "single", "tasks": [{"goal": "g"}]},
            "execution": {"model": "m"},
            "route": {"session_key": "k", "parent_session_id": "p", "platform": "telegram", "profile": "default"}}
    record, why = store.persist_dispatch(delegation_id=did, durable_spec=spec, boot_id="1:1.0", dispatched_at=time.time())
    assert record is not None, why
    background._persist_dispatch({"delegation_id": did, "session_key": "k", "goal": "g", "dispatched_at": time.time()})
    return did, record["attempt"]["attempt_id"]


def _fail_attempt(home):
    assert store.fail_attempt(*_dispatch(), ERROR)


def _runner_result(home):
    did, attempt = _dispatch()
    assert store.append_terminal(did, attempt, {"error": ERROR, "results": [{"task_index": 0, "error": ERROR}]}, "error")


def _spilled(home):
    did, attempt = _dispatch()
    with store.locked_registry(home), pytest.raises(spill.ResultSpilled):
        # The lock is held here, so the result only reaches its spill file.
        raised = []

        def write():
            try:
                store.append_terminal(did, attempt, {"error": ERROR}, "error", budget_seconds=0.2)
            except spill.ResultSpilled as exc:
                raised.append(exc)

        thread = threading.Thread(target=write)
        thread.start()
        thread.join()
        raise raised[0]


def _failed_recovery(home):
    did, _ = _dispatch()
    with store.locked_registry(home) as registry:
        store._fail_recovery_record(registry["records"][did], ERROR, time.time(), home=home, emit_event=True,
                                    event_suffix="stale")


def _cancelled(home):
    _dispatch()
    assert store.cancel_matching(session_key="k", parent_session_id="p", reason=ERROR) == 1
    background._sync_canonical_terminals(None)


def _undeliverable(home):
    """A failure recorded by a build that stored the text as it was, mirrored by this one."""
    did, _ = _dispatch()
    record = {"state": "failed", "attempt": {"generation": 0, "attempt_id": "a"},
              "terminal": {"status": "error", "completed_at": 1.0, "error": ERROR}}
    _, undeliverable, _ = background._canonical_evidence({"records": {did: record}}, [did], None)
    with background._ledger() as ledger:
        ledger.delegation_mirror.sync_terminals(completions=(), undeliverable=undeliverable)


def _undeliverable_result(home):
    """The same, where the old record kept the runner's whole result."""
    did, _ = _dispatch()
    record = {"state": "failed", "attempt": {"generation": 0, "attempt_id": "a"},
              "terminal": {"status": "error", "completed_at": 1.0, "result": {"error": ERROR, "results": [{"error": ERROR}]}}}
    _, undeliverable, _ = background._canonical_evidence({"records": {did: record}}, [did], None)
    with background._ledger() as ledger:
        ledger.delegation_mirror.sync_terminals(completions=(), undeliverable=undeliverable)


def _ledger_completion(home):
    did, _ = _dispatch()
    result = {"status": "error", "error": ERROR}
    background._persist_completion({"type": "async_delegation", "delegation_id": did, **result}, result)


def _finished_child(home):
    did, _ = _dispatch()
    background.record_unit_child(did, {"task_index": 0, "status": "error", "error": ERROR})


def _manifest(home):
    live_log.create_live_transcripts([{"goal": "g"}], delegation_id="deleg_m")
    live_log.settle_unfinished("deleg_m", "error", ERROR, home)


def _transcript(home):
    writer = live_log.LiveTranscriptWriter("deleg_t", 0, "g")
    writer.finalize({"status": "error", "error": ERROR})


def _transcript_progress(home):
    """A child that left no summary reports its error as the preview and the summary."""
    writer = live_log.LiveTranscriptWriter("deleg_t", 0, "g")
    writer.observe("subagent.complete", None, ERROR, None, status="failed", summary=ERROR)


def _detached_result(home):
    delegate_detached._child_main(home, code_moved=ERROR)


def _unit_crash(home, monkeypatch, message=ERROR):
    from hermes_cli import kanban_db as kb
    from tools import async_delegation_kanban as akb

    monkeypatch.setenv("HERMES_KANBAN_BOARD", "delegations")
    kb.create_board("delegations")
    did, attempt = _dispatch()
    with kb.connect_closing(board="delegations") as conn:
        card = kb.create_task(conn, title="t", assignee="default", board="delegations",
                              body=akb.card_body(did, attempt, home))
        kb.claim_task(conn, card)
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    monkeypatch.setattr(delegation_unit_worker, "_isolate_process_checkpoint", lambda task_id: None)

    def no_parent(record):
        raise RuntimeError(message)

    delegation_unit_worker.run(parent_factory=no_parent)


def _unit_crash_cut_inside_the_url(home, monkeypatch):
    """The stored end of the traceback begins in the middle of the query, where no scheme says it is a URL."""
    kept = URL[URL.index("hunterquery"):]
    _unit_crash(home, monkeypatch, f"{URL} {'x' * (1998 - len(kept))}")


def _everything_stored(home):
    """Every file under the home, and the ledger's rows (its newest may still be in the WAL)."""
    text = "".join(p.read_bytes().decode("utf-8", "replace") for p in home.rglob("*") if p.is_file())
    if (home / "state.db").exists():
        with closing(sqlite3.connect(home / "state.db")) as conn:
            text += json.dumps(conn.execute("SELECT event_json, result_json FROM async_delegations").fetchall())
    return text


@pytest.mark.parametrize("write", [
    _fail_attempt, _runner_result, _spilled, _failed_recovery, _cancelled, _undeliverable, _undeliverable_result,
    _ledger_completion, _finished_child, _manifest, _transcript, _transcript_progress, _detached_result, _unit_crash,
    _unit_crash_cut_inside_the_url])
def test_no_write_path_stores_the_credentials_of_a_url(write, home, monkeypatch, capsys):
    write(home, monkeypatch) if write.__name__.startswith("_unit_crash") else write(home)
    stored = _everything_stored(home)
    assert "hunter" not in stored
    assert SHOWN in stored, "nothing was stored"
    assert "hunter" not in capsys.readouterr().out  # the unit's card log


def test_a_log_tail_never_starts_inside_a_url(tmp_path):
    log = tmp_path / "child.log"
    log.write_text(f"{URL} refused\n", encoding="utf-8")
    for limit in range(1, len(URL) + 20):
        assert "hunter" not in stored_error(read_log_tail(log, limit))
    assert read_log_tail(log) == log.read_text(encoding="utf-8")
    log.write_text("old\nPermissionError: denied", encoding="utf-8")
    assert read_log_tail(log, 23) == "PermissionError: denied"  # the cut is at the start of a word


# ── no write goes around it ─────────────────────────────────────────────────

#: What returns text a record may keep: ``stored_error``, and the projections of a whole result built on it.
CLEANERS = {"stored_error", "with_stored_errors", "redact_child_result", "redact_completion_event",
            "_redacted_output", "_redacted_for_archive", "_terminal_payload"}
#: Calls that are clean when these arguments are. A restart notice has no error field.
PASS_ON = {"_envelope_safe": (0,), "_one_line": (0,), "_redact": (0,), "str": (0,), "_canonical_completion": (0, 1),
           "_restart_payload": ()}
#: The calls that store a unit's outcome, and the arguments that can hold its error.
STORES = {"DelegationRecovery": ("event", "result"), "GaveUpCompletion": ("event", "result"),
          "UndeliverableTerminal": ("result",), "record_delegation_completion": ("event", "result"),
          "record_unit_child": ("entry",), "sync_completion": (0,), "write_or_spill": (2,), "_write_result": (1,),
          "remote.complete": (0, 1), "remote.child": (1,)}
#: Fields of a stored dict that hold an error, or a result with one.
ERROR_FIELDS = {"error", "reason", "result", "payload", "event"}
RECORD_FIELDS = {"terminal", "cancel_attribution"}
#: Functions whose arguments their one caller has cleaned already, before it takes the registry lock.
HANDED_CLEAN = {"_append_terminal_once"}


def _name(call):
    func = call.func
    if isinstance(func, ast.Attribute):
        return f"remote.{func.attr}" if getattr(func.value, "id", "") == "remote" else func.attr
    return getattr(func, "id", "")


def _constants(node):
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


class _Writes:
    """The stores of a unit's outcome in one module, each with whether its text came out of a cleaner."""

    def __init__(self, source):
        tree = ast.parse(source)
        self.functions = [f for owner in (tree, *(c for c in tree.body if isinstance(c, ast.ClassDef)))
                          for f in owner.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def found(self, *, manifest=False):
        return [(f"{function.name}:{store}", all(self.clean(value, function, line) for value in values))
                for function in self.functions for store, line, values in self._stores(function, manifest)]

    @staticmethod
    def _stores(function, manifest):
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                name, args = _name(node), dict(enumerate(node.args)) | {k.arg: k.value for k in node.keywords}
                if name == "append" and "outbox" in _constants(node.func):
                    yield "outbox", node.lineno, node.args
                elif name == "_write_json" and "result.json" in _constants(node.args[0]):
                    yield "result.json", node.lineno, node.args[1:]
                elif values := [args[key] for key in STORES.get(name, ()) if key in args]:
                    yield name, node.lineno, values
            elif isinstance(node, ast.Assign) and isinstance(target := node.targets[0], ast.Subscript):
                field = getattr(target.slice, "value", None)
                inside = getattr(getattr(target.value, "slice", None), "value", None)
                of_record = "record" in {n.id for n in ast.walk(target.value) if isinstance(n, ast.Name)}
                if (of_record and (field in RECORD_FIELDS or (inside in RECORD_FIELDS and field in ERROR_FIELDS))
                        or manifest and field == "error"):
                    yield str(field), node.lineno, [node.value]

    def clean(self, node, function, line):
        def each(nodes):
            return all(self.clean(n, function, line) for n in nodes)

        match node:
            case ast.Constant():
                return True
            case ast.Call() if _name(node) in CLEANERS:
                return True
            case ast.Call() if _name(node) in PASS_ON:
                return each(node.args[i] for i in PASS_ON[_name(node)])
            case ast.Call(func=ast.Attribute(attr="get", value=value)) | ast.Attribute(value=value) | ast.Subscript(value=value):
                return self.clean(value, function, line)
            case ast.Dict():
                return each(v for k, v in zip(node.keys, node.values) if k is None or getattr(k, "value", None) in ERROR_FIELDS)
            case ast.DictComp():
                return self.clean(node.value, function, line)
            case ast.IfExp():
                return each((node.body, node.orelse))
            case ast.Name():
                return self._clean_name(node.id, function, line)
        return False

    def _clean_name(self, name, function, line):
        """By its last assignment above ``line``; a parameter of ``HANDED_CLEAN`` by what every call passes."""
        last = None
        for node in ast.walk(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.lineno < line and node.value is not None:
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                pairs = [(target, node.value)]
                if isinstance(target, ast.Tuple):
                    values = node.value.elts if isinstance(node.value, ast.Tuple) else [node.value] * len(target.elts)
                    pairs = list(zip(target.elts, values))
                for one, value in pairs:
                    if getattr(one, "id", None) == name and (last is None or node.lineno > last[0]):
                        last = node.lineno, value
        if last is not None:
            return self.clean(last[1], function, last[0])
        parameters = [a.arg for a in (*function.args.args, *function.args.kwonlyargs)]
        if name not in parameters or function.name not in HANDED_CLEAN:
            return False
        passed = [(dict(zip(parameters, call.args)) | {k.arg: k.value for k in call.keywords}, caller, call.lineno)
                  for caller in self.functions if caller is not function
                  for call in ast.walk(caller) if isinstance(call, ast.Call) and _name(call) == function.name]
        return bool(passed) and all(name in args and self.clean(args[name], caller, at) for args, caller, at in passed)


def _writes(relative, source):
    in_delegation = relative.startswith("agent/subagents/") or "delegat" in relative
    writes = _Writes(source).found(manifest=relative == "agent/subagents/live_log.py")
    return [(where, ok) for where, ok in writes if in_delegation or where.rpartition(":")[2] in STORES]


def test_every_store_of_a_units_error_goes_through_the_one_function():
    """A new write of a unit's outcome fails here until its text comes out of ``stored_error``."""
    found = []
    marks = (*STORES, "outbox", "result.json", *RECORD_FIELDS)
    for root in ("agent", "cron", "gateway", "plugins", "tools", "tui_gateway", "hermes_cli"):
        for path in (REPO / root).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "delegation" in source and any(mark.rpartition(".")[2] in source for mark in marks):
                relative = path.relative_to(REPO).as_posix()
                found += [(f"{relative}:{where}", ok) for where, ok in _writes(relative, source)]
    assert not [where for where, ok in found if not ok]
    stores = {where.rpartition(":")[2] for where, _ in found}
    assert stores >= set(STORES) | {"outbox", "result.json", "error"} | RECORD_FIELDS, "a store was renamed"


@pytest.mark.parametrize("module,cleaned,bare,where", [
    ("tools/async_delegation_store.py", 'stored_error(payload.get("error"))', "error", "_append_terminal_once:terminal"),
    ("tools/async_delegation_store.py", "redact_child_result(archived_result)", "archived_result", "append_terminal:write_or_spill"),
    ("tools/async_delegation_store.py", "_envelope_safe(stored_error(error))", "_envelope_safe(error)", "_fail_recovery_record:terminal"),
    ("tools/async_delegation_store.py", 'payload = _terminal_payload(record, {"error": error}, "error")',
     'payload = {"error": error}', "_fail_recovery_record:outbox"),
    ("tools/async_delegation_store.py", 'stored_error(str(reason or "unspecified"))', 'str(reason or "unspecified")',
     "_stamp_cancel_attribution:cancel_attribution"),
    ("tools/delegate_detached.py", "**with_stored_errors(result)", "**result", "_publish_result:result.json"),
    ("agent/subagents/background.py", "event = redact_completion_event(event)\n", "pass\n", "_persist_completion:sync_completion"),
    ("agent/subagents/background.py", "entry = redact_child_result(entry)\n", "pass\n", "record_unit_child:record_unit_child"),
    ("agent/subagents/background.py", 'result=with_stored_errors(result)', 'result=result',
     "_canonical_evidence:UndeliverableTerminal"),
    ("agent/subagents/background.py", "redact_completion_event(event), redact_child_result(result)", "event, result",
     "_recoveries:DelegationRecovery"),
    ("agent/subagents/auto_resume.py", "event=redact_completion_event(evt)", "event=evt", "_give_up:GaveUpCompletion"),
    ("agent/subagents/live_log.py", "with_stored_errors(r) for r", "r for r", "update_manifest_statuses:error"),
])
def test_a_write_that_goes_around_it_is_found(module, cleaned, bare, where):
    source = (REPO / module).read_text(encoding="utf-8")
    assert source.count(cleaned) == 1
    assert (where, True) in _writes(module, source)
    assert (where, False) in _writes(module, source.replace(cleaned, bare))
