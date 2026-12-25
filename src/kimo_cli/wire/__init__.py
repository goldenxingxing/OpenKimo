from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from pathlib import Path

from kosong.message import MergeableMixin

from kimo_cli.session_lease import LeaseLostError
from kimo_cli.utils.aioqueue import Queue, QueueShutDown
from kimo_cli.utils.broadcast import BroadcastQueue
from kimo_cli.utils.logging import logger
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.types import ContentPart, ToolCallPart, WireMessage, is_wire_message

WireMessageQueue = BroadcastQueue[WireMessage]


def _task_is_being_cancelled() -> bool:
    """Whether *this* task has a pending cancellation request (py3.11+)."""
    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return bool(callable(cancelling) and cancelling() > 0)


class Wire:
    """
    A spmc channel for communication between the soul and the UI during a soul run.
    """

    def __init__(self, *, file_backend: WireFile | None = None):
        self._raw_queue = WireMessageQueue()
        self._merged_queue = WireMessageQueue()

        # Recorder-sync bookkeeping: how many merged messages were published
        # vs how many the recorder has finished writing to the file backend.
        # A client about to replay wire.jsonl uses `wait_recorder_synced` to
        # know the file has caught up with everything flushed so far.
        self._merged_published = 0
        self._merged_recorded = 0
        self._record_waiters: list[tuple[int, asyncio.Future[None]]] = []
        # Set when the recorder task exits. A recorder that is gone will
        # never record more messages, so waiters must not be queued.
        self._recorder_exited = False

        self._soul_side = WireSoulSide(
            self._raw_queue, self._merged_queue, on_merged_sent=self._note_merged_published
        )

        if file_backend is not None:
            # Record all complete Wire messages to the file backend. The recorder
            # owns its own subscription queue; it must be unsubscribed when the
            # recorder exits (e.g. LeaseLostError), otherwise every later merged
            # message piles up in an unbounded queue nobody reads.
            recorder_queue = self._merged_queue.subscribe()

            def _on_recorder_exit() -> None:
                self._merged_queue.unsubscribe(recorder_queue)
                self._resolve_record_waiters()

            self._recorder = _WireRecorder(
                file_backend,
                recorder_queue,
                on_recorded=self._note_merged_recorded,
                on_exit=_on_recorder_exit,
            )
        else:
            self._recorder = None

    @property
    def soul_side(self) -> WireSoulSide:
        return self._soul_side

    def ui_side(self, *, merge: bool) -> WireUISide:
        """
        Create a UI side of the `Wire`.

        Args:
            merge: Whether to merge `Wire` messages as much as possible.
        """
        if merge:
            return WireUISide(self._merged_queue.subscribe())
        else:
            return WireUISide(self._raw_queue.subscribe())

    def shutdown(self) -> None:
        self.soul_side.flush()
        logger.debug("Shutting down wire")
        self._raw_queue.shutdown()
        self._merged_queue.shutdown()

    async def join(self) -> None:
        if self._recorder is None:
            return
        try:
            await self._recorder.join()
        except Exception:
            logger.exception("Wire recorder failed to flush:")

    def _note_merged_published(self) -> None:
        self._merged_published += 1

    def _note_merged_recorded(self) -> None:
        self._merged_recorded += 1
        ready = [w for w in self._record_waiters if w[0] <= self._merged_recorded]
        if not ready:
            return
        self._record_waiters = [w for w in self._record_waiters if w[0] > self._merged_recorded]
        for _, fut in ready:
            if not fut.done():
                fut.set_result(None)

    def _resolve_record_waiters(self) -> None:
        """Unblock every `wait_recorder_synced` waiter when the recorder exits.

        The file may be incomplete (shutdown, lost lease), but a waiter left
        hanging would stall the client attach that asked for the sync.
        """
        waiters, self._record_waiters = self._record_waiters, []
        for _, fut in waiters:
            if not fut.done():
                fut.set_result(None)
        self._recorder_exited = True

    async def wait_recorder_synced(self) -> None:
        """Wait until every merged message published so far is on disk.

        Pairs with `WireSoulSide.flush`: flush moves the in-memory merge
        buffer onto the merged queue, this waits until the recorder has
        actually written it (and everything before it) to wire.jsonl, so a
        history replay started afterwards sees the flushed content.
        """
        if self._recorder is None:
            return
        # If the recorder already exited (e.g. session lease lost), it will
        # never record more messages, so a waiter would hang forever. Treat
        # the sync as satisfied so the client attach does not stall.
        if self._recorder_exited:
            return
        target = self._merged_published
        if self._merged_recorded >= target:
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._record_waiters.append((target, fut))
        await fut


class WireSoulSide:
    """
    The soul side of a `Wire`.
    """

    def __init__(
        self,
        raw_queue: WireMessageQueue,
        merged_queue: WireMessageQueue,
        on_merged_sent: Callable[[], None] | None = None,
    ):
        self._raw_queue = raw_queue
        self._merged_queue = merged_queue
        self._on_merged_sent = on_merged_sent
        self._merge_buffer: MergeableMixin | None = None

    def send(self, msg: WireMessage) -> None:
        # Tag every content part with the cwd at the moment it is produced,
        # so the front end can resolve a relative path mention against the
        # directory the agent was actually in. Always copy: mutating the
        # caller's ContentPart in place would leak wire metadata into the
        # conversation history (KimoSoul stamps the agent's tracked cwd first).
        if isinstance(msg, ContentPart) and msg.cwd is None:
            msg = msg.model_copy(update={"cwd": str(Path.cwd())})

        if not isinstance(msg, ContentPart | ToolCallPart):
            logger.debug("Sending wire message: {msg}", msg=msg)

        # send raw message
        try:
            self._raw_queue.publish_nowait(msg)
        except QueueShutDown:
            logger.info("Failed to send raw wire message, queue is shut down: {msg}", msg=msg)

        # merge and send merged message
        match msg:
            case MergeableMixin():
                if self._merge_buffer is None:
                    self._merge_buffer = copy.deepcopy(msg)
                elif self._merge_buffer.merge_in_place(msg):
                    pass
                else:
                    self.flush()
                    self._merge_buffer = copy.deepcopy(msg)
            case _:
                self.flush()
                self._send_merged(msg)

    def flush(self) -> None:
        buffer = self._merge_buffer
        if buffer is None:
            return
        if not is_wire_message(buffer):
            logger.warning("flush called with non-wire-message buffer, dropping")
            self._merge_buffer = None
            return
        self._send_merged(buffer)
        self._merge_buffer = None

    def _send_merged(self, msg: WireMessage) -> None:
        try:
            self._merged_queue.publish_nowait(msg)
            if self._on_merged_sent is not None:
                self._on_merged_sent()
        except QueueShutDown:
            logger.info("Failed to send merged wire message, queue is shut down: {msg}", msg=msg)


class WireUISide:
    """
    The UI side of a `Wire`.
    """

    def __init__(self, queue: Queue[WireMessage]):
        self._queue = queue

    async def receive(self) -> WireMessage:
        msg = await self._queue.get()
        if not isinstance(msg, ContentPart | ToolCallPart):
            logger.debug("Receiving wire message: {msg}", msg=msg)
        return msg


class _WireRecorder:
    def __init__(
        self,
        wire_file: WireFile,
        queue: Queue[WireMessage],
        on_recorded: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self._wire_file = wire_file
        self._on_recorded = on_recorded
        self._on_exit = on_exit
        self._task = asyncio.create_task(self._consume_loop(queue))

    async def join(self) -> None:
        """Wait for the recorder to drain its queue.

        Shielded: cancelling whoever awaits this must not cancel the recorder
        mid-drain, which dropped every message ``Wire.shutdown()`` had just
        queued. A CancelledError is swallowed only when it came from the
        recorder task itself (a genuine recorder shutdown); the caller's own
        cancellation is re-raised so it propagates to ``run_soul``'s caller.
        """
        task = self._task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if _task_is_being_cancelled():
                raise
            if task.cancelled():
                return
            raise

    def _notify_recorded(self) -> None:
        if self._on_recorded is not None:
            self._on_recorded()

    async def _consume_loop(self, queue: Queue[WireMessage]) -> None:
        try:
            while True:
                try:
                    msg = await queue.get()
                except QueueShutDown:
                    break
                try:
                    await self._record(msg)
                except LeaseLostError as e:
                    # Another worker has claimed this session (gateway restarted
                    # while this worker was still alive). Keep this process alive
                    # but stop recording: every further append would fork the
                    # transcript. Fail loudly — a silently dead recorder is the
                    # exact failure mode this guard exists to prevent.
                    logger.error(
                        "Wire recording stopped: session lease lost. {error}",
                        error=e,
                    )
                    self._notify_recorded()
                    break
                except Exception as e:
                    # One bad message must not kill the recorder task: the failure
                    # would otherwise surface only at join(), with the rest of the
                    # transcript silently missing.
                    logger.error("Wire recording failed for a message: {error}", error=e)
                # Count failures too: the waiter a sync is for needs the queue
                # position consumed, and a dropped record must not hang it.
                self._notify_recorded()
        finally:
            if self._on_exit is not None:
                self._on_exit()

    async def _record(self, msg: WireMessage) -> None:
        await self._wire_file.append_message(msg)
