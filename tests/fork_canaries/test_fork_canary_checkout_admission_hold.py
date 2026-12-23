"""Fork canary G05: a gateway configured for the shared-checkout hold starts no turn while the checkout moves.

``gateway/checkout_admission.py`` is fork-only. Its tests hand the runner a ready-made gate, so they stay green
when ``GatewayRunner._checkout_admission_gate`` (gateway/run.py) stops building one from config.yaml: the operator
runs ``hold``, and the gateway keeps starting turns on files that are being replaced. Here the gate comes only
from config.yaml and the hold only from the operator CLI.

RED-proven 2026-12-22 (card t_a0af515e): ``gate = None`` in place of ``process_gate("gateway")``, the method
returning None, and the ``run_inbound.py`` consumer removed.
"""

import pytest

from gateway import checkout_admission
from gateway.run import _CronDispatchGate
from tests.fork_canaries._gateway_turn_rig import GatewayBoot


@pytest.fixture
def held_gateway(monkeypatch, tmp_path):
    hold_dir = tmp_path / "admission"
    (tmp_path / "config.yaml").write_text(
        f"checkout_admission:\n  enabled: true\n  dir: {hold_dir}\n"
        "  consumers:\n    gateway: gateway:canary\n", encoding="utf-8")
    checkout_admission._reset_process_gates_for_tests()
    boot = GatewayBoot(monkeypatch, tmp_path)

    def operator(*argv):
        assert checkout_admission.main(["--dir", str(hold_dir), *argv]) == 0

    yield boot, operator
    checkout_admission._reset_process_gates_for_tests()


@pytest.mark.asyncio
async def test_message_during_a_hold_gets_the_maintenance_reply_and_no_turn(held_gateway):
    boot, operator = held_gateway
    operator("hold", "--owner", "canary", "--expect", "gateway:canary")
    await boot.deliver("during", message_id="1")
    assert boot.turns == [], "a turn started while the shared checkout was held"
    assert len(boot.replies) == 1 and "maintenance" in boot.replies[0], boot.replies

    operator("release", "--owner", "canary")
    await boot.deliver("after", message_id="2")
    assert len(boot.turns) == 1 and "answer to" in boot.replies[-1], "the released gateway did not resume"


def test_cron_dispatch_is_refused_during_a_hold(held_gateway):
    boot, operator = held_gateway
    gate = _CronDispatchGate(boot.runner)
    operator("hold", "--owner", "canary", "--expect", "gateway:canary")
    assert gate.admit() is None, "cron may still dispatch jobs while the shared checkout is held"
    operator("release", "--owner", "canary")
    release = gate.admit()
    assert callable(release)
    release()
