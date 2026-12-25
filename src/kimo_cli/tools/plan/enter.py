"""EnterPlanMode tool — lets the LLM request to enter plan mode."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import override
from uuid import uuid4

from kosong.tooling import BriefDisplayBlock, CallableTool2, ToolError, ToolReturnValue
from pydantic import BaseModel

from kimo_cli.soul import get_wire_or_none, wire_send
from kimo_cli.soul.toolset import get_current_tool_call_or_none
from kimo_cli.tools.utils import load_desc
from kimo_cli.wire.types import QuestionItem, QuestionNotSupported, QuestionOption, QuestionRequest

logger = logging.getLogger(__name__)

NAME = "EnterPlanMode"

_DESCRIPTION = load_desc(Path(__file__).parent / "enter_description.md")

_QUESTION_KEY = "Enter plan mode?"

_PLAN_MODE_INSTRUCTIONS = (
    "You MUST NOT edit code files — only read and plan.\n"
    "Plan file: {plan_path}\n"
    "Workflow: identify key questions about the codebase → "
    "use Agent(subagent_type='explore') to investigate if needed → "
    "design approach → "
    "modify the plan file with WriteFile or StrReplaceFile "
    "(create it with WriteFile first if it does not exist) → "
    "call ExitPlanMode.\n"
    "Use AskUserQuestion only to clarify missing requirements or choose "
    "between approaches.\n"
    "Do NOT use AskUserQuestion to ask about plan approval."
)


class Params(BaseModel):
    pass


class EnterPlanMode(CallableTool2[Params]):
    name: str = NAME
    description: str = _DESCRIPTION
    params: type[Params] = Params

    def __init__(self) -> None:
        super().__init__()
        self._toggle_callback: Callable[[], Awaitable[bool]] | None = None
        self._set_plan_mode_callback: Callable[[bool], Awaitable[bool] | bool] | None = None
        self._plan_file_path_getter: Callable[[], Path | None] | None = None
        self._plan_mode_checker: Callable[[], bool] | None = None
        self._is_auto_approve: Callable[[], bool] | None = None

    def bind(
        self,
        toggle_callback: Callable[[], Awaitable[bool]],
        plan_file_path_getter: Callable[[], Path | None],
        plan_mode_checker: Callable[[], bool],
        is_auto_approve: Callable[[], bool] | None = None,
        *,
        is_yolo: Callable[[], bool] | None = None,
        set_plan_mode_callback: Callable[[bool], Awaitable[bool] | bool] | None = None,
    ) -> None:
        """Late-bind soul callbacks after KimoSoul is constructed."""
        self._toggle_callback = toggle_callback
        if set_plan_mode_callback is None:
            # KimoSoul passes its bound `toggle_plan_mode`; derive the soul's
            # explicit setter so we never invert a state changed during wait().
            soul = getattr(toggle_callback, "__self__", None)
            set_plan_mode_callback = getattr(soul, "set_plan_mode_from_manual", None)
        self._set_plan_mode_callback = set_plan_mode_callback
        self._plan_file_path_getter = plan_file_path_getter
        self._plan_mode_checker = plan_mode_checker
        self._is_auto_approve = is_auto_approve or is_yolo

    async def _ensure_plan_mode_on(self) -> None:
        """Set plan mode ON without toggling off a concurrently enabled mode."""
        if self._set_plan_mode_callback is not None:
            result = self._set_plan_mode_callback(True)
            if inspect.isawaitable(result):
                await result
            return
        # Fallback when only a toggle callback was supplied: if plan mode is
        # already ON, do nothing rather than flipping it back OFF.
        if self._plan_mode_checker and self._plan_mode_checker():
            return
        if self._toggle_callback is not None:
            await self._toggle_callback()

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        # Guard: already in plan mode
        if self._plan_mode_checker and self._plan_mode_checker():
            return ToolError(
                message="Already in plan mode. Use ExitPlanMode when your plan is ready.",
                brief="Already in plan mode",
            )

        if not self._toggle_callback or not self._plan_file_path_getter:
            return ToolError(
                message="EnterPlanMode is not properly initialized.",
                brief="Not initialized",
            )

        # Auto-approve entering plan mode when approvals are bypassed.
        if self._is_auto_approve and self._is_auto_approve():
            from kimo_cli.telemetry import track

            track("plan_enter_resolved", outcome="auto_approved")
            await self._ensure_plan_mode_on()
            plan_path = self._plan_file_path_getter()
            return ToolReturnValue(
                is_error=False,
                output=(
                    "Plan mode activated (auto-approved; approval checks are bypassed).\n"
                    + _PLAN_MODE_INSTRUCTIONS.format(plan_path=plan_path)
                ),
                message="Plan mode on (auto)",
                display=[BriefDisplayBlock(text="Plan mode on (auto)")],
            )

        # Present confirmation dialog to user via QuestionRequest
        wire = get_wire_or_none()
        if wire is None:
            return ToolError(
                message="Cannot request user confirmation: Wire is not available.",
                brief="Wire unavailable",
            )

        tool_call = get_current_tool_call_or_none()
        if tool_call is None:
            return ToolError(
                message="EnterPlanMode must be called from a tool call context.",
                brief="Invalid context",
            )

        request = QuestionRequest(
            id=str(uuid4()),
            tool_call_id=tool_call.id,
            questions=[
                QuestionItem(
                    question=_QUESTION_KEY,
                    header="Plan Mode",
                    options=[
                        QuestionOption(
                            label="Yes",
                            description="Enter plan mode to explore and design an approach",
                        ),
                        QuestionOption(
                            label="No",
                            description="Skip planning, start implementing now",
                        ),
                    ],
                )
            ],
        )

        wire_send(request)

        try:
            answers = await request.wait()
        except QuestionNotSupported:
            return ToolError(
                message="The connected client does not support plan mode. "
                "Do NOT call this tool again.",
                brief="Client unsupported",
            )
        except Exception:
            logger.exception("Failed to get user response for EnterPlanMode")
            return ToolError(
                message="Failed to get user response.",
                brief="Question failed",
            )

        if not answers:
            from kimo_cli.telemetry import track

            track("plan_enter_resolved", outcome="dismissed")
            return ToolReturnValue(
                is_error=False,
                output="User dismissed without choosing. Proceed with implementation directly.",
                message="Dismissed",
                display=[BriefDisplayBlock(text="Dismissed")],
            )

        # Parse the answer to this prompt's own question. A free-text "Other"
        # reply is the user's feedback, not a plain decline: hand it back to the
        # model instead of telling it the user declined and discarding the text.
        answer = _answer_for_question(answers).strip()
        if answer.lower() == "yes":
            from kimo_cli.telemetry import track

            track("plan_enter_resolved", outcome="accepted")
            await self._ensure_plan_mode_on()
            plan_path = self._plan_file_path_getter()
            return ToolReturnValue(
                is_error=False,
                output=(
                    "Plan mode activated. " + _PLAN_MODE_INSTRUCTIONS.format(plan_path=plan_path)
                ),
                message="Plan mode on",
                display=[BriefDisplayBlock(text="Plan mode on")],
            )
        if answer and answer.lower() != "no":
            from kimo_cli.telemetry import track

            track("plan_enter_resolved", outcome="declined")
            return ToolReturnValue(
                is_error=False,
                output=(
                    "User did not approve entering plan mode; they replied: "
                    f"{answer}\n"
                    "Do not enter plan mode. Address the user's feedback and check with "
                    "the user whether to proceed with implementation directly."
                ),
                message="Feedback",
                display=[BriefDisplayBlock(text="Feedback")],
            )
        from kimo_cli.telemetry import track

        track("plan_enter_resolved", outcome="declined")
        return ToolReturnValue(
            is_error=False,
            output=(
                "User declined to enter plan mode. Please check with user whether "
                "to proceed with implementation directly."
            ),
            message="Declined",
            display=[BriefDisplayBlock(text="Declined")],
        )


def _answer_for_question(answers: dict[str, str]) -> str:
    """The answer given to this prompt's single question, if any.

    Wire clients key answers by question text. A client that answers under a
    synthetic key is still unambiguous when the mapping holds exactly one entry.
    """
    if _QUESTION_KEY in answers:
        return answers[_QUESTION_KEY] or ""
    if len(answers) == 1:
        return next(iter(answers.values())) or ""
    return ""
