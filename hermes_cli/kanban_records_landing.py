"""``hermes kanban records landing-rehearse --db <copy>``: what ``records.landing: 'on'`` would do to a board, before it is on.

A dispatcher dry run skips the sweeps that release ``after-merge`` edges, and a real tick on a copy of the board also
runs the sweeps that reap workers, which are real processes. This runs the landing path of a tick and nothing else,
in the tick's order: :func:`kanban_after_merge.release_merged_edges`, :func:`kanban_pr_gate.reevaluate_pr_gates`,
:func:`kanban_db.recompute_ready`. Once with the switch ``off`` and once with ``on``, each on its own copy of the copy,
then ``landing-undo`` on the second one.

Each step is a child process (``python -m hermes_cli.kanban_records_landing``) in a throwaway home, under
``HERMES_KANBAN_SANDBOX``: the switch is read from a home's ``config.yaml``, and this process may be a gateway whose own
home and caches must not move. ``--db`` itself is only read.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_cli import kanban_after_merge as am, kanban_db as kb, kanban_pr_gate as gate, kanban_records as rec
from hermes_cli._startup_fast import project_root_str
from hermes_cli.kanban_db_board_registry import board_db_layout, raw_db_pin
from hermes_cli.kanban_pr_gate import repo_exists as ask_repo_exists
from hermes_cli.kanban_release_readers import release_tick, releases_unreadable
from hermes_cli.sqlite_safe_read import connect_tracked

Edge = tuple[str, str]   # parent, child

# A tick reads a few PRs and leaves the rest to the next one. One rehearsal answers for every edge.
_ALL = 1_000_000
_STEP_TIMEOUT_S = 1800   # a PR read takes 5 s at most, one after the other
_STATES = ("OPEN", "CLOSED", "MERGED")

# The differences the design names: in each the switch makes the child wait longer, never shorter.
MORE_PRS = "card_prs names a PR of the parent that its runs do not: with 'on' the child waits for that one too"
LOST_EDGE = "creation hold: with 'on' only a released edge that still exists lifts it, not an old release event"


# --- PR states ------------------------------------------------------------------------------------

class PrStates:
    """One answer per PR for both modes: from ``path`` (the ``--pr-states`` form), else from GitHub, and then kept there.
    ``offline``: a PR the file does not have is unreadable, and a closed one without ``thread`` names no successor.
    ``known`` also has, under ``owner/repo``, whether that is a repository: prose such as ``before/after`` is not."""

    def __init__(self, path: Path, *, offline: bool):
        self.path, self.offline = path, offline
        self.known = parse_states(path.read_text(encoding="utf-8-sig"))

    def pr(self, repo: str, number: int) -> Optional[dict]:
        key = f"{repo}#{number}".lower()
        if key not in self.known:   # kept as unreadable too: the run must say what it did not know
            self.known[key] = None if self.offline else gate.query_pr(repo, number)
            self._keep()
        return self.known[key]

    def repo_exists(self, slug: str) -> bool:
        """What a bare ``#N`` may mean. ``offline``: a repo unless the file says ``false``. A PR of it that the file does
        not have is then told as not read; the gate would drop a number without a repo, and nobody would hear of it."""
        key = slug.lower()
        if key not in self.known:
            if self.offline:
                return True
            self.known[key] = ask_repo_exists(slug)
            self._keep()
        return self.known[key]

    def _keep(self) -> None:
        self.path.write_text(json.dumps(self.known, indent=1, sort_keys=True), encoding="utf-8")

    def thread(self, repo: str, number: int) -> Optional[dict]:
        from hermes_cli.kanban_superseded_open import pr_thread

        entry = self.pr(repo, number)
        if entry is None:
            return None
        if "thread" not in entry:
            entry["thread"] = {"body": "", "comments": []} if self.offline else pr_thread(repo, number)
            self._keep()
        return entry["thread"]


def parse_states(text: str) -> dict[str, Any]:
    """``{"owner/repo#N": "MERGED" | {"state": ...} | null, "owner/repo": true | false}``; null is a PR that could not
    be read."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("the PR states are not a JSON object of \"owner/repo#N\": state")
    out: dict[str, Any] = {}
    for key, value in data.items():
        if "#" not in key:
            if not isinstance(value, bool):
                raise ValueError(f"PR state of {key}: that names no PR; for a repository say true or false, not {value!r}")
            out[key.lower()] = value
            continue
        entry = {"state": value} if isinstance(value, str) else value
        if entry is not None and (not isinstance(entry, dict) or entry.get("state") not in _STATES):
            raise ValueError(f"PR state of {key}: {value!r} is none of {', '.join(_STATES)} or null")
        out[key.lower()] = entry
    return out


def not_read(states: dict[str, Any]) -> list[str]:
    """What the sweeps asked for and did not get: a PR, or the comments of a closed one, which may name its successor."""
    return [key if entry is None else f"{key} (its comments)" for key, entry in states.items()
            if entry is None or (isinstance(entry, dict) and entry["state"] == "CLOSED" and entry.get("thread", "") is None)]


# --- one step, in the child process ----------------------------------------------------------------

def _sweep(conn: sqlite3.Connection, states: PrStates, now: float, failure_limit: int) -> dict[str, Any]:
    with release_tick():
        kb._landing_on(conn, refresh=True)
        parents = [row[0] for row in conn.execute(
            "SELECT DISTINCT parent_id FROM task_links WHERE kind=?", (kb.LINK_KIND_AFTER_MERGE,))]
        refs = {pid: None if (found := am._fleet_refs(conn, pid)) is None else [str(r) for r in found]
                for pid in parents}
        am.release_merged_edges(conn, query_fn=states.pr, thread_fn=states.thread, max_lookups=_ALL, now=now)
        gates = gate.reevaluate_pr_gates(conn, query_fn=states.pr, max_lookups=_ALL, now=now)
        promoted = kb.recompute_ready(conn, failure_limit=failure_limit, repair_waits=True)
        return {"refs": refs, "promoted": promoted, "unreadable": releases_unreadable(conn),
                "gates": {g.task_id: g.action for g in gates}}


def _step(spec: dict) -> dict[str, Any]:
    if spec["step"] == "undo":
        return {"said": rec._undo_board(kb.kanban_db_path(), apply=True)}
    with kb.connect_closing() as conn:   # the first open migrates: done on the common copy, it is no mode's doing
        if spec["step"] == "open":
            return {}
        states = PrStates(Path(spec["states"]), offline=spec["offline"])
        gate.repo_exists = states.repo_exists   # ty: ignore[invalid-assignment]  -- this process is the one sweep, nothing else
        return _sweep(conn, states, spec["now"], spec["failure_limit"])


def main(argv: list[str]) -> int:
    spec = json.loads(Path(argv[0]).read_text(encoding="utf-8-sig"))
    Path(argv[1]).write_text(json.dumps(_step(spec)), encoding="utf-8")
    return 0


# --- the rehearsal --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Board:
    """What the two modes are compared on."""
    edges: dict[Edge, str]
    releases: dict[Edge, str]
    status: dict[str, str]
    released_before: frozenset[str] = frozenset()   # cards with an ``after_merge_released`` event
    closed: frozenset[tuple[str, str, str]] = frozenset()   # child, parent, PR: sent to triage because it closed unmerged

    def gates(self, edge: Edge) -> bool:
        return self.edges.get(edge) == kb.LINK_KIND_AFTER_MERGE and edge not in self.releases


def read_board(path: Path) -> Board:
    with contextlib.closing(kb.connect_readonly(path)) as conn:
        return Board(
            {(p, c): kind for p, c, kind in conn.execute("SELECT parent_id, child_id, kind FROM task_links")},
            {(p, c): why for p, c, why in conn.execute(
                "SELECT parent_id, child_id, released_why FROM task_link_releases WHERE substr(released_why,1,7) != 'shadow:'")},
            dict(tuple(row) for row in conn.execute("SELECT id, status FROM tasks")),
            frozenset(row[0] for row in conn.execute(
                "SELECT DISTINCT task_id FROM task_events WHERE kind='after_merge_released'")),
            frozenset((row[0], told["parent"], pr.lower()) for row in conn.execute(
                "SELECT task_id, payload FROM task_events WHERE kind='after_merge_prerequisite_closed'")
                for told in (json.loads(row[1]),) for pr in told["prs"]))


@dataclass
class Difference:
    named: dict[str, str] = field(default_factory=dict)      # card -> which difference of the design it is
    unnamed: dict[str, str] = field(default_factory=dict)    # card -> what differs
    held: set[Edge] = field(default_factory=set)             # the edges of a named card that only ``on`` still waits for


def compare(before: Board, off: Board, on: Board, refs_off: dict, refs_on: dict) -> Difference:
    """Every card that ends in another status, or behind another gate, in the two modes."""
    def more_prs(parent: str) -> set[str]:
        old, new = ({pr.lower() for pr in refs.get(parent) or ()} for refs in (refs_off, refs_on))
        return new - old if refs_off.get(parent) is not None and old < new else set()

    out = Difference()
    edges = {e for e in off.edges.keys() | on.edges.keys() if off.gates(e) != on.gates(e)}
    cards = {c for _, c in edges} | {c for c in off.status.keys() | on.status.keys() if off.status.get(c) != on.status.get(c)}
    # The sweep's own event says which PR sent a card to triage: only one that ``on`` alone knows explains it.
    triaged = {c for c, p, pr in on.closed - before.closed if on.gates((p, c)) and pr in more_prs(p)}
    for card in sorted(cards):
        differ = {e for e in edges if e[1] == card}
        named, was, now = "", before.status.get(card), on.status.get(card)
        if now == "triage" and now != off.status.get(card):
            explained = card in triaged
        else:
            # Both modes may lift the card's own block; the edge then keeps it in ``todo`` with ``on`` alone.
            unblocked = was == "blocked" and now == "todo" and off.status.get(card) in ("ready", "review")
            explained = bool(differ) and (unblocked or now in (was, off.status.get(card)))
        # ``on`` may only hold what ``off`` lets go.
        if explained and all(on.gates(e) and more_prs(e[0]) for e in differ):
            named = MORE_PRS
        elif (not differ and was == now == "blocked" and card in before.released_before
                and not any(c == card for _, c in on.releases)):
            named = LOST_EDGE
        if named:
            out.named[card] = named
            out.held |= differ
        else:
            out.unnamed[card] = (f"off: {off.status.get(card)}, on: {now}"
                                 + "".join(f"; {p} holds it only with '{'on' if on.gates((p, c)) else 'off'}'"
                                           for p, c in sorted(differ)))
    return out


def not_undone(off: Board, on: Board, undone: Board, diff: Difference) -> list[str]:
    """What still tells the ``on`` copy from the ``off`` copy after ``landing-undo``. Where the design names a difference,
    that edge and that card's status must be as ``on`` left them; everything else of the card as with ``off``."""
    edges = {**off.edges, **{e: on.edges[e] for e in diff.held}}
    status = {**off.status, **{c: on.status[c] for c in diff.named}}
    return [f"edge {p} -> {c}: expected {edges.get((p, c))}, undone {undone.edges.get((p, c))}"
            for p, c in sorted(edges.keys() | undone.edges.keys()) if edges.get((p, c)) != undone.edges.get((p, c))] + [
                f"card {c}: expected {status.get(c)}, undone {undone.status.get(c)}"
                for c in sorted(status.keys() | undone.status.keys()) if status.get(c) != undone.status.get(c)] + [
                    f"release row {p} -> {c}" for p, c in sorted(undone.releases)]


def rows_written(before: Path, after: Path) -> dict[str, str]:
    """``{table: "+added ~changed -removed"}``, events by kind. Both files come from one copy, so a row keeps its rowid."""
    out: dict[str, str] = {}
    with contextlib.closing(kb.connect_readonly(after)) as conn:
        conn.execute("ATTACH ? AS was", (f"{before.resolve().as_uri()}?mode=ro",))
        tables = conn.execute("SELECT name, wr FROM pragma_table_list WHERE schema='main' AND type='table' "
                              "AND substr(name,1,7) != 'sqlite_' ORDER BY name").fetchall()
        for name, without_rowid in tables:
            if without_rowid:
                out[name] = "not compared"
                continue
            cols = [row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (name,))]
            new, old = (", ".join(f'{side}."{c}"' for c in cols) for side in ("a", "b"))
            what = "a.kind" if name == "task_events" else "''"
            added = conn.execute(f'SELECT {what}, count(*) FROM main."{name}" a WHERE NOT EXISTS '
                                 f'(SELECT 1 FROM was."{name}" b WHERE b.rowid=a.rowid) GROUP BY 1').fetchall()
            changed = conn.execute(f'SELECT count(*) FROM main."{name}" a JOIN was."{name}" b ON b.rowid=a.rowid '
                                   f"WHERE ({new}) IS NOT ({old})").fetchone()[0]
            removed = conn.execute(f'SELECT count(*) FROM was."{name}" b WHERE NOT EXISTS '
                                   f'(SELECT 1 FROM main."{name}" a WHERE a.rowid=b.rowid)').fetchone()[0]
            for kind, count in added:
                out[f"{name} {kind}".strip()] = f"+{count}"
            if changed or removed:
                out[name] = " ".join(filter(None, (out.get(name), changed and f"~{changed}", removed and f"-{removed}")))
    return out


def refuse_live(path: Path) -> None:
    """Raise unless ``path`` is a file of its own, in no live Hermes root and no registered or pinned board."""
    roots = {kb.kanban_home(), *kb._live_kanban_roots()}
    boards = [p for _, p in board_db_layout()]
    if pin := raw_db_pin():
        boards.append(Path(pin).expanduser())
    if any(kb._pin_file_agrees(board, path) for board in boards) or any(
            kb._is_live_board_pin_target(spelled, root) for root in roots for spelled in kb._path_spellings(path)):
        raise ValueError(f"{path} is a live board; rehearse on a copy of it, made outside the Hermes home")


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(exist_ok=True)
    with contextlib.closing(kb.connect_readonly(source)) as conn, contextlib.closing(connect_tracked(target)) as new:
        conn.backup(new)


class _Rehearsal:
    def __init__(self, work: Path, states: Optional[Path]):
        self.work, self.states, self.offline = work, work / "pr-states.json", states is not None
        known = parse_states(states.read_text(encoding="utf-8-sig")) if states else {}
        self.states.write_text(json.dumps(known), encoding="utf-8")
        config = kb._board_home_config_raw(kb.kanban_home() / "config.yaml")
        self.records = config.get("records") or {}
        limit = (config.get("kanban") or {}).get("failure_limit")
        self.spec = {"states": str(self.states), "offline": self.offline, "now": time.time(),
                     "failure_limit": limit if type(limit) is int and limit > 0 else kb.DEFAULT_FAILURE_LIMIT}

    def board(self, name: str) -> Path:
        return self.work / name / "kanban.db"

    def run(self, name: str, step: str, landing: str) -> dict[str, Any]:
        """One step on the board ``name``, in a child whose home is that board's directory."""
        home = self.work / name
        # JSON is YAML. Only the record switches: no plugin, chat or Linear board of the real home comes along.
        (home / "config.yaml").write_text(json.dumps({"records": {**self.records, "landing": landing}}), encoding="utf-8")
        spec, answer = home / "step.json", home / "answer.json"
        spec.write_text(json.dumps({**self.spec, "step": step}), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_KANBAN_")}
        # PM's Python has no packages of its own, and ``hermes_bootstrap`` looks for the dependency environment under
        # the home, which here is a throwaway one: the child gets the import path this process runs on.
        path = os.pathsep.join([project_root_str(), *(p for p in sys.path if os.path.isabs(p))])
        env.update(HERMES_HOME=str(home), HERMES_KANBAN_SANDBOX="1", PYTHONPATH=path)
        done = subprocess.run([sys.executable, "-P", "-m", "hermes_cli.kanban_records_landing", str(spec), str(answer)],
                              env=env, cwd=project_root_str(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=_STEP_TIMEOUT_S, check=False)
        if done.returncode:
            raise RuntimeError(f"the step '{step}' of '{name}' failed: {done.stderr.strip()[-2000:]}")
        for line in done.stderr.splitlines():
            print(f"log {name}: {line}")
        return json.loads(answer.read_text(encoding="utf-8-sig"))


def _did(edge: Edge, before: Board, after: Board) -> str:
    child, was, kind = edge[1], before.edges.get(edge), after.edges.get(edge)
    said = f"kept as {kind}" if was == kind else f"rewritten to {kind}"
    if edge in after.releases:
        said += f", released ({after.releases[edge]})"
    old, new = before.status.get(child), after.status.get(child)
    return said if old == new else f"{said}, child {old} -> {new}{' (promoted)' if new in ('ready', 'review') else ''}"


def _prs(states: dict, *refs: Optional[list]) -> str:
    names = {pr.lower(): pr for some in reversed(refs) for pr in some or ()}
    told = [f"{pr} {(states[key] or {}).get('state', 'unreadable')}" if key in states else f"{pr} not read"
            for key, pr in names.items()]
    return ", ".join(told) or "no PR"


def _rehearse(source: Path, run: _Rehearsal) -> int:
    _copy(source, run.board("common"))
    run.run("common", "open", "off")
    before = read_board(run.board("common"))
    if before.releases:
        raise ValueError(f"{source} already has {len(before.releases)} released edges: records.landing was on. "
                         "The rehearsal compares the modes from before the switch")
    for mode in ("off", "on"):
        _copy(run.board("common"), run.board(mode))
    answers = {mode: run.run(mode, "sweep", mode) for mode in ("off", "on")}
    off, on = (read_board(run.board(mode)) for mode in ("off", "on"))
    wrote = {mode: rows_written(run.board("common"), run.board(mode)) for mode in ("off", "on")}
    refs_off, refs_on = answers["off"]["refs"], answers["on"]["refs"]
    states = parse_states(run.states.read_text(encoding="utf-8-sig"))

    edges = sorted(e for e, kind in before.edges.items() if kind == kb.LINK_KIND_AFTER_MERGE
                   or off.edges.get(e) != kind or on.edges.get(e) != kind)
    print(f"after-merge edges: {len(edges)}")
    for edge in edges:
        parent, child = edge
        print(f"{parent} ({before.status.get(parent)}) -> {child} ({before.status.get(child)}): "
              f"{_prs(states, refs_off.get(parent), refs_on.get(parent))}\n"
              f"    off: {_did(edge, before, off)}\n    on:  {_did(edge, before, on)}")
    for mode, answer in answers.items():
        acted = ", ".join(f"{t} {a}" for t, a in answer["gates"].items() if a in ("unblocked", "closed_unmerged")) or "none"
        print(f"{mode}: promoted {answer['promoted']}; cards the PR gate acted on: {acted}")
        print(f"{mode}: rows written: " + (", ".join(f"{t} {n}" for t, n in wrote[mode].items()) or "none"))

    diff = compare(before, off, on, refs_off, refs_on)
    for card, why in diff.named.items():
        print(f"difference the design names: {card}: {why}")
    for card, why in diff.unnamed.items():
        print(f"DIFFERENCE: {card}: {why}")
    if answers["on"]["unreadable"]:
        print("UNREADABLE: with 'on' the after-merge releases of this board cannot be read")

    print(f"landing-undo on the 'on' copy: {run.run('on', 'undo', 'off')['said']}")
    left = not_undone(off, on, read_board(run.board("on")), diff)
    for what in left:
        print(f"NOT UNDONE: {what}")
    bad = bool(diff.unnamed or left or answers["on"]["unreadable"])
    unread = not_read(states)
    if unread:
        print(f"NOT READ, so neither mode could act on them: {', '.join(unread)}")
    print(f"{'REFUSED' if bad else 'INCOMPLETE' if unread else 'ok'}: differences={len(diff.unnamed)} "
          f"named={len(diff.named)} not_undone={len(left)} unread={len(unread)}")
    return 1 if bad else 2 if unread else 0


@contextlib.contextmanager
def _work_dir(source: Path, keep: bool) -> Iterator[Path]:
    prefix, where = f"{source.name}.landing-rehearsal-", source.parent
    if not keep:
        with tempfile.TemporaryDirectory(prefix=prefix, dir=where, ignore_cleanup_errors=True) as work:
            yield Path(work).resolve()
        return
    kept = Path(tempfile.mkdtemp(prefix=prefix, dir=where)).resolve()
    try:
        yield kept
    finally:
        print(f"kept: {kept}")


def cmd(args: argparse.Namespace) -> int:
    """0: the modes agree and the undo is whole. 1: they do not. 2: nothing was compared, or a PR state is missing."""
    try:
        source = args.db.expanduser().resolve(strict=True)
        refuse_live(args.db.expanduser())
        with _work_dir(source, args.keep) as work:
            return _rehearse(source, _Rehearsal(work, args.pr_states))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"landing-rehearse: {exc}", file=sys.stderr)
        return 2


def setup_parser(sub: Any) -> None:
    p = sub.add_parser("landing-rehearse", help="Before records.landing goes to 'on': run the landing sweeps of one dispatcher "
                                                "tick on a copy of a board with the switch off and on, and compare. Exit 1 "
                                                "when a card ends differently")
    p.add_argument("--db", type=Path, required=True, metavar="COPY", help="A copy of a board file; it is only read. The working copies go beside it, "
                                                                        "five times its size. A live board is refused")
    p.add_argument("--pr-states", type=Path, metavar="FILE",
                   help='Read no GitHub: JSON {"owner/repo#N": "OPEN"|"CLOSED"|"MERGED"|null}, or a pr-states.json that --keep left. '
                        '"owner/repo": false says that this is no repository')
    p.add_argument("--keep", action="store_true", help="Keep the working copies and the PR states that were read")
    p.set_defaults(records_run=cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
