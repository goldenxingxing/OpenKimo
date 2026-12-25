"""V115 regression: bare-filename tail must not be re-anchored onto an unrelated ancestor file."""

from __future__ import annotations

import pytest

from kimo_cli.web.api import open_in as open_in_api


@pytest.mark.anyio
async def test_missing_absolute_path_does_not_hit_ancestor_basename_decoy(tmp_path) -> None:
    work_dir = tmp_path / "ws"
    work_dir.mkdir()
    decoy = tmp_path / "missing.txt"
    decoy.write_text("unrelated", encoding="utf-8")

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path=str(work_dir / "missing.txt"), work_dir=str(work_dir))
    )
    assert response.resolved != str(decoy)


@pytest.mark.anyio
async def test_missing_absolute_path_bare_tail_skips_ancestor_reanchor_when_basename_off(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [])
    work_dir = tmp_path / "ws"
    sub = work_dir / "docs"
    sub.mkdir(parents=True)
    decoy = tmp_path / "missing.txt"
    decoy.write_text("unrelated", encoding="utf-8")

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(
            path=str(work_dir / "docs" / "missing.txt"), work_dir=str(work_dir)
        )
    )
    assert str(decoy) != response.resolved


@pytest.mark.anyio
async def test_multisegment_sibling_ancestor_reanchor_still_works(tmp_path) -> None:
    docs = tmp_path / "Documents"
    work_dir = docs / "OpenKimo"
    work_dir.mkdir(parents=True)
    real = docs / "other_ws" / "out" / "note.md"
    real.parent.mkdir(parents=True)
    real.write_text("ok", encoding="utf-8")
    cited = work_dir / "other_ws" / "out" / "note.md"

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path=str(cited), work_dir=str(work_dir))
    )
    assert response.found is True
    assert response.resolved == str(real.resolve())
