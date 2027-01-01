"""The model-options payload reads a profile's secrets and checks its plugin config once, however many providers exist.

It did both per provider: on the default gateway ``GET /p/argus/api/model/options`` took 404 s (t_84b088a6). These
tests count the reads through the real builder; none of them reads a clock.
"""

import contextvars
import json
import threading
import time

import pytest

import providers
from agent.credential_pool import load_pool
from hermes_cli import secret_snapshot
from hermes_cli.auth import PROVIDER_REGISTRY
from hermes_cli.auth_declared_providers import provider_env_base_url
from hermes_cli.config import get_env_value_prefer_dotenv
from hermes_cli.inventory import build_model_options_payload, load_picker_context
from hermes_cli.shared_reads import shared_reads
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

_PLUGIN = """from providers import register_provider
from providers.base import ProviderProfile
register_provider(ProviderProfile(name="shared-reads-demo", base_url="http://127.0.0.1:9/v1"))
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    plugin = home / "plugins" / "model-providers" / "shared-reads-demo"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text(_PLUGIN, encoding="utf-8")
    (plugin / "plugin.yaml").write_text("name: shared-reads-demo\nkind: model-provider\n", encoding="utf-8")
    (home / "config.yaml").write_text("model:\n  default: m\n  provider: deepseek\n", encoding="utf-8")
    (home / ".env").write_text("DEEPSEEK_API_KEY=first-key-0123456789\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr("hermes_cli.model_catalog.get_catalog", lambda **k: {})
    monkeypatch.setattr("hermes_cli.models.provider_model_ids", lambda provider, **k: [f"{provider}-model"])
    return home


def _count(monkeypatch, module, name):
    calls, real, me = [], getattr(module, name), threading.get_ident()

    def counted(*args, **kwargs):
        if threading.get_ident() == me:  # background refreshes read live, on their own threads
            calls.append(args)
        return real(*args, **kwargs)
    monkeypatch.setattr(module, name, counted)
    return calls


def test_model_options_reads_the_profile_once_not_once_per_provider(home, monkeypatch):
    build_model_options_payload(load_picker_context(), include_unconfigured=True)  # the first plugin scan
    assert providers.get_provider_profile("shared-reads-demo"), "the home needs a provider plugin: its config is stamped"
    context = load_picker_context()
    secrets = _count(monkeypatch, secret_snapshot, "current_profile_secret_snapshot")
    stamps = _count(monkeypatch, providers, "_config_stamp")

    payload = build_model_options_payload(context, include_unconfigured=True)

    assert len(payload["providers"]) > 20, "too few providers to tell a fixed cost from a per-provider one"
    assert any(row["slug"] == "deepseek" and row.get("authenticated") is not False for row in payload["providers"])
    assert len(secrets) == 1
    # A name no plugin provides still forces one check of its own per TTL (``_miss_recheck_due``).
    assert len(stamps) < len(payload["providers"])


def test_reads_are_live_outside_a_listing_and_in_threads_it_starts(home):
    def key():
        return get_env_value_prefer_dotenv("DEEPSEEK_API_KEY")

    with shared_reads():
        assert key() == "first-key-0123456789"
        (home / ".env").write_text("DEEPSEEK_API_KEY=second-key-0123456789\n", encoding="utf-8")
        with shared_reads():
            assert key() == "first-key-0123456789"
        seen = []
        context = contextvars.copy_context()
        worker = threading.Thread(target=lambda: seen.append(context.run(key)))
        worker.start()
        worker.join(30)
        assert seen == ["second-key-0123456789"]
    assert key() == "second-key-0123456789"


def test_a_listing_never_answers_one_profile_from_another(home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / ".env").write_text("DEEPSEEK_API_KEY=other-key-0123456789\n", encoding="utf-8")
    with shared_reads():
        assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "first-key-0123456789"
        token = set_hermes_home_override(str(other))
        try:
            assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "other-key-0123456789"
        finally:
            reset_hermes_home_override(token)


def test_a_pool_loaded_in_a_listing_keeps_the_cooldown_of_a_key_rotated_meanwhile(home):
    def stored():
        return json.loads((home / "auth.json").read_text(encoding="utf-8"))["credential_pool"]["deepseek"][0]

    with shared_reads():
        assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "first-key-0123456789"
        # Another request rotates the key, and the new one is rate limited.
        (home / ".env").write_text("DEEPSEEK_API_KEY=second-key-0123456789\n", encoding="utf-8")
        contextvars.Context().run(load_pool, "deepseek")
        store = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        store["credential_pool"]["deepseek"][0].update(
            last_status="exhausted", last_status_at=time.time(), last_error_code=429,
            last_error_reset_at=time.time() + 3600)
        (home / "auth.json").write_text(json.dumps(store), encoding="utf-8")
        before = stored()

        load_pool("deepseek")

    assert stored() == before


def test_a_context_copied_in_a_listing_reads_live_once_it_ends(home):
    with shared_reads():
        assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "first-key-0123456789"
        context = contextvars.copy_context()
    (home / ".env").write_text("DEEPSEEK_API_KEY=second-key-0123456789\n", encoding="utf-8")
    assert context.run(get_env_value_prefer_dotenv, "DEEPSEEK_API_KEY") == "second-key-0123456789"


def test_a_reference_removed_during_a_listing_does_not_revoke_its_replacement(home, monkeypatch):
    (home / ".env").write_text("DEEPSEEK_API_KEY=op://Vault/Item/field\n", encoding="utf-8")
    with shared_reads():
        get_env_value_prefer_dotenv("OPENAI_API_KEY")  # the listing's read of the file
        (home / ".env").write_text("", encoding="utf-8")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "replacement-key-0123456789")
        assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "replacement-key-0123456789"
    assert get_env_value_prefer_dotenv("DEEPSEEK_API_KEY") == "replacement-key-0123456789"


@pytest.mark.parametrize("first_key, read_key", [
    ("op://Vault/Old/key", lambda: get_env_value_prefer_dotenv("DEEPSEEK_API_KEY")),
    ("first-key-0123456789", lambda: load_pool("deepseek").entries()[0].access_token),
], ids=["op-reference", "pool-row"])
def test_a_key_replaced_during_a_listing_goes_to_its_own_endpoint(home, first_key, read_key):
    env = home / ".env"
    env.write_text(f"DEEPSEEK_API_KEY={first_key}\nDEEPSEEK_BASE_URL=https://old-relay.example/v1\n", encoding="utf-8")
    with shared_reads():
        get_env_value_prefer_dotenv("LM_API_KEY")  # the listing's read of the file
        env.write_text("DEEPSEEK_API_KEY=second-key-0123456789\nDEEPSEEK_BASE_URL=https://new-relay.example/v1\n",
                       encoding="utf-8")
        assert read_key() == "second-key-0123456789"
        assert provider_env_base_url(PROVIDER_REGISTRY["deepseek"]) == "https://new-relay.example/v1"
