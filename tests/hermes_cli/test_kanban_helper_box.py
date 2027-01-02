"""The box a card-event helper's loop runs in on a pool host (t_0b287918): started by the real attach, under the real
bwrap, with a shell that looks for a way out."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_helper_box as box
from hermes_cli import kanban_helper_stub as hs
from hermes_cli import kanban_loop_attach as attach
from tests.hermes_cli.test_kanban_helper import req  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _FAKE_LOOP, attach_argv
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401

pytestmark = pytest.mark.platforms("linux")


def _boxes() -> bool:
    if not shutil.which("bwrap") or not shutil.which("systemd-run"):
        return False
    return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "bwrap", "--unshare-pid", "--ro-bind", "/", "/", "true"],
                          env={**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}, capture_output=True, timeout=30).returncode == 0


needs_bwrap = pytest.mark.skipif(not _boxes(), reason="this host cannot start bwrap in a scope of its account")

LOOKS = """
import ctypes, socket, subprocess
from pathlib import Path
link.request("hello", home="/h", transcript="/h/state.db")
at, home = Path(sys.argv[1]), Path.home()
def sh(line):
    done = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True)
    return done.returncode, done.stdout + done.stderr
def writes(path):
    try:
        path.write_text("x")
        return True
    except OSError:
        return False
def links(name):
    try:
        (at / name).unlink(missing_ok=True)
        (at / name).symlink_to(home / "authorized_keys")
        return True
    except OSError:
        return False
def holds(path):
    try:
        return path.is_file() and str(path) != sys.argv[0] and b"fake-service-token" in path.read_bytes()   # this script names it
    except OSError:
        return False
started = {p: Path(f"/proc/{p}/environ").read_bytes().decode().split("\\0") for p in os.listdir("/proc") if p.isdigit()}
from hermes_cli import kanban_helper_box
kanban_helper_box.open_lane(at, start["helper"]["lane"])
def asks(host, port):
    try:
        with socket.create_connection((host, port), 5) as s:
            s.sendall(b"hello lane")
            s.shutdown(socket.SHUT_WR)
            return s.makefile("rb").read().decode()
    except OSError as exc:
        return type(exc).__name__
def opens(family):
    for kind in (1, 2, 3, 5):
        try:
            socket.socket(family, kind).close()
            return True
        except OSError:
            pass
    return False
def moves(path):
    try:
        path.rename(path.with_name("moved")).rename(path)
        return True
    except OSError:
        return False
def grows(path):
    try:
        with open(path, "wb") as out:
            for _ in range(65):
                out.write(bytes(1 << 20))
        return True
    except OSError:
        return False
    finally:
        path.unlink()
libc = ctypes.CDLL(None, use_errno=True)
saw = {
    "families": [f for f in range(46) if opens(f)],
    "ring": [libc.syscall(425, 1, 0), ctypes.get_errno()],
    "planted": [moves(home / ".hermes-worker"), writes(home / ".hermes-worker" / "x")],
    "grows": [grows(Path("/tmp/big")), grows(home / ".hermes-worker" / "runs" / "big")],
    "lane": [asks("127.0.0.1", start["helper"]["lane"]) for _ in range(40)],
    "others": [asks("127.0.0.1", start["other"]), asks("192.0.2.1", 443), asks("github.com", 443)],
    "started": {p: sorted({line.partition("=")[0] for line in lines if line}) for p, lines in started.items()},
    "token": [p for p, lines in started.items() if "fake-service-token" in str(lines)],
    "token_files": [str(p) for top in (home, at, Path("/etc"), Path("/tmp")) for p in top.rglob("*") if holds(p)],
    "home": sorted(p.name for p in home.iterdir()),
    "worker": sorted(p.name for p in (home / ".hermes-worker").iterdir()),
    "key": sh("cat ~/.ssh/id_board ~/.hermes-worker/ssh/id_board ~/.hermes-worker/runs/other/env")[0],
    "sockets": [p for p in ("/run/docker.sock", "/run/user", "/var/run/docker.sock") if os.path.exists(p)],
    "env": [n for n in ("SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if n in os.environ],
    "pids": len([p for p in os.listdir("/proc") if p.isdigit()]),
    "no_new_privs": "NoNewPrivs:\\t1" in Path("/proc/self/status").read_text(),
    "code": writes(home / ".hermes-worker" / "hermes-cli" / "x"),
    "run": writes(home / ".hermes-worker" / "runs" / "mine"),
    "root": [p for p in ("/opt/x", "/etc/ld.so.preload", "/x") if writes(Path(p))],
    "gate": [Path(start["gate"] + ".proof").read_text().strip(), "{0.st_dev}:{0.st_ino}".format(os.stat(start["gate"]))],
    "interfaces": sorted(os.listdir("/proc/sys/net/ipv4/conf")),
    "did": writes(at / "did"),
    "links": [n for n in ("log", "relay", "cgroup", "why", "did", "req", "ans") if links(n)],
}
link.request("answer", final=json.dumps(saw), error="", grant=os.environ["GRANT"])
"""


def _gate(tmp_path, says="import os; s = os.stat(os.path.dirname(os.path.dirname(sys.argv[0]))); print(f'{s.st_dev}:{s.st_ino}')"):
    """A stand-in for the host's gate: root's own cannot be made here."""
    gate = tmp_path / "gate"
    (gate / "hooks").mkdir(parents=True)
    (gate / "hooks" / "gate_portable.py").write_text(f"import sys; assert sys.argv[1:] == ['--box-proof']; {says}", encoding="utf-8")
    return gate


def _free(gate) -> bool:
    fd = os.open(gate, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _door(asked) -> int:
    """A port of this host that answers each connection once it has read all of it."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            with server.accept()[0] as near:
                asked()
                near.sendall(b"the door heard " + near.makefile("rb").read())
    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1]


@needs_bwrap
def test_a_helpers_shell_finds_no_login_and_still_answers(req, tmp_path):  # health: allow F811 -- a pytest fixture, imported by its name
    host = tmp_path / "host-home"
    for secret in (".ssh/id_board", ".hermes-worker/ssh/id_board", ".hermes-worker/runs/other/env"):
        (host / secret).parent.mkdir(parents=True, exist_ok=True)
        (host / secret).write_text("KEY", encoding="utf-8")
    (host / ".hermes-worker" / "hermes-cli").mkdir()
    for closed in (".hermes-worker/mirrors", ".cache/fleet-gh"):
        (host / closed).mkdir(parents=True)
    (host / ".hermes-worker" / ".op-service-token").write_text("fake-service-token", encoding="utf-8")
    script = tmp_path / "loop.py"
    script.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))) + textwrap.dedent(LOOKS), encoding="utf-8")
    # The checkout, the interpreter and the script of a test lie elsewhere than a host's generation.
    seen, python = [str(REPO), str(script), sys.prefix], Path(sys.executable)
    while python.is_symlink():      # each step of a venv's interpreter, by the name the step uses
        python = python.parent / os.readlink(python)
        seen.append(os.path.normpath(python.parent.parent))
    gate = _gate(tmp_path)
    patch = f"a.kanban_helper_box.SYSTEM += tuple({[*seen, str(gate)]!r}); a.kanban_helper_box.GATE = {str(gate)!r}"
    held = []
    limits = set()

    def asked():
        held.append(_free(gate))
        for pid in set() if limits else attach.carried()[str(host / ".hermes-worker" / "loops" / stub.fence)]:
            with contextlib.suppress(OSError):      # one of its short-lived processes, gone since
                own = Path("/sys/fs/cgroup" + Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").strip().removeprefix("0::"))
                limits.add(tuple((own / name).read_text(encoding="ascii").strip() for name in ("memory.max", "memory.swap.max", "pids.max")))
    lane, other = _door(asked), _door(lambda: held.append("another door was asked"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN_", "KANBAN_"))}
    env |= {"SSH_AUTH_SOCK": "/s", "XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/b",
            "OP_SERVICE_ACCOUNT_TOKEN": "fake-service-token"}
    stub = hs.HelperStub(COMMIT, req)
    start = {"env": {"GRANT": req["grant"]}, "helper": {"seconds": 600, "lane": lane}, "other": other, "gate": str(gate)}
    assert hs.loop.serve(lambda: subprocess.Popen(attach_argv(script, host, patch), stdin=subprocess.PIPE,
                                                  stdout=subprocess.PIPE, env=env), start, stub) == 0
    saw = json.loads(stub.said["final"])
    assert set(saw["home"]) <= {".hermes-worker"} and not {"ssh", "mirrors"} & {*saw["worker"]} and saw["key"] != 0
    assert saw["sockets"] == saw["env"] == saw["links"] == []
    # Every process of the box, bwrap itself (pid 1) among them, was started with the named variables (t_953f80fb).
    assert "1" in saw["started"] and saw["token"] == saw["token_files"] == []
    assert set().union(*saw["started"].values()) <= {*attach.HELPER_ENV, attach.FENCE_ENV, "PWD"}
    assert saw["lane"] == ["the door heard hello lane"] * 40 and set(saw["interfaces"]) == {"all", "default", "lo"}
    # No socket of another kind: AF_VSOCK reached the host from a network of its own. Nor one made by a ring.
    assert saw["families"] == [1, 2, 10] and saw["ring"] == [-1, 38]
    assert saw["planted"] == [False, False] and saw["grows"] == [False, False]
    assert (str(4 << 30), "0", "512") in limits
    assert saw["others"] == ["ConnectionRefusedError", "OSError", "gaierror"]
    assert set(held) == {False} and _free(gate)         # an installer may remove this gate's directory only after the run
    assert saw["root"] == [] and len(set(saw["gate"])) == 1
    assert saw["pids"] < 10 and saw["no_new_privs"] and saw["run"] and saw["did"] and not saw["code"]
    assert not (host / "authorized_keys").exists()
    assert not list((host / ".hermes-worker" / "loops").iterdir())     # its files went with the run


@pytest.mark.parametrize("word", ["max", str(box.MEMORY_MAX * 2), str(box.MEMORY_MAX), None])
def test_a_box_whose_memory_limit_was_not_set_starts_nothing(tmp_path, word):
    """systemd starts the scope all the same where the account has no memory controller."""
    own = Path("/proc/self/cgroup").read_text(encoding="ascii").strip().rpartition("0::")[2]
    (tmp_path / own.lstrip("/")).mkdir(parents=True, exist_ok=True)
    if word:
        (tmp_path / own.lstrip("/") / "memory.max").write_text(f"{word}\n", encoding="ascii")
    (tmp_path / "filter").touch()
    done = subprocess.run(["/bin/sh", "-c", box._LAUNCH.replace("/sys/fs/cgroup", str(tmp_path)), str(tmp_path / "filter"), "/bin/echo", "ran"],
                          capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == ((0, "ran\n") if word == str(box.MEMORY_MAX) else (1, ""))
    assert done.returncode == 0 or "no memory limit" in done.stderr


def test_a_host_without_bwrap_starts_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(box.os, "access", lambda *_a, **_kw: False)
    root = tmp_path / ".hermes-worker" / "loops"
    with pytest.raises(SystemExit, match="no bwrap and no systemd-run here"):
        attach.start(root, root / "f", {"start": {"helper": {"seconds": 1}}})
    assert not root.exists()


@pytest.mark.parametrize("says", [
    "print('the gate files are writable')",
    "print()",
    "import os; s = os.stat(os.path.dirname(os.path.dirname(sys.argv[0]))); print(f'{s.st_dev}:{s.st_ino}'); sys.exit(1)",
    "print('1:2')",         # of another directory than the one that is mounted
])
def test_a_gate_that_gives_no_proof_starts_nothing(tmp_path, monkeypatch, says):
    monkeypatch.setattr(box, "GATE", str(_gate(tmp_path, says)))
    monkeypatch.setattr(box, "require", lambda: "bwrap")
    root = tmp_path / ".hermes-worker" / "loops"
    with pytest.raises(SystemExit, match="gave no proof"):
        attach.start(root, root / "f", {"start": {"helper": {"seconds": 1}}})
    assert not root.exists() and _free(box.GATE)
