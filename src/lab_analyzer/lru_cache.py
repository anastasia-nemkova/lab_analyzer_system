"""Ограниченный LRU-кеш результатов"""

from collections import OrderedDict
from collections.abc import Hashable


class LRUCache[T]:
    def __init__(self, max_size: int = 10_000) -> None:
        if isinstance(max_size, bool) or max_size < 1:
            raise ValueError("max_size должен быть положительным")
        self._max_size = max_size
        self._items: OrderedDict[Hashable, T] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> T | None:
        value = self._items.get(key)
        if value is None:
            self.misses += 1
            return None
        self.hits += 1
        self._items.move_to_end(key)
        return value

    def put(self, key: Hashable, value: T) -> None:
        if key in self._items:
            self._items[key] = value
            self._items.move_to_end(key)
            return
        self._items[key] = value
        self._items.move_to_end(key)
        if len(self._items) > self._max_size:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)