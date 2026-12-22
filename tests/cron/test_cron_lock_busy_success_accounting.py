"""A busy tick lock is an attempt, not progress (t_bff84107).

``tick()`` reports ``TickOutcome.LOCK_BUSY`` and returns 0 when another writer holds the home's
``.tick.lock``. The ticker loops treated any return as a clean tick, so a wedged lock holder with
competing writers kept ``ticker_last_success`` fresh and cleared ``ticker_last_error`` while no job
could fire: ``hermes cron status`` said healthy and the deadman metric
(``hermes.cron.scheduler.last_success_age_seconds``) stayed near zero.

These run the REAL ``cron.scheduler.tick`` against REAL ``flock`` contention on synthetic homes: a
child process wedges ``.tick.lock`` and several provider threads compete for it. Assertions read the
production readers (``_print_ticker_health``, ``build_cron_health_snapshot``), not the writer.
"""
import contextlib
import io
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

pytestmark = pytest.mark.skipif(fcntl is None, reason="flock semantics are POSIX-only")

_STALE_S = 10_000.0  # far past the 200 s reader freshness bound
_PRIOR_ERROR = "RuntimeError: prior tick failure t_bff84107"


def _wait_until(predicate, timeout=20.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _make_home(root: Path, name: str) -> Path:
    home = root / name
    (home / "cron").mkdir(parents=True)
    return home


def _seed_stale_markers(home: Path) -> None:
    """A home whose last success is long past and whose last tick failed."""
    cron = home / "cron"
    (cron / "ticker_last_success").write_text(str(time.time() - _STALE_S))
    (cron / "ticker_last_error").write_text(f"{time.time() - _STALE_S}\n{_PRIOR_ERROR}\n")


@contextlib.contextmanager
def _wedged_lock(home: Path, lock_name: str = ".tick.lock"):
    """A separate process holds ``home/cron/<lock_name>`` (flock LOCK_EX) until the block exits."""
    script = textwrap.dedent(
        """
        import fcntl, sys
        fd = open(sys.argv[1], "w")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("locked", flush=True)
        sys.stdin.read()
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(home / "cron" / lock_name)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def _reader_view(home: Path) -> dict:
    """What `hermes cron status` and the deadman metric say about ``home``."""
    from agent.monitoring.cron_health import build_cron_health_snapshot
    from cron.jobs import get_ticker_last_error, get_ticker_success_age
    from cron.scheduler_provider import _profile_cron_scope
    from hermes_cli.cron import _print_ticker_health

    with _profile_cron_scope(home):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _print_ticker_health([4242])
        metrics = {m.name: m.value for m in build_cron_health_snapshot().metrics}
        return {
            "status": buf.getvalue(),
            "healthy": "cron jobs will fire automatically" in buf.getvalue(),
            "success_age": get_ticker_success_age(),
            "deadman_age": metrics.get("hermes.cron.scheduler.last_success_age_seconds"),
            "heartbeat_age": metrics.get("hermes.cron.scheduler.heartbeat_age_seconds"),
            "error": get_ticker_last_error(),
            "unconfirmed": metrics.get("hermes.cron.scheduler.success_unconfirmed"),
        }


class _TickCounter:
    """Wraps the real tick; counts calls per home (the active profile scope)."""

    def __init__(self):
        from cron import scheduler

        self._real = scheduler.tick
        self.calls: dict = {}
        self._lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        from hermes_constants import get_hermes_home

        key = str(Path(get_hermes_home()).resolve())
        try:
            return self._real(*args, **kwargs)
        finally:
            with self._lock:
                self.calls[key] = self.calls.get(key, 0) + 1

    def count(self, home: Path) -> int:
        with self._lock:
            return self.calls.get(str(home.resolve()), 0)


@contextlib.contextmanager
def _running(n_writers: int, **start_kwargs):
    """``n_writers`` InProcessCronScheduler threads ticking the same homes (interval 0)."""
    from cron.scheduler_provider import InProcessCronScheduler

    stop = threading.Event()
    threads = [
        threading.Thread(target=InProcessCronScheduler().start, args=(stop,),
                         kwargs={"interval": 0, **start_kwargs}, daemon=True)
        for _ in range(n_writers)
    ]
    for t in threads:
        t.start()
    try:
        yield
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in threads), "a ticker thread did not stop"


@pytest.fixture
def counter():
    c = _TickCounter()
    with patch("cron.scheduler.tick", side_effect=c):
        yield c


def _assert_busy_home_not_healthy(home: Path) -> None:
    view = _reader_view(home)
    assert view["heartbeat_age"] is not None and view["heartbeat_age"] < 60, view
    assert view["success_age"] is not None and view["success_age"] > _STALE_S - 60, view
    assert view["deadman_age"] is not None and view["deadman_age"] > _STALE_S - 60, view
    assert view["error"] == _PRIOR_ERROR, view
    assert not view["healthy"], view["status"]
    assert "no tick has" in view["status"], view["status"]


def _assert_recovered(home: Path) -> None:
    view = _reader_view(home)
    assert view["success_age"] is not None and view["success_age"] < 60, view
    assert view["deadman_age"] is not None and view["deadman_age"] < 60, view
    assert view["error"] is None, view
    assert view["unconfirmed"] == 0, view
    assert view["healthy"], view["status"]


# ── multiplex (gateway shape): wedged holder, competing writers, unrelated home ───────────────


@pytest.mark.parametrize("delegate", [False, True], ids=["all-lane", "delegated-agent-lane"])
def test_multiplex_wedged_lock_competing_writers_keeps_home_unhealthy(
        tmp_path, counter, delegate):
    wedged = _make_home(tmp_path, "wedged")
    other = _make_home(tmp_path, "other")
    _seed_stale_markers(wedged)
    _seed_stale_markers(other)
    homes = [("wedged", wedged), ("other", other)]

    with patch("cron.lanes.delegate", return_value=delegate), \
            patch("cron.lanes.record_gateway_script_outcome"):
        with _wedged_lock(wedged) as holder:
            with _running(5, profile_homes=homes, delegate_script_lane=True):
                # Six writers on .tick.lock: the wedged holder plus five tickers.
                assert _wait_until(lambda: counter.count(wedged) >= 30 and counter.count(other) >= 30)
            assert holder.poll() is None, "the holder must still hold the lock"
            _assert_busy_home_not_healthy(wedged)
            # Unrelated home: some writer is admitted every cycle, so it reads healthy.
            _assert_recovered(other)

        # Holder released: the next admitted (zero-job) tick is progress and clears the error.
        before = counter.count(wedged)
        with _running(1, profile_homes=homes, delegate_script_lane=True):
            assert _wait_until(lambda: counter.count(wedged) >= before + 3)
    _assert_recovered(wedged)


# ── single-profile loop (legacy gateway / desktop shape) ──────────────────────────────────────


@pytest.mark.parametrize("delegate_script_lane,delegate", [
    (False, False), (True, False), (True, True),
], ids=["plain", "delegation-off", "delegated-agent-lane"])
def test_single_loop_wedged_lock_keeps_home_unhealthy(
        tmp_path, monkeypatch, counter, delegate_script_lane, delegate):
    home = _make_home(tmp_path, "single")
    _seed_stale_markers(home)
    monkeypatch.setenv("HERMES_HOME", str(home))

    with patch("cron.lanes.delegate", return_value=delegate), \
            patch("cron.lanes.record_gateway_script_outcome"), \
            patch("cron.scheduler_ownership.register_ticked_homes"):
        with _wedged_lock(home):
            with _running(3, delegate_script_lane=delegate_script_lane):
                assert _wait_until(lambda: counter.count(home) >= 30)
            _assert_busy_home_not_healthy(home)

        before = counter.count(home)
        with _running(1, delegate_script_lane=delegate_script_lane):
            assert _wait_until(lambda: counter.count(home) >= before + 3)
    _assert_recovered(home)


def test_single_loop_script_lock_busy_still_admits_agent_lane(tmp_path, monkeypatch, counter):
    """Only ``.tick-script.lock`` busy: an "all" tick narrows to the agent lane and is ADMITTED,
    so it is progress (no change to the narrowing rule)."""
    home = _make_home(tmp_path, "narrowed")
    _seed_stale_markers(home)
    monkeypatch.setenv("HERMES_HOME", str(home))

    with patch("cron.scheduler_ownership.register_ticked_homes"):
        with _wedged_lock(home, ".tick-script.lock"):
            with _running(1):
                assert _wait_until(lambda: counter.count(home) >= 3)
    _assert_recovered(home)


# ── outcome plumbing: each reported outcome, exceptions, ticks without the report contract ───


def _fake_tick(outcome=None, raise_after=None):
    def fake(*_args, report=None, **_kwargs):
        if outcome is not None and report is not None:
            report(outcome)
        if raise_after is not None:
            raise raise_after
        return 0
    return fake


def _beats(tick, **start_kwargs):
    from cron.scheduler_provider import InProcessCronScheduler

    beats, cleared, errors = [], [], []
    stop = threading.Event()
    with patch("cron.scheduler.tick", side_effect=tick), \
            patch("cron.jobs.record_ticker_heartbeat",
                  side_effect=lambda success=False: beats.append(success)), \
            patch("cron.jobs.clear_ticker_error", side_effect=lambda: cleared.append(1)), \
            patch("cron.jobs.record_ticker_error", side_effect=errors.append):
        t = threading.Thread(target=InProcessCronScheduler().start, args=(stop,),
                             kwargs={"interval": 0, **start_kwargs}, daemon=True)
        t.start()
        try:
            assert _wait_until(lambda: len(beats) >= 6)
        finally:  # never leave a ticker running past the patches
            stop.set()
            t.join(timeout=10)
    assert not t.is_alive()
    return beats[1:], cleared, errors  # beats[0] is the startup heartbeat


def _non_admitted():
    from cron.lanes import TickOutcome

    return [o for o in TickOutcome if o is not TickOutcome.ADMITTED]


@pytest.mark.parametrize("outcome_name", [
    "LOCK_BUSY", "STORE_UNWRITABLE", "REFUSED_RETIREMENT", "ESTOP", "DISPATCH_PAUSED", "SHUTTING_DOWN",
    "ADMISSION_HOLD",
])
@pytest.mark.parametrize("multiplex", [False, True], ids=["single", "multiplex"])
def test_non_admitted_outcome_beats_without_success(tmp_path, outcome_name, multiplex):
    from cron.lanes import TickOutcome

    assert {o.name for o in _non_admitted()} == {
        "LOCK_BUSY", "STORE_UNWRITABLE", "REFUSED_RETIREMENT", "ESTOP", "DISPATCH_PAUSED", "SHUTTING_DOWN",
        "ADMISSION_HOLD"}, "a new TickOutcome needs a success-accounting decision"
    kw = {"profile_homes": [("p", _make_home(tmp_path, "p"))]} if multiplex else {}
    beats, cleared, errors = _beats(_fake_tick(TickOutcome[outcome_name]), **kw)
    assert beats and not any(beats), beats
    assert not cleared and not errors


@pytest.mark.parametrize("multiplex", [False, True], ids=["single", "multiplex"])
def test_admitted_zero_job_tick_is_success(tmp_path, multiplex):
    from cron.lanes import TickOutcome

    kw = {"profile_homes": [("p", _make_home(tmp_path, "p"))]} if multiplex else {}
    beats, cleared, _errors = _beats(_fake_tick(TickOutcome.ADMITTED), **kw)
    assert beats and all(beats), beats
    assert cleared


@pytest.mark.parametrize("multiplex", [False, True], ids=["single", "multiplex"])
def test_admitted_then_raised_is_failure(tmp_path, multiplex):
    from cron.lanes import TickOutcome

    kw = {"profile_homes": [("p", _make_home(tmp_path, "p"))]} if multiplex else {}
    beats, cleared, errors = _beats(
        _fake_tick(TickOutcome.ADMITTED, raise_after=RuntimeError("boom after scan")), **kw)
    assert beats and not any(beats), beats
    assert not cleared
    assert errors and "boom after scan" in errors[0]


@pytest.mark.parametrize("multiplex", [False, True], ids=["single", "multiplex"])
def test_tick_without_report_is_not_success(tmp_path, multiplex):
    """``tick()`` reports one outcome per return; a return with no report is not proof of
    admission, so it beats without success and keeps the error."""
    kw = {"profile_homes": [("p", _make_home(tmp_path, "p"))]} if multiplex else {}
    beats, cleared, errors = _beats(_fake_tick(None), **kw)
    assert beats and not any(beats), beats
    assert not cleared and not errors


def test_multiplex_success_is_per_home(tmp_path):
    """One home LOCK_BUSY, the other ADMITTED in the same cycle: only the admitted home's success
    marker moves. Admission is read from that home's own report, never shared state."""
    from cron.lanes import TickOutcome
    from cron.scheduler_provider import InProcessCronScheduler
    from hermes_constants import get_hermes_home

    busy = _make_home(tmp_path, "busy")
    ok = _make_home(tmp_path, "ok")
    _seed_stale_markers(busy)
    _seed_stale_markers(ok)

    def tick(*_a, report=None, **_k):
        here = Path(get_hermes_home()).resolve()
        report(TickOutcome.LOCK_BUSY if here == busy.resolve() else TickOutcome.ADMITTED)
        return 0

    calls = []
    stop = threading.Event()

    def counting(*a, **k):
        calls.append(1)
        return tick(*a, **k)

    with patch("cron.scheduler.tick", side_effect=counting):
        t = threading.Thread(target=InProcessCronScheduler().start, args=(stop,),
                             kwargs={"interval": 0,
                                     "profile_homes": [("busy", busy), ("ok", ok)]},
                             daemon=True)
        t.start()
        try:
            assert _wait_until(lambda: len(calls) >= 10)
        finally:
            stop.set()
            t.join(timeout=10)
    assert not t.is_alive()
    _assert_busy_home_not_healthy(busy)
    _assert_recovered(ok)


def test_gateway_drain_skip_beats_without_success(tmp_path):
    """Gateway draining (``can_dispatch`` false): no tick ran, so no success, error kept; the
    loop still beats."""
    beats, cleared, errors = _beats(_fake_tick(None), can_dispatch=lambda: False)
    assert beats and not any(beats), beats
    assert not cleared and not errors


# ── fresh, unseeded home: the lock is held before the first tick ever runs ──────────────────


def _assert_unconfirmed(home: Path) -> None:
    """Heartbeat fresh, no success and no error on disk: never healthy, never a failure, and no
    age or error made up for it."""
    view = _reader_view(home)
    assert view["heartbeat_age"] is not None and view["heartbeat_age"] < 60, view
    assert view["success_age"] is None and view["deadman_age"] is None, view
    assert view["error"] is None, view
    assert view["unconfirmed"] == 1, view
    assert not view["healthy"], view["status"]
    assert "UNCONFIRMED" in view["status"], view["status"]
    assert "Last tick error" not in view["status"], view["status"]


@pytest.mark.parametrize("loop", ["single", "multiplex"])
def test_fresh_home_locked_before_first_tick_reads_unconfirmed_until_release(
        tmp_path, monkeypatch, counter, loop):
    home = _make_home(tmp_path, "fresh")
    assert not any((home / "cron").iterdir()), "no seeded markers"
    kw = {"profile_homes": [("fresh", home)]} if loop == "multiplex" else {}
    if loop == "single":
        monkeypatch.setenv("HERMES_HOME", str(home))

    with patch("cron.scheduler_ownership.register_ticked_homes"):
        with _wedged_lock(home) as holder:
            # Before any tick: no heartbeat, so neither reader claims anything (normal startup).
            view = _reader_view(home)
            assert view["heartbeat_age"] is None and view["unconfirmed"] is None, view
            assert not view["healthy"], view["status"]
            with _running(3, **kw):
                assert _wait_until(lambda: counter.count(home) >= 20)
            assert holder.poll() is None
            _assert_unconfirmed(home)

        before = counter.count(home)
        with _running(1, **kw):
            assert _wait_until(lambda: counter.count(home) >= before + 3)
    _assert_recovered(home)


def test_estop_reads_paused_not_failure_and_prior_error_keeps_precedence(
        tmp_path, monkeypatch, counter):
    """`hermes pause` (real ESTOP sentinel, real tick): not success, shown as PAUSED, not as a
    failure. A recorded tick error still outranks the pause."""
    from agent import estop

    home = _make_home(tmp_path, "paused")
    monkeypatch.setenv("HERMES_HOME", str(home))
    estop.engage("t_bff84107 test")
    try:
        with patch("cron.scheduler_ownership.register_ticked_homes"):
            with _running(1):
                assert _wait_until(lambda: counter.count(home) >= 3)
        view = _reader_view(home)
        assert view["success_age"] is None and view["error"] is None, view
        assert not view["healthy"], view["status"]
        assert "PAUSED" in view["status"], view["status"]
        assert "UNCONFIRMED" not in view["status"] and "failing" not in view["status"]

        (home / "cron" / "ticker_last_error").write_text(f"{time.time()}\n{_PRIOR_ERROR}\n")
        view = _reader_view(home)
        assert "Last tick error" in view["status"] and "PAUSED" not in view["status"], view
    finally:
        estop.disengage()


def test_stale_success_without_error_is_unconfirmed_not_failing(tmp_path, monkeypatch):
    from cron.jobs import record_ticker_heartbeat
    from cron.scheduler_provider import _profile_cron_scope

    home = _make_home(tmp_path, "stale")
    (home / "cron" / "ticker_last_success").write_text(str(time.time() - _STALE_S))
    with _profile_cron_scope(home):
        record_ticker_heartbeat(success=False)
    view = _reader_view(home)
    assert not view["healthy"] and "UNCONFIRMED" in view["status"], view["status"]
    assert "failing" not in view["status"], view["status"]
    assert view["deadman_age"] > _STALE_S - 60 and view["unconfirmed"] == 0, view
