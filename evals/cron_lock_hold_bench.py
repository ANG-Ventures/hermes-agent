"""How long one ``mark_job_run`` holds ``cron/.jobs.lock``, with cron overrides unset and with ``only``.

    python evals/cron_lock_hold_bench.py [--seed <HERMES_HOME>]

48 samples per mode (order 0, only, only, 0; two processes of 12 marks each contend for the lock per round), on
a scratch store that is deleted afterwards. A hold runs from the flock being granted to its release, the wait is
not in it. Without ``--seed`` the store is synthetic (940 jobs, 1.5 KB prompts). With it, the cron store of that
home is copied once (``cron.store_pair.capture``, which holds its jobs lock while it copies) and only the copy
is written.
In every round 20 jobs are paused and each marked job has a changed model, so ``only`` has records to apply.
Exit 1 when the median hold with ``only`` is over twice the one without.
"""

import argparse
import fcntl
import multiprocessing as mp
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROUNDS = ("0", "only", "only", "0")
PROCESSES, MARKS, PAUSED, SYNTHETIC_JOBS = 2, 12, 20, 940


def synthetic_store(home: Path) -> None:
    set_mode(home, "0")
    from cron import jobs

    jobs.save_jobs([{
        "id": f"{i:012x}", "name": f"bench {i}", "prompt": f"job {i} " + "lorem ipsum " * 125, "skills": [],
        "skill": None, "model": "model-a", "provider": "prov-a", "base_url": None, "script": None, "no_agent": False,
        "schedule": {"kind": "interval", "minutes": 5, "display": "every 5m"}, "schedule_display": "every 5m",
        "repeat": {"times": None}, "enabled": True, "state": "scheduled", "paused_at": None, "paused_reason": None,
        "created_at": "2026-10-01T00:00:00-07:00", "deliver": "local", "origin": None,
        "last_run_at": "2026-10-01T00:00:00-07:00", "last_status": "ok",
    } for i in range(SYNTHETIC_JOBS)])


def set_mode(home: Path, mode: str) -> None:
    os.environ.update(HERMES_HOME=str(home), HERMES_CRON_DEFINITIONS_ONLY="1")
    os.environ.pop("HERMES_CRON_OVERRIDES", None)
    if mode != "0":
        os.environ["HERMES_CRON_OVERRIDES"] = mode


def prepare(home: Path, mode: str) -> list[str]:
    """The jobs to mark. Both modes get the same edits: ``only`` keeps them as records, unset in jobs.json."""
    from cron import jobs

    recurring = [j["id"] for j in jobs.load_jobs()
                 if j.get("enabled") and j["schedule"]["kind"] == "interval" and not (j.get("repeat") or {}).get("times")]
    marked, paused = recurring[:PROCESSES], recurring[PROCESSES:PROCESSES + PAUSED]
    with jobs._jobs_lock():
        rows = jobs.load_jobs()
        for job in rows:
            if job["id"] in marked:
                job["model"] = "bench-model"
            elif job["id"] in paused:
                job.update(enabled=False, state="paused", paused_reason="bench")
        jobs.save_jobs(rows)
    for job_id in marked:
        assert jobs.mark_job_run(job_id, True)
    jobs.maybe_flush_runtime_mirror(force=True)
    with jobs._rs.connect(home / "cron") as conn:
        assert conn is not None
        overrides = len(jobs._rs.read_records(conn).overrides)
    assert overrides >= len(marked) + len(paused) if mode == "only" else overrides == 0, (mode, overrides)
    return marked


def worker(home: Path, mode: str, job_id: str, barrier, out) -> None:
    set_mode(home, mode)
    from cron import jobs

    lock_file, flock = jobs._jobs_lock_file(), fcntl.flock
    assert lock_file.resolve() == (home / "cron/.jobs.lock").resolve() and jobs._rs.overrides_mode() == mode
    holds: list[float] = []
    granted = float("-inf")

    def timed(fd, flags):
        nonlocal granted
        ours = os.path.samestat(os.fstat(fd if isinstance(fd, int) else fd.fileno()), os.stat(lock_file))
        if ours and flags == fcntl.LOCK_UN:
            holds[-1] += (time.perf_counter() - granted) * 1000
        flock(fd, flags)
        if ours and flags != fcntl.LOCK_UN:
            granted = time.perf_counter()

    assert jobs.mark_job_run(job_id, True)  # imports and the first parse are not what is measured
    fcntl.flock = timed
    barrier.wait(timeout=120)
    for _ in range(MARKS):
        holds.append(0.0)
        assert jobs.mark_job_run(job_id, True)
    shown = jobs.get_job(job_id)
    assert shown is not None and shown["model"] == "bench-model" and shown["last_status"] == "ok"
    out.put((os.getpid(), holds))


def bench_round(mode: str, seed: Path | None) -> tuple[list[int], list[float]]:
    ctx = mp.get_context("spawn")
    with tempfile.TemporaryDirectory(prefix="cron-lock-hold-") as tmp:
        home = Path(tmp)
        shutil.copytree(seed, home / "cron") if seed else synthetic_store(home)
        (home / ".env").write_text("HERMES_CRON_DEFINITIONS_ONLY=1\n"
                                   + (f"HERMES_CRON_OVERRIDES={mode}\n" if mode != "0" else ""))
        set_mode(home, mode)
        marked = prepare(home, mode)
        out, barrier = ctx.Queue(), ctx.Barrier(PROCESSES)
        procs = [ctx.Process(target=worker, args=(home, mode, job_id, barrier, out)) for job_id in marked]
        for p in procs:
            p.start()
        found = [out.get(timeout=300) for _ in procs]
        for p in procs:
            p.join(60)
            assert p.exitcode == 0, p.exitcode
    return [pid for pid, _ in found], [hold for _, holds in found for hold in holds]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=Path, help="home whose cron store to copy")
    args = parser.parse_args()
    samples: dict[str, list[float]] = {"0": [], "only": []}
    with tempfile.TemporaryDirectory(prefix="cron-lock-hold-seed-") as tmp:
        seed = Path(tmp, "cron") if args.seed else None
        if seed:
            from cron.store_pair import capture

            assert capture(args.seed, seed), f"no cron store in {args.seed}"
            retired = args.seed / "cron" / "retired.json"  # without it a removed job's row reads as a lost job
            if retired.is_file():
                shutil.copy2(retired, seed)
        for mode in ROUNDS:
            pids, holds = bench_round(mode, seed)
            samples[mode] += holds
            print(f"round overrides={mode} pids={pids} ms={[round(h, 2) for h in holds]}", flush=True)
    print("\noverrides  n   median ms  p95 ms   max ms")
    for mode, holds in samples.items():
        p95 = statistics.quantiles(holds, n=20)[-1]
        print(f"{'unset' if mode == '0' else mode:<9}  {len(holds)}  {statistics.median(holds):>9.2f}"
              f"  {p95:>7.2f}  {max(holds):>7.2f}")
    ratio = statistics.median(samples["only"]) / statistics.median(samples["0"])
    print(f"only / unset = {ratio:.2f} (limit 2)")
    return int(ratio > 2)


if __name__ == "__main__":
    raise SystemExit(main())
