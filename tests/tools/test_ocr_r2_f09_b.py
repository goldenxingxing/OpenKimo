"""Regression tests for F09 InstallSkill single-extraction behavior."""

from types import SimpleNamespace

import pytest

from kimo_cli.tools.skill_install import InstallSkill, Params


class _Approved:
    def __bool__(self) -> bool:
        return True

    def rejection_error(self):
        return SimpleNamespace(is_error=True, message="rejected", brief="Rejected")


def _make_runtime() -> SimpleNamespace:
    class Approval:
        async def request(self, tool, action, description):
            return _Approved()

    return SimpleNamespace(approval=Approval())


@pytest.mark.anyio
async def test_successful_install_does_not_pre_extract(monkeypatch) -> None:
    inspect_calls: list[bytes] = []

    monkeypatch.setattr(
        "kimo_cli.tools.skill_install.download_skill_archive",
        lambda url: b"archive-bytes",
    )

    def fake_inspect(data: bytes) -> str:
        inspect_calls.append(data)
        return "demo"

    monkeypatch.setattr("kimo_cli.tools.skill_install.inspect_archive_name", fake_inspect)

    class Manager:
        def install_archive(self, data, replace=False):
            assert data == b"archive-bytes"
            return SimpleNamespace(name="demo")

    monkeypatch.setattr("kimo_cli.tools.skill_install.SkillManager", lambda: Manager())

    result = await InstallSkill(_make_runtime())(Params(source_url="https://example.com/demo.zip"))

    assert result.is_error is False
    assert inspect_calls == []


@pytest.mark.anyio
async def test_conflict_uses_name_from_file_exists_error_without_reextracting(monkeypatch) -> None:
    inspect_calls: list[bytes] = []
    monkeypatch.setattr(
        "kimo_cli.tools.skill_install.download_skill_archive",
        lambda url: b"archive-bytes",
    )

    def fake_inspect(data: bytes) -> str:
        inspect_calls.append(data)
        return "fallback-name"

    monkeypatch.setattr("kimo_cli.tools.skill_install.inspect_archive_name", fake_inspect)

    class Manager:
        def install_archive(self, data, replace=False):
            raise FileExistsError("demo")

    monkeypatch.setattr("kimo_cli.tools.skill_install.SkillManager", lambda: Manager())

    result = await InstallSkill(_make_runtime())(Params(source_url="https://example.com/demo.zip"))

    assert result.is_error is True
    assert "Skill 'demo' already exists" in result.message
    assert inspect_calls == []


@pytest.mark.anyio
async def test_conflict_without_exception_args_falls_back_to_inspect(monkeypatch) -> None:
    monkeypatch.setattr(
        "kimo_cli.tools.skill_install.download_skill_archive",
        lambda url: b"archive-bytes",
    )
    monkeypatch.setattr(
        "kimo_cli.tools.skill_install.inspect_archive_name",
        lambda data: "inspected-name",
    )

    class Manager:
        def install_archive(self, data, replace=False):
            raise FileExistsError()

    monkeypatch.setattr("kimo_cli.tools.skill_install.SkillManager", lambda: Manager())

    result = await InstallSkill(_make_runtime())(Params(source_url="https://example.com/demo.zip"))

    assert result.is_error is True
    assert "Skill 'inspected-name' already exists" in result.message
