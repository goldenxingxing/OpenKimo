"""Regression tests for OCR group W02 (C14, C15, C16, M032, C13)."""

from __future__ import annotations

import io
import json
import zipfile
import zlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.skill.archive import extract_skill_archive
from kimo_cli.skill.flow.mermaid import parse_mermaid_flowchart
from kimo_cli.skill.manager import SkillManager
from kimo_cli.web.api import admin
from kimo_cli.web.user_auth import require_admin


def _skill(root: Path, dir_name: str, fm_name: str | None = None) -> Path:
    directory = root / dir_name
    directory.mkdir(parents=True, exist_ok=True)
    declared = fm_name if fm_name is not None else dir_name
    (directory / "SKILL.md").write_text(
        f"---\nname: {declared}\ndescription: test\n---\n",
        encoding="utf-8",
    )
    return directory


def _zip(files: list[tuple[str, str]]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, content in files:
            bundle.writestr(name, content)
    return stream.getvalue()


def _admin_client(monkeypatch: pytest.MonkeyPatch, manager: SkillManager) -> TestClient:
    monkeypatch.setattr(admin, "_skill_manager", lambda: manager)
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
    return TestClient(app)


# --- C16: list_skills enabled matches is_enabled / state_key whitelist ---


def test_list_skills_matches_is_enabled_for_fresh_and_whitelist_states(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    _skill(builtin, "alpha")
    _skill(builtin, "beta")
    manager = SkillManager(builtin, tmp_path / "skill")

    # Fresh install: default all off, not displayed as enabled=True.
    fresh = {s.name: s.enabled for s in manager.list_skills()}
    assert fresh == {"alpha": False, "beta": False}
    for row in manager.list_skills():
        assert row.enabled == manager.is_enabled(row.name)

    manager.enable("alpha")
    by_name = {s.name: s.enabled for s in manager.list_skills()}
    assert by_name == {"alpha": True, "beta": False}
    assert manager.is_enabled("alpha") is True

    manager.disable("alpha")
    by_name = {s.name: s.enabled for s in manager.list_skills()}
    assert by_name == {"alpha": False, "beta": False}

    # Legacy state file without "enabled" key keeps pre-flip opt-out semantics.
    manager.state_file.parent.mkdir(parents=True, exist_ok=True)
    manager.state_file.write_text(
        json.dumps({"version": 1, "disabled": ["beta"], "deleted": [], "revision": 3}),
        encoding="utf-8",
    )
    by_name = {s.name: s.enabled for s in manager.list_skills()}
    assert by_name == {"alpha": True, "beta": False}


def test_list_skills_uses_state_key_for_free_frontmatter_name(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    _skill(builtin, "my-dir", "写作助手")
    manager = SkillManager(builtin, tmp_path / "skill")

    manager.enable("写作助手")
    rows = {s.name: s for s in manager.list_skills()}
    assert rows["写作助手"].enabled is True
    assert manager.is_enabled("写作助手") is True

    manager.disable("写作助手")
    rows = {s.name: s for s in manager.list_skills()}
    assert rows["写作助手"].enabled is False


# --- C14: get() locates free frontmatter names, dir keys, and state keys ---


def test_get_and_admin_actions_support_free_frontmatter_and_dir_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin = tmp_path / "builtin"
    _skill(builtin, "my-dir", "写作助手")
    _skill(builtin, "alpha")
    manager = SkillManager(builtin, tmp_path / "skill")

    assert manager.get("写作助手").name == "写作助手"
    assert manager.get("my-dir").name == "写作助手"
    assert manager.get(" 写作助手 ").name == "写作助手"
    assert manager.get("ALPHA").name == "alpha"

    # Invalid nonexistent names still raise cleanly; valid unknown names raise KeyError.
    with pytest.raises(ValueError):
        manager.get("not a valid name")
    with pytest.raises(KeyError):
        manager.get("ghost-skill")

    # Full HTTP path: _managed_skill_action calls get -> enable/disable -> get.
    client = _admin_client(monkeypatch, manager)
    enabled = client.post("/api/admin/skills/写作助手/enable")
    assert enabled.status_code == 200
    assert enabled.json()["enabled"] is True
    assert manager.is_enabled("写作助手") is True

    disabled = client.post("/api/admin/skills/写作助手/disable")
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert manager.is_enabled("写作助手") is False

    # Disabled orphan row listed in list_skills is also addressable via get.
    manager.state_file.write_text(
        json.dumps({"version": 1, "disabled": ["orphan-skill"], "deleted": [], "revision": 9}),
        encoding="utf-8",
    )
    orphan = next(s for s in manager.list_skills() if s.name == "orphan-skill")
    assert manager.get("orphan-skill") == orphan
    assert orphan.enabled is False


# --- C15: bulk_action tolerates free names and normalizes input identifiers ---


def test_bulk_action_handles_free_names_mixed_with_ascii_and_missing(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    _skill(builtin, "alpha")
    _skill(builtin, "beta")
    _skill(builtin, "my-dir", "写作助手")
    manager = SkillManager(builtin, tmp_path / "skill")

    # Must not crash on the frontmatter name of an unrelated listed row.
    result = manager.bulk_action(["alpha", "写作助手", "ghost", "not a name", "写作助手"], "enable")
    assert result.applied == ("alpha", "写作助手")
    assert result.missing == ("ghost", "not a name")

    rows = {s.name: s.enabled for s in manager.list_skills()}
    assert rows == {"alpha": True, "beta": False, "写作助手": True}
    assert manager.is_enabled("写作助手") is True

    # Directory key as input resolves the row and flips its state_key entry.
    result = manager.bulk_action(["my-dir"], "disable")
    assert result.missing == ()
    assert manager.is_enabled("写作助手") is False
    assert {s.name: s.enabled for s in manager.list_skills()}["写作助手"] is False

    # Opt-in enabled whitelist is updated just like single-skill enable/disable.
    result = manager.bulk_action(["alpha", "beta"], "enable")
    assert result.applied == ("alpha", "beta")
    state = json.loads(manager.state_file.read_text(encoding="utf-8"))
    assert "alpha" in state["enabled"] and "beta" in state["enabled"]


# --- M032: zip corruption translated to ValueError without breaking rollback ---


def test_truncated_and_garbage_zip_raise_value_error(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    with pytest.raises(ValueError) as exc_info:
        extract_skill_archive(b"PK\x03\x04 not really a zip", dest)
    assert isinstance(exc_info.value.__cause__, zipfile.BadZipFile)
    assert not dest.exists()

    good = _zip([("demo/SKILL.md", "---\nname: demo\n---\n")])
    with pytest.raises(ValueError):
        extract_skill_archive(good[: len(good) // 2], dest)


def test_zlib_error_during_extraction_wrapped_in_value_error_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kimo_cli.skill.archive as archive_module

    dest = tmp_path / "existing"
    skill_file = dest / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("original", encoding="utf-8")
    unrelated = dest / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")

    data = _zip(
        [
            ("demo/a-first.txt", "A" * 4096),
            ("demo/SKILL.md", "---\nname: demo\n---\n"),
        ]
    )
    real_open = archive_module.zipfile.ZipFile.open
    opens = 0

    class _CorruptReader:
        def __init__(self, src):
            self._src = src

        def read(self, n=-1):
            raise zlib.error("Error -3 while decompressing data: invalid data check")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._src.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._src, name)

    def _corrupt_second(self, name, mode="r", pwd=None, *, force_zip64=False):
        src = real_open(self, name, mode, pwd, force_zip64=force_zip64)
        if mode != "r":
            return src
        nonlocal opens
        opens += 1
        return _CorruptReader(src) if opens == 2 else src

    monkeypatch.setattr(archive_module.zipfile.ZipFile, "open", _corrupt_second)

    with pytest.raises(ValueError, match="corrupt ZIP") as exc_info:
        extract_skill_archive(data, dest)
    assert isinstance(exc_info.value.__cause__, zlib.error)

    # Rollback restored pre-existing files and removed partial new files/dirs.
    assert skill_file.read_text(encoding="utf-8") == "original"
    assert not (dest / "demo" / "a-first.txt").exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"


def test_admin_upload_corrupt_zip_returns_400_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = SkillManager(tmp_path / "builtin", tmp_path / "writable")
    client = _admin_client(monkeypatch, manager)

    response = client.post(
        "/api/admin/skills/upload",
        files={"file": ("broken.zip", b"definitely not a zip archive", "application/zip")},
    )
    assert response.status_code == 400
    assert response.json()["detail"]

    # Corrupted deflate stream inside an otherwise valid central directory.
    raw = bytearray(
        _zip([("demo/SKILL.md", "---\nname: demo\ndescription: " + "x" * 500 + "\n---\n")])
    )
    # Flip bytes inside the first local file data region (after 30-byte header + name).
    name_len = int.from_bytes(raw[26:28], "little")
    extra_len = int.from_bytes(raw[28:30], "little")
    data_start = 30 + name_len + extra_len
    for i in range(data_start + 2, min(data_start + 40, len(raw) - 22)):
        raw[i] ^= 0xFF
    response2 = client.post(
        "/api/admin/skills/upload",
        files={"file": ("corrupt.zip", bytes(raw), "application/zip")},
    )
    assert response2.status_code == 400
    assert response2.json()["detail"]


# --- C13: mermaid arrow detection ignores '>' inside labels ---


@pytest.mark.parametrize(
    "edge, expected_label",
    [
        ('BEGIN --> B["count > 0"]', "count > 0"),
        ("BEGIN --> B[a > b]", "a > b"),
        ('BEGIN --> B["say \\"hi\\" > 0"]', 'say "hi" > 0'),
        ('BEGIN --> B["x --> y"]', "x --> y"),
    ],
)
def test_mermaid_label_with_greater_than_is_not_mistaken_for_arrow(
    edge: str, expected_label: str
) -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                edge,
                "B --> END",
            ]
        )
    )
    b_nodes = [n for n in flow.nodes.values() if n.id == "B"]
    assert len(b_nodes) == 1
    assert b_nodes[0].label == expected_label
    assert flow.begin_id in ("BEGIN", "A")
    assert flow.end_id == "END"
    assert flow.outgoing["BEGIN"][0].dst == "B"
    assert flow.outgoing["B"][0].dst == "END"


def test_mermaid_source_label_and_pipe_edge_label_with_greater_than() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                'A["start > now"]',
                "BEGIN --> A",
                'A -->|score > 1| B["count > 0"]',
                "B --> C([END])",
            ]
        )
    )
    assert flow.nodes["A"].label == "start > now"
    assert flow.nodes["B"].label == "count > 0"
    assert flow.outgoing["A"][0].label == "score > 1"
    assert flow.outgoing["A"][0].dst == "B"
