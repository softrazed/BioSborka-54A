"""Small process-local caches for public read responses."""
from collections import OrderedDict
from concurrent.futures import Future
from threading import Lock
from time import monotonic


class ReadCache:
    def __init__(self, *, capacity: int, ttl: float):
        self.capacity = capacity
        self.ttl = ttl
        self.entries = OrderedDict()
        self.pending = {}
        self.lock = Lock()

    def get(self, key, load):
        with self.lock:
            entry = self.entries.get(key)
            if entry is not None:
                expires, value = entry
                if expires > monotonic():
                    self.entries.move_to_end(key)
                    return value
                del self.entries[key]
            pending = self.pending.get(key)
            if pending is None:
                pending = self.pending[key] = Future()
                owner = True
            else:
                owner = False

        if not owner:
            return pending.result()

        try:
            value = load()
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        else:
            with self.lock:
                self.entries[key] = (monotonic() + self.ttl, value)
                while len(self.entries) > self.capacity:
                    self.entries.popitem(last=False)
            pending.set_result(value)
            return value
        finally:
            with self.lock:
                del self.pending[key]

    def clear(self):
        with self.lock:
            self.entries.clear()
