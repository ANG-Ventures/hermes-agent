"""Session files are POSIX-only for now (operator ruling on Prism 4563f9f0ab46): on Windows the verbs that would make
one refuse before they make anything."""

from __future__ import annotations

import pytest

from persistence.core.errors import SessionFileRefused
from tests.fixtures.storage_seed import seed_session
from tests.persistence_sqlite.conftest import store_for

pytestmark = pytest.mark.platforms("windows")


def test_prepare_and_heat_refuse_on_windows_and_make_nothing(backend, scope_a):
    seed_session(backend.open(scope_a), "one", "telegram")
    admin = backend.open_profile_repair(scope_a, read_only=False)
    for verb in (admin.prepare_session_files, lambda: admin.heat_session("one"), lambda: admin.heat_session("new", source="cli")):
        with pytest.raises(SessionFileRefused, match="session files are not supported on Windows yet") as refused:
            verb()
        assert refused.value.reason == "host"
    assert not (store_for(scope_a).parent / "sessions").exists()
