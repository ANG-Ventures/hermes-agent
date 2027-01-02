"""Reader probe 12 for 3136 (delta 3): two real processes on one store; the note; replies that must be true."""
import json, os, random, subprocess, sys, time
from pathlib import Path
import pytest
from agent.i18n import t
from approval.gate import clear_session
from tests.gateway.test_routing_single_store import _file, _routes, _source, open_store  # noqa: F401
from tests.gateway.test_zz_probe4 import KEY, ROOT, down, nxt, seed
from tests.gateway.test_zz_probe6 import folder, names, new, on, reply, restart, row
WORKER = ROOT / "zz_w" / "zz_worker.py"  # not in ROOT: a script's own folder comes first on sys.path


class G:
    def __init__(self, folder, old=False):
        path = [str(ROOT / "zz_base")] * old + [str(ROOT)]
        self.p = subprocess.Popen([sys.executable, str(WORKER), str(folder), "zz_base" if old else ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(str(folder) + ".err", "a"), text=True, cwd=ROOT, env={**os.environ, "PYTHONPATH": os.pathsep.join(path)})
        self._read("READY")
    def _read(self, tag):
        for line in self.p.stdout:
            if line.startswith(tag): return line
        raise AssertionError("worker died")
    def send(self, w): self.p.stdin.write(w + "\n"); self.p.stdin.flush()
    def get(self): return json.loads(self._read("R ")[2:])
    def say(self, w): self.send(w); return self.get()[1]
    def quit(self): self.p.stdin.write("quit\n"); self.p.stdin.flush(); self.p.wait(60)


def fresh(folder):
    g = G(folder); r = g.say("msg"); g.quit(); return r


@pytest.mark.slow_test(900, reason="reader probe")
@pytest.mark.parametrize("was", ["off", "never", "on then off"])
@pytest.mark.parametrize("between", ["nothing", "old msg before its off", "old msg after its off"])
@pytest.mark.parametrize("word", ["off", "chat"], ids=["off from a client", "/yolo off in the chat"])
def test_case2_old_has_it_off(tmp_path, was, between, word):
    d = tmp_path / "sessions"
    seedg = G(d, old=True); seedg.say("msg")
    for w in {"off": ["off"], "never": [], "on then off": ["on", "off"]}[was]: seedg.say(w)
    seedg.quit()
    old, neu = G(d, old=True), G(d)
    print("START", old.say("msg"), neu.say("msg"))
    print("NEW ON", neu.say("on"), neu.say("msg"))
    if "before" in between: print("OLD MSG", old.say("msg"))
    print("OLD OFF SAID", old.say(word), "OLD STATUS", old.say("status"))
    if "after" in between: print("OLD MSG", old.say("msg"))
    live = neu.say("msg"); st = neu.say("status"); old.quit(); neu.quit()
    after = [fresh(d), fresh(d)]
    print("RESULT", word, "|", was, "|", between, "| new live", live, "status", st, "after restart", after)
    assert live is not True and True not in after, "ON"


@pytest.mark.slow_test(900, reason="reader probe")
def test_interleaved_200_rounds(tmp_path):
    """Two gateways of the head, two ONs and one OFF per round in random order and with random overlap."""
    d = tmp_path / "sessions"
    a, b = G(d), G(d); a.say("msg"); b.say("msg")
    rnd, bad, lost, overlapped, seq, errs = random.Random(7), [], 0, 0, 0, []
    for n in range(200):
        words = ["on", "on", "off"]; rnd.shuffle(words)
        plan = [(rnd.choice("ab"), w) for w in words]; gw = {"a": a, "b": b}
        gap = rnd.choice([0, 0, 0.002, 0.01, None])
        got = []
        if gap is None:
            for g, w in plan: gw[g].send(w); got.append((g, *gw[g].get()))
        else:
            for g, w in plan: gw[g].send(w); time.sleep(gap)
            for g in "ab": got += [(g, *gw[g].get()) for x, _ in plan if x == g]
        errs += [x for x in got if str(x[2]).startswith("ERR")]
        got.sort(key=lambda x: x[4]); last = got[-1]
        offs = [x for x in got if x[1] == "off"]
        clear = all(x[4] <= last[3] for x in got[:-1])   # every other command had ended before the last began
        la, lb = a.say("msg"), b.say("msg"); la2, lb2 = a.say("msg"), b.say("msg")
        disk = fresh(d) if n % 4 == 0 else la2
        state = {la, lb, la2, lb2, disk}
        if not clear: overlapped += 1
        else: seq += 1
        off_last = last[1] == "off" and clear
        if off_last and True in state: bad.append((n, plan, gap, state))
        if last[1] == "on" and clear and state != {True}: lost += 1
        if len({la2, lb2, disk}) > 1: bad.append((n, "DISAGREE", plan, gap, la2, lb2, disk, [x[2] for x in got]))
    a.quit(); b.quit()
    print("RESULT rounds 200 clear", seq, "overlapping", overlapped, "requested ON ended OFF", lost, "errors", errs[:3], len(errs), "BAD", len(bad), bad[:6])
    assert not [x for x in bad if x[1] != "DISAGREE"], bad


# ---- the note, and the reply, when things cannot be written
def _noperm(mp, s, what):
    """Real permissions or a full disk on the folder of records."""
    import gateway.yolo_grants as yg
    f = folder(s)
    if what == "folder read-only": os.chmod(f, 0o500); return lambda: os.chmod(f, 0o700)
    if what == "folder unreadable": os.chmod(f, 0); return lambda: os.chmod(f, 0o700)
    if what == "no new files (ENOSPC)":
        def full(self, name): raise OSError(28, "No space left on device")
        m = pytest.MonkeyPatch(); m.setattr(yg.YoloGrants, "_touch", full); return m.undo
    if what == "no new files, no deletes":
        import pathlib
        real = pathlib.Path.unlink
        def full(self, name): raise OSError(28, "No space left on device")
        def un(p, *a, **k):
            if p.parent.name == ".yolo": raise PermissionError("ro")
            return real(p, *a, **k)
        m = pytest.MonkeyPatch(); m.setattr(yg.YoloGrants, "_touch", full); m.setattr(pathlib.Path, "unlink", un); return m.undo
    return lambda: None


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("started", ["live", "outage start"])
@pytest.mark.parametrize("db", [None, "full", "writes", "reads", "writes+file", "full+file"])
@pytest.mark.parametrize("what", ["nothing", "folder read-only", "folder unreadable", "no new files (ENOSPC)", "no new files, no deletes"])
@pytest.mark.parametrize("after", ["kill", "file deleted", "same process"])
@pytest.mark.parametrize("act", ["off", "new"])
def test_safe_plain_off_is_true(open_store, monkeypatch, caplog, mirror, started, db, what, after, act):
    s = on(open_store); s.flush(); s.close_all_db_handles()
    s = open_store(write_sessions_json=mirror)
    if started == "live": _routes(s)
    undo = _noperm(monkeypatch, s, what)
    try:
        import contextlib
        with (down(monkeypatch, s, db) if db else contextlib.nullcontext()):
            try: said = reply(s, False) if act == "off" else new(s)
            except Exception as exc: said = "RAISED " + type(exc).__name__
            e = s._entries.get(KEY); print("LIVE", e and e.yolo)
    finally: undo()
    if "same" in after:
        s._state.routing_db_retry_at = 0.0
        s._ensure_loaded(); print("SAME", nxt(s))
    if "deleted" in after: _file(s).unlink(missing_ok=True)
    warned = "may be ON again" in caplog.text or "Failed to clear" in caplog.text or "could not" in caplog.text
    got = ([nxt(s)] if "same" in after else []) + restart(open_store, s)
    print("SAID", said, "WARNED", warned)
    assert True not in got or said == "disabled_unsaved", ("WRONGLY ON", act, said, "warned", warned)


@pytest.mark.parametrize("skew", [-86400, 0, 86400])
@pytest.mark.parametrize("live_note", [True, False])
def test_on_after_a_note_wins(open_store, monkeypatch, skew, live_note):
    """A note is written in an outage; later the owner says ON (clock moved): that ON stands, over restarts; then OFF holds."""
    s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store()
    with down(monkeypatch, s, "full"): said = reply(s, False)
    assert any(n.endswith("-off") for n in names(s)), names(s)
    if not live_note: s.close_all_db_handles(); s = open_store()
    s._state.routing_db_retry_at = 0.0
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + skew)
    assert nxt(s) is not True
    assert reply(s, True) == "enabled"
    got = restart(open_store, s); print(said, got)
    assert got == [True, True]
    s = open_store(); _routes(s); assert reply(s, False) == "disabled"
    assert True not in restart(open_store, s)


def test_note_of_a_leaves_b_alone(open_store, monkeypatch):
    k2 = seed(open_store, True, src=_source("2")); s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store()
    with down(monkeypatch, s, "full"): reply(s, False)
    got = restart(open_store, s); other = nxt(open_store(), _source("2"))
    print(got, other, names(open_store())); assert True not in got and other is True


@pytest.mark.slow_test(900, reason="reader probe")
@pytest.mark.parametrize("ons", [0, 1, 300])
def test_cost_of_1000_notes(open_store, ons):
    s = open_store()
    for i in range(1000): s.get_or_create_session(_source(str(i)))
    for i in range(ons): assert reply(s, True, f"agent:main:telegram:dm:{i}") == "enabled"
    s.flush(); s.close_all_db_handles()
    def load():
        x = open_store(); t0 = time.perf_counter(); _routes(x); dt = time.perf_counter() - t0; x.close_all_db_handles(); return dt
    a = load(); f = folder(s); f.mkdir(exist_ok=True)
    import hashlib
    for i in range(500, 1500): (f / (hashlib.sha256(f"agent:main:telegram:dm:{i}".encode()).hexdigest()[:16] + "-off")).touch()
    b = load(); left = len([n for n in names(s) if n.endswith("-off")]); c = load()
    print(f"RESULT ons {ons}: load without notes {a:.3f}s, with 1000 {b:.3f}s, notes left {left}, next load {c:.3f}s")


@pytest.mark.parametrize("act", ["off", "new"])
def test_rollback_reads_a_note(open_store, monkeypatch, act):
    """An OFF noted in an outage; then main's code starts (rollback); then the head again."""
    s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store(); d = s.sessions_dir
    with down(monkeypatch, s, "full"): reply(s, False) if act == "off" else new(s)
    print("NOTES", names(s)); s.close_all_db_handles()
    old = G(d, old=True); m = old.say("msg"); print("RESULT main's code after rollback: ON?", m, "status", old.say("status")); old.quit()
    got = [fresh(d), fresh(d)]; print("forward again", got, names(s))
    assert True not in got


def test_old_off_while_new_on_waits_for_the_db(open_store, monkeypatch):
    """ON said to the new one in an outage (until restart); then an old gateway's OFF lands in state.db; the new one saves."""
    seed(open_store, False); s = open_store(); _routes(s); d = s.sessions_dir
    with down(monkeypatch, s, "writes"):
        said = reply(s, True)
    r, sc = s._routing_persistence.routing, s._routing_scope()
    x = json.loads(r.load_routing_entries(routing_scope=sc)[KEY]); x.update(yolo=False, yolo_toggle=False)
    r.upsert_routing_entry(KEY, json.dumps(x), routing_scope=sc)   # the old /yolo off: no new updated_at
    s._state.routing_db_retry_at = 0.0
    print("RESULT said", said, "then", nxt(s), restart(open_store, s))


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["status", "message then status"])
async def test_status_in_an_outage_start(open_store, monkeypatch, first):
    """The ON was requested; the next start cannot read state.db; the owner asks for the status."""
    s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store()
    with down(monkeypatch, s, "full"):
        if "message" in first: print("turn ON?", nxt(s))
        e = s.lookup_by_session_key(KEY); print("RESULT status in the outage start: ON?", getattr(e, "yolo", None))
    s._state.routing_db_retry_at = 0.0
    print("RESULT after recovery, same process:", nxt(s))


def test_only_one_gateway_holds_a_home(tmp_path):
    """The runtime lock: main's code holds it, the head is refused; gone with the process (also by SIGKILL)."""
    code = ("import sys,time,os\nfrom pathlib import Path\nfrom gateway.runtime_ownership import process_ownership as p, OwnershipConflict\n"
            "t=time.time()\n"
            "while True:\n  try: p.reserve([Path(sys.argv[1])]); break\n  except OwnershipConflict:\n"
            "    if sys.argv[2]=='once': print('REFUSED',flush=True); sys.exit()\n    time.sleep(.001)\n"
            "print('HELD',time.time(),flush=True); time.sleep(60)")
    h = tmp_path / "home"; h.mkdir(); env = {**os.environ, "HERMES_HOME": str(h)}
    def go(old, mode): return subprocess.Popen([sys.executable, "-c", code, str(h), mode], stdout=subprocess.PIPE, text=True, cwd=ROOT,
                                               env={**env, "PYTHONPATH": os.pathsep.join([str(ROOT / "zz_base")] * old + [str(ROOT)])})
    for old in (True, False):
        a = go(old, "once"); assert a.stdout.readline().startswith("HELD")
        b = go(not old, "once"); assert b.stdout.readline().startswith("REFUSED")
        c = go(not old, "wait"); time.sleep(1); k = time.time(); a.kill(); a.wait()
        line = c.stdout.readline(); print("RESULT holder killed; the next one holds it after", round(float(line.split()[1]) - k, 4), "s"); c.kill(); c.wait()


@pytest.mark.parametrize("heard", ["first word after the start", "after a message"])
@pytest.mark.parametrize("err", ["EMFILE", "EACCES", "EIO"])
def test_safe_one_fault_only_the_record_folder_cannot_be_read(open_store, monkeypatch, heard, err):
    """state.db is fine. Listing .yolo fails for a while (too many open files, rights, disk); the owner says OFF; then it works again."""
    import errno
    import gateway.yolo_grants as yg
    s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store()
    real = os.listdir
    with monkeypatch.context() as m:
        def refuse(p="."):
            if str(p).endswith(".yolo"): raise OSError(getattr(errno, err), err)
            return real(p)
        m.setattr(yg.os, "listdir", refuse)
        if "message" in heard: print("turn ON?", nxt(s))
        said = reply(s, False)
        print("RESULT said", said, "status after", s.lookup_by_session_key(KEY).yolo, "files", real(folder(s)), "row", row(s))
    got = restart(open_store, s)
    assert True not in got or said == "disabled_unsaved", ("WRONGLY ON", said)


@pytest.mark.parametrize("heard", ["first word after the start", "after a message"])
@pytest.mark.parametrize("note", ["note can be written", "note cannot be written"])
def test_sketch_of_the_fix_for_the_unreadable_folder(open_store, monkeypatch, heard, note):
    """Not the head: the same fault with "the folder cannot be listed" counted as doubt. Is the reply true then?"""
    import errno
    import gateway.yolo_grants as yg
    from gateway.session_routing_state import SessionStoreHost
    was = SessionStoreHost._doubts_yolo_locked
    def doubts(self, key):
        try: self._yolo_grants._names()
        except OSError: return True
        return was(self, key)
    monkeypatch.setattr(SessionStoreHost, "_doubts_yolo_locked", doubts)
    s = on(open_store); s.flush(); s.close_all_db_handles(); s = open_store()
    real = os.listdir
    with monkeypatch.context() as m:
        def refuse(p="."):
            if str(p).endswith(".yolo"): raise OSError(errno.EIO, "EIO")
            return real(p)
        m.setattr(yg.os, "listdir", refuse)
        if "cannot" in note:
            def full(self, name): raise OSError(errno.EIO, "EIO")
            m.setattr(yg.YoloGrants, "_touch", full)
        if "message" in heard: nxt(s)
        said = reply(s, False)
    got = restart(open_store, s); print("RESULT sketch", heard, "|", note, "| said", said, got)
    assert True not in got or said == "disabled_unsaved", ("WRONGLY ON", said)


@pytest.mark.slow_test(900, reason="reader probe")
@pytest.mark.parametrize("gap", [0, 0.0005, 0.002, 0.005])
def test_one_gateway_on_then_off_in_quick_succession(open_store, gap):
    """ONE process: /yolo on, then /yolo off a moment later, each in its own thread as run_yolo_command does (asyncio.to_thread)."""
    import threading
    from approval.gate import is_session_yolo_enabled
    from approval.yolo import switch_gateway_yolo
    seed(open_store, False); s = open_store(); _routes(s)
    live, stored, order = 0, 0, 0
    for n in range(300):
        said = []
        def go(on): said.append((on, switch_gateway_yolo(KEY, on, s)))
        a, b = threading.Thread(target=go, args=(True,)), threading.Thread(target=go, args=(False,))
        a.start(); time.sleep(gap); b.start(); a.join(); b.join()
        e = s.lookup_by_session_key(KEY)
        if is_session_yolo_enabled(KEY): live += 1
        if e.yolo: stored += 1
        if [x[0] for x in said] != [True, False]: order += 1
        switch_gateway_yolo(KEY, False, s); clear_session(KEY)
    print(f"RESULT one gateway, ON then OFF {gap}s later, 300 rounds: live ON {live}, stored ON {stored}, OFF answered first {order}")
    assert not stored and not live


from tests.gateway.test_zz_probe8 import rig  # noqa: F401, E402


@pytest.mark.asyncio
@pytest.mark.slow_test(900, reason="reader probe")
@pytest.mark.parametrize("routes", [1, 3800])
async def test_one_gateway_backlog_on_then_off(rig, routes):
    """ONE gateway, the real command handler: '/yolo on' is a task, '/yolo off' comes `gap` later and is run beside it
    (base.py handle_message starts the first as a task and dispatches the second inline past the busy guard)."""
    import asyncio
    from gateway.config import Platform
    from approval.gate import is_session_yolo_enabled
    r = rig(Platform.TELEGRAM, "own"); s = r.runner.session_store; s.get_or_create_session(r.source()); key = r.key()
    if routes > 1:
        import dataclasses
        with s._lock:
            base = s._entries[key]
            for i in range(routes):
                k = f"agent:main:telegram:dm:9{i:05d}"; s._entries[k] = dataclasses.replace(base, session_key=k, session_id=f"s{i}", origin=_source(f"9{i:05d}"))
        s._save_index()
    for gap in (0, .001, .003, .01, .03, .1, .3, 1.0):
        on_live = on_stored = on_last = 0; t0 = time.time(); N = 40 if routes == 1 else 12
        for n in range(N):
            said = []
            async def go(w): said.append((w, await r.say(w)))
            a = asyncio.create_task(go("/yolo on")); await asyncio.sleep(gap)
            b = asyncio.create_task(go("/yolo off")); await asyncio.gather(a, b)
            on_live += is_session_yolo_enabled(key); on_stored += bool(s.lookup_by_session_key(key).yolo); on_last += said[-1][0] == "/yolo on"
            await r.say("/yolo off"); clear_session(key)
        print(f"RESULT routes {routes} gap {gap}s: of {N}: chat ends ON {on_live}, stored ON {on_stored}, ON answered last {on_last}")
