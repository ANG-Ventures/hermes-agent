"""lint.yml's blocking steps and scripts/check's list cannot drift apart (scripts/ci/check_lint_parity.py)."""

from __future__ import annotations

import pytest

from scripts.ci import check_lint_parity as parity

_TEXT = (parity.ROOT / parity.WORKFLOW).read_text(encoding="utf-8")
_RUFF = "        run: ruff check --config pyproject.toml .\n"
_IDENTIFIER = "        run: python scripts/check_identifier_key_compare.py\n"


@pytest.fixture
def check():
    return parity.load_check()


def test_the_checkout_has_no_difference(check):
    assert parity.findings(_TEXT, check) == []


def test_a_ci_guard_without_a_row_is_named(check):
    del check._CI_ELSEWHERE["identifier-key"]
    check._CHECKS = tuple(name for name in check._CHECKS if name != "identifier-key")
    (found,) = parity.findings(_TEXT, check)
    assert "check_identifier_key_compare.py, which scripts/check does not" in found


@pytest.mark.parametrize("old, new, expected", [
    # the step is gone, or no longer blocks: the row here has nothing to mirror
    (_IDENTIFIER, "        run: ruff check\n", ["identifier-key"]),
    (_RUFF, _IDENTIFIER, ["runs 'ruff'"]),
    ("&& 'footguns,", "&& '", ["runs 'footguns'"]),
    (_IDENTIFIER, _IDENTIFIER + "        continue-on-error: true\n", ["identifier-key"]),
    # a step this lint cannot read is a finding, never a pass
    (_IDENTIFIER, _IDENTIFIER + "\n      - name: New guard\n        run: node scripts/new.mjs\n", ["'New guard' blocks"]),
    (_IDENTIFIER, _IDENTIFIER + "\n      - uses: ./.github/actions/new-guard\n", ["new-guard' blocks"]),
    # a second command in a step this lint can otherwise read is judged on its own
    (_IDENTIFIER, _IDENTIFIER.replace("\n", " && node scripts/new.mjs\n"), ["'node scripts/new.mjs' judges"]),
    (_IDENTIFIER, _IDENTIFIER.replace("\n", "; python scripts/new_guard.py\n"), ["runs scripts/new_guard.py"]),
    (_RUFF, _RUFF.replace("\n", " || python -m new_guard\n"), ["'python -m new_guard' judges"]),
    ("          python scripts/check_kanban_board_access.py \"$@\"\n",
     "          python scripts/check_kanban_board_access.py \"$@\"\n          if ! make guard; then false; fi\n",
     ["'make guard' judges", "'false' judges"]),
    (_IDENTIFIER, _IDENTIFIER.replace("run: ", "run: echo $(node new.mjs) && "), ["'echo $(node new.mjs)' judges"]),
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


def test_a_check_ci_runs_in_another_workflow_is_named_when_that_step_goes(check, monkeypatch):
    monkeypatch.setitem(parity.ELSEWHERE, "shebangs", (parity.WORKFLOW, "run: python3 scripts/check_bash_shebangs.py"))
    (found,) = parity.findings(_TEXT, check)
    assert "'shebangs'" in found
