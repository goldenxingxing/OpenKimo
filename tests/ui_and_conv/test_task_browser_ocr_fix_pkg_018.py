"""Regression tests for the OCR fix package pkg_018 (task browser)."""

from __future__ import annotations

import time
from pathlib import Path

from kosong.tooling.empty import EmptyToolset
from prompt_toolkit.output import DummyOutput

from kimo_cli.background import TaskRuntime, TaskSpec, TaskStatus
from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui.shell import task_browser as task_browser_module
from kimo_cli.ui.shell.task_browser import TaskBrowserApp, TaskBrowserModel


def _make_soul(runtime: Runtime, tmp_path: Path) -> KimoSoul:
    agent = Agent(
        name="Test Agent",
        system_prompt="Test system prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    return KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))


def _write_task(
    runtime: Runtime,
    task_id: str,
    *,
    status: TaskStatus,
    output: str = "",
) -> TaskSpec:
    spec = TaskSpec(
        id=task_id,
        kind="bash",
        session_id=runtime.session.id,
        description="build",
        tool_call_id="tool-task",
        command="make build",
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(runtime.session.work_dir),
        timeout_s=60,
        created_at=time.time(),
    )
    store = runtime.background_tasks.store
    store.create_task(spec)
    store.output_path(task_id).write_text(output, encoding="utf-8")
    store.write_runtime(
        task_id,
        TaskRuntime(
            status=status,
            started_at=time.time() - 10,
            updated_at=time.time(),
            finished_at=time.time()
            if status in {"completed", "failed", "killed", "lost"}
            else None,
        ),
    )
    return spec


def test_detail_text_omits_terminal_reason_for_running_task(
    runtime: Runtime, tmp_path: Path
) -> None:
    soul = _make_soul(runtime, tmp_path)
    _write_task(runtime, "b1234567", status="running", output="working\n")
    model = TaskBrowserModel(soul=soul)
    model.refresh("b1234567")

    detail = model.detail_text("b1234567")
    assert "Terminal reason" not in detail
    assert "Status: running" in detail

    _write_task(runtime, "b1234568", status="completed", output="done\n")
    model.refresh("b1234568")
    assert "Terminal reason: completed" in model.detail_text("b1234568")


def test_preview_text_survives_output_read_failure(
    runtime: Runtime, tmp_path: Path, monkeypatch
) -> None:
    soul = _make_soul(runtime, tmp_path)
    _write_task(runtime, "b1234567", status="running", output="line\n")
    model = TaskBrowserModel(soul=soul)
    model.refresh("b1234567")

    def fail(*_args, **_kwargs):
        raise OSError("output vanished")

    monkeypatch.setattr(type(model.manager), "tail_output", fail)
    assert model.preview_text("b1234567") == "[output unavailable]"


def test_full_output_reports_line_truncation(runtime: Runtime, tmp_path: Path) -> None:
    soul = _make_soul(runtime, tmp_path)
    lines = task_browser_module._FULL_OUTPUT_MAX_LINES + 1
    _write_task(
        runtime,
        "b1234567",
        status="completed",
        output="\n".join(f"line {i}" for i in range(lines)),
    )
    model = TaskBrowserModel(soul=soul)
    model.refresh("b1234567")

    output = model.full_output("b1234567")
    assert output.startswith(f"[showing last {task_browser_module._FULL_OUTPUT_MAX_LINES} lines]")
    assert "line 0" not in output.splitlines()
    assert f"line {lines - 1}" in output.splitlines()


def test_full_output_survives_missing_output_file(
    runtime: Runtime, tmp_path: Path, monkeypatch
) -> None:
    soul = _make_soul(runtime, tmp_path)
    _write_task(runtime, "b1234567", status="completed", output="done\n")
    model = TaskBrowserModel(soul=soul)
    model.refresh("b1234567")

    # The output file can disappear between the task lookup and the read.
    runtime.background_tasks.store.output_path("b1234567").unlink()
    assert model.full_output("b1234567") == "[no output available]"


async def test_show_output_runs_in_executor_and_reports_failure(
    runtime: Runtime, tmp_path: Path, monkeypatch
) -> None:
    soul = _make_soul(runtime, tmp_path)
    _write_task(runtime, "b1234567", status="completed", output="done\n")
    app = TaskBrowserApp(soul, output=DummyOutput())
    app._model.refresh("b1234567")

    seen: dict[str, object] = {}

    async def fake_run_in_terminal(func, in_executor=False):
        seen["in_executor"] = in_executor
        func()
        raise RuntimeError("terminal exploded")

    monkeypatch.setattr(task_browser_module, "run_in_terminal", fake_run_in_terminal)

    await app._show_output_in_terminal("b1234567")

    assert seen["in_executor"] is True
    assert "Could not show output" in app._model.current_message()


def test_toggle_filter_only_filters_in_memory(
    runtime: Runtime, tmp_path: Path, monkeypatch
) -> None:
    soul = _make_soul(runtime, tmp_path)
    _write_task(runtime, "b1234567", status="running", output="ok\n")
    _write_task(runtime, "b1234568", status="completed", output="ok\n")
    app = TaskBrowserApp(soul, output=DummyOutput())

    def fail_reconcile(*_args, **_kwargs):
        raise AssertionError("filtering must not rescan disk")

    monkeypatch.setattr(type(app._model.manager), "reconcile", fail_reconcile)
    monkeypatch.setattr(type(app._model.manager), "list_tasks", fail_reconcile)

    app._toggle_filter()
    assert app._model.filter_mode == "active"
    assert [task_id for task_id, _label in app._task_list.values] == ["b1234567"]


def test_q_binding_is_ignored_while_stop_is_pending(runtime: Runtime, tmp_path: Path) -> None:
    soul = _make_soul(runtime, tmp_path)
    app = TaskBrowserApp(soul, output=DummyOutput())
    kb = app._app.key_bindings
    assert kb is not None

    definitions = [
        binding
        for binding in kb.bindings
        if tuple(getattr(key, "value", key) for key in binding.keys) == ("q",)
    ]
    assert len(definitions) == 1
    assert definitions[0].filter is not None
