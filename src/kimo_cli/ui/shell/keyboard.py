from __future__ import annotations

import asyncio
import os
import select
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable
from enum import Enum, auto

from kimo_cli.utils.aioqueue import Queue, QueueShutDown

# How long start() waits for the listener thread to finish terminal set-up.
_STARTUP_TIMEOUT = 5.0
# How long a blocking poll waits before re-checking cancel/pause flags.
_POLL_TIMEOUT = 0.02
# How long to wait for the rest of an escape sequence after ESC.
_ESC_SEQUENCE_TIMEOUT = 0.05


class KeyboardListenerError(RuntimeError):
    """The keyboard listener could not start, or died while running."""


class KeyEvent(Enum):
    UP = auto()
    DOWN = auto()
    LEFT = auto()
    RIGHT = auto()
    ENTER = auto()
    ESCAPE = auto()
    TAB = auto()
    SPACE = auto()
    CTRL_E = auto()
    NUM_1 = auto()
    NUM_2 = auto()
    NUM_3 = auto()
    NUM_4 = auto()
    NUM_5 = auto()
    NUM_6 = auto()


class _ListenerState:
    """Start-up handshake between `start()` and the listener thread."""

    def __init__(self) -> None:
        self.ready = threading.Event()
        self.error: BaseException | None = None


class KeyboardListener:
    def __init__(self) -> None:
        self._queue = Queue[KeyEvent]()
        # The cancel token belongs to one run: `stop()` sets it and never clears
        # it; `start()` installs a fresh one so late thread checks of a stopped
        # run cannot observe the next run's flag.
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._paused_event = threading.Event()
        self._listener: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Helper threads (`pause`/`resume`) still waiting for the reader, so
        # `stop()` can join them before returning.
        self._helpers: set[threading.Thread] = set()
        # Fatal error that stopped the listener thread, if any.
        self._error: BaseException | None = None
        self._state: _ListenerState | None = None

    async def start(self) -> None:
        if self._listener is not None and self._listener.is_alive():
            return
        self._loop = asyncio.get_running_loop()
        self._cancel_event = threading.Event()
        self._pause_event.clear()
        self._paused_event.clear()
        self._error = None
        state = _ListenerState()
        self._state = state
        cancel = self._cancel_event

        def emit(event: KeyEvent) -> None:
            if self._loop is None:
                return
            self._loop.call_soon_threadsafe(self._queue.put_nowait, event)

        def on_fatal(exc: BaseException) -> None:
            # Keep the error for `get()`, and unblock any pending reader so it
            # raises instead of waiting forever on a dead listener.
            self._error = exc
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._queue.shutdown)

        self._listener = threading.Thread(
            target=_listen_for_keyboard_thread,
            args=(
                cancel,
                self._pause_event,
                self._paused_event,
                emit,
                state,
                on_fatal,
            ),
            name="kimo-cli-keyboard-listener",
            daemon=True,
        )
        self._listener.start()
        # Do not return until the terminal is actually in raw mode: otherwise a
        # start-up failure would only surface as reads that never deliver.
        await asyncio.to_thread(state.ready.wait, _STARTUP_TIMEOUT)
        if state.error is not None:
            self._listener = None
            raise KeyboardListenerError(str(state.error)) from state.error
        if not state.ready.is_set():
            raise KeyboardListenerError("keyboard listener did not start in time")

    async def stop(self) -> None:
        cancel = self._cancel_event
        cancel.set()
        self._pause_event.clear()
        listener = self._listener
        if listener and listener.is_alive():
            await asyncio.to_thread(listener.join)
        self._listener = None
        # The reader may not notice the cancel flag until it wakes from its
        # poll; joining the helpers keeps them from outliving this call.
        for helper in list(self._helpers):
            await asyncio.to_thread(helper.join)
        self._helpers.clear()
        self._paused_event.clear()
        self._state = None

    def _pause_sync(self) -> None:
        cancel = self._cancel_event
        self._pause_event.set()
        while not self._paused_event.wait(timeout=0.01):
            if cancel.is_set():
                return

    async def pause(self) -> None:
        helper = threading.Thread(
            target=self._pause_sync, name="kimo-cli-keyboard-pause", daemon=True
        )
        self._helpers.add(helper)
        try:
            helper.start()
            await asyncio.to_thread(helper.join)
        finally:
            self._helpers.discard(helper)

    def _resume_sync(self) -> None:
        cancel = self._cancel_event
        self._pause_event.clear()
        while self._paused_event.is_set() and not cancel.is_set():
            time.sleep(0.01)

    async def resume(self) -> None:
        helper = threading.Thread(
            target=self._resume_sync, name="kimo-cli-keyboard-resume", daemon=True
        )
        self._helpers.add(helper)
        try:
            helper.start()
            await asyncio.to_thread(helper.join)
        finally:
            self._helpers.discard(helper)

    async def get(self) -> KeyEvent:
        try:
            return await self._queue.get()
        except QueueShutDown:
            raise KeyboardListenerError(
                f"keyboard listener stopped: {self._error}"
            ) from self._error


async def listen_for_keyboard() -> AsyncGenerator[KeyEvent]:
    listener = KeyboardListener()
    await listener.start()

    try:
        while True:
            yield await listener.get()
    finally:
        await listener.stop()


def _listen_for_keyboard_thread(
    cancel: threading.Event,
    pause: threading.Event,
    paused: threading.Event,
    emit: Callable[[KeyEvent], None],
    state: _ListenerState,
    on_fatal: Callable[[BaseException], None],
) -> None:
    try:
        if sys.platform == "win32":
            _listen_for_keyboard_windows(cancel, pause, paused, emit, state)
        else:
            _listen_for_keyboard_unix(cancel, pause, paused, emit, state)
    except BaseException as exc:
        # Startup failures used to die silently in a daemon thread; report them
        # to start() (if it is still waiting) and to get().
        state.error = exc
        state.ready.set()
        on_fatal(exc)


def _read_byte(fd: int, timeout: float) -> bytes | None:
    """Read exactly one byte from *fd*, unbuffered.

    Returns ``None`` when nothing arrived within *timeout*, and ``b""`` when the
    terminal reached EOF / hung up. Reads go straight to the fd: a buffered
    reader would swallow bytes that arrive in the same chunk as the current
    one, losing fast input and the rest of escape sequences.
    """
    try:
        readable, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        return b""
    if not readable:
        return None
    try:
        return os.read(fd, 1)
    except OSError:
        # EIO on a hung-up tty: the terminal is gone.
        return b""


def _parse_escape_sequence(fd: int, cancel: threading.Event) -> KeyEvent | None:
    """Consume the rest of an escape sequence and map it to a KeyEvent."""
    first = _read_byte(fd, _ESC_SEQUENCE_TIMEOUT)
    if not first:
        # Nothing followed (a bare ESC) or the terminal is gone.
        return KeyEvent.ESCAPE
    if first == b"[":
        sequence = b"\x1b["
        while len(sequence) < 16 and not cancel.is_set():
            part = _read_byte(fd, _ESC_SEQUENCE_TIMEOUT)
            if not part:
                break
            sequence += part
            if 0x40 <= part[0] <= 0x7E:  # final byte of a CSI sequence
                break
        # Unknown CSI sequences (e.g. Ctrl+Up, function keys) are swallowed
        # whole and produce nothing, rather than leaking a digit key press.
        return _ARROW_KEY_MAP.get(sequence)
    if first == b"O":
        part = _read_byte(fd, _ESC_SEQUENCE_TIMEOUT)
        if not part:
            return None
        return _ARROW_KEY_MAP.get(b"\x1bO" + part)
    # ESC followed by another key (Alt+key): report ESC and drop the pair.
    return KeyEvent.ESCAPE


def _listen_for_keyboard_unix(
    cancel: threading.Event,
    pause: threading.Event,
    paused: threading.Event,
    emit: Callable[[KeyEvent], None],
    state: _ListenerState,
) -> None:
    if sys.platform == "win32":
        raise RuntimeError("Unix keyboard listener requires a non-Windows platform")

    import termios

    fd = sys.stdin.fileno()
    oldterm = termios.tcgetattr(fd)
    rawattr = termios.tcgetattr(fd)
    rawattr[3] = rawattr[3] & ~termios.ICANON & ~termios.ECHO
    rawattr[6][termios.VMIN] = 0
    rawattr[6][termios.VTIME] = 0
    raw_enabled = False

    def enable_raw() -> None:
        nonlocal raw_enabled
        if raw_enabled:
            return
        termios.tcsetattr(fd, termios.TCSANOW, rawattr)
        raw_enabled = True

    def disable_raw() -> None:
        nonlocal raw_enabled
        if not raw_enabled:
            return
        termios.tcsetattr(fd, termios.TCSANOW, oldterm)
        raw_enabled = False

    enable_raw()
    # The terminal is ours now: tell start() it may return.
    state.ready.set()

    try:
        while not cancel.is_set():
            if pause.is_set():
                disable_raw()
                paused.set()
                time.sleep(0.01)
                continue
            if paused.is_set():
                paused.clear()
                enable_raw()

            byte = _read_byte(fd, _POLL_TIMEOUT)
            if byte is None:
                continue
            if byte == b"":
                # EOF / hangup. Retrying would spin forever on a dead fd.
                break
            if byte == b"\x1b":
                event = _parse_escape_sequence(fd, cancel)
                if event is not None:
                    emit(event)
                continue
            event = _SINGLE_KEY_MAP.get(byte)
            if event is not None:
                emit(event)
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, oldterm)


def _listen_for_keyboard_windows(
    cancel: threading.Event,
    pause: threading.Event,
    paused: threading.Event,
    emit: Callable[[KeyEvent], None],
    state: _ListenerState,
) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows keyboard listener requires a Windows platform")

    import msvcrt

    state.ready.set()

    while not cancel.is_set():
        if pause.is_set():
            paused.set()
            time.sleep(0.01)
            continue
        if paused.is_set():
            paused.clear()

        if msvcrt.kbhit():
            c = msvcrt.getch()

            # Handle special keys (arrow keys, etc.)
            if c in (b"\x00", b"\xe0"):
                # Extended key, read the next byte
                extended = msvcrt.getch()
                event = _WINDOWS_KEY_MAP.get(extended)
                if event is not None:
                    emit(event)
            elif c == b"\x1b":
                sequence = c
                for _ in range(2):
                    if cancel.is_set():
                        break
                    fragment = msvcrt.getch() if msvcrt.kbhit() else b""
                    if not fragment:
                        break
                    sequence += fragment
                    if sequence in _ARROW_KEY_MAP:
                        break

                event = _ARROW_KEY_MAP.get(sequence)
                if event is not None:
                    emit(event)
                elif sequence == b"\x1b":
                    emit(KeyEvent.ESCAPE)
            elif c in (b"\r", b"\n"):
                emit(KeyEvent.ENTER)
            elif c == b" ":
                emit(KeyEvent.SPACE)
            elif c == b"\t":
                emit(KeyEvent.TAB)
            elif c == b"\x05":  # Ctrl+E
                emit(KeyEvent.CTRL_E)
            elif c == b"1":
                emit(KeyEvent.NUM_1)
            elif c == b"2":
                emit(KeyEvent.NUM_2)
            elif c == b"3":
                emit(KeyEvent.NUM_3)
            elif c == b"4":
                emit(KeyEvent.NUM_4)
            elif c == b"5":
                emit(KeyEvent.NUM_5)
            elif c == b"6":
                emit(KeyEvent.NUM_6)
        else:
            if cancel.is_set():
                break
            time.sleep(0.01)


_ARROW_KEY_MAP: dict[bytes, KeyEvent] = {
    b"\x1b[A": KeyEvent.UP,
    b"\x1b[B": KeyEvent.DOWN,
    b"\x1b[C": KeyEvent.RIGHT,
    b"\x1b[D": KeyEvent.LEFT,
    b"\x1bOA": KeyEvent.UP,  # application-mode arrows (SS3)
    b"\x1bOB": KeyEvent.DOWN,
    b"\x1bOC": KeyEvent.RIGHT,
    b"\x1bOD": KeyEvent.LEFT,
}

_SINGLE_KEY_MAP: dict[bytes, KeyEvent] = {
    b"\r": KeyEvent.ENTER,
    b"\n": KeyEvent.ENTER,
    b" ": KeyEvent.SPACE,
    b"\t": KeyEvent.TAB,
    b"\x05": KeyEvent.CTRL_E,  # Ctrl+E
    b"1": KeyEvent.NUM_1,
    b"2": KeyEvent.NUM_2,
    b"3": KeyEvent.NUM_3,
    b"4": KeyEvent.NUM_4,
    b"5": KeyEvent.NUM_5,
    b"6": KeyEvent.NUM_6,
}

_WINDOWS_KEY_MAP: dict[bytes, KeyEvent] = {
    b"H": KeyEvent.UP,  # Up arrow
    b"P": KeyEvent.DOWN,  # Down arrow
    b"M": KeyEvent.RIGHT,  # Right arrow
    b"K": KeyEvent.LEFT,  # Left arrow
}


if __name__ == "__main__":

    async def dev_main():
        async for event in listen_for_keyboard():
            print(event)

    asyncio.run(dev_main())
