"""Worker-tool parity harness for the record-store routing (kanban store slice 1, S1-C1).

``tools/kanban_tools.py`` reaches card records through ``kb.SqliteRecordStore(conn)``,
built on the connection ``_board`` already opened. This harness proves that routing
changes nothing a caller can see:

* ``unroute(source)`` derives the BASELINE module from the changed one by inverting
  exactly the routing (``store.<fn>(args)`` -> ``kb.<fn>(conn, args)``; the
  ``store = kb.SqliteRecordStore(conn)`` binding -> ``pass``, so line numbers hold).
  On the change that introduced the routing it reproduces the pre-change module; on
  any later edit it is still that edit without the store, so the comparison stays a
  routing check and never becomes a change detector for unrelated tool edits.
* an arm runs the worker scenario (``fixtures/kanban_worker_store_parity_scenario.json``)
  through the public oracle's runner (``tests/hermes_cli/kanban_public_oracle.py``):
  registered tools via ``registry.dispatch``, the two env bridges, CLI steps for set-up;
  per step it keeps the oracle's output, ordered writes, committed rows and home files,
  plus ``calls``: every card-record function the tools module reached, in order, as
  ``[route, function, normalised args]``. ``route`` is ``store`` when the call went
  through a ``SqliteRecordStore`` method called from the tools module and ``direct``
  when the tools module called the ``kanban_db`` function itself. ``lines`` is the set
  of tools-module lines those calls came from (coverage of the routed call sites).

Run as ``python -m tests.tools.kanban_worker_store_parity --out F [--scenario S]`` with
``KANBAN_ORACLE_MODULE_OVERRIDES`` to load a baseline or mutant ``tools.kanban_tools``.
"""

from __future__ import annotations

import argparse
import ast
import functools
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

SCENARIO_PATH = Path(__file__).parent / "fixtures" / "kanban_worker_store_parity_scenario.json"
TOOLS_MODULE = "tools.kanban_tools"
STORE_BINDING = "kb.SqliteRecordStore(conn)"


# ---------------------------------------------------------------------------
# baseline derivation
# ---------------------------------------------------------------------------

def record_methods() -> frozenset[str]:
    from hermes_cli import kanban_db as kb
    return frozenset(n for n in vars(kb.SqliteRecordStore)
                     if not n.startswith("_") and callable(getattr(kb.SqliteRecordStore, n))
                     and n != "LOCAL_POLICY")


def unroute(source: str) -> tuple[str, int]:
    """``(baseline source, number of routed calls inverted)``."""
    methods = record_methods()
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    offs = [0]
    for ln in lines:
        offs.append(offs[-1] + len(ln))

    def pos(lineno: int, col: int) -> int:
        line = lines[lineno - 1]
        return offs[lineno - 1] + len(line.encode("utf-8")[:col].decode("utf-8"))

    edits: list[tuple[int, int, str]] = []
    calls = 0
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "store"):
            assert ast.unparse(node.value) == STORE_BINDING, ast.unparse(node)
            edits.append((pos(node.lineno, node.col_offset), pos(node.end_lineno, node.end_col_offset), "pass"))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and isinstance(node.func.value, ast.Name) and node.func.value.id == "store"):
            assert node.func.attr in methods, f"store.{node.func.attr} is not a record method"
            name = node.func.value
            edits.append((pos(name.lineno, name.col_offset), pos(name.end_lineno, name.end_col_offset), "kb"))
            paren = pos(node.func.end_lineno, node.func.end_col_offset)
            assert source[paren] == "(", source[paren - 20:paren + 20]
            has_args = bool(node.args or node.keywords)
            edits.append((paren + 1, paren + 1, "conn, " if has_args else "conn"))
            calls += 1
    for start, end, text in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        source = source[:start] + text + source[end:]
    assert "SqliteRecordStore" not in source, "a store use the inversion does not know"
    return source, calls


# ---------------------------------------------------------------------------
# call recording
# ---------------------------------------------------------------------------

class CallLog:
    def __init__(self) -> None:
        self.calls: list[list] = []
        self.lines: set[int] = set()

    def take(self) -> list[list]:
        out, self.calls = self.calls, []
        return out


def _tools_frame(frame) -> Optional[tuple[str, Any]]:
    """``(route, tools frame)`` when ``frame`` (the caller of a record function) is the tools
    module, directly or through a ``SqliteRecordStore`` method the tools module called."""
    if frame is None:
        return None
    if frame.f_globals.get("__name__") == TOOLS_MODULE:
        return "direct", frame
    if frame.f_code.co_qualname.startswith("SqliteRecordStore."):
        up = frame.f_back
        if up is not None and up.f_globals.get("__name__") == TOOLS_MODULE:
            return "store", up
    return None


def install_call_log(log: CallLog) -> None:
    """Wrap every ``kanban_db`` record function (the store's method set) to log the calls the
    tools module makes. Behaviour is untouched: the wrapper forwards and returns as is."""
    from hermes_cli import kanban_db as kb

    for name in sorted(record_methods()):
        if name == "set_asap":  # forwards to kanban_priority, a CLI-only record write
            continue
        real = getattr(kb, name)

        def make(real=real, name=name):
            @functools.wraps(real)
            def wrapper(*args, **kwargs):
                hit = _tools_frame(sys._getframe(1))
                if hit is not None:
                    route, frame = hit
                    log.lines.add(frame.f_lineno)
                    log.calls.append([route, name, repr(args[1:]), repr(sorted(kwargs.items()))])
                return real(*args, **kwargs)
            return wrapper

        setattr(kb, name, make())


# ---------------------------------------------------------------------------
# arm
# ---------------------------------------------------------------------------

def run_arm(home: Path, scenario_path: Path) -> dict:
    from tests.hermes_cli import kanban_public_oracle as oracle

    log = CallLog()

    class _Runner(oracle.Runner):
        def run_step(self, step: dict) -> dict:
            log.take()
            if step["surface"] == "session":
                # a profile session row (``state.db``), stamped at the virtual time: what an
                # explicit ``session_id`` home on kanban_create must resolve against
                from hermes_state import SessionDB
                db = SessionDB(db_path=self.home / "state.db")
                try:
                    db.create_session(session_id=step["session_id"], source=step.get("source", "cli"))
                finally:
                    db.close()
                step = {**step, "surface": "write_file", "path": "{home}/parity-sessions/" + step["session_id"],
                        "content": step["session_id"] + "\n"}
            got = super().run_step(step)
            got["calls"] = [[route, name, self.norm.text(a), self.norm.text(k)]
                            for route, name, a, k in log.take()]
            return got

    install_call_log(log)
    scenario = json.loads(scenario_path.read_text(encoding="utf-8-sig"))
    trace = _Runner(home, scenario).run()
    trace["lines"] = sorted(log.lines)
    return trace


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--scenario", default=str(SCENARIO_PATH))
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
