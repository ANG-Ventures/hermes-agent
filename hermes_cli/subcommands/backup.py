"""``hermes backup`` subcommand parser."""

from __future__ import annotations

from argparse import ArgumentTypeError
from typing import Callable


def _non_negative_keep(value: str) -> int:
    # A negative keep would slice away the NEWEST archives instead of the oldest.
    if not value.isdecimal():
        raise ArgumentTypeError("must be a non-negative integer (0 keeps everything)")
    return int(value)


def _quick_state_file(value: str) -> str:
    from hermes_cli.backup import _QUICK_STATE_FILES
    from hermes_cli.backup_leave_out import names_to_leave_out
    try:
        names_to_leave_out([value], _QUICK_STATE_FILES)
    except ValueError as exc:
        raise ArgumentTypeError(str(exc)) from exc
    return value


def build_backup_parser(subparsers, *, cmd_backup: Callable) -> None:
    """Attach the ``backup`` subcommand to ``subparsers``."""
    backup_parser = subparsers.add_parser(
        "backup", help="Back up Hermes home directory to a zip file",
        description="Create a zip archive of your entire Hermes configuration, "
        "skills, sessions, and data (excludes the hermes-agent codebase). "
        "Use --quick for a fast snapshot of just critical state files.")
    backup_parser.add_argument(
        "-o",
        "--output", help="Output path for the zip file (default: ~/hermes-backup-<timestamp>.zip)")
    backup_parser.add_argument(
        "-q", "--quick", action="store_true",
        help="Quick snapshot: only critical state files (config, state.db, .env, auth, cron)")
    backup_parser.add_argument(
        "-l", "--label", help="Label for the snapshot (only used with --quick)")
    backup_parser.add_argument(
        "--leave-out", action="append", type=_quick_state_file, metavar="NAME",
        help="With --quick: do not copy this state file (such as state.db), because you already hold a good copy of "
             "it. Repeatable. The snapshot's manifest names it, and a restore leaves the home's own file alone")
    backup_parser.add_argument(
        "-k", "--keep", type=_non_negative_keep, default=3, metavar="N",
        help="After a full backup, delete older hermes-backup-*.zip files in the output "
             "directory beyond the newest N (default 3; 0 keeps everything)")
    backup_parser.add_argument(
        "--census-out", metavar="PATH",
        help="Full backup only: after the scan, write the would-carry census (files, bytes, per-dir) as JSON here")
    backup_parser.add_argument(
        "--census-gate", metavar="CMD",
        help="Full backup only (needs --census-out): run CMD (no shell) after the census and before the zip "
             "opens; a nonzero exit aborts with that exit status (75 = refused) and writes no archive")
    backup_parser.add_argument(
        "--routines-paused", action="store_true",
        help="Every scheduled job in the archive is paused (this machine's own jobs keep running), so "
        "the agent it is restored on never runs a routine this machine also runs. The Hermes Cloud "
        "transfer passes it")
    backup_parser.set_defaults(func=cmd_backup)
