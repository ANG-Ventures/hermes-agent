import re
import sys
sys.path.insert(0, "..")
from t73_hunks import File
from t73_store import sub

# ---- contract
sub("persistence/authority/coordination.py", [
    ('    "OBLIGATION_MAX_ROWS",\n', '    "OBLIGATION_MAX_ROWS",\n    "OBLIGATION_MAX_UNDELIVERED_ROWS",\n'),
    ('    "TURN_LEASE_SWEEP_GRACE_SECONDS",\n', '    "TURN_LEASE_SWEEP_GRACE_SECONDS",\n', ) if False else
    ('    "RetryDue",\n', '    "RetryDue",\n    "UndeliveredChat",\n'),
    ('    "is_flood_error",\n', '    "is_flood_error",\n    "is_unresendable_obligation",\n'),
    ('OBLIGATION_MAX_ROWS = 500\n', '''OBLIGATION_MAX_ROWS = 500
#: The part of ``OBLIGATION_MAX_ROWS`` that rows no resend will deliver may take: replies to deleted chats once filled 408 of the 500 rows and left 27 minutes of delivered history.
OBLIGATION_MAX_UNDELIVERED_ROWS = 100
'''),
    ('_HOLDER_PID = re.compile(', '''# The Discord adapter's dead-channel cache refusal, exactly as it writes it (plugins/platforms/discord/adapter.py).
_DISCORD_DEAD_CACHE_RE = re.compile(r"Unknown Channel \\d+ \\(deleted; cached 404 10003\\)")
_HOLDER_PID = re.compile('''),
    ('''def _flood_wait_seconds(''', '''def is_unresendable_obligation(platform: Any, last_error: Any, attempts: Any) -> bool:
    """A ``failed`` row no resend will deliver: its attempts are spent, or its Discord channel is deleted (the adapter's dead-channel cache refuses every resend). A reversible denial (bot blocked, missing permission) is still owed: the boot sweep resends it once access is restored."""
    return int(attempts or 0) >= OBLIGATION_MAX_ATTEMPTS or (
        str(platform or "").lower() == "discord" and bool(_DISCORD_DEAD_CACHE_RE.fullmatch(str(last_error or ""))))


def _flood_wait_seconds('''),
    ('''    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
''', '''    def list_undelivered_chats(self, *, since: float) -> tuple[UndeliveredChat, ...]:
        """One read: the chats with ``failed`` or ``abandoned`` obligations created at or after ``since``, most rows first (ties by platform, then chat id)."""
        ...

    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
'''),
])
p = "persistence/authority/coordination.py"
s = open(p).read()
m = re.search(r"@dataclass\([^)]*\)\nclass RetryDue:\n.*?\n\n\n", s, re.S)
deco = m.group(0).split("\n", 1)[0]
s = s[:m.end()] + deco + '''
class UndeliveredChat:
    """How many replies to one chat ended undelivered, with the greatest of their error texts (``None`` when none has one)."""

    platform: str
    chat_id: str
    count: int
    last_error: Optional[str]


''' + s[m.end():]
open(p, "w").write(s)

# ---- sqlite
sub("persistence/sqlite/gateway/_delivery_ledger.py", [
    ('''    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS, OBLIGATION_RECONNECTED_MARKER,
    OBLIGATION_RETENTION_SECONDS, OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation, FailedObligationRow, OwnerStamp,
    RecordedOwner, RetryCandidate, RetryDue, flood_not_before, is_flood_error,
''', '''    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS, OBLIGATION_MAX_UNDELIVERED_ROWS,
    OBLIGATION_RECONNECTED_MARKER, OBLIGATION_RETENTION_SECONDS, OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation,
    FailedObligationRow, OwnerStamp, RecordedOwner, RetryCandidate, RetryDue, UndeliveredChat, flood_not_before,
    is_flood_error, is_unresendable_obligation,
'''),
    ('''# Drops settled rows past retention, then the oldest rows over the row cap, settled ones first.
''', '''# Abandons stale failed rows, drops settled rows past retention, then bounds the rows no resend will deliver and
# the whole table.
'''),
    ('''must run inside the caller's transaction."""
''', '''must run inside the caller's transaction."""
    # A failed row past the stale cutoff is what the sweeps would abandon; a live owner's whole-chat
    # death row is skipped by every runtime sweep, so age it out here instead of waiting for a restart.
    conn.execute(
        """UPDATE delivery_obligations SET state='abandoned', updated_at=?
           WHERE state='failed' AND created_at < ?""", (now, now - OBLIGATION_STALE_AFTER_SECONDS))
'''),
    ('''    total = conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]
    if total > OBLIGATION_MAX_ROWS:
        conn.execute(
            """DELETE FROM delivery_obligations WHERE obligation_id IN (
                 SELECT obligation_id FROM delivery_obligations
                 ORDER BY CASE state
                            WHEN 'delivered' THEN 0
                            WHEN 'abandoned' THEN 1
                            ELSE 2
                          END, updated_at ASC
                 LIMIT ?)""", (total - OBLIGATION_MAX_ROWS,))
''', '''    # Own bound for rows that will never be resent: abandoned rows (oldest first), then failed rows whose
    # chat is dead or whose retries are spent (oldest first). Any other failed row is still owed (reconnect,
    # flood, backoff, boot sweep) and is neither counted nor evicted; pending/attempting rows are in flight.
    terminal = [oid for oid, state, platform, err, attempts in conn.execute(
        """SELECT obligation_id, state, platform, last_error, attempts FROM delivery_obligations
           WHERE state IN ('failed', 'abandoned')
           ORDER BY CASE state WHEN 'abandoned' THEN 0 ELSE 1 END, created_at ASC""").fetchall()
        if state == "abandoned" or is_unresendable_obligation(platform, err, attempts)]
    excess = len(terminal) - OBLIGATION_MAX_UNDELIVERED_ROWS
    if excess > 0:
        conn.executemany("DELETE FROM delivery_obligations WHERE obligation_id=?", [(oid,) for oid in terminal[:excess]])
    total = conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]
    if total > OBLIGATION_MAX_ROWS:
        # Shared cap: delivered first, then rows no resend will deliver, then the owed/in-flight rest.
        def _rank(state, platform, err, attempts):
            if state in ("delivered", "abandoned"):
                return 0 if state == "delivered" else 1
            return 2 if state == "failed" and is_unresendable_obligation(platform, err, attempts) else 3
        rows = sorted(conn.execute(
            "SELECT obligation_id, state, platform, last_error, attempts, updated_at FROM delivery_obligations"
        ).fetchall(), key=lambda r: (_rank(r[1], r[2], r[3], r[4]), r[5]))
        conn.executemany("DELETE FROM delivery_obligations WHERE obligation_id=?",
                         [(r[0],) for r in rows[:total - OBLIGATION_MAX_ROWS]])
'''),
    ('''    # The owner stamps of rows still awaiting delivery''', '''    # The read behind the gateway's failed-day report.
    def list_undelivered_chats(self, *, since: float) -> tuple[UndeliveredChat, ...]:
        def _read(conn):
            return conn.execute(
                """SELECT platform, chat_id, COUNT(*), MAX(last_error) FROM delivery_obligations
                   WHERE state IN ('failed', 'abandoned') AND created_at >= ?
                   GROUP BY platform, chat_id ORDER BY COUNT(*) DESC, platform, chat_id""", (since,)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(UndeliveredChat(platform=platform, chat_id=chat_id, count=count, last_error=last_error)
                     for platform, chat_id, count, last_error in rows)

    # The owner stamps of rows still awaiting delivery'''),
])

# ---- reference
sub("tests/contracts/_reference/authority/coordination_obligations.py", [
    ("    OBLIGATION_MAX_ROWS,\n", "    OBLIGATION_MAX_ROWS,\n    OBLIGATION_MAX_UNDELIVERED_ROWS,\n"),
    ("    RetryDue,\n", "    RetryDue,\n    UndeliveredChat,\n"),
    ("    is_flood_error,\n)", "    is_flood_error,\n    is_unresendable_obligation,\n)"),
    ('_PRUNE_ORDER = {"delivered": 0, "abandoned": 1}\n', '''
def _unresendable(row: dict[str, Any]) -> bool:
    return row["state"] == "abandoned" or (
        row["state"] == "failed" and is_unresendable_obligation(row["platform"], row["last_error"], row["attempts"]))


def _prune_rank(row: dict[str, Any]) -> int:
    """Eviction order under the shared cap: delivered, abandoned, unresendable failures, then rows still owed."""
    if row["state"] in ("delivered", "abandoned"):
        return 0 if row["state"] == "delivered" else 1
    return 2 if _unresendable(row) else 3
'''),
    ('''        for key in [key for key, row in rows.items() if row["state"] in ("delivered"''', '''        for row in rows.values():
            if row["state"] == "failed" and row["created_at"] < now - OBLIGATION_STALE_AFTER_SECONDS:
                row.update(state="abandoned", updated_at=now)
        for key in [key for key, row in rows.items() if row["state"] in ("delivered"'''),
    ('''        if len(rows) > OBLIGATION_MAX_ROWS:
            ordered = sorted(rows.values(), key=lambda row: (_PRUNE_ORDER.get(row["state"], 2), row["updated_at"]))
''', '''        terminal = sorted((row for row in rows.values() if _unresendable(row)),
                          key=lambda row: (row["state"] != "abandoned", row["created_at"]))
        for row in terminal[:max(0, len(terminal) - OBLIGATION_MAX_UNDELIVERED_ROWS)]:
            del rows[row["obligation_id"]]
        if len(rows) > OBLIGATION_MAX_ROWS:
            ordered = sorted(rows.values(), key=lambda row: (_prune_rank(row), row["updated_at"]))
'''),
    ('''    def list_obligation_owners(self)''', '''    def list_undelivered_chats(self, *, since: float) -> tuple[UndeliveredChat, ...]:
        chats: dict[tuple[str, str], list[Optional[str]]] = {}
        for row in self._obligations().values():
            if row["state"] in ("failed", "abandoned") and row["created_at"] >= since:
                chats.setdefault((row["platform"], row["chat_id"]), []).append(row["last_error"])
        return tuple(UndeliveredChat(platform=platform, chat_id=chat_id, count=len(errors),
                                     last_error=max((e for e in errors if e is not None), default=None))
                     for (platform, chat_id), errors in sorted(chats.items(), key=lambda item: (-len(item[1]), item[0])))

    def list_obligation_owners(self)'''),
])

# ---- contract cases
sub("tests/contracts/authority/test_delivery_ledger_contract.py", [
    ("    OBLIGATION_FLOOD_MARKER,\n    OBLIGATION_REC", "    OBLIGATION_FLOOD_MARKER,\n    OBLIGATION_MAX_UNDELIVERED_ROWS,\n    OBLIGATION_REC"),
    ("    RetryDue,\n    flood", "    RetryDue,\n    UndeliveredChat,\n    flood"),
    ("    is_flood_error,\n)", "    is_flood_error,\n    is_unresendable_obligation,\n)"),
    ("def test_crash_left_reply_is_unowned", '''DEAD_CHANNEL = "Unknown Channel 1566981483095261244 (deleted; cached 404 10003)"


def test_unresendable_policy():
    assert is_unresendable_obligation("discord", DEAD_CHANNEL, 0) and is_unresendable_obligation("telegram", "HTTP 500", 3)
    assert not is_unresendable_obligation("ntfy", DEAD_CHANNEL, 0)
    assert not is_unresendable_obligation("discord", "HTTP 503: upstream said (deleted; cached 404 10003)", 2)


def test_undelivered_chats_count_failed_and_abandoned_rows_since(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-before", platform="slack")
    coord.mark_obligation_failed(obligation_id="o-before", error="old")
    clock[0] = NOW + 10
    for oid, platform, error in (("o-1", "discord", "a"), ("o-2", "discord", "b"), ("o-3", "telegram", "")):
        record(coord, oid, platform=platform)
        coord.mark_obligation_failed(obligation_id=oid, error=error)
    record(coord, "o-owed")
    # CONTRACT: rows created at or after ``since``; most rows first; the greatest error text, None when there is none.
    assert coord.list_undelivered_chats(since=NOW + 10) == (
        UndeliveredChat(platform="discord", chat_id="42", count=2, last_error="b"),
        UndeliveredChat(platform="telegram", chat_id="42", count=1, last_error=None))
    assert coord.list_undelivered_chats(since=NOW + 11) == ()


def test_prune_bounds_unresendable_rows_and_abandons_stale_failures(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-owed", owner=ME)
    coord.mark_obligation_failed(obligation_id="o-owed", error="send_path_degraded")
    for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS + 1):
        clock[0] = NOW + 1 + i
        record(coord, f"o-dead-{i}", owner=ME, platform="discord")
        coord.mark_obligation_failed(obligation_id=f"o-dead-{i}", error=DEAD_CHANNEL)
    record(coord, "o-next", owner=ME)
    # CONTRACT: only rows no resend will deliver are bounded (oldest first); a reply still owed is neither counted nor evicted.
    counts = {chat.platform: chat.count for chat in coord.list_undelivered_chats(since=NOW)}
    assert counts == {"discord": OBLIGATION_MAX_UNDELIVERED_ROWS, "telegram": 1}
    assert coord.list_undelivered_chats(since=NOW + 1)[0].count == OBLIGATION_MAX_UNDELIVERED_ROWS
    # CONTRACT: the prune abandons a failed row past the stale cutoff even while its owner lives.
    clock[0] = NOW + 24 * 60 * 60 + 1
    record(coord, "o-later", owner=ME)
    assert coord.list_runtime_retry_candidates("telegram", owner=ME) == ()


def test_crash_left_reply_is_unowned'''),
])

# ---- gateway
f = File("gateway/delivery_ledger.py", "../conf/gateway_delivery_ledger.py")
o, t, put = f.ours, f.theirs, f.put
put(1, '''# One agent-inbox item per local day once this many replies created that day ended failed/abandoned.
FAILED_DAY_ALERT_THRESHOLD = 20
FAILED_DAY_PRODUCER = "gateway-delivery-ledger"
_REPORTED_DAYS: set = set()
_INBOX_LIB_REL = os.path.join("scripts", "lib", "agent_inbox.py")''')
put(2, t(2) + "\n" + o(2).split("\n", 1)[1]
    .replace('''    with _DB_LOCK, _transaction() as conn:
        rows = conn.execute(
            """SELECT platform, chat_id, COUNT(*), MAX(last_error) FROM delivery_obligations
               WHERE state IN ('failed', 'abandoned') AND created_at >= ?
               GROUP BY platform, chat_id ORDER BY COUNT(*) DESC""", (day_start,)).fetchall()
    total = sum(r[2] for r in rows)
''', '''    with _DB_LOCK, _store() as store:
        rows = store.coordination.list_undelivered_chats(since=day_start)
    total = sum(row.count for row in rows)
''').replace('''f"- {p} {c}: {n} ({str(e or '')[:120]})" for p, c, n, e in rows[:5])''',
             '''f"- {row.platform} {row.chat_id}: {row.count} ({str(row.last_error or '')[:120]})" for row in rows[:5])'''))
put(3, "")
f.finish()
