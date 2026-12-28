"""``python -m fabric.receiver``: run the receiver, or ask a running one about its tails.

  serve --store FILE --keys FILE --listen [HOST:]PORT  be the central store's one writer
  tails list --url URL --keys FILE                     every tail, with its age and its kept mark
  tails keep ID --url URL --keys FILE                  mark a tail kept: no purge deletes it
  tails purge --older-than 30d --url URL --keys FILE   delete the tails last filed longer ago, kept ones excepted

``--keys`` is a JSON object, key id -> the key in hex: the fleet keys that sign lease grants. ``serve`` checks every
grant and every call against them; a ``tails`` command signs its call with the file's first key. ``--listen`` with no
host is 127.0.0.1, and a host other than loopback is refused when the key file is empty. A purge reaches no tail
filed within the last day. ``serve`` does not start on a SQLite with the WAL-reset bug. Nothing here starts by
itself: without ``serve`` no file is opened and no port is bound.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlite_support import WalUnsupportedError

from .service import call, listen
from .store import CentralStore

_UNIT_MS = {"d": 86_400_000, "h": 3_600_000}


def _age(text: str) -> int:
    found = re.fullmatch(r"(\d+)([dh])", text)
    if not found:
        raise argparse.ArgumentTypeError("an age is a whole number of days or hours: 30d, 36h")
    return int(found[1]) * _UNIT_MS[found[2]]


def _keys(path: Path) -> dict[str, bytes]:
    return {key_id: bytes.fromhex(key) for key_id, key in json.loads(path.read_text(encoding="utf-8")).items()}


def _call(args: argparse.Namespace, name: str, call_args: dict[str, Any]) -> Any:
    """The answer of the receiver at ``--url`` to call *name*, signed with the first key of ``--keys``."""
    key_id, key = next(iter(_keys(args.keys).items()), ("", b""))
    return call(args.url, name, call_args, key_id, key)


def _serve(args: argparse.Namespace) -> int:
    host, _, port = args.listen.rpartition(":")
    store = CentralStore(args.store, _keys(args.keys))
    try:
        server = listen(store, host or "127.0.0.1", int(port))
        print("receiver: {} on {}:{}".format(args.store, *server.server_address[:2]), flush=True)
        server.serve_forever()
    finally:
        store.close()
    return 0


def _list(args: argparse.Namespace) -> int:
    for tail in _call(args, "tails", {}):
        print(f"{tail['tail_id']}\t{tail['age_ms'] / _UNIT_MS['d']:.1f}d\t{'kept' if tail['kept'] else '-'}\t"
              f"{tail['rows']} rows{' and a manifest' if tail['manifest'] else ''}\ttail from {tail['host']}, "
              f"epoch {tail['epoch']}\t{tail['session_id']}\t"
              f"{tail['reason']}")
    return 0


def _keep(args: argparse.Namespace) -> int:
    if not _call(args, "keep", {"tail_id": args.tail_id}):
        print(f"no tail {args.tail_id}", file=sys.stderr)
        return 1
    print(f"tail {args.tail_id} is kept")
    return 0


def _purge(args: argparse.Namespace) -> int:
    print(f"{_call(args, 'purge', {'older_than_ms': args.older_than})} tails deleted")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fabric.receiver", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    serve = verbs.add_parser("serve")
    serve.add_argument("--store", type=Path, required=True)
    serve.add_argument("--keys", type=Path, required=True)
    serve.add_argument("--listen", required=True, metavar="[HOST:]PORT")
    serve.set_defaults(run=_serve)
    tails = verbs.add_parser("tails").add_subparsers(dest="tails_verb", required=True)
    for name, run in (("list", _list), ("keep", _keep), ("purge", _purge)):
        verb = tails.add_parser(name)
        verb.add_argument("--url", required=True)
        verb.add_argument("--keys", type=Path, required=True)
        verb.set_defaults(run=run)
        if name == "keep":
            verb.add_argument("tail_id", type=int)
        if name == "purge":
            verb.add_argument("--older-than", type=_age, required=True, metavar="30d")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args: Any = _parser().parse_args(argv)
    try:
        return args.run(args)
    except (OSError, ValueError, WalUnsupportedError) as error:
        print(f"{args.verb}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
