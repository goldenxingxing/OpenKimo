from __future__ import annotations

import codecs
import contextlib
import locale
import os
import sys
import threading
from collections.abc import Iterator
from typing import IO

from kimo_cli import logger


class StderrRedirector:
    #: Partial line kept in memory before it is flushed as a chunk. Stderr without
    #: newlines (progress bars, a long dump) must not grow the buffer without bound.
    _MAX_BUFFER_CHARS = 64 * 1024

    def __init__(self, level: str = "ERROR") -> None:
        self._level = level
        self._encoding: str | None = None
        self._installed = False
        self._lock = threading.Lock()
        self._original_fd: int | None = None
        self._read_fd: int | None = None
        self._thread: threading.Thread | None = None

    def install(self) -> None:
        with self._lock:
            if self._installed:
                return
            with contextlib.suppress(Exception):
                sys.stderr.flush()
            if self._original_fd is None:
                try:
                    self._original_fd = os.dup(2)
                except OSError:
                    # Without a copy of fd 2 there is nothing to restore, so a
                    # redirect here would strand stderr on a readerless pipe.
                    logger.warning("stderr redirect skipped: cannot duplicate fd 2")
                    return
            if self._encoding is None:
                self._encoding = (
                    sys.stderr.encoding or locale.getpreferredencoding(False) or "utf-8"
                )
            read_fd, write_fd = os.pipe()
            replaced = False
            try:
                os.dup2(write_fd, 2)
                replaced = True
                os.close(write_fd)
                write_fd = -1
                self._read_fd = read_fd
                self._thread = threading.Thread(
                    target=self._drain, name="kimo-stderr-redirect", daemon=True
                )
                self._thread.start()
            except BaseException:
                # Roll back so stderr never stays attached to a pipe with no reader.
                if replaced and self._original_fd is not None:
                    with contextlib.suppress(OSError):
                        os.dup2(self._original_fd, 2)
                with contextlib.suppress(OSError):
                    os.close(read_fd)
                if write_fd != -1:
                    with contextlib.suppress(OSError):
                        os.close(write_fd)
                self._read_fd = None
                self._thread = None
                raise
            self._installed = True

    def uninstall(self) -> None:
        with self._lock:
            if not self._installed:
                return
            if self._original_fd is not None:
                os.dup2(self._original_fd, 2)
            self._installed = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _drain(self) -> None:
        buffer = ""
        read_fd = self._read_fd
        if read_fd is None:
            return
        encoding = self._encoding or "utf-8"
        decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        failed = False
        try:
            while True:
                chunk = os.read(read_fd, 4096)
                if not chunk:
                    break
                buffer += decoder.decode(chunk)
                buffer = self._flush_ready(buffer)
        except Exception:
            failed = True
            logger.exception("Failed to read redirected stderr")
        finally:
            try:
                buffer += decoder.decode(b"", final=True)
                with contextlib.suppress(Exception):
                    self._flush_final(buffer)
            finally:
                with contextlib.suppress(OSError):
                    os.close(read_fd)
                if failed:
                    # Never leave fd 2 writing to a pipe whose reader is gone.
                    self._restore_after_failure()

    @staticmethod
    def _split_ready(buffer: str) -> tuple[list[str], str]:
        """Split off the lines whose boundary (LF or CR) has already arrived."""
        cut = max(buffer.rfind("\n"), buffer.rfind("\r"))
        if cut < 0:
            return [], buffer
        ready = buffer[: cut + 1].replace("\r\n", "\n").replace("\r", "\n")
        return ready.split("\n")[:-1], buffer[cut + 1 :]

    def _flush_ready(self, buffer: str) -> str:
        lines, remainder = self._split_ready(buffer)
        for line in lines:
            self._log_line(line)
        if len(remainder) >= self._MAX_BUFFER_CHARS:
            self._log_line(remainder)
            return ""
        return remainder

    def _flush_final(self, buffer: str) -> None:
        if not buffer:
            return
        for line in buffer.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            self._log_line(line)

    def _restore_after_failure(self) -> None:
        with self._lock:
            if not self._installed:
                return
            if self._original_fd is not None:
                with contextlib.suppress(OSError):
                    os.dup2(self._original_fd, 2)
            self._installed = False

    def _log_line(self, line: str) -> None:
        text = line.rstrip("\r")
        if not text:
            return
        logger.opt(depth=2).log(self._level, text)

    def open_original_stderr_handle(self) -> IO[bytes] | None:
        if self._original_fd is None:
            return None
        dup_fd = os.dup(self._original_fd)
        os.set_inheritable(dup_fd, True)
        return os.fdopen(dup_fd, "wb", closefd=True)


_stderr_redirector: StderrRedirector | None = None


def redirect_stderr_to_logger(level: str = "ERROR") -> None:
    global _stderr_redirector
    if _stderr_redirector is None:
        _stderr_redirector = StderrRedirector(level=level)
    _stderr_redirector.install()


def restore_stderr() -> None:
    if _stderr_redirector is not None:
        _stderr_redirector.uninstall()


@contextlib.contextmanager
def open_original_stderr() -> Iterator[IO[bytes] | None]:
    redirector = _stderr_redirector
    if redirector is None:
        yield None
        return
    stream = redirector.open_original_stderr_handle()
    try:
        yield stream
    finally:
        if stream is not None:
            stream.close()
