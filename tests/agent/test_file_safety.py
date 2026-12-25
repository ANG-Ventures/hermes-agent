"""Tests for agent/file_safety.py read guards — env file blocking.

Run with:  python -m pytest tests/agent/test_file_safety.py -v
"""

from unittest.mock import patch

import pytest

from agent.file_safety import get_read_block_error


# ---------------------------------------------------------------------------
# Project-local .env file blocking (issue #20734)
# ---------------------------------------------------------------------------


class TestEnvFileReadBlocking:
    """Secret-bearing .env files must be blocked by get_read_block_error."""

    @pytest.mark.parametrize("basename", [
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        ".env.test",
        ".env.staging",
        ".envrc",
    ])
    def test_blocked_env_basenames(self, basename):
        """All secret-bearing .env basenames are blocked regardless of directory."""
        path = f"/tmp/project/{basename}"
        error = get_read_block_error(path)
        assert error is not None, f"{basename} should be blocked"
        assert "Access denied" in error
        assert "secret-bearing" in error.lower() or "environment file" in error.lower()


    @pytest.mark.parametrize("basename", [
        ".ENV",
        ".Env.Local",
        ".ENV.PRODUCTION",
        ".ENVRC",
    ])
    def test_blocked_env_basenames_case_insensitive(self, basename):
        """Secret-bearing .env basenames are blocked regardless of case."""
        error = get_read_block_error(f"/tmp/project/{basename}")
        assert error is not None, f"{basename} should be blocked"
        assert "Access denied" in error
        assert "environment file" in error.lower()


    def test_allowed_env_example(self):
        """"The .env.example file is explicitly allowed — it's documentation, not a secret."""
        error = get_read_block_error("/tmp/project/.env.example")
        assert error is None


# ---------------------------------------------------------------------------
# Existing cache-file blocking (regression — must still work)
# ---------------------------------------------------------------------------


class TestCacheFileReadBlocking:
    """Internal Hermes cache files must remain blocked."""

    def test_hub_index_cache_blocked(self, tmp_path):
        """Hub index-cache reads are blocked."""
        hermes_home = tmp_path / ".hermes"
        cache = hermes_home / "skills" / ".hub" / "index-cache" / "data.json"
        cache.parent.mkdir(parents=True)
        cache.write_text("{}")

        with patch("agent.file_safety._hermes_home_path", return_value=hermes_home):
            error = get_read_block_error(str(cache))
            assert error is not None
            assert "internal Hermes cache" in error

    def test_hub_directory_blocked(self, tmp_path):
        """Hub directory reads are blocked."""
        hermes_home = tmp_path / ".hermes"
        hub = hermes_home / "skills" / ".hub" / "metadata.json"
        hub.parent.mkdir(parents=True)
        hub.write_text("{}")

        with patch("agent.file_safety._hermes_home_path", return_value=hermes_home):
            error = get_read_block_error(str(hub))
            assert error is not None


def test_a_rules_snapshot_answers_like_a_single_check(tmp_path, monkeypatch):
    """``read_rules`` keeps the refused places and each folder's real path for many checks: no answer may change."""
    import agent.file_safety as fs

    root = tmp_path / "root"
    homes = (root, root / "profiles" / "a")
    monkeypatch.setattr(fs, "_hermes_home_path", lambda: homes[1])
    monkeypatch.setattr(fs, "_hermes_root_path", lambda: root)
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    targets = [work / "plain.txt", work / ".env", work / "sub", work / "missing"]
    for home in homes:
        targets += [home / rel for rel in ("auth.json", "vault", "vault/v", "skills/.hub/x", "skills/s.md", "notes.txt")]
    for target in targets:
        if target.name not in ("missing", "sub", "vault"):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x", encoding="utf-8")
    paths = list(targets)
    for i, target in enumerate(targets):
        first, second = work / f"l{i}", work / "sub" / f"m{i}"
        first.symlink_to(target)
        second.symlink_to(f"../l{i}")
        paths += [first, second]
    (work / "loop").symlink_to("loop")
    texts = [f"{p}{tail}" for p in (*paths, work / "loop") for tail in ("", "/", "/..", "/../auth.json", "/v")]
    rules = fs.read_rules()

    def answer(path, *snapshot):
        try:
            return fs.get_read_block_error(path, *snapshot)
        except RuntimeError as exc:  # a link loop, on Python before 3.13
            return type(exc)

    refused = [path for path in texts if answer(path)]
    assert [answer(path, rules) for path in texts] == [answer(path) for path in texts]
    assert str(work / "l1") in refused and str(work / "sub" / "m6") in refused and str(work / "l0") not in refused
