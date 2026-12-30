"""Proof for t_c066af23, never merged: a file that hangs every time must turn its slice red."""

import time

import pytest


def test_before_the_hang():
    pass


@pytest.mark.slow_test(3000, reason="hangs on purpose")
def test_hangs():
    time.sleep(2900)
