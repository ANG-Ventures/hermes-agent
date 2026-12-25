"""The CI job that has the real messaging libraries: which test files it runs, and what skip fails it.

The ordinary test slices install neither discord.py, python-telegram-bot, slack-bolt, mautrix and mem0ai nor what
they pull in (numpy, PyNaCl, aiohttp-socks), so a test that needs one of them skips there and reads as green.

    messaging_lane.py select               print the test files of the job, one per line
    messaging_lane.py check <junit dir>    exit 1 when a test skipped because one of the libraries is missing
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# The libraries as a skip reason writes them: by package name, or by the module that would not import.
_NAMED = r"(?:discord\.py|python-telegram-bot|PyNaCl|mautrix|numpy|slack[-_]bolt|slack[-_]sdk|mem0(?:ai)?|aiohttp[-_]socks)"
# A file belongs here when it says it needs a library: by importorskip, or in the words of its skip reason.
_NEEDS = re.compile(
    r"""importorskip\(\s*["'](?:discord|telegram|mautrix|slack_bolt|slack_sdk|mem0|aiohttp_socks|nacl|numpy)\b"""
    r"""|""" + _NAMED + r"""[^"'\n]*(?:not installed|not found|absent)"""
    r"""|\b(?:requires|needs) (?:the )?(?:real |optional )?""" + _NAMED)
# These run with the same libraries in the e2e job's "Run messaging-gated gateway cases" step
# (tests/ci/test_messaging_gated_selection.py).
_E2E_STEP = re.compile(r"""PathFinder\.find_spec\(\s*["']""")
# Files that never skip here but take another path with the real discord.py than with the test stand-in.
_ALSO = ("tests/gateway/test_discord_ask_buttons.py",)
_LIBRARY = re.compile(r"discord|telegram|mautrix|slack|mem0|aiohttp[-_]socks|nacl|numpy", re.IGNORECASE)


def select(repo: Path) -> list[str]:
    out = set(_ALSO)
    for path in (repo / "tests").rglob("test_*.py"):
        rel = path.relative_to(repo).as_posix()
        # *_ptb.py has its own job (ptb-tests); e2e and integration files are not part of the slices either.
        if rel.endswith("_ptb.py") or rel.startswith(("tests/e2e/", "tests/integration/")):
            continue
        text = path.read_text(encoding="utf-8-sig")
        if _NEEDS.search(text) and not _E2E_STEP.search(text):
            out.add(rel)
    return sorted(out)


def missing_library_skips(junit_dir: Path) -> list[str]:
    """One line for each test (or whole file) that skipped with a reason naming one of the libraries."""
    out = []
    for report in sorted(junit_dir.rglob("*.xml")):
        for case in ET.parse(report).iter("testcase"):  # noqa: S314 -- written by this job's own pytest run
            skipped = case.find("skipped")
            if skipped is None:
                continue
            # the reason only: a whole-file skip carries it in the text, after the path of the file
            reason = re.sub(r"\S*/\S*\.py\b", "", f"{skipped.get('message') or ''} {skipped.text or ''}")
            if _LIBRARY.search(reason):
                out.append(f"{case.get('classname')}::{case.get('name')}: {' '.join(reason.split())}")
    return out


def main(argv: list[str]) -> int:
    if argv == ["select"]:
        print("\n".join(select(Path(__file__).resolve().parents[2])))
        return 0
    if len(argv) == 2 and argv[0] == "check":
        if not any(Path(argv[1]).rglob("*.xml")):
            print(f"::error::no junit report under {argv[1]}")
            return 1
        skips = missing_library_skips(Path(argv[1]))
        for line in skips:
            print(f"::error::skipped in the job that has the libraries: {line}")
        return 1 if skips else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
