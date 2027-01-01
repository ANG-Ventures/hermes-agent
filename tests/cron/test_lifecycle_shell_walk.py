"""One walk of the command feeds the lifecycle guard's script, payload and launchctl checks (t_847cd40f)."""

import plistlib

import pytest

from cron.lifecycle_guard import (
    GatewayLifecycleBlocked,
    _iter_referenced_shell_scripts,
    _iter_shell_command_payloads,
    check_gateway_lifecycle,
    refused_launchctl_arguments,
    scan_gateway_lifecycle_detail,
)

LIFECYCLE = "hermes gateway " + "restart\n"
SUBMIT = "launchctl " + "submit -l x -- cmd"


@pytest.fixture
def refused(tmp_path):
    """Whether the guard refuses a command. ``bad.sh``, ``sub/deep.sh``, ``sub/same.sh`` and ``other/only.sh`` hold a
    lifecycle line."""
    for name in ("sub", "other"):
        (tmp_path / name).mkdir()
    for name in ("bad.sh", "sub/deep.sh", "sub/same.sh", "other/only.sh"):
        (tmp_path / name).write_text("#!/usr/bin/env bash\n" + LIFECYCLE)
    for name in ("same.sh", "ok.sh"):
        (tmp_path / name).write_text("#!/usr/bin/env bash\necho fine\n")
    return lambda command: scan_gateway_lifecycle_detail(command, cwd=str(tmp_path))[0]


@pytest.mark.parametrize("command", [
    # a `cd` ends with the shell it runs in
    "(cd sub); { bash bad.sh; }",
    "(cd .. && ls); bash bad.sh",
    "coproc w { cd sub; }; { bash bad.sh; }",
    "cd sub | cat; bash bad.sh",
    "cd sub && ls & bash bad.sh",
    'x="$(cd sub && pwd)"; bash bad.sh',
    # a payload starts in the directory of the command that runs it
    "cd sub; bash -c 'bash deep.sh'",
    "cd sub; { bash -c 'bash deep.sh'; }",
    "bash -c 'cd sub; bash -c \"bash deep.sh\"'",
    "eval 'cd sub'; bash deep.sh",
    # launchctl behind a reserved word
    f"{{ {SUBMIT}; }}",
    f"if true; then {SUBMIT}; fi",
    # substitutions and traps
    'echo "$(bash bad.sh)"',
    "echo `bash bad.sh`",
    "trap 'bash bad.sh' EXIT",
    "trap 'bash deep.sh' EXIT; cd sub",
    "cat <<EOF\nit's $(bash bad.sh)\nEOF",
])
def test_a_command_the_shell_runs_is_refused(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    # a `cd` can fail
    "{ cd missing; bash bad.sh; }",
    "cd missing || bash bad.sh",
    "cd sub; bash bad.sh",
    # a branch, a loop body or what follows a `break` may not run, and a loop turns more than once
    "if false; then cd sub; fi; bash bad.sh",
    "if true; then cd sub; else bash bad.sh; fi",
    "case x in y) cd sub;; *) bash bad.sh;; esac",
    "while true; do cd sub && break; cd /; done; bash deep.sh",
    "for d in 1 2; do bash deep.sh; cd sub; done",
    # a function runs as it is defined when it is called, and may return early
    "f() { cd sub; }; ( f() { cd other; }; ); f; bash deep.sh",
    "g() { :; }; f() { g; }; f; g() { cd sub; }; f; bash deep.sh",
    "f() { cd sub; return; cd /; }; f && bash deep.sh",
    # every definition is read, called by name or not
    "f() { :; }; f; f() { bash bad.sh; }",
    "f() { bash deep.sh; }; cd sub; $1",
    # a trap runs last, in the shell that set it
    "trap handler EXIT; handler() { bash bad.sh; }",
    "(trap 'bash deep.sh' EXIT; cd sub)",
    # a redirection is opened before its command runs
    "{ cd sub; } < <(bash bad.sh)",
    # a shell runs what the substitution prints
    "source <(cat <<'EOF'\nbash bad.sh\nEOF\n)",
    "bash < <(cat <<'EOF'\nbash bad.sh\nEOF\n)",
    f"source <(cat <<'EOF'\n{SUBMIT}\nEOF\n)",
    "source <(cat <<'EOF'\ncd sub\nEOF\n) && bash deep.sh",
])
def test_every_directory_a_command_may_run_in_is_read(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    "{ cd sub; bash only.sh; }",
    "if false; then cd sub; fi; bash only.sh",
    "f() { cd sub; bash only.sh; }; f; trap 'bash only.sh' EXIT",
    "for d in 1 2; do cd sub; bash only.sh; cd ..; done",
    "(cd other); bash only.sh",
    "cd sub && bash bad.sh",
    "{ cd sub && bash bad.sh; } || true",
    "cd other || bash only.sh",
    "trap 'bash deep.sh' EXIT; (cd sub)",
    "diff <(cat <<'EOF'\nbash bad.sh\nEOF\n) ok.sh",
])
def test_a_script_only_in_a_directory_the_command_cannot_run_in_is_allowed(refused, command):
    assert not refused(command)


def test_past_the_cap_the_likeliest_directories_are_still_read(refused, tmp_path):
    moves = "".join(f"cd {tmp_path}/d{n}; " for n in range(40))
    assert refused(f"{moves}cd {tmp_path}/sub; bash deep.sh")


def test_a_trap_in_a_payload_is_read_where_the_payload_ends(tmp_path):
    scripts = _iter_referenced_shell_scripts("bash -c 'trap \"bash x.sh\" EXIT; cd sub'", cwd=str(tmp_path))
    assert tmp_path / "sub" / "x.sh" in {path for path, _ in scripts}


def test_directories_that_lack_a_script_do_not_use_up_the_path_budget(tmp_path):
    command = "".join(f"cd d{n}; " for n in range(4)) + "".join(f"bash x{n}.sh; " for n in range(150))
    assert not scan_gateway_lifecycle_detail(command, cwd=str(tmp_path), read_remote_script_is_local=True)[0]


@pytest.mark.parametrize("command, in_own_directory, refuse", [
    ("{ cd sub; launchctl bootstrap gui/501 ./worker.plist; }", False, False),
    ("{ cd other; launchctl bootstrap gui/501 ./worker.plist; }", True, True),  # a gateway's
    ("if x; then cd other; else cd sub; fi; launchctl bootstrap gui/501 ./worker.plist", True, True),
    ("launchctl bootstrap gui/501 ./worker.plist", True, True),
])
def test_a_relative_plist_is_read_where_the_command_runs(
        refused, tmp_path, monkeypatch, command, in_own_directory, refuse):
    """Not in the directory of the guard's own process, where a harmless one may lie."""
    own = tmp_path / "gateway-cwd"
    own.mkdir()
    monkeypatch.chdir(own)
    plists = [(tmp_path / "sub", "com.example.b"), (tmp_path / "other", "ai.hermes.gateway")]
    for directory, label in plists + ([(own, "com.example.a")] if in_own_directory else []):
        (directory / "worker.plist").write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/true"]}))
    assert refused(command) is refuse


@pytest.mark.parametrize("command", [
    "(cd sub); bash ./same.sh",
    "echo '$(bash bad.sh)' '`bash bad.sh`'",
    r'echo "\$(bash bad.sh) \`bash bad.sh\`"',
    "trap - EXIT; trap 'bash ok.sh' EXIT",
    "paths=(./bad.sh ./ok.sh); echo ${#paths[@]}",
    f"git commit -m \"$(cat <<'EOF'\n`{SUBMIT}` and $(bash bad.sh) are refused\n./bad.sh\n{SUBMIT}\nEOF\n)\"",
    f"git commit -m \"$(cat <<'EOF'\n1) don't run `{SUBMIT}`\n{SUBMIT}\nEOF\n)\"; echo ok",
    f"cat > notes.md <<'EOF' && wc notes.md\nNever run `{SUBMIT}` or `bash bad.sh`.\nEOF",
])
def test_text_the_shell_does_not_run_is_allowed(refused, command):
    assert not refused(command)


# Every shape runs each `@` once, in `sub` when it says so. A new shape is one row.
SHAPES = [
    "@",
    "true && @ || @",
    "! @ | @ |& @ &",
    "x=1 @ > log 2>&1 < in",
    "{ @; }",
    "( @ )",
    "( { @; } ); { ( @ ); }",
    "if @; then @; elif @; then @; else @; fi",
    "for i in a b; do @; done; while @; do @; done",
    "for ((i=0; i<2; i++)); do @; done",
    "case x in a|(b) @;; *) @;; esac",
    "f() { @; }; f",
    "function f { if true; then @; fi; }; { f; }",
    "f() ( @ )\ng() { f; }\ng",
    "coproc { @; }",
    "coproc worker { @; }",
    "time -p @",
    "x=$(@)",
    'echo "a $(@) b"',
    "echo `@`",
    "echo $(( $(@) + 1 ))",
    "echo $(echo $(@))",
    "diff <(@) <(@)",
    "echo x > >(@)",
    "echo \"$(cat <<'E'\n1) don't\nE\n)\"; { @; }",
    "x=$(\n# don't :)\n@\necho \"$(echo ')')\"; @); { @; }",
    "echo $((1 << 2)); { @; }",
    "for i in $(@); do :; done",
    "a=($(@) b); [[ -n $(@) ]]",
    "cat <<EOF\n$(@)\nEOF",
    "bash <<'EOF'\n@\nEOF",
    "cat <<'EOF' | sh\n{ @; }\nEOF",
    "echo $'it\\'s'; { @; }",
    "true # it's a comment\n{ @; }",
    "true && \\\n { @; }",
    "true |\n  @",
    "eval '{ @; }'",
    "bash -c '( @ )'",
    "sudo -u x bash -c 'if true; then @; fi'",
    "trap '{ @; }' EXIT",
    "f() { @; }; trap f EXIT",
    "cd sub; bash -c '{ x=$(@); }' #sub",
    "(cd /); { cd sub && @; } #sub",
    "f() { @; }; cd sub; f #sub",
    "{ cd sub; }; if true; then @; fi #sub",
    "cd sub; (cd ..); echo \"$(@)\" #sub",
    "cd sub; cat <<EOF\n$(@)\nEOF #sub",
]


@pytest.mark.parametrize("shape", SHAPES)
def test_all_three_checks_see_every_command_of_a_shape(shape, tmp_path):
    shape, in_sub, _ = shape.partition(" #sub")
    cwd = tmp_path / "sub" if in_sub else tmp_path
    times = shape.count("@")

    def each(command):
        parts = shape.split("@")
        return "".join(part + (command.format(n) if n < times else "") for n, part in enumerate(parts))

    scripts = [path for path, _ in _iter_referenced_shell_scripts(each("bash probe{}.sh"), cwd=str(tmp_path))]
    assert {cwd / f"probe{n}.sh" for n in range(times)} <= set(scripts)
    payloads = {
        (text, directory) for text, dirs in _iter_shell_command_payloads(each("eval probe{}"), str(tmp_path))
        for directory in dirs}
    assert {(f"probe{n}", str(cwd)) for n in range(times)} <= payloads
    calls = [arguments[2] for arguments in refused_launchctl_arguments(each("launchctl submit -l probe{}"))]
    assert {f"probe{n}" for n in range(times)} <= set(calls)


def test_a_function_of_a_sourced_file_is_read(refused, tmp_path):
    (tmp_path / "lib.sh").write_text("run() { bash bad.sh; }\n")
    assert refused("source lib.sh; run")


def test_a_docstring_is_not_shell_and_shell_in_a_py_file_is(refused, tmp_path):
    (tmp_path / "tool.py").write_text('"""`bash bad.sh --verify` checks one host."""\nprint(1)\n')
    (tmp_path / "fake.py").write_text("echo `bash bad.sh`\n")
    assert not refused("bash tool.py")
    assert refused("bash fake.py")


def test_the_backticks_of_a_markdown_file_run_nothing(refused, tmp_path):
    (tmp_path / "notes.md").write_text("The old one (`./bad.sh`) is retired.\n")
    assert not refused("bash notes.md")


def test_a_cron_prompt_is_prose_and_its_script_is_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "job.sh").write_text(f"if true; then {SUBMIT}; fi\n")
    (scripts / "ok.sh").write_text("echo fine\n")
    prompt = f"Report failures. Don't fix them, and never use `{SUBMIT}`."
    check_gateway_lifecycle(prompt, "ok.sh")
    with pytest.raises(GatewayLifecycleBlocked):
        check_gateway_lifecycle(prompt, "job.sh")
