"""``lcm.fts_integrity_check_interval_hours`` sets how often the search index gets its automatic deep check, before the
older env var (t_adaefd15)."""

import pytest

from plugins.context_engine.lcm import config as lcm_config
from plugins.context_engine.lcm import db_bootstrap
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec
from hermes_cli.config import set_config_value

KEY = "lcm.fts_integrity_check_interval_hours"
ENV = "LCM_FTS_INTEGRITY_CHECK_INTERVAL_HOURS"


@pytest.fixture
def interval(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    lcm_config._reset_config_yaml_cache()

    def set_both(key, env):
        if key is not None:
            set_config_value(KEY, key)
        if env is None:
            monkeypatch.delenv(ENV, raising=False)
        else:
            monkeypatch.setenv(ENV, env)

    yield set_both
    lcm_config._reset_config_yaml_cache()


@pytest.mark.parametrize("key,env,hours", [
    (None, None, -1), (None, "24", 24), (None, "nan", -1), (None, "junk", -1),  # only the older env var
    ("-1", None, -1), ("-1", "6", -1), ("6", "-1", 6), ("0", "-1", 0),  # the key goes first
    ("junk", "6", 6), ("nan", None, -1), ("off", None, -1),  # no number: passed over, never "at every start"
])
def test_the_key_goes_before_the_env_var_and_never_is_the_default(interval, key, env, hours):
    interval(key, env)
    assert lcm_config.integrity_check_interval()[0] == hours


def test_config_set_knows_the_key(interval, capsys):
    interval("-1", None)
    assert "not a recognized config key" not in capsys.readouterr().out


@pytest.mark.parametrize("key,env,checked", [("-1", None, False), ("-1", "0", False), (None, "-1", False),
                                             ("0", "-1", True), (None, None, False)])
def test_opening_the_store_checks_the_index_only_when_the_interval_allows(tmp_path, monkeypatch, interval, key, env, checked):
    ran = []
    monkeypatch.setattr(db_bootstrap, "check_external_content_fts_integrity",
                        lambda _conn, spec: ran.append(spec.table_name) or {"status": "pass", "detail": ""})
    interval("-1", None)
    store = MessageStore(tmp_path / "lcm.db")
    store._conn.execute("DELETE FROM metadata WHERE key LIKE 'fts_%_checked_at:%'")  # building the index counted as one
    store._conn.commit()
    store.close()
    (tmp_path / "config.yaml").unlink()
    interval(key, env)
    MessageStore(tmp_path / "lcm.db").close()
    db_bootstrap.join_background_integrity_scans(30)
    assert (build_message_fts_spec().table_name in ran) is checked


@pytest.mark.parametrize("key,env,line", [("-1", "6", f"search_index_daily_check: off ({KEY}=-1)"),
                                          (None, "-1", f"search_index_daily_check: off ({ENV}=-1)"),
                                          (None, None, "search_index_daily_check: off (default=-1)"),
                                          ("24", None, None)])
def test_lcm_status_says_when_the_check_is_off_and_which_setting_did_it(tmp_path, interval, key, env, line):
    interval(key, env)
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")))
    try:
        said = [row for row in handle_lcm_command("status", engine).splitlines() if row.startswith("search_index")]
    finally:
        engine.shutdown()
        db_bootstrap.join_background_integrity_scans(30)
    assert said == ([line] if line else [])
    assert KEY not in LCMConfig.from_env().ignored_config_yaml_lcm_keys
