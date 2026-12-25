"""The messaging-library CI job runs the tests the ordinary slices skip, and a skip there for a missing library is red."""

from __future__ import annotations

from pathlib import Path

import pytest

import hermes_yaml as yaml
from scripts.ci import messaging_lane

_REPO = Path(__file__).resolve().parents[2]


def test_the_job_picks_up_a_test_that_needs_a_library_and_leaves_the_others_to_their_jobs(tmp_path):
    needs = 'import pytest\npytest.importorskip("{}")\n'
    files = {
        "tests/gateway/test_new.py": needs.format("discord"),
        "tests/x/test_mem.py": needs.format("mem0"),
        "tests/x/test_reason.py": 'import pytest\npytest.skip("python-telegram-bot not installed")\n',
        "tests/x/test_plain.py": "def test_a():\n    pass\n",
        "tests/x/test_real_ptb.py": needs.format("telegram"),
        "tests/e2e/test_e2e.py": needs.format("telegram"),
        "tests/gateway/test_e2e_step.py": 'PathFinder.find_spec("telegram")  # python-telegram-bot not installed\n',
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert set(messaging_lane.select(tmp_path)) - set(messaging_lane._ALSO) == {
        "tests/gateway/test_new.py", "tests/x/test_mem.py", "tests/x/test_reason.py"}


@pytest.mark.parametrize("reason", [
    "discord.py not installed", "python-telegram-bot not installed", "PyNaCl not installed", "mautrix not installed",
    "numpy is a lazy voice dependency, absent in hermetic CI", "slack-bolt not installed", "slack_bolt not found",
    "slack_sdk not installed", "slack-sdk not installed", "mem0 not installed", "mem0ai not installed",
    "aiohttp-socks not installed", "aiohttp_socks not installed", "requires discord.py",
    "needs the real python-telegram-bot",
])
def test_a_skip_reason_naming_a_library_selects_the_file_and_is_red_in_the_job(tmp_path, reason):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_x.py").write_text(f'import pytest\npytest.skip("{reason}")\n', encoding="utf-8")
    assert "tests/test_x.py" in messaging_lane.select(tmp_path)
    (tmp_path / "a.xml").write_text(
        f'<testsuite><testcase classname="tests.x" name="test_a"><skipped message="{reason}"/></testcase></testsuite>',
        encoding="utf-8")
    assert messaging_lane.missing_library_skips(tmp_path)


def test_every_file_the_job_names_exists():
    assert [f for f in messaging_lane.select(_REPO) if not (_REPO / f).is_file()] == []


@pytest.mark.parametrize("skipped, red", [
    ('<skipped message="could not import &apos;mem0&apos;: No module named &apos;mem0&apos;"/>', True),
    # a whole-file skip: pytest puts the reason in the text
    ("<skipped message=\"collection skipped\">('/w/tests/x.py', 9, 'Skipped: discord.py not installed')</skipped>", True),
    ('<skipped message="discord.py/PyNaCl not installed"/>', True),
    ('<skipped message="platforms(windows); host is linux">/w/tests/test_discord_x.py:3: other</skipped>', False),
    ("", False),
])
def test_a_skip_for_a_missing_library_fails_the_job(tmp_path, capsys, skipped, red):
    (tmp_path / "a.xml").write_text(
        f'<testsuites><testsuite><testcase classname="tests.x" name="test_a">{skipped}</testcase></testsuite></testsuites>',
        encoding="utf-8")
    assert messaging_lane.main(["check", str(tmp_path)]) == int(red)
    assert ("tests.x::test_a" in capsys.readouterr().out) is red


def test_no_report_at_all_fails_the_job(tmp_path):
    assert messaging_lane.main(["check", str(tmp_path)]) == 1


def test_the_e2e_job_runs_the_e2e_files_this_job_leaves_out_with_the_libraries():
    steps = yaml.safe_load((_REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["e2e"]["steps"]
    extras = next(s["with"]["extras"] for s in steps if "setup-pm" in s.get("uses", ""))
    assert "messaging" in yaml.safe_load(extras)
    run = next(s for s in steps if "find tests/e2e -name 'test_*.py'" in s.get("run", ""))
    # tests/e2e/core/platforms/_sdk.py: with this set, a missing library fails there instead of skipping
    assert run["env"]["HERMES_E2E_REQUIRE_TUI"] == "1"


def test_the_job_installs_the_libraries_and_is_required():
    jobs = yaml.safe_load((_REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]
    extras = next(s["with"]["extras"] for s in jobs["messaging-tests"]["steps"] if "setup-pm" in s.get("uses", ""))
    assert {"messaging", "matrix", "mem0", "audio-io"} <= set(yaml.safe_load(extras))
    aggregator = next(job for job in jobs.values() if job.get("name") == "Tests complete")
    assert "messaging-tests" in aggregator["needs"]
    assert any("needs.messaging-tests.result" in str(s.get("env")) for s in aggregator["steps"])
