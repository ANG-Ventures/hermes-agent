"""Two builders never evict from the delegation-root table at once (Prism 470d5ed05123)."""

import threading

from agent import delegation_context as dc


def test_eviction_and_insert_are_one_step(monkeypatch):
    inside, overlapped = threading.Semaphore(1), []
    second_builder = threading.Event()

    class Full(dict):
        def __iter__(self):
            if not inside.acquire(blocking=False):
                overlapped.append(True)
                second_builder.set()
                return super().__iter__()
            second_builder.wait(0.5)  # give the other builder time to get here
            inside.release()
            return super().__iter__()

    table = Full({f"old-{i}": "r" for i in range(4096)})
    monkeypatch.setattr(dc, "_ROOT_BY_CHILD", table)

    def build(name):
        token = dc._DELEGATION_ROOT.set("root")
        try:
            dc.register_delegation_root(name)
        finally:
            dc._DELEGATION_ROOT.reset(token)

    builders = [threading.Thread(target=build, args=(f"new-{i}",)) for i in range(2)]
    for b in builders:
        b.start()
    for b in builders:
        b.join(10)
    assert not overlapped
    assert len(table) == 4096 and {"new-0", "new-1"} <= table.keys()
