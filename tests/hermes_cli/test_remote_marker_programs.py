"""The update-marker gate an SSH remote runs exists twice: Hermes and the Desktop app each ship it.

The Desktop's Electron main process starts without this checkout and updates on its own clock, so it
carries the program in ``remote-update-marker-programs.ts``. Both copies must stay the same program.
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli.gateway_connections_ssh_programs import REMOTE_MARKER_GATE_PY, REMOTE_MARKER_JUDGE_PY

_ELECTRON = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "electron"


def _desktop_programs() -> tuple[str, str]:
    """(judge, gate) as the TypeScript module exports them: raw templates with ``${CONSTANT}`` filled in."""
    source = (_ELECTRON / "remote-update-marker-programs.ts").read_text(encoding="utf-8")
    constants = (_ELECTRON / "update-marker-judge.ts").read_text(encoding="utf-8")

    def template(name: str, tag: str) -> str:
        return re.search(rf"^export const {name} = {re.escape(tag)}`(.*?)`$", source, re.S | re.M)[1]

    def constant(match: re.Match) -> str:
        value = re.search(rf"^export const {match[1]} = ([0-9.]+)$", constants, re.M)[1]
        return f"{float(value):g}"  # JavaScript prints 2.0 as 2

    judge = re.sub(r"\$\{(\w+)\}", constant, template("REMOTE_MARKER_JUDGE_PY", "String.raw"))
    gate = template("REMOTE_MARKER_GATE_PY", "")
    assert "\\" not in gate, "this template is not String.raw: JavaScript would rewrite the escape"
    return judge, gate.replace("${REMOTE_MARKER_JUDGE_PY}", judge)


def test_the_desktop_copy_is_the_same_program():
    judge, gate = _desktop_programs()
    assert judge.splitlines() == REMOTE_MARKER_JUDGE_PY.splitlines()
    assert gate.splitlines() == REMOTE_MARKER_GATE_PY.splitlines()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("copy", ["hermes", "desktop"])
def test_an_owner_whose_name_is_not_utf8_is_judged_live(copy, tmp_path):
    """``/proc/<pid>/stat`` holds the process name as raw bytes; a strict decode ended the gate in a traceback."""
    gate = REMOTE_MARKER_GATE_PY if copy == "hermes" else _desktop_programs()[1]
    rename = "open('/proc/self/comm','wb').write(b'caf\\xe9');print(flush=True);input()"
    owner = subprocess.Popen([sys.executable, "-c", rename], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        owner.stdout.readline()
        stat = Path(f"/proc/{owner.pid}/stat").read_bytes()
        assert b"(caf\xe9)" in stat
        btime = re.search(rb"^btime (\d+)", Path("/proc/stat").read_bytes(), re.M)[1]
        created = int(btime) + int(stat.rsplit(b")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        marker = tmp_path / ".hermes-update-in-progress"
        # Claimed past the 1200 s age ceiling: only a creation time read from that stat line proves it live.
        marker.write_text(f"{owner.pid}\n{int(time.time()) - 9999}\nct:{created:.3f}\n", encoding="utf-8")
        result = subprocess.run([sys.executable, "-c", gate, str(marker)], capture_output=True, text=True, timeout=60)
    finally:
        owner.kill()
        owner.communicate()
    assert (result.returncode, result.stdout.strip(), result.stderr) == (0, f"LIVE:{owner.pid}", "")
