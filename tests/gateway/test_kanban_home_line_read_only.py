"""FleetReview #987 (t_e038f946): the kanban notifier's home-line lookup is a pure
read, run once per subscription per tick after the event cursor advanced. It must
not open a writable store (schema init + up to 20 s write patience on a lock)."""
import contextlib
from types import SimpleNamespace

import persistence_assembly


def test_resolve_home_line_opens_state_db_read_only(monkeypatch):
    from gateway import kanban_watchers as kw

    seen = []

    @contextlib.contextmanager
    def reader(target, **_kw):
        seen.append("reader")
        yield SimpleNamespace(sessions=SimpleNamespace(get=lambda sid: None))

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", reader)
    monkeypatch.setattr(persistence_assembly, "open_persistence", lambda *a, **k: seen.append("writable"))
    kw._resolve_home_line("sid_x")
    assert seen == ["reader"]
