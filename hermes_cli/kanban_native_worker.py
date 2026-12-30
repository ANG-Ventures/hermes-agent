"""Native foreign-lane worker: run a profile's lane command with no LLM shim.

A profile whose ``config.yaml`` sets ``foreign_lane.worker_command`` is worked
by this module instead of ``hermes -p <profile> chat -q ...``. The dispatcher
spawns ``python -m hermes_cli.kanban_native_worker -m <model> ...`` with the
same worker env it gives a shim (owner grant, run id, workspace, board pins).
This process then:

1. claims the dispatcher's owner grant for its own pid, so it is the one
   process allowed to write the card (the lane it starts inherits a pid that
   is not its own and is refused, exactly like a shim's terminal child);
2. builds the lane argv from ``worker_command`` (a list of strings; the
   placeholders ``{task_id}``, ``{workspace}`` and ``{tests_cmd}`` are
   substituted per argument), taking the test command from the card body's
   single ``Test command: `...``` line, empty when it has none
   (``foreign_lane.require_tests_cmd: true`` refuses such a card);
3. runs the lane, heartbeating the card while it works. A run placed on a
   pool host (``foreign_lane.pool_host: true``) runs there over one ssh
   connection: the lane's own ``--export-job`` reads this machine, and its
   ``--job`` works the card on the host and prints the same receipt;
4. reads the receipt (the lane's last stdout line) and makes its ``handback``
   board call, unchanged, through the same tool handler a shim would call;
5. blocks the card itself when the lane exits without a usable receipt
   ("exited without reporting"), so a native run always ends in one board
   write.

The ``-m/--provider/--reasoning`` flags are not used here. They carry the
route the dispatcher resolved at spawn so the lane's model gate (which reads
its parent's argv, as it reads a shim's) can compare it with the card.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

HANDBACK_TOOLS = ("kanban_request_review", "kanban_block")
HEARTBEAT_SECONDS = 120
TERM_GRACE_SECONDS = 30
READER_DRAIN_SECONDS = 10
_TEST_CMD_RE = re.compile(r"^[ \t>*-]*Test command:\s*`([^`]+)`", re.I | re.M)


def _profile_config(profile_home: Optional[str]) -> dict:
    if not profile_home:
        return {}
    from hermes_cli.config_backend import config_exists, read_config_doc_readonly

    path = Path(profile_home) / "config.yaml"
    if not config_exists(path):
        return {}
    try:
        # The cached read (one stat while the file is unchanged): the dispatcher asks per card, under the board lock.
        cfg = read_config_doc_readonly(path)
    except Exception:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _lane(profile_home: Optional[str]) -> dict:
    lane = _profile_config(profile_home).get("foreign_lane")
    return lane if isinstance(lane, dict) else {}


def runs_on_pool(profile_home: Optional[str]) -> bool:
    """``foreign_lane.pool_host: true``: the dispatcher may place this profile's lane on a pool host."""
    return _lane(profile_home).get("pool_host") is True


def worker_command(profile_home: Optional[str]) -> Any:
    """The raw ``foreign_lane.worker_command`` value, or None when unset.

    The dispatcher's switch: any non-empty value selects the native spawn. A
    malformed value still goes native so the card blocks with the reason,
    rather than silently running the LLM shim the operator switched off.
    """
    return _lane(profile_home).get("worker_command") or None


def lane_on_pool(assignee: Optional[str]) -> bool:
    """Whether ``assignee`` is a native lane that works its card on the pool host it is placed on: here it then keeps
    only this module, an ssh client and board calls, like a host loop's stub. False for a name that is no profile name
    and while its config cannot be read: the dispatcher asks this inside a tick, which a raise would end
    (``ConfigBackendUnavailable`` is a ``SystemExit``)."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    if not assignee:
        return False
    try:
        lane = _lane(resolve_profile_env(normalize_profile_name(assignee)))
    except (FileNotFoundError, ValueError, ConfigBackendUnavailable):
        return False
    return bool(lane.get("worker_command")) and lane.get("pool_host") is True


def tests_command(body: str) -> tuple[Optional[str], str]:
    """The card's one named test command, or (None, why)."""
    found = list(dict.fromkeys(m.strip() for m in _TEST_CMD_RE.findall(body or "")))
    if not found:
        return None, "card names no test command (expected one line `Test command: `<cmd>``)"
    if len(found) > 1:
        return None, f"card names {len(found)} different test commands: {found}"
    return found[0], ""


def build_argv(template: Any, *, task_id: str, workspace: str, tests_cmd: Optional[str]) -> list[str]:
    if not isinstance(template, list) or not template or not all(isinstance(a, str) for a in template):
        raise ValueError("foreign_lane.worker_command must be a non-empty list of strings")
    values = {"{task_id}": task_id, "{workspace}": workspace}
    argv = []
    for arg in template:
        for key, val in values.items():
            arg = arg.replace(key, val)
        # The test command goes in after the expansion: its `~` belongs to the host that runs it, not to this one.
        argv.append(os.path.expanduser(arg).replace("{tests_cmd}", tests_cmd or ""))
    return argv


def host_argv(argv: list[str], task_id: str) -> list[str]:
    """ssh argv that runs the lane's ``--job`` form on the placed host, from the host's own copy of the skill."""
    from hermes_cli.kanban_loop_stub import placed_ssh_argv

    path = next((a.partition("/skills-shared/")[2] for a in argv if a.endswith(".py")), "")
    if not path:
        raise ValueError("foreign_lane.worker_command runs no script under skills-shared, so no pool host has it")
    # The task assignment is spelled out: fleet-worker-shell picks the session's TMPDIR from it.
    return placed_ssh_argv(
        f"export HERMES_KANBAN_TASK={shlex.quote(task_id)}; "
        'for p in python3 "$HOME"/.hermes-worker/hermes-cli/gen-*/venv/bin/python; do "$p" -c "import yaml" 2>/dev/null && '
        f'exec "$p" "$HOME/.hermes-worker/skills-shared/"{shlex.quote(path)} --job; done; '
        'echo "setup: no python with PyYAML on $(uname -n)" >&2; exit 2')


def parse_receipt(stdout_text: str) -> Optional[dict]:
    for line in reversed(stdout_text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    return None


def _tool_call(tool: str, args: dict) -> tuple[bool, str]:
    from tools import kanban_tools as kt

    handler = {
        "kanban_request_review": kt._handle_request_review,
        "kanban_block": kt._handle_block,
        "kanban_heartbeat": kt._handle_heartbeat,
        "kanban_comment": kt._handle_comment,
    }[tool]
    raw = handler(dict(args))
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return False, str(raw)
    if isinstance(parsed, dict) and parsed.get("error"):
        return False, str(parsed["error"])
    return True, str(raw)


def _block(reason: str) -> bool:
    from hermes_cli.kanban_human_ask import shaped_for_machine
    ok, detail = _tool_call("kanban_block", {"reason": shaped_for_machine(reason[:1000]),
                                             "kind": "needs_input"})
    _log(f"board kanban_block ok={ok}: {detail}")
    return ok


def _keep_message(text: Any) -> None:
    """The worker's last message as a card comment: a block has no room for it."""
    if text:
        ok, detail = _tool_call("kanban_comment", {"task_id": os.environ["HERMES_KANBAN_TASK"], "body": str(text)})
        _log(f"board kanban_comment ok={ok}: {detail}")


def _log(msg: str) -> None:
    print(f"[native-worker] {msg}", flush=True)


def handback(receipt: Optional[dict], rc: Optional[int], stderr_tail: str) -> bool:
    """Make the ONE board call for this run. Returns True when the board took it."""
    hb = (receipt or {}).get("handback") if isinstance(receipt, dict) else None
    if not isinstance(hb, dict):
        why = stderr_tail.strip().splitlines()[-1] if stderr_tail.strip() else "no output"
        return _block(f"native worker: lane exited rc={rc} without reporting (no receipt handback): {why}")
    tool, args = hb.get("tool"), hb.get("args")
    if tool not in HANDBACK_TOOLS or not isinstance(args, dict):
        return _block(f"native worker: receipt handback not allowed (tool={tool!r}); "
                      f"only {', '.join(HANDBACK_TOOLS)} are")
    args = {k: v for k, v in args.items() if k != "task_id"}  # always this worker's own card
    if tool == "kanban_block":
        _keep_message(hb.get("comment"))
        args.setdefault("kind", "needs_input")
        if args["kind"] == "needs_input" and isinstance(args.get("reason"), str):
            from hermes_cli.kanban_human_ask import shaped_for_machine
            args["reason"] = shaped_for_machine(args["reason"])
    ok, detail = _tool_call(tool, args)
    _log(f"board {tool} ok={ok}: {detail}")
    if ok:
        return True
    if tool == "kanban_block":
        return False
    _keep_message(args.get("summary"))
    return _block(f"native worker: board refused {tool}: {detail}")


class _Heartbeat(threading.Thread):
    def __init__(self, started: float):
        super().__init__(daemon=True)
        self.started = started
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                _tool_call("kanban_heartbeat", {"note": f"native lane running {int(time.time() - self.started)}s"})
            except Exception as exc:  # a missed heartbeat must not kill the run
                _log(f"heartbeat failed: {exc}")


def run() -> int:
    from agent.delegation_context import claim_kanban_worker_authority
    from agent.execution import enter_process_from_env

    claim_kanban_worker_authority()
    enter_process_from_env()
    task_id = os.environ.get("HERMES_KANBAN_TASK") or ""
    workspace = os.environ.get("HERMES_KANBAN_WORKSPACE") or ""
    if not task_id:
        _log("setup: HERMES_KANBAN_TASK is not set; this module is spawned by the kanban dispatcher only")
        return 2

    from agent.only_model_endpoint import real_start_refusal
    if refusal := real_start_refusal("kanban worker"):  # the lane is a foreign program: it would not read the switch
        return 0 if _block(f"native worker: {refusal}") else 1

    from hermes_cli.kanban_board_ref import start_refusal
    if refusal := start_refusal():      # not ``_block``: the card is not on this board
        _log(refusal)
        return 1

    template = worker_command(os.environ.get("HERMES_HOME"))
    from hermes_cli import kanban_db as kb

    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
    finally:
        conn.close()
    if task is None:
        _log(f"setup: task {task_id} not found")
        return 2

    tests_cmd = None
    if isinstance(template, list) and any("{tests_cmd}" in str(a) for a in template):
        tests_cmd, why = tests_command(task.body or "")
        if tests_cmd is None and (len(_TEST_CMD_RE.findall(task.body or "")) or
                                  _lane(os.environ.get("HERMES_HOME")).get("require_tests_cmd") is True):
            return 0 if _block(f"native worker: {why}") else 1
    try:
        argv = build_argv(template, task_id=task_id, workspace=workspace, tests_cmd=tests_cmd)
    except ValueError as exc:
        return 0 if _block(f"native worker: setup: {exc}") else 1

    env = dict(os.environ)
    # The dispatcher pins this process's import tree with PYTHONPATH; the lane
    # is a foreign program and gets the env a shim's terminal would give it.
    env.pop("PYTHONPATH", None)
    env["KFL_SHIM_PID"] = str(os.getpid())  # the lane's watchdog anchor (run_lane find_shim)

    from hermes_cli.kanban_worker_hosts import LOCAL_HOST_NAME, PLACEMENT_ENV

    placed = json.loads(os.environ.get(PLACEMENT_ENV) or "{}").get("host")
    job = None
    if placed and placed != LOCAL_HOST_NAME:
        made = subprocess.run([*argv, "--export-job"], stdin=subprocess.DEVNULL, capture_output=True, env=env,
                              text=True, encoding="utf-8", errors="replace", timeout=300, check=False)
        sys.stdout.write(made.stderr)
        if made.returncode != 0 or not made.stdout.strip():
            why = (made.stderr.strip().splitlines() or ["no output"])[-1]
            return 0 if _block(f"native worker: no job for {placed} (rc={made.returncode}): {why}") else 1
        job = made.stdout.strip().splitlines()[-1]
        try:
            argv = host_argv(argv, task_id)
        except ValueError as exc:
            return 0 if _block(f"native worker: setup: {exc}") else 1

    _log(f"lane argv: {shlex.join(argv)}")
    started = time.time()
    err_file = tempfile.TemporaryFile()
    try:
        # A placed workspace exists only on its host. stdin stays open for the whole run: the lane there ends
        # when it closes, so a stopped or killed worker leaves nothing running.
        proc = subprocess.Popen(argv, cwd=None if job else workspace or None,
                                stdin=subprocess.PIPE if job else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err_file, env=env, text=True,
                                encoding="utf-8", errors="replace")
    except OSError as exc:
        return 0 if _block(f"native worker: lane could not start: {exc}") else 1

    def _forward(signum, _frame):
        _log(f"signal {signum}: stopping lane pid {proc.pid}")
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(TERM_GRACE_SECONDS)
        except Exception:
            proc.kill()
        # No board write: the dispatcher's timeout/reclaim path owns this card.
        os._exit(128 + signum)

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):  # SIGHUP is POSIX-only
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        signal.signal(sig, _forward)
    beat = _Heartbeat(started)
    beat.start()
    out_lines: list[str] = []

    def _pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            out_lines.append(line)
            sys.stdout.write(line)
            sys.stdout.flush()

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    if job:
        try:
            proc.stdin.write(job + "\n")
            proc.stdin.flush()
        except OSError:
            pass  # the connection is gone: its exit code says so below
    rc = proc.wait()
    # A grandchild the lane left behind (tmux server, a harness tool) may still
    # hold the pipe; the receipt was written before the lane exited.
    reader.join(READER_DRAIN_SECONDS)
    beat.stop.set()
    err_file.seek(0)
    stderr_text = err_file.read().decode("utf-8", "replace")
    if stderr_text:
        sys.stdout.write(stderr_text)
    _log(f"lane exited rc={rc} after {time.time() - started:.1f}s")
    receipt = parse_receipt("".join(out_lines))
    if job and rc == 255 and receipt is None:
        _log(f"connection to {placed} lost: no board write, the dispatcher retries this card")
        return 1
    return 0 if handback(receipt, rc, stderr_text) else 1


def main() -> int:
    code = 1
    try:
        code = run()
        return code
    finally:
        try:
            from hermes_cli.kanban_worker_exit import write_exit_status

            write_exit_status(code)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
