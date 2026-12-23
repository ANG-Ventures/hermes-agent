"""pytest plugin for ``hermes_parity canary-lane``: record exact per-item outcomes.

Loaded with ``-p scripts.hermes_parity.canary_plugin --canary-report PATH``. A junit file loses the
nodeid (classname is ambiguous between a module and a class), so the lane reads this report instead:
the final collected item list plus one row per runtest phase.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

_STATE: dict = {"collected": [], "reports": [], "errors": [], "collect_skips": [], "usage_errors": [],
                "sqlite": sqlite3.sqlite_version_info}


def pytest_addoption(parser):
    parser.addoption("--canary-report", default=None, help="write per-item canary outcomes to this JSON file")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection(session):
    try:
        return (yield)
    except pytest.UsageError as exc:   # an id that is not there, or a hook that refused the run (both exit 4)
        _STATE["usage_errors"] += [str(arg) for arg in exc.args]
        raise


def pytest_collection_finish(session):
    _STATE["collected"] = [item.nodeid for item in session.items]


def _skip_reason(report) -> str:
    longrepr = report.longrepr
    return str(longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else longrepr)[-600:]


def pytest_collectreport(report):
    if report.failed:
        _STATE["errors"].append({"nodeid": report.nodeid, "longrepr": str(report.longrepr)[-600:]})
    elif report.skipped:   # a module-level skip / importorskip: its tests never become items
        _STATE["collect_skips"].append({"nodeid": report.nodeid, "reason": _skip_reason(report)})


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    marks = list(item.iter_markers("xfail"))
    in_body = call.excinfo is not None and isinstance(call.excinfo.value, pytest.xfail.Exception)
    report.canary_strict = bool(marks) and all(m.kwargs.get("strict") for m in marks) and not in_body
    return report


def pytest_runtest_logreport(report):
    reason = ""
    if report.skipped:
        reason = _skip_reason(report)
    elif report.failed:
        reason = str(report.longrepr)[-3000:]
    _STATE["reports"].append({
        "nodeid": report.nodeid,
        "when": report.when,
        "outcome": report.outcome,
        "xfail": hasattr(report, "wasxfail"),
        "strict": getattr(report, "canary_strict", False),
        "reason": reason,
    })


def pytest_sessionfinish(session, exitstatus):
    path = session.config.getoption("--canary-report")
    if path:
        Path(path).write_text(json.dumps(_STATE), encoding="utf-8")
