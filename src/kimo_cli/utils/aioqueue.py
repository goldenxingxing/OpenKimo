from __future__ import annotations

import asyncio
import contextlib
import sys

if sys.version_info >= (3, 13):
    QueueShutDown = asyncio.QueueShutDown  # type: ignore[assignment]

    class Queue[T](asyncio.Queue[T]):
        """Asyncio Queue with shutdown support."""

else:

    class QueueShutDown(Exception):
        """Raised when operating on a shut down queue."""

    class Queue[T](asyncio.Queue[T]):
        """Asyncio Queue with shutdown support for Python < 3.13."""

        def __init__(self, maxsize: int = 0) -> None:
            super().__init__(maxsize=maxsize)
            self._shutdown = False

        def shutdown(self, immediate: bool = False) -> None:
            if self._shutdown:
                return
            self._shutdown = True
            if immediate:
                # Discarded items will never be task_done()'d, so drop their
                # unfinished-task accounting too (matches Python 3.13).
                while self._queue:
                    self._get()
                    if self._unfinished_tasks > 0:
                        self._unfinished_tasks -= 1
            # Every waiting getter must wake up and observe _shutdown; a getter
            # woken earlier (e.g. by put_nowait) also re-checks it on wakeup.
            while self._getters:
                self._wakeup_next(self._getters)
            if self._unfinished_tasks == 0:
                self._finished.set()

        async def get(self) -> T:
            while self.empty():
                if self._shutdown:
                    raise QueueShutDown
                getter = self._get_loop().create_future()
                self._getters.append(getter)
                try:
                    await getter
                except BaseException:
                    getter.cancel()
                    with contextlib.suppress(ValueError):
                        self._getters.remove(getter)
                    if not self.empty() and not getter.cancelled():
                        self._wakeup_next(self._getters)
                    raise
                if self._shutdown and self.empty():
                    raise QueueShutDown
            return self.get_nowait()

        def get_nowait(self) -> T:
            if self.empty():
                if self._shutdown:
                    raise QueueShutDown
                raise asyncio.QueueEmpty
            return super().get_nowait()

        async def put(self, item: T) -> None:
            if self._shutdown:
                raise QueueShutDown
            await super().put(item)

        def put_nowait(self, item: T) -> None:
            if self._shutdown:
                raise QueueShutDown
            super().put_nowait(item)
