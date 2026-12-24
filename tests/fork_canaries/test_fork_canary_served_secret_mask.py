"""Fork canary (A02): the gateway loads the whole-vault secret mask while it starts.

``gateway/run_bootstrap.py::start_gateway`` calls ``agent.secret_served.start_vault_refresh`` (t_68a28e58), so every
never-print op-cache value is known before the first turn. ``agent/secret_served.py`` is fork-only, but the call
sits in a file upstream rewrites. Without it the mask loads on the first redaction: a value whose cache record
was refreshed or removed since the start is not known, and it is printed in tool results and logs.

RED: in ``start_gateway`` delete ``_best_effort(_start_vault_mask, ...)``.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import pytest

import hermes_logging

from agent import secret_served
from agent.redact import redact_sensitive_text
from gateway import run as gateway_run
from tests.fork_canaries.test_fork_canary_gateway_boot_preload import boot  # noqa: F401  (fixture)

PW = "TESTONLYvaultPw0001"  # made up


@pytest.fixture
def cache_record(tmp_path, monkeypatch):
    for name in ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "OP_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    # A log line formatted by a handler another test left behind loads the mask too: no log lines here.
    logging.disable(logging.CRITICAL)
    hermes_logging.flush_log_queue()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "secret-classes.json").write_text(
        json.dumps({"never_print_names": {"password": "password"}, "printable_names": ["username"]}), encoding="utf-8")
    record = tmp_path / "secrets" / "op-cache" / f"{1:064x}.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"ref": "op://v/item/password", "value": PW, "fetched_at": time.time()}),
                      encoding="utf-8")
    record.chmod(0o600)
    secret_served.clear_served_values()
    yield record
    logging.disable(logging.NOTSET)
    secret_served.clear_served_values()


@pytest.mark.asyncio
async def test_a_value_cached_at_gateway_start_stays_masked_after_its_record_is_gone(boot, cache_record):  # noqa: F811
    assert await gateway_run.start_gateway() is True
    for thread in [t for t in threading.enumerate() if t.name == "vault-mask-load"]:
        thread.join(10)
        assert not thread.is_alive(), "the mask load did not finish in 10 s"
    cache_record.unlink()  # rotated in 1Password: the cache drops the old value, a config file still holds it
    shown = redact_sensitive_text(f"DB_PASS read from a .env on another host: {PW}")
    assert PW not in shown
    assert secret_served.VAULT_MASK in shown
