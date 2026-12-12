"""One arm of the integrated unset-backend gate (kanban store slice 1, S1-F).

Runs a public-oracle scenario (``kanban_public_oracle.py``) through the real CLI, tool and
bridge entry points on an isolated board home -- on whatever runtime tree is first on
``PYTHONPATH`` (the frozen pre-slice tree, the derived pre-slice routing, or the checkout) --
and adds to every step what the oracle itself does not record:

* ``conns``  -- board connections the step opened and how each stood at the step's end:
               ``closed``, ``open`` (not closed explicitly) or ``open_txn`` (left inside a
               transaction). The arm holds each connection until the step ends (a
               ``sqlite3.Connection`` takes no weak reference, and a subclass would change
               what the runtime can set on it), so one dropped without ``close()`` reads ``open``;
* ``schema`` -- ``sqlite_master`` of every board DB after the step;
* ``store``  -- record-store methods the step reached (empty on a tree with no store).

and, once per arm, ``modules``: every module of the runtime packages loaded by the end of
the run, ``backend_setting_calls``: calls into ``hermes_cli.kanban_backend_setting`` (the
per-board setting must never be resolved on a verb path while it is unset), and
``module_files``: the file each seam module was loaded from (so a gate can prove a module
override really took effect).

The ``session`` surface (a profile session row in ``state.db``) is the one the worker-tool
scenario adds, implemented exactly as ``tests/tools/kanban_worker_store_parity.py`` does.

Run as ``python -m tests.hermes_cli.kanban_integrated_gate_arm --out F --scenario S`` with a
fresh empty ``HERMES_HOME``; ``KANBAN_ORACLE_MODULE_OVERRIDES`` loads changed module files.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Optional

# packages whose loaded modules are compared between arms (the runtime, not the stdlib/deps)
RUNTIME_PACKAGES = ("hermes_cli", "tools", "agent", "gateway", "hermes_state", "plugins")
# modules a gate arm may load from another file; the arm reports where each came from
SEAM_MODULES = ("hermes_cli.config_defaults", "hermes_cli.kanban_db", "hermes_cli.kanban", "tools.kanban_tools")
BACKEND_SETTING_MODULE = "hermes_cli.kanban_backend_setting"


def _conn_state(conn) -> str:
    try:
        return "open_txn" if conn.in_transaction else "open"
    except sqlite3.ProgrammingError:
        return "closed"


def _schema(path: Path) -> list[list]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [list(r) for r in con.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")]
    finally:
        con.close()


def run_arm(home: Path, scenario_path: Path) -> dict:
    from tests.hermes_cli import kanban_public_oracle as oracle

    opened: list = []
    store_calls: list[str] = []
    setting_calls: list[str] = []

    class _Runner(oracle.Runner):
        def run(self):
            from hermes_cli import kanban_db as kb
            from hermes_cli import kanban_db_connect as kbc

            real_open = kbc._sqlite_connect

            def counted_open(*a, **kw):
                conn = real_open(*a, **kw)
                opened.append(conn)
                return conn

            kbc._sqlite_connect = counted_open
            store = getattr(kb, "SqliteRecordStore", None)
            if store is not None:
                for name, meth in list(vars(store).items()):
                    if name.startswith("_") or not callable(meth):
                        continue

                    def wrapped(self_, *a, __name=name, __meth=meth, **kw):
                        store_calls.append(__name)
                        return __meth(self_, *a, **kw)

                    setattr(store, name, wrapped)
            return super().run()

        def run_step(self, step: dict) -> dict:
            opened.clear()
            store_calls.clear()
            if step["surface"] == "session":
                from hermes_state import SessionDB
                db = SessionDB(db_path=self.home / "state.db")
                try:
                    db.create_session(session_id=step["session_id"], source=step.get("source", "cli"))
                finally:
                    db.close()
                step = {**step, "surface": "write_file", "path": "{home}/parity-sessions/" + step["session_id"],
                        "content": step["session_id"] + "\n"}
            got = super().run_step(step)
            got["conns"] = sorted(_conn_state(c) for c in opened)
            opened.clear()
            got["store"] = sorted(set(store_calls))
            got["schema"] = {db.relative_to(self.home).as_posix(): _schema(db)
                             for db in oracle._board_dbs(self.home)}
            return got

    _watch_backend_setting(setting_calls)
    scenario = json.loads(scenario_path.read_text(encoding="utf-8-sig"))
    trace = _Runner(home, scenario).run()
    trace["modules"] = sorted(m for m in sys.modules
                              if m.split(".", 1)[0] in RUNTIME_PACKAGES)
    trace["backend_setting_calls"] = setting_calls
    trace["module_files"] = {m: getattr(sys.modules.get(m), "__file__", None) for m in SEAM_MODULES}
    return trace


def _watch_backend_setting(calls: list[str]) -> None:
    """Record every call into the backend-setting module if anything imports it."""
    import importlib.abc
    import importlib.machinery

    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name != BACKEND_SETTING_MODULE:
                return None
            spec = importlib.machinery.PathFinder.find_spec(name, path)
            if spec is None or spec.loader is None:
                return spec
            real_exec = spec.loader.exec_module

            def exec_module(module):
                real_exec(module)
                for attr, val in list(vars(module).items()):
                    if callable(val) and getattr(val, "__module__", None) == name:
                        def wrap(*a, __f=val, __n=attr, **kw):
                            calls.append(__n)
                            return __f(*a, **kw)
                        setattr(module, attr, wrap)

            spec.loader.exec_module = exec_module
            return spec

    sys.meta_path.insert(0, _Finder())


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--scenario", required=True)
    a = ap.parse_args(argv)
    from tests.hermes_cli import kanban_public_oracle as oracle

    home = Path(os.environ["HERMES_HOME"])
    if not home.is_dir() or any(home.iterdir()):
        ap.error(f"HERMES_HOME must be an existing EMPTY scratch directory: {home}")
    pinned = [k for k in oracle.KANBAN_PATH_PINS if k in os.environ]
    if pinned:
        ap.error(f"refusing an arm with kanban path pins in the environment: {', '.join(pinned)}")
    oracle._apply_module_overrides()
    trace = run_arm(home, Path(a.scenario))
    Path(a.out).write_text(json.dumps(trace, sort_keys=True, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
