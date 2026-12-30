"""``utils.gil.short_switch_interval``: threads change over faster while a caller is inside (t_28214568).

A dispatcher tick in a busy gateway used 27 s of CPU in 400 s of wall: each of its thousands of short file and
database calls gives the GIL up and waits a switch interval per busy thread to get it back.
"""

from __future__ import annotations

import sys

import pytest

from utils.gil import SHORT_SWITCH_INTERVAL_S, short_switch_interval


@pytest.fixture
def interval():
    before = sys.getswitchinterval()
    sys.setswitchinterval(0.005)
    yield 0.005
    sys.setswitchinterval(before)


def test_the_interval_is_short_inside_and_back_afterwards(interval):
    with short_switch_interval():
        assert sys.getswitchinterval() == pytest.approx(SHORT_SWITCH_INTERVAL_S)
    assert sys.getswitchinterval() == pytest.approx(interval)


def test_it_is_back_after_a_raise(interval):
    with pytest.raises(RuntimeError), short_switch_interval():
        raise RuntimeError("a tick that raised")
    assert sys.getswitchinterval() == pytest.approx(interval)


def test_two_callers_that_overlap_keep_it_short_until_the_last_one_leaves(interval):
    """A dispatcher tick and an MCP discovery overlap on two threads: the one that ends first must not put the long
    interval back under the other, and the one that ends last must not leave the short one behind."""
    tick, discovery = short_switch_interval(), short_switch_interval()
    tick.__enter__()
    discovery.__enter__()
    tick.__exit__(None, None, None)
    assert sys.getswitchinterval() == pytest.approx(SHORT_SWITCH_INTERVAL_S)
    discovery.__exit__(None, None, None)
    assert sys.getswitchinterval() == pytest.approx(interval)


def test_an_interval_already_shorter_is_left_alone():
    before = sys.getswitchinterval()
    sys.setswitchinterval(0.0001)
    try:
        with short_switch_interval():
            assert sys.getswitchinterval() == pytest.approx(0.0001)
        assert sys.getswitchinterval() == pytest.approx(0.0001)
    finally:
        sys.setswitchinterval(before)
