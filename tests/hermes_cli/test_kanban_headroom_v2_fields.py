"""kanban_headroom probe adapters forward scorer v2 inputs (t_f8a3b6c3; Prism fd116a11e14a on hermes-agent#2104).

``sample_fields()`` + ``sample_from_detail()`` build the Sample the dispatcher's in-process path scores. They must
carry d_threads, runnable_ewma, procs_running and psi_cpu_some60, or a v2 scorer gates on uncorrected load (PSI avg60
is carried for reporting; since hermes-home t_0b67f5cd it closes nothing).
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_headroom as kh
from hermes_cli.fleet_placement import placement

T0 = 1_792_400_000.0


def _detail(**extra):
    doc = {"at": T0 - 5, "mem_available_gb": 80.0, "psi_cpu_some10": 1.0, "psi_mem_some10": 0.0, "system_pct": 2.0}
    doc.update(extra)
    d = kh.sample_fields(30.0, T0, json.dumps(doc), stale_after_s=60.0, local_now=T0)
    d["load1"] = 30.0
    return d


def test_probe_carries_the_v2_fields_into_the_sample():
    s = kh.sample_from_detail(_detail(d_threads=20, runnable_ewma=6.5, procs_running=9, psi_cpu_some60=30.0))
    assert (s.d_threads, s.runnable_ewma, s.procs_running, s.psi_cpu_some60) == (20, 6.5, 9, 30.0)
    assert s.occupancy == (6.5, "runnable_ewma")
    assert s.load == 10.0          # load1 30 net of 20 D-state threads


def test_probe_without_the_fields_is_unmeasured_not_zero():
    s = kh.sample_from_detail(_detail())
    assert (s.d_threads, s.runnable_ewma, s.procs_running, s.psi_cpu_some60) == (None, None, None, None)
    assert s.occupancy == (30.0, "load")


def test_v2_scorer_carries_psi_avg60_but_never_closes_on_it():
    """hermes-home t_0b67f5cd (#16814, re-vendored t_40afccc6): PSI cpu is reported, never a refusal."""
    spec = placement.HostSpec(name="h", cores=16, threads=32, mem_total_gb=121, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=(), scorer="v2", mt_yield=1.3)
    fp = placement.Footprint(ram_gb=3, threads=2)
    hot = kh.sample_from_detail(_detail(procs_running=5, psi_cpu_some60=30.0))
    assert hot.psi_cpu_some60 == 30.0
    h = placement.headroom(spec, hot, fp, consumer="kanban", closed_when={"psi_cpu_some10": 40.0})
    assert h.eligible and "psi" not in h.reason
    ok = kh.sample_from_detail(_detail(procs_running=5, d_threads=25))
    h = placement.headroom(spec, ok, fp, consumer="kanban", closed_when={"psi_cpu_some10": 40.0})
    assert h.eligible and h.occupancy == 4.0      # procs_running - 1, not the raw load 30


def test_probe_carries_the_power_block_to_an_ac_only_host():
    """Prism 24ab4994fb91: sample_fields()/sample_from_detail() dropped the pressure document's ``power`` block, so a
    ``power_policy: ac_only`` host read ``closed:power unmeasured`` on every pick, AC-powered and awake or not."""
    spec = placement.HostSpec(name="mbp", cores=12, threads=18, mem_total_gb=48, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=(), power_policy="ac_only")
    awake = kh.sample_from_detail(_detail(power={"source": "ac", "sleep_disabled": True}))
    assert (awake.power_source, awake.sleep_disabled) == ("ac", True)
    assert placement.power_refusal(spec, awake) is None
    battery = kh.sample_from_detail(_detail(power={"source": "battery", "sleep_disabled": True}))
    assert placement.power_refusal(spec, battery) == "closed:power battery (power_policy ac_only)"
    for bad in (None, "ac", {"source": "mains", "sleep_disabled": 1}):     # absent / malformed = unmeasured, closed
        s = kh.sample_from_detail(_detail(**({} if bad is None else {"power": bad})))
        assert (s.power_source, s.sleep_disabled) == (None, None)
        assert placement.power_refusal(spec, s) == "closed:power unmeasured (power_policy ac_only)"


def test_probe_carries_the_fleet_block_to_a_fleet_capped_host():
    """Prism ae0dcf2b0566: sample_fields()/sample_from_detail() dropped the pressure document's ``fleet`` block and
    its measured ``mem_total_gb``, so a host with hosts.<id>.fleet_cap read ``unmeasured:fleet_cap_*`` on every probe
    under utilization admission, idle or not (a percent RAM cap fails closed on a total filled from the table)."""
    from hermes_cli.fleet_placement import admission

    need = admission.Estimate(cpus=1.0, ram_gb=1.0)
    fp = placement.Footprint(ram_gb=1, threads=1)

    def verdict(cap, **extra):
        spec = placement.HostSpec(name="h", cores=8, threads=16, mem_total_gb=128, mem_reserve_gb=0, cores_reserve=0,
                                  ceilings={"kanban": 4}, aliases=(), fleet_cap=cap)
        doc = {"ncpu": 16, "cpu_busy": 0.0, "mem_available_gb": 64.0, "psi_cpu_some10": 0.0, "psi_cpu_some60": 0.0,
               "psi_mem_some10": 0.0, "psi_io_some10": 0.0, "procs": 100, "maxproc": 100000, **extra}
        s = kh.sample_from_detail(_detail(**doc))
        return s, placement.headroom(spec, s, fp, consumer="kanban", closed_when={}, now=T0, mode="utilization",
                                     need=need)

    s, h = verdict((("cpus", 8),), fleet={"cpus": 0, "ram_gb": 0}, mem_total_gb=128.0)
    assert (s.fleet_cpus, s.fleet_ram_gb, s.mem_total_gb) == (0.0, 0.0, 128.0)
    assert h.eligible, h.reason
    _, h = verdict((("ram_gb", "50%"),), fleet={"cpus": 0, "ram_gb": 0}, mem_total_gb=128.0)
    assert h.eligible, h.reason
    _, h = verdict((("cpus", 8),), fleet={"cpus": 7.5, "ram_gb": 0}, mem_total_gb=128.0)    # measured, at the cap
    assert not h.eligible and "fleet_cap:cpus" in h.reason and "unmeasured" not in h.reason, h.reason
    for bad in (None, "x", {"cpus": -1, "ram_gb": float("nan")}):                            # absent / malformed
        s, h = verdict((("cpus", 8),), **({} if bad is None else {"fleet": bad}))
        assert (s.fleet_cpus, s.fleet_ram_gb) == (None, None)
        assert not h.eligible and h.reason.startswith("closed:unmeasured:fleet_cap_cpus"), h.reason
    _, h = verdict((("ram_gb", "50%"),), fleet={"cpus": 0, "ram_gb": 0})                     # no measured total
    assert not h.eligible and "unmeasured:fleet_cap_ram_gb" in h.reason, h.reason


def test_probe_carries_the_operator_reach_block():
    """Prism 6b2431641c99 (t_6c06df85): sample_fields()/sample_from_detail() dropped ``operator_reach``, so a fresh
    probe's ok:false never closed the worker consumers (reach_refusal returned None)."""
    away = kh.sample_from_detail(_detail(operator_reach={"ok": False, "endpoint": "studio-mint"}))
    assert (away.operator_reach, away.operator_endpoint) == (False, "studio-mint")
    assert placement.reach_refusal("kanban", away) == "closed:away (no reach to the operator host studio-mint)"
    home = kh.sample_from_detail(_detail(operator_reach={"ok": True, "endpoint": "studio-mint"}))
    assert placement.reach_refusal("kanban", home) is None
    unmeasured = kh.sample_from_detail(_detail(operator_reach={"ok": "yes"}))
    assert unmeasured.operator_reach is None and placement.reach_refusal("kanban", unmeasured) is None


def test_probe_carries_serving_to_a_closed_while_serving_host():
    """Prism 0e8402372c2d (+5 keys, hermes-agent#687): sample_fields()/sample_from_detail() dropped the sampler's
    ``serving`` bool, so every ``serving_policy: closed_while_serving`` host (the Sparks) read ``closed:serving
    unmeasured`` on the fresh-probe and in-process scorer paths, idle or not."""
    spec = placement.HostSpec(name="spark", cores=48, threads=48, mem_total_gb=121, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=(), serving_policy="closed_while_serving")
    fp = placement.Footprint(ram_gb=3, threads=2)
    idle = kh.sample_from_detail(_detail(serving=False))
    assert idle.serving is False and placement.serving_refusal(spec, idle) is None
    h = placement.headroom(spec, idle, fp, consumer="kanban", closed_when={})
    assert h.eligible, h.reason
    loaded = kh.sample_from_detail(_detail(serving=True))
    assert loaded.serving is True
    h = placement.headroom(spec, loaded, fp, consumer="kanban", closed_when={})
    assert not h.eligible and h.reason.startswith("closed:serving a model is loaded"), h.reason
    for bad in (None, "false", 0, 1):                     # absent / not a real bool = unmeasured, closed
        s = kh.sample_from_detail(_detail(**({} if bad is None else {"serving": bad})))
        assert s.serving is None
        h = placement.headroom(spec, s, fp, consumer="kanban", closed_when={})
        assert not h.eligible and h.reason.startswith("closed:serving unmeasured"), h.reason


def test_probe_carries_the_swap_fields_to_a_swap_return_host():
    """Prism e684d360c59e (t_9c0ad011): sample_fields()/sample_from_detail() dropped swap_total_gb, swap_used_gb and
    swap_return_gb, so a ``mem_swap_return: true`` host read ``unmeasured:swap_return_gb (absent)`` on every probe and
    gateway Kanban lost it, though the sampler sent valid readings."""
    from hermes_cli.fleet_placement import admission

    spec = placement.HostSpec(name="h", cores=16, threads=32, mem_total_gb=128, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=(), mem_swap_return=True)
    need = admission.Estimate(cpus=1.0, ram_gb=3.0)
    swap = {"swap_total_gb": 16.0, "swap_used_gb": 4.0, "swap_return_gb": 3.5}
    s = kh.sample_from_detail(_detail(ncpu=32, cpu_busy=0.1, mem_total_gb=128.0, psi_io_some10=0.0, **swap))
    assert (s.swap_total_gb, s.swap_used_gb, s.swap_return_gb) == (16.0, 4.0, 3.5)
    v = admission.admit(placement._sample_row(spec, s), need, [], host="h", limits=placement._limits(spec), now=T0)
    assert v.ok, v
    assert v.free["mem_gb"] == pytest.approx(80.0 - 3.5 - 3.0)
    s = kh.sample_from_detail(_detail())
    assert (s.swap_total_gb, s.swap_used_gb, s.swap_return_gb) == (None, None, None)
    v = admission.admit(placement._sample_row(spec, s), need, [], host="h", limits=placement._limits(spec), now=T0)
    assert not v.ok and "swap_return_gb (absent)" in v.reason, v


@pytest.mark.parametrize("field", ["swap_used_gb", "swap_return_gb", "swap_total_gb"])
@pytest.mark.parametrize("bad", ["1.0", True, float("nan")], ids=["str", "bool", "nan"])
def test_probe_keeps_a_malformed_swap_field_malformed_and_refuses(field, bad):
    """Prism 42b0aa7a6797 (t_9c0ad011): a PRESENT swap field that is not a finite number was turned into None by
    _num in both probe adapters. A None swap_used_gb reads as "absent, optional" to swap_return_check, so a
    mem_swap_return host was admitted on a bad probe. Both adapters carry the swap fields raw, as the collector
    (placement's own pressure-row path) does, and admission refuses the sample for swap."""
    from hermes_cli.fleet_placement import admission

    spec = placement.HostSpec(name="h", cores=16, threads=32, mem_total_gb=128, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=(), mem_swap_return=True)
    swap = {"swap_total_gb": 16.0, "swap_used_gb": 4.0, "swap_return_gb": 3.5, field: bad}
    s = kh.sample_from_detail(_detail(ncpu=32, cpu_busy=0.1, mem_total_gb=128.0, psi_io_some10=0.0, **swap))
    assert getattr(s, field) is not None      # carried as sent, not dropped to None (= absent)
    v = admission.admit(placement._sample_row(spec, s), admission.Estimate(cpus=1.0, ram_gb=3.0), [], host="h",
                        limits=placement._limits(spec), now=T0)
    assert not v.ok and "unmeasured:swap_return_gb" in v.reason and "absent" not in v.reason, v


@pytest.mark.parametrize("some60, reason", [(74.0, "saturated:psi_mem_some60"), (4.0, ""), (None, ""), ("74", "")],
                         ids=["stalled", "quiet", "not-reported", "malformed"])
def test_probe_carries_psi_mem_avg60_and_answers_as_the_pressure_path(some60, reason):
    """t_ea06b721 (Prism 87d9e6c3e81c): sample_fields()/sample_from_detail() dropped psi_mem_some60, so a pool host
    left a memory stall on avg10 here while samples_from_pressure() still refused it. No reading = the avg10 rule."""
    from hermes_cli.fleet_placement import admission

    spec = placement.HostSpec(name="h", cores=16, threads=32, mem_total_gb=128, mem_reserve_gb=0, cores_reserve=0,
                              ceilings={"kanban": 4}, aliases=())
    row = {"at": T0 - 5, "os": "linux", "ncpu": 32, "cpu_busy": 0.1, "mem_available_gb": 80.0, "mem_total_gb": 128.0,
           "load1": 30.0, "load5": 30.0, "system_pct": 2.0, "psi_cpu_some10": 1.0, "psi_mem_some10": 5.0,
           "psi_io_some10": 0.0, **({} if some60 is None else {"psi_mem_some60": some60})}
    probe = kh.sample_from_detail(_detail(**row))
    pressure = placement.samples_from_pressure({"hosts": {"h": row}}, now=T0)["h"]

    def verdict(s):
        return admission.admit(placement._sample_row(spec, s), admission.Estimate(cpus=1.0, ram_gb=3.0), [], host="h",
                               limits=placement._limits(spec), now=T0)

    v = verdict(probe)
    assert v.reason.startswith(reason) and v.ok is (not reason), v
    assert (v.ok, v.reason) == (verdict(pressure).ok, verdict(pressure).reason)
