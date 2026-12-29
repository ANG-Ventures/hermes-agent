"""Single-use confirmation file shared by all providers in one profile."""
from contextlib import contextmanager
import hashlib
import json
import os
import time

from .capture_queue import lock_file


def set_hash(op: str, ids, versions: dict | None = None, *, ordered=False) -> str:
    """Only legacy tokens allow the same rows in a different order."""
    rows = [[str(i), str((versions or {}).get(i, ""))] for i in ids]
    joined = json.dumps([op, *rows] if ordered else [op, *sorted(rows)])
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@contextmanager
def locked(path, *, deadline):
    sidecar = f"{path}.lock"
    with open(sidecar, "a+b") as lock:
        if deadline is not None:
            from . import hindsight_backend as hs
            until = min(deadline, time.monotonic() + hs._DELETE_WAIT_S)

            def stopped():
                return hs.is_interrupted() or time.monotonic() >= until

            lock_file(lock, stopped)
            if stopped():  # the last nonblocking attempt may have succeeded late
                raise TimeoutError("confirmation deadline expired")
        else:
            lock_file(lock)
        yield


def save(path, store: dict, ttl: float) -> None:
    now = time.time()
    pruned = {t: r for t, r in store.items()
              if not r.get("consumed") and (now - r.get("issued_at", 0)) < ttl}
    tmp = str(path) + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(pruned).encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, str(path))
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass
