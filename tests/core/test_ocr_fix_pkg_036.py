"""Regression tests for OCR fix package pkg_036.

Covers: session picker loading/error placeholders and Enter guard, Wiki lint
self-links / duplicate claims / provenance labels, docs CI workflow hardening,
Windows packaging options, the dependency-version check script, the evolution
editor proposal guards, and the plugin tool runner.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- session picker


def _session(title: str, session_id: str):
    return SimpleNamespace(
        id=session_id,
        title=title,
        work_dir="/tmp/proj",
        updated_at=datetime(2026, 7, 24, 12, tzinfo=UTC).timestamp(),
    )


def _picker():
    from kaos.path import KaosPath

    from kimo_cli.ui.shell.session_picker import SessionPickerApp

    current = SimpleNamespace(id="cur0", title="Current", work_dir=KaosPath("/tmp/proj"))
    return SessionPickerApp(work_dir=KaosPath("/tmp/proj"), current_session=current)


def _press_enter(picker) -> list[object]:
    from prompt_toolkit.keys import Keys

    for binding in picker._app.key_bindings.bindings:
        if Keys.ControlM in binding.keys:  # "enter" is bound to ControlM
            exited: list[object] = []
            event = SimpleNamespace(
                app=SimpleNamespace(exit=lambda result=None, _exited=exited: _exited.append(result))
            )
            binding.handler(event)
            return exited
    raise AssertionError("no enter binding")


def test_picker_hides_stale_rows_while_reloading() -> None:
    picker = _picker()
    picker._sessions = [_session("Old scope row", "aaaa1111")]
    picker._loading = True

    assert picker._build_values() == [("__empty__", "Loading...")]
    header = "".join(text for _, text in picker._header_fragments())
    assert "0 selected" in header
    assert "loading" in header


def test_picker_error_row_replaces_previous_scope_rows() -> None:
    picker = _picker()
    picker._sessions = [_session("Old scope row", "aaaa1111")]
    picker._load_error = "Failed to load sessions."

    assert picker._build_values() == [("__empty__", "Failed to load sessions.")]


def test_picker_enter_ignores_placeholder_rows() -> None:
    picker = _picker()
    picker._sessions = []
    picker._loading = False
    picker._sync_radio_list()
    assert picker._radio_list.current_value == "__empty__"

    assert _press_enter(picker) == []

    picker._sessions = [_session("Real row", "bbbb2222")]
    picker._sync_radio_list()
    assert _press_enter(picker) == ["bbbb2222"]


def test_picker_header_counts_no_selection_for_placeholder() -> None:
    picker = _picker()
    picker._sessions = [_session("Only row", "cccc3333")]
    picker._radio_list.values = [("__empty__", "Loading...")]
    picker._radio_list.current_value = "__empty__"
    picker._radio_list._selected_index = 0

    header = "".join(text for _, text in picker._header_fragments())
    assert "0 selected" in header


# ---------------------------------------------------------------- wiki lint


def _wiki_page(logical_path: str, body: str, sources: list | None = None) -> str:
    from kimo_cli.wiki.models import WikiPage
    from kimo_cli.wiki.schema import render_page

    now = datetime(2026, 7, 24, 12, tzinfo=UTC)
    page = WikiPage(
        logical_path=logical_path,
        title=logical_path.rsplit("/", 1)[1].removesuffix(".md"),
        created=now,
        updated=now,
        tags=["lint"],
        sources=sources or [],
        revision=1,
        body=body,
    )
    return render_page(page)


def _lint(raw_pages: dict[str, str], **kwargs):
    from kimo_cli.wiki.lint import lint_snapshot

    return lint_snapshot(raw_pages, scope=None, **kwargs)


def test_lint_self_link_is_not_an_inbound_link() -> None:
    report = _lint(
        {"concepts/self.md": _wiki_page("concepts/self.md", "me [[concepts/self]]\n")},
        hand_written=frozenset({"concepts/self.md"}),
    )

    assert [issue.code for issue in report.issues] == ["orphan"]


def test_lint_reports_a_repeated_dead_link_once() -> None:
    body = "See [[entities/missing]] and [[entities/missing]] again.\n"
    report = _lint({"concepts/source.md": _wiki_page("concepts/source.md", body)})

    dead = [issue for issue in report.issues if issue.code == "dead_link"]
    assert len(dead) == 1


def test_lint_duplicate_claim_details_identify_the_shared_claim() -> None:
    claim_a = "A durable claim repeated across pages for lint detection A."
    claim_b = "A durable claim repeated across pages for lint detection B."
    raw = {
        "concepts/one.md": _wiki_page("concepts/one.md", f"{claim_a}\n\n{claim_b}\n"),
        "concepts/two.md": _wiki_page("concepts/two.md", f"{claim_a}\n\n{claim_b}\n"),
    }

    issues = [issue for issue in _lint(raw).issues if issue.code == "duplicate_claim"]
    details = {issue.detail for issue in issues}
    assert len(details) == 2
    # Claim keys are casefolded before grouping.
    assert any("detection a" in detail for detail in details)
    assert any("detection b" in detail for detail in details)


def test_lint_bounds_related_paths_of_a_large_duplicate_group() -> None:
    body = "Shared body text that every page repeats verbatim.\n"
    raw = {f"concepts/p{i:02d}.md": _wiki_page(f"concepts/p{i:02d}.md", body) for i in range(12)}

    issues = [issue for issue in _lint(raw).issues if issue.code == "duplicate_hash"]
    assert issues
    assert all(len(issue.related_paths) <= 8 for issue in issues)


def test_lint_provenance_details_name_workspace_and_path() -> None:
    from kimo_cli.wiki.models import SourceRef

    workspace = "323e4567-e89b-12d3-a456-426614174000"
    source = SourceRef(
        kind="workspace-file",
        workspace_id=workspace,
        path="notes/a.md",
        content_hash="sha256:" + "d" * 64,
    )
    raw = {"concepts/a.md": _wiki_page("concepts/a.md", "text\n", [source, source])}

    issues = [
        issue
        for issue in _lint(raw, resolve_source=lambda _source: None).issues
        if issue.code == "missing_provenance"
    ]
    assert len(issues) == 1
    assert f"{workspace}:notes/a.md" in issues[0].detail


# ---------------------------------------------------------------- ci-docs.yml


def test_ci_docs_workflow_declares_read_only_permissions_and_node_24() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci-docs.yml").read_text(encoding="utf-8"))

    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["build"]["steps"]
    setup = next(
        step for step in steps if str(step.get("uses", "")).startswith("actions/setup-node")
    )
    assert str(setup["with"]["node-version"]) == "24"
    assert setup["with"]["cache"] == "npm"
    assert setup["with"]["cache-dependency-path"] == "docs/package-lock.json"
    assert not any(str(step.get("uses", "")).startswith("actions/cache") for step in steps)


# ---------------------------------------------------------------- build_windows


def test_build_windows_reads_toml_as_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_windows = _load_module(
        "ocr_fix_pkg_036_build_windows", ROOT / "packaging/build_windows.py"
    )
    path = tmp_path / "brand.toml"
    path.write_text('[app]\ncopyright = "\u00a9 2026 ACME"\n', encoding="utf-8")
    seen: dict[str, object] = {}
    original = Path.read_text

    def spy(self, *args, **kwargs):
        seen["encoding"] = kwargs.get("encoding", args[0] if args else None)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)

    assert build_windows._read_toml(path)["app"]["copyright"] == "\u00a9 2026 ACME"
    assert seen["encoding"] == "utf-8"


def test_build_windows_rejects_an_unbundled_python_version() -> None:
    build_windows = _load_module(
        "ocr_fix_pkg_036_build_windows_args", ROOT / "packaging/build_windows.py"
    )

    with pytest.raises(SystemExit):
        build_windows.parse_args(["--py-version", "3.13"])

    config = build_windows.parse_args([])
    assert config.py_version == "3.12"


def test_build_windows_keeps_a_staged_runtime_when_asked(tmp_path: Path) -> None:
    build_windows = _load_module(
        "ocr_fix_pkg_036_build_windows_stage", ROOT / "packaging/build_windows.py"
    )
    staging = tmp_path / "runtime-staging"
    (staging / "runtime" / "python").mkdir(parents=True)
    (staging / "runtime" / "python" / "python.exe").write_bytes(b"mz")
    (staging / "stale.txt").write_text("old", encoding="utf-8")
    (staging / "runtime" / "stale.txt").write_text("old", encoding="utf-8")

    assert build_windows._prepare_staging(staging, keep_runtime=True) is True
    assert (staging / "runtime" / "python" / "python.exe").exists()
    assert not (staging / "stale.txt").exists()
    assert not (staging / "runtime" / "stale.txt").exists()

    assert build_windows._prepare_staging(staging, keep_runtime=False) is False
    assert not (staging / "runtime" / "python").exists()


# ---------------------------------------------------------------- check deps script


def _dep_script():
    return _load_module(
        "ocr_fix_pkg_036_dep_versions", ROOT / "scripts/check_kimo_dependency_versions.py"
    )


def test_find_pinned_dependency_requires_a_name_boundary() -> None:
    script = _dep_script()

    assert script.find_pinned_dependency(["kosong-extra==1.0.0"], "kosong") is None
    assert script.find_pinned_dependency(["kosong==0.55.0"], "kosong") == "0.55.0"
    assert script.find_pinned_dependency(["kosong[contrib]==0.55.0"], "kosong") == "0.55.0"


def test_find_pinned_dependency_ignores_a_marker_suffix() -> None:
    script = _dep_script()

    dep = 'kosong==0.55.0; python_version >= "3.12"'
    assert script.find_pinned_dependency([dep], "kosong") == "0.55.0"


def test_find_pinned_dependency_skips_non_string_entries() -> None:
    script = _dep_script()

    assert script.find_pinned_dependency([123, "kosong==0.55.0"], "kosong") == "0.55.0"
    assert script.find_pinned_dependency([123], "kosong") is None


def test_dep_script_reports_non_string_dependencies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _dep_script()
    root = tmp_path / "root.toml"
    root.write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\ndependencies = [123]\n', encoding="utf-8"
    )
    other = tmp_path / "other.toml"
    other.write_text('[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8")

    code = _run_main(
        script,
        [
            "--root-pyproject",
            str(root),
            "--kosong-pyproject",
            str(other),
            "--pykaos-pyproject",
            str(other),
        ],
    )
    assert code == 1
    assert "only strings" in capsys.readouterr().err


def _run_main(script, argv: list[str]) -> int:
    old = sys.argv
    sys.argv = ["check_kimo_dependency_versions.py", *argv]
    try:
        return script.main()
    finally:
        sys.argv = old


# ---------------------------------------------------------------- evolution editor


class _Turn:
    outcome = "failed"
    steps = 3
    total_tokens = 100


class _EditorResult:
    usage = None
    message = SimpleNamespace(extract_text=lambda _sep=" ": json.dumps({}))


def _run_propose(monkeypatch: pytest.MonkeyPatch, payload: dict):
    from kimo_cli.evolution import editor
    from kimo_cli.evolution import library as lib

    calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy(fn, *args, **kwargs):
        calls.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    class _Result:
        usage = None

        def __init__(self) -> None:
            self.message = SimpleNamespace(extract_text=lambda _sep=" ": json.dumps(payload))

    async def fake_step(**_kwargs):
        return _Result()

    prompt = Path(__file__).with_name("test_ocr_fix_pkg_036.py")
    monkeypatch.setattr(editor, "EDITOR_SYSTEM_PROMPT", "prompt")
    monkeypatch.setattr(editor, "_default_system_prompt_path", lambda: prompt)
    monkeypatch.setattr(editor, "_evidence_records", lambda: [object()])
    monkeypatch.setattr(lib, "require_enabled", lambda _config: None)
    monkeypatch.setattr(lib, "task_groups", lambda records, pattern=None: [("task", [_Turn()])])
    monkeypatch.setattr(
        editor, "_editor_llm", lambda _config, _model: SimpleNamespace(chat_provider=None)
    )
    monkeypatch.setattr(editor.kosong, "step", fake_step)
    monkeypatch.setattr(editor.asyncio, "to_thread", spy)
    return editor, calls


@pytest.mark.asyncio
async def test_propose_rejects_a_whitespace_only_append(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(default_model="m")
    editor, calls = _run_propose(monkeypatch, {"system_append": "   \n  ", "skills": None})

    with pytest.raises(RuntimeError, match="empty proposal"):
        await editor.propose(config, limit=1)

    # The evidence scan runs off the event loop.
    assert len(calls) >= 2


@pytest.mark.asyncio
async def test_propose_rejects_a_skill_without_valid_frontmatter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SimpleNamespace(default_model="m")
    editor, _ = _run_propose(
        monkeypatch, {"system_append": None, "skills": {"good-name": "no frontmatter here"}}
    )
    with pytest.raises(ValueError, match="without YAML frontmatter"):
        await editor.propose(config, limit=1)

    editor, _ = _run_propose(
        monkeypatch,
        {
            "system_append": None,
            "skills": {"good-name": "---\nname: other-name\ndescription: d\n---\nbody\n"},
        },
    )
    with pytest.raises(ValueError, match="frontmatter name"):
        await editor.propose(config, limit=1)


def test_validate_skill_body_accepts_a_well_formed_skill() -> None:
    from kimo_cli.evolution import editor

    editor._validate_skill_body("good-name", "---\nname: good-name\ndescription: d\n---\nbody\n")


# ---------------------------------------------------------------- plugin tool


def _plugin_tool(command: list[str], approval=None):
    from kimo_cli.config import Config
    from kimo_cli.plugin import PluginToolSpec
    from kimo_cli.plugin.tool import PluginTool

    spec = PluginToolSpec(name="test_tool", description="test", command=command)
    return PluginTool(spec, plugin_dir=ROOT, inject={}, config=Config(), approval=approval)


@pytest.mark.asyncio
async def test_plugin_tool_approval_shows_its_arguments() -> None:
    captured: dict[str, object] = {}

    class RecordingApproval:
        async def request(self, sender, action, description, display=None, **_kwargs):
            from kimo_cli.soul.approval import ApprovalResult

            captured["description"] = description
            captured["display"] = display
            return ApprovalResult(approved=False, feedback="no")

    tool = _plugin_tool([sys.executable, "-c", "print('x')"], approval=RecordingApproval())
    result = await tool(path="secret/file.txt")

    assert result.is_error
    assert "secret/file.txt" in str(captured["description"])
    assert captured["display"]


@pytest.mark.asyncio
async def test_plugin_tool_bounds_its_output(tmp_path: Path) -> None:
    from kimo_cli.plugin import tool as plugin_tool_module

    tool = _plugin_tool([sys.executable, "-c", "import sys; sys.stdout.write('a' * 3000)"])
    original = plugin_tool_module._MAX_OUTPUT_BYTES
    plugin_tool_module._MAX_OUTPUT_BYTES = 1000
    try:
        result = await tool()
    finally:
        plugin_tool_module._MAX_OUTPUT_BYTES = original

    assert len(str(result.output)) < 2000
    assert "truncated" in str(result.output)


@pytest.mark.asyncio
async def test_plugin_tool_kills_its_whole_process_group(tmp_path: Path) -> None:
    script = tmp_path / "spawn_child.py"
    child_pid_file = tmp_path / "child.pid"
    script.write_text(
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(child.pid))\n"
        "sys.stdout.write('started\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    from kimo_cli.plugin import tool as plugin_tool_module

    original_timeout = plugin_tool_module._PLUGIN_TIMEOUT_S
    plugin_tool_module._PLUGIN_TIMEOUT_S = 2
    try:
        tool = _plugin_tool([sys.executable, str(script)])
        result = await tool()
    finally:
        plugin_tool_module._PLUGIN_TIMEOUT_S = original_timeout

    assert result.is_error
    assert "timed out" in str(result.message)

    import os
    import time

    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
    for _ in range(50):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:  # pragma: no cover - the child outlived the kill
        os.kill(child_pid, 9)
        pytest.fail("plugin tool timeout left its child process running")
