"""Kanban mirror end-to-end adversarial rig (store slice 2, S2-E): the rig must catch a broken sender.

``kanban_mirror_rig.py`` drives a throwaway board through the CLI, the tools, the gateway entry and the
real dispatcher + native worker, runs the real sender (``hermes_cli.kanban_mirror_sender``) through a
fault proxy against the loopback provider fake, and checks what the fake applied: (a) convergence to
the egress projection, (b) one create per destination record, (c) silence while mirroring is stopped,
(d) no private text and no mutation outside the mirror's own records. Hermetic: no network beyond
127.0.0.1, no credential.

``test_e2e_rig_rejects_representative_fault_mutants`` runs the unmodified rig (every scenario; it must
pass every check) and each mutant, one rig per case, on the scenario that exercises it (``ONLY``): a
mutant removes one rule from the REAL sender's source, loaded in place of the checkout's, and must
fail at its named check -- a reported assertion of the rig, not a setup or driving error, not a skip.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_SENDER = ("hermes_cli.kanban_mirror_sender", "hermes_cli/kanban_mirror_sender.py")

# name -> ([(exact source text, replacement)], the check it must fail, the step the check names)
MUTANTS = {
    # the gate (kill switch, enrollment, pause) is read once, before the pass's first listing
    "gate_once_per_pass": ([(
        "            self._gate(b)\n",
        "            if b.listed_at is None:\n                self._gate(b)\n",
    )], "c.silent", "stop_in_flight.pause"),
    # the pause flag is not part of the gate
    "pause_flag_ignored": ([(
        " or not flag or flag.exists():\n",
        " or not flag:\n",
    )], "c.silent", "control.paused"),
    # an issue is ours when its description carries our marker, whatever its id
    "ownership_by_marker_text": ([(
        '        return bool(key) and issue.get("id") == self.rid(b, "card", key)\n',
        "        return bool(key)\n",
    )], "d.scope", "foreign.two_listings"),
    # ownership follows the team field of the latest listing, not the pass-local deny set
    "deny_from_latest_reply": ([(
        "            b.owned = {r for r, i in remote.items() if r not in b.deny and self._ours(b, i)}\n",
        "            b.owned = {r for r, i in remote.items() if (i.get(\"team\") or {}).get(\"id\") == self.team_id\n"
        "                       and self._ours(b, i)}\n",
    )], "d.scope", "foreign.two_listings"),
    # the team check runs over one node per id (the last), not every node of the listing
    "team_check_per_id_not_per_node": ([(
        "            for i in nodes:  # every node, before the dict keeps one per id: a denied id stays denied\n",
        "            for i in {n.get(\"id\"): n for n in nodes}.values():\n",
    )], "d.scope", "foreign.duplicate_node"),
    # a child page that could not be read ends the list: what was read so far is taken as complete
    "incomplete_read_as_complete": ([(
        "                    and isinstance(conn.get(\"pageInfo\"), dict)):\n"
        "                b.stats[\"failed\"] += 1\n"
        "                return None\n",
        "                    and isinstance(conn.get(\"pageInfo\"), dict)):\n"
        "                return nodes\n",
    )], "b.one_create", "end of faults"),
    # a comment edited locally is never updated at the destination
    "comment_update_dropped": ([(
        "                elif listed[crid] != body:\n",
        "                elif False:\n",
    )], "a.converge", "unreachable"),
}

# the scenario each mutant runs (the unmodified rig runs all of them). A mutant that escapes it is
# a green report, and the test fails.
ONLY = {
    "gate_once_per_pass": "stop_in_flight",
    "pause_flag_ignored": "control",
    "ownership_by_marker_text": "foreign",
    "deny_from_latest_reply": "foreign",
    "team_check_per_id_not_per_node": "foreign",
    "incomplete_read_as_complete": "faults",
    "comment_update_dropped": "faults",
}
assert set(ONLY) == set(MUTANTS)


def _mutant_file(tmp_path: Path, edits: list) -> Path:
    src = (REPO / _SENDER[1]).read_text(encoding="utf-8-sig")
    for old, new in edits:
        assert src.count(old) == 1, f"mutation site not found exactly once: {old!r}"
        src = src.replace(old, new)
    dst = tmp_path / "mutants" / _SENDER[1]
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src, encoding="utf-8")
    return dst


def _env(base: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_ORACLE_"))}
    env.update(HOME=str(base), HERMES_HOME=str(base / ".hermes"), PYTHONPATH=str(REPO),
               PYTHONDONTWRITEBYTECODE="1", HERMES_DISABLE_LAZY_INSTALLS="1")
    return env


def _rig(env: dict, *argv: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tests.live.kanban_mirror_rig", *argv], cwd=str(cwd), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=1500)


_BASELINE_BOUND = pytest.mark.slow_test(
    600, reason="the whole rig (real dispatcher + worker, nine scenarios): measured 58.7 s as a pytest case on a "
                "pool host at load ~0.7-0.8 per core; 10x that")
_MUTANT_BOUND = pytest.mark.slow_test(
    120, reason="one rig run scoped to one scenario: slowest measured 6.3 s on the same host; about 19x that")


@pytest.mark.parametrize("name", [pytest.param("baseline", marks=_BASELINE_BOUND),
                                  *(pytest.param(m, marks=_MUTANT_BOUND) for m in MUTANTS)])
def test_e2e_rig_rejects_representative_fault_mutants(tmp_path, name):
    base = tmp_path / name
    (base / ".hermes").mkdir(parents=True)
    env = _env(base)
    if name != "baseline":
        env["KANBAN_ORACLE_MODULE_OVERRIDES"] = json.dumps({_SENDER[0]: str(_mutant_file(tmp_path, MUTANTS[name][0]))})
    out = base / "report.json"
    only = ("--only", ONLY[name]) if name != "baseline" else ()
    proc = _rig(env, "--out", str(out), *only, cwd=base)  # cwd outside any repository: the rig seeds its own
    assert out.exists() and out.stat().st_size, f"rig {name} rc={proc.returncode}, no report:\n{proc.stderr[-4000:]}"
    got = json.loads(out.read_text(encoding="utf-8"))
    assert proc.returncode == (0 if got["ok"] else 1), f"rig {name} rc={proc.returncode} ok={got['ok']}"
    if name != "baseline":
        _edits, expected, step = MUTANTS[name]
        assert got["scenarios_run"] == [ONLY[name]], got["scenarios_run"]
        assert got["phase"] == "check" and got["failed_check"] == expected and got["detail"].startswith(step), (
            f"mutant {name} must fail at {expected} ({step}), got phase={got['phase']} check={got['failed_check']} "
            f"scenario={got['scenario']}: {got['detail']}\n{got.get('traceback', '')[-2000:]}")
        return
    assert got["ok"] is True and got["phase"] == "run", json.dumps(got, indent=1)[:6000]
    from tests.live.kanban_mirror_rig import Rig

    assert got["scenarios_run"] == list(Rig.SCENARIOS), got["scenarios_run"]
    assert set(got["passed"]) == {"a.converge", "b.one_create", "c.silent", "d.scope"}, got["passed"]


def test_rig_entry_refuses_before_writing(tmp_path):
    """A mistyped --only, a profile-shaped home whose board would land in the parent root, and an
    existing --out file are each refused (rc 2) before the rig writes anything."""
    env = _env(tmp_path / "a")
    (tmp_path / "a" / ".hermes").mkdir(parents=True)
    out = tmp_path / "a" / "report.json"
    proc = _rig(env, "--only", "lifecylce", "--out", str(out), cwd=REPO)
    assert proc.returncode == 2 and "invalid choice" in proc.stderr and not out.exists(), proc.stderr[-2000:]
    assert not any((tmp_path / "a" / ".hermes").iterdir())

    root = tmp_path / "root"
    profile = root / "profiles" / "empty-profile"
    profile.mkdir(parents=True)
    env = {**_env(tmp_path / "b"), "HERMES_HOME": str(profile)}
    proc = _rig(env, "--out", str(tmp_path / "b.json"), cwd=REPO)
    assert proc.returncode == 2 and "outside the scratch home" in proc.stderr, proc.stderr[-2000:]
    assert [p.name for p in root.iterdir()] == ["profiles"], sorted(root.rglob("*"))  # no board in the parent
    assert [p.name for p in (root / "profiles").iterdir()] == ["empty-profile"]
    assert not (tmp_path / "b.json").exists()

    existing = tmp_path / "existing.yaml"
    existing.write_text("keep: me\n", encoding="utf-8")
    (tmp_path / "c" / ".hermes").mkdir(parents=True)
    proc = _rig(_env(tmp_path / "c"), "--out", str(existing), cwd=REPO)
    assert proc.returncode == 2 and "exists" in proc.stderr, proc.stderr[-2000:]
    assert existing.read_text(encoding="utf-8") == "keep: me\n"
    assert not any((tmp_path / "c" / ".hermes").iterdir())
