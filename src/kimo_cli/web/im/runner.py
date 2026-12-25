"""In-process turn execution for IM bridge sessions.

Each IM sender (channel + external_id) maps to one ordinary OpenKimo session in
its own workspace directory, so the web session view carries the conversation
automatically. Sessions are created with the approval gate lifted (yolo) —
that is the user's ruling: the IM whitelist IS the trust boundary.

The runner goes through ``KimoCLI`` (ui_mode="wire") directly instead of the
web runner's worker subprocesses: no HTTP/WS loopback, no child process. The
trade-off, accepted for v1: no live streaming of IM turns into an open web
view (history appears once the turn lands on disk).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any, cast

from kaos.path import KaosPath
from kosong.message import ContentPart, TextPart

from kimo_cli import share
from kimo_cli.app import KimoCLI
from kimo_cli.cli.mcp import get_global_mcp_config_file
from kimo_cli.exception import MCPConfigError
from kimo_cli.session import Session
from kimo_cli.session import Session as KimoCLISession
from kimo_cli.session_lease import LeaseLostError, SessionLease, claim_session_lease
from kimo_cli.session_state import load_session_state, save_session_state
from kimo_cli.utils.logging import logger
from kimo_cli.web.im import db
from kimo_cli.web.runner.worker import (
    read_session_overrides,
    resolve_session_agent_file,
    resolve_session_model_override,
)
from kimo_cli.wire.types import (
    QuestionRequest,
    StepBegin,
    StepInterrupted,
    StepRetry,
    WireMessage,
)

# Auto-answer text for interactive questions (AskUserQuestion) in IM turns.
# IM has no channel to carry the question out or an answer back, so the model
# is told to fold the question into its plain-text reply instead.
_IM_QUESTION_NOTE = (
    "（IM 渠道不支持交互式选择；请把这个问题直接写进给用户的回复正文，"
    "用户会在下一条消息里用文字回答。）"
)


def _auto_answer_question(msg: WireMessage) -> bool:
    """Auto-answer an interactive question; return True when one was resolved.

    IM has no channel to carry an AskUserQuestion out to the user or an answer
    back, so a QuestionRequest is resolved with a guidance note and the model
    is expected to ask the question in its plain-text reply instead — which
    keeps the conversation flowing without a hang.

    NOTE: this runs on the wire stream that ``KimoCLI.run`` yields, NOT on
    ``runtime.root_wire_hub``. That hub only carries ApprovalRequest, so a hub
    subscription would never see the question and the turn would hang until
    the channel timeout.
    """
    if isinstance(msg, QuestionRequest):
        msg.resolve({q.question: _IM_QUESTION_NOTE for q in msg.questions})
        return True
    return False


def workspace_path(channel_id: int, external_id: str, *, bound: bool = False) -> Path:
    """Workspace directory for one IM sender.

    The sanitized name alone is lossy and non-injective: ``user@a.com`` and
    ``user#a.com`` both become ``user_a.com``, an id made only of stripped
    characters collapses to ``user``, and two long ids sharing a 48-char
    prefix truncate to the same name. Colliding senders get separate sessions
    (the DB binding is keyed on the raw external_id) but would share one
    workspace — and IM sessions run with the approval gate lifted, so one
    sender's agent could read/overwrite another sender's files. A short digest
    of the raw external_id makes the mapping injective.

    Compatibility: a sender that already has a DB binding (``bound=True``)
    keeps its pre-digest legacy directory when that directory still exists, so
    existing IM sessions stay loadable. Two legacy senders whose sanitized
    names already collided keep sharing that directory — pre-existing shared
    state this change deliberately does not try to split. Every new binding
    gets the injective digest name.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", external_id)[:48] or "user"
    base = share.get_share_dir() / "im_bridge" / "workspaces"
    if bound:
        legacy = base / f"ch{channel_id}_{safe}"
        if legacy.exists():
            return legacy
    digest = hashlib.sha256(external_id.encode("utf-8")).hexdigest()[:8]
    return base / f"ch{channel_id}_{safe}-{digest}"


async def _load_or_create_session(
    channel_id: int, external_id: str, display_name: str, channel_label: str
) -> tuple[Session, bool]:
    """Return the session bound to this sender and whether it was just created.

    ``created`` tells the turn whether to resume: a brand-new session must start
    fresh (default plan mode, no prior history), while a bound one continues.
    """
    bound_id = await asyncio.to_thread(db.get_binding, channel_id, external_id)
    work_dir_path = workspace_path(channel_id, external_id, bound=bound_id is not None)
    work_dir = KaosPath.unsafe_from_local_path(work_dir_path)

    session: Session | None = None
    created = False
    if bound_id is not None:
        # Load the bound session directly. Session.continue_() is unusable
        # here: it resolves the session via the global metadata's
        # ``last_session_id``, which is only written by the web runner's
        # create-session path — IM-created sessions never set it, so every
        # message would look "missing" and spawn a fresh session (context
        # loss on every turn after the first).
        candidate = await KimoCLISession.find(work_dir, bound_id)
        if candidate is not None:
            session = candidate
        else:
            # The binding may point at a session created in the digest
            # workspace while a pre-digest legacy directory still exists on
            # disk (possibly another sender's). Looking only at the legacy dir
            # would report the session missing and then create/bind a *new*
            # session inside that shared legacy workspace — the approval gate
            # is lifted for IM, so that hands the new sender read/write access
            # to the other sender's files.
            digest_dir = workspace_path(channel_id, external_id)
            if digest_dir != work_dir_path:
                digest = KaosPath.unsafe_from_local_path(digest_dir)
                candidate = await KimoCLISession.find(digest, bound_id)
                if candidate is not None:
                    session = candidate
                    work_dir_path = digest_dir
                    work_dir = digest
                else:
                    # Never create a fresh session inside the legacy dir of a
                    # binding whose session could not be found there.
                    work_dir_path = digest_dir
                    work_dir = digest
            if session is None:
                logger.warning(
                    "IM binding {channel}/{external} points at a missing session"
                    " ({bound}); creating a fresh one",
                    channel=channel_id,
                    external=external_id,
                    bound=bound_id,
                )

    if session is None:
        work_dir_path.mkdir(parents=True, exist_ok=True)
        session = await KimoCLISession.create(work_dir=work_dir)
        state = load_session_state(session.dir)
        state.approval.yolo = True
        label = f"{channel_label} {display_name}".strip() or external_id
        state.custom_title = f"[IM] {label}"[:120]
        save_session_state(state, session.dir)
        await asyncio.to_thread(db.set_binding, channel_id, external_id, session.id, display_name)
        created = True
        logger.info(
            "IM session created: channel={channel} external={external} session={sid}",
            channel=channel_id,
            external=external_id,
            sid=session.id,
        )
    return session, created


# ``KimoCLI.run`` chdirs the *process* into the session workspace. IM turns
# execute in-process inside the web server, so two senders' turns would
# otherwise interleave their chdir intervals and run with each other's cwd.
# Serialize that interval process-wide (the cross-sender corruption is what
# this removes; a handler reading the cwd while a turn runs can still observe
# it — fully removing that needs driving the soul directly instead of via cwd).
_CHDIR_SERIALIZE_LOCK = asyncio.Lock()


class LeaseLostToAnotherRunnerError(RuntimeError):
    """The session was taken over by another runner; this turn's reply is void."""


def _global_mcp_configs() -> list[dict[str, Any]]:
    """Load the user's global MCP config the way the web worker does."""
    default_mcp_file = get_global_mcp_config_file()
    if not default_mcp_file.exists():
        return []
    try:
        raw = default_mcp_file.read_text(encoding="utf-8")
        return [json.loads(raw)]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Invalid or unreadable MCP config file: {path}", path=default_mcp_file)
        return []


class ImTurnRunner:
    """Serializes and executes turns per sender binding."""

    def __init__(self) -> None:
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _lock_for(self, channel_id: int, external_id: str) -> asyncio.Lock:
        key = (channel_id, external_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def run_turn(
        self,
        *,
        channel_id: int,
        channel_label: str,
        external_id: str,
        display_name: str,
        user_input: list[dict],
        timeout_seconds: float,
    ) -> str:
        """Run one turn; returns the assistant's reply text (may be empty)."""
        async with self._lock_for(channel_id, external_id), _CHDIR_SERIALIZE_LOCK:
            session, created = await _load_or_create_session(
                channel_id, external_id, display_name, channel_label
            )
            return await asyncio.wait_for(
                self._run(session, user_input, resumed=not created), timeout=timeout_seconds
            )

    async def _create_kimo(
        self,
        session: Session,
        *,
        resumed: bool,
        model_name: str | None,
        thinking: bool | None,
        agent_file: Path | None,
        lease: SessionLease,
    ) -> KimoCLI:
        """Create the turn's KimoCLI with the session's own overrides and lease.

        Mirrors the web worker: per-session model/thinking/agent overrides and
        the global MCP config are honoured (IM is not a reduced runtime), and
        every turn claims the session epoch lease so two runners can never
        write the same session at once.
        """
        mcp_configs = _global_mcp_configs()
        kwargs: dict[str, Any] = {
            "resumed": resumed,
            "yolo": True,
            "ui_mode": "wire",
            "model_name": model_name,
            "thinking": thinking,
            "agent_file": agent_file,
            "session_lease": lease,
        }
        try:
            return await KimoCLI.create(session, mcp_configs=mcp_configs or None, **kwargs)
        except MCPConfigError as exc:
            logger.warning("Invalid MCP config for IM turn; starting without MCP: {err}", err=exc)
            return await KimoCLI.create(session, mcp_configs=None, **kwargs)

    async def _run(self, session: Session, user_input: list[dict], *, resumed: bool = False) -> str:
        texts: list[str] = []
        cancel_event = asyncio.Event()
        # Claim the session epoch lease for this turn. A previous IM runner (a
        # restarted server, or an overlapping web worker) holding an older epoch
        # fails its next session write and stops, so only one runner writes the
        # session. Epoch takeovers are cheap: one small file read per write.
        lease = await asyncio.to_thread(claim_session_lease, session.dir)
        session.wire_file.lease = lease
        overrides = read_session_overrides(session.dir)
        model_name = resolve_session_model_override(overrides)
        thinking: bool | None = overrides.get("thinking")
        agent_file = resolve_session_agent_file(overrides)
        try:
            kimo = await self._create_kimo(
                session,
                resumed=resumed,
                model_name=model_name,
                thinking=thinking,
                agent_file=agent_file,
                lease=lease,
            )
            try:
                async for msg in kimo.run(cast("list[ContentPart]", user_input), cancel_event):
                    if _auto_answer_question(msg):
                        continue
                    # Only the final step's assistant text is the reply. A
                    # multi-step turn (tool use, retries, interruptions) yields the
                    # text of every step; concatenating them returns intermediate
                    # "Let me check …" narration and repeated final answers.
                    if isinstance(msg, StepBegin | StepInterrupted | StepRetry):
                        texts.clear()
                        continue
                    if isinstance(msg, TextPart):
                        texts.append(msg.text)
            except LeaseLostError as exc:
                # Another runner took the session over mid-turn. Its in-memory
                # view is stale and the write was refused; do not present a
                # half-recorded reply as if it had been saved.
                logger.warning(
                    "IM turn lost the session lease for {sid}: {err}", sid=session.id, err=exc
                )
                raise LeaseLostToAnotherRunnerError(
                    "该会话已被另一个运行实例接管，本次回复未保存；请重试。"
                ) from exc
            finally:
                await kimo.close()
        finally:
            session.wire_file.lease = None
        return "".join(texts).strip()

    async def drop_session(self, channel_id: int, external_id: str) -> None:
        async with self._lock_for(channel_id, external_id):
            await asyncio.to_thread(db.drop_binding, channel_id, external_id)
