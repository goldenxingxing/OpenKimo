from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import aiofiles
import aiofiles.os
from kosong.message import Message
from pydantic import ValidationError

from kimo_cli.session_lease import LeaseLostError, SessionLease, _claim_lock
from kimo_cli.soul.compaction import estimate_text_tokens
from kimo_cli.soul.message import system
from kimo_cli.utils.logging import logger
from kimo_cli.utils.path import next_available_rotation


async def _await_durable_write(write: Awaitable[None]) -> bool:
    """Await a disk write without abandoning it if the caller is cancelled.

    A bare ``await asyncio.to_thread(...)`` detaches the worker thread when the
    awaiting task is cancelled: the thread can still commit bytes after the
    caller has moved on, leaving memory and file disagreeing. This drains the
    write to completion (whether the caller was cancelled or not) and returns
    ``True`` when the caller had been cancelled, so it can apply the matching
    in-memory mutation and then re-raise ``CancelledError``. Whatever the write
    raised is propagated unchanged.
    """
    inner = asyncio.ensure_future(write)
    cancelled = False
    while True:
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            cancelled = True
            if not inner.done():
                continue
        break
    return cancelled


class Context:
    def __init__(self, file_backend: Path, lease: SessionLease | None = None):
        self._file_backend = file_backend
        self._lease = lease
        self._history: list[Message] = []
        self._token_count: int = 0
        self._pending_token_estimate: int = 0
        self._next_checkpoint_id: int = 0
        """The ID of the next checkpoint, starting from 0, incremented after each checkpoint."""
        self._system_prompt: str | None = None

    async def restore(self) -> bool:
        logger.debug("Restoring context from file: {file_backend}", file_backend=self._file_backend)
        if self._history:
            logger.error("The context storage is already modified")
            raise RuntimeError("The context storage is already modified")
        if not self._file_backend.exists():
            logger.debug("No context file found, skipping restoration")
            return False
        if self._file_backend.stat().st_size == 0:
            logger.debug("Empty context file, skipping restoration")
            return False

        messages_after_last_usage: list[Message] = []
        async with aiofiles.open(self._file_backend, encoding="utf-8", errors="replace") as f:
            line_no = 0
            async for line in f:
                line_no += 1
                if not line.strip():
                    continue
                line_json = self._parse_context_line(
                    line,
                    file_backend=self._file_backend,
                    line_no=line_no,
                )
                if line_json is None:
                    continue
                self._apply_context_record(
                    line_json,
                    history=self._history,
                    messages_after_last_usage=messages_after_last_usage,
                    file_backend=self._file_backend,
                    line_no=line_no,
                )

        self._pending_token_estimate = estimate_text_tokens(messages_after_last_usage)
        return True

    @property
    def history(self) -> Sequence[Message]:
        return self._history

    @property
    def token_count(self) -> int:
        return self._token_count

    @property
    def token_count_with_pending(self) -> int:
        return self._token_count + self._pending_token_estimate

    @property
    def n_checkpoints(self) -> int:
        return self._next_checkpoint_id

    @property
    def system_prompt(self) -> str | None:
        return self._system_prompt

    @property
    def file_backend(self) -> Path:
        return self._file_backend

    def _run_write(self, write: Callable[[], None]) -> None:
        """Keep lease verification and the canonical-file write atomic."""
        if self._lease is None:
            write()
        else:
            self._lease.run_verified(write)

    async def write_system_prompt(self, prompt: str) -> None:
        """Write the system prompt as the first record of the context file.

        If the file is empty, writes it directly. If the file already has content
        (e.g. a legacy session without system prompt), prepends it atomically via a
        temporary file to avoid corruption on crash and avoid loading the entire file
        into memory.
        """
        prompt_line = json.dumps({"role": "_system_prompt", "content": prompt}) + "\n"

        def _write_system_prompt_sync() -> None:
            if not self._file_backend.exists() or self._file_backend.stat().st_size == 0:
                self._file_backend.write_text(prompt_line, encoding="utf-8")
                return

            # Unique temp name: a fixed ``context.tmp`` collides if anything else
            # in the same session directory happens to use it (see the other
            # writers below, which already use unique names).
            tmp_path = self._file_backend.with_name(f".{self._file_backend.name}.{uuid4().hex}.tmp")
            try:
                with (
                    tmp_path.open("x", encoding="utf-8") as tmp_f,
                    self._file_backend.open(encoding="utf-8") as src_f,
                ):
                    tmp_f.write(prompt_line)
                    # Skip any previous system-prompt record: replay is
                    # last-writer-wins in file order, so a stale record further
                    # down the file would silently override the one just
                    # written (matching memory) on restore()/revert_to().
                    for line in src_f:
                        try:
                            record = json.loads(line, strict=False)
                        except json.JSONDecodeError:
                            record = None
                        if (
                            isinstance(record, dict)
                            and cast(dict[str, Any], record).get("role") == "_system_prompt"
                        ):
                            continue
                        tmp_f.write(line)
                    tmp_f.flush()
                    os.fsync(tmp_f.fileno())
                tmp_path.replace(self._file_backend)
            finally:
                tmp_path.unlink(missing_ok=True)

        await asyncio.to_thread(self._run_write, _write_system_prompt_sync)

        self._system_prompt = prompt

    async def replace_system_prompt(self, prompt: str) -> None:
        """Atomically replace all persisted system-prompt records with one current record."""
        prompt_line = json.dumps({"role": "_system_prompt", "content": prompt}) + "\n"

        def _replace_system_prompt_sync() -> None:
            temporary = self._file_backend.with_name(
                f".{self._file_backend.name}.{uuid4().hex}.tmp"
            )
            try:
                with temporary.open("x", encoding="utf-8") as output:
                    output.write(prompt_line)
                    if self._file_backend.exists():
                        with self._file_backend.open(encoding="utf-8") as source:
                            for line in source:
                                try:
                                    record = json.loads(line, strict=False)
                                except json.JSONDecodeError:
                                    record = None
                                if (
                                    isinstance(record, dict)
                                    and cast(dict[str, Any], record).get("role") == "_system_prompt"
                                ):
                                    continue
                                output.write(line)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self._file_backend)
            finally:
                temporary.unlink(missing_ok=True)

        await asyncio.to_thread(self._run_write, _replace_system_prompt_sync)
        self._system_prompt = prompt

    async def checkpoint(self, add_user_message: bool) -> int:
        checkpoint_id = self._next_checkpoint_id
        logger.debug("Checkpointing, ID: {id}", id=checkpoint_id)
        messages = (
            [Message(role="user", content=[system(f"CHECKPOINT {checkpoint_id}")])]
            if add_user_message
            else []
        )
        lines = [json.dumps({"role": "_checkpoint", "id": checkpoint_id}) + "\n"]
        lines.extend(message.model_dump_json(exclude_none=True) + "\n" for message in messages)

        def _append_checkpoint_sync() -> None:
            with self._file_backend.open("a+", encoding="utf-8") as file:
                file.seek(0, os.SEEK_END)
                original_size = file.tell()
                try:
                    file.write("".join(lines))
                    file.flush()
                    os.fsync(file.fileno())
                except BaseException:
                    file.seek(original_size)
                    file.truncate()
                    file.flush()
                    os.fsync(file.fileno())
                    raise

        cancelled = await _await_durable_write(
            asyncio.to_thread(self._run_write, _append_checkpoint_sync)
        )
        self._next_checkpoint_id += 1
        self._history.extend(messages)
        self._pending_token_estimate += estimate_text_tokens(messages)
        if cancelled:
            raise asyncio.CancelledError
        return checkpoint_id

    async def revert_to(self, checkpoint_id: int):
        """
        Revert the context to the specified checkpoint.
        After this, the specified checkpoint and all subsequent content will be
        removed from the context. File backend will be rotated.

        Args:
            checkpoint_id (int): The ID of the checkpoint to revert to. 0 is the first checkpoint.

        Raises:
            ValueError: When the checkpoint does not exist.
            RuntimeError: When no available rotation path is found.
        """

        logger.debug("Reverting checkpoint, ID: {id}", id=checkpoint_id)
        if checkpoint_id >= self._next_checkpoint_id:
            logger.error("Checkpoint {checkpoint_id} does not exist", checkpoint_id=checkpoint_id)
            raise ValueError(f"Checkpoint {checkpoint_id} does not exist")

        # Snapshot in-memory state BEFORE any mutation so a mid-rebuild
        # failure can restore both the disk file AND the in-memory model.
        # Without this, a failure leaves _history/_token_count zeroed
        # while the disk still holds the full pre-revert history — the
        # next append would silently splice a truncated tail onto a
        # fully-restored prefix.
        _saved_history = list(self._history)
        _saved_token_count = self._token_count
        _saved_next_checkpoint_id = self._next_checkpoint_id
        _saved_system_prompt = self._system_prompt
        _saved_pending_token_estimate = self._pending_token_estimate

        # rotate the context file
        rotated_file_path = await next_available_rotation(self._file_backend)
        if rotated_file_path is None:
            logger.error("No available rotation path found")
            raise RuntimeError("No available rotation path found")
        # Rebuilt beside the target and renamed into place, with the rotation
        # undone if anything goes wrong. Written directly, an I/O error or a
        # kill part-way through left a truncated canonical file — while the
        # in-memory state above had already been cleared — and the only
        # complete copy was the rotated one, with nothing to put it back.
        tmp_path = self._file_backend.with_name(
            f".{self._file_backend.name}.revert.{os.getpid()}.{time.time_ns()}.tmp"
        )
        messages_after_last_usage: list[Message] = []
        # The rotation itself lives inside the protected block and is tracked by
        # `rotated`: cancelling the await for it (or a lease error) used to leave
        # canonical renamed away while memory still held the pre-revert history.
        rotated = False
        try:
            cancelled = await _await_durable_write(
                asyncio.to_thread(
                    self._run_write,
                    lambda: os.replace(self._file_backend, rotated_file_path),
                )
            )
            rotated = True
            logger.debug(
                "Rotated context file: {rotated_file_path}", rotated_file_path=rotated_file_path
            )
            if cancelled:
                raise asyncio.CancelledError

            # restore the context until the specified checkpoint
            self._history.clear()
            self._token_count = 0
            self._next_checkpoint_id = 0
            self._system_prompt = None
            self._pending_token_estimate = 0
            await self._rebuild_until_checkpoint(
                rotated_file_path, tmp_path, checkpoint_id, messages_after_last_usage
            )
            await _await_durable_write(
                asyncio.to_thread(
                    self._run_write,
                    lambda: os.replace(tmp_path, self._file_backend),
                )
            )
        except BaseException as exc:
            # Roll back in-memory state synchronously and first, so a second
            # cancellation during the rollback I/O cannot skip it and leave
            # memory claiming the rebuilt state while disk holds the old file.
            self._history = _saved_history
            self._token_count = _saved_token_count
            self._next_checkpoint_id = _saved_next_checkpoint_id
            self._system_prompt = _saved_system_prompt
            self._pending_token_estimate = _saved_pending_token_estimate
            if rotated:
                try:
                    await _await_durable_write(
                        asyncio.to_thread(self._restore_rotated_sync, rotated_file_path)
                    )
                except (OSError, LeaseLostError) as rollback_error:
                    # Never silently swallow a failed disk rollback: canonical
                    # may still be missing while memory now holds the history.
                    logger.error(
                        "Failed to restore the rotated context file {rotated_file_path}: {error}",
                        rotated_file_path=rotated_file_path,
                        error=rollback_error,
                    )
                    raise RuntimeError(
                        "Failed to restore the context file after a failed revert; "
                        f"the pre-revert history is preserved at {rotated_file_path}"
                    ) from exc
            else:
                # Rotation never ran: drop the empty placeholder reserved by
                # next_available_rotation so it is not read as a rotation.
                with contextlib.suppress(OSError):
                    await aiofiles.os.remove(rotated_file_path)
            with contextlib.suppress(OSError):
                await aiofiles.os.remove(tmp_path)
            raise

        self._pending_token_estimate = estimate_text_tokens(messages_after_last_usage)

    def _restore_rotated_sync(self, rotated_file_path: Path) -> None:
        """Undo a failed revert's rotation without clobbering a new lease owner.

        Runs under ``_claim_lock`` (the critical section shared by
        ``run_verified`` and ``claim_session_lease``) so a new owner's verified
        Context writes cannot race the existence check and ``os.replace``.
        Call ``verify()`` directly — never ``run_verified()`` — inside this
        block: ``_claim_lock`` opens a new file description per entry, so
        nesting it would deadlock on the flock.
        """
        if self._lease is None:
            os.replace(rotated_file_path, self._file_backend)
            return
        with _claim_lock(self._file_backend.parent):
            try:
                self._lease.verify()
            except LeaseLostError:
                # The lease moved on after we renamed canonical away. If
                # canonical is still missing, no new-epoch verified write has
                # created it yet: put the complete pre-revert file back so the
                # new owner's restore() is not left with an empty history.
                # If canonical exists, it may belong to the new owner: keep it.
                if not self._file_backend.exists():
                    os.replace(rotated_file_path, self._file_backend)
            else:
                os.replace(rotated_file_path, self._file_backend)

    async def _rebuild_until_checkpoint(
        self,
        source: Path,
        destination: Path,
        checkpoint_id: int,
        messages_after_last_usage: list[Message],
    ) -> None:
        """Replay `source` into `destination`, stopping at `checkpoint_id`."""
        async with (
            aiofiles.open(source, encoding="utf-8", errors="replace") as old_file,
            aiofiles.open(destination, "w", encoding="utf-8") as new_file,
        ):
            line_no = 0
            async for line in old_file:
                line_no += 1
                if not line.strip():
                    continue

                line_json = self._parse_context_line(
                    line,
                    file_backend=source,
                    line_no=line_no,
                )
                if line_json is None:
                    continue
                if line_json.get("role") == "_checkpoint" and line_json.get("id") == checkpoint_id:
                    break

                keep_line = self._apply_context_record(
                    line_json,
                    history=self._history,
                    messages_after_last_usage=messages_after_last_usage,
                    file_backend=source,
                    line_no=line_no,
                )
                if keep_line:
                    await new_file.write(line)
            await new_file.flush()
            await asyncio.to_thread(os.fsync, new_file.fileno())

    async def clear(self):
        """
        Clear the context history.
        This is almost equivalent to revert_to(0), but without relying on the assumption
        that the first checkpoint exists.
        File backend will be rotated.

        Raises:
            RuntimeError: When no available rotation path is found.
        """

        logger.debug("Clearing context")

        # rotate the context file
        rotated_file_path = await next_available_rotation(self._file_backend)
        if rotated_file_path is None:
            logger.error("No available rotation path found")
            raise RuntimeError("No available rotation path found")

        def _clear_sync() -> None:
            os.replace(self._file_backend, rotated_file_path)
            # Truncate rather than ``touch``: touch only bumps mtime, so a file that
            # reappeared in between would keep its content while ``_history`` is
            # cleared, leaving memory and disk disagreeing.
            try:
                self._file_backend.write_text("", encoding="utf-8")
            except BaseException:
                # Put the rotated history back: leaving canonical missing while
                # memory still holds the old history lets the next append start a
                # fresh file and silently drop everything on restore().
                with contextlib.suppress(OSError):
                    os.replace(rotated_file_path, self._file_backend)
                raise

        cancelled = await _await_durable_write(asyncio.to_thread(self._run_write, _clear_sync))
        logger.debug(
            "Rotated context file: {rotated_file_path}", rotated_file_path=rotated_file_path
        )

        self._history.clear()
        self._token_count = 0
        self._pending_token_estimate = 0
        self._next_checkpoint_id = 0
        self._system_prompt = None
        if cancelled:
            raise asyncio.CancelledError

    async def append_message(self, message: Message | Sequence[Message]):
        logger.debug("Appending message(s) to context: {message}", message=message)
        messages: Sequence[Message] = [message] if isinstance(message, Message) else message
        payload = "".join(m.model_dump_json(exclude_none=True) + "\n" for m in messages)

        # Write first, mutate memory second. The reverse order diverges on a
        # failed write (ENOSPC, EACCES, EMFILE): `_history` would describe
        # records the file never received, and `restore()` refuses to re-read
        # once `_history` is non-empty, so the split never heals.
        def _append_sync() -> None:
            with self._file_backend.open("a+", encoding="utf-8") as f:
                f.seek(0, os.SEEK_END)
                original_size = f.tell()
                try:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                except BaseException:
                    # Roll back a partial write: torn bytes or a partial JSON
                    # line would otherwise swallow the next record on restore().
                    f.truncate(original_size)
                    f.flush()
                    os.fsync(f.fileno())
                    raise

        cancelled = await _await_durable_write(asyncio.to_thread(self._run_write, _append_sync))

        self._history.extend(messages)
        self._pending_token_estimate += estimate_text_tokens(messages)
        if cancelled:
            raise asyncio.CancelledError

    async def append_step(
        self,
        assistant_message: Message,
        tool_messages: Sequence[Message],
        *,
        token_count: int | None,
    ) -> None:
        """Record a step — its assistant message, usage and tool results — in one write.

        Written in three appends, a worker killed in between left the assistant's
        tool calls on disk without their results, and the provider rejects that
        history. The records and their order are the same as before.
        """
        lines = [assistant_message.model_dump_json(exclude_none=True) + "\n"]
        if token_count is not None:
            lines.append(json.dumps({"role": "_usage", "token_count": token_count}) + "\n")
        for message in tool_messages:
            lines.append(message.model_dump_json(exclude_none=True) + "\n")

        # Same ordering rule as `append_message`: persist before touching memory.
        def _append_sync() -> None:
            with self._file_backend.open("a+", encoding="utf-8") as f:
                f.seek(0, os.SEEK_END)
                original_size = f.tell()
                try:
                    f.write("".join(lines))
                    f.flush()
                    os.fsync(f.fileno())
                except BaseException:
                    # Roll back a partial write: a half-written step would leave
                    # tool_calls on disk without their results, a history the
                    # provider rejects on every later turn.
                    f.truncate(original_size)
                    f.flush()
                    os.fsync(f.fileno())
                    raise

        cancelled = await _await_durable_write(asyncio.to_thread(self._run_write, _append_sync))

        self._history.append(assistant_message)
        self._pending_token_estimate += estimate_text_tokens([assistant_message])
        if token_count is not None:
            self._token_count = token_count
            self._pending_token_estimate = 0
        self._history.extend(tool_messages)
        self._pending_token_estimate += estimate_text_tokens(tool_messages)
        if cancelled:
            raise asyncio.CancelledError

    async def update_token_count(self, token_count: int):
        logger.debug("Updating token count in context: {token_count}", token_count=token_count)

        def _append_sync() -> None:
            with self._file_backend.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"role": "_usage", "token_count": token_count}) + "\n")

        await asyncio.to_thread(self._run_write, _append_sync)

        self._token_count = token_count
        self._pending_token_estimate = 0

    def _parse_context_line(
        self,
        line: str,
        *,
        file_backend: Path,
        line_no: int,
    ) -> dict[str, Any] | None:
        try:
            line_json = json.loads(line, strict=False)
        except json.JSONDecodeError as exc:
            logger.warning(
                "Skipping malformed context line {line_no} in {file}: {error}",
                line_no=line_no,
                file=file_backend,
                error=exc,
            )
            return None
        if not isinstance(line_json, dict):
            logger.warning(
                "Skipping non-object context line {line_no} in {file}",
                line_no=line_no,
                file=file_backend,
            )
            return None
        return cast(dict[str, Any], line_json)

    def _apply_context_record(
        self,
        line_json: dict[str, Any],
        *,
        history: list[Message],
        messages_after_last_usage: list[Message],
        file_backend: Path,
        line_no: int,
    ) -> bool:
        role = line_json.get("role")
        if not isinstance(role, str):
            logger.warning(
                "Skipping context line {line_no} in {file}: missing or invalid role",
                line_no=line_no,
                file=file_backend,
            )
            return False
        if role == "_system_prompt":
            content = line_json.get("content")
            if not isinstance(content, str):
                logger.warning(
                    "Skipping invalid system prompt line {line_no} in {file}",
                    line_no=line_no,
                    file=file_backend,
                )
                return False
            self._system_prompt = content
            return True
        if role == "_usage":
            token_count = line_json.get("token_count")
            if not isinstance(token_count, int):
                logger.warning(
                    "Skipping invalid usage line {line_no} in {file}",
                    line_no=line_no,
                    file=file_backend,
                )
                return False
            self._token_count = token_count
            messages_after_last_usage.clear()
            return True
        if role == "_checkpoint":
            checkpoint_id = line_json.get("id")
            if not isinstance(checkpoint_id, int):
                logger.warning(
                    "Skipping invalid checkpoint line {line_no} in {file}",
                    line_no=line_no,
                    file=file_backend,
                )
                return False
            self._next_checkpoint_id = checkpoint_id + 1
            return True
        try:
            message = Message.model_validate(line_json)
        except ValidationError as exc:
            logger.warning(
                "Skipping invalid context message line {line_no} in {file}: {error}",
                line_no=line_no,
                file=file_backend,
                error=exc,
            )
            return False
        history.append(message)
        messages_after_last_usage.append(message)
        return True
