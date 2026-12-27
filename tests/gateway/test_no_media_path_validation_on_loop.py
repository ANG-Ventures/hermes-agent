# fork-only: upstream AGENTS.md forbids source-reading tests; do not port.
"""Source contract: no coroutine validates media-delivery paths on the event loop.

2026-12-27: ``_deliver_media_from_response`` called ``filter_media_delivery_paths`` directly. That
resolves thousands of denylist paths; the gateway loop stood still for 44 s, the Discord heartbeat
went stale and the lane was dead for nine minutes. The fix is ``await asyncio.to_thread(...)``.

``VALIDATORS`` holds the validators plus the plain helpers known to call them, so a coroutine one
hop away is caught too. The stream consumer strips tags in plain helpers that run on the loop, so there
every function is checked, not only coroutines. DOES NOT COVER: a new plain helper in any other file
that is not listed here.
"""
import ast
from pathlib import Path

import pytest

from tests.gateway._loop_atomic_write_reachability import _called_names

ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOTS = ("gateway", "plugins", "cron", "tools")

VALIDATORS = frozenset({
    "filter_media_delivery_paths", "validate_media_delivery_path", "_validated_delivery_path",
    "filter_local_delivery_paths", "_path_under_denied_prefix", "fetch_remote_media",
    # plain helpers that reach them
    "extract_media", "_strip_media_directives", "_strip_media_tag_directives",
    "strip_media_directives_for_display", "_strip_response_attachments_for_direct_send",
    "repair_explicit_computer_use_media_paths", "_resolve_media_to_data_urls",
    "_kanban_artifact_paths", "_crash_left_reply", "_clean_for_display", "_display_text",
})

# The stream consumer's helpers are plain ``def``s that run on the loop, so each names where its
# answers come from: ``ask=`` (``SettledMediaPaths``). Without it the scan asks the filesystem.
STREAM_CONSUMER_FILES = sorted((ROOT / "gateway").glob("stream_consumer*.py"))


def _offenders(source: str, rel: str) -> dict[str, list[str]]:
    """``"<file> <coroutine>" -> validators it calls``; a callable handed to an offload is no call."""
    found: dict[str, list[str]] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.AsyncFunctionDef) and (hits := _called_names(node) & VALIDATORS):
            found[f"{rel} {node.name}"] = sorted(hits)
    return found


def test_no_coroutine_validates_media_paths_on_the_event_loop():
    found: dict[str, list[str]] = {}
    for root in SCAN_ROOTS:
        for path in sorted((ROOT / root).rglob("*.py")):
            found |= _offenders(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
    assert not found, (
        "media path validation inside a coroutine (event-loop block class); use asyncio.to_thread:\n  "
        + "\n  ".join(f"{k}() calls {', '.join(v)}" for k, v in sorted(found.items())))


def _asks_the_filesystem(source: str) -> list[str]:
    """Calls, in any function, that reach a validator without an ``ask=``."""
    return [f"{node.lineno}: {name}" for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
            and (name := getattr(node.func, "attr", getattr(node.func, "id", ""))) in VALIDATORS
            and "ask" not in {kw.arg for kw in node.keywords}]


def test_every_stream_consumer_helper_names_where_its_path_answers_come_from():
    assert len(STREAM_CONSUMER_FILES) > 5
    found = {path.name: hits for path in STREAM_CONSUMER_FILES
             if (hits := _asks_the_filesystem(path.read_text(encoding="utf-8")))}
    assert not found, f"these ask the filesystem on the event loop; use _settled_clean/_settled_display: {found}"
    assert _asks_the_filesystem("def f(self, t):\n    return self._clean_for_display(t)\n") == ["2: _clean_for_display"]


@pytest.mark.parametrize("name", [
    "filter_media_delivery_paths", "validate_media_delivery_path", "_validated_delivery_path"])
def test_lint_catches_a_direct_call_and_accepts_the_offload(name):
    direct = f"async def deliver(self, files):\n    files = Base.{name}(files)\n"
    offloaded = f"async def deliver(self, files):\n    files = await asyncio.to_thread(Base.{name}, files)\n"
    assert _offenders(direct, "x.py") == {"x.py deliver": [name]}
    assert _offenders(offloaded, "x.py") == {}
