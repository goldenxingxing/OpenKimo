"""The computer-use session: reserved workspace, title and agent identity.

These pin the create path that the 电脑操作 entry uses. It used to pass the
request *body* where a Starlette ``Request`` was expected, so on a fresh install
(no ``last_work_dir``) creating the session raised ``AttributeError`` → 500.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.api.sessions import CreateSessionRequest
from kimo_cli.web.store.sessions import load_session_agent_name

if TYPE_CHECKING:
    from fastapi import Request


def _http_request(startup_dir: Path | None = None) -> Request:
    """A stand-in for the caller's connection, with the app's startup dir."""
    state = SimpleNamespace(startup_dir=str(startup_dir) if startup_dir else None)
    return cast(
        "Request", SimpleNamespace(cookies={}, headers={}, app=SimpleNamespace(state=state))
    )


@pytest.fixture
def isolated_share_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    share_dir = tmp_path / "share"
    share_dir.mkdir()

    def _get_share_dir() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", _get_share_dir)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", _get_share_dir)
    return share_dir


@pytest.fixture
def no_last_work_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh install: metadata has never recorded a work dir."""
    monkeypatch.setattr(
        sessions_api,
        "load_metadata",
        lambda: SimpleNamespace(last_work_dir=None, work_dirs=[]),
    )


@pytest.mark.anyio
async def test_computer_session_on_a_fresh_install_uses_the_startup_dir(
    isolated_share_dir: Path,
    no_last_work_dir: None,
    tmp_path: Path,
) -> None:
    startup = tmp_path / "startup"
    startup.mkdir()

    result = await sessions_api.create_session(
        _http_request(startup),
        CreateSessionRequest(agent_name="computer"),
    )

    assert result.work_dir == str(startup / sessions_api.COMPUTER_WORKSPACE_NAME)
    assert result.agent_name == "computer"
    assert result.title == sessions_api.COMPUTER_SESSION_TITLE
    assert result.session_dir is not None
    cfg = json.loads((Path(result.session_dir) / "session_config.json").read_text())
    assert cfg["agent_name"] == "computer"


@pytest.mark.anyio
async def test_a_plain_session_cannot_use_the_reserved_workspace(
    isolated_share_dir: Path,
    no_last_work_dir: None,
    tmp_path: Path,
) -> None:
    from fastapi import HTTPException

    startup = tmp_path / "startup"
    startup.mkdir()
    reserved = startup / sessions_api.COMPUTER_WORKSPACE_NAME
    reserved.mkdir()

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api.create_session(
            _http_request(startup),
            CreateSessionRequest(work_dir=str(reserved)),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_any_directory_named_cua_workspace_is_reserved(
    isolated_share_dir: Path,
    no_last_work_dir: None,
    tmp_path: Path,
) -> None:
    """Name-based on purpose: the reserved *path* is derived from mutable metadata.

    ``last_work_dir`` is rewritten by every session create, so after the user
    opens a chat in B the recomputed reserved path is ``B/cua_workspace`` and a
    create in the still-live ``A/cua_workspace`` would slip through. Rejecting
    the name everywhere is the price of closing that hole.
    """
    from fastapi import HTTPException

    startup = tmp_path / "startup"
    startup.mkdir()
    elsewhere = tmp_path / "projects" / sessions_api.COMPUTER_WORKSPACE_NAME
    elsewhere.mkdir(parents=True)

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api.create_session(
            _http_request(startup),
            CreateSessionRequest(work_dir=str(elsewhere)),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_a_padded_agent_name_is_still_a_computer_session(
    isolated_share_dir: Path,
    no_last_work_dir: None,
    tmp_path: Path,
) -> None:
    """``builtin_agent_file`` strips the name, so the session checks must too."""
    startup = tmp_path / "startup"
    startup.mkdir()

    result = await sessions_api.create_session(
        _http_request(startup),
        CreateSessionRequest(agent_name="  computer  "),
    )

    assert result.agent_name == "computer"
    assert result.work_dir == str(startup / sessions_api.COMPUTER_WORKSPACE_NAME)


def test_a_discovered_spec_does_not_report_the_agents_directory_as_its_name(
    tmp_path: Path,
) -> None:
    """Discovered specs are ``<name>.yaml``: the parent dir is always "agents"."""
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    discovered = tmp_path / "work" / ".kimo" / "agents" / "reviewer.yaml"
    (session_dir / "session_config.json").write_text(
        json.dumps({"agent_spec_path": str(discovered)}), encoding="utf-8"
    )

    assert load_session_agent_name(session_dir) is None

    (session_dir / "session_config.json").write_text(
        json.dumps({"agent_spec_path": str(discovered), "agent_name": "reviewer"}),
        encoding="utf-8",
    )
    assert load_session_agent_name(session_dir) == "reviewer"


def test_a_builtin_spec_still_reports_its_directory_name(tmp_path: Path) -> None:
    """Sessions created before ``agent_name`` was persisted keep working."""
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    builtin = tmp_path / "agents" / "computer" / "agent.yaml"
    builtin.parent.mkdir(parents=True)
    builtin.write_text("version: 1\n", encoding="utf-8")
    (session_dir / "session_config.json").write_text(
        json.dumps({"agent_spec_path": str(builtin)}), encoding="utf-8"
    )

    assert load_session_agent_name(session_dir) == "computer"


@pytest.mark.anyio
async def test_the_reserved_workspace_is_created_with_its_parents(
    isolated_share_dir: Path,
    no_last_work_dir: None,
    tmp_path: Path,
) -> None:
    """A startup dir that does not exist yet must not make the create fail."""
    startup = tmp_path / "deep" / "startup"

    result = await sessions_api.create_session(
        _http_request(startup),
        CreateSessionRequest(agent_name="computer"),
    )

    assert Path(result.work_dir or "").is_dir()


@pytest.mark.anyio
async def test_the_reserved_workspace_stays_blocked_after_the_last_work_dir_moves(
    isolated_share_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The guard must not depend on the *current* ``last_work_dir``.

    Every session create rewrites that global. Deriving the reserved path from it
    meant a create in the still-live workspace passed the guard as soon as the
    user had opened a chat somewhere else.
    """
    from fastapi import HTTPException

    startup = tmp_path / "startup"
    startup.mkdir()
    reserved = startup / sessions_api.COMPUTER_WORKSPACE_NAME
    reserved.mkdir()
    elsewhere = tmp_path / "B"
    elsewhere.mkdir()
    monkeypatch.setattr(
        sessions_api,
        "load_metadata",
        lambda: SimpleNamespace(last_work_dir=str(elsewhere), work_dirs=[]),
    )

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api.create_session(
            _http_request(startup),
            CreateSessionRequest(work_dir=str(reserved)),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_startup_dir_walks_out_of_a_nested_reserved_workspace(
    isolated_share_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Older builds could nest cua_workspace inside itself; one level was not enough."""
    nested = (
        tmp_path
        / "A"
        / sessions_api.COMPUTER_WORKSPACE_NAME
        / (sessions_api.COMPUTER_WORKSPACE_NAME)
    )
    nested.mkdir(parents=True)
    monkeypatch.setattr(
        sessions_api,
        "load_metadata",
        lambda: SimpleNamespace(last_work_dir=str(nested), work_dirs=[]),
    )

    assert await sessions_api.get_startup_dir(_http_request(tmp_path)) == str(tmp_path / "A")
