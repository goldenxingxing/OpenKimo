import asyncio
import json
from pathlib import Path
from typing import IO, Protocol, runtime_checkable

from kosong.message import Message


class LinearContext:
    """
    A context that contains a linear history of messages.
    """

    def __init__(self, storage: "LinearStorage"):
        self._storage = storage

    @property
    def history(self) -> list[Message]:
        return self._storage.messages

    @property
    def token_count(self) -> int:
        return self._storage.token_count

    async def add_message(self, message: Message):
        await self._storage.append_message(message)

    async def mark_token_count(self, token_count: int):
        await self._storage.mark_token_count(token_count)


@runtime_checkable
class LinearStorage(Protocol):
    @property
    def messages(self) -> list[Message]:
        """
        All messages in the storage.
        """
        ...

    @property
    def token_count(self) -> int:
        """
        The total token count of the messages in the storage.
        This may not be the precise token count, depending on the caller of `mark_token_count`.
        """
        ...

    async def append_message(self, message: Message) -> None: ...
    async def mark_token_count(self, token_count: int) -> None: ...


class MemoryLinearStorage:
    """
    A linear storage that stores messages in memory, only for testing.
    """

    def __init__(self):
        self._messages: list[Message] = []
        self._token_count: int | None = None

    @property
    def messages(self) -> list[Message]:
        return self._messages

    @property
    def token_count(self) -> int:
        return self._token_count or 0

    async def append_message(self, message: Message):
        self._messages.append(message)

    async def mark_token_count(self, token_count: int):
        self._token_count = token_count


class JsonlLinearStorage(MemoryLinearStorage):
    """
    A linear storage that stores messages in a JSONL file.
    """

    def __init__(self, path: Path | str):
        super().__init__()
        self._path = path if isinstance(path, Path) else Path(path)
        self._file: IO[str] | None = None
        # Serializes restore and all file mutations so concurrent callers cannot
        # interleave writes, read a half-restored state, or append out of order.
        self._lock = asyncio.Lock()
        self._restored = False

    async def restore(self):
        """Restore all messages from the JSONL file."""
        async with self._lock:
            if self._restored or self._messages:
                raise RuntimeError("The storage is already modified")
            # Set before awaiting so a concurrent restore is rejected instead of
            # both observing an empty `_messages`.
            self._restored = True
            if not self._path.exists():
                return

            def _restore() -> tuple[list[Message], int | None]:
                messages: list[Message] = []
                token_count: int | None = None
                with open(self._path, encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        line_json = json.loads(line, strict=False)
                        if "token_count" in line_json:
                            token_count = line_json["token_count"]
                            continue
                        messages.append(Message.model_validate(line_json))
                return messages, token_count

            try:
                messages, token_count = await asyncio.to_thread(_restore)
            except BaseException:
                # Nothing was applied: allow a retry on the same instance.
                self._restored = False
                raise
            # Apply only after the whole file parsed successfully, so a corrupt
            # line cannot leave a partial history behind.
            if token_count is not None:
                self._token_count = token_count
            self._messages.extend(messages)

    def _get_file(self) -> IO[str]:
        if self._file is None:
            self._file = open(self._path, "a", encoding="utf-8")  # noqa: SIM115
        return self._file

    def __del__(self):
        if self._file:
            self._file.close()

    async def _append_line(self, line: str) -> None:
        """Write one pre-serialized record with a single ``write`` call."""

        def _write():
            file = self._get_file()
            file.write(line)
            file.flush()

        await asyncio.to_thread(_write)

    async def append_message(self, message: Message):
        line = (
            json.dumps(
                message.model_dump(exclude_none=True),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        async with self._lock:
            # Persist first; memory is only updated once the write succeeded.
            await self._append_line(line)
            await super().append_message(message)

    async def mark_token_count(self, token_count: int):
        line = (
            json.dumps(
                {"role": "_usage", "token_count": token_count},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        async with self._lock:
            await self._append_line(line)
            await super().mark_token_count(token_count)
