"""``vision_analyze`` called with a file-path alias reaches its handler: the required-argument check must not
refuse it first (#314)."""
import pytest

import tools.vision_tools  # noqa: F401 -- registers the tool
from tools.arg_validation import check_tool_args
from tools.registry import registry


@pytest.mark.parametrize("alias", ["path", "image_path", "file_path"])
def test_alias_call_is_not_refused_for_a_missing_image_url(alias):
    refusal, unknown, _ = check_tool_args(registry.get_entry("vision_analyze"), {alias: "/tmp/shot.png", "question": "?"})
    assert refusal is None and unknown == []


def test_call_with_no_image_is_still_refused():
    refusal, _, _ = check_tool_args(registry.get_entry("vision_analyze"), {"question": "?"})
    assert refusal is not None and "image_url" in refusal
