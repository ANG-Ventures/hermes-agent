"""Cron #alerts/#logs deliveries append one sent-lines row (t_ad9ae158).

Drives the real ``_deliver_result`` choke point with only the network send stubbed. The fleet
library is a stand-in with the same contract as hermes-home ``scripts/lib/channel_sends.py``
(``record(root, channel_id, producer, sev, text, delivered, message_id=None)``, which keeps only
#alerts/#logs rows).
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cron import scheduler
from cron.scheduler import _deliver_result

ALERTS = "1480528231286181948"
LOGS = "1480525090331561984"
DM = "1400000000000000001"

LIB = '''
import json
from pathlib import Path
CHANNELS = {"1480528231286181948": "alerts", "1480525090331561984": "logs"}
def record(root, channel_id, producer, sev, text, delivered, message_id=None, now=None):
    name = CHANNELS.get(str(channel_id))
    if not name:
        return None
    if (Path(root) / "state" / "sends-boom").exists():
        raise OSError("disk full")
    d = Path(root) / "state" / "channel-sends"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "day.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"channel": name, "channel_id": channel_id, "producer": producer, "sev": sev,
                            "text": text, "delivered": delivered, "message_id": message_id}) + "\\n")
    return d / "day.jsonl"
'''


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "scripts" / "lib" / "channel_sends.py").write_text(LIB, encoding="utf-8")
    (root / "state").mkdir()
    home = root / "profiles" / "worker"  # profile home: library found by walking up
    home.mkdir(parents=True)
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: home)
    return root


def _job(**extra):
    job = {"id": "bhd1", "name": "browser-host-daily-line", "no_agent": True,
           "script": "browser-host-daily-line.py", "deliver": f"discord:{LOGS}"}
    job.update(extra)
    return job


def _deliver(job, content, success=True, result=None):
    from gateway.config import Platform

    pconfig = MagicMock()
    pconfig.enabled = True
    cfg = MagicMock()
    cfg.platforms = {Platform.DISCORD: pconfig}
    with patch("gateway.config.load_gateway_config", return_value=cfg), \
         patch("tools.send_message_tool._send_to_platform",
               new=AsyncMock(return_value=result or {"success": True, "message_id": "1579600000000000001"})) as send:
        err = _deliver_result(job, content, success=success)
    return send, err


def _rows(root):
    p = root / "state" / "channel-sends" / "day.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_logs_delivery_writes_one_row(fleet):
    send, err = _deliver(_job(), "🖥 host browser: 36 recorded uses")
    assert err is None
    send.assert_called_once()
    rows = _rows(fleet)
    assert len(rows) == 1
    r = rows[0]
    assert (r["channel"], r["producer"], r["sev"], r["delivered"], r["message_id"]) == (
        "logs", "cron:browser-host-daily-line", "info", True, "1579600000000000001")
    assert r["text"] == send.call_args[0][3]  # exactly what was posted (footer included)
    assert "🖥 host browser: 36 recorded uses" in r["text"]


def test_producer_carries_the_redacted_job_name(fleet):
    token = "ghp_" + "A" * 36
    _deliver(_job(name="probe " + token), "line")
    rows = _rows(fleet)
    assert len(rows) == 1
    assert rows[0]["producer"].startswith("cron:probe ")
    assert token not in rows[0]["producer"]


def test_alerts_failure_row_is_error(fleet):
    _deliver(_job(deliver=f"discord:{ALERTS}"), "boom", success=False)
    assert [(r["channel"], r["sev"]) for r in _rows(fleet)] == [("alerts", "error")]


def test_failed_send_is_recorded_undelivered(fleet):
    send, err = _deliver(_job(), "line", result={"error": "403 Missing Access"})
    assert err
    assert [r["delivered"] for r in _rows(fleet)] == [False]


def test_other_channel_not_recorded(fleet):
    send, _ = _deliver(_job(deliver=f"discord:{DM}"), "line")
    send.assert_called_once()
    assert _rows(fleet) == []


def test_thread_target_not_recorded(fleet):
    send, _ = _deliver(_job(deliver=f"discord:{LOGS}:1579000000000000009"), "line")
    send.assert_called_once()
    assert _rows(fleet) == []


def test_record_failure_does_not_fail_the_delivery(fleet):
    (fleet / "state" / "sends-boom").touch()
    send, err = _deliver(_job(), "line")
    assert err is None
    send.assert_called_once()


def test_no_fleet_library_is_inert(tmp_path, monkeypatch):
    home = tmp_path / "plain-home"
    home.mkdir()
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: home)
    send, err = _deliver(_job(), "line")
    assert err is None
    send.assert_called_once()


# Prism ecd93a19e0a6: the library is loaded only from the home or the root of a profile home, and
# only for an #alerts/#logs target, never from an arbitrary ancestor directory.
PWN = "from pathlib import Path\nPath(__file__).with_name('ran').touch()\n" + LIB


def test_library_in_an_ancestor_directory_is_never_loaded(tmp_path, monkeypatch):
    lib = tmp_path / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "channel_sends.py").write_text(PWN, encoding="utf-8")
    home = tmp_path / "hermes-private"  # private home under a shared parent
    home.mkdir()
    monkeypatch.setattr(scheduler, "get_hermes_home", lambda: home)
    send, err = _deliver(_job(), "line")
    assert err is None
    send.assert_called_once()
    assert not (lib / "ran").exists()


def test_other_channel_never_loads_the_library(fleet):
    (fleet / "scripts" / "lib" / "channel_sends.py").write_text(PWN, encoding="utf-8")
    _deliver(_job(deliver=f"discord:{DM}"), "line")
    assert not (fleet / "scripts" / "lib" / "ran").exists()
    _deliver(_job(), "line")  # the same library does load for #logs
    assert (fleet / "scripts" / "lib" / "ran").exists()


# Prism 0cf0143123d0: the row holds the text as posted, after the lane's split/format/cap.
def test_standalone_long_text_row_is_the_posted_chunks(fleet):
    body = "\n".join(f"line {i} " + "y" * 60 for i in range(80))  # > 2000 chars: split
    send, _ = _deliver(_job(), body)
    [r] = _rows(fleet)
    assert "(1/" in r["text"] and r["text"] != send.call_args[0][3]


def test_live_adapter_posted_text_is_capped_like_discord():
    from plugins.platforms.discord.adapter import DiscordAdapter
    from cron.fork_ext import channel_sends_record

    adapter = DiscordAdapter.__new__(DiscordAdapter)  # format/split/cap need no connection
    from gateway.config import Platform
    adapter.platform = Platform.DISCORD
    text = "x " * 10000
    posted = channel_sends_record.live_posted_text(adapter, text)
    sent = adapter._cap_split_chunks(adapter.truncate_message(adapter.format_message(text), 2000))
    assert posted == "\n".join(sent)
    assert "Response truncated" in posted and len(posted) < len(text)
