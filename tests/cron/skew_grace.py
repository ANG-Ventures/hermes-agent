"""Order a fork inside the TERM grace of the cron script runner's bounded skew drain."""

import signal

from tests.waiting import wait_until


def fork_during_the_grace(monkeypatch, grace, forked):
    """The script's TERM handler holds its fork until *grace* exists. The first liveness check after the TERM, which
    opens the grace loop, creates it and waits until the handler has written *forked*: the fork always lands inside
    the grace, after anything done right behind the TERM, on a loaded host too. The re-snapshot and KILL after it
    are the real ones."""
    from cron import scheduler_script as ss

    real_signal, real_alive, sent = ss._signal_script_tree, ss._script_tree_alive, []

    def signal_tree(proc, snapshot, sig):
        real_signal(proc, snapshot, sig)
        sent.append(sig)

    def alive(proc, snapshot):
        if sent == [signal.SIGTERM] and not grace.exists():
            grace.touch()
            wait_until(lambda: forked.exists() and forked.read_text().strip(), timeout=30, what="TERM handler's fork")
        return real_alive(proc, snapshot)

    monkeypatch.setattr(ss, "_signal_script_tree", signal_tree)
    monkeypatch.setattr(ss, "_script_tree_alive", alive)
