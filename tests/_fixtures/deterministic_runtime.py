"""One locale, time zone and hash seed for every test, in this process and its children."""
import time


def pin(monkeypatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    if hasattr(time, "tzset"):
        # Without it this process keeps the host's zone: a child prints UTC and the test local time.
        time.tzset()
