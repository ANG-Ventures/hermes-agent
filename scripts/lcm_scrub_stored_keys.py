#!/usr/bin/env python3
"""Count, and on --apply mask, API-key shapes stored in an LCM store's messages table (t_66d769d6).

Rows stored before ingest redaction covered a key shape still hold it raw (56 of 3.7 M on the Studio, 2026-12-08).
The read path masks them (LCMEngine.handle_tool_call, lcm/secret_mask.py); this masks them in the stored rows.

Default is a DRY RUN: the store is opened read-only (mode=ro, query_only) and the script prints counts only, never a
key, a match or any message text.

--apply rewrites only the matched spans, in place, in the columns content, search_content and tool_calls, and
writes the changed store_ids (one per line) to --changed-ids. Each match is replaced by the redactor's non-reusable
label (``«redacted:ghp_…»``, agent.redact._mask_token_nonreusable) padded with ``*`` to the match's length, so source
offsets and saved ``lcm:<id>:a-b`` references stay valid. An UPDATE of search_content fires the store's
msg_fts_update trigger, so the full-text index follows. Stop the gateway (or take a backup) before --apply.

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

usage: lcm_scrub_stored_keys.py [--db PATH] [--since YYYY-MM-DD] [--apply --changed-ids FILE]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

_REPO = os.environ.get("LCM_SCRUB_AGENT_REPO") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO)
from agent import redact  # noqa: E402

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


def _since_epoch(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


def run(db: str, *, apply: bool, changed_ids_path: str | None, since: str | None, limit: int = 0) -> dict:
    rx = key_regex()
    gates = tuple(redact._PREFIX_SUBSTRINGS)
    since_ts = _since_epoch(since) if since else None
    if apply:
        conn = sqlite3.connect(db, timeout=60)
    else:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only=ON")
    report: dict = {
        "db": db, "mode": "apply" if apply else "dry-run", "rows_scanned": 0, "rows_with_key_shape": 0,
        "rows_by_column": {c: 0 for c in COLUMNS}, "spans": 0, "spans_after_json_escape": 0,
        "by_role": {}, "by_prefix": {}, "superseded_rows": 0, "encrypted_values_skipped": 0,
    }
    if since_ts is not None:
        report["since"] = since
        report["rows_with_key_shape_since"] = 0
    changed: list[int] = []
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
                updates.append((store_id, new_values))
        if apply and updates:
            with conn:
                for store_id, new_values in updates:
                    cols = sorted(new_values)
                    conn.execute(
                        "UPDATE messages SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE store_id = ?",
                        [new_values[c] for c in cols] + [store_id],
                    )
                    changed.append(store_id)
        if limit and report["rows_scanned"] >= limit:
            break
    conn.close()
    report["by_prefix"] = dict(sorted(report["by_prefix"].items(), key=lambda kv: -kv[1]))
    report["secs"] = round(time.time() - t0, 1)
    if apply:
        report["rows_changed"] = len(changed)
        if changed_ids_path:
            with open(changed_ids_path, "x", encoding="utf-8") as fh:
                fh.writelines(f"{sid}\n" for sid in changed)
            report["changed_ids"] = changed_ids_path
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.path.expanduser(os.path.join(os.environ.get("HERMES_HOME", "~/.hermes"), "lcm.db")))
    ap.add_argument("--since", help="also count rows ingested on/after this date (America/Los_Angeles)")
    ap.add_argument("--apply", action="store_true", help="rewrite the matched spans (default: dry run, counts only)")
    ap.add_argument("--changed-ids", help="with --apply: file to write the changed store_ids to (required)")
    ap.add_argument("--limit", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.apply and not args.changed_ids:
        ap.error("--apply needs --changed-ids FILE")
    if args.apply and os.path.lexists(args.changed_ids):
        ap.error(f"--changed-ids {args.changed_ids} exists; name a new file (it is never overwritten)")
    if not os.path.exists(args.db):
        ap.error(f"no store at {args.db}")
    print(json.dumps(run(args.db, apply=args.apply, changed_ids_path=args.changed_ids, since=args.since,
                         limit=args.limit), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
