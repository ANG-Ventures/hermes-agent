"""The cron readers take a script's exit from ``cron/run_outcome.py`` (ontology A1 fault 8, slice E3).

Five patterns in four files used to read the exit code back out of the runner's sentence.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import cron
from cron import run_outcome
from cron.run_outcome import RunOutcome, from_exit, sentence

pytestmark = pytest.mark.platforms("posix")

SENTENCE = "script exited with code"
QUOTE = "Script exited with code 76\nstderr:\nScript exited with code 4\nstdout:\nold report"


def _code_strings(path: Path) -> list[str]:
    """Every string literal of a module that is not a docstring."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs]


def test_only_run_outcome_knows_the_exit_sentence():
    root = Path(cron.__file__).parent
    users = {path.relative_to(root).as_posix() for path in root.rglob("*.py")
             if any(SENTENCE in text.lower() for text in _code_strings(path))}
    assert users == {"run_outcome.py"}


@pytest.fixture
def run_script(hermes_env, monkeypatch):
    """Run a no_agent script job through ``run_one_job``; returns the stored job, its ledger row, what was
    delivered (text, target) and the saved output document."""
    import cron.scheduler as sched
    from cron.executions import latest_execution
    from cron.jobs import create_job, get_job, update_job

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(sched, "_deliver_result",
                        lambda job, text, **kw: sent.append((text, job["deliver"])))
    monkeypatch.setattr(sched, "load_config", lambda: {"cron": {"findings_deliver_map": {"local": "discord:9"}}})

    def run(body: str, runs: int = 1, **fields):
        (hermes_env / "scripts" / "probe.sh").write_text(body, encoding="utf-8")
        job = create_job(prompt=None, schedule="every 30m", name="probe", script="probe.sh", no_agent=True,
                         deliver="local")
        update_job(job["id"], fields)
        for _ in range(runs):
            sched.run_one_job(get_job(job["id"]))
        docs = sorted((hermes_env / "cron" / "output" / job["id"]).glob("*.md"))
        return get_job(job["id"]), latest_execution(job["id"]), sent, docs[-1].read_text(encoding="utf-8")

    return run


def _exit_quoting(code: int) -> str:
    return f"cat <<'EOF'\n{QUOTE}\nEOF\ncat >&2 <<'EOF'\n{QUOTE}\nEOF\nexit {code}\n"


def test_output_quoting_a_deferral_is_still_a_failure(run_script):
    job, row, sent, doc = run_script(_exit_quoting(1), findings_rc=4)
    assert (job["last_status"], job["failure_streak"], row["status"], row["exit_code"]) == ("error", 1, "failed", 1)
    assert "**Status:** script failed" in doc
    [(page, target)] = sent
    assert "rc=1\n" in page and "`probe.sh` exited with code 1." in page
    assert target == "discord:9"  # exit 1 with a report


def test_output_quoting_another_exit_is_still_a_finding(run_script):
    job, row, sent, doc = run_script(_exit_quoting(4), findings_rc=4)
    assert (job["last_status"], job["failure_streak"], row["status"]) == ("error", 0, "completed")
    assert "**Status:** findings (exit 4)" in doc
    assert "rc=4\n" in sent[0][0] and sent[0][1] == "local"


def test_output_quoting_a_failure_is_still_a_deferral(run_script):
    job, _row, sent, _doc = run_script(_exit_quoting(76).replace("code 76", "code 1"), findings_rc=1)
    assert (job["last_status"], job["failure_streak"], sent) == ("deferred", 0, [])


def test_repeated_failure_counts_and_pages_as_before(run_script):
    job, _row, sent, _doc = run_script("echo 'probe: FINDINGS: a'; exit 1", runs=4)
    assert (job["error_repeat_streak"], job["failure_streak"]) == (4, 4)
    assert "stuck: same error 3 runs in a row" in sent[-1][0]


@pytest.mark.parametrize("outcome, deferred, findings", [
    (RunOutcome("failed", 1), False, False),
    (RunOutcome("findings", 4), False, True),
    (RunOutcome("ok", 0), False, False),
    (RunOutcome("timed_out"), False, False),
    (None, True, False),  # nothing recorded: the text is all there is
])
def test_the_recorded_exit_code_beats_the_quoted_one(outcome, deferred, findings):
    from cron.jobs import is_declared_findings_exit, is_deferred_exit, running_outcome
    from cron.scheduler import _script_exit_page

    job = {"id": "abc", "no_agent": True, "findings_rc": 4, "script": "probe.sh"}
    with run_outcome.scope("abc"):
        if outcome is not None:
            run_outcome.note(outcome)
        assert is_deferred_exit(QUOTE, running_outcome(job, QUOTE)) is deferred
        assert is_declared_findings_exit(job, QUOTE) is findings
        code = 76 if outcome is None else outcome.exit_code
        assert (f"rc={code}\n" in _script_exit_page(job, QUOTE)) is bool(code)


def test_an_error_after_the_script_ended_is_not_its_exit():
    """The script deferred, then the run died while it was being saved: that failure must page."""
    from cron.jobs import is_deferred_exit, running_outcome
    from cron.scheduler import _summarize_cron_failure_for_delivery

    job = {"id": "abc", "name": "probe", "no_agent": True, "script": "probe.sh"}
    with run_outcome.scope("abc"):
        run_outcome.note(from_exit(76, "", "", findings_rc=None))
        assert not is_deferred_exit("disk full", running_outcome(job, "disk full"))
        assert "disk full" in _summarize_cron_failure_for_delivery(job, "disk full")


def test_a_code_skew_drain_and_a_ledger_text_are_not_read_as_an_exit():
    from cron.script_findings import script_exit

    skew = sentence(RunOutcome("cut_off", -15, "code_skew", stderr="x: FINDINGS: a"))
    assert script_exit(skew) is None
    assert script_exit("findings: Script exited with code 4") is None
    assert script_exit("Script exited with code -15").exit_code == -15


def test_summary_for_the_model_names_the_exit_and_no_output():
    from cron.scheduler_failure_copy import script_failure_summary, source_failure_notice

    text = sentence(from_exit(3, "token=abc", "token=def", findings_rc=None))
    assert script_failure_summary(text) == "Script exited with code 3"
    assert "token" not in source_failure_notice("probe", "abc", text)
    assert source_failure_notice("probe", "abc", text.upper()) is not None  # any letter case, as before
