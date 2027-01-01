"""The box a card-event helper's loop runs in on a pool host (t_0b287918): started by the real attach, under the real
bwrap, with a shell that looks for a way out."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hermes_cli import kanban_helper_box as box
from hermes_cli import kanban_helper_stub as hs
from tests.hermes_cli.test_kanban_helper import req  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _FAKE_LOOP, attach_argv
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401

pytestmark = pytest.mark.platforms("linux")


def _boxes() -> bool:
    bwrap = shutil.which("bwrap")
    return bool(bwrap) and subprocess.run([bwrap, "--unshare-pid", "--ro-bind", "/", "/", "true"],
                                          capture_output=True, timeout=30).returncode == 0


needs_bwrap = pytest.mark.skipif(not _boxes(), reason="this host cannot start bwrap")

LOOKS = """
import subprocess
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
saw = {
    "home": sorted(p.name for p in home.iterdir()),
    "worker": sorted(p.name for p in (home / ".hermes-worker").iterdir()),
    "key": sh("cat ~/.ssh/id_board ~/.hermes-worker/ssh/id_board ~/.hermes-worker/runs/other/env")[0],
    "sockets": [p for p in ("/run/docker.sock", "/run/user", "/var/run/docker.sock") if os.path.exists(p)],
    "env": [n for n in ("SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if n in os.environ],
    "pids": len([p for p in os.listdir("/proc") if p.isdigit()]),
    "no_new_privs": "NoNewPrivs:\\t1" in Path("/proc/self/status").read_text(),
    "code": writes(home / ".hermes-worker" / "hermes-cli" / "x"),
    "run": writes(home / ".hermes-worker" / "runs" / "mine"),
    "links": [n for n in ("log", "relay", "cgroup", "why", "req", "ans") if links(n)],
}
link.request("answer", final=json.dumps(saw), error="", grant=os.environ["GRANT"])
"""


@needs_bwrap
def test_a_helpers_shell_finds_no_login_and_still_answers(req, tmp_path):  # noqa: F811
    host = tmp_path / "host-home"
    for secret in (".ssh/id_board", ".hermes-worker/ssh/id_board", ".hermes-worker/runs/other/env"):
        (host / secret).parent.mkdir(parents=True, exist_ok=True)
        (host / secret).write_text("KEY", encoding="utf-8")
    (host / ".hermes-worker" / "hermes-cli").mkdir()
    script = tmp_path / "loop.py"
    script.write_text(_FAKE_LOOP.replace("@REPO@", repr(str(REPO))) + textwrap.dedent(LOOKS), encoding="utf-8")
    # The checkout, the interpreter and the script of a test lie elsewhere than a host's generation.
    seen, python = [str(REPO), str(script), sys.prefix], Path(sys.executable)
    while python.is_symlink():      # each step of a venv's interpreter, by the name the step uses
        python = python.parent / os.readlink(python)
        seen.append(os.path.normpath(python.parent.parent))
    patch = f"a.kanban_helper_box.SYSTEM += tuple({seen!r})"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN_", "KANBAN_"))}
    env |= {"SSH_AUTH_SOCK": "/s", "XDG_RUNTIME_DIR": "/run/user/1", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/b"}
    stub = hs.HelperStub(COMMIT, req)
    start = {"env": {"GRANT": req["grant"]}, "helper": {"seconds": 600}}
    assert hs.loop.serve(lambda: subprocess.Popen(attach_argv(script, host, patch), stdin=subprocess.PIPE,
                                                  stdout=subprocess.PIPE, env=env), start, stub) == 0
    saw = json.loads(stub.said["final"])
    assert set(saw["home"]) <= {".hermes-worker", ".cache"} and "ssh" not in saw["worker"] and saw["key"] != 0
    assert saw["sockets"] == saw["env"] == saw["links"] == []
    assert saw["pids"] < 10 and saw["no_new_privs"] and saw["run"] and not saw["code"]
    assert not (host / "authorized_keys").exists()
    assert not list((host / ".hermes-worker" / "loops").iterdir())     # its files went with the run


def test_a_host_without_bwrap_starts_nothing(tmp_path, monkeypatch):
    from hermes_cli import kanban_loop_attach as attach
    monkeypatch.setattr(box.shutil, "which", lambda *_a, **_kw: None)
    root = tmp_path / ".hermes-worker" / "loops"
    with pytest.raises(SystemExit, match="no bwrap here"):
        attach.start(root, root / "f", {"start": {"helper": {"seconds": 1}}})
    assert not root.exists()
