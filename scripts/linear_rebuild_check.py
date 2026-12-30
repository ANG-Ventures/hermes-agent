#!/usr/bin/env python3
# SCHEDULE: manual (the operator registers a daily no_agent cron row on the board owner's host after merge, t_45676716)
"""Can each Linear board be rebuilt from Linear today? A real ``linear-sync --rebuild`` of each, into a throwaway home.

The home holds a copy of the owner's ``config.yaml`` and of the board's recovery checkpoint, nothing else, as after a lost
board file. No board file is opened, nothing is written to Linear or beside a board, and the home is deleted at the end.
A board passes when the rebuild says what its settings promise:

    checkpoint_as_of: true      partial-as-of-checkpoint, or matched-to-checkpoint
    recovery_checkpoint: true   matched-to-checkpoint
    neither                     unknown (such a board promises only that the rebuild works)

A board that is being written has a pending checkpoint, and an edit in Linear fails the comparison until the next
``linear-sync``. So a failed board is tried again, with its checkpoint of that moment, ``--tries`` times ``--wait`` seconds
apart; only the last answer counts. Requests per try: one, one per 50 issues, and one per further page of a long issue.

    <venv>/bin/python scripts/linear_rebuild_check.py [--board SLUG ...] [--tries 5] [--wait 60]

Output: one ``PASS|FAIL <board>: ...`` line each, with counts, ids and codes, never a card's text.
Exit 0: every board passed, or none is routed to Linear; 1: a board failed; 2: refused to run.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MATCHED, AS_OF, UNKNOWN = "matched-to-checkpoint", "partial-as-of-checkpoint", "unknown"


@contextlib.contextmanager
def at_home(home: Path):
    """This process at ``home`` only, with no board pin; the environment is put back after."""
    before = dict(os.environ)
    for name in before:
        if name.startswith("HERMES_KANBAN_"):
            del os.environ[name]
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_SANDBOX="1")
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def verb(*argv: str) -> tuple[int, str, str]:
    """One ``hermes kanban`` command through the real parser: ``(exit code, stdout, stderr)``."""
    from hermes_cli import kanban as kc
    parser = kc.build_parser(argparse.ArgumentParser(prog="hermes", add_help=False).add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue(), err.getvalue()


def promised(board: str) -> tuple:
    """What a rebuild of ``board`` may say about its completeness, by the owner's config."""
    from hermes_cli import kanban_backend_setting as kbs
    cfg = kbs.linear_enrollment(board, strict=True)
    if cfg is None:
        raise ValueError(f"kanban.linear.boards.{board} is not complete")
    if cfg.get(kbs.AS_OF_KEY):
        return AS_OF, MATCHED
    return (MATCHED,) if cfg.get(kbs.CHECKPOINT_KEY) else (UNKNOWN,)


def rebuild(board: str, scratch: Path) -> tuple[bool, str]:
    """``(passed, why)`` of one cold rebuild of ``board`` in ``scratch``, a directory that does not exist yet."""
    from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_switch as lsw
    allowed = promised(board)
    home = kb.kanban_home()
    witness = cp._path(cp.operational_path(kb.kanban_db_path(board)))
    (scratch / "cache").mkdir(parents=True, mode=0o700)
    # Shared with linear-sync: the login it keeps (one more a day could end the one in use), and what is left of the
    # request quota, so that a pause holds this rebuild and a refusal of this rebuild holds everybody.
    for kind in ("linear-token", "linear-quota"):
        (home / "cache" / kind).mkdir(parents=True, exist_ok=True, mode=0o700)
        (scratch / "cache" / kind).symlink_to(home / "cache" / kind, target_is_directory=True)
    shutil.copyfile(home / "config.yaml", scratch / "config.yaml")
    (scratch / "state").mkdir()
    for switch in (lsw.kill_path(), lsw.record_path()):   # linear-off stops this rebuild too; mostly there is no such file
        (scratch / switch.relative_to(home)).symlink_to(switch)
    with at_home(scratch):
        dest = cp._path(kb.kanban_db_path(board))
        dest.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):   # none: the rebuild then says "unknown", which is judged below
            shutil.copyfile(witness, dest)
        rc, out, err = verb("--board", board, "linear-sync", "--rebuild")
    line = next((ln for ln in out.splitlines() if ln.startswith("recovery: ")), "")
    if rc or not line:
        said = next((ln for ln in err.splitlines() if ln.startswith("kanban: ")), "no reason given")
        return False, f"exit {rc}: {said[:300]}"
    got = re.search(r" completeness=([a-z-]+);", line)
    if got is None or got[1] not in allowed:
        return False, f"completeness={got[1] if got else 'not said'}, promised {' or '.join(allowed)}"
    return True, line.removeprefix("recovery: ").partition(";")[0]


def check(board: str, work: Path, tries: int, wait: float, sleep) -> bool:
    passed, why = False, ""
    for n in range(1, tries + 1):
        if n > 1:
            sleep(wait)
        try:
            passed, why = rebuild(board, work / f"{board}-{n}")
        except (OSError, ValueError) as exc:
            passed, why = False, f"{type(exc).__name__}: {exc}"
        if passed:
            break
    print(f"{'PASS' if passed else 'FAIL'} {board}: {why}" + (f" (try {n} of {tries})" if n > 1 else ""), flush=True)
    return passed


def main(argv: list | None = None, *, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(description="Rebuild every Linear board from Linear into a throwaway home.")
    ap.add_argument("--board", action="append", default=[], metavar="SLUG", help="only this board (repeatable)")
    ap.add_argument("--tries", type=int, default=5, help="tries per board before it has failed (default 5)")
    ap.add_argument("--wait", type=float, default=60, help="seconds between two tries (default 60)")
    args = ap.parse_args(argv)
    if args.tries < 1 or args.wait < 0:
        ap.error("--tries must be at least 1 and --wait at least 0")
    sys.path.insert(0, str(REPO))
    from hermes_cli import kanban_backend_setting as kbs, kanban_db as kb
    from hermes_cli.env_loader import load_hermes_dotenv
    load_hermes_dotenv()   # the login, from the owner's home
    try:
        kbs._board_owner_kanban_section()   # linear_backend_boards() calls a config it cannot read "no board"
    except Exception as exc:  # health: allow BLE001 -- whatever a config backend raises, it is named and the run is refused
        print(f"linear_rebuild_check: refused: the board owner's config cannot be read ({type(exc).__name__})", file=sys.stderr)
        return 2
    boards = kb.linear_backend_boards()
    if strangers := sorted(set(args.board) - set(boards)):
        print(f"linear_rebuild_check: refused: not routed to linear: {', '.join(strangers)}", file=sys.stderr)
        return 2
    if not boards:
        print("no board is routed to linear")
        return 0
    with tempfile.TemporaryDirectory(prefix="linear-rebuild-check-") as work:   # mode 0700: a rebuild holds card text
        results = [check(board, Path(work), args.tries, args.wait, sleep) for board in args.board or boards]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
