"""Phase-2 batch 3b: real version in wire/acp/slash, normalization, CI dedupe."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load_yaml(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


def test_slash_version_reports_the_installed_package_version(monkeypatch, capsys) -> None:
    import kimo_cli.constant as constant
    from kimo_cli.ui.shell import slash

    monkeypatch.setattr(constant, "get_version", lambda: "9.9.9")
    slash.version(None, "")  # type: ignore[arg-type]
    assert "kimo, version 9.9.9" in capsys.readouterr().out


def test_wire_normalization_matches_the_real_server_name() -> None:
    import sys

    sys.path.insert(0, str(ROOT))
    from tests_e2e import wire_helpers

    assert wire_helpers._normalize_server_version(
        {"server": {"name": "OpenKimo", "version": "1.2.3"}}
    ) == {"server": {"name": "OpenKimo", "version": "<VERSION>"}}
    # An unrelated server name must keep its version.
    other = {"server": {"name": "Something Else", "version": "1.2.3"}}
    assert wire_helpers._normalize_server_version(other) == other


def test_wire_and_acp_report_get_version_not_the_compat_identity() -> None:
    wire = (ROOT / "src/kimo_cli/wire/server.py").read_text(encoding="utf-8")
    acp = (ROOT / "src/kimo_cli/acp/server.py").read_text(encoding="utf-8")
    assert '"name": NAME, "version": get_version()' in wire
    assert "version=get_version()" in acp


def test_web_requires_node_that_supports_strip_types() -> None:
    package = json.loads((ROOT / "web/package.json").read_text(encoding="utf-8"))
    assert package["engines"]["node"] == ">=22.6"


def test_kimo_cli_workflows_build_web_on_node_24() -> None:
    for name in (
        ".github/workflows/ci-kimo-cli.yml",
        ".github/workflows/release-kimo-cli.yml",
    ):
        workflow = _load_yaml(name)
        nodes = []
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/setup-node"):
                    nodes.append(str(step["with"]["node-version"]))
        assert nodes, name
        assert all(n == "24" for n in nodes), (name, nodes)


def test_ci_has_no_duplicate_test_job_and_docker_build_depends_on_backend() -> None:
    workflow = _load_yaml(".github/workflows/ci.yml")
    jobs = workflow["jobs"]
    assert "kimo-cli-tests" not in jobs
    assert jobs["docker-build"]["needs"] == ["frontend", "backend"]
    backend_steps = "\n".join(str(s.get("run", "")) for s in jobs["backend"]["steps"])
    assert "assert sys.version_info[:2] == (3, 12)" in backend_steps
