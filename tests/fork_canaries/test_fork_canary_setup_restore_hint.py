"""Fork canary: the setup wizard's "restore it with" line works when pasted (audit S05).

Surface: ``hermes_cli/setup.py::_run_setup_wizard_impl`` (upstream's file) quoting both paths with
``cli_hint.hint_value`` (fork-only). The other S05 consumer, the CLI exit summary, is held by
``tests/hermes_cli/test_exit_summary_resume_hint.py``.
"""

from __future__ import annotations

import re
import subprocess
from argparse import Namespace
from contextlib import ExitStack
from unittest.mock import patch

from hermes_cli import setup as setup_mod


def test_the_printed_restore_command_restores_the_old_config(tmp_path, monkeypatch, capsys):
    """RED-PROVABLE: print the bare paths (``cp {_backup_path} {config_path}``): the space and quote in
    the home directory break the command and the old config never comes back."""
    home = tmp_path / "Ace's hermes home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    config = home / "config.yaml"
    config.write_text("model:\n  default: hand-tuned\n", encoding="utf-8")
    with ExitStack() as st:
        for target, kw in [("hermes_cli.setup.is_interactive_stdin", {"return_value": True}),
                           ("hermes_cli.config.is_managed", {"return_value": False}),
                           ("hermes_cli.auth.get_active_provider", {"return_value": "openrouter"}),
                           ("hermes_cli.setup._print_setup_summary", {}),
                           ("hermes_cli.setup._run_full_setup", {})]:  # the questions, not the wizard
            st.enter_context(patch(target, **kw))
        setup_mod._run_setup_wizard_impl(Namespace(section=None, reset=False, quick=False, reconfigure=False))
    printed = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    hints = [line.strip() for line in printed.splitlines() if line.strip().startswith("cp ")]
    assert len(hints) == 1, printed

    config.write_text("model:\n  default: overwritten\n", encoding="utf-8")
    pasted = subprocess.run(["/bin/bash", "-c", hints[0]], cwd=tmp_path, capture_output=True, text=True)
    assert pasted.returncode == 0, f"{hints[0]!r}: {pasted.stderr}"
    assert "hand-tuned" in config.read_text(encoding="utf-8")
