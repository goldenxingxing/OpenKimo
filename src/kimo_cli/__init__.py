from __future__ import annotations

from typing import Any, cast


def _logging_already_enabled(real_logger: Any) -> bool:
    """True when the host explicitly enabled `kimo_cli` (or all) logging."""
    core = getattr(real_logger, "_core", None)
    activation_list = getattr(core, "activation_list", None) or []
    return any(name in ("kimo_cli.", "") and status is True for name, status in activation_list)


class _LazyLogger:
    """Import loguru only when logging is actually used."""

    def __init__(self) -> None:
        self._logger: Any | None = None

    def _get(self) -> Any:
        if self._logger is None:
            from loguru import logger as real_logger

            # Disable logging by default for library usage.
            # Application entry points (e.g., kimo_cli.cli) should call logger.enable("kimo_cli")
            # to enable logging. Only apply that default when the host has not
            # already opted in: an unconditional disable here would silently undo
            # an explicit `logger.enable("kimo_cli")` issued before first access.
            if not _logging_already_enabled(real_logger):
                real_logger.disable("kimo_cli")
            self._logger = real_logger
        return self._logger

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)


logger = cast(Any, _LazyLogger())

__all__ = ["logger"]
