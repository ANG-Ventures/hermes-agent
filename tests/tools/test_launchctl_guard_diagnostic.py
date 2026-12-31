"""Diagnostics must distinguish policy rejection from inspected job properties."""

import json
import plistlib

import pytest

from tools.terminal_tool_guards import gateway_lifecycle_block


def test_bootstrap_rejection_does_not_invent_keepalive(tmp_path, monkeypatch):
    from gateway import systemd_scope

    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    plist = tmp_path / "com.example.schedule.plist"
    plist.write_bytes(plistlib.dumps({
        "Label": "com.example.schedule",
        "ProgramArguments": ["/bin/true"],
        "RunAtLoad": False,
        "StartCalendarInterval": {"Hour": 9, "Minute": 0},
    }))
    # Fork contract (test_lifecycle_guard_bootstrap_existing_plist): bootstrapping a plist that is
    # ALREADY on disk and is not a gateway job is allowed — launchd reads its Label, so the label is
    # a fact, not a claim. The label-independent rejection this diagnostic is about applies to a
    # path launchd would read only AFTER the command runs: bootstrap it through a staged copy.
    staged = tmp_path / "staged" / "com.example.schedule.plist"
    blocked = gateway_lifecycle_block(
        command=f"cp {plist} {staged} && launchctl bootstrap gui/501 {staged}",
        env=None, env_type="local", cwd=str(tmp_path), workdir=None,
        session_key="diagnostic-test",
    )
    assert blocked is not None
    result = json.loads(blocked)
    assert result["exit_code"] == 1
    assert result["error"]


def test_interpreter_kill_rejection_names_the_owned_process_route(tmp_path, monkeypatch):
    """Scheduled-Task topology (#113667): only ``HERMES_SUPERVISED_CHILD`` marks the launch, and an
    image-name kill of the interpreter is refused with the ``proc_*`` / explicit-PID route named.
    Other images and explicit PIDs pass."""
    import os

    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
    for marker in ("INVOCATION_ID", "XPC_SERVICE_NAME", "HERMES_S6_SUPERVISED_CHILD", "HERMES_GATEWAY_EXTERNAL_SUPERVISOR"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda *a, **k: os.getpid())

    def run(command):
        return gateway_lifecycle_block(
            command=command, env=None, env_type="local", cwd=str(tmp_path), workdir=None,
            session_key="diagnostic-test",
        )

    blocked = json.loads(run("taskkill /F /IM python.exe 2>/dev/null | head -2"))
    assert blocked["exit_code"] == 1
    assert "proc_" in blocked["error"] and "explicit PID" in blocked["error"]
    assert "proc_" in json.loads(run("pkill -9 python3"))["error"]
    assert run("taskkill /F /IM agent-browser.exe /T") is None
    assert run("taskkill /F /PID 46544") is None
    # Absence on the wrong side: a plain foreground `hermes gateway run` carries no launch marker.
    monkeypatch.delenv("HERMES_SUPERVISED_CHILD")
    assert run("pkill -9 python3") is None


FORM = "launchctl bootstrap gui/501 /Users/me/Library/LaunchAgents/com.example.job.plist"


@pytest.fixture
def refusal(tmp_path, monkeypatch):
    """The refusal text of a command typed in a supervised gateway, or None when it passes."""
    from gateway import systemd_scope

    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)

    def run(command, env_type="local", env=None):
        blocked = gateway_lifecycle_block(
            command=command, env=env, env_type=env_type, cwd=str(tmp_path), workdir=None,
            session_key="diagnostic-test",
        )
        if blocked is None:
            return None
        result = json.loads(blocked)
        assert result["exit_code"] == 1
        assert result["blocked_by"] == "gateway_lifecycle_guard"
        return result["error"]

    return run


@pytest.fixture
def job(tmp_path):
    def write(name="com.example.job", label=None, program=("/bin/true",)):
        path = tmp_path / f"{name}.plist"
        path.write_bytes(plistlib.dumps({"Label": label or name, "ProgramArguments": list(program)}))
        return path

    return write


@pytest.mark.parametrize("line, named", [
    ("U=501; launchctl bootstrap gui/$U {plist}", "`gui/$U`"),
    ("launchctl bootstrap gui/$(id -u) {plist}", "`gui/$`"),
    ("P={plist}; launchctl bootstrap gui/501 $P", "`$P`"),
])
def test_bootstrap_with_a_variable_is_told_the_literal_form(refusal, job, line, named):
    """The line that was refused passes once it is written the way the refusal says."""
    plist = job()
    error = refusal(line.format(plist=plist))
    assert f"{named} is a variable or a command substitution" in error
    assert FORM in error
    assert "regardless of the job label" not in error
    assert refusal(f"launchctl bootstrap gui/501 {plist}") is None


def test_bootstrap_of_a_plist_not_on_disk_says_so(refusal, tmp_path):
    missing = tmp_path / "com.example.new.plist"
    error = refusal(f"launchctl bootstrap gui/501 {missing}")
    assert f"`{missing}` is not on disk yet" in error and "from an earlier call" in error and FORM in error
    assert "names no .plist file" in refusal(f"launchctl bootstrap gui/501 {tmp_path}")


def test_bootstrap_of_a_gateway_job_says_which_part_makes_it_one(refusal, job, tmp_path):
    own = refusal(f"launchctl bootstrap gui/501 {job('helper', label='ai.hermes.gateway')}")
    assert "is a gateway job (Label ai.hermes.gateway)" in own
    # A watcher with a neutral label whose program holds a restart command.
    script = tmp_path / "watch.py"
    script.write_text('import os\n\ndef restart():\n    os.system("hermes gateway restart")\n')
    watch = refusal(f"launchctl bootstrap gui/501 {job('com.example.gateway-watch', program=('/usr/bin/python3', str(script)))}")
    assert "holds a gateway lifecycle command, `hermes gateway restart` at line 4" in watch
    runs = refusal(f"launchctl bootstrap gui/501 {job('com.example.neutral', program=('hermes-gateway', 'run'))}")
    assert "is a Hermes gateway" in runs
    for error in (own, watch, runs):
        assert "not a gateway job" in error and "separate shell outside the gateway" in error


def test_submit_stays_refused_for_every_label(refusal):
    error = refusal("launchctl submit -l com.x.y -- /bin/true")
    assert "launchctl submit is restricted" in error and "regardless of the job label" in error
    assert "bootstrap" not in error


def test_a_refused_call_inside_a_script_is_told_its_reason_and_the_form(refusal, job, tmp_path):
    script = tmp_path / "b.sh"
    plist = job()
    gateway = job("helper", label="ai.hermes.gateway")
    for line, reason in (
        ("launchctl bootstrap gui/501 /nonexistent/com.x.plist", "`/nonexistent/com.x.plist` is not on disk yet"),
        (f'launchctl bootstrap "gui/$U" {plist}', "`gui/$U` is a variable"),
        (f"launchctl bootstrap gui/501 {gateway}", "is a gateway job (Label ai.hermes.gateway)"),
    ):
        script.write_text(f"#!/bin/sh\n{line}\n")
        error = refusal(f"bash {script}")
        assert reason in error and FORM in error and "launchctl submit never passes" in error, line
    script.write_text("#!/bin/sh\nlaunchctl submit -l com.x.y -- /bin/true\n")
    error = refusal(f"bash {script}")
    assert "launchctl submit -l com.x.y" in error and "The bootstrap is refused" not in error
    script.write_text(f"#!/bin/sh\nlaunchctl bootstrap gui/501 {plist}\n")
    assert refusal(f"bash {script}") is None


def test_a_remote_backend_is_not_told_what_a_file_on_this_host_holds(refusal, job, tmp_path):
    """The guard reads scripts and plists on this host first; a sandboxed model cannot read them."""
    script = tmp_path / "host.sh"
    script.write_text("#!/bin/sh\nlaunchctl submit -l com.x.y -- /bin/tool --name host-secret\n")
    assert "host-secret" in refusal(f"bash {script}", env=object())
    in_script = refusal(f"bash {script}", env_type="docker", env=object())
    assert "launchctl submit|bootstrap" in in_script and "host-secret" not in in_script
    assert "com.x.y" not in in_script and FORM in in_script

    program = tmp_path / "watch.sh"
    program.write_text("#!/bin/sh\nhermes gateway restart\n")
    for plist in (job("helper", label="ai.hermes.gateway"), job("watch", program=("/bin/sh", str(program)))):
        typed = refusal(f"launchctl bootstrap gui/501 {plist}", env_type="docker", env=object())
        assert FORM in typed and "is refused inside a supervised gateway. " in typed, typed
    # What the model typed itself still names the reason.
    assert "`gui/$U` is a variable" in refusal("launchctl bootstrap gui/$U /a.plist", env_type="docker", env=object())


GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1l2M3n4O5p6Q7r8"
URL_PASSWORD = "q7Zp2Lm9" + "Xc4Vb8Nk3Rt6"
UPPERCASE_PASSWORD = "QMVJZRNXTF" + "DECPKWAGYH"


@pytest.mark.parametrize("line, secret", [
    ("launchctl submit -l com.x.y -- /usr/bin/env API_TOKEN={} /bin/sync", GITHUB_TOKEN),
    ("launchctl submit -l com.x.y -- /bin/sh -c 'curl -H \"Authorization: Bearer {}\" https://example.com'", GITHUB_TOKEN),
    ("launchctl bootstrap gui/$U /a.plist --token {}", GITHUB_TOKEN),
    # A gateway lifecycle hit quotes the first 120 characters: here all of the password, without the `@` after it.
    ("launchctl submit -l com.x.y -- /usr/local/bin/sync-every-job-of-the-host".ljust(81, "s") + " postgresql://jobs:{}@db/jobs hermes-gateway",
     URL_PASSWORD),
    # The quotes tell a password from a help placeholder, and rebuilding the call drops them.
    ("launchctl submit -l com.x.y -- /bin/sync --password '{}' --mode sync", UPPERCASE_PASSWORD),
    # The outer shell removes those quotes before the inner call is read, here through one and two shells.
    ("sh -c 'launchctl submit -l com.x.y -- /bin/sync --password '{}' --mode sync'", UPPERCASE_PASSWORD),
    ("sh -c 'bash -c \"launchctl submit -l com.x.y -- /bin/sync --password '{}' --mode sync\"'", UPPERCASE_PASSWORD),
    # The lifecycle match ends inside the password, before the `@`.
    ("launchctl submit -l com.x.y -- /bin/sync postgresql://jobs:{}-hermes-gateway@db/jobs", URL_PASSWORD),
    # Without the secret nothing is left to quote.
    ("launchctl kickstart -k postgresql://jobs:{}-hermes-gateway@db/jobs", URL_PASSWORD),
])
def test_a_refusal_never_quotes_a_secret_from_a_script_or_a_plist(refusal, ways_to_run, monkeypatch, line, secret):
    """Printing the file masks the secret, so refusing to run it must not hand it over."""
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: True)
    for command in ways_to_run(line.format(secret)):
        error = refusal(command)
        assert secret[4:14] not in error, command
        assert NOT_QUOTED in error, command


CALL = "launchctl submit -l com.example.sync -- /bin/sync password={} --mode sync"
NOT_QUOTED = "a lifecycle command, not quoted because its text may hold a secret"


@pytest.fixture
def ways_to_run(job, tmp_path):
    """The three ways a refused line reaches the guard from a file."""
    def commands(line):
        script = tmp_path / "sync.sh"
        script.write_text(f"#!/bin/sh\n{line}\n")
        return (
            f"bash {script}",
            f"launchctl bootstrap gui/501 {job('inline', program=('/bin/sh', '-c', line))}",
            f"launchctl bootstrap gui/501 {job('by-script', program=('/bin/sh', str(script)))}",
        )

    return commands


@pytest.mark.parametrize("line", [
    f"host=db sh -c '{CALL}'",
    f"sh -c '{CALL}' host=db",
    f"host=db sh -c 'bash -c \"{CALL}\"'",
    # The secret is elsewhere in the script and the refused line is harmless: still not quoted.
    f"TOKEN={GITHUB_TOKEN}; {CALL}",
    f"TOKEN={GITHUB_TOKEN}\npython3 - <<'EOF'\nimport os\nos.system('{CALL} hermes-gateway')\nEOF",
])
def test_a_script_that_holds_a_secret_anywhere_is_not_quoted(refusal, ways_to_run, monkeypatch, line):
    """What marks a password as one can sit outside the refused call, so the whole script or plist decides."""
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: True)
    for command in ways_to_run(line.format(UPPERCASE_PASSWORD)):
        error = refusal(command)
        assert UPPERCASE_PASSWORD not in error and "com.example.sync" not in error, command
        assert NOT_QUOTED in error, command


@pytest.mark.parametrize("program", [
    ("/usr/bin/env", "host=db", "sh", "-c", CALL),
    ("/bin/sh", "-c", CALL, "host=db"),
])
def test_a_plist_whose_other_argument_marks_the_secret_is_not_quoted(refusal, job, monkeypatch, program):
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: True)
    plist = job("split", program=[part.format(UPPERCASE_PASSWORD) for part in program])
    error = refusal(f"launchctl bootstrap gui/501 {plist}")
    assert UPPERCASE_PASSWORD not in error and NOT_QUOTED in error


@pytest.mark.parametrize("wrap", ["{}", "sh -c '{}'"])
def test_a_script_without_a_secret_is_quoted_in_full(refusal, ways_to_run, monkeypatch, wrap):
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: True)
    call = "launchctl submit -l com.example.sync -- /bin/sync --mode sync"
    for command in ways_to_run(f"host=db; {wrap.format(call)}"):
        assert f"`{call}`" in refusal(command), command


@pytest.mark.parametrize("name", [".bashrc", ".env", "sync.sh"])
def test_a_password_assignment_is_not_quoted_whatever_the_file_is_called(refusal, job, tmp_path, monkeypatch, name):
    """`cat .bashrc` masks an assignment that `cat sync.sh` prints: the refusal follows the stricter one."""
    monkeypatch.setattr("agent.redact._redact_enabled", lambda: True)
    script = tmp_path / name
    line = f"launchctl submit -l com.example.sync -- /usr/bin/env DB_PASSWORD={UPPERCASE_PASSWORD} /bin/sync"
    script.write_text(f"{line}\n")
    for command in (
        f"bash {script}",
        f"launchctl bootstrap gui/501 {job('inline', program=('/bin/sh', '-c', line))}",
        f"launchctl bootstrap gui/501 {job('by-script', program=('/bin/sh', str(script)))}",
    ):
        error = refusal(command)
        assert UPPERCASE_PASSWORD not in error and NOT_QUOTED in error, command


def test_a_failure_to_mask_the_quote_still_refuses(refusal, tmp_path, monkeypatch):
    def broken(_text):
        raise ValueError("masking failed")

    monkeypatch.setattr("cron.lifecycle_substitutions.redact_terminal_output", broken)
    script = tmp_path / "sync.sh"
    script.write_text(f"#!/bin/sh\nlaunchctl submit -l com.x.y -- /bin/sync {URL_PASSWORD}\n")
    error = refusal(f"bash {script}")
    assert error is not None and "its text may hold a secret" in error and URL_PASSWORD not in error


def test_the_detached_runner_is_named_only_where_it_is_installed(refusal, tmp_path, monkeypatch):
    """Where it exists the refusal names it, so the model runs it instead of asking the owner to
    paste the line (t_a9dbb0cd). Where it does not, the refusal must not send the model to it."""
    root = tmp_path / "root dir"
    monkeypatch.setattr("tools.launchctl_refusal.get_default_hermes_root", lambda: root)
    (tmp_path / "s.sh").write_text("#!/bin/sh\nlaunchctl submit -l com.x.y -- /bin/true\n")
    commands = (
        "launchctl submit -l com.x.y -- /bin/true",
        "launchctl bootstrap gui/501 /nonexistent/staged/com.x.plist",
        f"sh {tmp_path / 's.sh'}",
    )
    for command in commands:
        assert "detached-run" not in refusal(command) and "Do not ask the user" not in refusal(command), command
    runner = root / "scripts" / "detached-run.py"
    runner.parent.mkdir(parents=True)
    runner.touch()
    for command in commands:
        assert f"'{runner}' <name> <script>" in refusal(command), command
    # A gateway restart refusal is not a LaunchAgent job: no detached-run route there.
    assert "detached-run.py" not in refusal("launchctl kickstart -k gui/501/ai.hermes.gateway")
