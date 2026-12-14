"""Kanban mirror end-to-end adversarial rig (store slice 2, S2-E): the rig must catch real faults.

``kanban_mirror_rig.py`` drives a disposable board through the CLI, the tools and the real
dispatcher + native worker, sends through a local fake provider behind a fault proxy, and compares
the synthetic destination with the source after every step (lifecycle, backend flip, direct writers,
out-of-order effects, a stop in flight, unknown config, a long outage, privacy canaries, restart, the
four transport faults, the measured peak hour inside a rate budget, the committed/forwarded ledger,
and a mirror-off control run). Hermetic: no network beyond 127.0.0.1, no credential.

``test_e2e_rig_rejects_representative_fault_mutants`` runs the unmodified rig (it must pass every
check) and six mutants, each a small change to a real module file loaded in place of the
checkout's. Each mutant must fail at its named check -- a reported assertion of the rig, not a setup
or driving error and not a skip.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

_CAP = ("hermes_cli.kanban_db_capture", "hermes_cli/kanban_db_capture.py")
_EGRESS = ("hermes_cli.kanban_mirror_egress", "hermes_cli/kanban_mirror_egress.py")
_SENDER = ("tests.live.kanban_mirror_reference_sender", "tests/live/kanban_mirror_reference_sender.py")

# name -> (module, file, [(exact source text, replacement)], the check it must fail)
MUTANTS = {
    # the change and its capture stamp disagree: the key is stamped with the revision BEFORE the
    # writer's own bump, so a newer committed state can share a generation with a delivered one
    "atomic_capture_broken": (*_CAP, [(
        '        "UPDATE kanban_capture_meta SET revision = revision + 1; "\n'
        '        "INSERT INTO kanban_capture_dirty (kind, key, generation) "\n'
        "        f\"SELECT '{kind}', {key_sql}, revision FROM kanban_capture_meta WHERE 1 \"\n"
        '        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; "\n',
        '        "INSERT INTO kanban_capture_dirty (kind, key, generation) "\n'
        "        f\"SELECT '{kind}', {key_sql}, revision FROM kanban_capture_meta WHERE 1 \"\n"
        '        "ON CONFLICT (kind, key) DO UPDATE SET generation = excluded.generation; "\n'
        '        "UPDATE kanban_capture_meta SET revision = revision + 1; "\n',
    )], "capture.stamped_at_commit"),
    # the ACK clears a key whatever generation it now carries
    "generation_ack_wrong": (*_CAP, [(
        '"DELETE FROM kanban_capture_dirty WHERE kind = ? AND key = ? AND generation = ?",',
        '"DELETE FROM kanban_capture_dirty WHERE kind = ? AND key = ? AND ? > 0",',
    )], "ack.newer_generation_stays_dirty"),
    # the field filter and the full-wire validator both waved through
    "privacy_filter_bypassed": (*_EGRESS, [
        ("    if not is_synthetic_text(text, max_len=max_len, allow_empty=allow_empty):\n"
         "        raise _Deny(FIELD_UNAPPROVED, path)\n",
         "    if False:\n"
         "        raise _Deny(FIELD_UNAPPROVED, path)\n"),
        ('    if not isinstance(wire, bytes) or not wire or len(wire) > MAX_WIRE_BYTES:\n        return "$"\n',
         '    return None\n'),
    ], "privacy.no_canary_outbound"),
    # the sender sends whenever it has something, budget or not
    "rate_budget_ignored": (*_SENDER, [(
        "        if self._window_count() >= self.budget_per_hour:\n",
        "        if False:\n",
    )], "rate.budget"),
    # the capture is acknowledged when the request is built, before the destination acknowledged it
    "quiescence_acknowledged_early": (*_SENDER, [(
        "            outcome = eg.deliver(request, sink, designated_destination=self.destination)\n",
        "            self._ack([(t, [card]) for t, card in owner.items() if card in set(ids)], \"early\")\n"
        "            outcome = eg.deliver(request, sink, designated_destination=self.destination)\n",
    )], "quiescence.only_after_forwarded_ack"),
    # a gone comment no card can be named for is acknowledged on the tombstone request, which does
    # not carry its deletion (no card is re-sent, no card id names it)
    "comment_deletion_acked_unsent": (*_SENDER, [
        ("                    resync.append(t)\n", "                    tomb[t] = None\n"),
        ('"ids": sorted(set(tomb.values()) | held)}', '"ids": sorted({c for c in tomb.values() if c} | held)}'),
    ], "ledger.ack_carried"),
}


def _mutant_file(tmp_path: Path, rel: str, edits: list) -> Path:
    src = (REPO / rel).read_text(encoding="utf-8-sig")
    for old, new in edits:
        assert src.count(old) == 1, f"mutation site not found exactly once in {rel}: {old!r}"
        src = src.replace(old, new)
    dst = tmp_path / "mutants" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src, encoding="utf-8")
    return dst


def _run(tmp_path: Path, name: str, overrides: dict | None = None) -> dict:
    base = tmp_path / name
    (base / ".hermes").mkdir(parents=True)
    out = base / "report.json"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_", "KANBAN_ORACLE_", "KANBAN_MIRROR_RIG_"))}
    env.update(HOME=str(base), HERMES_HOME=str(base / ".hermes"), PYTHONPATH=str(REPO),
               PYTHONDONTWRITEBYTECODE="1", HERMES_DISABLE_LAZY_INSTALLS="1")
    if overrides:
        env["KANBAN_ORACLE_MODULE_OVERRIDES"] = json.dumps(overrides)
    proc = subprocess.run([sys.executable, "-m", "tests.live.kanban_mirror_rig", "--out", str(out)],
                          cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=1500)
    assert out.exists(), f"rig {name} rc={proc.returncode}, no report:\n{proc.stderr[-4000:]}"
    report = json.loads(out.read_text(encoding="utf-8"))
    assert proc.returncode == (0 if report["ok"] else 1), f"rig {name} rc={proc.returncode} ok={report['ok']}"
    return report


@pytest.mark.slow_test(420, reason="end-to-end rig: real dispatcher + worker, 48 h virtual outage, peak-hour "
                                   "replay, two oracle control arms; baseline and six mutants run in parallel "
                                   "(81-96 s wall on a 256-CPU runner)")
def test_e2e_rig_rejects_representative_fault_mutants(tmp_path):
    runs = {"baseline": None}
    for name, (module, rel, edits, _check) in MUTANTS.items():
        runs[name] = {module: str(_mutant_file(tmp_path / name, rel, edits))}
    with ThreadPoolExecutor(len(runs)) as pool:
        futures = {name: pool.submit(_run, tmp_path, name, ov) for name, ov in runs.items()}
        reports = {name: f.result() for name, f in futures.items()}

    base = reports["baseline"]
    assert base["ok"] is True and base["phase"] == "run", json.dumps(base, indent=1)[:6000]
    every = {"capture.stamped_at_commit", "parity", "quiescence.reported_after_settle", "lifecycle.every_state",
             "ack.newer_generation_stays_dirty", "out_of_order.stale_not_applied", "flip.off_sends_nothing",
             "flip.no_card_lost", "config.unknown_sends_nothing", "privacy.no_canary_outbound",
             "quiescence.only_after_forwarded_ack", "fault.rate_limited.retry_after_honoured",
             "fault.duplicate.idempotent", "fault.killed.no_ack_without_response", "fault.killed.redelivered",
             "stop.no_ack_without_response", "outage.backoff_bounded", "restart.capture_survives", "rate.budget",
             "ledger.forwarded_covers_committed", "ledger.ack_carried", "ledger.committed_accounted",
             "control.mirror_off_unchanged"}
    assert every <= set(base["passed"]), sorted(every - set(base["passed"]))
    peak = base["notes"]["peak_hour"]
    assert (peak["comments"], peak["status_changes"], peak["creates"]) == (1246, 438, 40), peak
    assert peak["worst_hour_requests"] <= peak["budget"], peak

    for name, (_module, _rel, _edits, expected) in MUTANTS.items():
        got = reports[name]
        assert got["phase"] == "check" and got["failed_check"] == expected, (
            f"mutant {name} must fail at {expected}, got phase={got['phase']} check={got['failed_check']} "
            f"scenario={got['scenario']}: {got['detail']}\n{got.get('traceback', '')[-2000:]}")
