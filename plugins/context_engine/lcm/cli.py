"""``hermes lcm``: commands on this profile's ``lcm.db`` that run outside a turn (fork-only; t_7597abfa)."""
from __future__ import annotations

import argparse
from pathlib import Path


def _session_id(value: str) -> str:
    """An empty id, from an unset shell variable, must not mean every session."""
    if not value.strip():
        raise argparse.ArgumentTypeError("the session id is empty")
    return value


def register_cli(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="lcm_command", required=True)
    bind = commands.add_parser(
        "bind-stored", help="Give stored messages from before the message ids theirs",
        description="Find the stored row of each message in the sessions that a resume does not search: those with "
                    "more than 20,000 rows since the last compaction, and those with a message merged from several. "
                    "Prints counts per session. Writes nothing without --apply.")
    which = bind.add_mutually_exclusive_group()
    which.add_argument("--session", type=_session_id, metavar="ID",
                       help="Only this session, also if a resume would search it")
    which.add_argument("--all", action="store_true", help="Also the sessions whose next resume would search them")
    bind.add_argument("--apply", action="store_true", help="Write the ids (back up lcm.db first)")


def lcm_command(args: argparse.Namespace) -> int:
    from hermes_constants import get_hermes_home

    from .bind_stored import run
    return run(Path(get_hermes_home()), session_id=args.session, every=args.all, apply=args.apply)
