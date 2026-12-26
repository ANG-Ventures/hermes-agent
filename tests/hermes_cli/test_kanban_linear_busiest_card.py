"""The busiest card of a board, 1,795 attributed comments, enrolls through the real CLI (t_eb9d3edf)."""
import sys

import pytest

from tests.hermes_cli.linear_busiest_card import _SLOW, _check_busiest_card

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@_SLOW
def test_busiest_card_enrolls_and_retry_is_read_only(tmp_path, monkeypatch, all_assignees_spawnable):
    _check_busiest_card(tmp_path, monkeypatch, 1795, attributed=True)
