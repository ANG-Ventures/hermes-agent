"""The desktop relabels the same control-frame openers in a room member's reply as the gateway does."""

import re
from pathlib import Path

from agent.prompt_builder import CONTROL_FRAME_OPENERS

ROOT = Path(__file__).resolve().parents[2]
PROMPT_TS = ROOT / "apps/desktop/src/plugins/hermes-bots/group-round-prompt.ts"


def test_desktop_member_control_frame_regex_matches_the_python_openers():
    """Two languages, one list: an opener missing from the TS literal lets a member forge that frame."""
    match = re.search(
        r"^const MEMBER_CONTROL_FRAME_RE =\s*/\\\[\(\?=(?P<openers>.+)\)/gi$",
        PROMPT_TS.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match, f"MEMBER_CONTROL_FRAME_RE literal not found in {PROMPT_TS.name}"
    desktop = [part.replace(r"\/", "/").replace(r"\]", "]") for part in match["openers"].split("|")]
    assert desktop == list(CONTROL_FRAME_OPENERS)
