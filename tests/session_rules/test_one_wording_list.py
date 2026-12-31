"""One legacy vocabulary; new model switches need no wording inference."""
from pathlib import Path
from types import SimpleNamespace

from agent import title_generator
from persistence_assembly import open_persistence, profile_scope
from session_rules import origin
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session
from tui_gateway import server


def test_one_wording_list():
    root = Path(__file__).resolve().parents[2]
    for folder in ('session_rules', 'agent', 'hermes_cli', 'persistence', 'gateway', 'tui_gateway'):
        for path in (root / folder).rglob('*.py'):
            if path.is_symlink():
                continue
            text = path.read_text(encoding='utf-8')
            if path.name != 'origin.py':
                for name in ('_SYNTHETIC_USER_PREFIXES', '_SYNTHETIC_USER_ROW_PREFIXES', '_MACHINE_PREFIXES'):
                    assert name + ' =' not in text, path
            if path.name not in ('bridge_envelope.py', 'conversation_compression_scaffolding.py'):
                assert 'has_scaffolding_flag' not in text, path
            assert '"message_origin"' not in text, path
            assert 'facts.mode' not in text or path.name == 'relay_headers.py', path


def test_model_switch_without_recognizable_words(tmp_path, monkeypatch):
    monkeypatch.setattr(server, '_MODEL_SWITCH_MARKER_PREFIX', 'Different wording: ')
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    try:
        seed_session(store, 'pivot', 'desktop')
        session = dict(session_key='pivot', agent=SimpleNamespace(_session_db=store, session_id='pivot'))
        server._append_model_switch_marker(session, model='next', provider='local')
        stored, = transcript_rows(store, 'pivot')
        for row in (stored, session['history'][0]):
            assert row['content'].startswith('Different wording: ')
            assert row.get('origin') == 'context_note'
            assert not origin.is_human(row)
            assert not title_generator._is_real_user_turn(row)
    finally:
        store.close()
