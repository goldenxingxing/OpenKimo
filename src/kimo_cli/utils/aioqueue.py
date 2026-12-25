from __future__ import annotations

import asyncio
import sys

if sys.version_info >= (3, 13):
    QueueShutDown = asyncio.QueueShutDown  # type: ignore[assignment]

    class Queue[T](asyncio.Queue[T]):
        """Asyncio Queue with shutdown support."""

else:

    class QueueShutDown(Exception):
        """Raised when operating on a shut down queue."""

    class _Shutdown:
        """Sentinel for queue shutdown."""

    _SHUTDOWN = _Shutdown()

    class Queue[T](asyncio.Queue[T | _Shutdown]):
        """Asyncio Queue with shutdown support for Python < 3.13."""

        def __init__(self, maxsize: int = 0) -> None:
            super().__init__(maxsize=maxsize)
            self._shutdown = False

        def shutdown(self, immediate: bool = False) -> None:
            if self._shutdown:
                return
            self._shutdown = True
            if immediate:
                self._queue.clear()

            getters = list(getattr(self, "_getters", []))
            count = max(1, len(getters))
            self._enqueue_shutdown(count)

        def _enqueue_shutdown(self, count: int) -> None:
            for _ in range(count):
                try:
                    super().put_nowait(_SHUTDOWN)
                except asyncio.QueueFull:
                    # A full queue means no getters are waiting right now, and
                    # once drained, get()/get_nowait() observe _shutdown. Never
                    # clear real items on a graceful (non-immediate) shutdown.
                    break

        def _requeue_sentinel(self) -> None:
            # Wake one more waiting getter when the queue held more waiting
            # getters than maxsize: the sentinel just popped frees a slot.
            if self._shutdown and getattr(self, "_getters", None):
                self._enqueue_shutdown(1)

        def _drop_unused_sentinels(self) -> None:
            # Once no getters are waiting any more, surplus _SHUTDOWN sentinels
            # (e.g. enqueued after put_nowait already woke their target getter)
            # must not linger and make qsize()/empty() report phantom items.
            if self._shutdown and not getattr(self, "_getters", None):
                while _SHUTDOWN in self._queue:
                    self._queue.remove(_SHUTDOWN)

        async def get(self) -> T:
            if self._shutdown and self.empty():
                raise QueueShutDown
            item = await super().get()
            self._drop_unused_sentinels()
            if isinstance(item, _Shutdown):
                self._requeue_sentinel()
                raise QueueShutDown
            return item

        def get_nowait(self) -> T:
            if self._shutdown and self.empty():
                raise QueueShutDown
            item = super().get_nowait()
            self._drop_unused_sentinels()
            if isinstance(item, _Shutdown):
                self._requeue_sentinel()
                raise QueueShutDown
            return item

        async def put(self, item: T) -> None:
            if self._shutdown:
                raise QueueShutDown
            await super().put(item)

        def put_nowait(self, item: T) -> None:
            if self._shutdown:
                raise QueueShutDown
            super().put_nowait(item)
