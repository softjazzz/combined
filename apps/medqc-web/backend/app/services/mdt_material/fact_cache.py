"""进程内有限缓存。键只保存摘要，不使用落盘或跨病人共享的文件。"""

from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
import json
from threading import Lock
from time import monotonic

from .privacy import IdentityScope, identities


def cache_key(identity: IdentityScope, *parts) -> str:
    raw = json.dumps(
        (identities(identity), identity.case_coordinates, identity.binding_key, parts),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(raw.encode()).hexdigest()


class MemoryCache:
    def __init__(self, capacity: int, ttl: int):
        self._entries = OrderedDict()
        self._lock = Lock()
        self.capacity = capacity
        self.ttl = ttl

    def get(self, key: str):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= monotonic():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return deepcopy(entry[1])

    def put(self, key: str, value):
        with self._lock:
            self._entries[key] = (monotonic() + self.ttl, deepcopy(value))
            self._entries.move_to_end(key)
            while len(self._entries) > self.capacity:
                self._entries.popitem(last=False)

    def clear(self):
        with self._lock:
            self._entries.clear()
