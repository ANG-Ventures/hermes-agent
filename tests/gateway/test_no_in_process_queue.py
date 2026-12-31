"""Chat cutover: the retired switch cannot select an alternate admission path."""
from pathlib import Path

import pytest
import yaml


def test_no_chat_queue_switch():
    gateway = Path(__file__).resolve().parents[2] / 'gateway'
    assert not [str(p.relative_to(gateway)) for p in gateway.rglob('*.py')
                if 'chat_queue_in_process' in p.read_text(encoding='utf-8')]


@pytest.mark.parametrize('seed_model', [False, True])
def test_fresh_profile_writes_registry_mode(tmp_path, monkeypatch, seed_model):
    from hermes_cli import profiles
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(profiles, '_get_default_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(profiles, '_notify_multiplexer', lambda name: None)
    monkeypatch.setattr(profiles, '_maybe_register_gateway_service', lambda name: None)
    home = profiles.create_profile('fresh', no_alias=True, no_skills=True, seed_model=seed_model)
    config = yaml.safe_load((home / 'config.yaml').read_text(encoding='utf-8-sig'))
    assert config['records']['turn_facts'] == DEFAULT_CONFIG['records']['turn_facts']

@pytest.mark.asyncio
@pytest.mark.parametrize('config', [None, '{}', 'records: {turn_facts: "off"}',
                                    'records: {turn_facts: shadow}', 'records: [', 'records: {turn_facts: true}'])
async def test_refuse_before_opening_authority(tmp_path, config):
    from gateway.run_runtime import _build_profile_authority

    if config is not None:
        (tmp_path / 'config.yaml').write_text(config)
    with pytest.raises(RuntimeError, match=r'records\.turn_facts'):
        await _build_profile_authority(object(), 'secondary', tmp_path, register=False)
