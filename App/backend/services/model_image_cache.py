"""Per-process cache of original image bytes used in model requests."""

from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock


def _int_env(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


class ModelImageCache:
    def __init__(self, *, max_bytes: int, max_downloads: int) -> None:
        self._max_bytes = max_bytes
        self._size = 0
        self._entries: OrderedDict[str, bytes] = OrderedDict()
        self._pending: dict[str, Future[bytes]] = {}
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=max_downloads, thread_name_prefix="model-image")

    def prefetch(self, readers: dict[str, Callable[[], bytes]]) -> dict[str, Future[bytes]]:
        downloads: dict[str, Future[bytes]] = {}
        # Resolve all cache hits under one lock so fresh downloads cannot evict
        # a hit for a later image in this same request.
        with self._lock:
            for key, read in readers.items():
                cache_key = self._normalize_key(key)
                data = self._entries.get(cache_key)
                if data is not None:
                    self._entries.move_to_end(cache_key)
                    future: Future[bytes] = Future()
                    future.set_result(data)
                else:
                    future = self._pending.get(cache_key)
                    if future is None:
                        future = Future()
                        self._pending[cache_key] = future
                        self._executor.submit(self._read, cache_key, read, future)
                downloads[key] = future
        return downloads

    def _read(self, key: str, read: Callable[[], bytes], future: Future[bytes]) -> None:
        try:
            data = read()
        except BaseException as error:
            with self._lock:
                if self._pending.get(key) is future:
                    del self._pending[key]
            future.set_exception(error)
        else:
            with self._lock:
                if self._pending.get(key) is future:
                    del self._pending[key]
                    if 0 < len(data) <= self._max_bytes:
                        while self._size + len(data) > self._max_bytes:
                            _, evicted = self._entries.popitem(last=False)
                            self._size -= len(evicted)
                        self._entries[key] = data
                        self._size += len(data)
            future.set_result(data)

    def discard(self, storage_key: str) -> None:
        key = self._normalize_key(storage_key)
        with self._lock:
            data = self._entries.pop(key, None)
            if data is not None:
                self._size -= len(data)
            # A read racing with deletion must not repopulate the cache.
            self._pending.pop(key, None)

    @staticmethod
    def _normalize_key(key: str) -> str:
        return key.strip().replace("\\", "/").lstrip("/")


model_image_cache = ModelImageCache(
    max_bytes=_int_env("MODEL_IMAGE_CACHE_MAX_BYTES", 64 * 1024 * 1024, 0),
    max_downloads=_int_env("MODEL_IMAGE_DOWNLOAD_CONCURRENCY", 4, 1),
)
