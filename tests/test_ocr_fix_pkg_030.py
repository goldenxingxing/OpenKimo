"""Regression tests for OCR fix package pkg_030."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
from kosong.message import ContentPart, Message, TextPart, ToolCall
from kosong.tooling import (
    CallableTool,
    ParametersType,
    ToolOk,
    ToolResult,
    ToolReturnValue,
)
from kosong.tooling.error import ToolParseError
from kosong.tooling.simple import SimpleToolset
from pydantic import AnyUrl, SecretStr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging" / "app_main"))

import dotenv_io  # noqa: E402

# ---------------------------------------------------------------------------
# kosong: ContentPart registry / Message serialization
# ---------------------------------------------------------------------------


def test_c0632_duplicate_content_part_type_is_rejected() -> None:
    with pytest.raises(ValueError, match="already registered"):

        class _ShadowText(TextPart):
            type: str = "text"


def test_c0632_first_registration_of_a_new_type_still_works() -> None:
    class _NewPart(ContentPart):
        type: str = "pkg030_new_part"

    assert Message(role="user", content=[_NewPart()]).content[0].__class__ is _NewPart


def test_c0633_text_part_with_cwd_is_not_collapsed() -> None:
    msg = Message(role="assistant", content=[TextPart(text="hi", cwd="/repo/sub")])

    dump = msg.model_dump()

    assert isinstance(dump["content"], list)
    assert dump["content"][0]["cwd"] == "/repo/sub"
    restored = Message.model_validate(dump)
    assert isinstance(restored.content[0], TextPart)
    assert restored.content[0].cwd == "/repo/sub"

    plain = Message(role="assistant", content=[TextPart(text="hi")])
    assert plain.model_dump()["content"] == "hi"


def test_c0633_text_part_subclass_is_not_flattened() -> None:
    class _CustomText(TextPart):
        type: str = "pkg030_custom_text"
        extra: str = ""

    msg = Message(role="assistant", content=[_CustomText(text="hi", extra="x")])

    dump = msg.model_dump()

    assert isinstance(dump["content"], list)
    assert dump["content"][0]["type"] == "pkg030_custom_text"
    assert dump["content"][0]["extra"] == "x"


# ---------------------------------------------------------------------------
# kosong: MCP content conversion
# ---------------------------------------------------------------------------


def test_c0637_resource_link_rejects_non_http_scheme() -> None:
    import mcp.types
    from kosong.tooling.mcp import convert_mcp_content

    link = mcp.types.ResourceLink(
        type="resource_link",
        uri=AnyUrl("file:///etc/hosts.png"),
        name="local",
        mimeType="image/png",
    )

    with pytest.raises(ValueError, match="scheme"):
        convert_mcp_content(link)


def test_c0637_resource_link_http_is_converted() -> None:
    import mcp.types
    from kosong.message import ImageURLPart
    from kosong.tooling.mcp import convert_mcp_content

    link = mcp.types.ResourceLink(
        type="resource_link",
        uri=AnyUrl("https://example.test/a.png"),
        name="remote",
        mimeType="image/png",
    )

    part = convert_mcp_content(link)

    assert isinstance(part, ImageURLPart)
    assert part.image_url.url == "https://example.test/a.png"


def test_c0638_unsupported_image_subtype_is_rejected() -> None:
    import mcp.types
    from kosong.tooling.mcp import convert_mcp_content

    image = mcp.types.ImageContent(type="image", data="PHN2Zy8+", mimeType="image/svg+xml")
    with pytest.raises(ValueError, match="Unsupported mime type"):
        convert_mcp_content(image)

    blob = mcp.types.EmbeddedResource(
        type="resource",
        resource=mcp.types.BlobResourceContents(
            uri=AnyUrl("file:///a.svg"),
            mimeType="image/svg+xml",
            blob="PHN2Zy8+",
        ),
    )
    with pytest.raises(ValueError, match="Unsupported mime type"):
        convert_mcp_content(blob)


def test_c0638_supported_image_subtypes_still_convert() -> None:
    import mcp.types
    from kosong.message import ImageURLPart
    from kosong.tooling.mcp import convert_mcp_content

    for mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
        part = convert_mcp_content(mcp.types.ImageContent(type="image", data="AAAA", mimeType=mime))
        assert isinstance(part, ImageURLPart)


# ---------------------------------------------------------------------------
# kosong: SimpleToolset annotation resolution / JSON parse guard
# ---------------------------------------------------------------------------


class _QuotedAnnotationsTool(CallableTool):
    name: str = "pkg030_quoted"
    description: str = "tool with quoted annotations"
    parameters: ParametersType = {"type": "object", "properties": {}}

    @override
    async def __call__(self, x: "_TypeCheckingOnlyType") -> "ToolOk":  # noqa: F821, UP037
        return ToolOk(output="ok")


class _PlainReturnTool(CallableTool):
    name: str = "pkg030_plain"
    description: str = "tool with a plain return annotation"
    parameters: ParametersType = {"type": "object", "properties": {}}

    @override
    async def __call__(self) -> ToolReturnValue:
        return ToolOk(output="ok")


class _WrongReturnTool(CallableTool):
    name: str = "pkg030_wrong"
    description: str = "tool returning a string"
    parameters: ParametersType = {"type": "object", "properties": {}}

    @override
    async def __call__(self) -> str:
        return "nope"  # type: ignore[return-value]


def test_c0639_quoted_forward_ref_and_unresolvable_param_annotation_are_accepted() -> None:
    toolset = SimpleToolset()
    toolset += _QuotedAnnotationsTool()
    toolset += _PlainReturnTool()

    assert {tool.name for tool in toolset.tools} == {"pkg030_quoted", "pkg030_plain"}


def test_c0639_non_tool_return_value_annotation_still_rejected() -> None:
    toolset = SimpleToolset()
    with pytest.raises(TypeError, match="ToolReturnValue"):
        toolset += _WrongReturnTool()


def test_c0640_deeply_nested_arguments_return_parse_error() -> None:
    toolset = SimpleToolset([_PlainReturnTool()])
    call = ToolCall(
        id="deep#1",
        function=ToolCall.FunctionBody(name="pkg030_plain", arguments="[" * 50000 + "]" * 50000),
    )

    result = toolset.handle(call)

    assert isinstance(result, ToolResult)
    assert isinstance(result.return_value, ToolParseError)


# ---------------------------------------------------------------------------
# dotenv_io
# ---------------------------------------------------------------------------


def test_c0658_quote_is_bash_literal_and_round_trips(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    values = {
        "OPENAI_API_KEY": "abc`id`def",
        "ANTHROPIC_API_KEY": "sk-test$(touch PWNED_pkg030)",
        "OPENAI_BASE_URL": "https://example.test/v1?a=1&b=2",
        "LLM_PROVIDERS": 'C:\\Users\\foo "q" $HOME',
        "KIMO_WEB_PORT": "it's ok",
    }

    dotenv_io.write_env(env_file, values)

    assert dotenv_io.read_env(env_file) == values
    if os.name == "posix":
        sourced = subprocess.run(
            ["/bin/bash", "-c", f"set -a; source {env_file}; env"],
            capture_output=True,
            text=True,
            check=False,
        )
        sourced_env = dict(
            line.split("=", 1) for line in sourced.stdout.splitlines() if "=" in line
        )
        for key, value in values.items():
            assert sourced_env.get(key) == value
        assert not (Path.cwd() / "PWNED_pkg030").exists()


def test_c0658_multiline_value_is_rejected(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"

    with pytest.raises(ValueError, match="line breaks"):
        dotenv_io.write_env(env_file, {"LLM_PROVIDERS": "a\nb=1"})
    with pytest.raises(ValueError, match="line breaks"):
        dotenv_io.write_env(env_file, {"LLM_PROVIDERS": "a\u2028b"})


def test_c0659_lossy_decode_refuses_to_rewrite(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"OPENAI_API_KEY=bad\xff\xfekey\nKIMO_WEB_PORT=1\n")

    with pytest.raises(ValueError, match="cannot be decoded"):
        dotenv_io.write_env(env_file, {"KIMO_WEB_PORT": "5494"})

    assert env_file.read_bytes() == b"OPENAI_API_KEY=bad\xff\xfekey\nKIMO_WEB_PORT=1\n"


def test_c0659_concurrent_writes_keep_every_update(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    dotenv_io.write_env(env_file, {"OPENAI_API_KEY": "a", "ANTHROPIC_API_KEY": "b"})
    errors: list[BaseException] = []

    def write(key: str, value: str) -> None:
        try:
            dotenv_io.write_env(env_file, {key: value})
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    threads = [
        threading.Thread(target=write, args=("OPENAI_API_KEY", "new-a")),
        threading.Thread(target=write, args=("ANTHROPIC_API_KEY", "new-b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert dotenv_io.read_env(env_file) == {
        "OPENAI_API_KEY": "new-a",
        "ANTHROPIC_API_KEY": "new-b",
    }


# ---------------------------------------------------------------------------
# scripts/build_vis.py, scripts/inject_build_sha.py, scripts/start-sandbox.sh
# ---------------------------------------------------------------------------


def _load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"pkg030_{name}", ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_c0052_missing_node_reports_to_stderr(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    build_vis = _load_script("build_vis")
    monkeypatch.setattr(build_vis.shutil, "which", lambda name: None)

    assert build_vis.check_node_version() is False
    assert "node" in capsys.readouterr().err.lower()


def test_c0715_stale_lockfile_triggers_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_vis = _load_script("build_vis")
    vis_dir = tmp_path / "vis"
    node_modules = vis_dir / "node_modules"
    node_modules.mkdir(parents=True)
    manifest = vis_dir / "package-lock.json"
    manifest.write_text("{}", encoding="utf-8")
    stamp = node_modules / ".package-lock.json"
    stamp.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(build_vis, "VIS_MANIFESTS", (vis_dir / "package.json", manifest))
    monkeypatch.setattr(build_vis, "INSTALL_STAMP", stamp)

    old = time.time() - 100
    os.utime(stamp, (old, old))
    assert build_vis.vis_dependencies_are_stale() is True

    os.utime(manifest, (old - 10, old - 10))
    assert build_vis.vis_dependencies_are_stale() is False

    stamp.unlink()
    assert build_vis.vis_dependencies_are_stale() is True


def test_c0715_missing_dev_dependency_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_vis = _load_script("build_vis")
    node_modules = tmp_path / "node_modules"
    (node_modules / "vite").mkdir(parents=True)
    (node_modules / "vite" / "client.d.ts").write_text("", encoding="utf-8")
    (node_modules / "typescript" / "lib").mkdir(parents=True)
    (node_modules / "typescript" / "lib" / "typescript.d.ts").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        build_vis,
        "REQUIRED_VIS_TYPE_FILES",
        (
            node_modules / "vite" / "client.d.ts",
            node_modules / "typescript" / "lib" / "typescript.d.ts",
            node_modules / "@vitejs" / "plugin-react" / "package.json",
        ),
    )

    assert build_vis.has_required_vis_type_files() is False


def test_c0060_inject_build_sha_writes_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inject = _load_script("inject_build_sha")
    target_dir = tmp_path / "src" / "kimo_cli"
    target_dir.mkdir(parents=True)
    monkeypatch.setattr(inject, "_resolve_project_root", lambda: tmp_path)
    monkeypatch.setattr(inject, "_detect_remote", lambda: "git.example.test/项目")
    monkeypatch.setattr(inject, "_detect_sha", lambda: "abc123")

    assert inject.main() == 0

    raw = (target_dir / "_build_info.py").read_bytes()
    assert raw.decode("utf-8") == "BUILD_SHA = 'git.example.test/项目@abc123'\n"


def test_c0068_display_loop_checks_xvfb_liveness() -> None:
    script = (ROOT / "scripts" / "start-sandbox.sh").read_text(encoding="utf-8")

    loop_body = script.split("display_ready=false", 1)[1].split("done", 1)[0]
    assert 'kill -0 "$XVFB_PID"' in loop_body
    assert "xdotool getdisplaygeometry" in loop_body


def test_c0744_browser_guard_startup_is_polled() -> None:
    script = (ROOT / "scripts" / "start-sandbox.sh").read_text(encoding="utf-8")

    guard = script.split("browser_ready=false", 1)[1].split("done", 1)[0]
    assert 'kill -0 "$BROWSER_PID"' in guard
    assert "127.0.0.1:9222/json/version" in guard
    assert "sleep 0.5\n    if ! kill -0" not in script


# ---------------------------------------------------------------------------
# kimo_cli.acp.kaos
# ---------------------------------------------------------------------------


def _text_kaos(content: str) -> Any:
    from kimo_cli.acp.kaos import ACPKaos

    client = SimpleNamespace(
        read_text_file=AsyncMock(return_value=SimpleNamespace(content=content)),
        write_text_file=AsyncMock(),
    )
    fallback = SimpleNamespace(
        readtext=AsyncMock(return_value="local"),
        writetext=AsyncMock(return_value=1),
    )
    capabilities = SimpleNamespace(fs=SimpleNamespace(read_text_file=True, write_text_file=True))
    return ACPKaos(client, "session", capabilities, fallback)


@pytest.mark.asyncio
async def test_c0751_readlines_only_splits_on_newline() -> None:
    kaos = _text_kaos("a\r\nb\rc\x0cd\x85e\u2028f\n")

    lines = [line async for line in kaos.readlines("file.txt")]

    assert lines == ["a\n", "b\n", "c\x0cd\x85e\u2028f\n"]


@pytest.mark.asyncio
async def test_c0752_readtext_normalizes_newlines() -> None:
    kaos = _text_kaos("line1\r\nline2\rline3\n")

    assert await kaos.readtext("file.txt") == "line1\nline2\nline3\n"


# ---------------------------------------------------------------------------
# kimo_cli.agentspec
# ---------------------------------------------------------------------------


def test_c0763_non_string_agent_keys_raise_agent_spec_error(tmp_path: Path) -> None:
    from kimo_cli.agentspec import AgentSpecError, load_agent_spec

    agent_file = tmp_path / "agent.yaml"
    agent_file.write_text("version: 1\nagent:\n  1: foo\n", encoding="utf-8")

    with pytest.raises(AgentSpecError, match="keys must be strings"):
        load_agent_spec(agent_file)


# ---------------------------------------------------------------------------
# kimo_cli.analytics.wire_scan
# ---------------------------------------------------------------------------


def _wire_line(timestamp: Any, payload: dict[str, Any]) -> bytes:
    return (
        json.dumps({"timestamp": timestamp, "message": {"type": "TurnBegin", "payload": payload}})
        + "\n"
    ).encode()


def test_c0767_bad_utf8_line_is_skipped_without_aborting(tmp_path: Path) -> None:
    from kimo_cli.analytics.wire_scan import iter_wire_events

    wire = tmp_path / "wire.jsonl"
    wire.write_bytes(
        _wire_line(1, {"n": 1})
        + b'{"timestamp": 2, "message": {"type": "TurnBegin", "payload": {"bad": "\xff"}}}\n'
        + _wire_line(3, {"n": 3})
    )

    events = list(iter_wire_events(wire))

    assert [payload["n"] for _ts, _type, payload, _origin in events] == [1, 3]


def test_c0768_bad_timestamp_falls_back_to_zero(tmp_path: Path) -> None:
    from kimo_cli.analytics.wire_scan import iter_wire_events

    wire = tmp_path / "wire.jsonl"
    wire.write_text(
        json.dumps({"timestamp": 10**400, "message": {"type": "TurnBegin", "payload": {"n": 1}}})
        + "\n"
        + '{"timestamp": Infinity, "message": {"type": "TurnBegin", "payload": {"n": 2}}}\n'
        + '{"timestamp": true, "message": {"type": "TurnBegin", "payload": {"n": 3}}}\n'
        + json.dumps({"timestamp": 5, "message": {"type": "TurnBegin", "payload": {"n": 4}}})
        + "\n",
        encoding="utf-8",
    )

    events = list(iter_wire_events(wire))

    assert [(ts, payload["n"]) for ts, _type, payload, _origin in events] == [
        (0.0, 1),
        (0.0, 2),
        (0.0, 3),
        (5.0, 4),
    ]


# ---------------------------------------------------------------------------
# kimo_cli.cli.mcp
# ---------------------------------------------------------------------------


def test_c0810_save_failure_becomes_clean_cli_error(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import typer

    from kimo_cli.cli import mcp as mcp_cli

    def boom(_config: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(mcp_cli, "save_mcp_document", boom)

    with pytest.raises(typer.Exit) as exc_info:
        mcp_cli._save_mcp_config({})

    assert exc_info.value.exit_code == 1
    assert "disk full" in capsys.readouterr().err


def test_c0811_auth_preparation_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import typer

    from kimo_cli import mcp_oauth
    from kimo_cli.cli import mcp as mcp_cli

    monkeypatch.setattr(
        mcp_cli,
        "_get_mcp_server",
        lambda name, require_remote=False: {"url": "https://example.test/mcp", "auth": "oauth"},
    )

    def boom(_server: dict[str, Any]) -> dict[str, Any]:
        raise PermissionError("cannot create mcp-oauth dir")

    monkeypatch.setattr(mcp_oauth, "prepare_mcp_server_config", boom)

    with pytest.raises(typer.Exit) as exc_info:
        mcp_cli.mcp_auth("remote")

    assert exc_info.value.exit_code == 1
    assert "Authorization failed" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# kimo_cli.cli.toad
# ---------------------------------------------------------------------------


def test_c0816_extract_project_dir_attached_values_and_separator() -> None:
    from kimo_cli.cli import toad

    assert toad._extract_project_dir(["-wother"]) == Path("other").resolve()
    assert toad._extract_project_dir(["-woutput"]) == Path("output").resolve()
    assert toad._extract_project_dir(["--", "-webfoo"]) is None


def test_c0817_unsupported_extra_args_are_rejected(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import typer

    from kimo_cli.cli import toad

    monkeypatch.setattr(toad, "_default_toad_command", lambda: ["toad"])
    monkeypatch.setattr(toad, "_default_acp_command", lambda: ["kimo", "acp"])
    ctx = SimpleNamespace(args=["--yolo"])

    with pytest.raises(typer.Exit) as exc_info:
        toad.run_term(ctx)

    assert exc_info.value.exit_code == 2
    assert "--yolo" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# kimo_cli.constant
# ---------------------------------------------------------------------------


def test_c0822_installed_copy_skips_git_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli import constant

    monkeypatch.setattr(
        constant,
        "__file__",
        "/proj/.venv/lib/python3.12/site-packages/kimo_cli/constant.py",
    )
    monkeypatch.setenv("KIMO_BUILD_SHA", "")
    constant._source_checkout_root.cache_clear()
    constant.get_build_sha.cache_clear()
    try:
        assert constant._source_checkout_root() is None
        assert constant.get_build_sha() == ""
    finally:
        constant._source_checkout_root.cache_clear()
        constant.get_build_sha.cache_clear()


# ---------------------------------------------------------------------------
# kimo_cli.hooks.runner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c0846_timeout_kills_background_grandchild(tmp_path: Path) -> None:
    from kimo_cli.hooks.runner import run_hook

    marker = tmp_path / "alive"
    command = f"(sleep 3; echo alive > '{marker}') & exit 0"

    result = await run_hook(command, {}, timeout=1)

    assert result.timed_out is True
    await asyncio.sleep(2.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_c0847_null_hook_reason_is_empty(tmp_path: Path) -> None:
    from kimo_cli.hooks.runner import run_hook

    deny_file = tmp_path / "deny.json"
    deny_file.write_text(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "permissionDecision": "deny",
                    "permissionDecisionReason": None,
                }
            }
        ),
        encoding="utf-8",
    )
    block_file = tmp_path / "block.json"
    block_file.write_text(json.dumps({"decision": "block", "reason": None}), encoding="utf-8")

    deny = await run_hook(f"cat '{deny_file}'", {})
    block = await run_hook(f"cat '{block_file}'", {})

    assert deny.action == "block"
    assert deny.reason == ""
    assert block.action == "block"
    assert block.reason == ""


# ---------------------------------------------------------------------------
# kimo_cli.llm
# ---------------------------------------------------------------------------


def _config_with_model(model: str, capabilities: set[str] | None = None, base_url: str = "") -> Any:
    from kimo_cli.config import Config, LLMModel, LLMProvider

    data: dict[str, Any] = {
        "providers": {
            "p": {"type": "openai_legacy", "base_url": base_url, "api_key": SecretStr("k")}
        },
        "models": {
            "m": {
                "provider": "p",
                "model": model,
                "max_context_size": 1000,
                "capabilities": capabilities,
            }
        },
        "default_model": "m",
    }
    config = Config.model_validate(data)
    assert isinstance(config.providers["p"], LLMProvider)
    assert isinstance(config.models["m"], LLMModel)
    return config


def test_c0851_alias_with_empty_endpoint_raises() -> None:
    from kimo_cli.llm import clone_llm_with_model_alias

    config = _config_with_model("gpt-4o", base_url="")

    with pytest.raises(ValueError, match="model alias"):
        clone_llm_with_model_alias(None, config, "m", session_id="s", oauth=None)


def test_c0852_text_only_variants_lack_image_in() -> None:
    from kimo_cli.llm import derive_model_capabilities

    for name in ("o1-mini", "o1-preview", "o3-mini"):
        config = _config_with_model(name)
        assert "image_in" not in derive_model_capabilities(config.models["m"])

    for name in ("gpt-4o", "o1", "o3", "claude-3-5-sonnet"):
        config = _config_with_model(name)
        assert "image_in" in derive_model_capabilities(config.models["m"])


def test_c0852_explicit_capabilities_are_not_overridden() -> None:
    from kimo_cli.llm import derive_model_capabilities

    config = _config_with_model("gpt-4o", capabilities={"thinking"})

    capabilities = derive_model_capabilities(config.models["m"])

    assert "image_in" not in capabilities
