"""Revert one rule at a time in the sender and run its named matrix case (expect FAIL)."""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "hermes_cli/kanban_mirror_sender.py"
ORIG = SRC.read_text()

MUTANTS = {
    "b1_three_results": ("        return REJECTED_RESULT\n    return UNCERTAIN", "        return UNCERTAIN\n    return UNCERTAIN"),
    "b2_uncertain_by_readback": ("        return self._backoff(kind, key)  # uncertain: resolved by read-back (rule 2)",
                                 "        if _rate_limited(resp):\n            with _txn(self.state):\n                self.state.execute(\"DELETE FROM inflight WHERE board = ? AND kind = ? AND key = ?\", (b.slug, kind, key))\n            return None\n        return self._backoff(kind, key)"),
    "b3_rejected_never_replayed": ("        if result == REJECTED_RESULT:  # rule 3", "        if False:  # rule 3"),
    "b4_throttle_is_pacing": ("        result = classify(op, resp)\n", "        result = classify(op, resp)\n        if _rate_limited(resp):\n            raise _Halt(HALT_CONFIG)\n"),
    "b5_gate_at_the_wire": ("        self._pace(self.cfg.cost_of(op) + len(refs), 1 + len(refs))  # every wait happens here, first\n        for iid in refs:",
                            "        for iid in refs:"),
    "b6_moved_issue_quarantined": ("        \"\"\"Rule 6: the card whose issue is outside the destination team takes no further writes.\"\"\"\n",
                                   "        \"\"\"Rule 6.\"\"\"\n        raise _Halt(QUARANTINE_FOREIGN)\n"),
    "b7_pause_quiescence": ("    return all(not st[\"boards\"][b][\"uncertain\"]\n               and", "    return all(True\n               and"),
    "c_stale_overwrite_repaired": ("        verify_at = self.clock.now() + self.cfg.settle_delay_s if kind == \"card\" else None",
                                   "        verify_at = None"),
}

ok = True
try:
    for case, (a, b) in MUTANTS.items():
        if case == "b5_gate_at_the_wire":
            b = "        for iid in refs:"
            src = ORIG.replace(a, b, 1).replace(
                "        self._fresh_gate()\n        if b.paused:\n            raise _Stop(\"paused\")\n        with _txn(self.state):  # marked",
                "        self._pace(self.cfg.cost_of(op) + len(refs), 1 + len(refs))\n        self._fresh_gate()\n        if b.paused:\n            raise _Stop(\"paused\")\n        with _txn(self.state):  # marked", 1)
        else:
            src = ORIG.replace(a, b, 1)
        assert src != ORIG, case
        SRC.write_text(src)
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            f"tests/hermes_cli/test_kanban_mirror_sender.py::test_isolated_sender_fault_and_toggle_matrix[{case}]"],
                           cwd=REPO, capture_output=True, text=True)
        last = [l for l in r.stdout.splitlines() if l.strip()][-1]
        verdict = "CAUGHT" if r.returncode != 0 else "MISSED"
        ok &= r.returncode != 0
        print(f"{case}: rule reverted -> rc={r.returncode} {verdict} ({last})")
finally:
    SRC.write_text(ORIG)
print("ALL CAUGHT" if ok else "SOME MISSED")
