"""A script named in a group, a compound command or a called function is read like one at the top level (t_97bbc70e)."""

from pathlib import Path

import pytest

from cron.lifecycle_guard import scan_gateway_lifecycle_detail


@pytest.fixture
def refused(tmp_path):
    """Whether the guard refuses a command; ``bad.sh`` and ``sub/deep.sh`` hold a gateway lifecycle line."""
    (tmp_path / "sub").mkdir()
    for name in ("bad.sh", "sub/deep.sh"):
        script = tmp_path / name
        script.write_text("#!/usr/bin/env bash\nhermes gateway " + "restart\n")
        script.chmod(0o755)
    (tmp_path / "ok.sh").write_text("#!/usr/bin/env bash\necho fine\n")

    def scan(command: str) -> bool:
        return scan_gateway_lifecycle_detail(command, cwd=str(tmp_path))[0]

    return scan


@pytest.mark.parametrize("command", [
    "{ bash bad.sh; }",
    "{ ./bad.sh; } > log 2>&1",
    "{ { source bad.sh; }; }",
    "( { bash bad.sh; } )",
    "true && { bash bad.sh; }",
    "echo x | { bash bad.sh; }",
    "{ if true; then echo a; fi }; { bash bad.sh; }",
    "{ bash -c 'bash bad.sh'; }",
    "{ eval 'bash bad.sh'; }",
    "{ cd sub; bash deep.sh; }",
    "coproc { bash bad.sh; }",
    "coproc worker { bash bad.sh; }",
])
def test_a_script_in_a_group_is_read(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    "f() { bash bad.sh; }; f",
    "f () { ./bad.sh; }; f arg",
    "function f { bash bad.sh; }; f",
    "function f() { bash bad.sh; }; f",
    "f()\n{ bash bad.sh; }\nf",
    "f() { if true; then bash bad.sh; fi; }; f",
    "f() { bash bad.sh; }; g() { f; }; g",
    "f() { bash bad.sh; }; true && f",
    'f() { bash bad.sh; }; x="$(f)"',
    "f() { bash bad.sh; }; trap f EXIT",
    "f() { bash deep.sh; }; cd sub; f",
    "f() { bash -c 'bash bad.sh'; }; f",
])
def test_a_script_in_a_called_function_is_read(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    "if true; then bash bad.sh; fi",
    "if bash bad.sh; then :; fi",
    "if false; then :; elif bash bad.sh; then :; fi",
    "if false; then :; else bash bad.sh; fi",
    "for i in 1; do bash bad.sh; done",
    "while true; do bash bad.sh; done",
    "until bash bad.sh; do :; done",
    "! bash bad.sh",
    "time -p bash bad.sh",
])
def test_a_script_behind_a_reserved_word_is_read(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    "(bash bad.sh)",
    "true && bash bad.sh",
    "false || bash bad.sh",
    "case x in x) bash bad.sh;; esac",
])
def test_forms_that_were_already_read_still_are(refused, command):
    assert refused(command)


@pytest.mark.parametrize("command", [
    "f() { bash bad.sh; }",
    "f() { bash bad.sh; }; g",
    "f() { if true; then bash bad.sh; fi; }; bash ok.sh",
    "f() { bash bad.sh; }; g() { f; }",
])
def test_a_script_in_a_function_nothing_here_names_is_read(refused, command):
    """Something can still call it: a ``"$1"``, a ``trap``, a later line of the same shell."""
    assert refused(command)


@pytest.mark.parametrize("command", [
    "echo { bash bad.sh }",
    "echo '{ bash bad.sh; }'",
    "{ bash ok.sh; }; if true; then bash ok.sh; fi",
    "{ cat bad.sh; }",
    "{ bash -n bad.sh; }",
])
def test_a_script_that_does_not_run_is_allowed(refused, command):
    assert not refused(command)


def test_a_script_file_that_groups_its_calls_is_read(refused, tmp_path):
    (tmp_path / "outer.sh").write_text("#!/usr/bin/env bash\nrun() { bash bad.sh; }\nif true; then run; fi\n")
    assert refused("bash outer.sh")


@pytest.mark.parametrize("command", [
    "bash bad.sh; ./loop.sh",
    "bash bad.sh; { ./loop.sh; }",
    "bash loop.sh; bash bad.sh",
    "{ bash loop.sh; }; { bash bad.sh; }",
])
def test_a_symlink_loop_does_not_hide_another_script(refused, tmp_path, monkeypatch, command):
    """``Path.resolve`` raises RuntimeError on a loop up to Python 3.12; the raise ended the whole script walk."""
    loop = tmp_path / "loop.sh"
    loop.symlink_to(loop.name)
    resolve = Path.resolve

    def resolve_as_on_3_12(self, strict=False):
        if self == loop:
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_as_on_3_12)
    assert refused(command)
