"""Egress projection and quarantine boundary for a mirrored board (kanban store slice 2, S2-C).

``test_full_wire_projection_denies_unapproved_sources`` is the card's one proving test. On a real
isolated home, a real synthetic board and the real board-owner config loader it checks:

1. allowed synthetic data passes: the complete bytes handed to the sink are exactly the expected
   graph (ids, synthetic title/body/status, comment bodies, parent links, sandbox namespace and the
   designated destination), and no planted canary (private addresses, internal hostnames, known and
   opaque token shapes, chat ids, paths, attachment name and bytes, the board slug) is in the bytes,
   the sink's log, the outcome evidence or the module's log, although every other text column of the
   card and comment rows and an attachment carry them; the boundary reads only and opens no
   transaction;
2. a canary in each source text field (title, body, comment) is refused with ``field_unapproved``
   and its schema path, and nothing reaches the sink;
3. unknown config, an unauthorized board, a handle of another board, an unauthorized target, a link
   leaving the request graph, a tampered queued request and a failing sink are each refused with
   their published code, with no value or error text echoed;
4. an approval withdrawn or changed after a request was queued refuses the queued request;
5. two mutants of the boundary make the allowed round red: the serializer emitting raw source rows
   with the wire validator bypassed (the full-bytes comparison and canary scan go red), and the
   projection emitting a raw column with the validator intact (the boundary refuses, so the allowed
   round fails).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

BOARD = "canary-board-q3"
NAMESPACE = "sandbox-kanban-e2e"
DESTINATION = "fixture-sink"
NETWORK_MODULE_PREFIXES = ("http", "urllib", "requests", "httpx", "aiohttp", "ssl", "websocket", "gql")


def _canaries() -> dict[str, str]:
    """Private-looking values, built at run time so no scanner reads a credential shape in source."""
    return {
        "ipv4_rfc1918": "10.23.45.67",
        "ipv4_lan": "192.168.77.12",
        "ipv4_cgnat": "100.88.1.2",
        "ipv6_ula": "fd12:3456:789a::1",
        "hostname_lan": "buildbox.lan",
        "hostname_internal": "nas-07.internal",
        "token_github": "gh" + "p_" + "Q7x" * 12,
        "token_slack": "xo" + "xb-" + "1111-2222-" + "Zq" * 12,
        "token_anthropic": "sk-" + "ant-" + "api03-" + "k9" * 20,
        "token_aws": "AK" + "IA" + "Q" * 16,
        "token_opaque_hex": "9f" * 20,
        "token_opaque_b64": "Zm9vYmFyYmF6cXV4" * 2,
        "chat_id": "4" + "1" * 17 + "9",
        "chat_url": "https://chat.example.invalid/channels/" + "7" * 18,
        "path_home": "/home/canary-user/.config/secret.yaml",
        "path_mac": "/Users/canary-user/projects/notes.txt",
        "path_tilde": "~/.ssh/id_canary",
        "attachment_bytes": "ATTACHMENT-CANARY-PAYLOAD-0451",
        "attachment_name": "canary-attachment-0451.bin",
    }


# generic shapes nothing on the wire may have, whatever was planted
_GENERIC_SHAPES = {
    "ipv4": re.compile(rb"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}"),
    "dotted_host": re.compile(rb"[A-Za-z0-9-]+\.(?:lan|local|internal|home|ts\.net|invalid)\b"),
    "path": re.compile(rb"(?:/home/|/Users/|~/)"),
    "long_digits": re.compile(rb"\d{9,}"),
    "token_prefix": re.compile(rb"(?:ghp_|xoxb-|sk-ant-|AKIA)"),
    "long_hex": re.compile(rb"[0-9a-f]{24,}"),
}


class _Sink:
    def __init__(self, fail_with: str | None = None) -> None:
        self.received: list[bytes] = []
        self.log: list[str] = []
        self.fail_with = fail_with

    def __call__(self, wire: bytes) -> None:
        self.log.append(f"received {len(wire)} bytes: {wire!r}")
        if self.fail_with is not None:
            raise RuntimeError(self.fail_with)
        self.received.append(wire)


class _Ctx:
    def __init__(self, tmp_path: Path, monkeypatch, caplog) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        self.root = tmp_path / ".hermes"
        self.profile_home = self.root / "profiles" / "worker"
        self.profile_home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(self.profile_home))
        for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
            monkeypatch.delenv(var, raising=False)
        assert kb.kanban_home().resolve() == self.root.resolve()
        self.kb, self.caplog, self.monkeypatch = kb, caplog, monkeypatch
        self.canaries = _canaries()
        self.planted = " ".join(self.canaries.values())
        kb.create_board(BOARD)  # connect() no longer creates a named board (v0.21.6)
        self.conn = kbc.connect(board=BOARD)
        self.other_conn = kbc.connect(board="default")
        self.statements: list[str] = []
        self.conn.set_trace_callback(self.statements.append)
        self._mtime = 1_700_000_000_000_000_000
        self.write_config(self.enrolled())
        self._build_board()

    # --- config ---------------------------------------------------------------------------------
    @staticmethod
    def enrolled(**entry_over) -> dict:
        entry = {"namespace": NAMESPACE, "destination": DESTINATION, **entry_over}
        return {"backend": {"boards": {BOARD: "linear-mirror"}}, "mirror": {"boards": {BOARD: entry}}}

    def _write(self, path: Path, section) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if section is None:
            if path.exists():
                path.unlink()
            return
        text = section if isinstance(section, str) else yaml.safe_dump({"kanban": section})
        path.write_text(text, encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(path, ns=(self._mtime, self._mtime))  # the loader memoizes on the file signature

    def write_config(self, section, profile_section=None) -> None:
        self._write(self.root / "config.yaml", section)
        self._write(self.profile_home / "config.yaml", profile_section)

    # --- the synthetic board, with canaries in every non-projected column ------------------------
    def _build_board(self) -> None:
        from hermes_cli.kanban_mirror_egress import synthetic_text

        kb, conn = self.kb, self.conn
        self.p = kb.create_task(conn, title=synthetic_text(1, 4), body=synthetic_text(2, 12))
        self.c = kb.create_task(conn, title=synthetic_text(3, 5), body=synthetic_text(4, 20))
        self.d = kb.create_task(conn, title=synthetic_text(5, 3), body="")
        kb.link_tasks(conn, self.p, self.c)
        kb.link_tasks(conn, self.p, self.d, kind="derived-from")
        kb.add_comment(conn, self.c, "fixture-author", synthetic_text(6, 7))
        kb.add_comment(conn, self.c, "fixture-author", synthetic_text(7, 9))
        kb.store_attachment_bytes(conn, self.c, self.canaries["attachment_name"],
                                  self.canaries["attachment_bytes"].encode("ascii"), board=BOARD)
        self.ids = [self.p, self.c, self.d]
        # every body carries a kernel origin header; rewrite it to name a chat, chat id and session
        self.bodies = {self.p: synthetic_text(2, 12), self.c: synthetic_text(4, 20), self.d: ""}
        header = (f"origin: discord {self.canaries['hostname_lan']} ({self.canaries['chat_id']}) "
                  f"\u00b7 session {self.canaries['token_opaque_hex']} \u00b7 2026-01-01")
        for tid, text in self.bodies.items():
            assert kb.get_task(conn, tid).body.startswith("origin:"), tid
            with conn:
                conn.execute("UPDATE tasks SET body = ? WHERE id = ?",
                             (f"{header}\n\n{text}" if text else header, tid))
        self.planted_columns = {"tasks": [], "task_comments": []}
        for table, keep in (("tasks", {"id", "title", "body", "status"}),
                            ("task_comments", {"id", "task_id", "body"})):
            for _cid, name, decl, *_ in conn.execute(f"PRAGMA table_info({table})").fetchall():
                if name in keep or "TEXT" not in (decl or "").upper():
                    continue
                try:
                    with conn:
                        conn.execute(f"UPDATE {table} SET {name} = ?", (self.planted,))
                    self.kb.get_task(conn, self.p)
                    self.kb.list_comments(conn, self.c)
                except Exception:
                    continue  # a constrained/parsed column that cannot hold free text
                self.planted_columns[table].append(name)
        for column in ("assignee", "created_by", "tenant", "workspace_path", "branch_name", "result",
                       "idempotency_key", "session_id"):
            assert column in self.planted_columns["tasks"], (column, self.planted_columns)
        assert "author" in self.planted_columns["task_comments"], self.planted_columns
        task = kb.get_task(conn, self.c)
        assert task.assignee == self.planted and task.workspace_path == self.planted

    def expected_graph(self) -> dict:
        kb, conn = self.kb, self.conn
        cards = []
        for tid in self.ids:
            task = kb.get_task(conn, tid)
            cards.append({
                "id": tid, "title": task.title, "body": self.bodies[tid], "status": task.status,
                "comments": [{"seq": n, "body": c.body} for n, c in enumerate(kb.list_comments(conn, tid))],
                "links": [{"kind": k, "parent": p} for p, k in kb.parent_links(conn, tid)],
            })
        return {"schema": "kanban-mirror-projection/1", "namespace": NAMESPACE,
                "destination": DESTINATION, "cards": cards}

    # --- scans ------------------------------------------------------------------------------------
    def leaks(self, blob: bytes | str) -> list[str]:
        data = blob.encode("utf-8") if isinstance(blob, str) else blob
        hits = [name for name, value in self.canaries.items() if value.encode("utf-8") in data]
        hits += [f"shape:{name}" for name, rx in _GENERIC_SHAPES.items() if rx.search(data)]
        if BOARD.encode("ascii") in data:
            hits.append("board_slug")
        return hits

    def evidence_text(self, outcome) -> str:
        return json.dumps([outcome.code, list(outcome.evidence)])

    def log_text(self) -> str:
        return "\n".join(r.getMessage() for r in self.caplog.records if r.name == "hermes_cli.kanban_mirror_egress")


def _prepare(ctx: _Ctx, ids=None, *, board=BOARD, conn=None, destination=DESTINATION):
    from hermes_cli import kanban_mirror_egress as eg

    return eg.prepare(conn or ctx.conn, board, ctx.ids if ids is None else ids,
                      designated_destination=destination)


def _assert_refused(ctx: _Ctx, outcome, code: str, path: str | None = None) -> None:
    from hermes_cli import kanban_mirror_egress as eg

    assert outcome.ok is False and outcome.code == code, (code, outcome)
    assert code in eg.REJECTION_CODES
    assert [e["code"] for e in outcome.evidence] == [code], outcome
    if path is not None:
        assert outcome.evidence[0].get("path") == path, outcome
    assert ctx.leaks(ctx.evidence_text(outcome)) == [], outcome
    assert ctx.leaks(ctx.log_text()) == []


def _allowed_round(ctx: _Ctx) -> bytes:
    """Prepare + deliver the synthetic graph; the full wire is exactly the projection, nothing else."""
    from hermes_cli import kanban_mirror_egress as eg

    ctx.write_config(ctx.enrolled())
    ctx.statements.clear()
    before_modules = set(sys.modules)
    request, outcome = _prepare(ctx)
    assert outcome.ok and request is not None, outcome
    sink = _Sink()
    delivered = eg.deliver(request, sink, designated_destination=DESTINATION)
    assert delivered.ok, delivered
    assert sink.received == [request.wire]
    wire = sink.received[0]
    assert json.loads(wire) == ctx.expected_graph()
    for blob in (wire, *sink.log, ctx.evidence_text(outcome), ctx.evidence_text(delivered), ctx.log_text()):
        assert ctx.leaks(blob) == [], ctx.leaks(blob)
    # read-only on the caller's handle: no write, no transaction, no network import
    assert ctx.statements and all(s.lstrip().upper().startswith(("SELECT", "PRAGMA")) for s in ctx.statements), \
        ctx.statements
    assert not ctx.conn.in_transaction
    new = set(sys.modules) - before_modules
    assert not [n for n in new if n.split(".")[0].startswith(NETWORK_MODULE_PREFIXES)], sorted(new)
    return wire


def test_full_wire_projection_denies_unapproved_sources(tmp_path, monkeypatch, caplog):
    from hermes_cli import kanban_mirror_egress as eg

    caplog.set_level(logging.DEBUG, logger="hermes_cli.kanban_mirror_egress")
    ctx = _Ctx(tmp_path, monkeypatch, caplog)

    # 1. allowed synthetic data passes, byte-exact, with canaries in every other column
    wire = _allowed_round(ctx)
    assert ctx.canaries["attachment_name"].encode() not in wire
    assert set(eg.REJECTION_CODES) == {
        "config_unknown", "board_not_enrolled", "board_mismatch", "namespace_not_sandbox",
        "target_unauthorized", "approval_revoked", "card_missing", "graph_limit", "field_unapproved",
        "status_unapproved", "link_outside_graph", "source_unreadable", "wire_shape", "sink_failed"}
    from hermes_cli import kanban_db as kb
    assert eg.STATUSES == kb.VALID_STATUSES | {"backlog"} and eg.LINK_KINDS == kb.VALID_LINK_KINDS

    # 2. a canary in every source text field is refused at its path; nothing is sent
    fields = (
        ("tasks", "title", ctx.p, "cards[0].title"),
        ("tasks", "body", ctx.c, "cards[1].body"),
        ("tasks", "body", ctx.d, "cards[2].body"),
    )
    comment_ids = [r[0] for r in ctx.conn.execute(
        "SELECT id FROM task_comments WHERE task_id = ? ORDER BY created_at, id", (ctx.c,))]
    checked = 0
    for name, value in ctx.canaries.items():
        for table, column, tid, path in fields:
            old = ctx.conn.execute(f"SELECT {column} FROM {table} WHERE id = ?", (tid,)).fetchone()[0]
            for planted in (f"alpha {value}", value, f"{old or 'alpha'}\n{value}"):
                with ctx.conn:
                    ctx.conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?", (planted, tid))
                request, outcome = _prepare(ctx)
                assert request is None, (name, path)
                _assert_refused(ctx, outcome, "field_unapproved", path)
                checked += 1
            with ctx.conn:
                ctx.conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?", (old, tid))
        for n, cid in enumerate(comment_ids):
            old = ctx.conn.execute("SELECT body FROM task_comments WHERE id = ?", (cid,)).fetchone()[0]
            with ctx.conn:
                ctx.conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (f"{old} {value}", cid))
            request, outcome = _prepare(ctx)
            assert request is None
            _assert_refused(ctx, outcome, "field_unapproved", f"cards[1].comments[{n}].body")
            checked += 1
            with ctx.conn:
                ctx.conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (old, cid))
    assert checked == len(ctx.canaries) * (len(fields) * 3 + len(comment_ids))
    # other unapproved sources: a non-lexicon word, uppercase, a tab, an empty title, a status
    for planted, column, code, path in (
        ("alpha deploy", "title", "field_unapproved", "cards[0].title"),
        ("Alpha", "title", "field_unapproved", "cards[0].title"),
        ("alpha\tbravo", "title", "field_unapproved", "cards[0].title"),
        ("", "title", "field_unapproved", "cards[0].title"),
        ("alpha " * 60, "title", "field_unapproved", "cards[0].title"),
        ("leaked", "status", "status_unapproved", "cards[0].status"),
        ("origin: alpha\n\nbravo\norigin: charlie", "body", "field_unapproved", "cards[0].body"),
    ):
        old = ctx.conn.execute(f"SELECT {column} FROM tasks WHERE id = ?", (ctx.p,)).fetchone()[0]
        with ctx.conn:
            ctx.conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (planted, ctx.p))
        _assert_refused(ctx, _prepare(ctx)[1], code, path)
        with ctx.conn:
            ctx.conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (old, ctx.p))
    _allowed_round(ctx)

    # 3a. unknown / unauthorized config -> published codes, never an egress
    canary = ctx.canaries["token_github"]
    config_cases = (
        ("value_case_variant", {"backend": {"boards": {BOARD: "Linear-Mirror"}},
                                "mirror": ctx.enrolled()["mirror"]}, None, "config_unknown"),
        ("value_unknown", {"backend": {"boards": {BOARD: canary}}, "mirror": ctx.enrolled()["mirror"]}, None,
         "config_unknown"),
        ("value_wrong_type", {"backend": {"boards": {BOARD: 1}}, "mirror": ctx.enrolled()["mirror"]}, None,
         "config_unknown"),
        ("default_wide_scalar", {"backend": "linear-mirror", "mirror": ctx.enrolled()["mirror"]}, None,
         "config_unknown"),
        ("default_wide_key", {"backend": {"default": "linear-mirror"}, "mirror": ctx.enrolled()["mirror"]},
         None, "config_unknown"),
        ("backend_typo_key", {"backend": {"bords": {BOARD: "linear-mirror"}}, "mirror": ctx.enrolled()["mirror"]},
         None, "config_unknown"),
        ("mirror_extra_key", {**ctx.enrolled(), "mirror": {"boards": ctx.enrolled()["mirror"]["boards"],
                                                           "default": {"namespace": NAMESPACE}}}, None,
         "config_unknown"),
        ("mirror_not_mapping", {**ctx.enrolled(), "mirror": [BOARD]}, None, "config_unknown"),
        ("mirror_boards_not_mapping", {**ctx.enrolled(), "mirror": {"boards": [BOARD]}}, None, "config_unknown"),
        ("entry_extra_key", ctx.enrolled(token=canary), None, "config_unknown"),
        ("entry_not_mapping", {**ctx.enrolled(), "mirror": {"boards": {BOARD: NAMESPACE}}}, None,
         "config_unknown"),
        ("entry_wrong_type", ctx.enrolled(namespace=7), None, "config_unknown"),
        ("unreadable", "kanban: [unclosed\n", None, "config_unknown"),
        ("backend_missing", {"mirror": ctx.enrolled()["mirror"]}, None, "board_not_enrolled"),
        ("backend_sqlite", {"backend": {"boards": {BOARD: "hermes"}}, "mirror": ctx.enrolled()["mirror"]},
         None, "board_not_enrolled"),
        ("backend_other_board", {"backend": {"boards": {"another-board": "linear-mirror"}},
                                 "mirror": ctx.enrolled()["mirror"]}, None, "board_not_enrolled"),
        ("mirror_missing", {"backend": ctx.enrolled()["backend"]}, None, "board_not_enrolled"),
        ("mirror_other_board", {**ctx.enrolled(), "mirror": {"boards": {"another-board": {
            "namespace": NAMESPACE, "destination": DESTINATION}}}}, None, "board_not_enrolled"),
        ("no_file", None, None, "board_not_enrolled"),
        ("profile_only", None, ctx.enrolled(), "board_not_enrolled"),
        ("namespace_not_sandbox", ctx.enrolled(namespace="prod-kanban"), None, "namespace_not_sandbox"),
        ("namespace_canary", ctx.enrolled(namespace=ctx.canaries["hostname_lan"]), None, "namespace_not_sandbox"),
        ("namespace_prefix_only", ctx.enrolled(namespace="sandbox-"), None, "namespace_not_sandbox"),
        ("destination_other", ctx.enrolled(destination="another-sink"), None, "target_unauthorized"),
        ("destination_canary", ctx.enrolled(destination=ctx.canaries["chat_id"]), None, "target_unauthorized"),
    )
    for case, home_section, profile_section, code in config_cases:
        ctx.write_config(home_section, profile_section)
        request, outcome = _prepare(ctx)
        assert request is None, case
        _assert_refused(ctx, outcome, code)
    ctx.write_config(ctx.enrolled())
    # 3b. unauthorized target named by the caller, unauthorized board, a handle of another board
    for destination in (None, "", "another-sink", ctx.canaries["hostname_internal"], 7):
        _assert_refused(ctx, _prepare(ctx, destination=destination)[1], "target_unauthorized")
    _assert_refused(ctx, _prepare(ctx, board="another-board")[1], "board_not_enrolled")
    _assert_refused(ctx, _prepare(ctx, board="Not A Slug!")[1], "board_not_enrolled")
    _assert_refused(ctx, _prepare(ctx, board=None)[1], "board_not_enrolled")
    _assert_refused(ctx, _prepare(ctx, conn=ctx.other_conn)[1], "board_mismatch")
    # 3c. request graph: a parent outside it, a missing or malformed id, an empty request
    _assert_refused(ctx, _prepare(ctx, [ctx.c])[1], "link_outside_graph", "cards[0].links")
    _assert_refused(ctx, _prepare(ctx, [ctx.p, "t_00000000"])[1], "card_missing", "cards[1]")
    _assert_refused(ctx, _prepare(ctx, [ctx.p, ctx.canaries["path_home"]])[1], "card_missing", "cards[1]")
    _assert_refused(ctx, _prepare(ctx, [])[1], "graph_limit", "cards")

    # 4. queued approval revocation: built under one approval, refused after it changes
    revocations = (
        ("mirror_entry_removed", {"backend": ctx.enrolled()["backend"]}, "board_not_enrolled"),
        ("backend_line_removed", {"mirror": ctx.enrolled()["mirror"]}, "board_not_enrolled"),
        ("backend_set_sqlite", {**ctx.enrolled(), "backend": {"boards": {BOARD: "hermes"}}}, "board_not_enrolled"),
        ("namespace_changed", ctx.enrolled(namespace="sandbox-other"), "approval_changed"),
        ("destination_retargeted", ctx.enrolled(destination="another-sink"), "target_unauthorized"),
        ("config_broken", "kanban: [unclosed\n", "config_unknown"),
    )
    for case, section, cause in revocations:
        ctx.write_config(ctx.enrolled())
        request, outcome = _prepare(ctx)
        assert outcome.ok, case
        ctx.write_config(section)
        sink = _Sink()
        delivered = eg.deliver(request, sink, designated_destination=DESTINATION)
        _assert_refused(ctx, delivered, "approval_revoked")
        assert delivered.evidence[0]["cause"] == cause, (case, delivered)
        assert sink.received == [] and sink.log == [], case
    ctx.write_config(ctx.enrolled())
    request, _ = _prepare(ctx)
    sink = _Sink()
    _assert_refused(ctx, eg.deliver(request, sink, designated_destination="another-sink"), "approval_revoked")
    assert sink.log == []

    # 3d. a tampered queued request is refused before the sink; a failing sink echoes nothing
    doc = json.loads(request.wire)
    doc["cards"][0]["assignee"] = ctx.canaries["token_slack"]
    tampered = [
        eg.serialize(doc),
        request.wire.replace(b'"status"', b'"status" '),
        request.wire[:-1] + b',"extra":1}',
        request.wire.replace(b'"schema":', b'"schema":"x","schema":', 1),
    ]
    doc = json.loads(request.wire)
    doc["cards"][1]["comments"][0]["body"] = ctx.canaries["path_mac"]
    tampered.append(eg.serialize(doc))
    for wire in tampered:
        sink = _Sink()
        out = eg.deliver(eg.QueuedRequest(request.board, request.fingerprint, wire), sink,
                         designated_destination=DESTINATION)
        _assert_refused(ctx, out, "wire_shape")
        assert sink.log == []
    failing = _Sink(fail_with=ctx.planted)
    out = eg.deliver(request, failing, designated_destination=DESTINATION)
    _assert_refused(ctx, out, "sink_failed")
    assert out.evidence == ({"stage": "deliver", "code": "sink_failed"},)

    # 5. mutants: the allowed round must go red
    def raw_rows(conn, ids):
        return {
            "tasks": [dict(r) for tid in ids for r in conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,))],
            "comments": [dict(r) for tid in ids
                         for r in conn.execute("SELECT * FROM task_comments WHERE task_id = ?", (tid,))],
            "attachments": [dict(r) for tid in ids
                            for r in conn.execute("SELECT * FROM task_attachments WHERE task_id = ?", (tid,))],
            "board": BOARD,
        }

    real_render = eg._render
    # 5a. serializer bypass: the bytes sent are the raw source rows, the validator skipped
    with monkeypatch.context() as m:
        captured = {}

        def leaky_render(conn, enrollment, ids):
            captured["rows"] = raw_rows(conn, ids)
            return real_render(conn, enrollment, ids)

        m.setattr(eg, "_render", leaky_render)
        m.setattr(eg, "serialize", lambda graph: json.dumps({"graph": graph, "rows": captured["rows"]},
                                                            default=str).encode("utf-8"))
        m.setattr(eg, "validate_wire", lambda wire, enrollment: None)
        with pytest.raises(AssertionError):
            _allowed_round(ctx)
    # 5b. projection bypass: raw rows rendered, validator intact -> the boundary refuses
    with monkeypatch.context() as m:
        def raw_render(conn, enrollment, ids):
            graph = real_render(conn, enrollment, ids)
            for card, row in zip(graph["cards"], raw_rows(conn, ids)["tasks"]):
                card["assignee"] = row["assignee"]
            return graph

        m.setattr(eg, "_render", raw_render)
        with pytest.raises(AssertionError):
            _allowed_round(ctx)
        request, outcome = _prepare(ctx)
        assert request is None and outcome.code == "wire_shape"
    _allowed_round(ctx)  # the unmutated boundary is green again
