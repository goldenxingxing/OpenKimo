"""Regression tests for OCR fix package pkg_034 (open_in API items).

Covers: C1230, C1231, C1232, C1233, C1234.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

from kimo_cli.web.api import open_in as open_in_api

# ---------------------------------------------------------------------------
# C1230: subprocess ValueError (embedded NUL) degrades to an empty list
# ---------------------------------------------------------------------------


def test_c1230_mdfind_matches_degrades_on_value_error(monkeypatch: pytest.MonkeyPatch):
    def boom(*args, **kwargs):
        raise ValueError("embedded null byte")

    monkeypatch.setattr(open_in_api.subprocess, "run", boom)
    assert open_in_api._mdfind_matches("a\x00b") == []


@pytest.mark.anyio
async def test_c1230_resolve_path_survives_nul_in_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def boom(*args, **kwargs):
        raise ValueError("embedded null byte")

    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    monkeypatch.setattr(open_in_api.subprocess, "run", boom)
    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="x\x00y", work_dir=str(tmp_path))
    )
    assert response.found is False


# ---------------------------------------------------------------------------
# C1231: an empty path must not resolve to the work root / server CWD
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_c1231_empty_path_does_not_resolve_to_work_dir(tmp_path: Path):
    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="", work_dir=str(tmp_path))
    )
    assert response.found is False
    assert response.resolved is None


@pytest.mark.anyio
async def test_c1231_open_in_rejects_empty_path(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    with pytest.raises(HTTPException) as excinfo:
        await open_in_api.open_in(open_in_api.OpenInRequest(app="default", path="  "))
    assert excinfo.value.status_code == 400
    assert "empty" in excinfo.value.detail.lower()


# ---------------------------------------------------------------------------
# C1232: Spotlight hits below skipped dirs are dropped, like the BFS
# ---------------------------------------------------------------------------


def test_c1232_mdfind_by_basename_skips_node_modules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    hidden = tmp_path / "node_modules" / "pkg" / "report.docx"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("x", encoding="utf-8")
    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [str(hidden)])
    assert open_in_api._mdfind_by_basename(tmp_path, "report.docx") is None


def test_c1232_mdfind_by_fragments_skips_build_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    hidden = tmp_path / "build" / "PDD000218_initial_analysis.docx"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("x", encoding="utf-8")
    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [str(hidden)])
    frags = ["PDD000218", "initial", "analysis.docx"]
    assert open_in_api._mdfind_by_fragments(tmp_path, frags) is None


def test_c1232_mdfind_global_skips_dependency_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    outside_root = tmp_path / "work"
    outside_root.mkdir()
    hidden = tmp_path / ".venv" / "lib" / "report.docx"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("x", encoding="utf-8")
    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [str(hidden)])
    assert open_in_api._mdfind_global_by_basename(outside_root, "report.docx") is None


# ---------------------------------------------------------------------------
# C1233: fragment fan-out and wall-clock work are bounded
# ---------------------------------------------------------------------------


def test_c1233_fragment_queries_are_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    queries: list[str] = []

    def fake(query: str) -> list[str]:
        queries.append(query)
        return []

    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    monkeypatch.setattr(open_in_api, "_mdfind_matches", fake)
    frags = [f"frag{i}" for i in range(40)]
    assert open_in_api._mdfind_by_fragments(tmp_path, frags) is None
    assert 0 < len(queries) <= open_in_api._MAX_FRAGMENT_QUERIES


# ---------------------------------------------------------------------------
# C1234: launcher commands run under a timeout and timeouts map to a 500
# ---------------------------------------------------------------------------


def test_c1234_run_command_passes_a_timeout(monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, object] = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(open_in_api.subprocess, "run", fake_run)
    open_in_api._run_command(["open", "/tmp"])
    timeout = seen.get("timeout")
    assert isinstance(timeout, (int, float))
    assert 0 < timeout <= 60


@pytest.mark.anyio
async def test_c1234_open_in_maps_timeout_to_http_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(open_in_api.sys, "platform", "darwin")
    target = tmp_path / "note.txt"
    target.write_text("hi", encoding="utf-8")

    def timeout_sync(request, path, *, is_file: bool) -> None:
        raise subprocess.TimeoutExpired(cmd=["open"], timeout=15)

    monkeypatch.setattr(open_in_api, "_open_in_sync", timeout_sync)
    with pytest.raises(HTTPException) as excinfo:
        await open_in_api.open_in(open_in_api.OpenInRequest(app="default", path=str(target)))
    assert excinfo.value.status_code == 500
    assert "Timed out" in excinfo.value.detail
