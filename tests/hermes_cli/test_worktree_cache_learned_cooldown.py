"""``refresh --all`` cooldown for a learned repo that fails over every transport (t_22f84468).

A learned repo (cloned here this week, not in ``worktree_cache.repos``) that GitHub refuses on every
transport (ANG-Ventures/claude-bridge on ACE-AI, 2026-12-16) was retried over HTTPS and SSH on every
timer pass. ``refresh --all`` now skips it for a bounded cooldown, and says so on every pass.

Hermetic: HOME, HERMES_HOME, TMPDIR, the mirrors root, the templates root, the ledger, the create log
and the inbox are all redirected under the test's own tmp dir, and the fixture asserts it before any
test body runs. "GitHub" is local bare repos reached through ``url.<x>.insteadOf``; an unreachable
transport points at a directory that does not exist. Time is a synthetic clock (``wc._clock``).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from hermes_cli import kanban_clone as kc
from hermes_cli import worktree_cache as wc

SLUG = "Kyzcreig/demo"
URL = f"https://github.com/{SLUG}.git"
T0 = 1_900_000_000.0


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    paths = {
        "HOME": root / "home",
        "HERMES_HOME": root / "home" / ".hermes",
        "TMPDIR": root / "tmp",
        kc.MIRRORS_ENV: root / "mirrors",
        kc.HOOKS_ROOT_ENV: root / "no-hooks-root",
        wc.ENV_TEMPLATES: root / "templates",
        wc.LEDGER_ENV: root / "state" / "clone-fallback.jsonl",
        wc.ENV_LOG: root / "state" / "worktree-cache.jsonl",
        wc.ENV_INBOX_STATE: root / "state" / "worktree-cache-inbox",
        "GIT_CONFIG_GLOBAL": root / "home" / ".gitconfig",
    }
    # Git reads no inherited state: no GIT_DIR/GIT_WORK_TREE from a calling hook, no GIT_CONFIG_PARAMETERS or
    # GIT_CONFIG_COUNT rewrite from the parent, no user/system config, and no transport but file://.
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    paths["XDG_CONFIG_HOME"] = root / "home" / ".config"
    for key, p in paths.items():
        monkeypatch.setenv(key, str(p))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for d in ("HOME", "HERMES_HOME", "TMPDIR"):
        paths[d].mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv(wc.ENV_INBOX_CMD, "0")             # never file an inbox item
    monkeypatch.delenv(wc.ENV_SWITCH, raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(paths["TMPDIR"]))
    monkeypatch.setattr(wc, "WEBHOOKS_ENV", paths["HOME"] / ".config" / "fleet-crons-webhooks.env")
    monkeypatch.setattr(wc, "_PROBE_CACHE", {})
    clock = {"now": T0}
    monkeypatch.setattr(wc, "_clock", lambda: clock["now"], raising=False)

    # Every writable target the code under test resolves must be inside the scratch root.
    resolved = [Path.home(), Path(tempfile.gettempdir()), kc.mirrors_root(), wc.default_templates_root(),
                *wc.templates_roots(), wc.ledger_path(), wc.log_path(), wc._inbox_marker(SLUG), wc.WEBHOOKS_ENV,
                wc.repo_dir(SLUG)]
    for p in resolved:
        assert Path(p).resolve().is_relative_to(root), f"writable target outside scratch: {p}"
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS"} & set(os.environ)
    assert wc._inbox_argv() is None

    src = root / "src"
    work = src / "work" / "demo"
    work.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "a.txt").write_text("a\n")
    _git("add", "-A", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1", cwd=work)
    (src / "Kyzcreig").mkdir()
    _git("clone", "-q", "--bare", str(work), str(src / "Kyzcreig" / "demo.git"))
    (root / "ws").mkdir()

    s = wc.Settings(enabled=True, scopes=("kanban_clone",), repos=())
    monkeypatch.setattr(wc, "settings", lambda cfg=None: s)

    calls = []
    real_git = wc._git

    def counting_git(*args, **kw):
        if args and args[0] in ("clone", "fetch"):
            calls.append(args[0])
        return real_git(*args, **kw)

    monkeypatch.setattr(wc, "_git", counting_git)

    ctx = {"root": root, "src": src, "clock": clock, "s": s, "calls": calls, "mp": monkeypatch}
    _reach(ctx, True)
    return ctx


def _reach(ctx, up: bool):
    """Both GitHub transports reach the local origins (*up*) or a directory that does not exist."""
    target = ctx["src"] if up else ctx["root"] / "unreachable"
    mp = ctx["mp"]
    mp.setenv("GIT_CONFIG_COUNT", "2")
    mp.setenv("GIT_CONFIG_KEY_0", f"url.file://{target}/.insteadOf")
    mp.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    mp.setenv("GIT_CONFIG_KEY_1", f"url.file://{target}/.insteadOf")
    mp.setenv("GIT_CONFIG_VALUE_1", "git@github.com:")


def _learn(ctx, ts, **extra):
    """One create-log row for SLUG at *ts* (synthetic time): the repo is learned."""
    p = Path(os.environ[wc.ENV_LOG])
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps({"ts": ts, "caller": "kanban_clone", "repo": SLUG, "mode": "clone", "cow": False,
                            "reason": "no_template", **extra}) + "\n")


def _run(ctx, capsys, *argv):
    ctx["calls"].clear()
    p = argparse.ArgumentParser()
    wc.add_arguments(p)
    args = p.parse_args(["refresh", *argv])
    rc = args.func(args)
    cap = capsys.readouterr()
    rows = [json.loads(x) for x in cap.out.splitlines() if x.startswith("{")]
    rows += [json.loads(x) for x in cap.err.splitlines() if x.startswith("{")]
    return rc, [r for r in rows if r.get("repo") == SLUG], list(ctx["calls"])


def _cooldown_file():
    return wc.repo_dir(SLUG) / wc.LEARNED_COOLDOWN


# --------------------------------------------------------------------------- failing-first reproducer


def test_learned_repo_failing_every_transport_is_not_retried_on_the_next_pass(scratch, capsys):
    """Base behaviour (the ACE-AI claude-bridge case): every --all pass re-tries HTTPS and SSH. Now the
    second pass inside the cooldown makes no clone/fetch, reports status=cooldown, and still exits 1."""
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert rc == 1 and [r["status"] for r in rows] == ["error"], rows
    assert calls.count("clone") == 2                               # https, ssh
    scratch["clock"]["now"] = T0 + 60
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert calls == [], calls
    assert rc == 1, "a skipped learned repo must never read as success"
    assert [r["status"] for r in rows] == ["cooldown"], rows
    r = rows[0]
    assert r["learned"] is True and r["until"] == T0 + wc.LEARNED_COOLDOWN_BASE_S and r["failures"] == 1
    assert "https" in r["error"] and "ssh" in r["error"]
    assert "://" not in json.dumps(r) and "github.com" not in json.dumps(r)


# --------------------------------------------------------------------------- bounds


def test_delay_doubles_and_is_capped_at_one_hour(scratch, capsys):
    _reach(scratch, False)
    seen = []
    now = T0
    for _ in range(5):
        _learn(scratch, now - 1)        # keep it learned; a row older than the failure is not new learning
        scratch["clock"]["now"] = now
        rc, rows, calls = _run(scratch, capsys, "--all")
        assert rc == 1 and rows[0]["status"] == "error" and calls, rows
        cd = json.loads(_cooldown_file().read_text())
        seen.append(cd["until"] - cd["failed_at"])
        now = cd["until"]               # due again exactly at until
    assert seen == [900.0, 1800.0, 3600.0, 3600.0, 3600.0]
    assert max(seen) <= 3600.0


def test_delay_is_capped_at_learning_expiry(scratch, capsys):
    """The repo stops being learned LEARN_WINDOW_S after its newest log row: the cooldown never outlives that."""
    last = T0 - wc.LEARN_WINDOW_S + 300                    # learning expires 300 s from now
    _learn(scratch, last)
    _reach(scratch, False)
    rc, rows, _ = _run(scratch, capsys, "--all")
    assert rc == 1
    cd = json.loads(_cooldown_file().read_text())
    assert cd["until"] == last + wc.LEARN_WINDOW_S == T0 + 300


def test_a_tampered_until_is_still_capped(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    cd = json.loads(_cooldown_file().read_text())
    cd["until"] = T0 + 10 * 86400
    _cooldown_file().write_text(json.dumps(cd))
    scratch["clock"]["now"] = T0 + 3600                     # one hour after the failure: due regardless
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"failed_at": "x", "until": 1}',
    # numerically malformed rows must not hold (or shorten the next hold): a negative count, NaN, until < failed_at
    json.dumps({"failed_at": T0 - 1, "until": T0 + 900, "failures": -40}),
    '{"failed_at": NaN, "until": 1e30, "failures": 1}',
    json.dumps({"failed_at": T0 - 1, "until": T0 - 2, "failures": 1}),
])
def test_an_unreadable_cooldown_file_means_retry(scratch, capsys, content):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    wc.repo_dir(SLUG).mkdir(parents=True)
    _cooldown_file().write_text(content)
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


def test_a_cooldown_symlink_is_ignored_and_never_written_through(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    rdir = wc.repo_dir(SLUG)
    rdir.mkdir(parents=True)
    target = scratch["root"] / "keep.json"
    target.write_text(json.dumps({"failed_at": T0, "until": T0 + 3600, "failures": 1}))
    _cooldown_file().symlink_to(target)
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"           # the link did not suppress the attempt
    assert json.loads(target.read_text())["until"] == T0 + 3600
    assert not _cooldown_file().is_symlink()


# --------------------------------------------------------------------------- invalidation


def test_recovery_builds_and_clears_the_cooldown(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    assert _cooldown_file().exists()
    _reach(scratch, True)
    scratch["clock"]["now"] = T0 + wc.LEARNED_COOLDOWN_BASE_S
    rc, rows, _ = _run(scratch, capsys, "--all")
    assert rc == 0 and [r["status"] for r in rows] == ["built"], rows
    assert not _cooldown_file().exists()
    assert wc.is_learned(wc.repo_dir(SLUG))


def test_clock_rollback_invalidates(scratch, capsys):
    _learn(scratch, T0 - 3600)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["clock"]["now"] = T0 - 10                       # the clock went back past failed_at
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


def test_new_learning_invalidates(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["clock"]["now"] = T0 + 60
    _learn(scratch, T0 + 30)                                # cloned again after the failure
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


def test_a_failed_fallback_clone_is_not_new_learning(scratch, capsys):
    """A worker's plain clone of the same unreachable repo after the failure logs a row with rc != 0. That is
    not new learning: before, every such clone voided the hold and the next pass retried both transports."""
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["clock"]["now"] = T0 + 60
    _learn(scratch, T0 + 30, rc=128)                        # a fallback clone that failed too
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert calls == [] and rc == 1 and [r["status"] for r in rows] == ["cooldown"], (calls, rows)
    _learn(scratch, T0 + 40, rc=0)                          # a clone that worked: new learning, retry now
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


def test_an_unsupported_opts_row_logged_before_its_clone_is_not_new_learning(scratch, capsys):
    """Until t_cf412c69 an unsupported_opts row was logged (no rc) BEFORE its plain clone ran, so the row says nothing
    about success. A held learned repo stays held after one; a clone that worked (rc 0) still clears the hold."""
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["clock"]["now"] = T0 + 60
    _learn(scratch, T0 + 30, reason="unsupported_opts", opts=["--depth=1"])   # pre-clone row, no rc
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert calls == [] and rc == 1 and [r["status"] for r in rows] == ["cooldown"], (calls, rows)
    _learn(scratch, T0 + 40, rc=0)
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error"


@pytest.mark.parametrize("fault", ["checkout", "empty_origin", "config"])
def test_a_post_clone_fault_is_not_a_transport_failure(scratch, capsys, monkeypatch, fault):
    """The clone over each transport works, then a later step fails: not an exhausted transport, so no hold."""
    def boom(*a, **k):
        raise RuntimeError(f"{fault} failed")

    target = {"checkout": "_write_meta", "empty_origin": "_origin_head", "config": "_assert_template_config"}[fault]
    monkeypatch.setattr(wc, target, boom)
    _learn(scratch, T0 - 60)
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert rc == 1 and rows[0]["status"] == "error" and calls.count("clone") == 2, (rows, calls)
    assert not _cooldown_file().exists()
    scratch["clock"]["now"] = T0 + 60
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert rc == 1 and calls.count("clone") == 2 and rows[0]["status"] == "error", (rows, calls)


def test_the_hold_starts_at_the_failure_not_at_the_pass_start(scratch, capsys, monkeypatch):
    """A slow pass: each clone attempt takes 100 s of synthetic time. The hold is measured from the failure."""
    real = wc._git

    def slow(*args, **kw):
        if args and args[0] == "clone":
            scratch["clock"]["now"] += 100
        return real(*args, **kw)

    monkeypatch.setattr(wc, "_git", slow)
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    cd = json.loads(_cooldown_file().read_text())
    assert cd["failed_at"] == T0 + 200 and cd["until"] == T0 + 200 + wc.LEARNED_COOLDOWN_BASE_S, cd


def test_the_hold_is_checked_against_the_clock_when_the_repo_is_reached(scratch, capsys, monkeypatch):
    """The pass starts inside the hold but reaches the repo after it ended: the repo is due."""
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    ticks = iter([T0 + wc.LEARNED_COOLDOWN_BASE_S - 50])       # pass start: still held
    monkeypatch.setattr(wc, "_clock", lambda: next(ticks, T0 + wc.LEARNED_COOLDOWN_BASE_S + 50))
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error", (calls, rows)


def test_the_cooldown_is_read_from_the_fd_that_was_checked(scratch, capsys, monkeypatch):
    """The file is swapped for a symlink to a valid hold after a path check: what is read must be what was
    checked, so the link is refused (unknown state) and the repo is retried."""
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    rdir = wc.repo_dir(SLUG)
    rdir.mkdir(parents=True)
    target = scratch["root"] / "keep.json"
    target.write_text(json.dumps({"failed_at": T0 - 1, "until": T0 + 3600, "failures": 1}))
    _cooldown_file().symlink_to(target)
    real_lstat = os.lstat
    reg = os.stat(target)                                      # a regular-file stat: what a racing check saw

    def racing_lstat(path, *a, **k):
        return reg if Path(path) == _cooldown_file() else real_lstat(path, *a, **k)

    monkeypatch.setattr(os, "lstat", racing_lstat)
    _, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rows[0]["status"] == "error", (calls, rows)


def test_config_promotion_invalidates_and_clears(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["s"].repos = (SLUG,)                            # promoted into worktree_cache.repos
    scratch["clock"]["now"] = T0 + 60
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert calls and rc == 1 and rows[0]["status"] == "error" and "learned" not in rows[0]
    assert not _cooldown_file().exists()


# --------------------------------------------------------------------------- never suppressed


def test_explicit_refresh_is_never_suppressed_and_clears_on_success(scratch, capsys):
    _learn(scratch, T0 - 60)
    _reach(scratch, False)
    _run(scratch, capsys, "--all")
    scratch["clock"]["now"] = T0 + 60
    rc, rows, calls = _run(scratch, capsys, "--repo", SLUG)
    assert calls and rc == 1 and rows[0]["status"] == "error"
    assert _cooldown_file().exists()                        # an explicit failure does not extend it
    assert json.loads(_cooldown_file().read_text())["failures"] == 1
    _reach(scratch, True)
    rc, rows, _ = _run(scratch, capsys, "--repo", SLUG)
    assert rc == 0 and rows[0]["status"] == "built"
    assert not _cooldown_file().exists()


def test_a_configured_repo_failing_is_retried_every_pass(scratch, capsys):
    scratch["s"].repos = (SLUG,)
    _reach(scratch, False)
    for i in range(3):
        scratch["clock"]["now"] = T0 + i
        rc, rows, calls = _run(scratch, capsys, "--all")
        assert calls and rc == 1 and rows[0]["status"] == "error"
    assert not _cooldown_file().exists()


def test_a_usable_learned_template_survives_the_cooldown(scratch, capsys, monkeypatch):
    """Built while reachable, then every transport fails: the generation stays current and creates still copy
    from it while refresh is in cooldown."""
    def fake(src_dir, names, dst_dir):
        for n in names:
            s = Path(src_dir) / n
            if s.is_symlink():
                os.symlink(os.readlink(s), Path(dst_dir) / n)
            elif s.is_dir():
                shutil.copytree(s, Path(dst_dir) / n, symlinks=True)
            else:
                shutil.copy2(s, Path(dst_dir) / n)

    monkeypatch.setattr(wc, "_clone_entries", fake)
    monkeypatch.setattr(wc, "cow_probe", lambda d: True)
    _learn(scratch, T0 - 60)
    rc, rows, _ = _run(scratch, capsys, "--all")
    assert rc == 0 and rows[0]["status"] == "built"
    gen = wc.current_gen(wc.repo_dir(SLUG))
    _reach(scratch, False)
    scratch["clock"]["now"] = T0 + 1000
    rc, rows, _ = _run(scratch, capsys, "--all")
    assert rc == 1 and rows[0]["status"] == "error"
    scratch["clock"]["now"] = T0 + 1060
    rc, rows, calls = _run(scratch, capsys, "--all")
    assert rc == 1 and rows[0]["status"] == "cooldown" and calls == []
    assert wc.current_gen(wc.repo_dir(SLUG)) == gen and wc.template_problem(gen) is None
    assert wc.is_learned(wc.repo_dir(SLUG))                 # creates still select it
    # A create registers with git from the origin/mirror (unchanged here), so it needs GitHub back; it then copies
    # from the SAME generation instead of falling back.
    _reach(scratch, True)
    dest = scratch["root"] / "ws" / "a"
    s = wc.Settings(enabled=True, scopes=("kanban_clone",), repos=())
    assert wc.clone(URL, str(dest), caller="kanban_clone", s=s) == 0
    assert (dest / "a.txt").read_text() == "a\n"
    row = json.loads(Path(os.environ[wc.ENV_LOG]).read_text().splitlines()[-1])
    assert row["cow"] is True and row["repo"] == SLUG, row
    assert wc.current_gen(wc.repo_dir(SLUG)) == gen


def _clone_cli(ctx, url, name, *opts):
    return wc.kanban_clone_entry(url, str(ctx["root"] / "ws" / name), opts)


@pytest.mark.parametrize("opts", [(), ("--depth=1",)], ids=["plain", "unsupported_opts"])
def test_a_clone_that_never_worked_is_not_learned(scratch, capsys, opts):
    """A renamed or mistyped slug (Kyzcreig/claude-api-proxy, ANG-Ventures/command-center-aux) that git refuses
    must not make every later ``refresh --all`` fail for LEARN_WINDOW_S (t_cf412c69)."""
    assert _clone_cli(scratch, "https://github.com/Kyzcreig/gone.git", "gone", *opts) != 0
    assert wc.learned_repos(scratch["s"]) == []
    assert _clone_cli(scratch, URL, "demo", *opts) == 0
    assert wc.learned_repos(scratch["s"]) == [SLUG]


def test_a_repo_that_worked_stays_learned_after_a_failed_clone(scratch):
    """A repo that stops answering after a clone that worked is still learned: its failure keeps being reported."""
    _learn(scratch, T0 - 60, rc=0)
    _learn(scratch, T0 - 30, rc=128)
    assert wc.learned_repos(scratch["s"], now=T0) == [SLUG]
