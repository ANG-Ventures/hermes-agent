"""``config set`` must not strip comments from config.yaml (t_b8816229).

Comments in profile configs carry rulings that lints cite; a one-line set
used to re-dump the whole file through PyYAML and delete every comment.
"""

import os
from unittest.mock import patch

import pytest

from hermes_cli import config as config_mod
from hermes_cli.config import set_config_value


FIXTURE = """\
# Top-of-file note: RULED values below are cited by fleet-config-lint.
model:
  default: gpt-x  # pinned by ops
  provider: openrouter
agent:
  # RULED 3600 (t_115415a6): do not lower without a ruling.
  idle_compact_after_seconds: 3600
  reasoning_effort: medium
  max_turns: 90
display:
  skin: default
custom_providers:
  # first provider stays commented
  - name: local
    api_key: old  # rotated quarterly
"""


@pytest.fixture(autouse=True)
def _isolated_hermes_home(tmp_path):
    """Point HERMES_HOME at a temp dir so tests never touch real config."""
    env_file = tmp_path / ".env"
    env_file.touch()
    with patch.dict(os.environ, {"HERMES_HOME": str(tmp_path)}):
        yield tmp_path


def _cfg(home):
    return home / "config.yaml"


def _write(home, text=FIXTURE):
    _cfg(home).write_text(text, encoding="utf-8")


def test_set_existing_scalar_is_byte_identical_except_that_line(_isolated_hermes_home):
    _write(_isolated_hermes_home)
    before = FIXTURE.splitlines(keepends=True)

    set_config_value("agent.reasoning_effort", "high")

    after = _cfg(_isolated_hermes_home).read_text(encoding="utf-8").splitlines(keepends=True)
    assert len(after) == len(before)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    assert changed == [before.index("  reasoning_effort: medium\n")]
    assert after[changed[0]] == "  reasoning_effort: high\n"


def test_set_scalar_with_inline_comment_keeps_the_comment(_isolated_hermes_home):
    _write(_isolated_hermes_home)

    set_config_value("model.default", "gpt-y")

    text = _cfg(_isolated_hermes_home).read_text(encoding="utf-8")
    assert text == FIXTURE.replace("default: gpt-x  # pinned", "default: gpt-y  # pinned")


def test_new_key_is_inserted_without_touching_other_lines(_isolated_hermes_home):
    _write(_isolated_hermes_home)

    set_config_value("agent.max_iterations_note", "7")

    text = _cfg(_isolated_hermes_home).read_text(encoding="utf-8")
    assert text == FIXTURE.replace(
        "  max_turns: 90\n", "  max_turns: 90\n  max_iterations_note: 7\n"
    )


def test_list_index_write_keeps_comments(_isolated_hermes_home):
    _write(_isolated_hermes_home)

    set_config_value("custom_providers.0.api_key", "new")

    text = _cfg(_isolated_hermes_home).read_text(encoding="utf-8")
    for line in FIXTURE.splitlines():
        if "#" in line and "api_key" not in line:
            assert line in text
    assert "rotated quarterly" in text
    # The key itself moves to .env (upstream); config.yaml keeps a reference that resolves to it.
    stored = config_mod.yaml.safe_load(text)["custom_providers"][0]["api_key"]
    assert stored.startswith("${") and config_mod.get_env_value(stored[2:-1]) == "new"


def _force_lossy_render(monkeypatch):
    """Simulate a render path that cannot keep comments (PyYAML fallback)."""
    import utils.files

    monkeypatch.setattr(config_mod, "_targeted_config_edit", lambda *a, **k: None)

    def _boom(*_a, **_k):
        raise RuntimeError("ruamel unavailable")

    monkeypatch.setattr(utils.files, "roundtrip_yaml_render", _boom)


def test_refuses_with_diff_when_comments_would_be_lost(_isolated_hermes_home, monkeypatch, capsys):
    _write(_isolated_hermes_home)
    _force_lossy_render(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        set_config_value("agent.reasoning_effort", "high")

    assert exc.value.code == 1
    assert _cfg(_isolated_hermes_home).read_text(encoding="utf-8") == FIXTURE
    err = capsys.readouterr().err
    assert "drop" in err and "comment" in err
    assert "-  # RULED 3600 (t_115415a6): do not lower without a ruling." in err
    assert "--force" in err


def test_force_accepts_comment_loss(_isolated_hermes_home, monkeypatch):
    _write(_isolated_hermes_home)
    _force_lossy_render(monkeypatch)

    set_config_value("agent.reasoning_effort", "high", force=True)

    text = _cfg(_isolated_hermes_home).read_text(encoding="utf-8")
    assert "RULED" not in text
    assert config_mod.yaml.safe_load(text)["agent"]["reasoning_effort"] == "high"


def test_custom_toplevel_notice_only_for_custom_toplevel_keys(_isolated_hermes_home, capsys):
    _write(_isolated_hermes_home)

    set_config_value("agent.not_a_real_subkey_xyz", "1")
    out = capsys.readouterr().out
    assert "not a recognized config key" in out
    assert "Custom top-level keys" not in out

    set_config_value("my_custom_toplevel_xyz", "1")
    assert "Custom top-level keys" in capsys.readouterr().out


def test_backup_sibling_holds_exact_pre_write_bytes(_isolated_hermes_home):
    """Every `config set` that changes the file leaves a config.yaml.bak-configset-* sibling with the
    OLD bytes (t_6da78aab: the 09-25 daedalus rewrite had none; profile-config-keyguard also needs
    it to accept a guarded-key change)."""
    _write(_isolated_hermes_home)

    set_config_value("agent.reasoning_effort", "high")

    baks = sorted(_isolated_hermes_home.glob("config.yaml.bak-configset-*"))
    assert len(baks) == 1, baks
    assert baks[0].read_text(encoding="utf-8") == FIXTURE
    assert _cfg(_isolated_hermes_home).read_text(encoding="utf-8") != FIXTURE


def test_no_backup_when_nothing_changes(_isolated_hermes_home):
    _write(_isolated_hermes_home)

    set_config_value("agent.reasoning_effort", "medium")  # already medium in FIXTURE

    assert list(_isolated_hermes_home.glob("config.yaml.bak-configset-*")) == []


@pytest.mark.parametrize("line, comments", [
    ("  k: 'a # b'", []),
    ("  k: 'a # b'  # note", ["# note"]),
    (r'  - k: "a \" # b"  # note', ["# note"]),
    ("  - 'it''s # b' # note", ["# note"]),
    ("  k: it's # note 'x'", ["# note 'x'"]),
    ("  k: ['a', b] # note", ["# note"]),
    ("  k: 'open # still counted", ["# still counted"]),
    ("  # k: 'a # b'", ["# k: 'a # b'"]),
])
def test_comment_census_skips_a_hash_inside_a_quoted_value(line, comments):
    from hermes_cli.config import _yaml_comment_lines

    assert list(_yaml_comment_lines(line).elements()) == comments


def test_set_replaces_a_quoted_value_that_contains_a_hash(_isolated_hermes_home):
    config = _isolated_hermes_home / "config.yaml"
    config.write_text("updates:\n  parked_branch_strategy: 'x # y'  # why\n", encoding="utf-8")
    set_config_value("updates.parked_branch_strategy", "switch")
    assert config.read_text(encoding="utf-8") == "updates:\n  parked_branch_strategy: switch  # why\n"


def test_set_edits_in_place_in_a_file_only_the_shared_yaml_policy_accepts(_isolated_hermes_home):
    """The in-place edit composes with ``hermes_yaml``, the policy the config loader reads by. ruamel's own 1.2
    composer refuses this list, and the write then re-renders lines nobody asked to change."""
    text = 'custom_note: ["x":1]\nagent:\n  reasoning_effort:   medium  # why\n'
    _write(_isolated_hermes_home, text)
    set_config_value("agent.reasoning_effort", "high")
    assert _cfg(_isolated_hermes_home).read_text(encoding="utf-8") == text.replace("medium", "high")
