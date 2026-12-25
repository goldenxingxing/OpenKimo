from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, ValidationError

from kimo_cli.utils.io import atomic_json_write
from kimo_cli.utils.logging import logger

from .models import (
    TaskConsumerState,
    TaskControl,
    TaskOutputChunk,
    TaskRuntime,
    TaskSpec,
    TaskStatus,
    TaskView,
    WikiEvidenceManifest,
    is_terminal_status,
)

_VALID_TASK_ID = re.compile(r"^[a-z0-9][a-z0-9\-]{1,24}$")


def _validate_task_id(task_id: str) -> None:
    if not _VALID_TASK_ID.match(task_id):
        raise ValueError(f"Invalid task_id: {task_id!r}")


class BackgroundTaskStore:
    SPEC_FILE = "spec.json"
    RUNTIME_FILE = "runtime.json"
    CONTROL_FILE = "control.json"
    CONSUMER_FILE = "consumer.json"
    OUTPUT_FILE = "output.log"
    WIKI_EVIDENCE_FILE = "wiki-evidence.json"

    def __init__(self, root: Path):
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    def _ensure_root(self) -> Path:
        """Return the root directory, creating it if it does not exist."""
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def task_dir(self, task_id: str) -> Path:
        _validate_task_id(task_id)
        path = self._ensure_root() / task_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def task_path(self, task_id: str) -> Path:
        _validate_task_id(task_id)
        return self.root / task_id

    def spec_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.SPEC_FILE

    def runtime_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.RUNTIME_FILE

    def control_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.CONTROL_FILE

    def consumer_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.CONSUMER_FILE

    def output_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.OUTPUT_FILE

    def create_task(self, spec: TaskSpec) -> None:
        task_dir = self.task_dir(spec.id)
        atomic_json_write(spec.model_dump(mode="json"), task_dir / self.SPEC_FILE)
        atomic_json_write(TaskRuntime().model_dump(mode="json"), task_dir / self.RUNTIME_FILE)
        atomic_json_write(TaskControl().model_dump(mode="json"), task_dir / self.CONTROL_FILE)
        atomic_json_write(
            TaskConsumerState().model_dump(mode="json"),
            task_dir / self.CONSUMER_FILE,
        )
        self.output_path(spec.id).touch(exist_ok=True)

    def list_task_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        task_ids: list[str] = []
        for path in sorted(self.root.iterdir()):
            if not path.is_dir():
                continue
            if not (path / self.SPEC_FILE).exists():
                continue
            task_ids.append(path.name)
        return task_ids

    def write_spec(self, spec: TaskSpec) -> None:
        atomic_json_write(spec.model_dump(mode="json"), self.spec_path(spec.id))

    def read_spec(self, task_id: str) -> TaskSpec:
        return TaskSpec.model_validate_json(self.spec_path(task_id).read_text(encoding="utf-8"))

    @contextmanager
    def _runtime_lock(self, task_id: str) -> Iterator[None]:
        """Serialize runtime replacement across worker and manager processes."""
        lock_path = self.task_dir(task_id) / "runtime.lock"
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def write_runtime(
        self,
        task_id: str,
        runtime: TaskRuntime,
        *,
        fsync: bool = True,
        _lock_held: bool = False,
    ) -> None:
        """Persist runtime unless already terminal.

        ``_lock_held=True`` is for internal callers already inside
        ``_runtime_lock(task_id)`` (``flock`` is not reentrant across opens).
        """
        if _lock_held:
            self._write_runtime_under_lock(task_id, runtime, fsync=fsync)
            return
        with self._runtime_lock(task_id):
            self._write_runtime_under_lock(task_id, runtime, fsync=fsync)

    def _write_runtime_under_lock(self, task_id: str, runtime: TaskRuntime, *, fsync: bool) -> None:
        # A stale launch/recover/heartbeat snapshot must never resurrect or
        # replace a terminal state. The lock makes this check-and-write atomic.
        #
        # Read the file strictly here instead of going through `read_runtime`,
        # whose fallback is a non-terminal default: that fallback fails open and
        # would let a stale snapshot overwrite a terminal runtime after a
        # transient read error (or a corrupted file).
        path = self.runtime_path(task_id)
        if path.exists():
            try:
                current: TaskRuntime | None = TaskRuntime.model_validate_json(
                    path.read_text(encoding="utf-8")
                )
            except (OSError, ValidationError, ValueError, UnicodeDecodeError) as exc:
                current = None
                if not is_terminal_status(runtime.status):
                    logger.warning(
                        "Refusing to overwrite unreadable task runtime with a non-terminal "
                        "snapshot for task {task_id}: {error}",
                        task_id=task_id,
                        error=exc,
                    )
                    return
                # A terminal state cannot resurrect anything, so it may replace
                # an unreadable runtime (e.g. `recover` marking a task `lost`).
                logger.warning(
                    "Replacing unreadable task runtime with terminal state {status} for "
                    "task {task_id}: {error}",
                    task_id=task_id,
                    status=runtime.status,
                    error=exc,
                )
            if current is not None and is_terminal_status(current.status):
                return
        atomic_json_write(runtime.model_dump(mode="json"), path, fsync=fsync)

    def update_runtime(
        self,
        task_id: str,
        mutator: Callable[[TaskRuntime], TaskRuntime | None],
        *,
        fsync: bool = True,
    ) -> TaskRuntime | None:
        """Read, mutate and write the runtime inside ``_runtime_lock``.

        Callers that read the runtime before entering the lock lose concurrent
        heartbeat/progress updates from another writer. ``mutator`` receives the
        freshly read state and returns the new state (or ``None`` to skip the
        write). Returns the written state, or ``None`` when nothing was written
        (terminal task or a skipped mutation).

        An unreadable runtime is treated as empty so a terminal mutation can
        still replace it (e.g. marking a corrupt task ``lost``), mirroring
        ``write_runtime``; non-terminal mutations over an unreadable file are
        refused.
        """
        with self._runtime_lock(task_id):
            path = self.runtime_path(task_id)
            unreadable = False
            if path.exists():
                try:
                    current = TaskRuntime.model_validate_json(path.read_text(encoding="utf-8"))
                except (OSError, ValidationError, ValueError, UnicodeDecodeError) as exc:
                    logger.warning(
                        "Treating unreadable runtime for task {task_id} as empty: {error}",
                        task_id=task_id,
                        error=exc,
                    )
                    current = TaskRuntime(updated_at=0)
                    unreadable = True
            else:
                current = TaskRuntime()
            if is_terminal_status(current.status):
                return None
            updated = mutator(current)
            if updated is None:
                return None
            if unreadable and not is_terminal_status(updated.status):
                logger.warning(
                    "Refusing to overwrite unreadable task runtime with a non-terminal "
                    "snapshot for task {task_id}",
                    task_id=task_id,
                )
                return None
            self._write_runtime_under_lock(task_id, updated, fsync=fsync)
            return updated

    def read_runtime(self, task_id: str) -> TaskRuntime:
        path = self.runtime_path(task_id)
        if not path.exists():
            return TaskRuntime()
        return _read_json_model(
            path,
            TaskRuntime,
            fallback=TaskRuntime(updated_at=0),
            artifact="task runtime",
        )

    def write_control(self, task_id: str, control: TaskControl) -> None:
        atomic_json_write(control.model_dump(mode="json"), self.control_path(task_id))

    def read_control(self, task_id: str) -> TaskControl:
        path = self.control_path(task_id)
        if not path.exists():
            return TaskControl()
        # An existing-but-unreadable control.json must not degrade to the
        # "no kill requested" default: callers make one-shot terminal-state
        # decisions from it, so a transient error would turn a killed task into
        # a completed one. Propagate instead of failing open.
        return TaskControl.model_validate_json(path.read_text(encoding="utf-8"))

    def write_consumer(self, task_id: str, consumer: TaskConsumerState) -> None:
        atomic_json_write(consumer.model_dump(mode="json"), self.consumer_path(task_id))

    def read_consumer(self, task_id: str) -> TaskConsumerState:
        path = self.consumer_path(task_id)
        if not path.exists():
            return TaskConsumerState()
        # Falling back to empty defaults here resets
        # `delivered_wiki_checkpoint_keys`; callers write the result back, which
        # would permanently erase the delivery dedupe history. Propagate instead.
        return TaskConsumerState.model_validate_json(path.read_text(encoding="utf-8"))

    def wiki_evidence_path(self, task_id: str) -> Path:
        return self.task_path(task_id) / self.WIKI_EVIDENCE_FILE

    def write_wiki_evidence_manifest(self, task_id: str, manifest: WikiEvidenceManifest) -> None:
        atomic_json_write(manifest.model_dump(mode="json"), self.wiki_evidence_path(task_id))

    def read_wiki_evidence_manifest(self, task_id: str) -> WikiEvidenceManifest | None:
        path = self.wiki_evidence_path(task_id)
        if not path.exists():
            return None
        try:
            return WikiEvidenceManifest.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError, UnicodeDecodeError) as exc:
            logger.warning(
                "Ignoring invalid Wiki evidence manifest for task {task_id}: {error}",
                task_id=task_id,
                error=exc,
            )
            return None

    def delete_wiki_evidence_manifest(self, task_id: str) -> None:
        """Drop an unsealed manifest so a non-completed run can never be admitted."""
        with contextlib.suppress(OSError, ValueError):
            self.wiki_evidence_path(task_id).unlink(missing_ok=True)

    def merged_view(self, task_id: str) -> TaskView:
        return TaskView(
            spec=self.read_spec(task_id),
            runtime=self.read_runtime(task_id),
            control=self.read_control(task_id),
            consumer=self.read_consumer(task_id),
        )

    def list_views(self) -> list[TaskView]:
        views: list[TaskView] = []
        for task_id in self.list_task_ids():
            try:
                views.append(self.merged_view(task_id))
            except (OSError, ValidationError, ValueError, UnicodeDecodeError) as exc:
                logger.warning(
                    "Skipping invalid background task {task_id} from {path}: {error}",
                    task_id=task_id,
                    path=self.root / task_id / self.SPEC_FILE,
                    error=exc,
                )
        views.sort(
            key=lambda view: view.runtime.updated_at or view.spec.created_at,
            reverse=True,
        )
        return views

    def read_output(
        self,
        task_id: str,
        offset: int,
        max_bytes: int,
        *,
        status: TaskStatus,
        path_override: Path | None = None,
    ) -> TaskOutputChunk:
        path = path_override if path_override is not None else self.output_path(task_id)
        if not path.exists():
            return TaskOutputChunk(
                task_id=task_id,
                offset=offset,
                next_offset=offset,
                text="",
                eof=True,
                status=status,
            )

        bounded_max_bytes = max(max_bytes, 0)
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            total_size = f.tell()
            bounded_offset = min(max(offset, 0), total_size)
            f.seek(bounded_offset)
            content = f.read(bounded_max_bytes)
            # Position after the read is the real cursor; computing it from
            # `len(content)` after continuation-byte stripping below would
            # rewind the cursor onto bytes already consumed.
            next_offset = f.tell()

        if bounded_offset > 0:
            # Same orphan-continuation guard as tail_output.
            while content and (content[0] & 0xC0) == 0x80:
                content = content[1:]
        return TaskOutputChunk(
            task_id=task_id,
            offset=bounded_offset,
            next_offset=next_offset,
            text=content.decode("utf-8", errors="replace"),
            eof=next_offset >= total_size,
            status=status,
        )

    def tail_output(self, task_id: str, max_bytes: int, max_lines: int) -> str:
        path = self.output_path(task_id)
        if not path.exists():
            return ""

        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            total_size = f.tell()
            start = max(0, total_size - max_bytes)
            f.seek(start)
            content = f.read()

        if start > 0:
            # The byte cut may fall inside a multi-byte UTF-8 sequence; drop
            # its orphaned continuation bytes so the head does not decode to
            # U+FFFD.
            while content and (content[0] & 0xC0) == 0x80:
                content = content[1:]
        text = content.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if max_lines <= 0:
            return ""
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)


def _read_json_model[T: BaseModel](path: Path, model: type[T], *, fallback: T, artifact: str) -> T:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError, UnicodeDecodeError) as exc:
        logger.warning(
            "Failed to read {artifact} from {path}; using defaults: {error}",
            artifact=artifact,
            path=path,
            error=exc,
        )
        return fallback
