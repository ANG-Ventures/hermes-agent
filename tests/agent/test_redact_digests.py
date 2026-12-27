"""A value this host does not hold is masked from its salted digest (docs/secret-masking-by-value.md). Every value here
is made up."""

from __future__ import annotations

import json
import time

import pytest

from agent import redact_digests, redact_home_files, redact_secret_sources
from agent.tool_dispatch_helpers import make_tool_result_message
from hermes_constants import reset_hermes_home_override, set_hermes_home_override, hermes_home_key

MASK = redact_secret_sources.REDACTED_SECRET_SOURCE_VALUE
# Each holds a stopword of .gitleaks.toml ("cdef", "mnop"): a made-up value, not a leak.
HEX = "0f3a9c1e7b28cdef" * 4
LONG = "rig-Zk3vQ9xLmT2b_R7mnopHjY8pD4sGfA6uEo1KiVtXqMrBw=="
KEY = "Wq8ZtN5rLx2Vmnop3JhG6sKd"
ENV_ONLY = "Hy6TgB4nUj8mnopLp9QaZ3wR"
WEAK = {"PROXY_API_KEY": "local-proxy", "WORDS_API_KEY": "only-lower-case-words-in-here", "SHORT_API_KEY": "k3y-Local-42",
        "MIDDLE_API_KEY": "Ab1Cd2mnop4Ij5Kl6M", "FEW_API_KEY": "ab12" * 8, "LETTERS_API_KEY": "QwErTymnopAsDfGhJkLzXcVbNm"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for module, name in [(redact_digests, "_BY_HOME"), (redact_secret_sources, "_VALUES_BY_HOME"),
                         *((redact_home_files, n) for n in ("_HELD", "_VIEWS", "_DUE", "_GIVEN", "_ROOTS"))]:
        monkeypatch.setattr(module, name, {})
    monkeypatch.setattr(redact_home_files, "_RECHECK_S", 0.0)


@pytest.fixture
def studio(tmp_path):
    root = tmp_path / "studio"
    (root / "state").mkdir(parents=True)
    _env(root, {"RIG_API_KEY": KEY, "ENV_API_KEY": ENV_ONLY, **WEAK})
    (root / "mem0.json").write_text(json.dumps({"admin_api_key": HEX, "service_api_key": LONG}), encoding="utf-8")
    return root


@pytest.fixture
def host(tmp_path):
    """The run's home on the pool host: it holds none of the files."""
    home = tmp_path / "host" / "profiles" / "alpha"
    home.mkdir(parents=True)
    token = set_hermes_home_override(str(home))
    yield hermes_home_key(home)
    reset_hermes_home_override(token)


def _env(root, values):
    (root / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")


def _sent(studio):
    """What crosses the connection: JSON, as the stub writes it."""
    return json.loads(json.dumps(redact_home_files.masks_for_loop(hermes_home_key(studio))))


def _masked(text):
    return redact_secret_sources.redact_secret_source_values(text)


def test_values_a_host_never_got_are_masked_from_their_digests(studio, host):
    printed = (studio / "mem0.json").read_text(encoding="utf-8") + (studio / ".env").read_text(encoding="utf-8")
    assert _masked(printed) == printed
    redact_home_files.take_masks(host, _sent(studio), {"ENV_API_KEY": ENV_ONLY})
    for out in (_masked(printed), make_tool_result_message("some_plugin_tool", printed, "c1")["content"]):
        assert not any(value in out for value in (HEX, LONG, KEY, ENV_ONLY))
        assert out.count(MASK) == 4


@pytest.mark.parametrize("around", ["{}", "KEY={}", "'{}'", "Bearer {}.", "http://h/?key={}&x=1", "a/{}/b", '{{"k":"{}"}}',
                                    "line\\n{}\\nline", "\\u0022{}\\u0022", "x1-{}-9"])
def test_a_value_is_found_at_every_token_boundary(host, around):
    redact_home_files.take_masks(host, redact_digests.make_digests([HEX, LONG]), {})
    for value in (HEX, LONG):
        assert _masked(around.format(value)) == around.format(MASK)
    assert _masked(f"{HEX} {LONG},{HEX}") == f"{MASK} {MASK},{MASK}"


def test_what_is_sent_holds_no_value_no_weak_ones_digest_and_a_new_salt_each_run(studio):
    first, second = _sent(studio), _sent(studio)
    assert {int(size): len(digests) for size, digests in first["sizes"].items()} == {
        len(HEX): 1, len(LONG): 1, len(KEY): 2}
    assert not any(value in json.dumps(first) for value in (HEX, LONG, KEY, ENV_ONLY, *WEAK.values()))
    assert len(bytes.fromhex(first["salt"])) == 32 and first["salt"] != second["salt"]
    assert not {d for ds in first["sizes"].values() for d in ds} & {d for ds in second["sizes"].values() for d in ds}


def test_a_weak_value_the_host_was_given_is_masked_only_as_a_whole_token(studio, host):
    redact_home_files.take_masks(host, _sent(studio), {"PROXY_API_KEY": "local-proxy"})
    assert _masked("KEY=local-proxy my-local-proxy") == f"KEY={MASK} my-local-proxy"


def test_a_run_started_after_a_rotation_masks_the_new_value(studio, host):
    new = "Rt5YuI8oPmnop2SdF6gHj9Kl"
    redact_home_files.take_masks(host, _sent(studio), {})
    _env(studio, {"RIG_API_KEY": new})
    assert _masked(f"{KEY} {new}") == f"{MASK} {new}"       # this run was told before the rotation
    redact_home_files.take_masks(host, _sent(studio), {})
    assert _masked(f"{KEY} {new}") == f"{MASK} {MASK}"      # its stub still holds the replaced one


def test_the_switch_file_on_the_boards_host_turns_the_loops_mask_off(studio, host):
    (studio / "state" / "secret-guard-off").touch()
    assert _sent(studio) is None
    redact_home_files.take_masks(host, None, {"ENV_API_KEY": ENV_ONLY})
    assert _masked(f"{ENV_ONLY} {KEY}") == f"{ENV_ONLY} {KEY}"


@pytest.mark.parametrize("pattern", ["a-", "a1-b2-c3-d4-e5-f6-", "0123456789abcdef"])
def test_the_worst_text_is_judged_in_bounded_time(host, pattern):
    """50 KB with a token boundary at every other character, against 45 values of 32 lengths. The limit is wide of the
    0.4 s measured; a digest at every offset of every length took ten times that."""
    values = [(HEX + LONG[4:40] + HEX)[: 24 + n % 32] + f"-{n:02}" for n in range(45)]
    sent = redact_digests.make_digests(values)
    assert len(sent["sizes"]) == 32
    redact_home_files.take_masks(host, sent, {})
    text = (pattern * 50_000)[:50_000]
    began = time.process_time()
    assert redact_digests.redact_digests(host, text, MASK) == text
    assert time.process_time() - began < 2.5
