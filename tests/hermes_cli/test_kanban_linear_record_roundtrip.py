"""Record metadata survives cold recovery but cannot grant execution."""
import json

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, setup
from tests.hermes_cli.test_kanban_linear_w5 import cli
from tools.registry import registry


@pytest.mark.parametrize('checkpoint', [False, True])
def test_record_roundtrip(tmp_path, monkeypatch, checkpoint):
    fake, a, *_ = setup(tmp_path, monkeypatch, opt=checkpoint)
    assert cli('edit', a, '--priority', '37')['exit'] == 0
    assert cli('linear-sync')['exit'] == 0
    card = next(att['metadata']['card'] for issue in fake.issues.values()
                for att in issue['attachments'].values() if att['metadata']['task_id'] == a)
    assert card['priority'] == 37 and card['status'] != 'blocked'
    cold(tmp_path, monkeypatch, copy=checkpoint)
    step = cli('linear-sync', '--rebuild')
    assert step['exit'] == 0, step
    view = json.loads(cli('show', a, '--json')['stdout'])
    worker = registry.dispatch('kanban_show', {'board': 'default', 'task_id': a})
    assert isinstance(worker, str) and view == json.loads(worker)
    assert view['task']['status'] == 'blocked' and view['task']['assignee'] is None
    assert 'priority' not in view['task'] and not kb.kanban_db_path().exists()
    shown = view['recovery']['record']
    assert (shown['status'], shown['priority']) == (card['status'], 37)
    for field, replacement in [('priority', 38), ('status', 'done')]:
        original = card[field]
        card[field] = replacement if checkpoint else None
        assert cli('linear-sync', '--rebuild')['exit'] == 3
        assert json.loads(cli('show', a, '--json')['stdout']) == view
        card[field] = original
    assert not kb.kanban_db_path().exists()
