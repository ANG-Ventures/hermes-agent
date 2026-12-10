"""t_68a28e58: every never-print value in the op cache is masked by exact match, served this session or not.

The needles come from the fleet's ``scripts/secret-leak-sweep.py`` (hermes-home); this repo does not hold
it, so the tests put a stand-in with the same interface (``build_needles(cache_dir) -> ({token: class},
unreadable)`` and ``PAGED``) in a fake fleet root. Every value here is made up and says so.
"""

import asyncio
import json
import os
import threading
import time

import pytest

from agent.redact import redact_registered_vault_values, redact_sensitive_text

PW = "TESTONLYvaultPw0001"  # made up
PW2 = "TESTONLYvaultPw0002zz"  # made up
UNCLASSED = "TESTONLYunclassed0003"  # made up, class unknown: never a needle
SHORT = "TST0004"  # under 8 chars: never a needle

_SWEEP = '''
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parent / "lib"))
PAGED = ("password", "notes")
def build_needles(cache_dir, cfg=None):
    out, bad = {}, 0
    for p in sorted(pathlib.Path(cache_dir).iterdir()):
        if not p.name.endswith(".json"):
            continue
        try:
            rec = json.loads(p.read_text())
        except ValueError:
            bad += 1
            continue
        field = rec["ref"].rsplit("/", 1)[-1]
        cls = {"password": "password", "notesPlain": "notes"}.get(field, "unknown")
        for line in rec["value"].splitlines():
            for tok in line.split():
                if len(tok) >= 8:
                    out[tok] = cls
    return out, bad
'''


def _ss():
    from agent import secret_served
    return secret_served


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "state").mkdir()
    (root / "scripts" / "secret-leak-sweep.py").write_text(_SWEEP)
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    _ss().clear_served_values()
    yield root
    _ss().clear_served_values()


_N = [0]


def _record(root, value, field="password"):
    _N[0] += 1
    p = root / "secrets" / "op-cache" / f"{_N[0]:064x}.json"
    p.write_text(json.dumps({"ref": f"op://v/item/{field}", "value": value, "fetched_at": time.time()}))
    os.chmod(p, 0o600)
    return p


def test_unserved_vault_value_is_masked_in_tool_text(fleet):
    _record(fleet, PW)
    out = redact_sensitive_text(f"DB_PASS read from a .env on another host: {PW}\n")
    assert PW not in out and _ss().VAULT_MASK in out


def test_lines_and_tokens_of_a_note_are_needles(fleet):
    _record(fleet, f"backup codes\n{PW} {PW2}\n", field="notesPlain")
    out = redact_registered_vault_values(f"code one {PW}, code two {PW2}")
    assert PW not in out and PW2 not in out


def test_unknown_class_and_short_values_are_not_masked(fleet):
    _record(fleet, UNCLASSED, field="server")
    _record(fleet, SHORT)
    text = f"{UNCLASSED} {SHORT}"
    assert redact_registered_vault_values(text) == text


def test_longest_value_wins_over_its_prefix(fleet):
    _record(fleet, PW)
    _record(fleet, PW + "EXTRA9")
    out = redact_registered_vault_values(f"x {PW}EXTRA9 y")
    assert out == f"x {_ss().VAULT_MASK} y"


def test_guard_off_switch_turns_it_off(fleet):
    _record(fleet, PW)
    (fleet / "state" / "secret-guard-off").write_text("")
    assert PW in redact_registered_vault_values(f"pw {PW}")


def test_no_sweep_script_masks_nothing_and_does_not_raise(fleet):
    _record(fleet, PW)
    (fleet / "scripts" / "secret-leak-sweep.py").unlink()
    assert PW in redact_registered_vault_values(f"pw {PW}")


def test_sweep_import_leaves_no_trace_in_sys_path_or_modules(fleet):
    import sys
    (fleet / "scripts" / "lib" / "t68_sweep_helper_mod.py").write_text("X = 1\n")
    (fleet / "scripts" / "secret-leak-sweep.py").write_text(_SWEEP.replace("PAGED", "import t68_sweep_helper_mod\nPAGED", 1))
    _record(fleet, PW)
    before = list(sys.path)
    assert PW not in redact_registered_vault_values(f"pw {PW}")
    assert sys.path == before
    assert "t68_sweep_helper_mod" not in sys.modules


def test_refresh_picks_up_new_values_and_keeps_old_ones(fleet, monkeypatch):
    p = _record(fleet, PW)
    assert PW not in redact_registered_vault_values(f"pw {PW}")
    monkeypatch.setattr(_ss(), "_VAULT_REFRESH_S", 0.0)
    p.unlink()
    _record(fleet, PW2)
    redact_registered_vault_values("trigger a refresh now")
    for t in [t for t in threading.enumerate() if t.name == "vault-mask-refresh"]:
        t.join(10)
    out = redact_registered_vault_values(f"{PW} {PW2}")
    assert PW not in out and PW2 not in out  # PW is kept: grow-only, like the served sets


def test_start_vault_refresh_loads_in_background(fleet):
    _record(fleet, PW)
    _ss().start_vault_refresh()
    for t in [t for t in threading.enumerate() if t.name == "vault-mask-load"]:
        t.join(10)
    assert _ss().vault_max_len() == len(PW)


def test_json_in_stays_json_out_when_a_match_starts_inside_an_escape(fleet):
    needle = "nTESTONLYesc0005"  # made up; the text holds a newline then "TESTONLYesc0005", not the needle
    _record(fleet, needle)
    _record(fleet, PW)
    doc = '{"msg": "line one\\nTESTONLYesc0005 rest", "pw": "%s", "n": 1.50, "big": 1e400}' % PW
    out = redact_registered_vault_values(doc)
    parsed = json.loads(out)
    assert parsed["msg"] == "line one\nTESTONLYesc0005 rest"
    assert parsed["pw"] == _ss().VAULT_MASK
    assert '"n": 1.50' in out and '"big": 1e400' in out  # number literals kept as written


def test_json_with_a_value_inside_a_string_stays_valid(fleet):
    _record(fleet, PW)
    doc = json.dumps({"rows": [{"name": "svc", "config": f"user=a pass={PW} host=b"}]}, indent=2)
    out = redact_sensitive_text(doc)
    assert PW not in out
    assert json.loads(out)["rows"][0]["name"] == "svc"


def test_long_value_does_not_hit_the_recursion_limit(fleet):
    long_tok = "TESTONLY" + "x9" * 3000  # made up
    _record(fleet, long_tok)
    out = redact_registered_vault_values(f"blob {long_tok} end")
    assert out == f"blob {_ss().VAULT_MASK} end"


def test_general_tool_path_masks_every_tool(fleet):
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    _record(fleet, PW)
    for name in ("web_extract", "delegate_task", "some_plugin_tool", "read_file"):
        assert PW not in mask_cards_for_tool(name, f"page text {PW}")
    parts = mask_cards_for_tool("browser_vision", [{"type": "text", "text": f"pw {PW}"},
                                                    {"type": "image_url", "image_url": {"url": "x"}}])
    assert PW not in parts[0]["text"] and parts[1]["type"] == "image_url"


def test_vision_analysis_text_is_masked(fleet):
    from tools import vision_tools
    _record(fleet, PW)

    async def stage(prompt, debug, temps):
        return f"The screenshot shows the password field: {PW}", None

    out = asyncio.run(vision_tools._run_analysis("image", "x.png", "what is shown", None, stage))
    assert PW not in out and json.loads(out)["success"] is True
