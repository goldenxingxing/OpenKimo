"""OCR fix package pkg_029: admin evolution API regressions.

- C0174: an unreadable/missing PROPOSAL.md degrades to an empty rationale.
- C1216: a failed worker restart after the switch was saved must not 500.
- C2089: adoption is refused while an evolution job is running, and a rename
  race for an already adopted id maps to 409 instead of a misleading 404.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from kimo_cli.evolution import library
from kimo_cli.web.api import admin_evolution
from kimo_cli.web.api.admin_evolution import router
from kimo_cli.web.user_auth import require_admin

BASE = "/api/admin/evolution"


@pytest.fixture(autouse=True)
def _reset_evolution_state() -> Any:
    admin_evolution._job = None
    admin_evolution._adoption_in_progress = False
    yield
    admin_evolution._job = None
    admin_evolution._adoption_in_progress = False


def _app(runner: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if runner is not None:
        app.state.runner = runner
    app.dependency_overrides[require_admin] = lambda: {
        "id": "admin",
        "username": "root",
        "role": "admin",
    }
    return TestClient(app)


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: Any = None) -> TestClient:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    config_path = tmp_path / "share" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("default_self_evolve = true\n")
    return _app(runner)


def _make_proposal(share: Path, pid: str, *, rationale_is_dir: bool = False) -> Path:
    p = share / "evolution" / "proposals" / pid
    p.mkdir(parents=True)
    library.save_meta(p, {"id": pid, "status": "proposed", "created_at": 1.0})
    proposal_md = p / "PROPOSAL.md"
    if rationale_is_dir:
        # A directory here makes read_text() raise OSError (IsADirectoryError).
        proposal_md.mkdir()
    else:
        proposal_md.write_text("# Proposal\n\n## Rationale\n\ndo less\n", encoding="utf-8")
    return p


def _write_evidence(share: Path, pid: str) -> None:
    ev = share / "evolution" / "verify_runs" / pid / "evidence.json"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_text(
        json.dumps(
            {
                "proposal_id": pid,
                "overall_verdict_suggestion": "candidate_looks_better",
                "tasks": [],
            }
        )
    )


def test_c0174_unreadable_rationale_does_not_break_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = tmp_path / "share"
    client = _client(tmp_path, monkeypatch)
    _make_proposal(share, "bad", rationale_is_dir=True)
    _make_proposal(share, "good")

    resp = client.get(BASE + "/proposals")
    assert resp.status_code == 200
    by_id = {entry["id"]: entry for entry in resp.json()}
    assert by_id["bad"]["rationale"] == ""
    assert "do less" in by_id["good"]["rationale"]


def test_c1216_restart_failure_still_reports_saved_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FailingRunner:
        async def restart_running_workers(self, **kw: Any) -> Any:
            raise RuntimeError("worker restart failed")

    client = _client(tmp_path, monkeypatch, runner=_FailingRunner())
    resp = client.post(BASE + "/switch", json={"enabled": False})
    assert resp.status_code == 200
    # The switch value was persisted before the restart attempt; report it.
    assert resp.json()["enabled"] is False
    config_text = (tmp_path / "share" / "config.toml").read_text()
    assert "default_self_evolve = false" in config_text


def test_c2089_adopt_refused_while_job_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = tmp_path / "share"
    client = _client(tmp_path, monkeypatch)
    _make_proposal(share, "p1")
    _write_evidence(share, "p1")

    admin_evolution._job = {
        "status": "running",
        "kind": "verify",
        "proposal_id": "p1",
        "started_at": 1.0,
        "finished_at": None,
        "error": None,
        "result": None,
    }
    resp = client.post(BASE + "/proposals/p1/adopt")
    assert resp.status_code == 409
    # Still in proposals/, not half-adopted.
    assert (share / "evolution" / "proposals" / "p1").is_dir()
    assert not (share / "evolution" / "adopted" / "p1").exists()

    admin_evolution._job = None
    resp = client.post(BASE + "/proposals/p1/adopt")
    assert resp.status_code == 200
    assert resp.json() == {"adopted": "p1", "generation_current": 1}


def test_c2089_double_adopt_is_conflict_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = tmp_path / "share"
    client = _client(tmp_path, monkeypatch)
    _make_proposal(share, "p1")
    _write_evidence(share, "p1")
    _write_evidence(share, "nope")

    assert client.post(BASE + "/proposals/p1/adopt").status_code == 200
    # Second adopt: the source is gone because it was already adopted -> 409.
    assert client.post(BASE + "/proposals/p1/adopt").status_code == 409
    # A truly unknown proposal still reports 404.
    assert client.post(BASE + "/proposals/nope/adopt").status_code == 404


def test_c2089_job_start_refused_while_adopting() -> None:
    admin_evolution._adoption_in_progress = True

    async def _scenario() -> None:
        try:
            await admin_evolution._start_job("verify", "p1", None)
            raise AssertionError("expected HTTPException")
        except HTTPException as exc:
            assert exc.status_code == 409
        assert admin_evolution._job is None

    asyncio.run(_scenario())
