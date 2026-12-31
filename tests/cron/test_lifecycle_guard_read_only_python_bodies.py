"""A file that a python heredoc body only reads is data, not a script (t_b61420c5).

Two operator commands were refused on 2026-12-31 with "Tripped by `launchctl submit ...` in a referenced script, depth
1": the heredoc only opened a saved card dump that quoted such a line. The dump was scanned because a ``$(...)`` stood
earlier on the heredoc's command line. The command lines below are shortened from those and from other refused calls.
"""

import pytest

from cron.lifecycle_guard import scan_gateway_lifecycle_detail

LINE = "launchctl sub" + "mit -l com.x.y -- /bin/sync"
READ = "t = open('{f}').read()\ni = t.find('summary')\nprint(t[i:][:2600])\n"


@pytest.fixture
def refused(tmp_path):
    """Whether the guard refuses a command; ``{f}`` in it is a file that holds a launchctl line."""
    dump = tmp_path / "card.out"
    dump.write_text(f"summary\n{LINE}\n")

    def scan(command: str) -> bool:
        return scan_gateway_lifecycle_detail(command.replace("{f}", str(dump)), cwd=str(tmp_path))[0]

    return scan


def _heredoc(body: str, before: str = "", owner: str = "python3 -I - <<'P'", after: str = "\n") -> str:
    return f"{before}{owner}\n{body}P{after}"


@pytest.mark.parametrize("before,owner,after", [
    ("export TOKEN=$(cat token); T=/tmp; H=$(gh pr view 1 | head -1); ", "python3 -I - <<'P'", "\ngrep -c '' x | head -9\n"),
    ('export TOKEN="$(cat token)"; hermes kanban show t_1 > card.out; ', "python3 - <<'P'", "\n"),
    ("", "python3 - <<'P' 2>&1 | head -40", "\n"),
    ("X=$(date); ", "/usr/bin/python3 - <<'P'", "\n"),
    ("X=$(date); ", "/opt/homebrew/opt/python@3.14/bin/python3.14 - <<'P'", "\n"),
    ("echo \"$(date)\"\n", "python3 - <<'P' 2>/dev/null && echo done", "\n"),
])
def test_command_line_around_a_reading_body(refused, before, owner, after):
    assert not refused(_heredoc(READ, before, owner, after))


@pytest.mark.parametrize("body", [
    "import json, os\nprint(json.load(open(os.path.expanduser('{f}'))))\n",
    "from pathlib import Path\np = '{f}'\nprint(Path(p).read_text())\n",
    "t = open('{f}').read()\nprint(t[t.index('a'):t.rfind('b')])\n",
    "import collections\nn = collections.Counter(open('{f}').read().split())\nn['x'] = 1\nprint(n.most_common(3))\n",
    "import os\nprint(open('{f}').read().replace('a', 'b'), os.path.getsize('{f}'))\n",
])
def test_reading_bodies(refused, body):
    assert not refused(_heredoc(body))


def test_a_tab_stripped_reading_body(refused):
    assert not refused("X=$(date); python3 - <<-'P'\n" + "".join(f"\t{line}\n" for line in READ.splitlines()) + "\tP\n")


def test_a_deep_expression_is_left_to_the_scan(tmp_path):
    body = "print(" + " + ".join(["1"] * 900) + ")\n"
    assert scan_gateway_lifecycle_detail(_heredoc(body, "X=$(date); "), cwd=str(tmp_path)) == (False, None, None)


@pytest.mark.parametrize("body", [
    "import subprocess\nsubprocess.run('{f}')\n",
    "import os\nos.system('{f}')\n",
    "import os\nos.system(open('{f}').read())\n",
    "import os\nprint(os.path.getsize('{f}'))\nos.execv('{f}', ['x'])\n",
    "from os import path as p, system\nsystem('{f}')\n",
    "import os.path as q\nq.os.system('{f}')\n",
    "import subprocess as collections\ncollections.Counter = collections.run\ncollections.Counter('{f}')\n",
    "import runpy\nrunpy.run_path('{f}')\n",
    "exec(open('{f}').read())\n",
    "import os\nlist(map(os.system, open('{f}')))\n",
])
def test_a_body_that_runs_the_file_is_refused(refused, body):
    assert refused(_heredoc(body))
    assert refused(_heredoc(body, "X=$(date); "))


@pytest.mark.parametrize("command", [
    _heredoc(READ, "X=$(date); ", "python3 - <<'P' | sh"),
    _heredoc(READ, "X=$(date); ", "python3 - <<'P' | ./grep x"),
    _heredoc(READ, "X=$(date); ", "python3 - <<'P' | cat > y.sh", "\nbash y.sh\n"),
    _heredoc(READ, "X=$(date); ", "python3 - <<'P' > y.sh", "\nbash y.sh\n"),
    _heredoc(READ, "X=$(date); { ", "python3 - <<'P'", "\n} | sh\n"),
    _heredoc(READ, "X=$(date); for i in 1; do ", "python3 - <<'P'", "\ndone | sh\n"),
    _heredoc(READ, "exec > y.sh; X=$(date); ", "python3 - <<'P'", "\nbash y.sh\n"),
    _heredoc(READ, "> y.sh exec; X=$(date); ", "python3 - <<'P'", "\nbash y.sh\n"),
    _heredoc(READ, "Y=1 builtin exec > y.sh; X=$(date); ", "python3 - <<'P'", "\nbash y.sh\n"),
    _heredoc(READ, "E=exec; $E > y.sh; X=$(date); ", "python3 - <<'P'", "\nbash y.sh\n"),
    _heredoc(READ, "eval 'exec > y.sh'; X=$(date); ", "python3 - <<'P'", "\nbash y.sh\n"),
    _heredoc("from pathlib import Path\nPath('{f}').replace('y.sh')\n", "X=$(date); ", after="\nbash y.sh\n"),
    _heredoc(READ, "X=$(date); ", "python3 run_stdin.py <<'P'"),
    _heredoc(READ, "X=$(date); ", "./python3 - <<'P'"),
    _heredoc(READ, "X=$(date); ", "/usr/bin/../../tmp/python3 - <<'P'"),
    _heredoc(READ, "X=$(date); ", "bash <<'P'").replace("t = open('{f}').read()", "bash {f}"),
    _heredoc("s = open('{f}').read()\nopen('y.sh', 'w').write(s[s.index('l'):])\n", after="\nbash y.sh\n"),
    _heredoc(READ, "X=$(date); ", after="\nbash {f}\n"),
])
def test_a_file_whose_text_can_reach_a_shell_is_refused(refused, command):
    assert refused(command)


def test_a_script_whose_output_the_caller_redirects_is_refused(refused, tmp_path):
    (tmp_path / "report.sh").write_text(_heredoc(READ, "X=$(date); ").replace("{f}", str(tmp_path / "card.out")))
    assert refused("bash report.sh > y.sh; bash y.sh")
