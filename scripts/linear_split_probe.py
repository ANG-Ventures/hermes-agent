#!/usr/bin/env python3
# SCHEDULE: manual (the operator runs it once, before the first board is enrolled with ``enrollment_profile: split``)
"""Does Linear keep one card's comment index when it is split over several large attachments? A LIVE check (t_e4777f23).

It writes to Linear: ONE issue with synthetic text in the team of a configured board, under a throwaway namespace, with
an index of 6,500 made-up entries, then 10,000. It reads each back, compares every entry and archives the issue, also
when a step fails. No board file is opened and no comment is created. The index goes through the transport's own code.

Refused before any request: a namespace that does not start with ``probe-``, and one that any board in the owner's
config names, whatever backend that board has. The credentials are the ones ``linear-sync`` reads.

    <venv>/bin/python scripts/linear_split_probe.py --team-of SLUG --namespace probe-NAME

Exit 0: both read back exactly and the issue is archived; 1: a step failed (its reason is printed); 2: refused to run.
"""
from __future__ import annotations

import argparse
import random
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIRST, SECOND = 6_500, 10_000   # two full attachments beside the record, then three
ARCHIVE = "mutation IssueArchive($id: String!) { issueArchive(id: $id) { success } }"


class Refused(Exception):
    """Nothing was sent."""


def settings_for(team_of: str, namespace: str) -> dict:
    from hermes_cli import kanban_backend_setting as kbs
    if not re.fullmatch(r"probe-[a-z0-9-]{1,56}", namespace):
        raise Refused(f"namespace {namespace!r} must be probe-<name>")
    try:
        linear = kbs._board_owner_kanban_section().get("linear")
        boards = dict(linear["boards"])
    except Exception as exc:
        raise Refused(f"the board owner's config has no readable kanban.linear.boards ({type(exc).__name__})") from exc
    if any(not isinstance(e, dict) or not isinstance(e.get("namespace"), str) for e in boards.values()):
        raise Refused("a kanban.linear.boards entry has no readable namespace")
    used = sorted(slug for slug, e in boards.items() if e["namespace"].strip().lower() == namespace)
    if used:
        raise Refused(f"namespace {namespace!r} belongs to configured board(s) {', '.join(map(str, used))}")
    entry = boards.get(team_of)
    if entry is None or not all(isinstance(entry.get(k), str) and entry[k] for k in ("team_id", "workspace_id")):
        raise Refused(f"kanban.linear.boards.{team_of} names no team and workspace")
    return {"team_id": entry["team_id"], "workspace_id": entry["workspace_id"], "namespace": namespace, "real_text": True,
            "send": kbs.SEND_DEFERRED, kbs.ENROLLMENT_PROFILE_KEY: kbs.SPLIT_ENROLLMENT}


def entries(n: int) -> dict:
    from hermes_cli import kanban_linear_transport as lt
    rnd = random.Random(4777)
    return {str(700_000 + 20 * i): lt.comment_entry(str(uuid.UUID(int=rnd.getrandbits(128), version=4)), f"synthetic {i}",
                                                    (f"synthetic-lane-{i % 13:02d}", 1_795_000_000 + 30 * i))
            for i in range(n)}


def probe(tr, log: list) -> None:
    """Create, write, read, grow, read; raises on the first thing that is not exact."""
    from hermes_cli import kanban_linear_transport as lt
    tr.setup()
    iid, card = str(uuid.uuid4()), f"t_{uuid.uuid4().hex[:8]}"
    state = tr._states.get("Triage") or next(iter(tr._states.values()))
    print(f"issue: {iid}", flush=True)
    try:
        data, err = tr._call("IssueCreate", {"input": {
            "id": iid, "teamId": tr.team_id, "title": "Synthetic probe: split comment index", "stateId": state, "priority": 0,
            "description": "Made by scripts/linear_split_probe.py. It archives this issue itself."}})
        if err or not (data.get("issueCreate") or {}).get("success"):
            raise lt.LinearError(f"IssueCreate: not applied {err[:200]}")
        tr.owned.add(iid)
        for n in (FIRST, SECOND):
            index = entries(n)
            tr._put_meta(iid, card, {"schema": lt.SCHEMA, "task_id": card, "comments": index, "links": {}, "card": {
                "id": card, "title": "synthetic", "body": "synthetic", "status": "triage", "priority": 0}})

            def read():
                got, error, _ = tr._request("ReadBatch", lt.READ_BATCH, {"issues": [iid], "comments": [], "ni": 1, "nc": 1})
                nodes = (got.get("issues") or {}).get("nodes")
                return tr._meta(nodes[0]) if nodes and not error else None
            meta = tr._read_retry(read, lambda m: m is not None and m["comments"] == index)
            layout = tr._layouts[tr._url(card)]
            if meta is None or meta["comments"] != index:
                raise lt.LinearError(f"{n} entries did not read back exactly")
            print(f"exact: {n} entries in the record and {len(layout.held)} more attachment(s) of "
                  f"{', '.join(str(p.size) for p in layout.held)} characters", flush=True)
    finally:   # an unanswered create may have landed too
        data, err, _ = tr._request("IssueArchive", ARCHIVE, {"id": iid})
        archived = not err and (data.get("issueArchive") or {}).get("success") is True
        print(f"archived: {'yes' if archived else 'NO, archive it by hand'}", flush=True)
        for op, sent, status, got, seconds in log:
            print(f"  {op}: sent={sent} bytes, HTTP {status}, reply={got} bytes, {seconds:.2f} s")
    if not archived:
        raise lt.LinearError("the issue is not archived")


def main(argv: list | None = None, *, post=None, token_source=None) -> int:
    ap = argparse.ArgumentParser(description="One live check on Linear: a comment index split over several attachments.")
    ap.add_argument("--team-of", required=True, metavar="SLUG", help="the configured board whose team gets the issue")
    ap.add_argument("--namespace", required=True, help="a throwaway namespace, probe-<name>")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(REPO))
    from hermes_cli import kanban_linear_transport as lt, linear_client as lc
    from hermes_cli.env_loader import load_hermes_dotenv
    send, log = post or lc.http_post, []

    def logged(url, body, headers, timeout):
        op, start = re.search(rb'"operationName": "(\w+)"', body), time.perf_counter()
        status = got = 0
        try:
            status, _, raw = reply = send(url, body, headers, timeout)
            got = len(raw)
            return reply
        finally:
            log.append((op[1].decode() if op else "?", len(body), status, got, time.perf_counter() - start))

    try:
        settings = settings_for(args.team_of, args.namespace)
        if token_source is None:
            load_hermes_dotenv()
        unbound = lt.build(settings, post=logged, token_source=token_source)
    except (Refused, lt.TransportRefused) as exc:
        print(f"linear_split_probe: refused: {exc}", file=sys.stderr)
        return 2
    try:
        probe(unbound.bind(sqlite3.connect(":memory:")), log)
    except (lt.LinearError, lt.TransportRefused, lc.TokenRefused, lc.TokenPaced, lc.TeamPinViolation, OSError) as exc:
        print(f"FAIL  {type(exc).__name__}: {exc}")
        return 1
    print("PASS  Linear keeps a split comment index")
    return 0


if __name__ == "__main__":
    sys.exit(main())
