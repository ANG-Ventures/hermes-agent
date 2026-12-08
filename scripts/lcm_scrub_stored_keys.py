#!/usr/bin/env python3
"""Count, and on --apply mask, API-key shapes stored in an LCM store's messages table (t_66d769d6).

Rows stored before ingest redaction covered a key shape still hold it raw (56 of 3.7 M on the Studio, 2026-12-08).
The read path masks them (LCMEngine.handle_tool_call, lcm/secret_mask.py); this masks them in the stored rows.

Default is a DRY RUN: the store is opened read-only (mode=ro, query_only) and the script prints counts only, never a
key, a match or any message text.

--apply rewrites only the matched spans, in place, in the columns content, search_content and tool_calls, and
appends the changed store_ids (one per line) to --changed-ids after each committed batch, so a crash mid-run still
leaves the list of every row already rewritten. Each match is replaced by the redactor's non-reusable
label (``«redacted:ghp_…»``, agent.redact._mask_token_nonreusable) padded with ``*`` to the match's length, so source
offsets and saved ``lcm:<id>:a-b`` references stay valid. An UPDATE of search_content fires the store's
msg_fts_update trigger, so the full-text index follows. Stop the gateway (or take a backup) before --apply.

--apply also sets ``replay_digest`` on each rewritten row (t_1481197e): the sha256 of the row's raw replay identity
before the rewrite, so a host that replays the raw transcript after a restart still matches the row instead of
saving it again. A row whose replay identity reads an externalized payload (its text holds a ``ref=`` placeholder)
gets none; those are counted as rows_without_replay_digest.

--apply refuses while any other process has the store open (the gateway's LCM engine keeps its connection open for its
whole life, so an open handle is how a running writer shows): it lists the pids holding the db, -wal or -shm file
with ``lsof -t`` (or, without lsof, by reading /proc/*/fd), and refuses when that list is non-empty or when neither
probe can run. --force skips the check.

The dry run also counts summary_nodes.summary values and externalized payload files (--externalized-dir, default
``lcm-large-outputs`` next to the store) that hold a key shape. Neither is rewritten, not even by --apply.

What counts as a key shape: agent.redact's prefix patterns (_PREFIX_RE, the same definition the 56 count used), plus
the same prefixes right after a JSON escape (``\\n``, ``\\t``, ``\\r``, ``\\"``, ``\\\\``, ``\\/``): in a JSON-encoded
row the escape's letter sits before the prefix and _PREFIX_RE's look-behind skips it.
Only a real escape counts: ``\\\\n`` (an escaped backslash, then the letter n) is not one.

Skipped, never rewritten: values in the encrypted-row envelope (``lcm-aead-v1:``); their base64 body can look like a
key, and rewriting it would destroy the row. They are counted as encrypted_values_skipped.

This is a LOGICAL scrub. Old bytes can stay on disk after --apply: in the WAL (a reader holding an older snapshot), in
free pages, and in older FTS5 index segments. To purge them, stop every reader, then run
``INSERT INTO messages_fts(messages_fts) VALUES('optimize')`` and ``VACUUM`` (and check the -wal file is gone). Rotate
any key that was stored either way; a scrub does not replace rotation.

usage: lcm_scrub_stored_keys.py [--db PATH] [--since YYYY-MM-DD] [--externalized-dir DIR]
                                [--apply --changed-ids FILE [--force]]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

_REPO = os.environ.get("LCM_SCRUB_AGENT_REPO") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO)
from agent import redact  # noqa: E402
from plugins.context_engine.lcm.message_content import normalize_content_value  # noqa: E402
from plugins.context_engine.lcm.reconcile import ReconcileMixin  # noqa: E402
from plugins.context_engine.lcm.replay_digest import replay_digest_value  # noqa: E402

COLUMNS = ("content", "search_content", "tool_calls")
AEAD_PREFIX = "lcm-aead-v1:"  # plugins/context_engine/lcm/storage_security.AEAD_PREFIX (the test pins they match)
BATCH = 5000


def key_regex() -> re.Pattern[str]:
    alternation = "|".join(redact._PREFIX_PATTERNS)
    return re.compile(r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt\"\\/]))(" + alternation + r")(?![A-Za-z0-9_-])")


def prefix_label(token: str) -> str:
    return next((p for p in redact._PREFIX_SUBSTRINGS if token.startswith(p)), "?")


def fixed_width_mask(token: str) -> str:
    """The redactor's non-reusable label, padded with ``*`` to the token's length (Prism 921171f7ece3).

    Same length keeps every saved offset and ``lcm:<id>:a-b`` reference into the row pointing at the same text after
    --apply. A token shorter than the label becomes all ``*``.
    """
    label = redact._mask_token_nonreusable(token)
    return label.ljust(len(token), "*") if len(label) <= len(token) else "*" * len(token)


def scrub_text(text: str, rx: re.Pattern[str]) -> tuple[str, list[str]]:
    """Return (text with every key-shape span masked, the prefix label of each masked span)."""
    labels: list[str] = []

    def repl(m: re.Match[str]) -> str:
        at = m.start(1)
        if at and text[at - 1] in "nrt":  # matched through the JSON-escape look-behind: is that backslash real?
            backslashes = len(text[:at - 1]) - len(text[:at - 1].rstrip("\\"))
            if backslashes % 2 == 0:
                return m.group(0)
        labels.append(prefix_label(m.group(1)))
        return fixed_width_mask(m.group(1))

    return rx.sub(repl, text), labels


def raw_replay_digest(content: str | None, tool_calls: str | None) -> str | None:
    """Digest of a raw stored row's replay identity (reconcile's stored-row identity of a plain row: the content,
    and the canonical tool_calls). None when that identity reads an externalized payload or tool_calls is not JSON."""
    if any(isinstance(v, str) and "ref=" in v and "xternalized" in v for v in (content, tool_calls)):
        return None
    try:
        decoded = json.loads(tool_calls) if tool_calls else None
    except ValueError:
        return None
    identity_content = normalize_content_value(content) or ""
    return replay_digest_value(identity_content, ReconcileMixin._stable_tool_calls_identity(decoded))


def _ensure_replay_digest_column(conn: sqlite3.Connection) -> None:
    """Same additive column and partial index MessageStore creates (no-op once the store has opened it)."""
    if "replay_digest" not in {row[1] for row in conn.execute("PRAGMA table_info(messages)")}:
        conn.execute("ALTER TABLE messages ADD COLUMN replay_digest TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_replay_digest ON messages(store_id, replay_digest) "
        "WHERE replay_digest IS NOT NULL"
    )


def open_holders(db: str) -> list[int] | None:
    """Pids (other than ours) that have the store's db, -wal or -shm file open; None when no probe can tell."""
    paths = [p for p in (db, db + "-wal", db + "-shm") if os.path.exists(p)]
    me = os.getpid()
    lsof = shutil.which("lsof")
    if lsof:
        try:
            out = subprocess.run([lsof, "-t", "--", *paths], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            out = None
        if out is not None and out.returncode in (0, 1):  # lsof exits 1 when no process has the files open
            return sorted({int(x) for x in out.stdout.split() if x.isdigit()} - {me})
    if os.path.isdir("/proc/self/fd"):
        targets = {os.path.realpath(p) for p in paths}
        pids: set[int] = set()
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or int(entry) == me:
                continue
            try:
                fds = os.listdir(f"/proc/{entry}/fd")
            except OSError:
                continue
            for fd in fds:
                try:
                    if os.readlink(f"/proc/{entry}/fd/{fd}") in targets:
                        pids.add(int(entry))
                        break
                except OSError:
                    continue
        return sorted(pids)
    return None


def count_unscrubbed(conn: sqlite3.Connection, externalized_dir: str | None, rx: re.Pattern[str]) -> dict:
    """Counts only: summary nodes and externalized payload files holding a key shape (never rewritten)."""
    gates = tuple(redact._PREFIX_SUBSTRINGS)
    out = {"summary_nodes_scanned": 0, "summary_nodes_with_key_shape": 0}
    try:
        rows = conn.execute("SELECT summary FROM summary_nodes")
    except sqlite3.OperationalError:
        out["summary_nodes_scanned"] = None
        rows = []
    for (summary,) in rows:
        out["summary_nodes_scanned"] += 1
        if isinstance(summary, str) and any(g in summary for g in gates) and not summary.startswith(AEAD_PREFIX):
            if scrub_text(summary, rx)[1]:
                out["summary_nodes_with_key_shape"] += 1
    out["externalized_dir_exists"] = bool(externalized_dir and os.path.isdir(externalized_dir))
    out["externalized_files_scanned"] = 0
    out["externalized_files_with_key_shape"] = 0
    if out["externalized_dir_exists"]:
        for name in sorted(os.listdir(externalized_dir)):
            path = os.path.join(externalized_dir, name)
            if not name.endswith(".json") or os.path.islink(path) or not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8-sig", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            out["externalized_files_scanned"] += 1
            if any(g in text for g in gates) and scrub_text(text, rx)[1]:
                out["externalized_files_with_key_shape"] += 1
    return out


def _since_epoch(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


def run(db: str, *, apply: bool, changed_ids_path: str | None, since: str | None, limit: int = 0,
        externalized_dir: str | None = None) -> dict:
    rx = key_regex()
    gates = tuple(redact._PREFIX_SUBSTRINGS)
    since_ts = _since_epoch(since) if since else None
    if apply:
        conn = sqlite3.connect(db, timeout=60)
        with conn:
            _ensure_replay_digest_column(conn)
    else:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only=ON")
    report: dict = {
        "db": db, "mode": "apply" if apply else "dry-run", "rows_scanned": 0, "rows_with_key_shape": 0,
        "rows_by_column": {c: 0 for c in COLUMNS}, "spans": 0, "spans_after_json_escape": 0,
        "by_role": {}, "by_prefix": {}, "superseded_rows": 0, "encrypted_values_skipped": 0,
        "rows_without_replay_digest": 0,
    }
    if since_ts is not None:
        report["since"] = since
        report["rows_with_key_shape_since"] = 0
    changed: list[int] = []
    ids_fh = open(changed_ids_path, "x", encoding="utf-8") if apply and changed_ids_path else None
    t0 = time.time()
    last = 0
    while True:
        rows = conn.execute(
            "SELECT store_id, role, superseded_by, COALESCE(ingested_at, timestamp), content, search_content, tool_calls"
            " FROM messages WHERE store_id > ? ORDER BY store_id LIMIT ?",
            (last, BATCH),
        ).fetchall()
        if not rows:
            break
        updates = []
        for store_id, role, superseded_by, ts, *values in rows:
            last = store_id
            report["rows_scanned"] += 1
            new_values = {}
            row_labels: list[str] = []
            for col, val in zip(COLUMNS, values):
                if not isinstance(val, str) or not any(g in val for g in gates):
                    continue
                if val.startswith(AEAD_PREFIX):
                    report["encrypted_values_skipped"] += 1
                    continue
                new, labels = scrub_text(val, rx)
                if labels:
                    new_values[col] = new
                    report["rows_by_column"][col] += 1
                    row_labels.extend(labels)
                    report["spans"] += len(labels)
                    report["spans_after_json_escape"] += max(0, len(labels) - len(redact._PREFIX_RE.findall(val)))
            if not new_values:
                continue
            report["rows_with_key_shape"] += 1
            if superseded_by is not None:
                report["superseded_rows"] += 1
            if since_ts is not None and ts is not None and ts >= since_ts:
                report["rows_with_key_shape_since"] += 1
            report["by_role"][role] = report["by_role"].get(role, 0) + 1
            for label in set(row_labels):
                report["by_prefix"][label] = report["by_prefix"].get(label, 0) + 1
            if apply:
                digest = raw_replay_digest(values[0], values[2])
                if digest is None:
                    report["rows_without_replay_digest"] += 1
                updates.append((store_id, new_values, digest))
        if apply and updates:
            with conn:
                for store_id, new_values, digest in updates:
                    cols = sorted(new_values)
                    conn.execute(
                        "UPDATE messages SET " + ", ".join(f"{c} = ?" for c in cols)
                        + ", replay_digest = COALESCE(replay_digest, ?) WHERE store_id = ?",
                        [new_values[c] for c in cols] + [digest, store_id],
                    )
                    changed.append(store_id)
            if ids_fh is not None:  # after the commit: every id listed is a row already rewritten
                ids_fh.writelines(f"{sid}\n" for sid, _, _ in updates)
                ids_fh.flush()
                os.fsync(ids_fh.fileno())
        if limit and report["rows_scanned"] >= limit:
            break
    if not apply:
        report.update(count_unscrubbed(conn, externalized_dir, rx))
    conn.close()
    if ids_fh is not None:
        ids_fh.close()
    report["by_prefix"] = dict(sorted(report["by_prefix"].items(), key=lambda kv: -kv[1]))
    report["secs"] = round(time.time() - t0, 1)
    if apply:
        report["rows_changed"] = len(changed)
        if changed_ids_path:
            report["changed_ids"] = changed_ids_path
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.path.expanduser(os.path.join(os.environ.get("HERMES_HOME", "~/.hermes"), "lcm.db")))
    ap.add_argument("--since", help="also count rows ingested on/after this date (America/Los_Angeles)")
    ap.add_argument("--apply", action="store_true", help="rewrite the matched spans (default: dry run, counts only)")
    ap.add_argument("--changed-ids", help="with --apply: file to write the changed store_ids to (required)")
    ap.add_argument("--force", action="store_true", help="with --apply: skip the check that no process has the store open")
    ap.add_argument("--externalized-dir", help="externalized payload dir to count (default: lcm-large-outputs by the store)")
    ap.add_argument("--limit", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.apply and not args.changed_ids:
        ap.error("--apply needs --changed-ids FILE")
    if args.apply and os.path.lexists(args.changed_ids):
        ap.error(f"--changed-ids {args.changed_ids} exists; name a new file (it is never overwritten)")
    if not os.path.exists(args.db):
        ap.error(f"no store at {args.db}")
    if args.apply and not args.force:
        holders = open_holders(args.db)
        if holders is None:
            ap.error("cannot tell whether the store is open (no lsof, no /proc); stop the gateway and pass --force")  # windows-footgun: ok (message text, not an open() call)
        if holders:
            ap.error(f"the store is open by pid(s) {', '.join(map(str, holders))}; stop the gateway, or pass --force")
    externalized_dir = args.externalized_dir or os.path.join(os.path.dirname(os.path.abspath(args.db)), "lcm-large-outputs")
    print(json.dumps(run(args.db, apply=args.apply, changed_ids_path=args.changed_ids, since=args.since,
                         limit=args.limit, externalized_dir=externalized_dir), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
