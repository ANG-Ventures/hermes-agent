"""``python -m fabric.search``: the receiver with search, a fallback copy's door, and the check of a copy.

  serve --store FILE --keys FILE --listen [HOST:]PORT               the receiver (in place of fabric.receiver serve)
  copy  --store FILE --as-of FILE --keys FILE --listen [HOST:]PORT  answer reads from a read-only fallback copy
  check --receiver URL --copy URL --keys FILE [--wait S]            exit 1 and name each session the copy lacks

The first ``serve`` over a store that already holds conversations indexes them before it listens. ``check`` compares
chain heads, not rows: it reads the receiver's, waits until the copy says it stands at that moment or later, and asks
the copy which of them it does not hold.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fabric.receiver import service

from .door import FallbackCopy, SearchableStore, listen


def _keys(path: Path) -> dict[str, bytes]:
    return {key_id: bytes.fromhex(key) for key_id, key in json.loads(path.read_text(encoding="utf-8")).items()}


def _listen(args: argparse.Namespace) -> int:
    host, _, port = args.listen.rpartition(":")
    keys = _keys(args.keys)
    store = FallbackCopy(args.store, keys, args.as_of) if args.verb == "copy" else SearchableStore(args.store, keys)
    try:
        server = listen(store, host or "127.0.0.1", int(port))
        print("{}: {} on {}:{}".format(args.verb, args.store, *server.server_address[:2]), flush=True)
        server.serve_forever()
    finally:
        store.close()
    return 0


def check(ask: Callable[[str, str, Mapping[str, Any]], Any], receiver: str, copy: str, wait_s: float, *,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """What is wrong with the copy at *copy*, one line each; ``[]`` when it holds every chain head of *receiver*."""
    held = ask(receiver, "heads", {})
    deadline, wrong = clock() + wait_s, []
    while (as_of := ask(copy, "age", {})["as_of_ms"]) is None or as_of < held["at_ms"]:
        if clock() >= deadline:
            wrong.append("nothing vouches for the copy's age" if as_of is None else
                         f"the copy stands {(held['at_ms'] - as_of) / 1000:.1f} s before the receiver after {wait_s:g} s")
            break
        sleep(0.5)
    return wrong + [f"behind: {row['session_id']}: {row['why']}"
                    for row in ask(copy, "behind", {"heads": held["heads"]})]


def _check(args: argparse.Namespace) -> int:
    key_id, key = next(iter(_keys(args.keys).items()))
    wrong = check(lambda url, name, call_args: service.call(url, name, call_args, key_id, key),
                  args.receiver, args.copy, args.wait)
    print("\n".join(wrong) or "the copy holds every chain head of the receiver")
    return int(bool(wrong))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fabric.search", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    for name in ("serve", "copy"):
        verb = verbs.add_parser(name)
        verb.add_argument("--store", type=Path, required=True)
        verb.add_argument("--listen", required=True, metavar="[HOST:]PORT")
        verb.set_defaults(run=_listen)
    verbs.choices["copy"].add_argument("--as-of", type=Path, required=True)
    verb = verbs.add_parser("check")
    verb.add_argument("--receiver", required=True)
    verb.add_argument("--copy", required=True)
    verb.add_argument("--wait", type=float, default=15.0)
    verb.set_defaults(run=_check)
    for verb in verbs.choices.values():
        verb.add_argument("--keys", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args: Any = _parser().parse_args(argv)
    try:
        return args.run(args)
    except (OSError, ValueError) as error:
        print(f"{args.verb}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
