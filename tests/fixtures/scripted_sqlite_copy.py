"""A scripted source connection and clock for the SQLite safe copy (``hermes_cli.backup_sqlite``)."""
import time
from types import SimpleNamespace


def fake_copy_clock(monkeypatch, monotonic) -> None:
    """Script the SQLite copy guard's clock. Only backup_sqlite's ``time`` name is swapped: a patched
    ``time.monotonic`` is process-wide, so the async log writer's thread would consume scripted ticks."""
    from hermes_cli import backup_sqlite

    monkeypatch.setattr(backup_sqlite, "time", SimpleNamespace(
        monotonic=monotonic, sleep=time.sleep, time=time.time))


class ScriptedSource:
    """What a scripted source connection answers to the copy's question about the journal mode."""
    journal_mode = "delete"

    def execute(self, _sql):
        return SimpleNamespace(fetchall=lambda: [(self.journal_mode,)])
