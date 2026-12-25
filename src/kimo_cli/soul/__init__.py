from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from kimo_cli.hooks.engine import HookEngine
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.utils.logging import logger
from kimo_cli.wire import Wire
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.types import ContentPart, MCPStatusSnapshot, WireMessage

if TYPE_CHECKING:
    from kimo_cli.llm import LLM, ModelCapability
    from kimo_cli.soul.agent import Runtime
    from kimo_cli.utils.slashcmd import SlashCommand


class LLMNotSet(Exception):
    """Raised when the LLM is not set."""

    def __init__(self) -> None:
        super().__init__("LLM not set")


class LLMNotSupported(Exception):
    """Raised when the LLM does not have required capabilities."""

    def __init__(self, llm: LLM, capabilities: list[ModelCapability]):
        self.llm = llm
        self.capabilities = capabilities
        capabilities_str = "capability" if len(capabilities) == 1 else "capabilities"
        super().__init__(
            f"LLM model '{llm.model_name}' does not support required {capabilities_str}: "
            f"{', '.join(capabilities)}."
        )


class MaxStepsReached(Exception):
    """Raised when the maximum number of steps is reached."""

    n_steps: int
    """The number of steps that have been taken."""

    def __init__(self, n_steps: int):
        super().__init__(f"Max number of steps reached: {n_steps}")
        self.n_steps = n_steps


def format_token_count(n: int) -> str:
    """Format token count as compact string, e.g. 28.5k, 128k, 1.2m."""
    suffix = ""
    if n >= 1_000_000 or round(n / 1_000, 1) >= 1000:
        value = n / 1_000_000
        suffix = "m"
    elif n >= 1_000:
        value = n / 1_000
        suffix = "k"
    else:
        return str(n)

    # Keep one decimal when needed, but drop trailing ".0".
    compact = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{compact}{suffix}"


def format_context_status(
    context_usage: float,
    context_tokens: int = 0,
    max_context_tokens: int = 0,
) -> str:
    """Format context status string for display in status bar."""
    bounded = max(0.0, min(context_usage, 1.0))
    if max_context_tokens > 0:
        used = format_token_count(context_tokens)
        total = format_token_count(max_context_tokens)
        return f"context: {bounded:.1%} ({used}/{total})"
    return f"context: {bounded:.1%}"


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    context_usage: float
    """The usage of the context, in percentage."""
    yolo_enabled: bool = False
    """Whether the explicit YOLO (auto-approve) flag is on. Independent of afk."""
    afk_enabled: bool = False
    """Whether afk (away-from-keyboard) mode is active. Implies auto-approve."""
    plan_mode: bool = False
    """Whether plan mode (read-only research and planning) is active."""
    context_tokens: int = 0
    """The number of tokens currently in the context."""
    max_context_tokens: int = 0
    """The maximum number of tokens the context can hold."""
    mcp_status: MCPStatusSnapshot | None = None
    """The current MCP startup snapshot, if MCP is configured."""


@runtime_checkable
class Soul(Protocol):
    @property
    def name(self) -> str:
        """The name of the soul."""
        ...

    @property
    def model_name(self) -> str:
        """The name of the LLM model used by the soul. Empty string if LLM is not set."""
        ...

    @property
    def model_capabilities(self) -> set[ModelCapability] | None:
        """The capabilities of the LLM model used by the soul. None if LLM is not set."""
        ...

    @property
    def thinking(self) -> bool | None:
        """
        Whether thinking mode is currently enabled.
        None if LLM is not set or thinking mode is not set explicitly.
        """
        ...

    @property
    def status(self) -> StatusSnapshot:
        """The current status of the soul. The returned value is immutable."""
        ...

    @property
    def hook_engine(self) -> HookEngine:
        """The hook engine for this soul."""
        ...

    @property
    def available_slash_commands(self) -> list[SlashCommand[Any]]:
        """List of available slash commands supported by the soul."""
        ...

    async def run(
        self,
        user_input: str | list[ContentPart],
        *,
        skip_user_prompt_hook: bool = False,
    ):
        """
        Run the agent with the given user input until the max steps or no more tool calls.

        Args:
            user_input (str | list[ContentPart]): The user input to the agent.
                Can be a slash command call or natural language input.
            skip_user_prompt_hook (bool): When True, suppress the
                ``UserPromptSubmit`` hook for this run.  Use this for
                internal/synthetic prompts (e.g. background-task
                notifications) that are not user input and must not be
                subject to user-configured prompt-blocking hooks.

        Raises:
            LLMNotSet: When the LLM is not set.
            LLMNotSupported: When the LLM does not have required capabilities.
            ChatProviderError: When the LLM provider returns an error.
            MaxStepsReached: When the maximum number of steps is reached.
            asyncio.CancelledError: When the run is cancelled by user.
        """
        ...


type UILoopFn = Callable[[Wire], Coroutine[Any, Any, None]]
"""A long-running async function to visualize the agent behavior."""


class RunCancelled(Exception):
    """The run was cancelled by the cancel event."""


async def run_soul(
    soul: Soul,
    user_input: str | list[ContentPart],
    ui_loop_fn: UILoopFn,
    cancel_event: asyncio.Event,
    wire_file: WireFile | None = None,
    runtime: Runtime | None = None,
    *,
    skip_user_prompt_hook: bool = False,
) -> None:
    """
    Run the soul with the given user input, connecting it to the UI loop with a `Wire`.

    `cancel_event` is a outside handle that can be used to cancel the run. When the
    event is set, the run will be gracefully stopped and a `RunCancelled` will be raised.

    Raises:
        LLMNotSet: When the LLM is not set.
        LLMNotSupported: When the LLM does not have required capabilities.
        ChatProviderError: When the LLM provider returns an error.
        MaxStepsReached: When the maximum number of steps is reached.
        RunCancelled: When the run is cancelled by the cancel event.
    """
    wire = Wire(file_backend=wire_file)
    wire_token = _current_wire.set(wire)
    # Only a root turn is visible through get_active_wire(). A subagent turn
    # used to overwrite the process-wide handle with its own wire and then
    # silently clear it on exit (the restore was skipped because the handle no
    # longer matched), leaving no active wire while the root turn was still
    # streaming.
    _register_active_wire(wire, root=runtime is None or runtime.role == "root")

    logger.debug("Starting UI loop with function: {ui_loop_fn}", ui_loop_fn=ui_loop_fn)
    ui_task = asyncio.create_task(ui_loop_fn(wire))

    logger.debug("Starting soul run")
    soul_task = asyncio.create_task(
        soul.run(user_input, skip_user_prompt_hook=skip_user_prompt_hook)
    )
    notification_task = asyncio.create_task(_pump_notifications_to_wire(runtime, wire))

    cancel_event_task = asyncio.create_task(cancel_event.wait())

    # The wait belongs inside the try. Outside it, a cancellation of run_soul
    # itself — this project cancels tasks routinely — raised straight out of
    # the wait and skipped the whole finally: the soul, UI, notification and
    # cancel-watch tasks were left running as orphans, the wire was never shut
    # down or joined, and the _current_wire token was never reset.
    try:
        # The UI loop is part of the wait: a consumer that dies mid-turn used to
        # leave the soul running with nobody reading its wire.
        done, _ = await asyncio.wait(
            [soul_task, cancel_event_task, ui_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        if cancel_event.is_set():
            logger.debug("Cancelling the run task")
            soul_task.cancel()
            try:
                await soul_task
            except asyncio.CancelledError:
                # We cancelled the soul on purpose; that is the requested
                # outcome. A CancelledError on *us* instead means the caller is
                # tearing run_soul down and must see its own cancellation.
                if _current_task_is_being_cancelled():
                    raise
                raise RunCancelled from None
            raise RunCancelled from None
        elif ui_task in done and not soul_task.done():
            # The UI loop stopped while the soul was still working.
            ui_exc = None if ui_task.cancelled() else ui_task.exception()
            logger.error("UI loop stopped before the soul run finished")
            if ui_exc is not None:
                raise ui_exc
            raise RuntimeError("UI loop stopped before the soul run finished")
        else:
            assert soul_task.done()  # either stop event is set or the run task is done
            cancel_event_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_event_task
            soul_task.result()  # this will raise if any exception was raised in the run task
    finally:
        ui_failure: BaseException | None = None
        try:
            # Anything still running is running because we are leaving early —
            # an outer cancellation, or an exception from the branch above.
            for task in (soul_task, cancel_event_task):
                if not task.done():
                    task.cancel()
            # Await both even when one of them fails: a single CancelledError
            # escaping here used to skip wire shutdown and leave the other task
            # running as an orphan.
            await asyncio.gather(soul_task, cancel_event_task, return_exceptions=True)
            notification_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await notification_task
            try:
                await _deliver_notifications_to_wire_once(runtime, wire)
            except Exception:
                logger.exception("Failed to flush notifications to wire during shutdown")
            logger.debug("Shutting down the UI loop")
            # shutting down the wire should break the UI loop
            wire.shutdown()
            await wire.join()
            try:
                await asyncio.wait_for(ui_task, timeout=0.5)
            except QueueShutDown:
                logger.debug("UI loop shut down")
            except TimeoutError:
                # wait_for cancels ui_task internally on timeout, but the
                # cancellation handlers haven't been drained yet. Explicitly
                # cancel and await to avoid 'Task was destroyed but it is
                # pending!' warnings and to let cleanup complete.
                ui_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ui_task
                logger.warning("UI loop timed out, cancelled")
            except asyncio.CancelledError:
                if _current_task_is_being_cancelled():
                    raise
                # The UI loop itself was cancelled.
            except Exception as exc:
                # Log now and surface it after cleanup: the UI loop failing is a
                # real failure, not something to swallow in a shutdown handler.
                logger.exception("UI loop raised during shutdown")
                ui_failure = exc
        finally:
            _current_wire.reset(wire_token)
            _unregister_active_wire(wire)
        # Re-raise a UI-loop failure only when we are not already unwinding with
        # an exception (the same failure may have been raised from the try above).
        if ui_failure is not None and sys.exc_info()[1] is None:
            raise ui_failure


_current_wire = ContextVar[Wire | None]("current_wire", default=None)

_active_wires: list[tuple[Wire, bool]] = []
"""Process-wide registry of the wires of running turns: ``(wire, is_root)``.

Unlike the `_current_wire` ContextVar — visible only inside the run task's
own context — this is reachable from sibling tasks such as the wire
server's message dispatch, which needs the live wire to flush the merge
buffer before a client replays history (see the `prepare_replay` handler).

A stack/scalar handle cannot model overlapping turns: subagents run their own
`run_soul` inside a root turn, and registering the second wire used to hide
the root's wire (and its exit then cleared the handle entirely). Each turn
registers its own entry and removes exactly that entry on exit.
"""


_active_wire: Wire | None = None
"""Newest root-turn wire (single-handle view kept in sync with the registry)."""


def _register_active_wire(wire: Wire, *, root: bool = True) -> None:
    global _active_wire
    _active_wires.append((wire, root))
    if root:
        _active_wire = wire


def _unregister_active_wire(wire: Wire) -> None:
    global _active_wire
    for index in range(len(_active_wires) - 1, -1, -1):
        if _active_wires[index][0] is wire:
            del _active_wires[index]
            break
    for active, is_root in reversed(_active_wires):
        if is_root:
            _active_wire = active
            return
    _active_wire = None


def _current_task_is_being_cancelled() -> bool:
    """True when the calling task has a pending cancellation request."""
    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return bool(cancelling()) if callable(cancelling) else False


def get_active_wire() -> Wire | None:
    """The wire of the root turn currently running in this process, if any."""
    for wire, is_root in reversed(_active_wires):
        if is_root:
            return wire
    return _active_wire


def get_wire_or_none() -> Wire | None:
    """
    Get the current wire or None.
    Expect to be not None when called from anywhere in the agent loop.
    """
    return _current_wire.get()


def wire_send(msg: WireMessage) -> None:
    """
    Send a wire message to the current wire.
    Take this as `print` and `input` for souls.
    Souls should always use this function to send wire messages.
    """
    wire = get_wire_or_none()
    assert wire is not None, "Wire is expected to be set when soul is running"
    wire.soul_side.send(msg)


async def _pump_notifications_to_wire(runtime: Runtime | None, wire: Wire) -> None:
    while True:
        try:
            await _deliver_notifications_to_wire_once(runtime, wire)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Notification wire pump failed")
        await asyncio.sleep(1.0)


async def _deliver_notifications_to_wire_once(runtime: Runtime | None, wire: Wire) -> None:
    if runtime is None or runtime.role != "root":
        return

    from kimo_cli.notifications import NotificationView, to_wire_notification

    def _send_notification(view: NotificationView) -> None:
        wire.soul_side.send(to_wire_notification(view))

    await runtime.notifications.deliver_pending(
        "wire",
        limit=8,
        before_claim=runtime.background_tasks.reconcile,
        on_notification=_send_notification,
    )
