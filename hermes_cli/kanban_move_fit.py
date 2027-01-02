"""Whether a computer can be the kanban board's home, asked of both ends before a move stops the old one.

:func:`fit` is what one computer says about itself, :func:`refuse_unfit` is the move's judgement of the two answers.
"""
from __future__ import annotations

import base64
import contextlib
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterator

from hermes_cli.kanban_move_steps import MoveRefused, not_carried

# Of the active pool hosts must answer the new home: a laptop that is away stops no move, a home that reaches half does.
POOL_SHARE = 0.75
POOL_ASK_S = 60         # one of them; they are asked at the same time
BACKUP_CHECK = "home_backup_check"      # under `kanban:` in the home's config.yaml
BACKUP_ASK_S = 120
COPIERS = ("litestream", "sqlite3_rsync")       # programs that copy a database page by page while it is in use


def _backup_fault(root: Path) -> str:
    """Why this home's backup of its board databases does not count as working, or "". The proof is the command the
    operator named for it, run now: what a working backup is differs by tool, so nothing here guesses. Read from the
    board home's own config.yaml: the active profile's says nothing about these databases."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_cli import kanban_db as kb
    try:
        check = kb._board_home_kanban_cfg().get(BACKUP_CHECK)
    except (OSError, ValueError, RuntimeError) as exc:
        return f"kanban.{BACKUP_CHECK} cannot be read from {root / 'config.yaml'} ({type(exc).__name__}: {exc})"
    if not isinstance(check, str) or not check.strip():
        return (f"nothing proves that its board databases are backed up: kanban.{BACKUP_CHECK} is not set in {root / 'config.yaml'}. "
                "Name a shell command there that exits 0 only when that home's newest backup is fresh and a restore of it opens")
    try:
        done = kco._run(["/bin/sh", "-c", f"cd {shlex.quote(str(root))} && {check}"], timeout=BACKUP_ASK_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"its backup check `{check}` gave no answer ({type(exc).__name__})"
    said = (done.stderr.strip() or done.stdout.strip())[-300:]
    return f"its backup check `{check}` says no (rc {done.returncode}{': ' + said if said else ''})" if done.returncode else ""


def page_copies(root: Path) -> list[str]:
    """The processes of :data:`COPIERS` that hold a board database of this home open. They hold the file, not its name:
    when the board leaves, or a move puts a new file in its place, they go on copying the old one and look healthy.
    A process this user may not look into is not seen."""
    import psutil
    from hermes_cli.kanban_coordinator import board_dbs
    boards, found = {str(db.resolve()): db for db in board_dbs(root)}, []
    for proc in psutil.process_iter(["name"]) if boards else ():
        if str(proc.info["name"]).lower() in COPIERS:
            with contextlib.suppress(psutil.Error):
                found += [f"{proc.info['name']} (pid {proc.pid}): {boards[path]}"
                          for path in sorted({f.path for f in proc.open_files()} & set(boards))]
    return found


@contextlib.contextmanager
def _fleet_as_sent(root: Path, token: str) -> Iterator[Path]:
    """``<root>/fleet`` as the pool will read it once the files the move ``token`` staged here are in place
    (``kanban_home_files.stage``): a view with the staged roles, their state and the staged profiles'
    ``config.yaml``, links to everything else. Without staged files, the directory itself. Nothing under ``root`` is written but the view."""
    from hermes_cli import kanban_home_files as khf
    from hermes_cli.kanban_coordinator import STAGING
    from hermes_cli.kanban_worker_pool import ROLES_FILE
    sent = khf.staged(root, token)
    if sent is None:
        yield root / "fleet"
        return
    with tempfile.TemporaryDirectory(dir=root / "kanban" / STAGING, prefix="view-") as tmp:
        fleet, profiles, unit = Path(tmp) / "fleet", Path(tmp) / "profiles", f"fleet/{ROLES_FILE}"
        fleet.mkdir()
        profiles.mkdir()
        for held in (root / "fleet").glob("*"):
            if held.name != ROLES_FILE or unit not in sent["digests"]:
                (fleet / held.name).symlink_to(held)
        if unit in sent["content"]:
            (fleet / ROLES_FILE).write_bytes(base64.b64decode(sent["content"][unit]["b64"]))
        state = Path(tmp) / khf.ROLES_STATE         # read beside fleet/; a drained host must not read as active here
        state.parent.mkdir()
        if khf.ROLES_STATE in sent["content"]:
            state.write_bytes(base64.b64decode(sent["content"][khf.ROLES_STATE]["b64"]))
        elif khf.ROLES_STATE not in sent["digests"] and (root / khf.ROLES_STATE).exists():
            state.symlink_to(root / khf.ROLES_STATE)
        for held in (root / "profiles").glob("*"):
            if not khf.retired(held):       # sent again: its settings are the staged ones
                (profiles / held.name).symlink_to(held)
        for name, content in sent["content"].items():
            if name.startswith("profile:") and "config.yaml" in content.get("texts", {}):
                home = profiles / Path(name[len("profile:"):]).name
                if not home.exists():
                    home.mkdir()
                    (home / "config.yaml").write_bytes(base64.b64decode(content["texts"]["config.yaml"]))
        if (root / "config").exists():
            (Path(tmp) / "config").symlink_to(root / "config")
        yield fleet


def fit(root: Path, token: str = "") -> dict:
    """What the board's home needs, as this computer has it (``token``: with the files that move staged here, as
    they will be once it takes the board). Both ends answer before a move stops the old home:
    a SQLite without the WAL-reset bug that opens a new board in WAL (the board's copy to the NAS reads the WAL),
    the runtime commit, for a home with pool hosts other than itself each one's worker key and how many of the active
    ones answer it (``pool_short``: under :data:`POOL_SHARE` of them do), and why its dispatcher would place nothing
    on the pool (``pool_off``: the operator's switch, or a refused pool; ``guest_off``: what stops it only on a home the
    board moved to, which this computer is not yet when it is asked), why its backup does not count
    (``backup_fault``), what copies its database files page by page (``page_copies``, asked of the new home
    only: with ``token``), and the attachment rows a move from here would leave without their file (``not_carried``,
    asked of the old one)."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_home_files
    from hermes_cli import kanban_worker_pool as kwp
    from hermes_cli.fleet_placement.placement import admission_mode
    from hermes_cli.kanban_load_gate import unified_admit
    from hermes_cli.kanban_loop_stub import runtime_commit
    from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable
    problems = []
    if is_sqlite_wal_reset_vulnerable(sqlite3.sqlite_version_info):
        problems.append(f"{sys.executable} links SQLite {sqlite3.sqlite_version}, which has the WAL-reset bug "
                        "(fixed in 3.51.3, 3.50.7 and 3.44.6)")
    (root / "kanban" / kco.STAGING).mkdir(parents=True, exist_ok=True)
    own = kco._own_move.set(True)       # a probe file of this module, on the board's filesystem; no board is opened
    try:
        with tempfile.TemporaryDirectory(dir=root / "kanban" / kco.STAGING, prefix="probe-") as tmp, \
                kbc.connect_closing(Path(tmp) / "kanban.db") as conn:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    finally:
        kco._own_move.reset(own)
    if mode != "wal":
        problems.append(f"a new board opens in journal_mode={mode} here, not wal")
    from hermes_cli.config import cfg_get, load_config
    kanban_cfg = cfg_get(load_config(), "kanban", default=None)
    kanban_cfg = kanban_cfg if isinstance(kanban_cfg, dict) else {}
    with _fleet_as_sent(root, token) as fleet:
        pool = kwp.read_pool(fleet, kanban_cfg=kanban_cfg)             # as the dispatcher's tick reads it
    pool_off = ("kanban.worker_pool.enabled is false" if cfg_get(kanban_cfg, "worker_pool", "enabled", default=True) is False
                else "; ".join(pool.warnings) if pool.refused else "")
    own = kco.own_pool_host(root)       # not a worker of this home's dispatcher (guest_home)
    others = [h for h in pool.pool_hosts if h.name.lower() != own]
    keyed = [h for h in others if h.ssh_identity and os.access(os.path.expanduser(h.ssh_identity), os.R_OK)]
    problems += [f"pool host {h.name}: its worker key {h.ssh_identity} is not readable here"
                 for h in others if h not in keyed]
    active = [h for h in others if h.state == "active"]     # a draining host takes no card from any home

    def answers(host: kwp.PoolHost) -> bool:
        try:
            return not kco._run(kwp._ssh_argv(host, "true"), timeout=POOL_ASK_S).returncode
        except (OSError, subprocess.TimeoutExpired):
            return False
    asked = [h for h in active if h in keyed]
    with ThreadPoolExecutor(max_workers=len(asked) or 1) as pool_asks:
        answered = [h.name for h, yes in zip(asked, pool_asks.map(answers, asked)) if yes]
    silent, short = [h.name for h in active if h.name not in answered], ""
    if asked and not answered:
        problems.append(f"no pool host answers the worker key from here (asked {', '.join(h.name for h in asked)})")
    elif len(answered) < POOL_SHARE * len(active):
        short = (f"{len(answered)} of {len(active)} active pool hosts answer the worker key from there, fewer than "
                 f"{POOL_SHARE:.0%} (no answer: {', '.join(silent)})")
    return {"backup_fault": _backup_fault(root), "page_copies": page_copies(root) if token else [],
            "not_carried": {} if token else not_carried(root, kco.board_dbs(root)),
            "host": socket.gethostname(), "python": sys.executable, "sqlite": sqlite3.sqlite_version, "journal_mode": mode,
            "commit": runtime_commit(), "pool_hosts": len(others), "pool_hosts_active": len(active),
            "pool_hosts_answered": len(answered), "pool_hosts_silent": silent, "pool_short": short,
            "pool_off": pool_off, "problems": problems, "unified": unified_admit() and admission_mode() == "utilization",
            "guest_off": kanban_home_files._books_in_allocd() or kanban_home_files._inventory_elsewhere(root)}


def refuse_not_carried(host: str, left: dict) -> None:
    if left.get("rows"):
        raise MoveRefused(f"{left['rows']} attachment row(s) on {host} name a file that is not among the boards' own "
                          f"files, so the move would not bring it; nothing was changed. Such as {'; '.join(left['such_as'])}. "
                          "Attach the file again or remove the row, on the board it is on: each board counts its own numbers "
                          "(`hermes kanban --board <name> attach-rm <number>`)")


def refuse_unfit(old: dict, new: dict, origin: str = "") -> None:
    """``origin``: the computer the board first lived on (the old home's pointer; empty before a first move). Any
    other new home starts no card on itself (:func:`kanban_coordinator.guest_home`), so without
    an active pool host its dispatcher starts none. A return to the first computer is never refused for its count of pool hosts, nor
    for the share of them that answers: it starts its own cards."""
    from hermes_cli.kanban_coordinator import same_host
    problems = list(new["problems"])
    home_again = bool(origin) and same_host(new["host"], origin)
    places_none = new.get("pool_off") or (
        "fleet/kanban-pool.json and fleet/fleet-roles.json name none there" if not new["pool_hosts"]
        else "" if new.get("pool_hosts_active", 1)      # absent: an older commit, refused below
        else f"none of its {new['pool_hosts']} pool host(s) is active")
    if new.get("guest_off") and not same_host(new["host"], origin or old["host"]):
        problems.append(f"its dispatcher would place no card once the board is there: {new['guest_off']}")
    if new.get("pool_short") and not home_again:
        problems.append(new["pool_short"])
    if new["commit"] != old["commit"]:
        problems.append(f"it runs commit {new['commit']}, the old home {old['host']} runs {old['commit']}")
    if old.get("unified") and not new.get("unified") and new["pool_hosts"]:       # a pin there would be booked unjudged
        problems.append(f"{old['host']} places cards by kanban.admission: utilization and the dispatcher there would not")
    if old["pool_hosts"] and new.get("pool_off"):
        problems.append(f"{old['host']} places cards on {old['pool_hosts']} pool host(s) and the dispatcher there "
                        f"would place none: {new['pool_off']}")
    elif old["pool_hosts"] and not new["pool_hosts"] and not home_again:
        problems.append(f"{old['host']} places cards on {old['pool_hosts']} pool host(s); fleet/kanban-pool.json and "
                        "fleet/fleet-roles.json name none there")
    elif not same_host(new["host"], origin or old["host"]) and places_none:
        problems.append("its dispatcher would start no card: a home the board moved to starts none on itself, and it "
                        f"places none on a pool host ({places_none})")
    if new.get("backup_fault"):
        problems.append(new["backup_fault"])
    if new.get("page_copies"):
        problems.append("the move puts new database files there, and what copies the present ones would go on copying those "
                        f"({'; '.join(new['page_copies'])}): stop it, and start it again with a fresh copy after the move")
    refuse_not_carried(old["host"], old.get("not_carried") or {})
    if problems:
        raise MoveRefused(f"{new['host']} is not fit to be the board's home; nothing was changed: " + "; ".join(problems))
