#!/usr/bin/env python3
"""Run the census tests: the tests that walk the source and fail on code nobody registered (t_67334ae3).

Each test below reads every module of a package (or every ``kanban_db_*`` / ``run_*`` sibling) and is red when a
function, a writer, a call site or a config key is not in its list, or goes round the one function it must go through.
The code that trips it is new code somewhere else, so the author runs their own tests and ``scripts/check``, both green,
and main turns red. It did three times on 2026-12-30 (#2408, #2420, #2427). ``scripts/check`` runs this file as ``census``.

A new test of that kind gets a row in ``GROUPS`` when its own call takes under 10 s; the pin-writer test takes 25 s and is
here because it is one of the three; the card-mask one takes 25 to 35 s and is here because three PRs in a row missed a writer. Too slow for a check before each push, measured 2026-12-30 (call or fixture seconds):
test_no_network_reachable_from_loop 113, test_every_function_scoped_first_party_import_is_preloaded 74,
test_no_atomic_write_on_loop_platform_plugins 64, test_no_atomic_write_reachable_from_loop 62,
test_every_aiagent_construction_site_has_a_hook_registering_host 57,
test_every_latch_site_is_found_and_no_reservation_refusal_reaches_it 44,
test_codex_account_id_parser_is_single_sourced 24. The test suite runs those.

The tests import the runtime, so they need an interpreter with the test dependencies: the activated test environment,
``HERMES_PYTHON``, the one running this file, or a pool host's worker test venv. With none of them this exits 1 and says
so: a check that did not run is not a pass. pytest is started here and not through ``scripts/run_tests.sh``, which would
provision an environment for each snapshot the push hook makes.

One line per red test, its message as ``note:`` lines, then one line per name in that message, and when the message counts
a site's calls, one line with the site for each call after the first, or for each call off its baseline. ``scripts/prepush-lints.py``
compares the lines that are not notes with the merge-base's: a second offender in a test main already has red is a new
line, and fixing one of two is only a line less.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_CLI = "tests/hermes_cli/test_"
_GATEWAY = "tests/gateway/test_"
# One pytest process each, side by side, dealt out so that none takes longer than the pin-writer test.
GROUPS: tuple[tuple[str, ...], ...] = (
    (_CLI + "kanban_placement_block.py::test_pin_body_is_the_only_dispatcher_code_that_writes_a_host_pin",),
    (
        _CLI + "kanban_home_session.py::test_every_status_writer_goes_through_the_guard",
        _CLI + "kanban_home_session.py::test_every_cli_verb_reaching_a_guarded_writer_binds_the_actor",
        _CLI + "kanban_home_session.py::test_every_tool_reaching_a_guarded_writer_binds_the_actor",
        _CLI + "kanban_callsite_map.py::test_kanban_callsite_map_is_current",
        _CLI + "kanban_config_keys.py::test_every_kanban_key_read_is_declared",
        _CLI + "kanban_config_keys.py::test_dispatch_load_gate_subkeys_are_declared",
        _CLI + "kanban_browser_capability_split.py::test_no_gate_reads_the_static_host_rows_directly",
        _CLI + "kanban_goal_mode.py::test_goal_handoff_predicate_is_defined_exactly_once",
        _CLI + "kanban_no_global_pointer.py::test_no_runtime_module_names_the_board_env_key",
        _CLI + "kanban_pr_status_kinds.py::test_no_reader_of_commit_statuses_skips_the_rule",
        _CLI + "kanban_requires_inherit.py::test_every_task_insert_goes_through_the_checked_path",
    ),
    (
        _CLI + "kanban_survivor.py::test_workspace_deletion_has_one_choke_point",
        _CLI + "untracked_board_connect_lint.py::test_no_new_untracked_sqlite_connect_in_board_modules",
        _CLI + "capability_gap.py::test_one_emitter_and_four_hook_sites",
        _CLI + "config_read_guard.py::test_no_raw_config_yaml_reads_outside_owner_modules",
    ),
    (
        _GATEWAY + "env_write_sites.py::test_ac17_every_gateway_env_write_is_allowlisted",
        _GATEWAY + "person_first_stop_hold_matrix.py::test_rowI4_only_queue_mgmt_assigns_the_inflight_mark",
        _GATEWAY + "gateway_queue_mgmt.py::test_every_scope_clear_call_site_reason_is_classified",
        _GATEWAY + "kanban_wake_kill.py::test_open_claim_has_one_writer",
        _GATEWAY + "turn_lease_flush_window.py::test_r2_every_raw_generation_bump_records_the_invalidation_watermark",
        _GATEWAY + "whatsapp_optin_gate.py::test_no_synthetic_is_connected_caller_bypasses_the_probe",
    ),
    (_GATEWAY + "person_words.py::test_every_writer_of_a_persons_words_goes_through_the_card_mask",),
    (
        _GATEWAY + "wake_kind_producer_contract.py::test_every_gateway_wake_producer_names_its_kind",
        _GATEWAY + "no_agent_construction_on_event_loop.py::test_one_hop_session_store_calls_on_loop_only_shrink",
        _GATEWAY + "no_sync_fs_walk_on_loop.py::test_single_file_reads_on_loop_do_not_grow",
        _GATEWAY + "restart_failure_counts_rmw.py::test_no_function_hand_rolls_the_counts_read_modify_write",
        _GATEWAY + "steer_inbound_record.py::test_every_steer_row_writer_passes_the_record_source",
        _GATEWAY + "no_gateway_session_env_writes.py::test_no_gateway_session_env_writes",
        _GATEWAY + "session_key_producer_contract.py::test_platform_adapters_channel_literals_are_allowlisted",
    ),
)
_TIMEOUT_S = 600  # limit-reason: 20 times the slowest group on a loaded pool host; a hang ends as a red, not a stuck push
_NOTE_LINES = 25  # limit-reason: a stale call-site map prints the diff of the whole map after the line that says what to do
# A quoted word, or one with a separator in it: code, a path. Or how many calls the name before it has:
# ``(('a.py', 'f'), 3)``, ``a.py f (x3)``, ``'count': 3``. With ``, baseline x1`` the finding is how far off that it is.
_NAME_OR_COUNT = re.compile(r"(?:'count': |\(x|\), )(?P<count>\d+)\b(?:, baseline x(?P<baseline>\d+))?|'[^'\s]+'|[\w./:-]*\w[_./:]\w[\w./:-]*")
_OPENS_LIST = re.compile(r"'([^'\s]+)': \[$")  # in pytest's diff of a map: the function whose calls the next lines give
_WORD = re.compile(r"[^\s'\"()\[\]{},]+")
_MAX_CALLS = 100  # limit-reason: the call-site map's highest count is 8; a time or a size read as a count prints no more
# The check hands its snapshot's git settings to every guard; a test that runs git in a directory of its own must not
# inherit them. With the caller's HERMES_HOME, importing the gateway swaps the test packages for those of the runtime
# installed there, which have no PyYAML; without one tests/conftest.py makes a home.
_CALLERS_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "PYTEST_ADDOPTS", "HERMES_HOME")


def test_python() -> str | None:
    """The first interpreter that has the test dependencies.

    ruamel.yaml is asked for by name, tests/conftest.py needs it: a pool host's own python3 can have the other two alone.
    """
    worker = Path.home() / ".hermes-worker" / "test-venv" / "bin" / "python"
    for path in (os.environ.get("__HERMES_TEST_PYTHON"), os.environ.get("HERMES_PYTHON"), sys.executable, str(worker)):
        if path and os.access(path, os.X_OK) and subprocess.run(
                [path, "-c", "import pytest, yaml, ruamel.yaml"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                check=False).returncode == 0:
            return path
    return None


def _message(bad: ET.Element) -> str:
    """A failure's whole message, from the ``E`` lines of its report: pytest 9.2 cuts the ``message`` attribute short."""
    said = [line[1:] for line in (bad.text or "").splitlines() if re.match(r"E\s", line)]
    return textwrap.dedent("\n".join(said)) or bad.get("message") or bad.text or ""


def _notes(text: str) -> list[str]:
    lines = [line for line in text.splitlines() if line.strip()]
    more = [f"note:   ... {len(lines) - _NOTE_LINES} more lines"] if len(lines) > _NOTE_LINES else []
    return [f"note:   {line}" for line in lines[:_NOTE_LINES]] + more


def _mentions(lines: list[str]) -> Counter:
    """How often *lines* give each name, and each counted site once per call after its first. Line numbers are not counts.

    A site is the words between the last ``: `` or count on its line and its own count: two sites can end in the same name.
    In a list of a printed map every name has the list's key before it: two functions can call the same one.
    """
    found: Counter = Counter()
    name = key = ""
    for line in lines:
        start = 0
        if line.lstrip().startswith("]"):
            key = ""
        for match in _NAME_OR_COUNT.finditer(line):
            if match["count"] is None:
                name = key + match[0].strip("'")
                found[name] += 1
                continue
            site = " ".join(_WORD.findall(line[start:match.start()].rpartition(": ")[2])) or name
            if match["baseline"] is None:
                found[site] += max(0, min(int(match["count"]), _MAX_CALLS) - 1)
            elif off := int(match["count"]) - int(match["baseline"]):
                # A baseline too high is a finding too, and there one more call is a step nearer to it.
                found[f"{site} {'over' if off > 0 else 'under'} baseline"] += min(abs(off), _MAX_CALLS)
            start = match.end()
        if opens := _OPENS_LIST.search(line):
            key = f"{opens[1]} "
    return found


def _names(text: str) -> list[str]:
    """The names a failure's message gives, once per mention: the author's own words, and what pytest's diff adds or drops.

    pytest's ``assert <left> == <right>`` line and the rest of its diff hold the registered names too.
    """
    lines = [line.strip() for line in text.splitlines()]
    start = next((i for i, line in enumerate(lines) if line.removeprefix("AssertionError: ").startswith("assert ")), len(lines))
    diff = lines[next((i for i, line in enumerate(lines) if line.startswith("Full diff:")), len(lines)):]
    # Each side of the diff whole, so that a count that changed finds its name in an unchanged line.
    said, more, less = map(_mentions, (
        lines[:start], *([line.removeprefix(side) for line in diff if not line.startswith((other, "?"))]
                         for side, other in (("+", "-"), ("-", "+")))))
    # The diff of a nested value prints a moved line on both sides: only what one side has more often is a finding.
    return sorted((said + (more - less) + (less - more)).elements())


def run_group(python: str, tests: tuple[str, ...], root: Path = ROOT) -> list[str]:
    """The report lines of one pytest process; none when every test passed."""
    env = {k: v for k, v in os.environ.items() if k not in _CALLERS_ENV}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", TZ="UTC")
    with tempfile.TemporaryDirectory(prefix="hermes-census-") as tmp:
        report = Path(tmp) / "report.xml"
        try:
            done = subprocess.run(
                [python, "-m", "pytest", "-vv", "-p", "no:cacheprovider", f"--junitxml={report}", *tests], cwd=root, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", timeout=_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            return [f"{name}: no result, stopped at the time limit" for name in tests]
        if done.returncode == 0:
            return []
        out: list[str] = []
        for case in ET.parse(report).iter("testcase") if report.is_file() else ():
            for bad in (*case.findall("failure"), *case.findall("error")):
                where = case.get("classname", "").replace(".", "/")
                name = f"{where}::{case.get('name')}" if where else case.get("name")
                message = _message(bad)
                out += [f"{name}: red", *_notes(message), *(f"{case.get('name')}: {found}" for found in _names(message))]
        # A test that was renamed, or a pytest that never got to run one, leaves no failed case.
        return out or [f"{tests[0]} and {len(tests) - 1} more: pytest exited {done.returncode} with no failed test",
                       *_notes("\n".join(done.stdout.splitlines()[-_NOTE_LINES:]))]


def main() -> int:
    start = time.monotonic()
    python = test_python()
    if python is None:
        print("census tests did not run: no Python with pytest, PyYAML and ruamel.yaml here. `source ./activate`, or name one in"
              " HERMES_PYTHON, then: python scripts/check --only census")
        return 1
    with ThreadPoolExecutor(max_workers=len(GROUPS)) as pool:
        lines = [line for found in pool.map(lambda tests: run_group(python, tests), GROUPS) for line in found]
    print("\n".join([*lines, f"note: {sum(map(len, GROUPS))} census tests, {time.monotonic() - start:.0f} s"]))
    return 1 if lines else 0


if __name__ == "__main__":
    raise SystemExit(main())
