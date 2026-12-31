"""One walk of the command feeds the lifecycle guard's script, payload and launchctl checks (t_847cd40f)."""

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
    """Whether the guard refuses a command. ``bad.sh``, ``sub/deep.sh`` and ``sub/same.sh`` hold a lifecycle line."""
    (tmp_path / "sub").mkdir()
    for name in ("bad.sh", "sub/deep.sh", "sub/same.sh"):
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
    "(cd sub); bash ./same.sh",
    "{ cd sub; bash bad.sh; }",  # there is no sub/bad.sh; the plain `cd sub; bash bad.sh` was always allowed
    "echo '$(bash bad.sh)' '`bash bad.sh`'",
    r'echo "\$(bash bad.sh) \`bash bad.sh\`"',
    "trap - EXIT; trap 'bash ok.sh' EXIT",
    "paths=(./bad.sh ./ok.sh); echo ${#paths[@]}",
    "f() {\n  bash bad.sh\n}\nbash ok.sh",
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
    payloads = set(_iter_shell_command_payloads(each("eval probe{}"), str(tmp_path)))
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
