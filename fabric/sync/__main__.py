"""``python -m fabric.sync``: copy this computer's conversations to the central store.

  prepare --home DIR [--remove]   make DIR's state.db stamp each write with a version (once, before the first copy);
                                  --remove takes the stamps and triggers out again. The only verb that writes a store.
  run --config FILE               the loop. Exits 0 at once when FILE is absent or does not say "enabled": true
  seed --config FILE [--home DIR ...]
                                  copy every session once, then print one JSON line per store with the row counts of
                                  both sides. Stopped at any point, it goes on where it was when it is run again

An older state.db put back in DIR is noticed, and what was copied since is copied whole again (put lcm.db back before
it, or stop the loop: a summary tree is read when its session is). Only when the file at
"state" was lost as well it is not: then ``prepare --remove`` and ``prepare``.
A home whose .env, or this process, puts LCM's store or its payload files elsewhere is refused: they would not be copied.
After the central store was put back or replaced: start the loop again, it asks the receiver about every session.

FILE is JSON:
  {"enabled": false, "host": "ci-box", "receiver": "http://nas:18830", "keys": "/etc/fabric/keys.json",
   "state": "/var/lib/fabric-session-sync/state.db", "homes": ["/home/ace/.hermes"], "single_writer": true,
   "grants": "/var/lib/fabric-session-sync/grants.json"}
``homes`` are profile homes, each with its state.db. ``keys`` is the receiver's key file (key id -> hex); its first key
signs. ``grants`` (optional) is the file the gateway's lease client keeps (``LeaseClient``'s ``grants_file``), or on a
session host the directory its session processes keep one such file per profile in: a
session it names is pushed under the coordinator's grant, at the lease's epoch. ``single_writer`` says that no other
computer writes the conversations ``grants`` does not name: the loop signs its own grants for those, all of epoch 1.
With it false they wait until this computer holds their lease. One of the two must be set.

Exit: 0 done or switched off | 1 not everything is copied, or a store or the receiver failed | 2 a bad config.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any, Optional

from persistence import PersistenceError
from persistence.core.admin import AdminUnsupported, ProfileRepairAdmin
from persistence_assembly import open_profile_repair, profile_scope
from hermes_cli.dotenv_parser import load_dotenv_dict

from .loop import TICK_S, Leases, Source, SyncLoop, answering, granted, sender, single_writer
from .pull import acked, home_lock, pulled, pulling
from .state import StateLocked, SyncState


def _admin(home: Path, *, read_only: bool) -> ProfileRepairAdmin:
    if not (home / "state.db").is_file():
        raise ValueError(f"{home} has no state.db")
    admin = open_profile_repair(profile_scope(home=home), read_only=read_only)
    if isinstance(admin, AdminUnsupported):
        raise ValueError(f"{home}: the {admin.backend_kind} store cannot be copied")
    return admin


def _tree(home: Path, session_id: str) -> Optional[dict[str, Any]]:
    """Looks for LCM's store at each call: the gateway may create it while the loop runs."""
    if not (home / "lcm.db").is_file():
        return None
    from plugins.context_engine.lcm.session_move import export_session_tree
    return export_session_tree(home / "lcm.db", home / "lcm-large-outputs", session_id)


def _source(home: Path) -> Source:
    home = home.resolve()       # the name the state file knows the store by, however it was typed
    env = {**os.environ, **load_dotenv_dict(home / ".env", lookup_env=os.environ)}
    for name, default in (("LCM_DATABASE_PATH", "lcm.db"), ("LCM_LARGE_OUTPUT_EXTERNALIZATION_PATH", "lcm-large-outputs")):
        if env.get(name) and Path(env[name]).expanduser().resolve() != home / default:
            raise ValueError(f"{home}: {name} is set, and only {home / default} is read: its summary trees would be missed")
    return Source(str(home), _admin(home, read_only=True), partial(_tree, home), partial(pulled, home),
                  partial(home_lock, home), partial(acked, home), partial(pulling, home))


def _loop(config: dict[str, Any], homes: Sequence[Path]) -> tuple[SyncLoop, SyncState]:
    if config.get("single_writer") is not True and not config.get("grants"):
        raise ValueError('"single_writer" must be true or "grants" must name the lease client\'s file: without '
                         "either no session has a grant to be pushed under")
    keys = json.loads(Path(config["keys"]).read_text(encoding="utf-8"))
    key_id, key = next(iter(keys.items()), ("", ""))
    leases: Leases = lambda _session_id: None
    if config.get("single_writer") is True:
        leases = single_writer(config["host"], key_id, bytes.fromhex(key))
    if config.get("grants"):
        leases = granted(Path(config["grants"]), leases)
    sources, state_path = [_source(home) for home in homes], Path(config["state"])
    for store in (Path(source.name) / name for source in sources for name in ("state.db", "lcm.db")):
        if state_path.resolve() == store.resolve() or state_path.exists() and store.exists() and state_path.samefile(store):
            raise ValueError(f'"state" names {store}: the loop needs a file of its own there')
    for source in sources:      # a home that is not prepared is told of now, and not once it holds up the others
        source.reader  # noqa: B018
        source.close()
    state = SyncState(state_path)
    return SyncLoop(sources, state, sender(config["receiver"], key_id, bytes.fromhex(key)), leases,
                    answers=answering(config["receiver"], key_id, bytes.fromhex(key))), state


def _prepare(args: argparse.Namespace) -> int:
    changed = _admin(args.home, read_only=False).prepare_session_copy(remove=args.remove)
    done = "no longer stamps its writes" if args.remove else "stamps its writes"
    print(f"{args.home}: {done}" + ("" if changed else " (nothing to change)"))
    return 0


def _run(args: argparse.Namespace) -> int:
    config = json.loads(args.config.read_text(encoding="utf-8")) if args.config.is_file() else {}
    if config.get("enabled") is not True:
        print(f"session-sync: switched off ({args.config})")
        return 0
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    loop, state = _loop(config, [Path(home) for home in config["homes"]])
    try:
        while not stop.wait(0 if loop.behind else TICK_S):
            loop.tick()
    finally:
        loop.close()
        state.close()
    return 0


def _seed(args: argparse.Namespace) -> int:
    config = json.loads(args.config.read_text(encoding="utf-8"))
    loop, state = _loop(config, args.home or [Path(home) for home in config["homes"]])
    try:
        answered = loop.drain()
        counts = loop.counts() if answered else []
    finally:
        loop.close()
        state.close()
    for count in counts:
        print(json.dumps(count), flush=True)
    return 0 if answered and not any(count["behind"] for count in counts) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fabric.sync", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    prepare = verbs.add_parser("prepare")
    prepare.add_argument("--home", type=Path, required=True)
    prepare.add_argument("--remove", action="store_true")
    prepare.set_defaults(run=_prepare)
    run = verbs.add_parser("run")
    run.add_argument("--config", type=Path, required=True)
    run.set_defaults(run=_run)
    seed = verbs.add_parser("seed")
    seed.add_argument("--config", type=Path, required=True)
    seed.add_argument("--home", type=Path, action="append")
    seed.set_defaults(run=_seed)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        return args.run(args)
    except (KeyError, ValueError) as error:
        print(f"{args.verb}: bad config: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    except (OSError, PersistenceError, StateLocked) as error:
        print(f"{args.verb}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
