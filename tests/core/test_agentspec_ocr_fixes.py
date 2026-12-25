"""OCR regression tests for non-UTF-8 agent spec handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from kimo_cli.agentspec import discover_user_agent_specs, load_agent_spec
from kimo_cli.exception import AgentSpecError


def test_load_agent_spec_wraps_unicode_decode_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"agent:\n  name: \xff\xfe\n")

    with pytest.raises(AgentSpecError):
        load_agent_spec(bad)


def test_discover_user_agent_specs_skips_undecodable_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    project_agents = tmp_path / "work" / ".kimo" / "agents"
    project_agents.mkdir(parents=True)
    (project_agents / "bad.yaml").write_bytes(b"\xff\xfe\xfa: [\xff")

    specs = discover_user_agent_specs(tmp_path / "work")
    assert "bad" in {spec.name for spec in specs}
