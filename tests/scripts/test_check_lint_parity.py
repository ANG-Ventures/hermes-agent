"""lint.yml's blocking steps and scripts/check's list cannot drift apart (scripts/ci/check_lint_parity.py)."""

from __future__ import annotations

import pytest

from scripts.ci import check_lint_parity as parity

_TEXT = (parity.ROOT / parity.WORKFLOW).read_text(encoding="utf-8")
_IDENTIFIER = "        run: python scripts/check_identifier_key_compare.py\n"


@pytest.fixture
def check():
    return parity.load_check()


def test_the_checkout_has_no_difference(check):
    assert parity.findings(_TEXT, check) == []


def test_a_ci_guard_without_a_row_is_named(check):
    del check._CI_ELSEWHERE["identifier-key"]
    (found,) = parity.findings(_TEXT, check)
    assert "check_identifier_key_compare.py, which scripts/check does not" in found


@pytest.mark.parametrize("old, new, expected", [
    # the step is gone, or no longer blocks: the row here has nothing to mirror
    (_IDENTIFIER, "        run: ruff check\n", ["identifier-key"]),
    (_IDENTIFIER, _IDENTIFIER + "        continue-on-error: true\n", ["identifier-key"]),
    # a step this lint cannot read is a finding, never a pass
    (_IDENTIFIER, _IDENTIFIER + "\n      - name: New guard\n        run: node scripts/new.mjs\n", ["'New guard' blocks"]),
    (_IDENTIFIER, _IDENTIFIER + "\n      - uses: ./.github/actions/new-guard\n", ["new-guard' blocks"]),
    # a check name lint.yml passes to --only that does not exist
    ("&& 'footguns,", "&& 'footgunz,", ["'footgunz'"]),
    # CI runs a self-test that the local run would skip
    (_IDENTIFIER, _IDENTIFIER.replace("run: ", "run: python scripts/check_identifier_key_compare.py --selftest && "),
     ["set selftest=True on 'identifier-key'"]),
    ("      - name: Checkout code\n", "      - name: Get the code\n", ["'Get the code' blocks", "'Checkout code'"]),
    ("    steps:\n", "    stepz:\n", ["no blocking step found"]),
])
def test_each_way_to_drift_is_red(check, old, new, expected):
    assert _TEXT.count(old) == 1
    found = "\n".join(parity.findings(_TEXT.replace(old, new), check))
    assert all(part in found for part in expected), found
