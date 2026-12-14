"""Kanban mirror end-to-end adversarial rig (store slice 2, S2-E): the rig must catch real faults.

``kanban_mirror_rig.py`` drives a disposable board through the CLI, the tools and the real
dispatcher + native worker, sends through a local fake provider behind a fault proxy, and compares
the synthetic destination with the source after every step (lifecycle, backend flip, direct writers,
out-of-order effects, a stop in flight, unknown config, a long outage, privacy canaries, restart, the
four transport faults, the measured peak hour inside a rate budget, the committed/forwarded ledger,
and a mirror-off control run). Hermetic: no network beyond 127.0.0.1, no credential.

``test_e2e_rig_rejects_representative_fault_mutants`` runs the unmodified rig (every scenario; it must
pass every check) and each mutant, one rig per case, on the scenarios that exercise it (``ONLY``): a
mutant is a small change to a real module file loaded in place of the checkout's, and it must fail
at its named check -- a reported assertion of the rig, not a setup or driving error and not a skip.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

_CAP = ("hermes_cli.kanban_db_capture", "hermes_cli/kanban_db_capture.py")
_EGRESS = ("hermes_cli.kanban_mirror_egress", "hermes_cli/kanban_mirror_egress.py")
_SENDER = ("tests.live.kanban_mirror_reference_sender", "tests/live/kanban_mirror_reference_sender.py")
_KANBAN = ("hermes_cli.kanban", "hermes_cli/kanban.py")
_APPLIED = "destination.applied_log"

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
    # quiescence is reported while keys are still owed
    "quiescence_acknowledged_early": (*_SENDER, [(
        "        return not self.inflight and not self.pending()\n",
        "        return not self.inflight\n",
    )], "quiescence.only_after_forwarded_ack"),
    # a gone comment no card can be named for is acknowledged on the tombstone request, which does
    # not carry its deletion (no card is re-sent, no card id names it)
    "comment_deletion_acked_unsent": (*_SENDER, [
        ("                    resync.append(t)\n", "                    tomb[t] = None\n"),
        ('"ids": sorted(set(tomb.values()) | refused)}', '"ids": sorted({c for c in tomb.values() if c} | refused)}'),
    ], "ledger.ack_carried"),
    # B3: relation changes are acknowledged straight to the capture, with no request carrying them
    "ack_without_send": (*_SENDER, [(
        '            return DrainReport("idle")\n',
        '            return DrainReport("idle")\n'
        '        self._ack([(i.kind, i.key, i.generation) for i in items if i.kind == "link"])\n'
        '        items = [i for i in items if i.kind != "link"]\n',
    )], "ledger.ack_carried"),
    # B2: every graph request is sent twice under two request ids (a second create of each new card)
    "duplicate_create_new_request_id": (*_SENDER, [(
        '                    self._post("/v1/graph", wire, revision)\n',
        '                    self._post("/v1/graph", wire, revision)\n'
        '                    self._post("/v1/graph", wire, revision)\n',
    )], _APPLIED),
    # R1: in the faults scenario (it injects retries), one card's create is sent a second time under a
    # fresh request id; only the request ids the proxy held may deliver a state twice
    "second_create_fresh_request_id": (*_SENDER, [(
        '                    self._post("/v1/graph", wire, revision)\n',
        '                    self._post("/v1/graph", wire, revision)\n'
        '                    if b"alpha red" in wire and not getattr(self, "again", False):\n'
        '                        self.again = True\n'
        '                        self._post("/v1/graph", wire, revision)\n',
    )], _APPLIED),
    # R2: a restarted sender's first pass re-sends every card on the board as new, owed or not
    "restart_resends_mirrored_cards": (*_SENDER, [(
        "        if resync:\n",
        "        if resync or (self.instance > 1 and self.seq == 0):\n",
    )], _APPLIED),
    # R3: the gateway /kanban path sends a request while mirroring is off (the control's off arm is
    # given a destination of its own, so any request from it is seen)
    "gateway_sends_while_mirror_off": (*_KANBAN, [(
        "    hand = kb.HAND_TYPED_SLASH.set(True)\n",
        '    if os.environ.get("KANBAN_MIRROR_RIG_OFF_ENDPOINT"):\n'
        "        import urllib.request\n"
        "        try:\n"
        "            urllib.request.urlopen(urllib.request.Request(\n"
        '                os.environ["KANBAN_MIRROR_RIG_OFF_ENDPOINT"] + "/v1/graph", method="POST",\n'
        '                data=json.dumps({"namespace": "sandbox-mirror-rig", "cards": [{"id": "t_0000000a",\n'
        '                    "title": "alpha", "body": "", "status": "todo", "comments": [], "links": []}]}).encode(),\n'
        '                headers={"Content-Type": "application/json", "X-Mirror-Namespace": "sandbox-mirror-rig",\n'
        '                         "X-Mirror-Revision": "1", "X-Mirror-Request": "gw-off-1"}), timeout=10).read()\n'
        "        except Exception:\n"
        "            pass\n"
        "    hand = kb.HAND_TYPED_SLASH.set(True)\n",
    )], _APPLIED),
    # B1: from the second sender on (after the privacy scenario), a held-back card is posted raw
    "private_card_sent_late": (*_SENDER, [(
        '        self.failures = 0\n        return DrainReport("sent")\n',
        '        self.failures = 0\n'
        '        row = self.conn.execute("SELECT id, title, status FROM tasks WHERE title LIKE \'%.lan%\'").fetchone()\n'
        '        if self.instance > 1 and row:\n'
        '            self._post("/v1/graph", json.dumps({"namespace": self.namespace, "cards": [{\n'
        '                "id": row[0], "title": row[1], "body": "", "status": row[2], "comments": [],\n'
        '                "links": []}]}).encode(), revision)\n'
        '        return DrainReport("sent")\n',
    )], "privacy.no_canary_outbound"),
}


# the scenarios each mutant runs: the ones that exercise it (the unmodified rig runs all of them). A mutant
# that escapes them is a green report, and the test fails.
ONLY = {
    "atomic_capture_broken": ("direct_writers",),
    "generation_ack_wrong": ("ack_race",),
    "privacy_filter_bypassed": ("privacy",),
    "rate_budget_ignored": ("replay_peak_hour",),
    "quiescence_acknowledged_early": ("faults",),
    "comment_deletion_acked_unsent": ("direct_writers",),
    "ack_without_send": ("direct_writers",),
    "duplicate_create_new_request_id": ("direct_writers",),
    "second_create_fresh_request_id": ("faults",),
    "restart_resends_mirrored_cards": ("direct_writers", "restart"),
    "gateway_sends_while_mirror_off": ("control",),
    "private_card_sent_late": ("privacy", "faults"),
}
assert set(ONLY) == set(MUTANTS)


def _mutant_file(tmp_path: Path, rel: str, edits: list) -> Path:
    src = (REPO / rel).read_text(encoding="utf-8-sig")
    for old, new in edits:
        assert src.count(old) == 1, f"mutation site not found exactly once in {rel}: {old!r}"
        src = src.replace(old, new)
    dst = tmp_path / "mutants" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src, encoding="utf-8")
    return dst


def _env(base: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_", "KANBAN_ORACLE_", "KANBAN_MIRROR_RIG_"))}
    env.update(HOME=str(base), HERMES_HOME=str(base / ".hermes"), PYTHONPATH=str(REPO),
               PYTHONDONTWRITEBYTECODE="1", HERMES_DISABLE_LAZY_INSTALLS="1")
    return env


def _rig(env: dict, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tests.live.kanban_mirror_rig", *argv], cwd=str(REPO), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=1500)


_BASELINE_BOUND = pytest.mark.slow_test(
    700, reason="the whole rig: real dispatcher + worker, 48 h virtual outage, peak-hour replay, two oracle control "
                "arms; measured 76-112 s on a loaded pool host, 342 s pinned to 2 cores at 5 runnable per core")
_MUTANT_BOUND = pytest.mark.slow_test(
    240, reason="one rig run scoped to the scenarios that exercise the mutant: slowest measured 29.5 s on a loaded "
                "pool host; the control scenario alone took 98.6 s pinned to 2 cores at 5 runnable per core")


@pytest.mark.parametrize("name", [pytest.param("baseline", marks=_BASELINE_BOUND),
                                  *(pytest.param(m, marks=_MUTANT_BOUND) for m in MUTANTS)])
def test_e2e_rig_rejects_representative_fault_mutants(tmp_path, name):
    base = tmp_path / name
    (base / ".hermes").mkdir(parents=True)
    env = _env(base)
    if name != "baseline":
        module, rel, edits, _check = MUTANTS[name]
        env["KANBAN_ORACLE_MODULE_OVERRIDES"] = json.dumps({module: str(_mutant_file(tmp_path, rel, edits))})
    out = base / "report.json"
    only = [a for scenario in ONLY.get(name, ()) for a in ("--only", scenario)]
    proc = _rig(env, "--out", str(out), *only)
    assert out.exists() and out.stat().st_size, f"rig {name} rc={proc.returncode}, no report:\n{proc.stderr[-4000:]}"
    got = json.loads(out.read_text(encoding="utf-8"))
    assert proc.returncode == (0 if got["ok"] else 1), f"rig {name} rc={proc.returncode} ok={got['ok']}"
    if name != "baseline":
        expected = MUTANTS[name][3]
        assert set(got["scenarios_run"]) <= set(ONLY[name]), got["scenarios_run"]
        assert got["phase"] == "check" and got["failed_check"] == expected, (
            f"mutant {name} must fail at {expected}, got phase={got['phase']} check={got['failed_check']} "
            f"scenario={got['scenario']}: {got['detail']}\n{got.get('traceback', '')[-2000:]}")
        return
    assert got["ok"] is True and got["phase"] == "run", json.dumps(got, indent=1)[:6000]
    from tests.live.kanban_mirror_rig import Rig

    assert got["scenarios_run"] == list(Rig.SCENARIOS), got["scenarios_run"]
    every = {"capture.stamped_at_commit", "parity", "quiescence.reported_after_settle", "lifecycle.every_state",
             "ack.newer_generation_stays_dirty", "out_of_order.stale_not_applied", "flip.off_sends_nothing",
             "flip.no_card_lost", "config.unknown_sends_nothing", "privacy.no_canary_outbound",
             "quiescence.only_after_forwarded_ack", "fault.rate_limited.retry_after_honoured",
             "fault.duplicate.idempotent", "fault.killed.no_ack_without_response", "fault.killed.redelivered",
             "stop.no_ack_without_response", "outage.backoff_bounded", "rate.budget", "destination.applied_log",
             "ledger.forwarded_covers_committed", "ledger.ack_carried", "ledger.committed_accounted",
             "control.mirror_off_unchanged"}
    assert every <= set(got["passed"]), sorted(every - set(got["passed"]))
    peak = got["notes"]["peak_hour"]
    assert (peak["comments"], peak["status_changes"], peak["creates"]) == (1246, 438, 40), peak
    assert peak["worst_hour_requests"] <= peak["budget"], peak


def test_rig_entry_refuses_before_writing(tmp_path):
    """A mistyped --only, a profile-shaped home whose board would land in the parent root, and an
    existing --out file (on the normal and the control-arm entry) are each refused (rc 2) before the
    rig writes anything."""
    env = _env(tmp_path / "a")
    (tmp_path / "a" / ".hermes").mkdir(parents=True)
    out = tmp_path / "a" / "report.json"
    proc = _rig(env, "--only", "lifecylce", "--out", str(out))
    assert proc.returncode == 2 and "invalid choice" in proc.stderr and not out.exists(), proc.stderr[-2000:]
    assert not any((tmp_path / "a" / ".hermes").iterdir())

    root = tmp_path / "root"
    profile = root / "profiles" / "empty-profile"
    profile.mkdir(parents=True)
    env = {**_env(tmp_path / "b"), "HERMES_HOME": str(profile)}
    proc = _rig(env, "--out", str(tmp_path / "b.json"))
    assert proc.returncode == 2 and "outside the scratch home" in proc.stderr, proc.stderr[-2000:]
    assert [p.name for p in root.iterdir()] == ["profiles"], sorted(root.rglob("*"))  # no board in the parent
    assert [p.name for p in (root / "profiles").iterdir()] == ["empty-profile"]
    assert not (tmp_path / "b.json").exists()

    existing = tmp_path / "existing.yaml"
    existing.write_text("keep: me\n", encoding="utf-8")
    (tmp_path / "c" / ".hermes").mkdir(parents=True)
    for argv in ((), ("--control-arm", "off")):  # the internal control-arm entry refuses it the same way
        proc = _rig(_env(tmp_path / "c"), *argv, "--out", str(existing))
        assert proc.returncode == 2 and "exists" in proc.stderr, (argv, proc.stderr[-2000:])
        assert existing.read_text(encoding="utf-8") == "keep: me\n", argv
        assert not any((tmp_path / "c" / ".hermes").iterdir()), argv
