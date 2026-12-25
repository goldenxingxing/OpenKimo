from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import aiofiles
from pydantic import BaseModel, ConfigDict, ValidationError

from kimo_cli.session_lease import SessionLease
from kimo_cli.utils.logging import logger
from kimo_cli.wire.protocol import WIRE_PROTOCOL_LEGACY_VERSION, WIRE_PROTOCOL_VERSION
from kimo_cli.wire.types import WireMessage, WireMessageEnvelope


class WireFileMetadata(BaseModel):
    """Metadata header stored as the first line in wire.jsonl."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["metadata"] = "metadata"
    protocol_version: str


class WireMessageRecord(BaseModel):
    """The persisted record of a `WireMessage`."""

    model_config = ConfigDict(extra="ignore")

    timestamp: float
    message: WireMessageEnvelope

    @classmethod
    def from_wire_message(cls, msg: WireMessage, *, timestamp: float) -> WireMessageRecord:
        return cls(timestamp=timestamp, message=WireMessageEnvelope.from_wire_message(msg))

    def to_wire_message(self) -> WireMessage:
        return self.message.to_wire_message()


def parse_wire_file_metadata(line: str) -> WireFileMetadata | None:
    """Parse a wire file metadata line; return None if the line is not metadata."""
    try:
        return WireFileMetadata.model_validate_json(line)
    except (ValidationError, ValueError):
        return None


def parse_wire_file_line(line: str) -> WireFileMetadata | WireMessageRecord:
    """Parse a wire file line into metadata or a message record."""
    metadata = parse_wire_file_metadata(line)
    if metadata is not None:
        return metadata
    return WireMessageRecord.model_validate_json(line)


@dataclass(slots=True)
class WireFile:
    path: Path
    protocol_version: str | None = None
    #: Optional epoch lease (see kimo_cli.session_lease). When set, every
    #: append re-checks the lease; a lost lease aborts the write instead of
    #: letting a stale worker fork the transcript.
    lease: SessionLease | None = None

    def __post_init__(self) -> None:
        explicit = self.protocol_version
        if self.path.exists():
            version = _load_protocol_version(self.path)
            if version is not None:
                self.protocol_version = version
            elif _file_is_blank(self.path):
                # An empty (0-byte or whitespace-only) file was never written
                # in the legacy format; header records appended to it use the
                # current version.
                self.protocol_version = explicit or WIRE_PROTOCOL_VERSION
            else:
                self.protocol_version = explicit or WIRE_PROTOCOL_LEGACY_VERSION
        else:
            # A caller-supplied version for a new file is kept, not discarded.
            self.protocol_version = explicit or WIRE_PROTOCOL_VERSION

    def __str__(self) -> str:
        return str(self.path)

    @property
    def version(self) -> str:
        return self.protocol_version or WIRE_PROTOCOL_VERSION

    def is_empty(self) -> bool:
        if not self.path.exists():
            return True
        try:
            with self.path.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    if parse_wire_file_metadata(line) is not None:
                        continue
                    return False
        except OSError:
            logger.exception("Failed to read wire file {file}:", file=self.path)
            return False
        return True

    async def iter_records(self) -> AsyncIterator[WireMessageRecord]:
        # Read/decode failures (OSError, UnicodeDecodeError) propagate: callers
        # replay history and must be able to tell a truncated read from EOF
        # instead of announcing a partial transcript as complete. Only
        # unparseable individual lines are skipped.
        if not self.path.exists():
            return
        async with aiofiles.open(self.path, encoding="utf-8") as f:
            async for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = parse_wire_file_line(line)
                except (ValidationError, ValueError):
                    logger.exception("Failed to parse line in wire file {file}:", file=self.path)
                    continue
                if isinstance(parsed, WireFileMetadata):
                    continue
                yield parsed

    async def append_message(self, msg: WireMessage, *, timestamp: float | None = None) -> None:
        record = WireMessageRecord.from_wire_message(
            msg,
            timestamp=time.time() if timestamp is None else timestamp,
        )
        await self.append_record(record)

    async def append_record(self, record: WireMessageRecord) -> None:
        data = _dump_line(record)

        def _write_sync() -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if sys.platform.startswith("win"):
                # Windows has no fcntl; fall back to the old racy path.
                size = self.path.stat().st_size if self.path.exists() else 0
                with self.path.open(mode="a", encoding="utf-8") as f:
                    if size == 0:
                        metadata = WireFileMetadata(protocol_version=self.version)
                        f.write(_dump_line(metadata))
                    elif not _ends_with_newline(self.path):
                        # A crash-truncated last line must not swallow the next
                        # record by being concatenated with it.
                        f.write("\n")
                    f.write(data)
            else:
                # Run synchronous file locking + I/O in a thread to avoid
                # blocking the event loop (fcntl.flock + os.read/write are
                # synchronous syscalls).
                self._append_record_locked(data)

        # Atomically check-if-exists + write-header + write-record under
        # fcntl.flock. Without this, two concurrent append_record calls both
        # see the file as non-existent (TOCTOU) and both write a header,
        # producing duplicate-header JSONL that breaks downstream parsers.
        # The lock is held across the check and both writes.
        #
        # run_verified takes a sync callable and holds _claim_lock across both
        # verify() and the write, so a lease takeover cannot slip between
        # verification and the flock-protected append. Lock order matches
        # Context._run_write: lease claim lock -> target file lock.
        if self.lease is not None:
            await asyncio.to_thread(self.lease.run_verified, _write_sync)
        else:
            await asyncio.to_thread(_write_sync)

    def _append_record_locked(self, data: str) -> None:
        """Synchronous locked append, run via asyncio.to_thread.

        Only reached on non-Windows (see ``append_record``); ``fcntl`` is
        Unix-only, so it is imported here rather than at module level.
        """
        import fcntl

        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.lseek(fd, 0, os.SEEK_END)
            if size == 0:
                # Only a genuinely empty file gets a header: it is the only
                # one we know is in the current format. A header appended at
                # EOF of a non-empty file was never seen by version detection.
                metadata = WireFileMetadata(protocol_version=self.version)
                os.write(fd, _dump_line(metadata).encode("utf-8"))
            else:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    # Keep the new record on its own line when the previous
                    # write was truncated without a trailing newline.
                    os.lseek(fd, 0, os.SEEK_END)
                    os.write(fd, b"\n")
                os.lseek(fd, 0, os.SEEK_END)
            os.write(fd, data.encode("utf-8"))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _dump_line(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"), ensure_ascii=False) + "\n"


def _file_is_blank(path: Path) -> bool:
    """True when the file has no non-whitespace line (0 bytes included)."""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return not any(line.strip() for line in f)
    except OSError:
        return True


def _ends_with_newline(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b"\n"
    except OSError:
        return False


def _load_protocol_version(path: Path) -> str | None:
    try:
        # errors="replace": a corrupt byte later in the file must not stop the
        # metadata header on the first line from being read.
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                metadata = parse_wire_file_metadata(line)
                if metadata is None:
                    return None
                return metadata.protocol_version
    except OSError:
        logger.exception("Failed to read wire file {file}:", file=path)
    return None
