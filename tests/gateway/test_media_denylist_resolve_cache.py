"""Media-delivery validation resolves the denylist once, off the event loop, without going stale.

Regression for 2026-12-27: 2280 denylist paths were resolved per media path on the gateway loop.
"""

import threading
from collections import Counter
from pathlib import Path

import pytest

from gateway.platforms import base
from gateway.platforms.base import BasePlatformAdapter
from tests.gateway.test_run_progress_topics import _make_runner
from tests.gateway.test_runtime_footer_photo_caption import _Adapter, _event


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
    from gateway.platforms.resolved_path_cache import ResolvedPathCache
    now, targets = [100.0], {Path("/link"): Path("/old"), Path("/loop"): None}
    cache = ResolvedPathCache(ttl=60.0, clock=lambda: now[0])
    paths = list(targets)
    assert cache.get(paths, targets.get) == (Path("/old"),)
    targets[Path("/link")] = Path("/new")
    now[0] += 59.9
    assert cache.get(paths, targets.get) == (Path("/old"),)
    now[0] += 0.1
    assert cache.get(paths, targets.get) == (Path("/new"),)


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
