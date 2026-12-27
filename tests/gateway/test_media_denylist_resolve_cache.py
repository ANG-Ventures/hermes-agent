"""Media-delivery validation resolves the denylist once, off the event loop, without going stale.

Regression for 2026-12-27: 2280 denylist paths were resolved per media path on the gateway loop.
"""

import asyncio
import logging
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from gateway.platforms import base
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.resolved_path_cache import ResolvedPathCache
from tests.gateway.test_run_progress_topics import _make_runner
from tests.gateway.test_runtime_footer_photo_caption import _Adapter, _event
from tests.waiting import wait_until


@pytest.fixture
def hermes_root(tmp_path, monkeypatch):
    root = tmp_path / "hermes-home"
    (root / "profiles" / "one").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(base, "_HERMES_ROOT", root)
    return root


def _files(tmp_path, count):
    out = tmp_path / "out"
    out.mkdir()
    paths = [out / f"{i}.pdf" for i in range(count)]
    for path in paths:
        path.write_bytes(b"x")
    return paths


def test_five_media_paths_resolve_the_denylist_at_most_once(tmp_path, monkeypatch, hermes_root):
    files = _files(tmp_path, 5)
    denied = set(base._media_delivery_denied_paths())
    resolved = Counter()
    real = base._resolve_path

    def counting(path, **kwargs):
        if path in denied and kwargs.get("expand"):
            resolved[path] += 1
        return real(path, **kwargs)

    monkeypatch.setattr(base, "_resolve_path", counting)
    kept = BasePlatformAdapter.filter_media_delivery_paths([(str(f), False) for f in files])

    assert [p for p, _ in kept] == [str(f.resolve()) for f in files]
    assert resolved.keys() == denied  # the pass did happen
    assert max(resolved.values()) == 1, f"{sum(resolved.values())} resolves for {len(denied)} denied paths"


def test_a_profile_created_after_the_first_check_is_denied_at_once(tmp_path, hermes_root):
    [report] = _files(tmp_path, 1)
    assert base.validate_media_delivery_path(str(report))
    late = hermes_root / "profiles" / "late"
    late.mkdir()
    (late / "auth.json").write_text("{}")
    assert base.validate_media_delivery_path(str(late / "auth.json")) is None


def test_cached_targets_expire_with_the_ttl_and_unresolvable_paths_are_skipped():
    now, targets = [100.0], {Path("/link"): Path("/old"), Path("/loop"): None}
    cache = ResolvedPathCache(ttl=60.0, clock=lambda: now[0])
    paths = list(targets)
    assert cache.get(paths, targets.get) == (Path("/old"),)
    targets[Path("/link")] = Path("/new")
    now[0] += 59.9
    assert cache.get(paths, targets.get) == (Path("/old"),)
    now[0] += 0.1
    wait_until(lambda: cache.get(paths, targets.get) == (Path("/new"),))


def test_a_refresh_in_progress_never_holds_up_a_caller_that_has_an_entry():
    now = [100.0]
    cache = ResolvedPathCache(ttl=60.0, clock=lambda: now[0])
    slow_key, warm_key = [Path("/slow")], [Path("/warm")]
    cache.get(slow_key, lambda p: Path("/old"))
    now[0] = 130.0
    cache.get(warm_key, lambda p: p)
    now[0] = 165.0  # slow_key has expired, warm_key has not
    inside, release, left = threading.Event(), threading.Event(), threading.Event()
    passes = []

    def slow(_path):
        passes.append(threading.get_ident())
        inside.set()
        release.wait(3)
        left.set()
        return Path("/new")

    refresher = threading.Thread(target=cache.get, args=(slow_key, slow))
    refresher.start()
    try:
        assert inside.wait(10)
        for key, expected in ((slow_key, Path("/old")), (warm_key, Path("/warm"))):
            took = []
            for _ in range(5):  # the best of five: one descheduled call is the host's load, not the lock
                start = time.perf_counter()
                assert cache.get(key, slow) == (expected,)
                took.append(time.perf_counter() - start)
            assert not left.is_set(), f"get({key}) waited {max(took):.2f} s for the refresh"
            assert min(took) < 0.05
    finally:
        release.set()
        refresher.join(10)
    wait_until(lambda: cache.get(slow_key, slow) == (Path("/new"),))
    assert len(passes) == 1
    assert passes[0] not in (refresher.ident, threading.get_ident())  # nobody who had an entry resolved


def test_a_second_cold_miss_shares_the_first_pass_in_any_path_order():
    cache, resolved = ResolvedPathCache(), Counter()
    paths, results = [Path("/a"), Path("/b")], []
    inside, arrived, release = threading.Event(), threading.Event(), threading.Event()

    def resolve(path):
        resolved[path] += 1
        inside.set()
        release.wait(10)
        return path

    def reversed_paths():
        yield from reversed(paths)
        arrived.set()

    first = threading.Thread(target=lambda: results.append(cache.get(paths, resolve)))
    second = threading.Thread(target=lambda: results.append(cache.get(reversed_paths(), resolve)))
    first.start()
    assert inside.wait(10)
    second.start()
    assert arrived.wait(10)
    release.set()
    first.join(10)
    second.join(10)
    assert [set(r) for r in results] == [set(paths)] * 2
    assert resolved == {Path("/a"): 1, Path("/b"): 1}


def test_a_refresh_that_cannot_start_serves_the_old_entry_and_is_tried_again(monkeypatch):
    now = [100.0]
    cache = ResolvedPathCache(ttl=60.0, clock=lambda: now[0])
    cache.get([Path("/link")], lambda p: Path("/old"))
    now[0] += 60.0

    def exhausted(_self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", exhausted)
        assert cache.get([Path("/link")], lambda p: Path("/new")) == (Path("/old"),)
    wait_until(lambda: cache.get([Path("/link")], lambda p: Path("/new")) == (Path("/new"),))


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_gateway_start_warms_the_denylist_off_the_loop(monkeypatch, caplog, hermes_root, fails):
    from gateway import run as gateway_run
    from gateway.run_startup import GatewayStartupMixin
    threads, real = [], base._resolve_path

    def recording(path, **kwargs):
        threads.append(threading.get_ident())
        if fails:
            raise RuntimeError("boom")
        return real(path, **kwargs)

    monkeypatch.setattr(base, "_resolve_path", recording)
    monkeypatch.setattr(gateway_run, "_startup_warmup_timeout_secs", lambda: 0)  # the turn warm-up is off
    runner = GatewayStartupMixin()
    with caplog.at_level(logging.INFO):
        runner._start_startup_warmup()
        await asyncio.wait_for(runner._media_denylist_warmup_task, 30)
    lines = [r.getMessage() for r in caplog.records if "denylist" in r.getMessage()]
    assert threads and threading.get_ident() not in threads
    assert len(lines) == 1 and ("failed" in lines[0]) is fails
    if not fails:
        assert f"{len(base._media_delivery_denied_paths())} paths" in lines[0]
        threads.clear()
        base._path_under_denied_prefix(Path("/tmp/report.pdf"))
        assert len(threads) == 1  # only the user's home: the list itself was warm


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["streamed", "non_streamed"])
async def test_reply_media_is_validated_off_the_loop_thread(tmp_path, monkeypatch, hermes_root, lane):
    [report] = _files(tmp_path, 1)
    threads = []
    real = base.validate_media_delivery_path

    def recording(*args, **kwargs):
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(base, "validate_media_delivery_path", recording)
    adapter, response = _Adapter(), f"Here it is\nMEDIA:{report}"
    if lane == "streamed":
        await _make_runner(adapter)._deliver_media_from_response(response, _event(), adapter)
    else:
        await adapter._extract_response_content(response, _event(), "k", is_ephemeral_response=False)
    assert threads and threading.get_ident() not in threads
