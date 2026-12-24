"""t_68a28e58: every never-print value in the op cache is masked by exact match, served this session or not.

The needle policy is agent/secret_needles.py (a port of hermes-home's secret-leak-sweep build_needles); the
tests put a class table in a fake fleet root's config/secret-classes.json. Every value here is made up and
says so.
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

_CLASSES = {"never_print_names": {"password": "password", "notesPlain": "notes"}, "printable_names": ["username"]}


def _ss():
    from agent import secret_served
    return secret_served


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "state").mkdir()
    (root / "config" / "secret-classes.json").write_text(json.dumps(_CLASSES), encoding="utf-8")
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    _ss().clear_served_values()
    yield root
    _ss().clear_served_values()


_N = [0]


def _record(root, value, field="password", cache_dir=None, reload=True):
    """Write an op-cache record. ``reload``: drop the loaded masks, so the next call reads the cache; a log
    line formatted on another thread may already have loaded this (then empty) cache."""
    _N[0] += 1
    p = (cache_dir or root / "secrets" / "op-cache") / f"{_N[0]:064x}.json"
    p.write_text(json.dumps({"ref": f"op://v/item/{field}", "value": value, "fetched_at": time.time()}), encoding="utf-8")
    os.chmod(p, 0o600)
    if reload:
        with _ss()._LOCK:
            _ss()._VAULT.clear()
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
    (fleet / "state" / "secret-guard-off").write_text("", encoding="utf-8")
    assert PW in redact_registered_vault_values(f"pw {PW}")


USER = "TESTONLYuser0005@example.test"  # made up, a username field: printable, never a needle


def test_no_class_table_ever_loads_no_field(fleet):
    """Operator F1: with no good table ever loaded no field is a needle, so usernames and emails stay."""
    _record(fleet, USER, field="username")
    (fleet / "config" / "secret-classes.json").unlink()
    assert USER in redact_registered_vault_values(f"user {USER}")


@pytest.mark.parametrize("broken", ["{not json", json.dumps({"never_print_names": {"password": "password"},
                                                             "label_patterns": None, "printable_names": "username"})])
def test_failed_class_table_load_keeps_the_last_good_table(fleet, broken):
    """Operator F1: a good load, then a failed one (malformed, read mid-write): usernames and emails stay
    unmasked, passwords stay masked."""
    _record(fleet, PW)
    _record(fleet, USER, field="username")
    assert redact_registered_vault_values(f"{PW} {USER}") == f"{_ss().VAULT_MASK} {USER}"
    (fleet / "config" / "secret-classes.json").write_text(broken, encoding="utf-8")
    with _ss()._LOCK:
        _ss()._VAULT.clear()
    assert redact_registered_vault_values(f"{PW} {USER}") == f"{_ss().VAULT_MASK} {USER}"


def test_oversized_record_is_skipped_fast_and_counted(fleet):
    """Operator F2: a record over the 1 MB record cap is never read; the first load stays well under 1 s."""
    big = " ".join(f"TESTONLYbig{i:09d}" for i in range(1_000_000))  # made up, ~21 MB
    _record(fleet, big)
    _record(fleet, PW)
    before = _ss().WARNINGS.get("vault_record_unreadable", 0)
    t0 = time.monotonic()
    out = redact_registered_vault_values(f"pw {PW} big TESTONLYbig000000007")
    assert time.monotonic() - t0 < 1.0
    assert PW not in out and "TESTONLYbig000000007" in out
    assert _ss().WARNINGS.get("vault_record_unreadable", 0) == before + 1


def test_needle_inside_the_mask_text_never_grows_the_output(fleet):
    """Operator F3: a cached value that occurs inside the mask text is dropped, so passes are idempotent."""
    _record(fleet, "vault-secret")  # made up; a substring of «redacted-vault-secret»
    _record(fleet, PW)
    once = redact_registered_vault_values(f"pw {PW}")
    assert once == f"pw {_ss().VAULT_MASK}"
    assert redact_registered_vault_values(redact_registered_vault_values(once)) == once


def test_paged_class_wins_over_unknown_for_one_token(fleet):
    """Prism 687883c02f85: an unclassed record that sorts first must not hide the password record."""
    _N[0] = 0  # the unclassed record gets the smaller file name, so it is read first
    _record(fleet, PW, field="server")
    _record(fleet, PW)
    assert PW not in redact_registered_vault_values(f"pw {PW}")


def test_no_code_is_loaded_from_the_fleet_root(fleet):
    """Prism 7f16f503bbc6: an agent can write files under the fleet root; the mask must never run them."""
    marker = fleet / "ran.txt"
    (fleet / "scripts").mkdir()
    (fleet / "scripts" / "secret-leak-sweep.py").write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\nPAGED = ()\n"
        "def build_needles(cache_dir, cfg=None):\n    return {}, 0\n", encoding="utf-8")
    _record(fleet, PW)
    assert PW not in redact_registered_vault_values(f"pw {PW}")
    assert not marker.exists()


def test_printable_field_tokens_are_never_needles(fleet):
    _record(fleet, PW)
    _record(fleet, PW, field="username")
    assert PW in redact_registered_vault_values(f"pw {PW}")  # the sweep's rule: printable somewhere = not secret


def test_routed_profile_cache_dir_gets_its_own_entry_and_refresh(fleet, monkeypatch, tmp_path):
    """Prism 84cd5b5be7c6: a routed profile's OP_CACHE_DIR is masked after launch warmup, and its refresh
    thread reads that dir, not the launch scope's."""
    from agent import secret_scope
    _record(fleet, PW)
    _ss().start_vault_refresh()
    for t in [t for t in threading.enumerate() if t.name == "vault-mask-load"]:
        t.join(10)
    routed = tmp_path / "routed-cache"
    routed.mkdir()
    _record(fleet, PW2, cache_dir=routed)
    assert PW2 in redact_registered_vault_values(f"pw {PW2}")  # launch scope: not its cache
    monkeypatch.setattr(secret_scope, "current_secret_scope", lambda: {"OP_CACHE_DIR": str(routed)})
    out = redact_registered_vault_values(f"{PW} {PW2}")
    assert PW not in out and PW2 not in out
    pw3 = "TESTONLYvaultPw0003yy"  # made up
    monkeypatch.setattr(_ss(), "_VAULT_REFRESH_S", 0.0)
    _record(fleet, pw3, cache_dir=routed, reload=False)
    redact_registered_vault_values("trigger a refresh now")
    for t in [t for t in threading.enumerate() if t.name == "vault-mask-refresh"]:
        t.join(10)
    assert pw3 not in redact_registered_vault_values(f"pw {pw3}")


def test_json_escaped_value_is_found(fleet):
    """Prism 0f5fdd26f188: a value written with JSON escapes has no raw match."""
    _record(fleet, PW)
    esc = PW.replace("O", "\\u004f", 1).replace("v", "\\u0076", 1)
    doc = '{"result": "%s", "n": 1.50}' % esc
    assert PW not in doc
    out = redact_registered_vault_values(doc)
    assert json.loads(out)["result"] == _ss().VAULT_MASK and '"n": 1.50' in out


def test_json_key_holding_a_value_is_masked(fleet):
    _record(fleet, PW)
    out = redact_registered_vault_values('{"%s": 1, "x": "a\\nb"}' % PW.replace("O", "\\u004f", 1))
    assert list(json.loads(out)) == [_ss().VAULT_MASK, "x"]


def test_json_with_escapes_and_no_value_is_returned_unchanged(fleet):
    _record(fleet, PW)
    doc = '{"a": "line\\none \\u00e9", "b": [1, 2]}'
    assert redact_registered_vault_values(doc) is doc or redact_registered_vault_values(doc) == doc


def test_registered_value_at_an_escape_keeps_json_valid(fleet):
    """Prism 7d2d5807b9d5: the JSON guard covers the registered and served passes too."""
    from agent.redact import register_vault_redaction_value, clear_vault_redaction_values
    from agent.tool_dispatch_helpers import mask_cards_for_tool
    reg = "nTESTONLYreg0006"  # made up
    register_vault_redaction_value(reg)
    try:
        doc = '{"text": "a\\nTESTONLYreg0006 b", "pw": "%s"}' % reg
        out = mask_cards_for_tool("web_extract", doc)
        parsed = json.loads(out)
        assert parsed["text"] == "a\nTESTONLYreg0006 b" and parsed["pw"] == "«redacted-vault-secret»"
    finally:
        clear_vault_redaction_values()


def test_tool_complete_callback_gets_the_masked_result(fleet):
    """Prism 269c200f6a24: the client frame (Desktop tool.complete, API stream) is masked like history."""
    from types import SimpleNamespace
    from agent import tool_executor
    _record(fleet, PW)
    seen = []
    agent = SimpleNamespace(tool_complete_callback=lambda *a: seen.append(a), tool_progress_callback=None)
    ref = SimpleNamespace(name="web_extract", args={"url": "x"}, call_id="c1")
    tool_executor._emit_tool_complete_and_risk(agent, ref, f"page {PW}", None, False)
    assert seen and PW not in seen[0][-1] and _ss().VAULT_MASK in seen[0][-1]


def test_refresh_picks_up_new_values_and_keeps_old_ones(fleet, monkeypatch):
    p = _record(fleet, PW)
    assert PW not in redact_registered_vault_values(f"pw {PW}")
    monkeypatch.setattr(_ss(), "_VAULT_REFRESH_S", 0.0)
    p.unlink()
    _record(fleet, PW2, reload=False)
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


def test_json_only_hit_inside_an_escape_returns_the_input(fleet):
    """Prism 71ccd6da4c8c: a raw hit that starts inside an escape is no value; the document stays valid."""
    _record(fleet, "nTESTONLYreg0006")  # made up
    doc = '{"text":"a\\nTESTONLYreg0006 b"}'
    assert redact_registered_vault_values(doc) == doc


def test_json_decoded_mask_kept_when_a_raw_match_spans_syntax(fleet):
    """Prism adce58a14334: a match spanning JSON syntax must not undo an escaped value's mask."""
    from agent.redact import register_vault_redaction_value, clear_vault_redaction_values
    register_vault_redaction_value('TESTONLYend"')  # made up
    register_vault_redaction_value("TESTONLYother")  # made up
    try:
        out = redact_registered_vault_values('["TESTONLYend","\\u0054ESTONLYother"]')
        assert "ESTONLYother" not in out and "TESTONLYend" not in out
    finally:
        clear_vault_redaction_values()


def test_masked_key_never_overwrites_another_member(fleet):
    """Prism 4845ed485f25: a key that masks to an existing key keeps both values."""
    from agent.redact import register_vault_redaction_value, clear_vault_redaction_values
    register_vault_redaction_value("TESTONLYkey")  # made up
    try:
        out = json.loads(redact_registered_vault_values('{"«redacted-vault-secret»":1,"\\u0054ESTONLYkey":2}'))
        assert sorted(out.values()) == [1, 2] and "TESTONLYkey" not in json.dumps(out)
    finally:
        clear_vault_redaction_values()


def test_masked_key_never_takes_a_later_unmasked_key_name(fleet):
    """Prism 6a64f06ffbd2: an unmasked key keeps its own value when a masked key before it masks to its name."""
    from agent.redact import register_vault_redaction_value, clear_vault_redaction_values
    register_vault_redaction_value("TESTONLYkey")  # made up
    try:
        out = json.loads(redact_registered_vault_values('{"\\u0054ESTONLYkey":1,"«redacted-vault-secret»":2}'))
        assert out["«redacted-vault-secret»"] == 2 and 1 in out.values()
        assert "TESTONLYkey" not in json.dumps(out)
    finally:
        clear_vault_redaction_values()


def test_null_class_table_member_keeps_the_last_good_table(fleet):
    """Prism 5ec982ae2aca: an explicit null member must not skip the cache dir; the last good table is used."""
    _record(fleet, PW)
    _record(fleet, PW2, field="server")
    assert redact_registered_vault_values(f"value {PW} {PW2}") == f"value {_ss().VAULT_MASK} {PW2}"
    (fleet / "config" / "secret-classes.json").write_text(
        json.dumps({"never_print_names": {"password": "password"}, "sweep_ignore_names": None}), encoding="utf-8")
    with _ss()._LOCK:
        _ss()._VAULT.clear()
    failed = _ss().WARNINGS.get("vault_build_failed", 0)
    out = redact_registered_vault_values(f"value {PW} {PW2}")
    assert out == f"value {_ss().VAULT_MASK} {PW2}"
    assert _ss().WARNINGS.get("vault_build_failed", 0) == failed


def test_routed_entry_keeps_forms_the_launch_entry_learned(fleet, monkeypatch, tmp_path):
    """Prism c467fd71ed9b: a record removed after launch warmup stays masked in a routed scope too."""
    from agent import secret_scope
    p = _record(fleet, PW)
    assert PW not in redact_registered_vault_values(f"pw {PW}")  # launch scope learns it
    p.unlink()
    routed = tmp_path / "routed-cache"
    routed.mkdir()
    monkeypatch.setattr(secret_scope, "current_secret_scope", lambda: {"OP_CACHE_DIR": str(routed)})
    assert PW not in redact_registered_vault_values(f"pw {PW}")


def test_multimodal_envelope_is_masked_for_tool_complete(fleet):
    """Prism 7503132b3ef7: the browser envelope's text part and summary are masked; image data is not."""
    from types import SimpleNamespace
    from agent import tool_executor
    _record(fleet, PW)
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    env = {"_multimodal": True, "content": [{"type": "text", "text": f"stdout {PW}"}, img],
           "text_summary": f"stdout {PW}"}
    seen = []
    agent = SimpleNamespace(tool_complete_callback=lambda *a: seen.append(a), tool_progress_callback=None)
    ref = SimpleNamespace(name="browser_exec", args={}, call_id="c1")
    tool_executor._emit_tool_complete_and_risk(agent, ref, env, None, False)
    got = seen[0][-1]
    assert PW not in json.dumps(got) and got["content"][1] is img and PW in env["text_summary"]


def test_shape_floor_and_token_boundary_hold_for_the_whole_vault_mask(fleet):
    """t_93a33a06: an ordinary-shaped vault value is never masked, a short one only as its own token."""
    for value in ("Hunterhunter", "8055550142", "(805)555 0142", "+1-805-555 0142", "someone@example.com", "k7Qp2xRa", PW):
        _record(fleet, value)
    plain = "Hunterhunter, 8055550142, (805)555 0142, +1-805-555 0142, someone@example.com, /tmp/k7Qp2xRa/log"
    assert redact_registered_vault_values(plain) == plain
    mask = _ss().VAULT_MASK
    assert redact_registered_vault_values(f"pw=k7Qp2xRa x{PW}y") == f"pw={mask} x{mask}y"
