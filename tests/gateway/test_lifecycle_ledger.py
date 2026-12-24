"""Tests for gateway.lifecycle_ledger — unclean-shutdown detection (NS-608).

The ledger is a tiny sentinel state machine:
``record_startup`` claims ``state/gateway.lifecycle.json`` as
``phase=running``; every exit path calls ``mark_exited``; the next boot's
``record_startup``/``detect_unclean_exit`` reports a still-``running``
sentinel from a dead process as an unclean death (SIGKILL / OOM / VM loss)
and enriches the report with the last heartbeat's memory sample.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from gateway.lifecycle_ledger import (
    detect_unclean_exit,
    get_lifecycle_sentinel_path,
    mark_exited,
    read_last_teardown_seconds,
    read_prior_exit_label,
    record_startup,
    record_teardown_timing,
    sample_memory,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DEAD_PID = 2 ** 22 + 12345  # beyond default pid_max on Linux; never alive


def _write_sentinel(home: Path, payload: dict) -> Path:
    path = get_lifecycle_sentinel_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read_sentinel(home: Path) -> dict:
    return json.loads(get_lifecycle_sentinel_path(home).read_text(encoding="utf-8"))


def _exit_diag_records(home: Path) -> list[dict]:
    path = home / "logs" / "gateway-exit-diag.log"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# sample_memory
# ---------------------------------------------------------------------------


@pytest.mark.platforms("linux")  # /proc is Linux-only
def test_sample_memory_has_expected_keys_on_linux() -> None:
    sample = sample_memory()
    assert sample.get("rss_kib", 0) > 0
    assert sample.get("mem_total_kib", 0) > 0
    assert "mem_available_kib" in sample


# ---------------------------------------------------------------------------
# Teardown timing
# ---------------------------------------------------------------------------


def test_teardown_timing_round_trips_and_reaches_exit_diag(tmp_path: Path) -> None:
    assert read_last_teardown_seconds(tmp_path) is None

    record_teardown_timing(
        18.25,
        total_shutdown_seconds=48.5,
        drain_seconds=30.0,
        budgeted=True,
        home=tmp_path,
    )

    assert read_last_teardown_seconds(tmp_path) == 18.25
    records = _exit_diag_records(tmp_path)
    assert records[-1]["tag"] == "gateway.shutdown_teardown_timing"
    assert records[-1]["teardown_seconds"] == 18.25
    assert records[-1]["total_shutdown_seconds"] == 48.5


def test_unbudgeted_teardown_is_diagnosed_but_never_becomes_the_reserve(
    tmp_path: Path,
) -> None:
    """An unconstrained stop's teardown must not size the next drain.

    ``hermes gateway stop`` / Ctrl+C / a foreground run have no supervisor
    deadline, so their post-drain work can legitimately run far longer
    than any launchd budget. Persisting that as the teardown reserve
    drives the next SIGTERM's drain to zero and drops in-flight sessions
    with no drain at all. The sample is still written for diagnostics.
    """
    record_teardown_timing(
        95.0,
        total_shutdown_seconds=120.0,
        drain_seconds=25.0,
        budgeted=False,
        home=tmp_path,
    )

    assert read_last_teardown_seconds(tmp_path) is None
    records = _exit_diag_records(tmp_path)
    assert records[-1]["teardown_seconds"] == 95.0
    assert records[-1]["budgeted"] is False


def test_unbudgeted_stop_does_not_clobber_the_last_actionable_sample(
    tmp_path: Path,
) -> None:
    """A manual stop between two SIGTERMs must not erase the reserve.

    The reserve file is a single slot. Writing an unbudgeted sample into
    it makes ``read_last_teardown_seconds`` return None — so a recorded
    40s launchd teardown is lost and the next SIGTERM reserves the 15s
    default instead, leaving post-drain persistence to run past
    ExitTimeOut and be SIGKILLed. Unbudgeted samples belong in the
    exit-diag log only.
    """
    from gateway.lifecycle_ledger import get_teardown_timing_path

    record_teardown_timing(
        40.0,
        total_shutdown_seconds=75.0,
        drain_seconds=35.0,
        budgeted=True,
        home=tmp_path,
    )
    assert read_last_teardown_seconds(tmp_path) == 40.0

    record_teardown_timing(
        95.0,
        total_shutdown_seconds=120.0,
        drain_seconds=25.0,
        budgeted=False,
        home=tmp_path,
    )

    # The budgeted measurement survives the unbudgeted stop...
    assert read_last_teardown_seconds(tmp_path) == 40.0
    assert json.loads(get_teardown_timing_path(tmp_path).read_text())[
        "teardown_seconds"
    ] == 40.0
    # ...and the unbudgeted sample is still diagnosed.
    diag = _exit_diag_records(tmp_path)
    assert [r["teardown_seconds"] for r in diag] == [40.0, 95.0]
    assert diag[-1]["budgeted"] is False


def test_oversized_budgeted_teardown_is_rejected_against_the_live_ceiling(
    tmp_path: Path,
) -> None:
    """FleetReview P1 #3: a large *finite* sample must not zero the drain.

    The inf/nan guard only covered values no measurement can produce. A
    slow-but-real teardown (wedged adapter, slow SQLite checkpoint) writes
    a large finite number; at clamp 60 a 55s reserve drives the drain to
    0.0 — every in-flight session dropped with no drain — and if that stop
    hard-exits before recording a new sample the file stays poisoned for
    every later shutdown.
    """
    from gateway.lifecycle_ledger import get_teardown_timing_path
    from gateway.restart import (
        resolve_launchd_capped_drain,
        resolve_max_actionable_teardown_reserve_s,
    )

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": 55.0, "budgeted": True}))

    ceiling = resolve_max_actionable_teardown_reserve_s(60.0)
    assert ceiling == 50.0

    # Unbounded read still sees the poisoned value...
    assert read_last_teardown_seconds(tmp_path) == 55.0
    # Bounded read (what the gateway uses at boot) rejects it.
    assert read_last_teardown_seconds(tmp_path, max_seconds=ceiling) is None
    assert (
        resolve_launchd_capped_drain(
            50.0,
            60.0,
            last_teardown_s=read_last_teardown_seconds(tmp_path, max_seconds=ceiling),
        )
        == 35.0
    )
    # ...and the resolver bounds it too, so even an unfiltered sample
    # reaching the arithmetic (e.g. off a runner attribute) cannot zero
    # the drain. Both layers, because the read is not the only path in.
    assert resolve_launchd_capped_drain(50.0, 60.0, last_teardown_s=55.0) == 35.0


def test_sample_exactly_at_the_ceiling_is_rejected(tmp_path: Path) -> None:
    """The bound is inclusive: at the ceiling the drain is exactly zero.

    ``value > max_seconds`` let a sample equal to the ceiling through, and
    that is precisely the value that drives the drain to 0.0 — a real 50s
    budgeted teardown under the 60s clamp would drop every in-flight
    session with no drain at all.
    """
    from gateway.lifecycle_ledger import get_teardown_timing_path
    from gateway.restart import (
        resolve_launchd_capped_drain,
        resolve_max_actionable_teardown_reserve_s,
    )

    ceiling = resolve_max_actionable_teardown_reserve_s(60.0)
    assert ceiling == 50.0
    assert ceiling is not None

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": ceiling, "budgeted": True}))

    assert read_last_teardown_seconds(tmp_path, max_seconds=ceiling) is None
    assert resolve_launchd_capped_drain(50.0, 60.0, last_teardown_s=ceiling) == 35.0
    # Just below the ceiling is still honoured — the bound is not a blanket
    # rejection of large samples.
    path.write_text(
        json.dumps({"teardown_seconds": ceiling - 1.0, "budgeted": True})
    )
    assert read_last_teardown_seconds(tmp_path, max_seconds=ceiling) == 49.0


def test_poisoned_reserve_does_not_survive_the_next_successful_stop(
    tmp_path: Path,
) -> None:
    """The poisoned value must be replaced by the next real measurement."""
    from gateway.lifecycle_ledger import get_teardown_timing_path
    from gateway.restart import resolve_max_actionable_teardown_reserve_s

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": 55.0, "budgeted": True}))

    ceiling = resolve_max_actionable_teardown_reserve_s(60.0)
    assert read_last_teardown_seconds(tmp_path, max_seconds=ceiling) is None

    record_teardown_timing(
        12.0,
        total_shutdown_seconds=40.0,
        drain_seconds=28.0,
        budgeted=True,
        home=tmp_path,
    )

    assert read_last_teardown_seconds(tmp_path, max_seconds=ceiling) == 12.0


def test_no_launchd_budget_means_no_teardown_ceiling() -> None:
    """Off launchd there is no SIGKILL to race, so no ceiling applies."""
    from gateway.restart import resolve_max_actionable_teardown_reserve_s

    assert resolve_max_actionable_teardown_reserve_s(None) is None
    assert resolve_max_actionable_teardown_reserve_s(0.0) is None
    assert resolve_max_actionable_teardown_reserve_s("nope") is None  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_non_finite_persisted_teardown_is_rejected(tmp_path: Path, bad: str) -> None:
    """A corrupt file must not become an unbounded teardown reserve.

    ``inf`` passes a bare ``>= 0.0`` check, and the reserve flows straight
    into the next shutdown's drain budget — an unbounded reserve silently
    drives that budget to zero. Exercised through the real file path, not
    the parameter, because the file is what feeds the live value.
    """
    from gateway.lifecycle_ledger import get_teardown_timing_path

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": float(bad), "budgeted": True}))

    assert read_last_teardown_seconds(tmp_path) is None


def test_finite_persisted_teardown_still_survives_the_guard(tmp_path: Path) -> None:
    from gateway.lifecycle_ledger import get_teardown_timing_path

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": 22.0, "budgeted": True}))

    assert read_last_teardown_seconds(tmp_path) == 22.0
    # Well under the clamp-60 ceiling, so bounding does not reject it.
    assert read_last_teardown_seconds(tmp_path, max_seconds=50.0) == 22.0


def test_legacy_record_without_budgeted_field_is_not_trusted(tmp_path: Path) -> None:
    """Pre-existing files carry no provenance, so they cannot be trusted.

    A record written before ``budgeted`` existed may have come from an
    unconstrained stop. Treating it as budgeted would reintroduce exactly
    the poisoning this guard closes, so it degrades to "no measurement".
    """
    from gateway.lifecycle_ledger import get_teardown_timing_path

    path = get_teardown_timing_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"teardown_seconds": 22.0}))

    assert read_last_teardown_seconds(tmp_path) is None


# ---------------------------------------------------------------------------
# First boot / clean lifecycle
# ---------------------------------------------------------------------------


def test_first_boot_reports_nothing_and_claims_sentinel(tmp_path: Path) -> None:
    assert record_startup(home=tmp_path) is None
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running"
    assert sentinel["pid"] == os.getpid()
    assert "start_time" in sentinel


def test_clean_exit_then_boot_reports_nothing(tmp_path: Path) -> None:
    record_startup(home=tmp_path)
    mark_exited(0, reason="graceful_shutdown", home=tmp_path)

    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "exited"
    assert sentinel["exit_code"] == 0
    assert sentinel["exit_reason"] == "graceful_shutdown"

    assert record_startup(home=tmp_path) is None
    assert _exit_diag_records(tmp_path) == []


# ---------------------------------------------------------------------------
# Unclean-death detection
# ---------------------------------------------------------------------------


def test_record_startup_persists_unclean_report_and_reclaims(tmp_path: Path) -> None:
    _write_sentinel(tmp_path, {
        "phase": "running",
        "pid": _DEAD_PID,
        "start_time": 1000.0,
        "started_at": "2026-07-11T04:30:00+00:00",
    })

    evidence = record_startup(home=tmp_path)
    assert evidence is not None

    records = _exit_diag_records(tmp_path)
    assert len(records) == 1
    assert records[0]["tag"] == "gateway.previous_unclean_exit"
    assert records[0]["prior_pid"] == _DEAD_PID
    assert records[0]["pid"] == os.getpid()

    # Sentinel reclaimed for the new life.
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running"
    assert sentinel["pid"] == os.getpid()




def test_record_startup_carries_unclean_flags_onto_new_sentinel(
    tmp_path: Path,
) -> None:
    """The unclean-death verdict must survive on the reclaimed sentinel so
    /api/status can surface "restarted after (suspected) OOM" (NS-656)."""
    _write_sentinel(tmp_path, {
        "phase": "running",
        "pid": _DEAD_PID,
        "start_time": 1000.0,
        "started_at": "2026-07-11T04:30:00+00:00",
    })
    # Last heartbeat shows near-exhausted memory → suspected OOM.
    from gateway.shutdown_watchdog import get_loop_heartbeat_path

    hb_path = get_loop_heartbeat_path(tmp_path)
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_path.write_text(json.dumps({
        "pid": _DEAD_PID,
        "updated_at": "2026-07-11T05:00:00+00:00",
        "mem": {"mem_total_kib": 1024 * 1024, "mem_available_kib": 20 * 1024},
    }), encoding="utf-8")

    evidence = record_startup(home=tmp_path)
    assert evidence is not None
    assert evidence.get("suspected_oom") is True

    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running"
    assert sentinel["prior_unclean_exit"] is True
    assert sentinel["prior_suspected_oom"] is True


def test_record_startup_clean_boot_has_no_prior_flags(tmp_path: Path) -> None:
    _write_sentinel(tmp_path, {
        "phase": "exited",
        "pid": _DEAD_PID,
        "exit_code": 0,
        "exit_reason": "graceful_shutdown",
    })
    assert record_startup(home=tmp_path) is None
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running"
    assert "prior_unclean_exit" not in sentinel
    assert "prior_suspected_oom" not in sentinel


# ---------------------------------------------------------------------------
# Takeover ownership guard on mark_exited
# ---------------------------------------------------------------------------


def test_mark_exited_leaves_pid_none_sentinel_alone(tmp_path: Path) -> None:
    """A sentinel with pid=None has unknown ownership — mark_exited must not
    clobber it with a clean-exit claim it cannot prove is its own."""
    _write_sentinel(tmp_path, {"phase": "running", "pid": None, "start_time": 2000.0})
    mark_exited(0, reason="graceful_shutdown", home=tmp_path)
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running"
    assert sentinel["pid"] is None


# ---------------------------------------------------------------------------
# read_prior_exit_label (container-boot annotation)
# ---------------------------------------------------------------------------


def test_prior_exit_label_survives_corrupt_sentinel(tmp_path: Path) -> None:
    path = get_lifecycle_sentinel_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("garbage", encoding="utf-8")
    assert read_prior_exit_label(tmp_path) == "unknown"


def test_sentinel_carries_process_birth_through_exit(tmp_path: Path, monkeypatch) -> None:
    """The running sentinel stamps the process ``create_time`` (psutil birth, not the later ledger
    claim) and the exited sentinel keeps it, so the Windows start attestation can match a clean
    exit by incarnation, not by reusable PID (#110020)."""
    monkeypatch.setattr("hermes_cli.process_identity._process_create_time", lambda pid=None: 1234.5)
    record_startup(home=tmp_path)
    running = json.loads(get_lifecycle_sentinel_path(tmp_path).read_text(encoding="utf-8"))
    assert running["create_time"] == 1234.5
    mark_exited(0, reason="graceful_shutdown", home=tmp_path)
    exited = json.loads(get_lifecycle_sentinel_path(tmp_path).read_text(encoding="utf-8"))
    assert exited["phase"] == "exited"
    assert (exited["start_time"], exited["create_time"]) == (running["start_time"], 1234.5)


def test_replace_handover_is_not_a_death_and_pid_reuse_is(tmp_path: Path, monkeypatch) -> None:
    """The live-owner guard compares the sentinel's psutil ``create_time`` with the live PID's
    (same producer, epoch seconds). The ledger's ``start_time`` (claim time) is never compared
    with ``get_process_start_time`` (proc ticks / centiseconds): that comparison could not match,
    so a ``--replace`` handover was reported as an unclean death."""
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: True)
    monkeypatch.setattr("hermes_cli.process_identity._process_create_time", lambda pid=None: 5000.0)
    live = {"phase": "running", "pid": 4242, "start_time": 5003.7, "started_at": "x"}

    _write_sentinel(tmp_path, {**live, "create_time": 5000.0})
    assert detect_unclean_exit(home=tmp_path) is None  # same incarnation still alive: handover

    _write_sentinel(tmp_path, {**live, "create_time": 4000.0})
    assert detect_unclean_exit(home=tmp_path) is not None  # PID reused by another process: death

    # Pre-stamp sentinel (no create_time): the owner was born before it claimed; a reuser after.
    _write_sentinel(tmp_path, live)  # birth 5000.0 <= claim 5003.7 → owner
    assert detect_unclean_exit(home=tmp_path) is None
    _write_sentinel(tmp_path, {**live, "start_time": 4000.0})  # born after the claim → reuser → death
    assert detect_unclean_exit(home=tmp_path) is not None



# ---------------------------------------------------------------------------
# PSI reader and watchdog exits carried to the next boot (#148527)
# ---------------------------------------------------------------------------

def _psi_root(tmp_path: Path, memory: str, io: str | None) -> Path:
    root = tmp_path / "pressure"
    root.mkdir()
    (root / "memory").write_text(memory, encoding="utf-8")
    if io is not None:
        (root / "io").write_text(io, encoding="utf-8")
    return root


@pytest.mark.parametrize(("memory", "io", "expected"), [
    pytest.param(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=41.00 avg60=30.12 avg300=10.00 total=123\n",
        "some avg10=90.00 avg60=80.00 avg300=50.00 total=999\nfull avg10=83.00 avg60=70.50 avg300=40.00 total=888\n",
        {"memory": {"some_avg10": 0.0, "some_avg60": 0.0, "full_avg10": 41.0, "full_avg60": 30.12},
         "io": {"some_avg10": 90.0, "some_avg60": 80.0, "full_avg10": 83.0, "full_avg60": 70.5}},
        id="under-pressure"),
])
def test_sample_pressure_stall_parses_kernel_format(tmp_path: Path, memory: str, io: str, expected: dict) -> None:
    from gateway.lifecycle_ledger import sample_pressure_stall

    assert sample_pressure_stall(_psi_root(tmp_path, memory, io)) == expected


def test_sample_pressure_stall_degrades_without_raising(tmp_path: Path) -> None:
    from gateway.lifecycle_ledger import sample_pressure_stall

    assert sample_pressure_stall(tmp_path / "no-such-dir") == {}  # off Linux / PSI disabled
    root = _psi_root(tmp_path, "full avg10=banana avg60=1.00\n", None)
    assert sample_pressure_stall(root) == {}  # unparsable memory file, missing io file
    (root / "io").write_text("\nsome avg10=5.00 avg60=4.00 avg300=1.00 total=7\n", encoding="utf-8")
    assert sample_pressure_stall(root) == {"io": {"some_avg10": 5.0, "some_avg60": 4.0}}


@pytest.mark.platforms("linux")
def test_sample_pressure_stall_reads_this_hosts_psi() -> None:
    from gateway.lifecycle_ledger import sample_pressure_stall

    try:
        Path("/proc/pressure/memory").read_text(encoding="utf-8")
    except OSError:
        pytest.skip("kernel without PSI, or PSI disabled for this container")
    sample = sample_pressure_stall()
    assert set(sample["memory"]) >= {"some_avg10", "full_avg10"}


def test_mark_exited_stamps_host_memory_pressure_only_when_given(tmp_path: Path) -> None:
    record_startup(home=tmp_path)
    mark_exited(75, reason="loop_liveness_watchdog", home=tmp_path, host_memory_pressure="critical")
    assert _read_sentinel(tmp_path)["host_memory_pressure"] == "critical"

    record_startup(home=tmp_path)
    mark_exited(0, reason="graceful_shutdown", home=tmp_path)
    assert "host_memory_pressure" not in _read_sentinel(tmp_path)


def test_record_startup_carries_a_watchdog_exit_forward(tmp_path: Path) -> None:
    _write_sentinel(tmp_path, {
        "phase": "exited", "pid": _DEAD_PID, "exit_code": 75, "exit_reason": "loop_liveness_watchdog",
        "exited_at": "2026-11-03T09:18:00+00:00", "host_memory_pressure": "critical",
    })

    assert record_startup(home=tmp_path) is None  # not an unclean death: no integrity scan

    sentinel = _read_sentinel(tmp_path)
    assert sentinel["phase"] == "running" and sentinel["pid"] == os.getpid()
    assert sentinel["prior_exit_reason"] == "loop_liveness_watchdog"
    assert sentinel["prior_host_memory_pressure"] == "critical"
    assert "prior_unclean_exit" not in sentinel
    [record] = _exit_diag_records(tmp_path)
    assert record["tag"] == "gateway.previous_watchdog_exit"
    assert record["prior_pid"] == _DEAD_PID
    assert record["prior_exit_code"] == 75
    assert record["prior_exit_reason"] == "loop_liveness_watchdog"
    assert record["prior_host_memory_pressure"] == "critical"


def test_record_startup_carries_watchdog_exit_without_pressure(tmp_path: Path) -> None:
    _write_sentinel(tmp_path, {"phase": "exited", "pid": _DEAD_PID, "exit_code": 1,
                               "exit_reason": "shutdown_watchdog"})
    record_startup(home=tmp_path)
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["prior_exit_reason"] == "shutdown_watchdog"
    assert "prior_host_memory_pressure" not in sentinel
    assert [r["tag"] for r in _exit_diag_records(tmp_path)] == ["gateway.previous_watchdog_exit"]


def test_record_startup_graceful_exit_carries_no_exit_reason(tmp_path: Path) -> None:
    _write_sentinel(tmp_path, {"phase": "exited", "pid": _DEAD_PID, "exit_code": 0,
                               "exit_reason": "graceful_shutdown", "host_memory_pressure": "critical"})
    record_startup(home=tmp_path)
    sentinel = _read_sentinel(tmp_path)
    # Fork: every recorded exit is carried forward for the boot resume notice; readers of a watchdog
    # exit filter on ``is_watchdog_exit_reason``.
    assert sentinel["prior_exit_reason"] == "graceful_shutdown"
    assert "prior_host_memory_pressure" not in sentinel
    assert _exit_diag_records(tmp_path) == []


def test_record_startup_unclean_death_does_not_read_as_a_watchdog_exit(tmp_path: Path) -> None:
    # A still-running sentinel from a dead pid keeps the existing unclean path, even if it
    # somehow carries a watchdog reason.
    _write_sentinel(tmp_path, {"phase": "running", "pid": _DEAD_PID, "start_time": 1000.0,
                               "started_at": "2026-07-11T04:30:00+00:00",
                               "exit_reason": "loop_liveness_watchdog"})
    assert record_startup(home=tmp_path) is not None
    sentinel = _read_sentinel(tmp_path)
    assert sentinel["prior_unclean_exit"] is True
    assert "prior_exit_reason" not in sentinel
    assert [r["tag"] for r in _exit_diag_records(tmp_path)] == ["gateway.previous_unclean_exit"]


def test_record_startup_ignores_a_watchdog_reason_without_an_exited_phase(tmp_path: Path) -> None:
    # Only a completed exit stamp (phase=exited) proves the watchdog ran its exit path.
    _write_sentinel(tmp_path, {"pid": _DEAD_PID, "exit_code": 75, "exit_reason": "loop_liveness_watchdog"})
    record_startup(home=tmp_path)
    assert "prior_exit_reason" not in _read_sentinel(tmp_path)
    assert _exit_diag_records(tmp_path) == []
