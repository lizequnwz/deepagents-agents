"""Cancellation for local query work that runs outside the event loop."""

from contextlib import contextmanager
from threading import Event, Thread
import time


@contextmanager
def cancellable_query(connection, cancel: Event, timeout_seconds: float):
    if cancel.is_set():
        raise InterruptedError("Query stopped.")
    finished = Event()
    deadline = time.monotonic() + timeout_seconds

    def watch():
        while not finished.wait(0.05):
            if cancel.is_set() or time.monotonic() >= deadline:
                try:
                    connection.interrupt()
                except Exception:
                    pass

    watcher = Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        finished.set()
        watcher.join()
