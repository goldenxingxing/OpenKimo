from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import override

from kosong.tooling import CallableTool2, ToolError, ToolOk, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.background.models import TaskView, is_terminal_status
from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.toolset import get_current_tool_call_or_none
from kimo_cli.subagents.models import AgentLaunchSpec, AgentTypeDefinition
from kimo_cli.tools.utils import load_desc
from kimo_cli.utils.logging import logger

MAX_AGENT_TIMEOUT = 60 * 60  # 1 hour — shared cap for foreground and background.


class Params(BaseModel):
    description: str = Field(
        description="A short (3-5 word) description of the task",
    )
    prompt: str = Field(
        description="The task for the agent to perform",
    )
    subagent_type: str = Field(
        default="coder",
        description="The built-in agent type to use. Defaults to `coder`.",
    )
    model: str | None = Field(
        default=None,
        description=(
            "Optional model override. Selection priority is: this parameter, then the built-in "
            "type default model, then the parent agent's current model."
        ),
    )
    resume: str | None = Field(
        default=None,
        description="Optional agent ID to resume instead of creating a new instance.",
    )
    run_in_background: bool = Field(
        default=False,
        description=(
            "Whether to run the agent in the background. Prefer false unless the task can "
            "continue independently and there is a clear benefit to returning control before "
            "the result is needed."
        ),
    )
    timeout: int | None = Field(
        default=None,
        description=(
            "Timeout in seconds for the agent task. "
            "Foreground: no default timeout (runs until completion), max 3600s (1hr). "
            "Background: no default hard cap — a no-progress watchdog warns after "
            "300s and terminates after 600s without subagent output/wire progress. "
            "Explicit timeout (max 3600s) acts as a hard cap."
        ),
        ge=30,
        le=MAX_AGENT_TIMEOUT,
    )

    @property
    def effective_timeout(self) -> int | None:
        """Return the user-specified timeout, or None to use the system default."""
        return self.timeout


class _LaunchError(Exception):
    def __init__(self, message: str, brief: str) -> None:
        super().__init__(message)
        self.message = message
        self.brief = brief


@dataclass(frozen=True)
class _LaunchedAgentTask:
    view: TaskView
    agent_id: str
    actual_type: str
    resumed: bool


class AgentTool(CallableTool2[Params]):
    name: str = "Agent"
    params: type[Params] = Params

    def __init__(self, runtime: Runtime):
        super().__init__(
            description=load_desc(
                Path(__file__).parent / "description.md",
                {"BUILTIN_AGENT_TYPES_MD": self._builtin_type_lines(runtime)},
            )
        )
        self._runtime = runtime

    @staticmethod
    def _builtin_type_lines(runtime: Runtime) -> str:
        lines: list[str] = []
        for name, type_def in runtime.labor_market.builtin_types.items():
            tool_names = AgentTool._tool_summary(type_def)
            model = type_def.default_model or "inherit"
            suffix = (
                f" When to use: {AgentTool._normalize_summary(type_def.when_to_use)}"
                if type_def.when_to_use
                else ""
            )
            background = "yes" if type_def.supports_background else "no"
            lines.append(
                f"- `{name}`: {type_def.description} "
                f"(Tools: {tool_names}, Model: {model}, Background: {background}).{suffix}"
            )
        return "\n".join(lines)

    @staticmethod
    def _normalize_summary(text: str) -> str:
        return " ".join(text.split())

    @staticmethod
    def _tool_summary(type_def: AgentTypeDefinition) -> str:
        if type_def.tool_policy.mode != "allowlist":
            return "*"
        if not type_def.tool_policy.tools:
            return "(none)"
        return ", ".join(AgentTool._unique_tool_names(type_def.tool_policy.tools))

    @staticmethod
    def _unique_tool_names(tool_paths: tuple[str, ...]) -> list[str]:
        names: list[str] = []
        for path in tool_paths:
            name = path.split(":")[-1]
            if name not in names:
                names.append(name)
        return names

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        # Subagents cannot launch other subagents.
        if self._runtime.role != "root":
            return ToolError(
                message="Subagents cannot launch other subagents.",
                brief="Agent unavailable",
            )

        # Reject non-coder subagent types with model overrides.
        # Built-in types other than "coder" should use their default model.
        # NOTE: this restriction was wrong — explore (and other types) legitimately
        # accept a model override (e.g. an e2e config maps a distinct provider).
        # Removed; model override is allowed for any type, validated below.

        # Validate model alias against configured models
        if params.model and params.model not in self._runtime.config.models:
            return ToolError(
                message=f"Unknown model alias: {params.model}",
                brief="Invalid model alias",
            )

        # Validate resume values with the same rules as SubagentStore.instance_dir
        # before dispatching to foreground/background paths so traversal ids
        # surface as ToolError instead of uncaught ValueError at launch time.
        if params.resume is not None:
            resume_id = params.resume.strip()
            # The tool entry point rejects a blank resume as an invalid id
            # (callers that genuinely have nothing to resume should omit it);
            # ``_launch_agent_task`` still tolerates blank for direct callers.
            if (
                not resume_id
                or resume_id == "."
                or ".." in resume_id
                or "/" in resume_id
                or "\\" in resume_id
            ):
                return ToolError(
                    message=(
                        f"Invalid agent id: {params.resume}. "
                        "Expected a short id like `a1b2c3d4`, not a path."
                    ),
                    brief="Invalid agent id",
                )

        if params.run_in_background:
            return await self._run_in_background(params)
        return await self._run_foreground(params)

    def _launch_agent_task(
        self,
        params: Params,
        *,
        notify_on_terminal: bool,
        require_tool_call_context: bool = True,
    ) -> _LaunchedAgentTask:
        """Launch an agent through the background task manager.

        Both explicit background agents and interruptible foreground agents use
        this path so the task store, approval source, output format, timeout,
        and resume semantics stay identical.
        """
        assert self._runtime.subagent_store is not None
        tool_call = get_current_tool_call_or_none()
        if tool_call is None:
            if require_tool_call_context:
                raise _LaunchError(
                    "Background agent requires a tool call context.",
                    "No tool call context",
                )
            import uuid

            tool_call_id = f"foreground-{uuid.uuid4().hex[:12]}"
        else:
            tool_call_id = tool_call.id

        requested_type = params.subagent_type or "coder"
        resume_id = params.resume.strip() if params.resume else ""
        resumed = bool(resume_id)
        if resume_id:
            record = self._runtime.subagent_store.require_instance(resume_id)
            if record.status in {"running_foreground", "running_background"}:
                raise _LaunchError(
                    f"Agent instance {record.agent_id} is still {record.status} and cannot "
                    "be resumed concurrently.",
                    "Agent already running",
                )
            actual_type = record.subagent_type
            agent_id = record.agent_id
            # Validate the effective model for resumed instances — the model
            # stored in the launch spec may have been removed from config since
            # the instance was created.  params.model is already validated in
            # __call__, so only check the stored effective_model fallback here.
            if params.model is None:
                type_def = self._runtime.labor_market.require_builtin_type(actual_type)
                effective = record.launch_spec.effective_model or type_def.default_model
                if effective is not None and effective not in self._runtime.config.models:
                    raise _LaunchError(
                        f"Unknown model alias: {effective}",
                        "Invalid model alias",
                    )
        else:
            actual_type = requested_type
            import uuid

            agent_id = f"a{uuid.uuid4().hex[:8]}"
            record = None

        bg_type_def = self._runtime.labor_market.require_builtin_type(actual_type)
        if not bg_type_def.supports_background:
            raise _LaunchError(
                f"Subagent type `{actual_type}` does not support background execution.",
                "Background not supported",
            )

        created_instance = False
        if record is None:
            type_def = self._runtime.labor_market.require_builtin_type(actual_type)
            self._runtime.subagent_store.create_instance(
                agent_id=agent_id,
                description=params.description.strip(),
                launch_spec=AgentLaunchSpec(
                    agent_id=agent_id,
                    subagent_type=actual_type,
                    model_override=params.model,
                    effective_model=params.model or type_def.default_model,
                ),
            )
            created_instance = True

        # Remember the prior status so a failed launch restores it instead of
        # overwriting a finished instance's failed/killed state with "idle".
        previous_status = record.status if record is not None else "idle"

        def _rollback() -> None:
            # Each step is guarded: a rollback failure must not mask the
            # launch error or skip the remaining cleanup.
            try:
                self._runtime.subagent_store.update_instance(agent_id, status=previous_status)
            except Exception:
                logger.warning(
                    "Failed to restore status for agent {agent_id}",
                    agent_id=agent_id,
                )
            if created_instance:
                try:
                    self._runtime.subagent_store.delete_instance(agent_id)
                except Exception:
                    logger.warning(
                        "Failed to roll back agent instance {agent_id}",
                        agent_id=agent_id,
                    )

        try:
            # Mark running_background synchronously before dispatching the
            # async task so that concurrent resume attempts see the guard
            # immediately (asyncio.create_task only queues the coroutine).
            self._runtime.subagent_store.update_instance(
                agent_id,
                status="running_background",
            )
            view = self._runtime.background_tasks.create_agent_task(
                agent_id=agent_id,
                subagent_type=actual_type,
                prompt=params.prompt,
                description=params.description.strip(),
                tool_call_id=tool_call_id,
                model_override=params.model,
                timeout_s=params.effective_timeout,
                resumed=resumed,
                notify_on_terminal=notify_on_terminal,
            )
        except Exception:
            _rollback()
            raise
        return _LaunchedAgentTask(
            view=view,
            agent_id=agent_id,
            actual_type=actual_type,
            resumed=resumed,
        )

    async def _run_foreground(self, params: Params) -> ToolReturnValue:
        """Run an agent synchronously while remaining interruptible.

        The subagent itself is a background task, but this tool call parks in
        ``BackgroundTaskManager.wait()``.  That makes WireServer advertise
        ``waiting_on_background=True``; a user prompt can then replace the
        parked parent turn while the subagent keeps running.
        """
        try:
            launched = self._launch_agent_task(
                params,
                notify_on_terminal=False,
                require_tool_call_context=False,
            )
        except _LaunchError as exc:
            return ToolError(message=exc.message, brief="Agent failed")
        except FileNotFoundError as exc:
            return ToolError(message=str(exc), brief="Agent not found")
        except ValueError as exc:
            return ToolError(message=str(exc), brief="Invalid agent id")
        except KeyError as exc:
            return ToolError(message=str(exc), brief="Invalid subagent type")
        except RuntimeError as exc:
            logger.exception("Foreground agent launch failed")
            return ToolError(message=str(exc), brief="Agent start failed")

        manager = self._runtime.background_tasks
        task_id = launched.view.spec.id

        def _restore_terminal_notification() -> None:
            # The parent turn is being replaced/failed, but the subagent should
            # keep running. Re-enable the terminal notification so its eventual
            # result still reaches the user instead of being silently dropped.
            try:
                current = manager.get_task(task_id)
                if current is None or not is_terminal_status(current.runtime.status):
                    manager.set_terminal_notification(task_id, enabled=True)
            except Exception:
                logger.warning(
                    "Failed to re-enable terminal notification for {task_id}",
                    task_id=task_id,
                )

        try:
            while True:
                view = await manager.wait(task_id, timeout_s=30)
                if is_terminal_status(view.runtime.status):
                    break
        except asyncio.CancelledError:
            _restore_terminal_notification()
            raise
        except Exception as exc:
            # A store read error (missing/corrupt task dir) must not drop the
            # subagent's eventual result: re-enable notification and report.
            logger.warning(
                "Waiting for agent task {task_id} failed: {error}",
                task_id=task_id,
                error=exc,
            )
            _restore_terminal_notification()
            return ToolError(
                message=f"Failed while waiting for the agent task: {exc}",
                brief="Agent wait failed",
            )

        if view.runtime.status != "completed":
            reason = (
                view.runtime.failure_reason
                or f"Agent task ended with status {view.runtime.status}."
            )
            brief = view.runtime.failure_brief
            if brief is None:
                brief = "Agent timed out" if view.runtime.timed_out else "Agent failed"
                if view.runtime.status == "killed":
                    brief = "Agent killed"
                elif view.runtime.status == "lost":
                    brief = "Agent lost"
            return ToolError(message=reason, brief=brief)

        output = self._read_task_output(task_id, launched.agent_id)
        summary = self._extract_summary(output)
        if not summary:
            return ToolError(
                message="Agent completed but produced no output.",
                brief="Empty agent output",
            )

        lines = [
            f"agent_id: {launched.agent_id}",
            "resumed: true" if launched.resumed else "resumed: false",
        ]
        if (
            launched.resumed
            and params.subagent_type
            and params.subagent_type != launched.actual_type
        ):
            lines.append(f"requested_subagent_type: {params.subagent_type}")
        lines.extend(
            [
                f"actual_subagent_type: {launched.actual_type}",
                "status: completed",
                "",
                "[summary]",
                summary,
            ]
        )
        checkpoint_block = await manager.checkpoint_block_for_task(task_id)
        if checkpoint_block:
            lines.extend(["", checkpoint_block])
        return ToolOk(output="\n".join(lines))

    async def _run_in_background(self, params: Params) -> ToolReturnValue:
        assert self._runtime.subagent_store is not None
        try:
            launched = self._launch_agent_task(params, notify_on_terminal=True)
            lines = [
                f"task_id: {launched.view.spec.id}",
                f"kind: {launched.view.spec.kind}",
                f"status: {launched.view.runtime.status}",
                f"description: {launched.view.spec.description}",
                f"agent_id: {launched.agent_id}",
                f"actual_subagent_type: {launched.actual_type}",
                "automatic_notification: true",
                "next_step: You will be automatically notified when it completes.",
                (
                    "next_step: Use TaskOutput with this task_id for a non-blocking status/output "
                    "snapshot. Only set block=true when you intentionally want to wait."
                ),
                (
                    "waiting_hint: If you have no other work to do, wait via "
                    "TaskOutput(block=true) or let the turn park; a user prompt can "
                    "interrupt that wait while the subagent keeps running."
                ),
                f'resume_hint: Use Agent(resume="{launched.agent_id}", prompt="...") to '
                "continue this instance later.",
            ]
            return ToolReturnValue(
                is_error=False,
                output="\n".join(lines),
                message="Background task started.",
                display=[],
            )
        except _LaunchError as exc:
            return ToolError(message=exc.message, brief=exc.brief)
        except FileNotFoundError as exc:
            return ToolError(message=str(exc), brief="Agent not found")
        except ValueError as exc:
            return ToolError(message=str(exc), brief="Invalid agent id")
        except KeyError as exc:
            return ToolError(message=str(exc), brief="Invalid subagent type")
        except RuntimeError as exc:
            logger.exception("Background agent launch failed")
            return ToolError(message=str(exc), brief="Background start failed")

    def _read_task_output(self, task_id: str, agent_id: str | None = None) -> str:
        output_path = self._runtime.background_tasks.resolve_output_path(task_id)
        try:
            text = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if text.strip() or not agent_id:
            return text
        # The task log is only a best-effort tee target; the canonical
        # transcript lives in the subagent store. Fall back to it so a missing
        # or unreadable task log is not reported as an empty agent response.
        store = self._runtime.subagent_store
        if store is None:
            return text
        try:
            return store.output_path(agent_id).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return text

    @staticmethod
    def _extract_summary(output: str) -> str:
        marker = "\n[summary]\n"
        idx = output.rfind(marker)
        if idx >= 0:
            return output[idx + len(marker) :].strip()
        if output.startswith("[summary]\n"):
            return output[len("[summary]\n") :].strip()
        return ""


Agent = AgentTool
