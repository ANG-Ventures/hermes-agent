"""Opt-in live check of the Linear backend transports (t_54d540be) against the sandbox team.

Never run by CI or a worker without the operator's credentials. On a throwaway board in a temp ``HERMES_HOME`` it
creates two synthetic cards (one blocks the other, the child has one comment), flushes both through
``kanban_linear_transport.LinearTransport``, reads them back, lists the team's issues (this app's own writes must not
come back as changes), then archives every issue it made through ``tests/live/linear_contract.py``'s pinned client.

    KANBAN_MIRROR_CLIENT_ID=... KANBAN_MIRROR_CLIENT_SECRET=... KANBAN_MIRROR_TEAM_ID=... \\
        python -m tests.live.linear_backend_live

Exit: 0 all PASS, 1 any FAIL, 2 any BLOCK (missing credentials included). Output: one ``CHECK`` line per check.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

from tests.live import linear_contract as lcon

NS = "sandbox-linear-backend-live"


def main(*, api_url: str = lcon.LINEAR_API_URL, token_url: str = lcon.LINEAR_TOKEN_URL, out=None) -> int:
    out = out or sys.stdout
    env = {k: os.environ.get(k, "") for k in (lcon.ENV_CLIENT_ID, lcon.ENV_CLIENT_SECRET, lcon.ENV_TEAM_ID)}
    if not all(env.values()):
        print(f"CHECK credentials BLOCK {json.dumps({'missing_env': [k for k, v in env.items() if not v]})}", file=out)
        return 2
    try:
        token = lcon.mint_token(token_url, env[lcon.ENV_CLIENT_ID], env[lcon.ENV_CLIENT_SECRET])
    except lcon.Blocked as exc:
        print(f"CHECK credentials BLOCK {json.dumps({'reason': str(exc)})}", file=out)
        return 2
    os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="linear-backend-live-")
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD"):
        os.environ.pop(var, None)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_linear_out as lo
    from hermes_cli import kanban_linear_transport as lt
    from hermes_cli import kanban_mirror_egress as eg

    client = lcon.LinearClient(api_url, token, env[lcon.ENV_TEAM_ID])
    client.secrets.append(env[lcon.ENV_CLIENT_SECRET])
    h = lcon.Harness(client)
    db = Path(os.environ["HERMES_HOME"]) / "live.db"
    kb.init_db(db)
    conn = kb.connect(db)
    seed = uuid.uuid4().int % 10_000
    parent = kb.create_task(conn, title=eg.synthetic_text(seed, 4), body=eg.synthetic_text(seed + 1, 12))
    child = kb.create_task(conn, title=eg.synthetic_text(seed + 2, 4), body="", parents=[parent])
    kb.add_comment(conn, child, "live-check", eg.synthetic_text(seed + 3, 6))
    lo.enroll(conn, NS)
    viewer = (client.call("Viewer", lt.DOCS["Viewer"]).data or {}).get("viewer") or {}
    workspace = (viewer.get("organization") or {}).get("id")
    tr = lt.LinearTransport(conn, env[lcon.ENV_TEAM_ID], NS, lambda: token, workspace, api_url=api_url,
                            read_delays=lcon.READBACK_DELAYS)

    def made() -> list:
        return [lt.linear_id(r) for (r,) in conn.execute(
            "SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card'").fetchall()]

    def flush():
        got = {c: lo.flush(conn, c, tr) for c in (parent, child)}
        bad = {c: [o.status, o.reason, tr.last_refusal] for c, o in got.items() if o.status != lo.CONFIRMED}
        return (lcon.FAIL, {"not_confirmed": bad}) if bad else (lcon.PASS, {"issues": made()})

    def listed():
        own = [it.issue_id for it in tr.list_issues(None).issues if it.issue_id in made()]
        return (lcon.FAIL, {"own_writes_returned": own}) if own else (lcon.PASS, {"own_writes_returned": 0})

    def cleanup():
        archived = []
        for iid in made():
            if (h.read_issue(iid) or {}).get("team", {}).get("id") == client.team_id:
                client.owned_issue_ids.append(iid)
                r = client.call("IssueArchive", lcon.M_ISSUE_ARCHIVE, {"id": iid}, expect=lcon.ALREADY_ARCHIVED)
                archived.append([iid, lcon.succeeded(r, "issueArchive")])
        return (lcon.PASS if archived and all(ok for _, ok in archived) else lcon.FAIL), {"archived": archived}

    try:
        h.record("backend.flush_two_cards", flush)
        h.record("backend.list_skips_own_writes", listed)
    finally:
        h.record("backend.cleanup_archived", cleanup)
        conn.close()
    for c in h.checks:
        print(f"CHECK {c.name} {c.status} {json.dumps(c.evidence, sort_keys=True)}", file=out)
    statuses = {c.status for c in h.checks}
    return 1 if lcon.FAIL in statuses else 2 if lcon.BLOCK in statuses else 0


if __name__ == "__main__":
    sys.exit(main())
