from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from kimo_cli import logger
from kimo_cli.hooks.config import HookDef, HookEventType
from kimo_cli.hooks.runner import HookResult, run_hook

# Callback signatures for wire integration
type OnTriggered = Callable[[str, str, int], None]
"""(event, target, hook_count) -> None"""

type OnResolved = Callable[[str, str, str, str, int], None]
"""(event, target, action, reason, duration_ms) -> None"""

type OnWireHookRequest = Callable[[WireHookHandle], Awaitable[None]]
"""Called when a wire hook needs client handling. The callback should send
the request over the wire and resolve the handle when the client responds."""


WIRE_HOOK_TIMEOUT_DEFAULT = 30
WIRE_HOOK_TIMEOUT_MIN = 1
WIRE_HOOK_TIMEOUT_MAX = 600


def normalize_wire_hook_timeout(timeout: Any) -> int:
    """Clamp a client-supplied timeout into the same [1, 600] band as local hooks.

    A non-positive value (e.g. a client passing 0 expecting "default") would
    make asyncio.wait_for expire at once and fail every matching hook open,
    and a huge value would let an unresponsive client stall tool calls for
    hours, far beyond the ceiling applied to local hooks.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return WIRE_HOOK_TIMEOUT_DEFAULT
    if not math.isfinite(timeout) or timeout <= 0:
        return WIRE_HOOK_TIMEOUT_DEFAULT
    return int(min(max(timeout, WIRE_HOOK_TIMEOUT_MIN), WIRE_HOOK_TIMEOUT_MAX))


@dataclass
class WireHookSubscription:
    """A client-side hook subscription registered via wire initialize."""

    id: str
    event: str
    matcher: str = ""
    timeout: int = WIRE_HOOK_TIMEOUT_DEFAULT

    def __post_init__(self) -> None:
        self.timeout = normalize_wire_hook_timeout(self.timeout)


@dataclass
class WireHookHandle:
    """A pending wire hook request waiting for client response."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    subscription_id: str = ""
    event: str = ""
    target: str = ""
    input_data: dict[str, Any] = field(default_factory=lambda: {})
    _future: asyncio.Future[HookResult] | None = field(default=None, repr=False)

    def _get_future(self) -> asyncio.Future[HookResult]:
        if self._future is None:
            # ``get_event_loop()`` is deprecated and, since 3.14, raises when no
            # loop is current. These handles only ever live inside a running
            # loop, so ask for that one.
            self._future = asyncio.get_running_loop().create_future()
        return self._future

    async def wait(self) -> HookResult:
        """Wait for the client to respond."""
        return await self._get_future()

    def resolve(self, action: str = "allow", reason: str = "") -> None:
        """Resolve with client's decision."""
        result = HookResult(action=action, reason=reason)  # type: ignore[arg-type]
        future = self._get_future()
        if not future.done():
            future.set_result(result)


# How long a cancelled wire-hook callback gets to wrap up before the hook is
# resolved without it. The callback may be mid-flight on the wire; cancelling
# without awaiting leaves it running past the hook's resolution, but one that
# ignores cancellation must not stall the caller forever either.
_WIRE_HOOK_CANCEL_GRACE_S = 1.0


def _resolve_on_callback_failure(
    task: asyncio.Task[None],
    handle: WireHookHandle,
    event: str,
    target: str,
) -> None:
    """Fail open if the wire-hook callback dies before answering.

    Retrieving the exception also suppresses asyncio's "Task exception was never
    retrieved" warning. Resolving the handle matters more: without it the caller
    waits out the full hook timeout, which reads as a 30s stall on every tool
    call and gets logged as a timeout instead of a failure.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    logger.warning(
        "Wire hook callback failed for {event} (matcher={target}): {error}, failing open",
        event=event,
        target=target,
        error=exc,
    )
    handle.resolve("allow")


async def _cancel_and_reap(task: asyncio.Task[None]) -> None:
    """Cancel *task* and give it a bounded grace period to finish.

    The task's own done-callback retrieves and logs any exception, so they are
    suppressed here. A ``CancelledError`` from the awaited task itself is
    expected; one aimed at *this* coroutine still propagates.
    """
    task.cancel()
    if task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_WIRE_HOOK_CANCEL_GRACE_S)
    except asyncio.CancelledError:
        cur = asyncio.current_task()
        if cur is not None and cur.cancelling():
            raise
    except Exception:
        pass


class HookEngine:
    """Loads hook definitions and executes matching hooks in parallel.

    Supports two hook sources:
    - Server-side (config.toml): shell commands executed locally
    - Client-side (wire subscriptions): forwarded to client via HookRequest
    """

    def __init__(
        self,
        hooks: list[HookDef] | None = None,
        cwd: str | None = None,
        *,
        on_triggered: OnTriggered | None = None,
        on_resolved: OnResolved | None = None,
        on_wire_hook: OnWireHookRequest | None = None,
    ):
        self._hooks: list[HookDef] = list(hooks) if hooks else []
        self._wire_subs: list[WireHookSubscription] = []
        self._cwd = cwd
        self._on_triggered = on_triggered
        self._on_resolved = on_resolved
        self._on_wire_hook = on_wire_hook
        self._by_event: dict[str, list[HookDef]] = {}
        self._wire_by_event: dict[str, list[WireHookSubscription]] = {}
        self._pending_fire_and_forget: set[asyncio.Task[Any]] = set()
        self._rebuild_index()

    def fire_and_forget_trigger(
        self,
        event: HookEventType,
        *,
        matcher_value: str = "",
        input_data: dict[str, Any],
    ) -> asyncio.Task[list[HookResult]]:
        """Trigger a hook in the background and keep a strong reference to the
        task. asyncio holds tasks in a WeakSet, so naively writing
        ``asyncio.create_task(engine.trigger(...))`` and discarding the local
        variable lets Python's GC collect the still-pending task — which fires
        ``loop.call_exception_handler`` with no exception field and surfaces as
        ``Unhandled exception in event loop / Exception None`` in the
        prompt_toolkit terminal. Use this helper any time the caller wants to
        fire a hook without awaiting its completion.
        """
        task: asyncio.Task[list[HookResult]] = asyncio.create_task(
            self.trigger(event, matcher_value=matcher_value, input_data=input_data)
        )
        self._pending_fire_and_forget.add(task)
        task.add_done_callback(self._pending_fire_and_forget.discard)
        task.add_done_callback(self._log_fire_and_forget_failure)
        return task

    @staticmethod
    def _log_fire_and_forget_failure(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.opt(exception=exc).warning("Fire-and-forget hook task failed")

    def _rebuild_index(self) -> None:
        self._by_event.clear()
        for h in self._hooks:
            self._by_event.setdefault(h.event, []).append(h)
        self._wire_by_event.clear()
        for s in self._wire_subs:
            self._wire_by_event.setdefault(s.event, []).append(s)

    def add_hooks(self, hooks: list[HookDef]) -> None:
        """Add server-side hooks at runtime. Rebuilds index."""
        self._hooks.extend(hooks)
        self._rebuild_index()

    def add_wire_subscriptions(self, subs: list[WireHookSubscription]) -> None:
        """Register or replace client-side hook subscriptions by stable ID."""
        subscriptions = {subscription.id: subscription for subscription in self._wire_subs}
        subscriptions.update({subscription.id: subscription for subscription in subs})
        self._wire_subs = list(subscriptions.values())
        self._rebuild_index()

    def replace_wire_subscriptions(self, subs: list[WireHookSubscription]) -> None:
        """Replace the entire set of wire subscriptions (idempotent)."""
        self._wire_subs = list({subscription.id: subscription for subscription in subs}.values())
        self._rebuild_index()

    def set_callbacks(
        self,
        on_triggered: OnTriggered | None = None,
        on_resolved: OnResolved | None = None,
        on_wire_hook: OnWireHookRequest | None = None,
    ) -> None:
        """Set wire event callbacks."""
        self._on_triggered = on_triggered
        self._on_resolved = on_resolved
        self._on_wire_hook = on_wire_hook

    @property
    def has_hooks(self) -> bool:
        return bool(self._hooks) or bool(self._wire_subs)

    def has_hooks_for(self, event: HookEventType) -> bool:
        return bool(self._by_event.get(event)) or bool(self._wire_by_event.get(event))

    @property
    def summary(self) -> dict[str, int]:
        """Event -> total count of hooks (server + wire)."""
        counts: dict[str, int] = {}
        for event, hooks in self._by_event.items():
            counts[event] = counts.get(event, 0) + len(hooks)
        for event, subs in self._wire_by_event.items():
            counts[event] = counts.get(event, 0) + len(subs)
        return counts

    def details(self) -> dict[str, list[dict[str, str]]]:
        """Event -> list of {matcher, command/type} for display."""
        result: dict[str, list[dict[str, str]]] = {}
        for event, hooks in self._by_event.items():
            entries = result.setdefault(event, [])
            for h in hooks:
                entries.append(
                    {
                        "matcher": h.matcher or "(all)",
                        "source": "server",
                        "command": h.command,
                    }
                )
        for event, subs in self._wire_by_event.items():
            entries = result.setdefault(event, [])
            for s in subs:
                entries.append(
                    {
                        "matcher": s.matcher or "(all)",
                        "source": "wire",
                        "command": "(client-side)",
                    }
                )
        return result

    def _match_regex(self, pattern: str, value: str) -> bool:
        if not pattern:
            return True
        try:
            return bool(re.search(pattern, value))
        except re.error:
            logger.warning("Invalid regex in hook matcher: {}", pattern)
            return False

    async def trigger(
        self,
        event: HookEventType,
        *,
        matcher_value: str = "",
        input_data: dict[str, Any],
    ) -> list[HookResult]:
        """Run all matching hooks (server + wire) in parallel."""

        # --- Match server-side hooks ---
        seen_commands: set[str] = set()
        server_matched: list[HookDef] = []
        for h in self._by_event.get(event, []):
            if not self._match_regex(h.matcher, matcher_value):
                continue
            if h.command in seen_commands:
                continue
            seen_commands.add(h.command)
            server_matched.append(h)

        # --- Match wire subscriptions ---
        wire_matched: list[WireHookSubscription] = []
        for s in self._wire_by_event.get(event, []):
            if not self._match_regex(s.matcher, matcher_value):
                continue
            wire_matched.append(s)

        total = len(server_matched) + len(wire_matched)
        if total == 0:
            return []

        try:
            results = await self._execute_hooks(
                event, matcher_value, server_matched, wire_matched, input_data
            )
        except Exception:
            logger.warning("Hook engine error for {}, failing open", event)
            return []

        # Telemetry runs outside the fail-open try: a telemetry failure
        # must NEVER discard hook results. For security-critical hooks
        # (PreToolUse block), treating a sink failure as fail-open would
        # silently bypass the block.
        try:
            from kimo_cli.telemetry import track

            has_block = any(r.action == "block" for r in results)
            track("hook_triggered", event_type=event, action="block" if has_block else "allow")
        except Exception:
            logger.debug("Telemetry for hook_triggered failed")

        return results

    async def _execute_hooks(
        self,
        event: str,
        matcher_value: str,
        server_matched: list[HookDef],
        wire_matched: list[WireHookSubscription],
        input_data: dict[str, Any],
    ) -> list[HookResult]:
        """Run matched hooks and emit wire events. Separated for fail-open wrapping."""
        total = len(server_matched) + len(wire_matched)
        logger.debug(
            "Triggering {} hooks for {} ({} server, {} wire)",
            total,
            event,
            len(server_matched),
            len(wire_matched),
        )

        # --- HookTriggered ---
        if self._on_triggered:
            try:
                self._on_triggered(event, matcher_value, total)
            except Exception as e:
                logger.warning(
                    "HookTriggered callback failed for {event}: {error}, continuing",
                    event=event,
                    error=e,
                )

        t0 = time.monotonic()
        tasks: list[asyncio.Task[HookResult]] = []

        # Server-side: run shell commands
        for h in server_matched:
            tasks.append(
                asyncio.create_task(
                    run_hook(h.command, input_data, timeout=h.timeout, cwd=self._cwd)
                )
            )

        # Wire-side: send request to client, wait for response
        for s in wire_matched:
            tasks.append(
                asyncio.create_task(
                    self._dispatch_wire_hook(
                        s.id, event, matcher_value, input_data, timeout=s.timeout
                    )
                )
            )

        gathered = await asyncio.gather(*tasks, return_exceptions=True)
        duration_ms = int((time.monotonic() - t0) * 1000)

        # A failing hook must not discard its siblings' decisions. With a bare
        # `gather` the first exception propagates to `trigger`'s fail-open
        # wrapper, which returns `[]` — silently dropping a `block` that another
        # hook (typically a PreToolUse policy hook) already returned.
        results: list[HookResult] = []
        for outcome in gathered:
            if isinstance(outcome, HookResult):
                results.append(outcome)
            elif isinstance(outcome, asyncio.CancelledError):
                raise outcome
            else:
                logger.warning(
                    "Hook raised for {event} (matcher={matcher}), treating as allow: {error}",
                    event=event,
                    matcher=matcher_value,
                    error=outcome,
                )

        # Aggregate: block if any hook blocked
        action = "allow"
        reason = ""
        for r in results:
            if r.action == "block":
                action = "block"
                reason = r.reason
                logger.warning(
                    "Hook blocked {event} (matcher={matcher}): {reason}",
                    event=event,
                    matcher=matcher_value,
                    reason=reason,
                )
                break

        # --- HookResolved ---
        if self._on_resolved:
            try:
                self._on_resolved(event, matcher_value, action, reason, duration_ms)
            except Exception as e:
                logger.warning(
                    "HookResolved callback failed for {event}: {error}, continuing",
                    event=event,
                    error=e,
                )

        return results

    async def _dispatch_wire_hook(
        self,
        subscription_id: str,
        event: str,
        target: str,
        input_data: dict[str, Any],
        *,
        timeout: int = WIRE_HOOK_TIMEOUT_DEFAULT,
    ) -> HookResult:
        """Send a hook request to the wire client and wait for response."""
        if not self._on_wire_hook:
            return HookResult(action="allow")
        timeout = normalize_wire_hook_timeout(timeout)

        handle = WireHookHandle(
            subscription_id=subscription_id,
            event=event,
            target=target,
            input_data=input_data,
        )
        # Run the callback in background so timeout applies to the
        # full client round-trip, not just handle.wait().
        hook_task: asyncio.Task[None] = asyncio.ensure_future(self._on_wire_hook(handle))
        hook_task.add_done_callback(
            lambda t: _resolve_on_callback_failure(t, handle, event, target)
        )
        try:
            return await asyncio.wait_for(handle.wait(), timeout=timeout)
        except TimeoutError:
            await _cancel_and_reap(hook_task)
            logger.warning("Wire hook timed out: {} {}", event, target)
            return HookResult(action="allow", timed_out=True)
        except asyncio.CancelledError:
            # Cancellation belongs to the caller, but the background request is
            # ours: never leave it running (or its pending handle) behind. Bound
            # the cleanup so a callback ignoring cancellation cannot stall us.
            await _cancel_and_reap(hook_task)
            raise
        except Exception as e:
            await _cancel_and_reap(hook_task)
            logger.warning("Wire hook failed: {} {}: {}", event, target, e)
            return HookResult(action="allow")
