"""Admin API for self-evolution: evidence, proposals, verification, adoption,
generation rollback, and the master switch.

Long-running operations (propose, verify) run as a single mutually-exclusive
background job; clients poll GET /jobs/current. The server is a single-process
uvicorn, so a module-level job record is sufficient.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from kimo_cli.evolution import editor, library, verify
from kimo_cli.utils.logging import logger
from kimo_cli.web.runner.process import KimoCLIRunner
from kimo_cli.web.user_auth import require_admin

router = APIRouter(prefix="/api/admin/evolution", tags=["admin", "evolution"])


# Evolution ids are path segments: `library.new_id()` emits 12 hex chars, and a
# hex string may start with a digit, so `str.isidentifier()` is too strict here.
# What matters is that the value stays a single segment with no traversal and no
# path separators (`.` / `..` / `a/b` / `a\b` are all rejected).
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _validate_id(value: str) -> str:
    """Validate an identifier used as a path segment to prevent path traversal."""
    if value in (".", "..") or not _ID_PATTERN.fullmatch(value):
        raise HTTPException(status_code=400, detail="Invalid identifier")
    return value


# --- background job (single, mutually exclusive) -----------------------------

_job: dict[str, Any] | None = None
_background_tasks: set[asyncio.Task[None]] = set()
# Set synchronously (no await in between) by adopt_proposal while a rename is
# running in the threadpool; _start_job refuses to launch a job meanwhile so an
# adoption and a propose/verify run never mutate the shared baseline together.
_adoption_in_progress = False


async def _default_spawner(coro: Any) -> None:
    """Run the job detached. Spawner is module-level so tests can substitute an
    inline awaiter: starlette's TestClient cancels stray tasks when a response
    completes, which real uvicorn (plain asyncio, no per-request cancel scope)
    does not do."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# Tests substitute an inline awaiter (see _default_spawner docstring).
_job_spawner = _default_spawner


class JobStatus(BaseModel):
    status: str  # idle | running | succeeded | failed
    kind: str | None = None
    proposal_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    result: dict[str, Any] | None = None


async def _start_job(kind: str, proposal_id: str | None, coro: Any) -> JobStatus:
    global _job
    if _job is not None and _job["status"] == "running":
        # The caller already created the coroutine; rejecting the job here
        # would leave it never awaited (RuntimeWarning at GC). Close it first.
        if asyncio.iscoroutine(coro):
            coro.close()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"An evolution job is already running ({_job['kind']}); wait for it to finish.",
        )
    if _adoption_in_progress:
        if asyncio.iscoroutine(coro):
            coro.close()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="An adoption is in progress; wait for it to finish.",
        )
    _job = {
        "status": "running",
        "kind": kind,
        "proposal_id": proposal_id,
        "started_at": time.time(),
        "finished_at": None,
        "error": None,
        "result": None,
    }

    async def _run() -> None:
        global _job
        assert _job is not None
        try:
            _job["result"] = await coro
            _job["status"] = "succeeded"
        except asyncio.CancelledError:
            # Server shutdown (or a test client teardown): record and re-raise
            # so cancellation semantics stay intact.
            _job["status"] = "failed"
            _job["error"] = "cancelled"
            raise
        except Exception as exc:
            logger.exception("Evolution job failed: {kind}", kind=kind)
            _job["status"] = "failed"
            _job["error"] = str(exc)
        finally:
            _job["finished_at"] = time.time()

    await _job_spawner(_run())
    return JobStatus(**{k: _job[k] for k in JobStatus.model_fields})


async def _gate_config():
    from kimo_cli.config import load_config

    # Config read/parse is blocking file I/O; every caller is an async
    # endpoint, so keep it off the event loop like the rest of this module.
    config = await asyncio.to_thread(load_config)
    try:
        library.require_enabled(config)
    except library.EvolutionGateError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    return config


def _actor(admin: dict[str, Any]) -> str:
    return str(admin.get("username") or admin.get("id") or "admin")


def _get_runner(req: Request) -> KimoCLIRunner | None:
    """Get the KimoCLIRunner from the FastAPI app state, if present.

    Returns None (instead of raising) when no runner is attached — e.g. in
    unit tests that mount only this router on a bare app.  Callers treat
    None as "no live workers to restart".
    """
    return getattr(req.app.state, "runner", None)


# --- models ------------------------------------------------------------------


class OverviewResponse(BaseModel):
    enabled: bool
    evidence_turns: int
    evidence_tasks: int
    evidence_total_tokens: int
    proposals_pending: int
    adopted_total: int
    generation_current: int
    generation_count: int
    disabled_ids: list[str]


class EvidenceGroup(BaseModel):
    task: str
    runs: int
    failed: int
    avg_steps: float
    avg_total_tokens: float


class EntrySummary(BaseModel):
    id: str
    status: str
    created_at: float | None = None
    rationale: str
    source_tasks: list[str] = []
    editor_model: str | None = None
    has_evidence: bool = False
    enabled: bool = True


class SwitchRequest(BaseModel):
    enabled: bool


class ProposeRequest(BaseModel):
    task_pattern: str | None = None


class VerifyRequest(BaseModel):
    limit: int = 3


# --- endpoints ---------------------------------------------------------------


@router.get("/overview", summary="Self-evolution overview (admin only)")
async def get_overview(admin: dict[str, Any] = Depends(require_admin)) -> OverviewResponse:
    del admin
    from kimo_cli.config import load_config

    records = await asyncio.to_thread(library.iter_all_session_records)
    groups = await asyncio.to_thread(library.task_groups, records)
    state = await asyncio.to_thread(library.load_generations)
    proposals = await asyncio.to_thread(library.list_proposals)
    adopted = await asyncio.to_thread(library.list_adopted)
    config = await asyncio.to_thread(load_config)
    disabled_ids = await asyncio.to_thread(library.disabled_ids)
    return OverviewResponse(
        enabled=bool(config.default_self_evolve),
        evidence_turns=len(records),
        evidence_tasks=len(groups),
        evidence_total_tokens=sum(r.total_tokens for r in records),
        proposals_pending=len(proposals),
        adopted_total=len(adopted),
        generation_current=int(state.get("current") or 0),
        generation_count=len(state.get("generations") or []),
        disabled_ids=disabled_ids,
    )


@router.get("/evidence", summary="Task evidence groups (admin only)")
async def get_evidence(
    pattern: str | None = None,
    admin: dict[str, Any] = Depends(require_admin),
) -> list[EvidenceGroup]:
    del admin
    # Scanning and aggregating every session record is blocking file I/O over
    # the whole sessions tree; keep it off the event loop, like /overview.
    records = await asyncio.to_thread(library.iter_all_session_records)
    groups = await asyncio.to_thread(library.task_groups, records, pattern=pattern)
    out: list[EvidenceGroup] = []
    for task, turns in groups:
        fails = sum(1 for t in turns if t.outcome != "completed")
        out.append(
            EvidenceGroup(
                task=task,
                runs=len(turns),
                failed=fails,
                avg_steps=sum(t.steps for t in turns) / len(turns),
                avg_total_tokens=sum(t.total_tokens for t in turns) / len(turns),
            )
        )
    return out


def _rationale_excerpt(entry: library.Entry, width: int = 400) -> str:
    p = entry.proposal_md_path
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        # One unreadable or concurrently removed PROPOSAL.md must degrade to
        # an empty rationale instead of failing the whole listing.
        return ""
    if "## Rationale" in text:
        text = text.split("## Rationale", 1)[1]
        text = text.split("##", 1)[0]
    return " ".join(text.split())[:width]


def _entry_summary(entry: library.Entry, disabled: set[str]) -> EntrySummary:
    return EntrySummary(
        id=entry.id,
        status=str(entry.meta.get("status") or ""),
        created_at=entry.meta.get("created_at"),
        rationale=_rationale_excerpt(entry),
        source_tasks=[str(t) for t in (entry.meta.get("source_tasks") or [])],
        editor_model=entry.meta.get("editor_model"),
        has_evidence=(library.verify_runs_dir() / entry.id / "evidence.json").exists(),
        enabled=entry.id not in disabled,
    )


def _list_entry_summaries(lister: Callable[[], list[library.Entry]]) -> list[EntrySummary]:
    """List entries with their summaries; runs in the threadpool (file I/O)."""
    disabled = set(library.disabled_ids())
    return [_entry_summary(e, disabled) for e in lister()]


@router.get("/proposals", summary="List pending proposals (admin only)")
async def list_proposals(admin: dict[str, Any] = Depends(require_admin)) -> list[EntrySummary]:
    del admin
    # _entry_summary reads each proposal's rationale file; off the event loop.
    return await asyncio.to_thread(_list_entry_summaries, library.list_proposals)


@router.get("/adopted", summary="List adopted improvements (admin only)")
async def list_adopted(admin: dict[str, Any] = Depends(require_admin)) -> list[EntrySummary]:
    del admin
    return await asyncio.to_thread(_list_entry_summaries, library.list_adopted)


@router.get("/proposals/{proposal_id}/evidence", summary="Read verification evidence (admin only)")
async def get_proposal_evidence(
    proposal_id: str,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    del admin
    proposal_id = _validate_id(proposal_id)
    path = library.verify_runs_dir() / proposal_id / "evidence.json"
    if not await asyncio.to_thread(path.exists):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="No verification evidence for this proposal."
        )
    try:
        return json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Bad evidence file: {exc}"
        ) from exc


@router.get("/actions", summary="Recent evolution audit actions (admin only)")
async def get_actions(
    limit: int = 20,
    admin: dict[str, Any] = Depends(require_admin),
) -> list[dict[str, Any]]:
    del admin
    # The audit log is a whole-file read; keep it off the event loop like the
    # other file-backed endpoints above.
    return await asyncio.to_thread(library.read_actions, limit=limit)


def _apply_master_switch(enabled: bool, actor: str) -> None:
    """Load/mutate/save the config and append the audit entry.

    Runs in the threadpool: config load/save and the audit-log append are
    blocking file I/O, like every other file-backed endpoint in this module.
    """
    from kimo_cli.config import load_config, save_config

    config = load_config()
    config.default_self_evolve = enabled
    save_config(config)
    library.log_action("switch", actor, {"enabled": enabled})


@router.post("/switch", summary="Set the self-evolution master switch (admin only)")
async def set_switch(
    body: SwitchRequest,
    admin: dict[str, Any] = Depends(require_admin),
    runner: KimoCLIRunner | None = Depends(_get_runner),
) -> OverviewResponse:
    await asyncio.to_thread(_apply_master_switch, body.enabled, _actor(admin))
    # Propagate to already-running workers so the toggle takes effect
    # immediately, without a full app restart.  Mirrors the general config
    # update endpoint (web/api/config.py), which restarts running workers on
    # any config change; without this, a worker started while the switch was
    # on keeps its in-memory ``default_self_evolve = true`` and keeps running
    # auto-evolve cycles even after the toggle is turned off.  ``force=False``
    # leaves a busy session running its current turn and defers the restart
    # to when it goes idle.
    if runner is not None:
        try:
            summary = await runner.restart_running_workers(reason="config_update", force=False)
        except Exception:
            # The new switch value is already persisted and audited above; a
            # failed worker restart must not turn the response into a 500 that
            # implies the toggle did not apply. Log it and return the persisted
            # overview so the client sees the saved value.
            logger.exception(
                "Self-evolution switch {enabled} saved, but restarting running workers failed",
                enabled=body.enabled,
            )
        else:
            logger.info(
                "Self-evolution switch {enabled}; restarted {n} worker(s) (skipped {b} busy)",
                enabled=body.enabled,
                n=len(summary.restarted_session_ids),
                b=len(summary.skipped_busy_session_ids),
            )
    return await get_overview(admin={})


@router.post("/proposals", status_code=status.HTTP_202_ACCEPTED, summary="Run propose")
async def run_propose(
    body: ProposeRequest,
    admin: dict[str, Any] = Depends(require_admin),  # noqa: B008
) -> JobStatus:
    config = await _gate_config()
    actor = _actor(admin)

    async def _coro() -> dict[str, Any]:
        result = await editor.propose(config, task_pattern=body.task_pattern)
        await asyncio.to_thread(
            library.log_action, "propose", actor, {"proposal_id": result.entry.id}
        )
        return {"proposal_id": result.entry.id, "rationale": result.rationale}

    return await _start_job("propose", None, _coro())


@router.post(
    "/proposals/{proposal_id}/verify",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run verify",
)
async def run_verify(
    proposal_id: str,
    body: VerifyRequest,
    admin: dict[str, Any] = Depends(require_admin),  # noqa: B008
) -> JobStatus:
    proposal_id = _validate_id(proposal_id)
    config = await _gate_config()
    proposal_dir = library.proposals_dir() / proposal_id
    if not await asyncio.to_thread(proposal_dir.is_dir):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Proposal not found.")
    limit = max(1, min(body.limit, 10))
    actor = _actor(admin)

    async def _coro() -> dict[str, Any]:
        evidence_path = await verify.verify(config, proposal_id, limit=limit)
        evidence = json.loads(await asyncio.to_thread(evidence_path.read_text, encoding="utf-8"))
        await asyncio.to_thread(
            library.log_action,
            "verify",
            actor,
            {"proposal_id": proposal_id, "verdict": evidence["overall_verdict_suggestion"]},
        )
        return {
            "evidence_path": str(evidence_path),
            "overall_verdict_suggestion": evidence["overall_verdict_suggestion"],
            "tasks": len(evidence.get("tasks") or []),
        }

    return await _start_job("verify", proposal_id, _coro())


@router.post("/proposals/{proposal_id}/adopt", summary="Adopt a verified proposal (admin only)")
async def adopt_proposal(
    proposal_id: str,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    global _adoption_in_progress
    proposal_id = _validate_id(proposal_id)
    config = await _gate_config()
    del config
    # Adoption moves files and mutates the shared baseline, so it must not run
    # alongside propose/verify (which read the same state) or another adopt.
    # Checked and flagged without yielding, so the two cannot interleave.
    if _job is not None and _job["status"] == "running":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                f"An evolution job is running ({_job['kind']}); wait for it to finish "
                "before adopting."
            ),
        )
    if _adoption_in_progress:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="Another adoption is already in progress."
        )
    _adoption_in_progress = True
    try:
        evidence_path = library.verify_runs_dir() / proposal_id / "evidence.json"
        if not await asyncio.to_thread(evidence_path.exists):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    "No verification evidence. Run verify and review evidence.json before adopting."
                ),
            )
        actor = _actor(admin)

        def _adopt() -> int:
            library.adopt_proposal(proposal_id, evidence_path, actor=actor)
            # Re-read N from the state adopt_proposal just wrote, in the same
            # worker, so the answer matches the write.
            return library.current_generation_n()

        try:
            # adopt_proposal copies the artifact, rewrites proposal state and
            # appends to the ledger — blocking file I/O kept off the event loop.
            generation_n = await asyncio.to_thread(_adopt)
        except FileNotFoundError as exc:
            # Losing a rename() race for the same id surfaces as a missing
            # source; that is a conflict, not a missing proposal.
            if await asyncio.to_thread((library.adopted_dir() / proposal_id).is_dir):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail=f"Proposal already adopted: {proposal_id}",
                ) from exc
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
        except OSError as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Adoption conflicted with another filesystem change: {exc}",
            ) from exc
    finally:
        _adoption_in_progress = False
    return {
        "adopted": proposal_id,
        "generation_current": generation_n,
    }


@router.post("/generations/rollback", summary="Roll back one generation (admin only)")
async def rollback(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    await _gate_config()
    actor = _actor(admin)

    def _rollback() -> int:
        # flock + state rewrite + audit append are blocking file I/O; run them
        # in the threadpool so a slow filesystem cannot stall the event loop.
        n = library.rollback_generation()
        library.log_action("rollback", actor, {"generation": n})
        return n

    try:
        n = await asyncio.to_thread(_rollback)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    return {"generation_current": n, "applies_to": "newly started sessions"}


@router.post("/generations/advance", summary="Advance one generation (admin only)")
async def advance(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    await _gate_config()
    actor = _actor(admin)

    def _advance() -> int:
        # Same offload as rollback: flock + state rewrite + audit append.
        n = library.advance_generation()
        library.log_action("advance", actor, {"generation": n})
        return n

    try:
        n = await asyncio.to_thread(_advance)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    return {"generation_current": n, "applies_to": "newly started sessions"}


@router.post("/adopted/{adopted_id}/toggle", summary="Toggle one adopted entry")
async def toggle_adopted(
    adopted_id: str,
    body: SwitchRequest,
    admin: dict[str, Any] = Depends(require_admin),  # noqa: B008
) -> dict[str, Any]:
    adopted_id = _validate_id(adopted_id)
    await _gate_config()
    if not await asyncio.to_thread((library.adopted_dir() / adopted_id).is_dir):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Adopted entry not found.")
    actor = _actor(admin)

    def _toggle() -> None:
        # set_adopted_enabled takes the generations flock and rewrites state;
        # log_action appends to the audit log. Both are blocking file I/O.
        library.set_adopted_enabled(adopted_id, body.enabled)
        library.log_action("toggle", actor, {"adopted_id": adopted_id, "enabled": body.enabled})

    await asyncio.to_thread(_toggle)
    return {"adopted_id": adopted_id, "enabled": body.enabled}


@router.get("/jobs/current", summary="Current evolution job status (admin only)")
async def get_job(admin: dict[str, Any] = Depends(require_admin)) -> JobStatus:
    del admin
    if _job is None:
        return JobStatus(status="idle")
    return JobStatus(**{k: _job[k] for k in JobStatus.model_fields})
