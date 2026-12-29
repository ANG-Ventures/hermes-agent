"""The canonical shell must run tests and propagate a failing test's status."""
from pathlib import Path
import os
import shutil
import subprocess
import sys

import pytest


@pytest.mark.platforms("posix")
def test_shell_runner_executes_tests_and_propagates_failure(tmp_path):
    case = tmp_path / "test_runner_canary.py"
    marker = tmp_path / "executed"
    case.write_text(
        "from pathlib import Path\nimport os\n"
        "def test_canary():\n"
        f"    Path({str(marker)!r}).write_text('executed')\n"
        "    assert os.environ['PATHEXT'] == '.COM;.EXE;.BAT;.CMD'\n"
        "    assert os.environ['ProgramFiles(x86)'] == 'Program Files (x86)'\n"
        "    assert os.environ['COMSPEC'] == 'cmd.exe'\n"
        "    assert os.environ['SYSTEMDRIVE'] == 'C:'\n"
        "    assert False, 'runner failure propagation canary'\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0",
             # Git for Windows' bash uppercases these names; vswhere discovery and cmd.exe need them.
             "PATHEXT": ".COM;.EXE;.BAT;.CMD", "PROGRAMFILES(X86)": "Program Files (x86)",
             "COMSPEC": "cmd.exe", "SYSTEMDRIVE": "C:"},
             check=False,
    )
    assert marker.read_text(encoding="utf-8") == "executed", result.stdout + result.stderr
    assert result.returncode != 0, result.stdout + result.stderr
    assert "runner failure propagation canary" in result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_shell_runner_keeps_the_uv_link_mode_setup_pm_chose(tmp_path):
    # setup-pm sets UV_LINK_MODE=hardlink on ZFS runners; the hermetic env -i
    # dropped it, so tests that build uv environments cloned and hit EAGAIN
    # (main run 47665260228, test_pm_builder_ignores_ambient_uv_configuration).
    case = tmp_path / "test_runner_link_mode.py"
    case.write_text(
        "import os\n"
        "def test_link_mode():\n"
        "    assert os.environ.get('UV_LINK_MODE') == 'hardlink', os.environ.get('UV_LINK_MODE')\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0",
             "UV_LINK_MODE": "hardlink"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("name, kept", [("libeatmydata.so", True), ("libother.so", False)])
def test_shell_runner_keeps_only_the_no_fsync_preload(tmp_path, name, kept):
    # The CI runners preload libeatmydata so throwaway databases are not synced to the SSD; env -i dropped it and one
    # slice wrote 7 GB (t_8a98fb9c). A path that does not exist is enough here: ld.so warns and goes on.
    preload = str(tmp_path / name)
    case = tmp_path / "test_runner_preload.py"
    case.write_text(
        "import os\n"
        "def test_preload():\n"
        f"    assert os.environ.get('LD_PRELOAD') == {preload if kept else None!r}\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0",
             "LD_PRELOAD": preload},
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("empty", [False, True])
def test_shell_runner_turns_fsync_off_outside_ci_when_the_library_is_installed(tmp_path, empty):
    # An agent's local loop has no LD_PRELOAD, so it synced every throwaway database (t_1fef1853). Set but empty is the
    # way to ask for real fsyncs.
    library = Path(f"/usr/lib/{os.uname().machine}-linux-gnu/libeatmydata.so")
    expected = str(library) if library.is_file() and not empty else None
    case = tmp_path / "test_runner_default_preload.py"
    case.write_text(
        "import os\n"
        "def test_preload():\n"
        f"    assert os.environ.get('LD_PRELOAD') == {expected!r}\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
    env.update({"HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0", **({"LD_PRELOAD": ""} if empty else {})})
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_shell_runner_forwards_the_upgrade_suite_ref_knobs(tmp_path):
    """tests/e2e/core/upgrade reads its start, install and object-store refs inside the runner's
    `env -i`; a dropped one silently runs the default refs instead (#150040)."""
    knobs = {"HERMES_E2E_UPGRADE_BASE": "v0.23.0", "HERMES_E2E_N1_REF": "v0.22.7",
             "HERMES_E2E_INSTALL_REF": "0123abcd", "HERMES_E2E_GIT_OBJECTS": str(tmp_path / "objects"),
             "HERMES_E2E_KEEP_ROOT": "1"}
    case = tmp_path / "test_upgrade_knobs_canary.py"
    case.write_text(
        "import os\n"
        "def test_canary():\n"
        f"    expected = {knobs!r}\n"
        "    assert {k: os.environ.get(k) for k in expected} == expected\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["bash", str(root / "scripts/run_tests.sh"), "-j", "1", str(case)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "HERMES_PYTHON": sys.executable, "HERMES_TEST_FILE_RETRIES": "0", **knobs},
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.platforms("posix")
def test_precompiled_bytecode_survives_the_first_cli_launch(tmp_path):
    # A CLI launch deletes every __pycache__ when the checkout changed since the last launch. On a
    # fresh CI checkout that threw away the runner's precompiled bytecode, and every process the e2e
    # job booted compiled its imports from source (t_24614666).
    root = Path(__file__).resolve().parents[2]
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "hermes_cli").mkdir()
    (repo / "scripts/run_tests").mkdir()
    for name in ("scripts/run_tests.sh", "scripts/_activation.sh", "scripts/persist_git_alternates.sh", "scripts/run_tests/precompile.py",
                 "hermes_cli/main_web_build.py", "hermes_cli/checkout_bytecode.py", "hermes_cli/_early_recovery.py", "hermes_cli/_subprocess_compat.py"):
        shutil.copy(root / name, repo / name)
    (repo / "hermes_cli/__init__.py").write_text("", encoding="utf-8")
    # Importing the real main restores an interrupted update's files, so the runner must not import it.
    (repo / "hermes_cli/main.py").write_text(
        "from pathlib import Path\n"
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]\n"
        "(PROJECT_ROOT / 'main-imported').touch()\n",
        encoding="utf-8",
    )
    # Stands in for the suite: the first thing it does is what a launched CLI does.
    (repo / "scripts/run_tests_parallel.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(root))\nsys.dont_write_bytecode = True\n"
        "compiled = lambda: sorted(p.name for p in root.glob('hermes_cli/__pycache__/*.pyc'))\n"
        "before = compiled()\n"
        "assert not (root / 'main-imported').exists(), 'the runner imported hermes_cli.main'\n"
        "from hermes_cli.main_web_build import _sweep_stale_bytecode_if_checkout_changed\n"
        "_sweep_stale_bytecode_if_checkout_changed()\n"
        "print('BEFORE', before)\nprint('AFTER', compiled())\n"
        "sys.exit(0 if before and compiled() == before else 3)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    result = subprocess.run(
        ["bash", str(repo / "scripts/run_tests.sh")],
        cwd=repo, capture_output=True, text=True, timeout=60,
        env={**os.environ, "HERMES_PYTHON": sys.executable},
    )
    assert result.returncode == 0, result.stdout + result.stderr
