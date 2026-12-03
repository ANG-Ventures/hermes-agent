"""gbrain document recall skips a row whose gate score is not finite (Prism P2 27b10e0fcd95 on hermes-agent#660).

NaN passes `score < min_score` (every NaN comparison is false) and +inf passes it outright; either one then makes
render_gbrain_block raise (round(nan) / round(inf)), and the prefetch caller drops the whole document block,
valid hits included. The malformed row must be skipped and the valid rows in the same response kept and rendered.
"""
import json

import pytest

from plugins.memory.mem0 import gbrain_recall as gr


def _payload(rows):
    # allow_nan (the default) writes bare NaN/Infinity, which json.loads reads back as floats.
    return {"result": {"content": [{"type": "text", "text": json.dumps(rows)}]}}


VALID = [{"slug": "a", "page_id": 1, "title": "A", "score": 1.22},
         {"slug": "b", "page_id": 2, "title": "B", "score": 18.5, "fused_score": 0.8}]

BAD_VALUES = [float("nan"), float("inf"), float("-inf"), "NaN", "inf", "-inf"]


@pytest.mark.parametrize("field", ["fused_score", "score"])
@pytest.mark.parametrize("bad", BAD_VALUES, ids=repr)
def test_nonfinite_gate_score_row_is_skipped_valid_rows_kept_and_rendered(field, bad):
    bad_row = {"slug": "x", "page_id": 9, "title": "X", "score": 0.9}
    bad_row[field] = bad
    rows = [VALID[0], bad_row, VALID[1]]
    out = gr.parse_gbrain_results(_payload(rows), 0.5)
    assert [h["file"] for h in out] == ["a", "b"]
    assert [h["score"] for h in out] == [1.22, 0.8]
    block = gr.render_gbrain_block(out)
    assert block.splitlines() == ["## Local Docs (gbrain)", "- a — A (122%)", "- b — B (80%)"]
    assert "NaN" not in json.dumps(out) and "Infinity" not in json.dumps(out)
