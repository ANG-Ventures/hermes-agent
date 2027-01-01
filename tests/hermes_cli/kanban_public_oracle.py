"""Public-entry lifecycle oracle for the kanban verbs (store slice 1, S1-A).

Drives a scripted card lifecycle through the PUBLIC entry points only -- the
``hermes kanban`` argparse/handler path (``kanban_command``), the registered
``kanban_*`` tools (``tools.registry.registry.dispatch``) and the two worker env
bridges (auto-heartbeat, comment injection) -- on an isolated board home, and
records, per step:

* ``out``    -- exit code + stdout + stderr (CLI), the tool's returned JSON, or
               the bridge's return value and steered text;
* ``writes`` -- every write statement and transaction boundary any kanban board
               connection executed during the step, in execution order (SQLite
               trace callback; reads are not recorded);
* ``state``  -- every row of every table of every board DB after the step;
* ``files``  -- the board home's file tree (attachments, state flags) by digest.

Two traces are compared step by step; the first step where any component
differs is the report. Normalisation touches only fields that really vary run
to run (see ``VOLATILE_COLUMNS`` and ``_normalize_text``): random card ids are
renamed by first appearance, the isolated home path, this process's pid and the
host name are replaced, and the one wall-clock column SQLite stamps itself is
masked. Everything else, including every ``*_at`` column the runtime stamps from
``time.time()``, is compared exactly: the harness pins ``time.time`` to a
virtual clock the scenario advances explicitly (that is also how the timed wake
and the dead-worker reclaim are reached without sleeping).

Run as a script (``python -m tests.hermes_cli.kanban_public_oracle --out F``)
so each arm is its own process with its own board home. A later card compares
a frozen-baseline tree against a changed tree by running this module with a
different ``PYTHONPATH``, or with ``KANBAN_ORACLE_MODULE_OVERRIDES`` (a JSON map
``{"hermes_cli.kanban": "/path/to/kanban.py"}``) to load changed module files
in place of the checkout's.

The scenario (steps and their expected effects) is data, in
``tests/hermes_cli/fixtures/kanban_public_oracle_scenario.json``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

SCENARIO_PATH = Path(__file__).parent / "fixtures" / "kanban_public_oracle_scenario.json"
# path pins the runtime honours ahead of HERMES_HOME (kanban_db._KANBAN_PATH_PIN_ENV_VARS);
# a full arm refuses to start with any of them inherited. Per-step pins in the fixture stay.
KANBAN_PATH_PINS = ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB",
                    "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT")

# Columns whose value comes from a clock the harness cannot pin: SQLite's own
# strftime('%s','now') in the status-audit trigger. Masked to presence only.
# Columns stamped from a clock the harness must not pin: CLOCK_BOOTTIME liveness
# evidence on events, which the reaper compares against /proc process births, so it
# stays the real clock. Masked to presence only.
VOLATILE_COLUMNS = {
    ("task_events", "boottime"),
    ("task_events", "line_id"),   # random, one per event
    ("board_identity", "board_id"),   # random, one per board file
}

# Live host measurements the dispatcher prints in its load-gate line (CPU busy
# fraction, load average): they describe the machine, not the board.
HOST_MEASUREMENTS = (
    (re.compile(r"cpu_busy=[0-9.]+"), "cpu_busy=<host>"),
    (re.compile(r"\bload [0-9.]+ not read"), "load <host> not read"),
    (re.compile(r"\bbrd_[0-9a-f]{16}\b"), "brd_<random>"),
    (re.compile(r"\bln_[0-9a-f]{16}\b"), "ln_<random>"),
    (re.compile(r'"mono": \["[^"]*", \d+\]'), '"mono": <host>'),   # a journal line's boot id and monotonic clock
)

# Home directories outside the board's effects: logs, and the config loader's
# backups (file names stamped from the real wall clock by ``datetime``).
SKIPPED_HOME_DIRS = {"logs", "backups"}

# Tables of OTHER SQLite files in the home whose values are per-install identity
# (random instance id, real creation time, file generation): compared by key only.
KEY_ONLY_TABLES = {"state_meta"}

_ID_RE = re.compile(r"\bt_[0-9a-f]{8}\b")
# Nested-transaction savepoints are named with a random token (renamed by first appearance).
_SAVEPOINT_RE = re.compile(r"\bhermes_nested_[0-9a-f]{8,}\b")
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN", "COMMIT", "ROLLBACK",
                   "SAVEPOINT", "RELEASE", "END")


# ---------------------------------------------------------------------------
# module overrides (frozen-baseline vs changed tree, and the mutant check)
# ---------------------------------------------------------------------------

def _apply_module_overrides() -> None:
    raw = os.environ.get("KANBAN_ORACLE_MODULE_OVERRIDES")
    if not raw:
        return
    import importlib
    import importlib.util

    for name, path in json.loads(raw).items():
        parent, _, leaf = name.rpartition(".")
        if parent:
            importlib.import_module(parent)
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        if parent:
            setattr(sys.modules[parent], leaf, mod)
        spec.loader.exec_module(mod)


# ---------------------------------------------------------------------------
# virtual clock
# ---------------------------------------------------------------------------

class VirtualClock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def time(self) -> float:
        return self.now

    def time_ns(self) -> int:
        return int(self.now * 1_000_000_000)


# ---------------------------------------------------------------------------
# write trace
# ---------------------------------------------------------------------------

_SQL_DATE_FUNCS = ("strftime", "datetime", "date", "time", "julianday", "unixepoch")


def _pin_sql_clock(conn: sqlite3.Connection, clock: VirtualClock) -> None:
    """Make SQLite's own ``'now'`` (used by schema triggers) read the virtual clock.

    Each date function is overridden on this connection by one that rewrites a ``'now'``
    time value to ``<virtual epoch>, 'unixepoch'`` and evaluates the real built-in on a
    private in-memory connection, so every other argument keeps SQLite's own semantics."""
    ref = sqlite3.connect(":memory:", check_same_thread=False)

    def make(name: str):
        def fn(*args):
            args = list(args)
            if args and isinstance(args[0], str) and name == "strftime":
                head, rest = args[:1], args[1:]
            else:
                head, rest = [], args
            if not rest:  # date('') forms with no time value mean 'now'
                rest = ["now"]
            if isinstance(rest[0], str) and rest[0].strip().lower() == "now":
                rest = [clock.now, "unixepoch", *rest[1:]]
            call = head + rest
            sql = f"SELECT {name}({', '.join('?' * len(call))})"
            return ref.execute(sql, call).fetchone()[0]
        return fn

    for name in _SQL_DATE_FUNCS:
        conn.create_function(name, -1, make(name))


class WriteTrace:
    """Records write statements on every kanban board connection opened."""

    def __init__(self, clock: Optional[VirtualClock] = None) -> None:
        self.statements: list[str] = []
        self.clock = clock

    def install(self) -> None:
        from hermes_cli import kanban_db_connect as kbc

        real = kbc._sqlite_connect
        trace = self

        def traced(path, *a, **kw):
            conn = real(path, *a, **kw)
            if trace.clock is not None:
                _pin_sql_clock(conn, trace.clock)

            def _cb(sql: str) -> None:
                head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
                if head in _WRITE_PREFIXES or sql.lstrip().startswith("-- TRIGGER"):
                    trace.statements.append(sql.strip())

            conn.set_trace_callback(_cb)
            return conn

        kbc._sqlite_connect = traced

    def take(self) -> list[str]:
        out, self.statements = self.statements, []
        return out


# ---------------------------------------------------------------------------
# normalisation
# ---------------------------------------------------------------------------

class Normalizer:
    def __init__(self, home: Path) -> None:
        self.home = str(home)
        user_home = os.environ.get("HOME", "")
        self.user_home = user_home if user_home and user_home not in ("/", self.home) else ""
        self.ids: dict[str, str] = {}
        self.savepoints: dict[str, str] = {}
        self.pid = str(os.getpid())
        self.host = socket.gethostname() or "unknown"
        # pid -> placeholder: this process, plus each ``cli_child`` step's child process
        self.pids: dict[str, str] = {self.pid: "<PID>"}
        try:
            self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8-sig").strip()
        except OSError:
            self.boot_id = ""

    def text(self, s: str) -> str:
        if not isinstance(s, str):
            return s
        s = s.replace(self.home, "<HOME>")
        if self.user_home:
            s = s.replace(self.user_home, "<USER_HOME>")
        s = _ID_RE.sub(self._rename, s)
        s = _SAVEPOINT_RE.sub(self._rename_savepoint, s)
        # A writer's pid appears only as the claimer id ``host:pid``, the status-audit
        # trigger's ``kanban_db:pid`` stamp and a JSON ``"...pid": N`` field (an event
        # payload inside a traced statement); nothing else that looks like the pid is touched.
        for pid, placeholder in self.pids.items():
            s = s.replace(f"{self.host}:{pid}", f"<HOST>:{placeholder}")
            s = s.replace(f"kanban_db:{pid}", f"kanban_db:{placeholder}")
            s = re.sub(rf'("[a-z_]*pid[a-z_]*": ){pid}(?![0-9])', rf'\1"{placeholder}"', s)
        if self.boot_id:
            # the CLOCK_BOOTTIME literal written next to the boot id (see VOLATILE_COLUMNS)
            s = re.sub(rf"-?[0-9]+(?:\.[0-9]+)?(, '){re.escape(self.boot_id)}'", r"<boottime>\1<BOOT_ID>'", s)
            s = s.replace(self.boot_id, "<BOOT_ID>")
        for pattern, placeholder in HOST_MEASUREMENTS:
            s = pattern.sub(placeholder, s)
        return s

    def _rename_savepoint(self, m: re.Match) -> str:
        name = m.group(0)
        if name not in self.savepoints:
            self.savepoints[name] = f"hermes_nested_S{len(self.savepoints) + 1}"
        return self.savepoints[name]

    def _rename(self, m: re.Match) -> str:
        tid = m.group(0)
        if tid not in self.ids:
            self.ids[tid] = f"T{len(self.ids) + 1}"
        return self.ids[tid]

    def value(self, v: Any) -> Any:
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, bytes):
            return "bytes:" + hashlib.sha256(v).hexdigest()
        if isinstance(v, dict):
            return {self.text(k): (self.pids[str(x)] if self._is_own_pid(k, x) else self.value(x))
                    for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [self.value(x) for x in v]
        return v

    def _is_own_pid(self, key: Any, v: Any) -> bool:
        if not isinstance(key, str) or "pid" not in key or isinstance(v, bool):
            return False
        return str(v) in self.pids

    def real_id(self, symbol: str) -> Optional[str]:
        for real, sym in self.ids.items():
            if sym == symbol:
                return real
        return None


# ---------------------------------------------------------------------------
# state capture
# ---------------------------------------------------------------------------

def _board_dbs(home: Path) -> list[Path]:
    return sorted(p for p in home.rglob("kanban.db") if p.is_file())


def _dump_db(path: Path) -> dict[str, list[dict]]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out: dict[str, list[dict]] = {}
        for t in tables:
            try:
                rows = conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall()
            except sqlite3.OperationalError:  # WITHOUT ROWID
                rows = conn.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall()
            dumped = []
            for r in rows:
                d = dict(r)
                for col in list(d):
                    if (t, col) in VOLATILE_COLUMNS:
                        d[col] = "<volatile>" if d[col] is not None else None
                dumped.append(d)
            out[t] = dumped
        return out
    finally:
        conn.close()


def _files(home: Path, norm: "Normalizer") -> dict[str, str]:
    """``relative path -> sha256`` of the board home's files; text is normalised first."""
    out = {}
    for p in sorted(home.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(home).as_posix()
        name = p.name
        if name.startswith("kanban.db") or name.endswith((".lock", ".log")):
            continue  # board DBs are compared as rows (``state``); locks and logs are not effects
        if rel.split("/", 1)[0] in SKIPPED_HOME_DIRS:
            continue
        if name.endswith(("-wal", "-shm", "-journal")):
            continue
        data = p.read_bytes()
        if data.startswith(b"SQLite format 3\x00"):
            # another SQLite file (the session store): its rows, not its page bytes
            rows = _dump_db(p)
            for t in KEY_ONLY_TABLES & set(rows):
                rows[t] = sorted(str(next(iter(r.values()), "")) for r in rows[t])
            data = json.dumps(norm.value(rows), sort_keys=True, default=str).encode()
        try:
            data = norm.text(data.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            pass
        out[norm.text(rel)] = hashlib.sha256(data).hexdigest()
    return out


# ---------------------------------------------------------------------------
# step execution
# ---------------------------------------------------------------------------

class _FakeAgent:
    def __init__(self) -> None:
        self.steered: list[str] = []

    def steer(self, text: str) -> bool:
        self.steered.append(text)
        return True


def _enter_execution() -> None:
    """A step's ``env`` says which process it runs in, and a real one enters that at boot. The frozen pre-slice tree has
    no execution value: its readers ask the environment."""
    if importlib.util.find_spec("agent.execution") is not None:
        importlib.import_module("agent.execution").enter_process_from_env()


class Runner:
    def __init__(self, home: Path, scenario: dict) -> None:
        self.home = home
        self.scenario = scenario
        self.norm = Normalizer(home)
        self.clock = VirtualClock(scenario["clock_start"])
        self.vars: dict[str, str] = {}
        self.trace = WriteTrace(self.clock)
        self.agent = _FakeAgent()

    # -- substitution ------------------------------------------------------
    def _sub(self, s: str) -> str:
        def repl(m: re.Match) -> str:
            key = m.group(1)
            if key.startswith("run:"):
                return str(self._current_run_id(self.vars[key[4:]]))
            if key == "home":
                return str(self.home)
            if key.startswith("now+"):
                return str(int(self.clock.now) + int(key[4:]))
            return self.vars[key]
        return re.sub(r"\{([a-zA-Z0-9_:+]+)\}", repl, s)

    def _sub_any(self, v: Any) -> Any:
        if isinstance(v, str):
            return self._sub(v)
        if isinstance(v, list):
            return [self._sub_any(x) for x in v]
        if isinstance(v, dict):
            return {k: self._sub_any(x) for k, x in v.items()}
        return v

    def _current_run_id(self, tid: str) -> int:
        from hermes_cli import kanban_db as kb
        with kb.connect_closing() as conn:
            row = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    # -- surfaces ----------------------------------------------------------
    def _cli(self, argv: list[str]) -> dict:
        from hermes_cli import kanban as kc

        wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
        parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                args = parser.parse_args(argv)
                rc = kc.kanban_command(args)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 2
        return {"exit": rc, "stdout": out.getvalue(), "stderr": err.getvalue()}

    def _cli_child(self, argv: list[str]) -> dict:
        """The CLI entry in a child process at the same virtual time; the child exits after.

        A claim made here has a claimer that is dead afterwards: the public way to reach
        the dead-worker reclaim paths without killing anything."""
        import subprocess

        proc = subprocess.run(
            [sys.executable, "-m", "tests.hermes_cli.kanban_public_oracle",
             "--cli-child", json.dumps(argv), "--clock", repr(self.clock.now)],
            # same cwd and env as this process, so the child resolves imports exactly as the arm did
            capture_output=True, text=True, encoding="utf-8", env=dict(os.environ), timeout=300,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"cli child failed rc={proc.returncode}: {proc.stderr[-2000:]}")
        got = json.loads(proc.stdout.strip().splitlines()[-1])
        self.norm.pids[str(got["pid"])] = "<CHILD_PID>"
        self.trace.statements.extend(got.pop("writes"))
        got.pop("pid")
        return got

    def _tool(self, name: str, args: dict) -> dict:
        from tools.registry import registry
        import tools.kanban_tools  # noqa: F401  (registers the tools)

        raw = registry.dispatch(name, args)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            parsed = raw
        return {"result": parsed}

    def _bridge(self, name: str) -> dict:
        from tools import kanban_tools as kt

        if name == "heartbeat":
            kt._auto_heartbeat_last_attempt = float("-inf")
            return {"returned": kt.heartbeat_current_worker_from_env()}
        if name == "inject_comments":
            kt._comment_poll_last_attempt = float("-inf")
            before = len(self.agent.steered)
            got = kt.inject_new_comments_from_env(self.agent)
            return {"returned": got, "steered": self.agent.steered[before:]}
        raise ValueError(f"unknown bridge {name!r}")

    def run_step(self, step: dict) -> dict:
        if "advance" in step:
            self.clock.now += float(step["advance"])
        env = {k: self._sub(v) for k, v in step.get("env", {}).items()}
        # Worker steps run in this arm's process, possibly forked after preload.
        if env.get("HERMES_KANBAN_TASK"):
            env.setdefault("HERMES_KANBAN_OWNER_PID", str(os.getpid()))
        saved = {k: os.environ.get(k) for k in env}
        for k, v in env.items():
            if v == "":
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _enter_execution()
        try:
            self.trace.take()
            surface = step["surface"]
            if surface == "cli":
                out = self._cli([self._sub(a) for a in step["argv"]])
            elif surface == "cli_child":
                out = self._cli_child([self._sub(a) for a in step["argv"]])
            elif surface == "tool":
                out = self._tool(step["tool"], self._sub_any(step.get("args", {})))
            elif surface == "bridge":
                out = self._bridge(step["bridge"])
            elif surface == "write_file":
                p = Path(self._sub(step["path"]))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(step["content"].encode())
                out = {"wrote": p.name}
            else:
                raise ValueError(f"unknown surface {surface!r}")
            writes = self.trace.take()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # capture: bind symbolic names to the real ids the step produced
        for var, how in step.get("capture", {}).items():
            text = json.dumps(out, sort_keys=True)
            if how == "first_new_id":
                known = set(self.vars.values())
                found = [t for t in _ID_RE.findall(text) if t not in known]
                if not found:
                    raise RuntimeError(f"step {step['id']}: no new card id to bind {var!r}: {text[:1500]}")
                self.vars[var] = found[0]
        state = {}
        for db in _board_dbs(self.home):
            state[db.relative_to(self.home).as_posix()] = _dump_db(db)
        raw = {"out": out, "writes": writes, "state": state, "files": _files(self.home, self.norm)}
        return {
            "id": step["id"],
            "out": self.norm.value(raw["out"]),
            "writes": [self.norm.text(w) for w in raw["writes"]],
            "state": self.norm.value(raw["state"]),
            "files": self.norm.value(raw["files"]),
        }

    def run(self) -> dict:
        import time as _time

        _time.time = self.clock.time
        _time.time_ns = self.clock.time_ns
        self.trace.install()
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_dispatch as kbd
        # The host's live memory is no input of the board: two arms read it at different moments. tests/conftest.py
        # pins the same seam, but an arm is its own process.
        kbd._system_memory_sample = dict
        # every board path must resolve inside the scratch home before anything is created there
        home = self.home.resolve()
        for what, path in (("kanban home", kb.kanban_home()), ("boards root", kb.boards_root()),
                           ("board db", kb.kanban_db_path()), ("workspaces root", kb.workspaces_root()),
                           ("attachments root", kb.attachments_root())):
            if not Path(path).resolve().is_relative_to(home):
                raise RuntimeError(f"{what} {path} resolves outside the scratch home {home}")
        kb.init_db()
        steps = [self.run_step(s) for s in self.scenario["steps"]]
        return {"steps": steps, "vars": {k: self.norm.text(v) for k, v in self.vars.items()}}


# ---------------------------------------------------------------------------
# comparison + expectation checks (used by the test)
# ---------------------------------------------------------------------------

COMPONENTS = ("out", "writes", "state", "files")


def first_divergence(a: dict, b: dict) -> Optional[tuple[str, str, str]]:
    """``(step_id, component, detail)`` of the first difference, or None."""
    for sa, sb in zip(a["steps"], b["steps"]):
        assert sa["id"] == sb["id"], (sa["id"], sb["id"])
        for comp in COMPONENTS:
            if sa[comp] != sb[comp]:
                return sa["id"], comp, _diff_detail(sa[comp], sb[comp])
    if len(a["steps"]) != len(b["steps"]):
        return "<end>", "length", f"{len(a['steps'])} vs {len(b['steps'])} steps"
    return None


def _diff_detail(x: Any, y: Any, path: str = "") -> str:
    if isinstance(x, dict) and isinstance(y, dict):
        for k in sorted(set(x) | set(y), key=str):
            if x.get(k) != y.get(k):
                return _diff_detail(x.get(k), y.get(k), f"{path}/{k}")
    if isinstance(x, list) and isinstance(y, list):
        for i, (p, q) in enumerate(zip(x, y)):
            if p != q:
                return _diff_detail(p, q, f"{path}[{i}]")
        if len(x) != len(y):
            return f"{path}: length {len(x)} vs {len(y)}"
    if isinstance(x, str) and isinstance(y, str):
        i = next((k for k, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
        lo = max(0, i - 120)
        return f"{path} @char {i}: {x[lo:i + 120]!r} != {y[lo:i + 120]!r}"
    return f"{path}: {str(x)[:300]!r} != {str(y)[:300]!r}"


def _main_db(step: dict) -> dict:
    # the default board's DB is the shortest path ending in kanban.db
    names = sorted(step["state"], key=len)
    return step["state"][names[0]] if names else {}


def check_expectations(trace: dict, scenario: dict) -> list[str]:
    """Each step's declared effects, checked one by one. Returns failures."""
    failures: list[str] = []
    prev: Optional[dict] = None
    syms = trace["vars"]
    for spec, got in zip(scenario["steps"], trace["steps"]):
        exp = spec.get("expect", {})
        sid = spec["id"]
        out = got["out"]
        db = _main_db(got)
        pdb = _main_db(prev) if prev else {}

        def fail(msg: str) -> None:
            failures.append(f"{sid}: {msg}")

        if "exit" in exp and out.get("exit") != exp["exit"]:
            fail(f"exit {out.get('exit')!r} != {exp['exit']!r}; stderr={out.get('stderr', '')[:300]!r}")
        text = json.dumps(out, sort_keys=True)
        for needle in exp.get("out_contains", []):
            if needle not in text:
                fail(f"output lacks {needle!r}: {text[:400]!r}")
        for needle in exp.get("out_lacks", []):
            if needle in text:
                fail(f"output has {needle!r}")
        if "tool_ok" in exp:
            res = out.get("result")
            ok = isinstance(res, dict) and not res.get("error") and res.get("ok", True) is not False
            if ok != exp["tool_ok"]:
                fail(f"tool ok={ok} expected {exp['tool_ok']}: {str(res)[:300]}")
        if "returned" in exp and out.get("returned") != exp["returned"]:
            fail(f"returned {out.get('returned')!r} != {exp['returned']!r}")
        tasks = {t["id"]: t for t in db.get("tasks", [])}
        for var, status in exp.get("status", {}).items():
            sym = syms.get(var, var)
            t = tasks.get(sym)
            if t is None:
                fail(f"card {var} ({sym}) absent")
            elif t["status"] != status:
                fail(f"card {var} status {t['status']!r} != {status!r}")
        for var in exp.get("absent", []):
            if syms.get(var, var) in tasks:
                fail(f"card {var} still present")
        prev_events = {e["id"] for e in pdb.get("task_events", [])}
        new_events = [e for e in db.get("task_events", []) if e["id"] not in prev_events]
        for want in exp.get("new_events", []):
            card = syms.get(want["card"], want["card"])
            if not any(e["task_id"] == card and e["kind"] == want["kind"] for e in new_events):
                fail(f"no new {want['kind']!r} event on {want['card']}; "
                     f"new: {[(e['task_id'], e['kind']) for e in new_events]}")
        for table, delta in exp.get("row_delta", {}).items():
            n_prev, n_now = len(pdb.get(table, [])), len(db.get(table, []))
            if n_now - n_prev != delta:
                fail(f"{table} rows {n_prev}->{n_now}, expected delta {delta}")
        if exp.get("no_writes") and any(not w.split(None, 1)[0].upper() in ("BEGIN", "COMMIT", "ROLLBACK", "END")
                                       for w in got["writes"]):
            fail(f"refusal wrote: {got['writes'][:5]}")
        if exp.get("rolled_back"):
            if not any(w.upper().startswith("ROLLBACK") for w in got["writes"]):
                fail("no ROLLBACK in the step's write trace")
        for rel, present in exp.get("files", {}).items():
            has = any(k.endswith(rel) for k in got["files"])
            if has != present:
                fail(f"file *{rel} present={has}, expected {present}")
        for db_name, n in exp.get("board_tasks", {}).items():
            got_n = len(got["state"].get(db_name, {}).get("tasks", []))
            if got_n != n:
                fail(f"{db_name} has {got_n} tasks, expected {n}")
        for var, field_exp in exp.get("fields", {}).items():
            t = tasks.get(syms.get(var, var))
            for col, val in field_exp.items():
                if t is None or t.get(col) != val:
                    fail(f"card {var}.{col} = {None if t is None else t.get(col)!r}, expected {val!r}")
        prev = got
    return failures


def run_arm(home: Path, scenario_path: Path = SCENARIO_PATH) -> dict:
    scenario = json.loads(scenario_path.read_text(encoding="utf-8-sig"))
    return Runner(home, scenario).run()


def _cli_child_main(home: Path, argv: list[str], clock: float) -> int:
    import time as _time

    vc = VirtualClock(clock)
    _time.time = vc.time
    _time.time_ns = vc.time_ns
    runner = Runner(home, {"clock_start": clock, "steps": []})
    runner.trace.install()
    out = runner._cli(argv)
    out["writes"] = runner.trace.take()
    out["pid"] = os.getpid()
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out")
    ap.add_argument("--scenario", default=str(SCENARIO_PATH))
    ap.add_argument("--cli-child", help=argparse.SUPPRESS)
    ap.add_argument("--clock", type=float, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    home = Path(os.environ["HERMES_HOME"])
    if a.cli_child is None:
        if not a.out:
            ap.error("--out is required")
        if not home.is_dir() or any(home.iterdir()):
            # a full arm writes config.yaml and mutates boards: only ever into a fresh scratch home
            # (checked before anything is imported; a ``--cli-child`` shares its parent's home)
            ap.error(f"HERMES_HOME must be an existing EMPTY scratch directory: {home}")
        pinned = [k for k in KANBAN_PATH_PINS if k in os.environ]
        if pinned:
            # the runtime resolves these ahead of HERMES_HOME: a full arm would write a real board
            ap.error(f"refusing a full arm with kanban path pins in the environment: {', '.join(pinned)}")
    _apply_module_overrides()
    if a.cli_child is not None:
        return _cli_child_main(home, json.loads(a.cli_child), a.clock)
    trace = run_arm(home, Path(a.scenario))
    Path(a.out).write_text(json.dumps(trace, sort_keys=True, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
