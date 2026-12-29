"""What a deleted chat left expires on the gateway's state.db tick, also with ``sessions.auto_prune`` off."""
import json

import pytest

from gateway.run import _housekeeping_state_db_maintenance
from hermes_constants import get_hermes_home
from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import admission_result_key, terminal_admission_key


@pytest.mark.parametrize('auto_prune', [False, True])
def test_a_deleted_chats_receipt_expires_whatever_auto_prune_says(auto_prune):
    import time
    (get_hermes_home() / 'config.yaml').write_text(
        f'sessions:\n  auto_prune: {str(auto_prune).lower()}\n  auto_archive: false\n', encoding='utf-8')
    old, young = terminal_admission_key('old'), terminal_admission_key('young')
    left_behind = admission_result_key('young')  # an earlier release's delete kept the answer
    with open_persistence(profile_scope()) as store:
        for key, age in ((old, RETRY_HORIZON_S + 60), (young, 60)):
            store.state_meta.set(key, json.dumps({
                'admission_id': key.rsplit('.', 1)[-1], 'principal_id': 'api', 'target_session_id': 's',
                'request_id': key, 'retired_at': time.time() - age}))
        store.state_meta.set(left_behind, json.dumps({'result': {'final_response': 'the answer'}}))
    _housekeeping_state_db_maintenance()
    with open_persistence(profile_scope()) as store:
        assert [store.state_meta.get(key) is not None for key in (old, young, left_behind)] == [False, True, False]
