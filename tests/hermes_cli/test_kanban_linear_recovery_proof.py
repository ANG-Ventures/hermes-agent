"""Blank-cache recovery from a Linear-shaped store: exact two-card offline proof (t_8db6b18e).

Candidate encoding under test: each card is a native issue (title, description, priority,
state) with its comments as native comments, plus ONE integration attachment per issue
whose metadata JSON carries what the native objects cannot: the card id, original
formatting and values, author/time, comment identities, directed typed links with
removal markers, and attachment records. There is no board-wide ledger.

The round trip is synthetic and offline: a real disposable source board -> ``FakeLinear``
(an in-memory stand-in for the provider; JSON only) -> a fresh empty board. ``restore``
receives only the provider listing (a JSON string) and the enrollment (URL prefix); it
never sees source ids, a push-side map, or expected records. The independent comparator
is ``kanban_record_snapshot`` (#1025).

Provider behaviour modelled on what was measured in the sandbox: an attachment create
with a URL the issue already carries returns the SAME attachment id and REPLACES its
metadata (no conditional writes); metadata JSON keeps CRLF, Unicode, negative integers,
nulls and markers exactly. Native text is normalized like an editor would (CRLF -> LF,
trailing spaces dropped), priority and state are lossy enums.

Rules the restore follows: native current text is authoritative; original formatting is
taken from metadata only when the visible native value still matches the digest bound at
push time; any mismatch HOLDS the card (never written, never silently overwritten).
Holds and unresolved cases are reported with counts. Completeness is never claimed: an
issue that is deleted and that no surviving metadata references cannot be detected here.

A push refuses, before any provider write, a source edit of the visible text of a comment that
is already mirrored (supported edits: formatting-only changes that normalize to the same text),
and any already-mirrored issue whose native fields no longer match their prior binding (a
provider-side edit the update would otherwise overwrite), and a source removal of a mirrored
comment whose native copy is gone or no longer matches its bound digest. The preflight is a read-then-write
check inside a single-threaded fixture; it does not make real concurrent writes safe.

Not covered (limits): attachment blob bytes (only attachment records), run/claim/event
state (never written), card configuration columns the comparator marks ``not_covered``,
native edits of comments that were never bound (reported, not imported), and a replayed
older metadata revision that is self-consistent with unchanged native fields: same-URL
writes do not move the issue's updatedAt (operator live evidence), so the listing holds no
trusted revision witness and the rollback is undetectable (negative control below).
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import kanban_record_snapshot as rs

T0 = 1_900_000_000
URL_PREFIX = "hermes-kanban://synthetic/card/"
ENROLLMENT = {"attachment_url_prefix": URL_PREFIX}
META_SCHEMA = "hermes-linear-meta/1"
NATIVE_FIELDS = ("title", "description", "priority", "state")
# Lossy on purpose: the provider has 0..4 and a few states; originals live in metadata.
NATIVE_STATE = {"triage": "Triage", "todo": "Todo", "scheduled": "Todo", "ready": "Todo",
                "running": "In Progress", "blocked": "Todo", "review": "In Review",
                "done": "Done", "archived": "Canceled"}
COMPLETENESS = ("unverified: an issue deleted at the provider and referenced by no surviving "
                "metadata is undetectable from the listing")

BODY_A = "line one  \r\nline twö ✓\r\n\r\n  indented\r\ntrailing\t"
COMMENT_CRLF = "first ✎\r\nsecond line  "


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True)
                          .encode("utf-8")).hexdigest()


def _meta_sha(meta: dict) -> str:
    return _sha({k: v for k, v in meta.items() if k != "sha"})


def _sign(meta: dict) -> dict:
    meta["sha"] = _meta_sha(meta)
    return meta


def _norm_text(s):
    if s is None:
        return ""
    return "\n".join(line.rstrip() for line in s.replace("\r\n", "\n").split("\n"))


def _bind(orig, native) -> dict:
    """Digest of the visible native value; the original only when it differs."""
    entry = {"sha": _sha(native)}
    if orig != native or type(orig) is not type(native):
        entry["orig"] = orig
    return entry


# --- provider stand-in -------------------------------------------------------

class FakeLinear:
    def __init__(self) -> None:
        self._seq = itertools.count(1)
        self._clock = itertools.count(T0 + 50_000, 3)
        self.issues: dict[str, dict] = {}

    def _id(self, kind: str) -> str:
        return f"{kind}-{next(self._seq):04d}"

    def issue_create(self, **native) -> str:
        iid = self._id("ISS")
        self.issues[iid] = {"id": iid, "comments": [], "attachments": []}
        self.issue_update(iid, **native)
        return iid

    def issue_update(self, iid: str, *, title, description, priority, state) -> None:
        self.issues[iid].update(title=title, description=_norm_text(description),
                                priority=priority, state=state)

    def comment_create(self, iid: str, body: str) -> str:
        cid = self._id("CMT")
        self.issues[iid]["comments"].append(
            {"id": cid, "body": _norm_text(body), "user": "hermes-integration",
             "createdAt": next(self._clock)})
        return cid

    def comment_delete(self, iid: str, cid: str) -> None:
        self.issues[iid]["comments"] = [c for c in self.issues[iid]["comments"] if c["id"] != cid]

    def attachment_create(self, iid: str, url: str, metadata: dict) -> str:
        """Same URL on the same issue: same id, metadata replaced. No conditional write."""
        for att in self.issues[iid]["attachments"]:
            if att["url"] == url:
                att["metadata"] = json.loads(json.dumps(metadata))
                return att["id"]
        aid = self._id("ATT")
        self.issues[iid]["attachments"].append(
            {"id": aid, "url": url, "metadata": json.loads(json.dumps(metadata))})
        return aid

    def metadata(self, iid: str, url: str):
        for att in self.issues[iid]["attachments"]:
            if att["url"] == url:
                return copy.deepcopy(att["metadata"])
        return None

    def listing(self) -> str:
        return json.dumps({"issues": [self.issues[k] for k in sorted(self.issues)]},
                          ensure_ascii=False)


# --- push (the side that owns the cache) --------------------------------------

class PushRefused(Exception):
    def __init__(self, cases: list) -> None:
        super().__init__(cases)
        self.cases = cases


def push(src: sqlite3.Connection, provider: FakeLinear, cache: dict) -> None:
    """Mirror every card of ``src`` to the provider. ``cache`` is card id -> issue id."""
    cards = src.execute("SELECT id, title, body, assignee, status, priority, created_by, "
                        "created_at FROM tasks ORDER BY id").fetchall()
    comments = src.execute("SELECT id, task_id, author, body, created_at FROM task_comments "
                           "ORDER BY id").fetchall()
    links = {(p, c): k for p, c, k in src.execute("SELECT parent_id, child_id, kind FROM task_links")}
    atts = src.execute("SELECT id, task_id, filename, content_type, size, uploaded_by, created_at "
                       "FROM task_attachments ORDER BY id").fetchall()

    prior = {card: provider.metadata(cache[card], URL_PREFIX + card)
             for card, *_ in cards if card in cache}
    # Preflight, before any provider write: a source edit of an already-mirrored comment's
    # visible text is unsupported (the bound native comment would keep the old text while the
    # new binding carries the new digest). Refuse the whole push; formatting-only edits pass.
    refused = []
    # Every already-mirrored issue must still carry the native values its prior binding names;
    # otherwise the unconditional issue_update below would erase a provider-side edit. This is a
    # read-then-write check in a single-threaded fixture, not protection against concurrent writes.
    for card in sorted(prior):
        meta, issue = prior[card], provider.issues.get(cache[card])
        if not isinstance(meta, dict) or not isinstance(meta.get("native"), dict) or issue is None:
            refused.append({"case": "prior_binding_unreadable", "card": card})
            continue
        for f in NATIVE_FIELDS:
            if _sha(issue[f]) != (meta["native"].get(f) or {}).get("sha"):
                refused.append({"case": "native_edit_newer", "card": card, "field": f})
                break
    for cid, tid, _, cbody, _ in comments:
        old = {e["id"]: e for e in (prior.get(tid) or {}).get("comments", [])}.get(cid)
        if old and not old.get("removed") and old["body"]["sha"] != _sha(_norm_text(cbody)):
            refused.append({"case": "source_comment_edit_unsupported", "card": tid, "comment": cid})
    # A source removal deletes the bound native comment: it must still be that comment with the
    # bound text, or the delete would discard a newer native edit (or target an unknown id).
    live_src = {(tid, cid) for cid, tid, *_ in comments}
    for card in sorted(prior):
        meta, issue = prior[card], provider.issues.get(cache[card])
        if not isinstance(meta, dict) or issue is None:
            continue  # already refused above
        native = {c["id"]: c for c in issue["comments"]}
        for e in meta.get("comments") or ():
            if e.get("removed") or (card, e.get("id")) in live_src:
                continue
            c = native.get(e.get("native"))
            if c is None:
                refused.append({"case": "removal_target_unverifiable", "card": card,
                                "comment": e.get("id")})
            elif _sha(c["body"]) != (e.get("body") or {}).get("sha"):
                refused.append({"case": "native_comment_edit_newer", "card": card,
                                "comment": e["id"]})
    if refused:
        raise PushRefused(refused)
    prior_links: dict = {}
    for meta in prior.values():
        for rec in meta["links"]:
            key = (rec["parent"], rec["child"])
            if key not in prior_links or rec["rev"] > prior_links[key]["rev"]:
                prior_links[key] = rec
    link_recs = {}
    for key in sorted(set(links) | set(prior_links)):
        want = ({"kind": links[key], "state": "present"} if key in links
                else {"kind": prior_links[key]["kind"], "state": "removed"})
        old = prior_links.get(key)
        same = old is not None and (old["kind"], old["state"]) == (want["kind"], want["state"])
        link_recs[key] = {"parent": key[0], "child": key[1], **want,
                          "rev": old["rev"] if same else (old["rev"] + 1 if old else 1)}

    for card, title, body, assignee, status, priority, created_by, created_at in cards:
        native = {"title": title, "description": _norm_text(body),
                  "priority": min(max(priority, 0), 4), "state": NATIVE_STATE[status]}
        orig = {"title": title, "description": body, "priority": priority, "state": status}
        if card in cache:
            iid = cache[card]
            provider.issue_update(iid, **native)
        else:
            iid = cache[card] = provider.issue_create(**native)
        old_index = {e["id"]: e for e in (prior.get(card) or {}).get("comments", [])}
        index = []
        live = {cid for cid, tid, *_ in comments if tid == card}
        for cid, tid, author, cbody, cat in comments:
            if tid != card:
                continue
            old = old_index.get(cid)
            ncid = old["native"] if old and not old.get("removed") else provider.comment_create(iid, cbody)
            index.append({"id": cid, "native": ncid, "author": author, "created_at": cat,
                          "body": _bind(cbody, _norm_text(cbody))})
        for cid, old in sorted(old_index.items()):
            if cid not in live:
                if not old.get("removed"):
                    provider.comment_delete(iid, old["native"])
                index.append({"id": cid, "native": old["native"], "removed": True})
        meta = {
            "schema": META_SCHEMA, "card": card, "issue": iid,
            "native": {f: _bind(orig[f], native[f]) for f in NATIVE_FIELDS},
            "record": {"assignee": assignee, "created_by": created_by, "created_at": created_at},
            "comments": index,
            "links": [r for k, r in sorted(link_recs.items()) if card in k],
            "attachments": [dict(zip(("id", "filename", "content_type", "size", "uploaded_by",
                                      "created_at"), (a[0], *a[2:]))) for a in atts if a[1] == card],
        }
        provider.attachment_create(iid, URL_PREFIX + card, _sign(meta))


# --- restore (blank cache: listing + enrollment only) ---------------------------

def restore(listing_json: str, enrollment: dict, conn: sqlite3.Connection) -> dict:
    prefix = enrollment["attachment_url_prefix"]
    holds: list[dict] = []
    unresolved: list[dict] = []
    candidates: dict[str, list] = {}
    for issue in json.loads(listing_json)["issues"]:
        ours = [a for a in issue["attachments"] if a["url"].startswith(prefix)]
        if not ours:
            unresolved.append({"case": "unenrolled_issue", "issue": issue["id"]})
            continue
        if len(ours) > 1:
            holds.append({"case": "multiple_integration_attachments", "issue": issue["id"]})
            continue
        url_card, meta = ours[0]["url"][len(prefix):], ours[0].get("metadata")
        if not isinstance(meta, dict):
            holds.append({"case": "metadata_not_mapping", "issue": issue["id"], "card": url_card})
            continue
        if meta.get("schema") != META_SCHEMA or meta.get("sha") != _meta_sha(meta):
            holds.append({"case": "metadata_digest_mismatch", "issue": issue["id"], "card": url_card})
            continue
        if meta["card"] != url_card or meta["issue"] != issue["id"]:
            holds.append({"case": "identity_mismatch", "issue": issue["id"], "card": url_card})
            continue
        candidates.setdefault(meta["card"], []).append((issue, meta))

    cards: dict[str, tuple] = {}
    for card, found in sorted(candidates.items()):
        if len(found) > 1:
            holds.append({"case": "duplicate_card", "card": card,
                          "issues": sorted(i["id"] for i, _ in found)})
            continue
        issue, meta = found[0]
        hold = None
        values = {}
        for f in NATIVE_FIELDS:
            b = meta["native"][f]
            if _sha(issue[f]) != b["sha"]:
                hold = {"case": "native_edit_newer", "card": card, "field": f}
                break
            values[f] = b["orig"] if "orig" in b else issue[f]
        native_comments = {c["id"]: c for c in issue["comments"]}
        bound, restored_comments = set(), []
        for e in meta["comments"] if hold is None else ():
            c = native_comments.get(e["native"])
            bound.add(e["native"])
            if e.get("removed"):
                if c is not None:
                    unresolved.append({"case": "tombstoned_comment_still_native", "card": card,
                                       "comment": e["id"]})
                continue
            if c is None:
                hold = {"case": "comment_missing", "card": card, "comment": e["id"]}
                break
            if _sha(c["body"]) != e["body"]["sha"]:
                hold = {"case": "native_edit_newer", "card": card, "field": "comment",
                        "comment": e["id"]}
                break
            body = e["body"]["orig"] if "orig" in e["body"] else c["body"]
            restored_comments.append((e["id"], card, e["author"], body, e["created_at"]))
        if hold:
            holds.append(hold)
            continue
        for cid in sorted(native_comments.keys() - bound):
            unresolved.append({"case": "unbound_native_comment", "card": card, "native": cid})
        cards[card] = (values, meta, restored_comments)

    by_key: dict[tuple, list] = {}
    for _, meta, _ in cards.values():
        for rec in meta["links"]:
            by_key.setdefault((rec["parent"], rec["child"]), []).append(rec)
    links, removed = [], 0
    for key, recs in sorted(by_key.items()):
        top = max(r["rev"] for r in recs)
        winners = {(r["kind"], r["state"]) for r in recs if r["rev"] == top}
        if len(winners) > 1:
            holds.append({"case": "link_conflict", "link": "->".join(key)})
            continue
        kind, state = winners.pop()
        if state == "removed":
            removed += 1
            continue
        absent = [c for c in key if c not in cards]
        if absent:
            unresolved.append({"case": "orphan_endpoint", "link": "->".join(key),
                               "endpoint": absent[0]})
            continue
        links.append((*key, kind))

    counts = Counter()
    with conn:
        for card, (v, meta, comments) in sorted(cards.items()):
            r = meta["record"]
            conn.execute("INSERT INTO tasks (id, title, body, assignee, status, priority, created_by,"
                         " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (card, v["title"], v["description"], r["assignee"], v["state"],
                          v["priority"], r["created_by"], r["created_at"]))
            counts["cards"] += 1
            conn.executemany("INSERT INTO task_comments (id, task_id, author, body, created_at)"
                             " VALUES (?, ?, ?, ?, ?)", comments)
            counts["comments"] += len(comments)
            for a in meta["attachments"]:
                conn.execute("INSERT INTO task_attachments (id, task_id, filename, stored_path,"
                             " content_type, size, uploaded_by, created_at)"
                             " VALUES (?, ?, ?, '', ?, ?, ?, ?)",
                             (a["id"], card, a["filename"], a["content_type"], a["size"],
                              a["uploaded_by"], a["created_at"]))
                counts["attachment_records"] += 1
        conn.executemany("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, ?)", links)
        counts["links"] = len(links)
    counts["links_removed_by_marker"] = removed
    counts["attachment_blobs_not_restored"] = counts["attachment_records"]
    return {"restored": dict(counts), "holds": holds, "unresolved": unresolved,
            "completeness": COMPLETENESS}


# --- fixture: real disposable boards ------------------------------------------

class _Clock:
    def __init__(self) -> None:
        self.now = float(T0)

    def __call__(self) -> float:
        self.now += 7
        return self.now


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACES_ROOT",
                "HERMES_KANBAN_ATTACHMENTS_ROOT", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(time, "time", _Clock())
    seq = itertools.count(0xA)
    monkeypatch.setattr(kb, "_new_task_id", lambda: f"t_{next(seq):08x}")
    return home


def _fresh(home: Path, name: str) -> sqlite3.Connection:
    kb.connect(db_path=home / f"{name}.db").close()  # real schema, empty board
    return sqlite3.connect(home / f"{name}.db")


def _source(home: Path, linked: bool = True):
    """Two cards, two pushes. Returns (source conn, provider, ids)."""
    conn = kb.connect(db_path=home / "source.db")
    a = kb.create_task(conn, title="Ünïcödé alpha ✓ 漢字", body=BODY_A, assignee="daedalus",
                       priority=-3, created_by="operator")
    b = kb.create_task(conn, title="Beta card", body=None, assignee=None, priority=7,
                       created_by="argus")
    kb.block_task(conn, b, reason="synthetic", kind="needs_input")
    with kb.write_txn(conn):  # create_task always writes an origin line; a NULL body is legal
        conn.execute("UPDATE tasks SET body = NULL WHERE id = ?", (b,))
    c1 = kb.add_comment(conn, a, "operator", COMMENT_CRLF)
    c2 = kb.add_comment(conn, a, "argus", "to be removed")
    kb.add_comment(conn, a, "daedalus", "ok 漢字")
    kb.add_comment(conn, b, "argus", "β comment")
    kb.add_attachment(conn, a, filename="notes ✓.txt", stored_path=str(home / "blob"),
                      content_type="text/plain", size=42, uploaded_by="operator")
    if linked:
        kb.link_tasks(conn, b, a, kind="derived-from")
    provider, cache = FakeLinear(), {}
    push(conn, provider, cache)
    push1_b = provider.metadata(cache[b], URL_PREFIX + b)
    # second push: one link removed, a new after-merge link, one comment removed
    if linked:
        assert kb.unlink_tasks(conn, b, a)
        kb.link_tasks(conn, a, b, kind="after-merge")
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id = ?", (c2,))
    push(conn, provider, cache)
    conn.close()
    src = sqlite3.connect(home / "source.db")
    return src, provider, {"a": a, "b": b, "c1": c1, "c2": c2, "cache": cache, "push1_b": push1_b}


def _roundtrip(home: Path, src, provider, name="restored"):
    dst = _fresh(home, name)
    report = restore(provider.listing(), ENROLLMENT, dst)
    got = rs.compare(rs.snapshot(src), rs.snapshot(dst))
    return report, got, dst


def _verdicts(got):
    return sorted((d.verdict, d.record_class, d.key) for d in got)


def _cases(items):
    return sorted(h["case"] for h in items)


# --- the proof ----------------------------------------------------------------

def test_two_card_roundtrip_is_exact(env):
    src, provider, ids = _source(env)
    snap = rs.snapshot(src)
    assert rs.unclassified_columns(src) == {}
    assert len(snap["cards"]) == 2 and len(snap["comments"]) == 3
    assert {k: v["kind"] for k, v in snap["links"].items()} == {f"{ids['a']}->{ids['b']}": "after-merge"}
    report, got, dst = _roundtrip(env, src, provider)
    assert got == [], rs.format_report(got)
    assert rs.canonical_bytes(rs.snapshot(dst)) == rs.canonical_bytes(snap)
    assert report == {
        "restored": {"cards": 2, "comments": 3, "attachment_records": 1, "links": 1,
                     "links_removed_by_marker": 1, "attachment_blobs_not_restored": 1},
        "holds": [], "unresolved": [], "completeness": COMPLETENESS}
    print("observed:", json.dumps(report["restored"], sort_keys=True))


def test_restore_writes_no_execution_state(env):
    src, provider, _ = _source(env)
    _, _, dst = _roundtrip(env, src, provider)
    for table in ("task_runs", "task_events"):
        assert dst.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert dst.execute("SELECT count(*) FROM tasks WHERE claim_lock IS NOT NULL OR worker_pid IS NOT "
                       "NULL OR current_run_id IS NOT NULL OR started_at IS NOT NULL").fetchone()[0] == 0


def test_metadata_keeps_what_native_loses(env):
    src, provider, ids = _source(env)
    listing = json.loads(provider.listing())
    by_card = {i["attachments"][0]["metadata"]["card"]: i for i in listing["issues"]}
    ia, ib = by_card[ids["a"]], by_card[ids["b"]]
    ma, mb = ia["attachments"][0]["metadata"], ib["attachments"][0]["metadata"]
    body_a = src.execute("SELECT body FROM tasks WHERE id = ?", (ids["a"],)).fetchone()[0]
    assert body_a.endswith(BODY_A)  # create_task prepends an origin line
    assert "\r\n" not in ia["description"] and "\r\n" in body_a
    assert ma["native"]["description"]["orig"] == body_a
    assert "orig" not in ma["native"]["title"]  # native text exact: nothing duplicated
    assert ma["native"]["priority"]["orig"] == -3 and ia["priority"] == 0
    assert mb["native"]["priority"]["orig"] == 7 and ib["priority"] == 4
    assert mb["native"]["description"]["orig"] is None and ib["description"] == ""
    assert mb["record"]["assignee"] is None
    c1_body = src.execute("SELECT body FROM task_comments WHERE id = ?", (ids["c1"],)).fetchone()[0]
    assert "\r\n" in c1_body
    crlf = [e for e in ma["comments"] if e.get("body", {}).get("orig") == c1_body]
    assert len(crlf) == 1 and crlf[0]["id"] == ids["c1"]
    tomb = [e for e in ma["comments"] if e.get("removed")]
    assert [e["id"] for e in tomb] == [ids["c2"]]
    assert tomb[0]["native"] not in {c["id"] for c in ia["comments"]}  # native comment deleted
    removal = {(r["parent"], r["child"]): (r["kind"], r["state"], r["rev"]) for r in ma["links"]}
    assert removal == {(ids["b"], ids["a"]): ("derived-from", "removed", 2),
                       (ids["a"], ids["b"]): ("after-merge", "present", 1)}
    assert ma["links"] == [r for r in mb["links"]]  # both endpoints carry the same records


def test_retried_push_reuses_attachment_and_comments(env):
    src, provider, ids = _source(env)
    before = provider.listing()
    att_ids = {k: [a["id"] for a in v["attachments"]] for k, v in provider.issues.items()}
    push(src, provider, ids["cache"])
    push(src, provider, ids["cache"])
    assert provider.listing() == before
    assert {k: [a["id"] for a in v["attachments"]] for k, v in provider.issues.items()} == att_ids
    assert all(len(v) == 1 for v in att_ids.values())


# --- controls -------------------------------------------------------------------

def _issue_of(provider, card):
    for issue in provider.issues.values():
        for att in issue["attachments"]:
            if att["url"] == URL_PREFIX + card:
                return issue
    raise KeyError(card)


def test_control_native_edit_newer_holds_card(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["a"])["description"] = "edited in the provider"
    report, got, _ = _roundtrip(env, src, provider)
    assert report["holds"] == [{"case": "native_edit_newer", "card": ids["a"], "field": "description"}]
    assert ("missing", "cards", ids["a"]) in _verdicts(got)  # held, never overwritten
    assert report["unresolved"] == [{"case": "orphan_endpoint", "link": f"{ids['a']}->{ids['b']}",
                                     "endpoint": ids["a"]}]


def test_control_native_comment_edit_holds_card(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["b"])["comments"][0]["body"] = "edited"
    report, _, _ = _roundtrip(env, src, provider)
    assert [(h["case"], h["card"], h["field"]) for h in report["holds"]] == \
        [("native_edit_newer", ids["b"], "comment")]


def test_control_missing_native_comment_holds_card(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["b"])["comments"].clear()
    report, got, _ = _roundtrip(env, src, provider)
    assert _cases(report["holds"]) == ["comment_missing"]
    assert ("missing", "cards", ids["b"]) in _verdicts(got)


def test_control_changed_metadata_holds_card(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["a"])["attachments"][0]["metadata"]["record"]["created_by"] = "mallory"
    report, got, _ = _roundtrip(env, src, provider)
    assert report["holds"] == [{"case": "metadata_digest_mismatch",
                                "issue": _issue_of(provider, ids["a"])["id"], "card": ids["a"]}]
    assert ("missing", "cards", ids["a"]) in _verdicts(got)


def test_control_identity_mismatch_attachment_moved(env):
    src, provider, ids = _source(env)
    issue_a = _issue_of(provider, ids["a"])
    stray = provider.issue_create(title="x", description="", priority=0, state="Todo")
    provider.issues[stray]["attachments"] = issue_a["attachments"]
    issue_a["attachments"] = []
    report, got, _ = _roundtrip(env, src, provider)
    assert report["holds"] == [{"case": "identity_mismatch", "issue": stray, "card": ids["a"]}]
    assert {"case": "unenrolled_issue", "issue": issue_a["id"]} in report["unresolved"]
    assert ("missing", "cards", ids["a"]) in _verdicts(got)


def test_control_url_card_mismatch(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["a"])["attachments"][0]["url"] = URL_PREFIX + ids["b"]
    report, _, _ = _roundtrip(env, src, provider)
    assert _cases(report["holds"]) == ["identity_mismatch"]


def test_control_duplicate_holds_both(env):
    src, provider, ids = _source(env)
    clone = copy.deepcopy(_issue_of(provider, ids["a"]))
    clone["id"] = "ISS-9999"  # a fully valid second issue claiming the same card
    meta = clone["attachments"][0]["metadata"]
    meta["issue"] = clone["id"]
    _sign(meta)
    provider.issues[clone["id"]] = clone
    report, got, _ = _roundtrip(env, src, provider)
    assert {"case": "duplicate_card", "card": ids["a"],
            "issues": sorted([clone["id"], _issue_of(provider, ids["a"])["id"]])} in report["holds"]
    assert ("missing", "cards", ids["a"]) in _verdicts(got)


def test_control_link_conflict_same_rev_holds_link(env):
    src, provider, ids = _source(env)
    meta = _issue_of(provider, ids["b"])["attachments"][0]["metadata"]
    for rec in meta["links"]:
        if rec["parent"] == ids["a"]:
            rec["kind"] = "blocks"  # same rev, different kind on the other endpoint
    _sign(meta)
    report, got, _ = _roundtrip(env, src, provider)
    assert report["holds"] == [{"case": "link_conflict", "link": f"{ids['a']}->{ids['b']}"}]
    assert _verdicts(got) == [("missing", "links", f"{ids['a']}->{ids['b']}")]


def test_control_stale_endpoint_loses_to_removal_marker(env):
    """A lost second write (no conditional writes): B still says the old link is present."""
    src, provider, ids = _source(env)
    issue_b = _issue_of(provider, ids["b"])
    issue_b["attachments"][0]["metadata"] = ids["push1_b"]
    report, got, _ = _roundtrip(env, src, provider)
    assert got == [], rs.format_report(got)
    assert report["holds"] == [] and report["restored"]["links_removed_by_marker"] == 1


def test_negative_control_metadata_rollback_is_undetectable(env):
    """LIMITATION (operator live evidence on KAN: same-URL attachment writes never moved the
    issue's updatedAt, and replaying revision 2 after 3 replaced the metadata). A replayed older
    metadata revision that is self-consistent with the unchanged native fields passes every check
    here; nothing in the listing is a trusted revision witness, and none is manufactured."""
    src, provider, ids = _source(env)
    issue_b = _issue_of(provider, ids["b"])
    rev2 = provider.metadata(issue_b["id"], URL_PREFIX + ids["b"])
    with src:  # revision 3 changes a metadata-only field; native fields stay identical
        src.execute("UPDATE tasks SET assignee = 'argus' WHERE id = ?", (ids["b"],))
    natives = {f: issue_b[f] for f in NATIVE_FIELDS}
    push(src, provider, ids["cache"])
    assert {f: issue_b[f] for f in NATIVE_FIELDS} == natives
    assert provider.metadata(issue_b["id"], URL_PREFIX + ids["b"]) != rev2
    provider.attachment_create(issue_b["id"], URL_PREFIX + ids["b"], rev2)  # replay rev 2
    report, got, _ = _roundtrip(env, src, provider)
    assert report["holds"] == [] and report["unresolved"] == []  # restore sees nothing wrong
    assert report["completeness"].startswith("unverified")
    assert [(d.verdict, d.key, d.field) for d in got] == [("changed", ids["b"], "assignee")]


def test_control_orphan_endpoint_is_detected(env):
    src, provider, ids = _source(env)
    del provider.issues[_issue_of(provider, ids["b"])["id"]]
    report, got, _ = _roundtrip(env, src, provider)
    assert {"case": "orphan_endpoint", "link": f"{ids['a']}->{ids['b']}",
            "endpoint": ids["b"]} in report["unresolved"]
    assert ("missing", "cards", ids["b"]) in _verdicts(got)
    assert report["completeness"] == COMPLETENESS


def test_unreferenced_final_issue_loss_is_undetectable_and_not_claimed(env):
    src, provider, ids = _source(env, linked=False)
    report, got, _ = _roundtrip(env, src, provider, "baseline")
    assert got == [] and report["holds"] == [] and report["unresolved"] == []
    del provider.issues[_issue_of(provider, ids["b"])["id"]]
    report, got, _ = _roundtrip(env, src, provider)
    # restore sees nothing wrong: no hold, no unresolved case ...
    assert report["holds"] == [] and report["unresolved"] == []
    assert report["restored"]["cards"] == 1
    # ... and claims no completeness; only the comparator with the source sees the loss.
    assert report["completeness"].startswith("unverified")
    assert _verdicts(got) == [("missing", "cards", ids["b"]),
                              ("missing", "comments", str(ids["c1"] + 3))]


def test_control_unbound_native_comment_is_reported_not_imported(env):
    src, provider, ids = _source(env)
    provider.comment_create(_issue_of(provider, ids["b"])["id"], "added in the provider")
    report, got, _ = _roundtrip(env, src, provider)
    assert got == []
    assert _cases(report["unresolved"]) == ["unbound_native_comment"]


@pytest.mark.parametrize("bad", ["null", "missing", "list", "string"])
def test_control_metadata_not_mapping_holds_card_and_recovers_other(env, bad):
    src, provider, ids = _source(env)
    att = _issue_of(provider, ids["a"])["attachments"][0]
    if bad == "missing":
        del att["metadata"]
    else:
        att["metadata"] = {"null": None, "list": [1, 2], "string": "x"}[bad]
    report, got, dst = _roundtrip(env, src, provider)
    assert report["holds"] == [{"case": "metadata_not_mapping",
                                "issue": _issue_of(provider, ids["a"])["id"], "card": ids["a"]}]
    # the dependency whose endpoint is held stays unresolved, never written
    assert report["unresolved"] == [{"case": "orphan_endpoint", "link": f"{ids['a']}->{ids['b']}",
                                     "endpoint": ids["a"]}]
    assert report["restored"]["cards"] == 1 and report["restored"]["links"] == 0
    # the other valid, independent card is recovered exactly; only A's records are missing
    want, have = rs.snapshot(src), rs.snapshot(dst)
    assert have["cards"] == {ids["b"]: want["cards"][ids["b"]]}
    assert have["comments"] == {k: c for k, c in want["comments"].items() if c["task_id"] == ids["b"]}
    assert have["links"] == {} and have["attachments"] == {}
    assert {d.verdict for d in got} == {"missing"}
    assert ("missing", "cards", ids["a"]) in _verdicts(got)


def _edit_comment(src, cid, body):
    with src:
        src.execute("UPDATE task_comments SET body = ? WHERE id = ?", (body, cid))


def test_second_push_refuses_source_comment_edit_before_any_write(env):
    src, provider, ids = _source(env)
    clean, _, _ = _roundtrip(env, src, provider, "before_edit")
    assert clean["holds"] == []
    before = provider.listing()
    _edit_comment(src, ids["c1"], "rewritten at the source")
    with src:  # an unrelated supported change in the same push must not be written either
        src.execute("UPDATE tasks SET title = 'Beta renamed' WHERE id = ?", (ids["b"],))
    with pytest.raises(PushRefused) as exc:
        push(src, provider, ids["cache"])
    assert exc.value.cases == [{"case": "source_comment_edit_unsupported", "card": ids["a"],
                                "comment": ids["c1"]}]
    assert provider.listing() == before  # provider unchanged on refusal: no partial writes
    report = restore(provider.listing(), ENROLLMENT, _fresh(env, "after_refusal"))
    assert report["holds"] == [] and report["unresolved"] == []  # provider still self-consistent


def test_negative_control_formatting_only_comment_edit_is_pushed_exactly(env):
    src, provider, ids = _source(env)
    native_ids = [c["id"] for c in _issue_of(provider, ids["a"])["comments"]]
    _edit_comment(src, ids["c1"], COMMENT_CRLF.replace("\r\n", "\n") + "\t ")  # same visible text
    push(src, provider, ids["cache"])
    assert [c["id"] for c in _issue_of(provider, ids["a"])["comments"]] == native_ids
    report, got, _ = _roundtrip(env, src, provider)
    assert got == [], rs.format_report(got)
    assert report["holds"] == [] and report["unresolved"] == []


def test_negative_control_external_comment_edit_survives_second_push(env):
    """Unchanged source, edited provider comment: the second push neither overwrites the native
    edit nor is refused; the restore holds the card instead of importing either text."""
    src, provider, ids = _source(env)
    _issue_of(provider, ids["b"])["comments"][0]["body"] = "edited in the provider"
    push(src, provider, ids["cache"])
    assert _issue_of(provider, ids["b"])["comments"][0]["body"] == "edited in the provider"
    report, got, _ = _roundtrip(env, src, provider)
    assert [(h["case"], h["card"], h["field"]) for h in report["holds"]] == \
        [("native_edit_newer", ids["b"], "comment")]
    assert ("missing", "cards", ids["b"]) in _verdicts(got)


@pytest.mark.parametrize("field,value", [("description", "edited in the provider"),
                                         ("priority", 1), ("title", "renamed in the provider")])
def test_second_push_refuses_native_issue_edit_and_keeps_provider_bytes(env, field, value):
    """Unchanged source card, provider-side issue edit, unrelated pending source change on the
    other card: the retry refuses before any write instead of overwriting the native edit."""
    src, provider, ids = _source(env)
    _issue_of(provider, ids["b"])[field] = value
    before = provider.listing()
    with src:  # unrelated pending change on the other card must not be written either
        src.execute("UPDATE tasks SET title = 'Alpha renamed' WHERE id = ?", (ids["a"],))
    with pytest.raises(PushRefused) as exc:
        push(src, provider, ids["cache"])
    assert exc.value.cases == [{"case": "native_edit_newer", "card": ids["b"], "field": field}]
    assert provider.listing() == before  # byte-for-byte: native edit and A's old title kept
    assert _issue_of(provider, ids["b"])[field] == value
    report = restore(provider.listing(), ENROLLMENT, _fresh(env, "after_refusal"))
    assert report["holds"] == [{"case": "native_edit_newer", "card": ids["b"], "field": field}]
    assert report["restored"]["cards"] == 1


def test_second_push_refuses_unreadable_prior_binding(env):
    src, provider, ids = _source(env)
    _issue_of(provider, ids["a"])["attachments"][0]["metadata"] = None
    before = provider.listing()
    with pytest.raises(PushRefused) as exc:
        push(src, provider, ids["cache"])
    assert exc.value.cases == [{"case": "prior_binding_unreadable", "card": ids["a"]}]
    assert provider.listing() == before


def _native_comment(provider, card, cid):
    entry = {e["id"]: e for e in provider.metadata(_issue_of(provider, card)["id"],
                                                   URL_PREFIX + card)["comments"]}[cid]
    return entry["native"]


@pytest.mark.parametrize("provider_side", ["edited", "deleted"])
def test_second_push_refuses_removal_of_unverified_native_comment(env, provider_side):
    """Source removes a mirrored comment whose native copy was edited (or is gone) at the
    provider, with an unrelated pending change on the other card: the retry refuses before any
    write instead of deleting the newer native text."""
    src, provider, ids = _source(env)
    issue_a = _issue_of(provider, ids["a"])
    ncid = _native_comment(provider, ids["a"], ids["c1"])
    if provider_side == "edited":
        next(c for c in issue_a["comments"] if c["id"] == ncid)["body"] = "edited in the provider"
    else:
        provider.comment_delete(issue_a["id"], ncid)
    before = provider.listing()
    with src:
        src.execute("DELETE FROM task_comments WHERE id = ?", (ids["c1"],))
        src.execute("UPDATE tasks SET title = 'Beta renamed' WHERE id = ?", (ids["b"],))
    with pytest.raises(PushRefused) as exc:
        push(src, provider, ids["cache"])
    case = {"edited": "native_comment_edit_newer", "deleted": "removal_target_unverifiable"}
    assert exc.value.cases == [{"case": case[provider_side], "card": ids["a"],
                                "comment": ids["c1"]}]
    assert provider.listing() == before  # byte-for-byte: native edit and B's old title kept
    report = restore(provider.listing(), ENROLLMENT, _fresh(env, "after_refusal"))
    hold = {"edited": ("native_edit_newer", ids["a"]), "deleted": ("comment_missing", ids["a"])}
    assert [(h["case"], h["card"]) for h in report["holds"]] == [hold[provider_side]]


def test_negative_control_unchanged_comment_removal_is_pushed(env):
    src, provider, ids = _source(env)
    ncid = _native_comment(provider, ids["a"], ids["c1"])
    with src:
        src.execute("DELETE FROM task_comments WHERE id = ?", (ids["c1"],))
    push(src, provider, ids["cache"])
    assert ncid not in {c["id"] for c in _issue_of(provider, ids["a"])["comments"]}
    report, got, _ = _roundtrip(env, src, provider)
    assert got == [], rs.format_report(got)
    assert report["holds"] == [] and report["unresolved"] == []
    assert report["restored"]["comments"] == 2
