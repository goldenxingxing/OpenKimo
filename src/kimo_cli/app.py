from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import sys
import time
import warnings
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import kaos
from kaos.path import KaosPath
from pydantic import SecretStr

from kimo_cli.agentspec import DEFAULT_AGENT_FILE
from kimo_cli.auth.oauth import OAuthManager, get_device_id
from kimo_cli.background.models import is_terminal_status
from kimo_cli.cli import InputFormat, OutputFormat
from kimo_cli.config import Config, LLMModel, LLMProvider, load_config
from kimo_cli.constant import VERSION
from kimo_cli.exception import ConfigError
from kimo_cli.llm import augment_provider_with_env_vars, create_llm, model_display_name
from kimo_cli.session import Session
from kimo_cli.session_lease import SessionLease
from kimo_cli.share import get_share_dir
from kimo_cli.soul import RunCancelled, run_soul
from kimo_cli.soul.agent import Runtime, load_agent
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.utils.envvar import get_env_bool
from kimo_cli.utils.logging import logger, open_original_stderr, redirect_stderr_to_logger
from kimo_cli.utils.path import shorten_home
from kimo_cli.wiki.context import refresh_wiki_prompt_block
from kimo_cli.wire import Wire, WireUISide
from kimo_cli.wire.types import ApprovalRequest, ApprovalResponse, ContentPart, WireMessage

if TYPE_CHECKING:
    from fastmcp.mcp_config import MCPConfig


def _patch_session_id(record: dict[str, Any]) -> None:
    """Inject the current session ID (from ContextVar) into log records."""
    try:
        from kimo_cli.soul.toolset import get_session_id

        sid = get_session_id()
        record["extra"]["sid"] = sid if sid else ""
    except Exception:
        record["extra"].setdefault("sid", "")


def enable_logging(
    debug: bool = False, *, verbose: bool = False, redirect_stderr: bool = True
) -> None:
    # NOTE: stderr redirection is implemented by swapping the process-level fd=2 (dup2).
    # That can hide Click/Typer error output during CLI startup, so some entrypoints delay
    # installing it until after critical initialization succeeds.
    logger.remove()  # Remove default stderr handler
    logger.enable("kimo_cli")
    if debug:
        logger.enable("kosong")
    if debug:
        level = "TRACE"
    elif verbose:
        level = "DEBUG"
    else:
        level = "INFO"
    logger.add(
        get_share_dir() / "logs" / "kimo.log",
        # FIXME: configure level for different modules
        level=level,
        format=(
            "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
            "{name}:{function}:{line} | {extra[sid]} - {message}"
        ),
        rotation="06:00",
        retention="10 days",
    )
    logger.configure(extra={"sid": ""}, patcher=_patch_session_id)
    if redirect_stderr:
        redirect_stderr_to_logger()


def _write_original_stderr(text: str) -> None:
    """Write a user-facing notice to the terminal even if ``fd=2`` has been
    redirected into the logger by ``redirect_stderr_to_logger``.

    Falls back to ``sys.stderr`` when no redirector is installed (tests,
    early-startup code paths), matching the semantics of ``_emit_fatal_error``
    in ``cli/__init__.py``.
    """
    with open_original_stderr() as stream:
        if stream is not None:
            stream.write(text.encode("utf-8", errors="replace"))
            stream.flush()
            return
    sys.stderr.write(text)


async def _refresh_managed_models_silent(config: Config) -> None:
    from kimo_cli.auth.platforms import refresh_managed_models

    try:
        await refresh_managed_models(config)
    except Exception as exc:
        logger.warning("Background managed-model refresh failed: {error}", error=exc)


def _cleanup_stale_foreground_subagents(runtime: Runtime) -> None:
    subagent_store = getattr(runtime, "subagent_store", None)
    if subagent_store is None:
        return

    stale_agent_ids = [
        record.agent_id
        for record in subagent_store.list_instances()
        if record.status == "running_foreground"
    ]
    for agent_id in stale_agent_ids:
        logger.warning(
            "Marking stale foreground subagent instance as failed during startup: {agent_id}",
            agent_id=agent_id,
        )
        subagent_store.update_instance(agent_id, status="failed")


async def _close_toolset_resource(toolset: Any) -> None:
    """Clean up a partially or fully created toolset (MCP clients + loading task).

    ``Runtime.close()`` knows about the Wiki only, so an app instance that
    fails to finish starting (or is closed on its own) must release the
    toolset here or the MCP transports and the background MCP loading task
    outlive it.
    """
    cleanup = getattr(toolset, "cleanup", None)
    if cleanup is None:
        return
    try:
        result = cleanup()
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.warning("Error during toolset cleanup", exc_info=True)


async def _close_runtime_resource(runtime: object) -> None:
    close = getattr(runtime, "close", None)
    if close is None:
        return
    result = close()
    if inspect.isawaitable(result):
        await result


async def _await_startup_step(
    awaitable: Any,
    *,
    runtime: Runtime,
    background_task: asyncio.Task[None] | None,
) -> Any:
    try:
        return await awaitable
    except BaseException:
        await _abort_startup(runtime, background_task)
        raise


async def _run_startup_step(
    callback: Callable[[], Any],
    *,
    runtime: Runtime,
    background_task: asyncio.Task[None] | None,
) -> Any:
    try:
        return callback()
    except BaseException:
        await _abort_startup(runtime, background_task)
        raise


async def _deliver_approval_answer(
    request: ApprovalRequest,
    *,
    resolve: Callable[..., object],
    untrack: Callable[[], None],
) -> None:
    """Await one approval answer, deliver it, and untrack it when finished.

    Nothing awaits the task running this. An escaping exception therefore only
    produced asyncio's "Task exception was never retrieved" warning, and the
    old ``finally`` untracked the request before the task was reaped, so a
    bridge that died before delivering looked the same as a completed one.
    Failures are logged with the request id, and untracking happens only once
    the work has really finished (or the task was cancelled at teardown).
    """
    try:
        response = await request.wait()
        resolve(request.id, response, feedback=request.feedback)
    except asyncio.CancelledError:
        untrack()
        raise
    except Exception:
        logger.warning(
            "Approval bridge failed for request {rid}; the answer was not delivered",
            rid=request.id,
            exc_info=True,
        )
        untrack()
        return
    untrack()


async def _abort_startup(
    runtime: Runtime,
    background_task: asyncio.Task[None] | None,
) -> None:
    if background_task is not None and not background_task.done():
        background_task.cancel()
        # Reap it: the refresh does network/OAuth work and writes config.toml,
        # so it must not still be unwinding once the runtime is closed.
        # gather(return_exceptions=True) absorbs the task's own CancelledError
        # without swallowing cancellation of this cleanup.
        await asyncio.gather(background_task, return_exceptions=True)
    # The toolset (MCP clients + background MCP loading) is created by
    # load_agent and is not owned by Runtime; release it before the runtime.
    toolset = getattr(runtime, "startup_toolset", None)
    setattr(runtime, "startup_toolset", None)  # noqa: B010 - not a declared field
    await _close_toolset_resource(toolset)
    try:
        await _close_runtime_resource(runtime)
    except Exception:
        logger.exception("Runtime cleanup failed during startup abort")


class KimoCLI:
    @staticmethod
    async def create(
        session: Session,
        *,
        # Basic configuration
        config: Config | Path | None = None,
        model_name: str | None = None,
        thinking: bool | None = None,
        # Run mode
        yolo: bool = False,
        afk: bool = False,
        runtime_afk: bool = False,
        plan_mode: bool = False,
        resumed: bool = False,
        ui_mode: str = "shell",
        # Extensions
        agent_file: Path | None = None,
        mcp_configs: list[MCPConfig] | list[dict[str, Any]] | None = None,
        skills_dirs: list[KaosPath] | None = None,
        # Loop control
        max_steps_per_turn: int | None = None,
        max_retries_per_step: int | None = None,
        max_ralph_iterations: int | None = None,
        session_lease: SessionLease | None = None,
        startup_progress: Callable[[str], None] | None = None,
        defer_mcp_loading: bool = False,
    ) -> KimoCLI:
        """
        Create a KimoCLI instance.

        Args:
            session (Session): A session created by `Session.create` or `Session.continue_`.
            config (Config | Path | None, optional): Configuration to use, or path to config file.
                Defaults to None.
            model_name (str | None, optional): Name of the model to use. Defaults to None.
            thinking (bool | None, optional): Whether to enable thinking mode. Defaults to None.
            yolo (bool, optional): Approve all actions without confirmation. Defaults to False.
            afk (bool, optional): Invocation-level away-from-keyboard mode (no user is present
                to answer questions or approve actions). Implies auto-approve. Defaults to False.
            runtime_afk (bool, optional): Internal invocation-only afk overlay, used by print mode
                so it stays non-interactive without changing persisted session afk. Defaults to
                False.
            agent_file (Path | None, optional): Path to the agent file. Defaults to None.
            mcp_configs (list[MCPConfig | dict[str, Any]] | None, optional): MCP configs to load
                MCP tools from. Defaults to None.
            skills_dirs (list[KaosPath] | None, optional): Custom skills directories that
                override default user/project discovery. Defaults to None.
            max_steps_per_turn (int | None, optional): Maximum number of steps in one turn.
                Defaults to None.
            max_retries_per_step (int | None, optional): Maximum number of retries in one step.
                Defaults to None.
            max_ralph_iterations (int | None, optional): Extra iterations after the first turn in
                Ralph mode. Defaults to None.
            startup_progress (Callable[[str], None] | None, optional): Progress callback used by
                interactive startup UI. Defaults to None.
            defer_mcp_loading (bool, optional): Defer MCP startup until the interactive shell is
                ready. Defaults to False.

        Raises:
            FileNotFoundError: When the agent file is not found.
            ConfigError(KimoCLIException, ValueError): When the configuration is invalid.
            AgentSpecError(KimoCLIException, ValueError): When the agent specification is invalid.
            SystemPromptTemplateError(KimoCLIException, ValueError): When the system prompt
                template is invalid.
            InvalidToolError(KimoCLIException, ValueError): When any tool cannot be loaded.
            MCPConfigError(KimoCLIException, ValueError): When any MCP configuration is invalid.
            MCPRuntimeError(KimoCLIException, RuntimeError): When any MCP server cannot be
                connected.
        """
        _create_t0 = time.monotonic()
        _phase_timings_ms: dict[str, int] = {}

        if startup_progress is not None:
            startup_progress("Loading configuration...")

        _phase_t = time.monotonic()
        config = config if isinstance(config, Config) else load_config(config)
        _phase_timings_ms["config_ms"] = int((time.monotonic() - _phase_t) * 1000)
        if max_steps_per_turn is not None:
            config.loop_control.max_steps_per_turn = max_steps_per_turn
        if max_retries_per_step is not None:
            config.loop_control.max_retries_per_step = max_retries_per_step
        if max_ralph_iterations is not None:
            config.loop_control.max_ralph_iterations = max_ralph_iterations
        logger.info("Loaded config: {config}", config=config)

        _phase_t = time.monotonic()
        oauth = OAuthManager(config)

        bg_refresh_task = asyncio.create_task(_refresh_managed_models_silent(config))

        runtime: Runtime | None = None
        try:
            model: LLMModel | None = None
            provider: LLMProvider | None = None

            if model_name and model_name not in config.models:
                available = ", ".join(sorted(config.models)) or "(none configured)"
                raise ConfigError(
                    f"Model '{model_name}' not found in configuration. "
                    f"Available models: {available}"
                )

            # try to use config file
            if not model_name and config.default_model:
                # no --model specified && default model is set in config
                model = config.models[config.default_model]
                provider = config.providers[model.provider]
            if model_name and model_name in config.models:
                # --model specified && model is set in config
                model = config.models[model_name]
                provider = config.providers[model.provider]

            if not model:
                model = LLMModel(provider="", model="", max_context_size=1_000_000)
                provider = LLMProvider(type="openai_legacy", base_url="", api_key=SecretStr(""))

            # try overwrite with environment variables
            assert provider is not None
            assert model is not None
            env_overrides = augment_provider_with_env_vars(provider, model)

            # determine thinking mode
            thinking = config.default_thinking if thinking is None else thinking

            # determine yolo mode
            yolo = yolo if yolo else config.default_yolo

            # determine plan mode (only for new sessions, not restored)
            if not resumed:
                plan_mode = plan_mode if plan_mode else config.default_plan_mode

            llm = create_llm(
                provider,
                model,
                thinking=thinking,
                session_id=session.id,
                oauth=oauth,
            )
            if llm is not None:
                logger.info("Using LLM provider: {provider}", provider=provider)
                logger.info("Using LLM model: {model}", model=model)
                logger.info("Thinking mode: {thinking}", thinking=thinking)

            if startup_progress is not None:
                startup_progress("Scanning workspace...")

            runtime = await Runtime.create(
                config,
                oauth,
                llm,
                session,
                yolo,
                afk=afk,
                runtime_afk=runtime_afk,
                skills_dirs=skills_dirs,
            )
        except BaseException:
            if runtime is not None:
                await _abort_startup(runtime, bg_refresh_task)
            if not bg_refresh_task.done():
                bg_refresh_task.cancel()
            with contextlib.suppress(BaseException):
                await bg_refresh_task
            raise
        assert runtime is not None

        def _initialize_runtime_state() -> None:
            runtime.ui_mode = ui_mode
            runtime.resumed = resumed
            runtime.notifications.recover()
            runtime.background_tasks.reconcile()
            _cleanup_stale_foreground_subagents(runtime)

        await _run_startup_step(
            _initialize_runtime_state,
            runtime=runtime,
            background_task=bg_refresh_task,
        )
        _phase_timings_ms["init_ms"] = int((time.monotonic() - _phase_t) * 1000)

        # Refresh plugin configs with fresh credentials (e.g. OAuth tokens)
        try:
            from kimo_cli.plugin.manager import (
                collect_host_values,
                get_plugins_dir,
                refresh_plugin_configs,
            )

            host_values = collect_host_values(config, oauth)
            if host_values.get("api_key"):
                refresh_plugin_configs(get_plugins_dir(), host_values)
        except Exception:
            logger.debug("Failed to refresh plugin configs, skipping")

        if agent_file is None:
            agent_file = DEFAULT_AGENT_FILE
        if startup_progress is not None:
            await _run_startup_step(
                lambda: startup_progress("Loading agent..."),
                runtime=runtime,
                background_task=bg_refresh_task,
            )

        _phase_t = time.monotonic()
        agent = await _await_startup_step(
            load_agent(
                agent_file,
                runtime,
                mcp_configs=mcp_configs or [],
                start_mcp_loading=not defer_mcp_loading,
            ),
            runtime=runtime,
            background_task=bg_refresh_task,
        )
        # load_agent starts the background MCP loading; keep the toolset
        # reachable from the abort path so a later startup failure does not
        # leak its MCP clients and loading task.
        setattr(runtime, "startup_toolset", getattr(agent, "toolset", None))  # noqa: B010
        _phase_timings_ms["mcp_ms"] = int((time.monotonic() - _phase_t) * 1000)

        if startup_progress is not None:
            await _run_startup_step(
                lambda: startup_progress("Restoring conversation..."),
                runtime=runtime,
                background_task=bg_refresh_task,
            )
        context = await _run_startup_step(
            lambda: Context(session.context_file, lease=session_lease),
            runtime=runtime,
            background_task=bg_refresh_task,
        )
        await _await_startup_step(
            context.restore(),
            runtime=runtime,
            background_task=bg_refresh_task,
        )

        if context.system_prompt is not None:
            refreshed_prompt = await _run_startup_step(
                lambda: refresh_wiki_prompt_block(
                    context.system_prompt or "",
                    getattr(runtime.builtin_args, "KIMO_WIKI_CONTEXT", ""),
                ),
                runtime=runtime,
                background_task=bg_refresh_task,
            )
            if refreshed_prompt != context.system_prompt:
                await _await_startup_step(
                    context.replace_system_prompt(refreshed_prompt),
                    runtime=runtime,
                    background_task=bg_refresh_task,
                )
            agent = await _run_startup_step(
                lambda: dataclasses.replace(agent, system_prompt=refreshed_prompt),
                runtime=runtime,
                background_task=bg_refresh_task,
            )
        else:
            await _await_startup_step(
                context.write_system_prompt(agent.system_prompt),
                runtime=runtime,
                background_task=bg_refresh_task,
            )

        soul = await _run_startup_step(
            lambda: KimoSoul(agent, context=context),
            runtime=runtime,
            background_task=bg_refresh_task,
        )

        # Activate plan mode if requested (for new sessions or --plan flag)
        if plan_mode and not soul.plan_mode:
            await _await_startup_step(
                soul.set_plan_mode_from_manual(True),
                runtime=runtime,
                background_task=bg_refresh_task,
            )
        elif plan_mode and soul.plan_mode:
            # Already in plan mode from restored session, trigger activation reminder
            await _run_startup_step(
                soul.schedule_plan_activation_reminder,
                runtime=runtime,
                background_task=bg_refresh_task,
            )

        def _initialize_hooks() -> None:
            from kimo_cli.hooks.engine import HookEngine

            hook_engine = HookEngine(config.hooks, cwd=str(session.work_dir))
            soul.set_hook_engine(hook_engine)
            runtime.hook_engine = hook_engine

        await _run_startup_step(
            _initialize_hooks,
            runtime=runtime,
            background_task=bg_refresh_task,
        )

        def _finish_startup() -> KimoCLI:
            # --- Initialize telemetry ---
            from kimo_cli.telemetry import attach_sink, set_context
            from kimo_cli.telemetry import disable as disable_telemetry

            telemetry_disabled = not config.telemetry or get_env_bool("KIMO_DISABLE_TELEMETRY")
            if telemetry_disabled:
                disable_telemetry()
            else:
                device_id = get_device_id()
                set_context(device_id=device_id, session_id=session.id)
                from kimo_cli.telemetry.sink import EventSink
                from kimo_cli.telemetry.transport import AsyncTransport

                def _get_token() -> str | None:
                    # OAuth token retrieval removed: the kimo-code platform is
                    # no longer supported after the Moonshot decoupling.
                    return None

                transport = AsyncTransport(device_id=device_id, get_access_token=_get_token)
                sink = EventSink(
                    transport,
                    version=VERSION,
                    model=model.model if model else "",
                    ui_mode=ui_mode,
                )
                attach_sink(sink)

            from kimo_cli.telemetry import track, track_session_started_once
            from kimo_cli.telemetry.crash import install_asyncio_handler, set_phase

            # App init finished — enter runtime phase and hook asyncio crashes.
            install_asyncio_handler()
            set_phase("runtime")

            if ui_mode != "wire":
                track_session_started_once(ui_mode=ui_mode, resumed=resumed)
            track(
                "started",
                resumed=resumed,
                yolo=runtime.approval.is_yolo(),
                afk=runtime.approval.is_afk(),
            )
            track(
                "startup_perf",
                duration_ms=int((time.monotonic() - _create_t0) * 1000),
                config_ms=_phase_timings_ms.get("config_ms", 0),
                init_ms=_phase_timings_ms.get("init_ms", 0),
                mcp_ms=_phase_timings_ms.get("mcp_ms", 0),
            )

            return KimoCLI(soul, runtime, env_overrides, bg_refresh_task)

        return await _run_startup_step(
            _finish_startup,
            runtime=runtime,
            background_task=bg_refresh_task,
        )

    def __init__(
        self,
        _soul: KimoSoul,
        _runtime: Runtime,
        _env_overrides: dict[str, str],
        _bg_refresh_task: asyncio.Task[None] | None = None,
    ) -> None:
        self._soul = _soul
        self._runtime = _runtime
        self._env_overrides = _env_overrides
        self._bg_refresh_task = _bg_refresh_task

    @property
    def soul(self) -> KimoSoul:
        """Get the KimoSoul instance."""
        return self._soul

    @property
    def session(self) -> Session:
        """Get the Session instance."""
        return self._runtime.session

    async def close(self) -> None:
        """Release resources owned by this app instance.

        Idempotent: cancels and reaps the managed-model refresh task, cleans
        up the MCP toolset and closes the runtime, so callers that only hold
        a ``KimoCLI`` (ACP sessions, IM runners) do not accumulate leaked MCP
        clients, transports and background tasks.
        """
        task = self._bg_refresh_task
        if task is not None and not task.done():
            task.cancel()
            # Absorbs the task's own CancelledError while still propagating
            # cancellation of the caller.
            await asyncio.gather(task, return_exceptions=True)

        # The toolset (MCP clients + background MCP loading) is started by
        # load_agent on startup; cancel and reap it before closing the runtime.
        agent = getattr(self._soul, "agent", None)
        await _close_toolset_resource(getattr(agent, "toolset", None))
        await _close_runtime_resource(self._runtime)

    async def shutdown_background_tasks(self) -> None:
        """Kill active background tasks on exit, unless keep_alive_on_exit is configured.

        Prints a stderr notice naming each task so the user knows what is being
        terminated, waits out the configured kill grace period so SIGTERM can
        take effect, then reconciles and reports any workers that ignored the
        signal.

        This runs on the CLI's hard-shutdown path, so every failure mode must
        be contained: disk IO errors from ``list_tasks`` / ``reconcile`` or
        store corruption must not propagate and replace the real exit code
        with a traceback.
        """
        # Cancel the startup managed-model refresh task, clean up the MCP
        # toolset and close the runtime — all idempotent, so repeated calls
        # (and a close() the caller already ran) stay safe.
        try:
            await self.close()
        except Exception:
            logger.warning("Error during runtime cleanup; continuing exit", exc_info=True)

        bg_config = self._runtime.config.background
        if bg_config.keep_alive_on_exit:
            return

        try:
            manager = self._runtime.background_tasks
            active_views = [
                v
                for v in manager.list_tasks(status=None, limit=None)
                if not is_terminal_status(v.runtime.status)
            ]
            if not active_views:
                return

            # Split by whether the task has already been kill-requested (e.g.
            # by the ``--print`` timeout path which ran immediately before
            # this shutdown).  For those:
            #   - don't re-announce on stderr (user saw the timeout notice)
            #   - don't re-kill with a generic reason, which would overwrite
            #     the more specific ``kill_reason`` on disk
            # We still reconcile + grace-wait for them so they reach terminal
            # status before the process exits.
            fresh_targets = [v for v in active_views if v.control.kill_requested_at is None]

            if fresh_targets:
                # Build and emit the kill notice via ``open_original_stderr``
                # — ``sys.stderr.write`` alone would silently land in
                # ``kimo.log`` because ``redirect_stderr_to_logger`` has
                # replaced fd=2 with a pipe into the logger by this point.
                lines = [f"\u26a0  Killing {len(fresh_targets)} background tasks:\n"]
                for view in fresh_targets:
                    description = view.spec.description or ""
                    if len(description) > 60:
                        description = description[:57] + "..."
                    lines.append(f"  {view.spec.id}  {description}\n")
                _write_original_stderr("".join(lines))

                killed: list[str] = []
                for view in fresh_targets:
                    try:
                        manager.kill(view.spec.id, reason="CLI session ended")
                        killed.append(view.spec.id)
                    except Exception:
                        logger.exception(
                            "Failed to kill task {task_id} during shutdown",
                            task_id=view.spec.id,
                        )
                if killed:
                    logger.info(
                        "Stopped {n} background task(s) on exit: {ids}",
                        n=len(killed),
                        ids=killed,
                    )

            await asyncio.sleep(bg_config.kill_grace_period_ms / 1000)
            manager.reconcile()
            survivors = [
                v
                for v in manager.list_tasks(status=None, limit=None)
                if not is_terminal_status(v.runtime.status)
            ]
            if survivors:
                # Distinguish "worker is mid-shutdown" (kill request on record,
                # SIGTERM delivered, worker just hasn't written terminal state
                # yet) from a genuine leak (never got kill-requested, i.e.
                # ``manager.kill`` raised).  Without this split, users saw
                # ``killed N`` from the --print timeout path immediately
                # followed by ``(N tasks still alive)`` here — a direct
                # semantic contradiction.
                terminating = [s for s in survivors if s.control.kill_requested_at is not None]
                leaking = [s for s in survivors if s.control.kill_requested_at is None]
                # Report leaks first — ``stop request failed`` is strictly
                # more severe than ``still terminating`` (the latter will
                # resolve on its own once the worker writes terminal state).
                if leaking:
                    _write_original_stderr(
                        f"  ({len(leaking)} tasks still running; stop request failed)\n"
                    )
                if terminating:
                    _write_original_stderr(f"  ({len(terminating)} tasks still terminating)\n")
        except Exception:
            logger.warning("Error during background task shutdown; continuing exit", exc_info=True)

    async def await_bg_tasks_shutdown(self, timeout: float = 2.0) -> None:
        """Await completion of the model-refresh background task after cancellation."""
        task = self._bg_refresh_task
        if task is None or task.done():
            return
        # asyncio.wait does not re-raise the task's own CancelledError (it is
        # cancelled by shutdown_background_tasks before this runs) and does
        # not swallow cancellation of the caller, unlike wait_for(shield()).
        await asyncio.wait({task}, timeout=timeout)

    @contextlib.asynccontextmanager
    async def _env(self) -> AsyncGenerator[None]:
        original_cwd = KaosPath.cwd()
        with warnings.catch_warnings():
            # dateparser (imported lazily through the LLM stack) warns on import;
            # scope the filter to it and restore the process filters on exit.
            warnings.filterwarnings(
                "ignore",
                category=DeprecationWarning,
                module=r"dateparser(\.|$)",
            )
            await kaos.chdir(self._runtime.session.work_dir)
            try:
                async with self._runtime.oauth.refreshing(self._runtime):
                    yield
            finally:
                await kaos.chdir(original_cwd)

    async def run(
        self,
        user_input: str | list[ContentPart],
        cancel_event: asyncio.Event,
        merge_wire_messages: bool = False,
    ) -> AsyncGenerator[WireMessage]:
        """
        Run the OpenKimo instance without any UI and yield Wire messages directly.

        Args:
            user_input (str | list[ContentPart]): The user input to the agent.
            cancel_event (asyncio.Event): An event to cancel the run.
            merge_wire_messages (bool): Whether to merge Wire messages as much as possible.

        Yields:
            WireMessage: The Wire messages from the `KimoSoul`.

        Raises:
            LLMNotSet: When the LLM is not set.
            LLMNotSupported: When the LLM does not have required capabilities.
            ChatProviderError: When the LLM provider returns an error.
            MaxStepsReached: When the maximum number of steps is reached.
            RunCancelled: When the run is cancelled by the cancel event.
        """
        async with self._env():
            wire_future = asyncio.Future[WireUISide]()
            stop_ui_loop = asyncio.Event()
            approval_bridge_tasks: dict[str, asyncio.Task[None]] = {}
            forwarded_approval_requests: dict[str, ApprovalRequest] = {}

            def _untrack_approval(request_id: str) -> None:
                approval_bridge_tasks.pop(request_id, None)
                forwarded_approval_requests.pop(request_id, None)

            async def _bridge_approval_request(request: ApprovalRequest) -> None:
                approval_runtime = self._runtime.approval_runtime
                assert approval_runtime is not None
                await _deliver_approval_answer(
                    request,
                    resolve=approval_runtime.resolve,
                    untrack=lambda: _untrack_approval(request.id),
                )

            def _forward_approval_request(wire: Wire, request: ApprovalRequest) -> None:
                if request.id in forwarded_approval_requests:
                    return
                forwarded_approval_requests[request.id] = request
                if request.id not in approval_bridge_tasks:
                    approval_bridge_tasks[request.id] = asyncio.create_task(
                        _bridge_approval_request(request)
                    )
                wire.soul_side.send(request)

            async def _ui_loop_fn(wire: Wire) -> None:
                wire_future.set_result(wire.ui_side(merge=merge_wire_messages))
                assert self._runtime.root_wire_hub is not None
                assert self._runtime.approval_runtime is not None
                root_hub_queue = self._runtime.root_wire_hub.subscribe()
                stop_task = asyncio.create_task(stop_ui_loop.wait())
                queue_task = asyncio.create_task(root_hub_queue.get())
                try:
                    for pending in self._runtime.approval_runtime.list_pending():
                        _forward_approval_request(
                            wire,
                            ApprovalRequest(
                                id=pending.id,
                                tool_call_id=pending.tool_call_id,
                                sender=pending.sender,
                                action=pending.action,
                                description=pending.description,
                                display=pending.display,
                                source_kind=pending.source.kind,
                                source_id=pending.source.id,
                                agent_id=pending.source.agent_id,
                                subagent_type=pending.source.subagent_type,
                            ),
                        )
                    while True:
                        done, _ = await asyncio.wait(
                            [stop_task, queue_task],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if stop_task in done:
                            break
                        try:
                            msg = queue_task.result()
                        except QueueShutDown:
                            break
                        match msg:
                            case ApprovalRequest() as request:
                                _forward_approval_request(wire, request)
                                queue_task = asyncio.create_task(root_hub_queue.get())
                                continue
                            case ApprovalResponse() as response:
                                if (
                                    request := forwarded_approval_requests.get(response.request_id)
                                ) and not request.resolved:
                                    request.resolve(response.response, response.feedback)
                            case _:
                                pass
                        wire.soul_side.send(msg)
                        queue_task = asyncio.create_task(root_hub_queue.get())
                finally:
                    stop_task.cancel()
                    queue_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_task
                    with contextlib.suppress(asyncio.CancelledError):
                        await queue_task
                    for task in list(approval_bridge_tasks.values()):
                        task.cancel()
                    for task in list(approval_bridge_tasks.values()):
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                    approval_bridge_tasks.clear()
                    forwarded_approval_requests.clear()
                    assert self._runtime.root_wire_hub is not None
                    self._runtime.root_wire_hub.unsubscribe(root_hub_queue)

            run_cancel_event = asyncio.Event()

            async def _mirror_external_cancel() -> None:
                await cancel_event.wait()
                run_cancel_event.set()

            external_cancel_task = asyncio.create_task(
                _mirror_external_cancel(),
                name="cancel-event-mirror",
            )
            soul_task = asyncio.create_task(
                run_soul(
                    self.soul,
                    user_input,
                    _ui_loop_fn,
                    run_cancel_event,
                    self._runtime.session.wire_file,
                    runtime=self._runtime,
                )
            )

            wire_shut_down = False
            try:
                wire_ui = await wire_future
                while True:
                    msg = await wire_ui.receive()
                    yield msg
            except QueueShutDown:
                wire_shut_down = True
                pass
            finally:
                # stop consuming Wire messages
                stop_ui_loop.set()
                cleanup_cancelled_run = False
                if not wire_shut_down and not soul_task.done() and not cancel_event.is_set():
                    cleanup_cancelled_run = True
                    run_cancel_event.set()
                # wait for the soul task to finish, or raise
                try:
                    await soul_task
                except RunCancelled:
                    if not cleanup_cancelled_run:
                        raise
                finally:
                    external_cancel_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await external_cancel_task

    async def run_shell(
        self, command: str | None = None, *, prefill_text: str | None = None
    ) -> bool:
        """Run the OpenKimo instance with shell UI."""
        from kimo_cli.ui.shell import Shell, WelcomeInfoItem

        welcome_info = [
            WelcomeInfoItem(
                name="Directory", value=str(shorten_home(self._runtime.session.work_dir))
            ),
            WelcomeInfoItem(name="Session", value=self._runtime.session.id),
        ]
        if not self._runtime.llm:
            welcome_info.append(
                WelcomeInfoItem(
                    name="Model",
                    value="not set, send /login to login",
                    level=WelcomeInfoItem.Level.WARN,
                )
            )
        else:
            welcome_info.append(
                WelcomeInfoItem(
                    name="Model",
                    value=model_display_name(
                        self._soul.model_name,
                        self._runtime.llm.model_config if self._runtime.llm else None,
                    ),
                    level=WelcomeInfoItem.Level.INFO,
                )
            )
        async with self._env():
            shell = Shell(self._soul, welcome_info=welcome_info, prefill_text=prefill_text)
            return await shell.run(command)

    async def run_print(
        self,
        input_format: InputFormat,
        output_format: OutputFormat,
        command: str | None = None,
        *,
        final_only: bool = False,
    ) -> int:
        """Run the OpenKimo instance with print UI."""
        from kimo_cli.ui.print import Print

        async with self._env():
            print_ = Print(
                self._soul,
                input_format,
                output_format,
                self._runtime.session.context_file,
                final_only=final_only,
            )
            return await print_.run(command)

    async def run_acp(self) -> None:
        """Run the OpenKimo instance as ACP server."""
        from kimo_cli.ui.acp import ACP

        async with self._env():
            acp = ACP(self._soul)
            await acp.run()

    async def run_wire_stdio(self) -> None:
        """Run the OpenKimo instance as Wire server over stdio."""
        from kimo_cli.wire.server import WireServer

        async with self._env():
            server = WireServer(self._soul)
            await server.serve()
