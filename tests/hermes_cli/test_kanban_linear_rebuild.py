"""Linear backend: the board sync lock and the drained unenrol (t_d2b62ef7).

Synthetic boards in ``tmp_path`` only: no Linear, no network, no credentials, no live board. Boards are written by
the public kanban functions, enrollment by the real capture module. R4 (one exclusive lock) uses real processes;
R5 (drained unenrol) reuses the public lifecycle oracle differential against a never-enrolled board.
"""
from __future__ import annotations

from contextlib import suppress
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_rebuild as rb

REPO = Path(__file__).resolve().parents[2]
NS = "synthetic-linear"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl lock")


def raw(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(path), isolation_level=None, timeout=30)


def dump(path: Path) -> dict:
    """Every row of every table (sorted), plus the schema."""
    out = {}
    with raw(path) as conn:
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
            cur = conn.execute(f'SELECT * FROM "{name}"')
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur]
            if name == "task_events":   # CLOCK_BOOTTIME liveness evidence: the real clock, never pinned
                rows = [{**r, "boottime": r["boottime"] is not None, "line_id": r["line_id"] is not None} for r in rows]
            out[name] = sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
        out["<schema>"] = sorted(map(str, conn.execute("SELECT type, name, sql FROM sqlite_master")))
    return out


def confirm_all(conn, enrollment):
    """Play the sender: every captured revision is confirmed, so nothing is pending."""
    _rev, items = cap.read_batch(conn, namespace=NS, enrollment_id=enrollment.enrollment_id, limit=100000)
    cap.ack(conn, items, namespace=NS, enrollment_id=enrollment.enrollment_id)


def conflict(path: Path, card: str) -> None:
    """Record ``card`` in conflict the way kanban_linear_out does: a row in its own conflict table."""
    from hermes_cli import kanban_linear_out as lo
    with raw(path) as r:
        for sql in lo._SCHEMA:
            r.execute(sql)
        r.execute("INSERT OR IGNORE INTO kanban_linear_out_meta (singleton, enrollment_id) "
                  "SELECT 1, enrollment_id FROM kanban_capture_meta")
        r.execute("INSERT OR REPLACE INTO kanban_linear_out_conflict (kind, key, generation, reason) "
                  "VALUES ('card', ?, 1, 'synthetic')", (card,))


# --- R4: one exclusive board sync lock, real processes ------------------------------------------------------------

_HOLD = """
import sys, time
from pathlib import Path
sys.path.insert(0, {repo!r})
from hermes_cli import kanban_linear_rebuild as rb
mark, release = Path({mark!r}), Path({release!r})
with rb.board_sync_lock({board!r}):
    mark.write_text(repr(time.monotonic()))
    while not release.exists():
        time.sleep(0.02)
"""


def _spawn(code: str, **kw) -> subprocess.Popen:
    src = textwrap.dedent(code).format(repo=str(REPO), **kw)
    return subprocess.Popen([sys.executable, "-c", src], cwd=str(REPO), env=dict(os.environ, PYTHONPATH=str(REPO)),
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")


def _await(path: Path, proc: subprocess.Popen, timeout: float = 60.0) -> None:
    end = time.monotonic() + timeout
    while not path.exists():
        assert proc.poll() is None, proc.stderr.read()[-3000:]
        assert time.monotonic() < end, f"timed out waiting for {path.name}"
        time.sleep(0.02)


def test_r4_one_exclusive_lock_second_holder_waits(tmp_path):
    board, d = str(tmp_path / "board.db"), tmp_path
    first = _spawn(_HOLD, board=board, mark=str(d / "m1"), release=str(d / "r1"))
    _await(d / "m1", first)
    second = _spawn(_HOLD, board=board, mark=str(d / "m2"), release=str(d / "r2"))   # same role: still waits
    time.sleep(1.5)
    assert second.poll() is None and not (d / "m2").exists()
    released_at = time.monotonic()
    (d / "r1").write_text("go", encoding="utf-8")
    assert first.wait(60) == 0, first.stderr.read()[-3000:]
    _await(d / "m2", second)
    assert float((d / "m2").read_text(encoding="utf-8-sig")) >= released_at                  # granted only after the first let go
    (d / "r2").write_text("go", encoding="utf-8")
    assert second.wait(60) == 0, second.stderr.read()[-3000:]

    # a holder killed outright releases the lock (no stale lock file to clear)
    third = _spawn(_HOLD, board=board, mark=str(d / "m3"), release=str(d / "never"))
    _await(d / "m3", third)
    third.kill()
    third.wait(60)
    done = []

    def take():
        with rb.board_sync_lock(board):
            done.append(1)
    t = threading.Thread(target=take)
    t.start()
    t.join(30)
    assert done, "lock not granted after the holder died"


# --- R5: drained unenrol ------------------------------------------------------------------------------------------

_ENROL_KEY = "KANBAN_LINEAR_ARM_ENROL"


def _arm_main(argv: list[str]) -> int:
    """One R5 arm: (enrol then unenrol when the job asked for it,) then the public lifecycle oracle on the board.

    Run as a forked child of the #983 zygote (``kanban_worker_store_parity.serve``), which pays the interpreter
    start-up once for both arms; the child takes the arm's environment before this runs (t_c91d0450)."""
    from tests.hermes_cli import kanban_public_oracle as oracle

    out = Path(argv[argv.index("--out") + 1])
    enrol = os.environ.pop(_ENROL_KEY, "") == "1"          # never seen by the oracle run
    home = Path(os.environ["HERMES_HOME"])
    # the dispatcher's orphan sweep reads the HOST process table on every dispatch step (about 2 CPU-s an arm on a
    # ~5,800-process runner, py-spy, t_c91d0450); this board has no terminal card with a live process, so it finds
    # nothing in either arm
    kb.sweep_terminal_workspace_orphans = lambda conn, **kw: {}
    with kb.connect_closing(kb.kanban_db_path()) as conn:
        if enrol:
            rb.enrol(conn, NS)
            rb.unenrol(conn)
    parser = {}

    def cli(self, argv_):
        # ``oracle.Runner._cli`` with the parser built once per arm instead of once per CLI step (as the CLI and
        # worker parity twins do, #983/#1001); parsing and dispatch are unchanged
        import argparse
        import contextlib
        import io

        from hermes_cli import kanban as kc

        if "p" not in parser:
            wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
            parser["p"] = kc.build_parser(wrap.add_subparsers(dest="_top"))
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            try:
                rc = kc.kanban_command(parser["p"].parse_args(argv_))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 2
        return {"exit": rc, "stdout": o.getvalue(), "stderr": e.getvalue()}

    oracle.Runner._cli = cli
    trace = oracle.run_arm(home)
    for step in trace["steps"]:
        for db in step["state"].values():
            for name in [n for n in db if n.startswith("kanban_capture_unenrolled_")]:
                del db[name]
            # pinned exception: the init receipt stores SQLite's schema cookie, which counts every DDL ever run on
            # the file (enrol and unenrol are DDL), so its value differs; the receipt's signature is still compared
            for receipt in db.get("kanban_initialization", []):
                receipt["schema_version"] = "<schema cookie>"
            # pinned exception: this arm makes its board above, before the oracle pins the clock, so the two arms'
            # creation times can fall on either side of a second
            for identity in db.get("board_identity", []):
                identity["created_at"] = "<arm start>"
    out.write_text(json.dumps(trace, sort_keys=True, default=str), encoding="utf-8")
    return 0


def _env(home: Path) -> dict:
    # No PYTHONDONTWRITEBYTECODE (as in the parity twins, #983): bytecode is read from and written to the checkout's
    # __pycache__, as for the pytest process itself.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home.parent), "HERMES_HOME": str(home),
           "PYTHONPATH": str(REPO)}
    for key in ("TZ", "LANG", "LC_ALL", "TMPDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _arms(tmp_path: Path, arms: dict[str, bool]) -> dict[str, dict]:
    """``name -> enrol``: every arm in its own process and board home, forked together from one zygote."""
    spec = []
    for name, enrol in arms.items():
        home = tmp_path / name / ".hermes"
        home.mkdir(parents=True)
        env = dict(_env(home), **({_ENROL_KEY: "1"} if enrol else {}))
        spec.append({"name": name, "env": env, "out": str(tmp_path / f"{name}.json"), "scenario": None,
                     "log": str(tmp_path / f"{name}.log")})
    zygote = tmp_path / "zygote" / ".hermes"
    zygote.mkdir(parents=True)
    jobs, results = tmp_path / "jobs.json", tmp_path / "results.json"
    jobs.write_text(json.dumps(spec), encoding="utf-8")
    with subprocess.Popen(
        [sys.executable, "-m", "tests.hermes_cli.test_kanban_linear_rebuild", "--serve",
         str(jobs), str(results), str(len(spec))], cwd=str(REPO), env=_env(zygote),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", start_new_session=True,
    ) as proc:
        try:
            _, stderr = proc.communicate(timeout=900)
        except BaseException:
            # The watchdog raises BaseException. Stop the forked arms along with
            # their zygote, before Popen's context manager reaps the group leader.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    assert proc.returncode == 0, f"zygote failed rc={proc.returncode}:\n{stderr[-4000:]}"
    rcs = json.loads(results.read_text(encoding="utf-8"))
    traces = {}
    for job in spec:
        log = Path(job["log"]).read_text(encoding="utf-8", errors="replace")
        assert rcs.get(job["name"]) == 0, f"arm {job['name']} failed rc={rcs.get(job['name'])}:\n{log[-4000:]}"
        traces[job["name"]] = json.loads(Path(job["out"]).read_text(encoding="utf-8-sig"))
    return traces


def test_r5_unenrol_refuses_undrained_then_behaves_as_never_enrolled(tmp_path, all_assignees_spawnable):
    path = tmp_path / "board.db"
    conn = kb.connect(path)
    a, b = (kb.create_task(conn, title=t, assignee="lane-a") for t in ("a", "b"))
    enrollment = rb.enrol(conn, NS)
    confirm_all(conn, enrollment)
    kb.edit_task(conn, a, title="a pending")                              # pending, unsent
    polls = []
    with pytest.raises(rb.SyncError, match=a):
        rb.unenrol(conn, poll=lambda: polls.append(1))
    conflict(path, b)
    with pytest.raises(rb.SyncError, match=f"conflict:{b}"):
        rb.unenrol(conn, named=[a])                                       # a conflict must be named too
    # an unconfirmed row whose card and comment rows are gone still holds (no join through live rows)
    with raw(path) as r:
        r.execute("INSERT INTO kanban_capture_dirty (kind, key, generation) VALUES ('comment', '9999', 99)")
    with pytest.raises(rb.SyncError, match="comment:9999"):
        rb.unenrol(conn, named=[a, b])
    assert cap.enrollment(conn) is not None and polls == [1]

    # it takes the lock: it waits for a holder in flight
    send = _spawn(_HOLD, board=str(path), mark=str(tmp_path / "s"), release=str(tmp_path / "r"))
    _await(tmp_path / "s", send)
    before = dump(path)
    done = []
    worker = threading.Thread(target=lambda: done.append(rb.unenrol(
        kb.connect(path), named=[a, b, "comment:9999"], poll=lambda: polls.append(2))))
    worker.start()
    time.sleep(1.5)
    assert not done and polls == [1]
    (tmp_path / "r").write_text("go", encoding="utf-8")
    worker.join(60)
    assert send.wait(60) == 0
    archived = done[0]
    after = dump(path)
    assert polls == [1, 2] and cap.enrollment(conn) is None
    from hermes_cli.kanban_linear_out import OUT_TABLES
    # the OUT tables go with their enrollment, except the remote id map (t_87c7b92b: a card keeps its Linear issue)
    # and the text baseline (t_59f7239f Prism 8c70cabd6708: a re-enrol compares against the pair both sides held)
    # and (t_5b769463, W7) the stored form Linear returned for that baseline
    # and (t_d94d416c, E1) the remembered secret refusals
    kept = ("kanban_linear_out_sent", "kanban_linear_out_text", "kanban_linear_out_stored", "kanban_linear_out_secret")
    out = [t for t in OUT_TABLES if t in before and t not in kept]
    assert out and len(archived) == 3 + len(out)
    for table, new in zip(("kanban_capture_meta", "kanban_capture_dirty", "kanban_capture_retained", *out), archived):
        assert after[new] == before[table] and table not in after         # nothing deleted: archived as is
    for table in (t for t in kept if t in before):
        assert after[table] == before[table]                               # kept live, unchanged
    # kanban_initialization is the receipt of the last schema pass: it carries the schema version, and since
    # upstream's file-identity check a connect after DDL runs that pass again
    mine = ("<schema>", "kanban_capture", "kanban_linear_out", "kanban_initialization")
    assert {k: v for k, v in after.items() if not k.startswith(mine)} == \
        {k: v for k, v in before.items() if not k.startswith(mine)}
    conn.close()

    # differential: the public lifecycle oracle on an unenrolled board vs a never-enrolled board
    from tests.hermes_cli import kanban_public_oracle as oracle
    arms = _arms(tmp_path, {"never": False, "rolled": True})
    never, rolled = arms["never"], arms["rolled"]
    assert oracle.first_divergence(never, rolled) is None


def test_r5_unenrol_refuses_before_poll_on_an_invalid_board(tmp_path):
    """Prism 7a9bd316a5b9: enrollment and trigger checks run under the lock BEFORE the caller's poll."""
    path = tmp_path / "board.db"
    conn = kb.connect(path)
    a = kb.create_task(conn, title="a", assignee="lane-a")
    polls = []

    def poll():
        polls.append(1)
        kb.edit_task(conn, a, title="written by poll")

    with pytest.raises(rb.SyncError, match="not enrolled"):            # never enrolled
        rb.unenrol(conn, poll=poll)
    rb.enrol(conn, NS)
    with raw(path) as r:                                               # enrolled, one capture trigger gone
        r.execute(f'DROP TRIGGER "{next(iter(cap.CAPTURE_TRIGGERS))}"')
    with pytest.raises(rb.SyncError, match="triggers missing"):
        rb.unenrol(conn, poll=poll)
    assert polls == [] and kb.get_task(conn, a).title == "a"
    conn.close()


def test_r5_unenrol_reads_conflicts_after_its_poll(tmp_path):
    """Prism 7a9bd316a5b9 (r3): a conflict the final poll finds holds the unenrol unless named."""
    path = tmp_path / "board.db"
    conn = kb.connect(path)
    a = kb.create_task(conn, title="a", assignee="lane-a")
    confirm_all(conn, rb.enrol(conn, NS))
    with pytest.raises(rb.SyncError, match=f"conflict:{a}"):
        rb.unenrol(conn, poll=lambda: conflict(path, a))
    assert cap.enrollment(conn) is not None
    rb.unenrol(conn, named=[a], poll=lambda: conflict(path, a))
    assert cap.enrollment(conn) is None
    conn.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        from tests.tools import kanban_worker_store_parity as parity

        sys.exit(parity.serve(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), entry=_arm_main))
    sys.exit(_arm_main(sys.argv[1:]))
