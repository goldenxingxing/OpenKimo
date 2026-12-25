from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

TRACE_ENV = "KIMO_TEST_TRACE"
WIRE_COMMAND_ENV = "KIMO_E2E_WIRE_CMD"
DEFAULT_TIMEOUT = 5.0
_PATH_REPLACEMENTS: dict[str, str] = {}


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _print_trace(label: str, text: str) -> None:
    if os.getenv(TRACE_ENV) == "1":
        print("-----")
        print(f"{label}: {text}")


def make_home_dir(tmp_path: Path) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    register_path_replacements(tmp_path=tmp_path, home_dir=home_dir)
    return home_dir


def make_work_dir(tmp_path: Path) -> Path:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    register_path_replacements(tmp_path=tmp_path, work_dir=work_dir)
    return work_dir


def make_env(home_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["KIMO_SHARE_DIR"] = str(share_dir(home_dir))
    # Managed-skill and wiki resolution honor these over HOME; a shell spawned
    # from the desktop app exports them, which would leak the real user's
    # skill library and wiki state into these hermetic runs.
    env.pop("OPENKIMO_SKILL_DIR", None)
    env.pop("OPENKIMO_WIKI_ROOT", None)
    return env


def share_dir(home_dir: Path) -> Path:
    return home_dir / ".kimo"


def register_path_replacements(
    *,
    tmp_path: Path | None = None,
    home_dir: Path | None = None,
    work_dir: Path | None = None,
) -> None:
    _add_replacement(tmp_path, "<tmp>")
    _add_replacement(home_dir, "<home_dir>")
    _add_replacement(work_dir, "<work_dir>")


def _add_replacement(path: Path | None, token: str) -> None:
    if path is None:
        return
    _PATH_REPLACEMENTS[str(path)] = token
    # Paths emitted by git, shells and Path.as_posix() use forward slashes on
    # Windows too, so both spellings have to be registered.
    _PATH_REPLACEMENTS[path.as_posix()] = token
    resolved = path.resolve()
    _PATH_REPLACEMENTS[str(resolved)] = token
    _PATH_REPLACEMENTS[resolved.as_posix()] = token


def write_scripts_file(tmp_path: Path, scripts: list[str], name: str = "scripts.json") -> Path:
    scripts_path = tmp_path / name
    scripts_path.write_text(json.dumps(scripts), encoding="utf-8")
    return scripts_path


def write_scripted_config(
    tmp_path: Path,
    scripts: list[str],
    *,
    model_name: str = "scripted",
    provider_name: str = "scripted_provider",
    capabilities: list[str] | None = None,
    loop_control: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
) -> Path:
    scripts_path = write_scripts_file(tmp_path, scripts)
    model_config: dict[str, Any] = {
        "provider": provider_name,
        "model": "scripted_echo",
        "max_context_size": 100000,
    }
    if capabilities:
        model_config["capabilities"] = capabilities

    config_data: dict[str, Any] = {
        "default_model": model_name,
        "models": {model_name: model_config},
        "providers": {
            provider_name: {
                "type": "_scripted_echo",
                "base_url": "",
                "api_key": "",
                "env": {"KIMO_SCRIPTED_ECHO_SCRIPTS": str(scripts_path)},
            }
        },
    }
    if loop_control:
        config_data["loop_control"] = loop_control
    if config_overrides:
        config_data.update(config_overrides)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config_data), encoding="utf-8")
    return config_path


def build_shell_tool_call(tool_call_id: str, command: str) -> str:
    payload = {
        "id": tool_call_id,
        "name": "Shell",
        "arguments": json.dumps({"command": command}),
    }
    return f"tool_call: {json.dumps(payload)}"


def build_set_todo_call(tool_call_id: str, todos: list[dict[str, str]]) -> str:
    payload = {
        "id": tool_call_id,
        "name": "SetTodoList",
        "arguments": json.dumps({"todos": todos}),
    }
    return f"tool_call: {json.dumps(payload)}"


def build_ask_user_tool_call(tool_call_id: str, questions: list[dict[str, Any]]) -> str:
    """Build a scripted tool call line for the AskUserQuestion tool."""
    payload = {
        "id": tool_call_id,
        "name": "AskUserQuestion",
        "arguments": json.dumps({"questions": questions}),
    }
    return f"tool_call: {json.dumps(payload)}"


def build_question_response(request_msg: dict[str, Any], answers: dict[str, str]) -> dict[str, Any]:
    """Build a QuestionResponse JSON-RPC response (mirrors build_approval_response)."""
    request_id = request_msg.get("id")
    payload = request_msg.get("params", {}).get("payload", {})
    question_id = payload.get("id")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"request_id": question_id, "answers": answers},
    }


class LineReaderError(RuntimeError):
    """The reader thread died while reading the child's output."""


class LineReader:
    def __init__(self, stream: IO[str]) -> None:
        # Use a background reader so Windows pipes don't rely on select().
        self._stream = stream
        self._queue: queue.Queue[str | None] = queue.Queue()
        # Set when the read loop failed: the `None` sentinel then means "the
        # stream broke", not "the child closed stdout", and read_line re-raises
        # the original error instead of reporting a misleading EOFError.
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            for line in self._stream:
                self._queue.put(line)
        except Exception as exc:
            self._error = exc
            self._queue.put(None)
            return
        self._queue.put(None)

    def read_line(self, timeout: float) -> str | None:
        line = self._queue.get(timeout=timeout)
        if line is None and self._error is not None:
            raise LineReaderError("wire output stream failed") from self._error
        return line

    def close(self) -> None:
        # The child is already gone by the time close() runs (WireProcess.close
        # waits for it), so the reader thread sees EOF and exits on its own.
        # Closing the stream first would block on the stream's internal lock
        # while the reader sits inside readline() holding it.
        self._thread.join(timeout=0.5)
        with contextlib.suppress(Exception):
            self._stream.close()
        self._thread.join(timeout=0.5)


@dataclass
class WireProcess:
    process: subprocess.Popen[str]
    reader: LineReader

    def send_json(self, payload: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        line = json.dumps(payload)
        _print_trace("STDIN", line)
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def send_raw(self, line: str) -> None:
        assert self.process.stdin is not None
        _print_trace("STDIN", line)
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def read_json(self, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for wire output")
            try:
                line = self.reader.read_line(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                raise EOFError("Wire process closed output stream")
            line = line.strip()
            if not line:
                continue
            _print_trace("STDOUT", line)
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                return msg

    def close(self) -> None:
        # Order matters: end the child first (stdin EOF, then the bounded
        # wait -> terminate -> wait -> kill escalation), because closing the
        # stdout stream while the reader thread is blocked in readline() waits
        # for the stream's lock — and the escalation below would never run.
        if self.process.stdin is not None:
            with contextlib.suppress(Exception):
                self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(Exception):
                    self.process.kill()
                # Even after kill(), wait with a bound: a process stuck in an
                # uninterruptible call would otherwise hang the test run.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.process.wait(timeout=2)
        self.reader.close()
        if self.process.stdout is not None:
            with contextlib.suppress(Exception):
                self.process.stdout.close()


def start_wire(
    *,
    config_path: Path | None,
    config_text: str | None,
    work_dir: Path,
    home_dir: Path,
    extra_args: list[str] | None = None,
    yolo: bool = False,
    mcp_config_path: Path | None = None,
    skills_dirs: list[Path] | None = None,
    agent_file: Path | None = None,
    env_overrides: dict[str, str] | None = None,
) -> WireProcess:
    cmd = _wire_base_command()
    if yolo:
        cmd.append("--yolo")
    if config_path is not None:
        cmd.extend(["--config-file", str(config_path)])
    if config_text is not None:
        cmd.extend(["--config", config_text])
    if mcp_config_path is not None:
        cmd.extend(["--mcp-config-file", str(mcp_config_path)])
    for sd in skills_dirs or []:
        cmd.extend(["--skills-dir", str(sd)])
    if agent_file is not None:
        cmd.extend(["--agent-file", str(agent_file)])
    if extra_args:
        cmd.extend(extra_args)
    cmd.extend(["--work-dir", str(work_dir)])

    process = subprocess.Popen(
        cmd,
        cwd=repo_root(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # The wire protocol is UTF-8 in both directions; text=True alone uses
        # the locale encoding (cp1252/cp936/...) and then fails or mojibakes
        # non-ASCII output on hosts whose locale is not UTF-8.
        encoding="utf-8",
        errors="strict",
        env={**make_env(home_dir), **(env_overrides or {})},
    )
    assert process.stdout is not None
    reader = LineReader(process.stdout)
    return WireProcess(process=process, reader=reader)


def send_initialize(
    wire: WireProcess,
    *,
    external_tools: list[dict[str, Any]] | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"protocol_version": "1.1"}
    if external_tools:
        params["external_tools"] = external_tools
    if capabilities is not None:
        params["capabilities"] = capabilities
    wire.send_json({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": params})
    return read_response(wire, "init")


def read_response(wire: WireProcess, response_id: str) -> dict[str, Any]:
    while True:
        msg = wire.read_json()
        if msg.get("id") == response_id:
            return msg


def collect_until_response(
    wire: WireProcess,
    response_id: str,
    *,
    request_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = []
    while True:
        msg = wire.read_json()
        if msg.get("method") in {"event", "request"}:
            messages.append(msg)
        if msg.get("method") == "request" and request_handler is not None:
            wire.send_json(request_handler(msg))
        if msg.get("id") == response_id:
            return msg, messages


def collect_until_request(
    wire: WireProcess,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = []
    while True:
        msg = wire.read_json()
        if msg.get("method") in {"event", "request"}:
            messages.append(msg)
        if msg.get("method") == "request":
            return msg, messages


def build_approval_response(request_msg: dict[str, Any], response: str) -> dict[str, Any]:
    request_id = request_msg.get("id")
    payload = request_msg.get("params", {}).get("payload", {})
    approval_id = payload.get("id")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"request_id": approval_id, "response": response},
    }


def build_tool_result_response(
    request_msg: dict[str, Any],
    *,
    output: str,
    is_error: bool = False,
) -> dict[str, Any]:
    payload = request_msg.get("params", {}).get("payload", {})
    tool_call_id = payload.get("id")
    return {
        "jsonrpc": "2.0",
        "id": request_msg.get("id"),
        "result": {
            "tool_call_id": tool_call_id,
            "return_value": {
                "is_error": is_error,
                "output": output,
                "message": "ok" if not is_error else "error",
                "display": [],
            },
        },
    }


def normalize_value(
    value: Any,
    *,
    replacements: Mapping[str, str] | None = None,
    uuid_map: dict[str, str] | None = None,
) -> Any:
    """Normalize one protocol value for snapshot comparison.

    UUIDs become ``<uuid:N>`` placeholders numbered by first appearance, not a
    single ``<uuid>``: collapsing every id to the same token erased the link
    between an ``ApprovalRequest``'s ``id`` and the ``request_id`` echoed back in
    its ``ApprovalResponse``. Pass a shared ``uuid_map`` (``summarize_messages``
    does) so the numbering holds across messages; a bare call numbers its own.
    """
    active_replacements = _PATH_REPLACEMENTS if replacements is None else replacements
    if uuid_map is None:
        uuid_map = {}
    if isinstance(value, dict):
        normalized = {
            k: normalize_value(v, replacements=active_replacements, uuid_map=uuid_map)
            for k, v in value.items()
        }
        normalized = _normalize_shell_display(normalized)
        normalized = _normalize_error_data(normalized)
        normalized = _normalize_tool_result_extras(normalized)
        return normalized
    if isinstance(value, list):
        return [
            normalize_value(v, replacements=active_replacements, uuid_map=uuid_map) for v in value
        ]
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, str):
        value = _replace_paths(value, active_replacements)
        value = _normalize_line_endings(value)
        value = _normalize_echo_error_message(value)
        try:
            uuid.UUID(value)
        except (ValueError, AttributeError, TypeError):
            return value
        placeholder = uuid_map.get(value)
        if placeholder is None:
            placeholder = f"<uuid:{len(uuid_map) + 1}>"
            uuid_map[value] = placeholder
        return placeholder
    return value


def _normalize_shell_display(value: dict[str, Any]) -> dict[str, Any]:
    if value.get("type") != "shell":
        return value
    language = value.get("language")
    if isinstance(language, str) and language.lower() in {"powershell", "pwsh"}:
        value["language"] = "bash"
    return value


def _normalize_error_data(value: dict[str, Any]) -> dict[str, Any]:
    error = value.get("error")
    if isinstance(error, dict) and "data" not in error:
        error["data"] = None
    if "code" in value and "message" in value and "data" not in value:
        value["data"] = None
    return value


def _normalize_tool_result_extras(value: dict[str, Any]) -> dict[str, Any]:
    return_value = value.get("return_value")
    if isinstance(return_value, dict) and "extras" not in return_value:
        return_value["extras"] = None
    return value


def _normalize_line_endings(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_path_separators(value: str, replacements: Mapping[str, str]) -> str:
    r"""Kept for callers that still ask for it; no longer used in normalization.

    Rewriting every backslash of a whole string corrupted non-path content
    sharing it — `\d` regexes, literal `\n`, UNC paths outside the replaced
    roots, and `ToolCall.function.arguments`, which is itself a JSON string
    whose `\"` and `\\` escapes then became invalid JSON. Separators are now
    normalized only on the path run that follows a replaced root, in
    :func:`_replace_paths`.
    """
    if not replacements:
        return value
    tokens = set(replacements.values())
    if not tokens:
        return value
    if any(token in value for token in tokens):
        return value.replace("\\", "/")
    return value


#: The remainder of a path after a replaced root: separators, then path chars.
_PATH_TAIL = re.compile(r"[\\/][^\s\"'`<>|]*")


def _replace_paths(value: str, replacements: Mapping[str, str]) -> str:
    if not replacements:
        return value
    for old, new in sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True):
        if not old:
            continue
        # Only a whole path component matches: `.../work` must not rewrite
        # `.../work2/file` into `<work_dir>2/file`. The next character has to
        # be a separator, the end of the string, or something that cannot
        # continue a name.
        pattern = re.compile(re.escape(old) + r"(?![A-Za-z0-9_.\-])")
        pieces: list[str] = []
        cursor = 0
        for match in pattern.finditer(value):
            if match.start() < cursor:
                continue
            pieces.append(value[cursor : match.start()])
            pieces.append(new)
            cursor = match.end()
            # Normalize separators of THIS path's tail only (`\sub\file.md` ->
            # `/sub/file.md`), never of the surrounding text.
            tail = _PATH_TAIL.match(value, cursor)
            if tail:
                pieces.append(tail.group(0).replace("\\", "/"))
                cursor = tail.end()
        if not pieces:
            continue
        pieces.append(value[cursor:])
        value = "".join(pieces)
    return value


def _normalize_echo_error_message(value: str) -> str:
    if not value.startswith("Invalid echo DSL at line") and not value.startswith(
        "Unknown echo DSL kind"
    ):
        return value
    if ": " not in value:
        return value
    prefix, raw = value.rsplit(": ", 1)
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1]
    return f"{prefix}: '{raw}'"


def summarize_messages(
    messages: list[dict[str, Any]], *, replacements: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    # One UUID map for the whole transcript: the request id and the response's
    # request_id resolve to the same <uuid:N>.
    uuid_map: dict[str, str] = {}
    for msg in messages:
        method = msg.get("method")
        if method not in {"event", "request"}:
            continue
        params = msg.get("params", {})
        # Environment-dependent noise, not behavior: the wiki service's
        # availability varies by machine and CI runner, and its notification
        # would otherwise leak into every snapshot that crosses a wiki check.
        if params.get("type") == "Notification" and str(
            (params.get("payload") or {}).get("type", "")
        ).startswith("wiki."):
            continue
        entry = {
            "method": method,
            "type": params.get("type"),
            "payload": normalize_value(
                params.get("payload"), replacements=replacements, uuid_map=uuid_map
            ),
        }
        # Token counts depend on the tokenizer available on the host (and its
        # cache state), so the same transcript yields 86 tokens on a CI runner
        # and 100 locally. The protocol shape is what these tests pin, not the
        # tokenizer internals.
        if entry["type"] == "StatusUpdate" and isinstance(entry["payload"], dict):
            for key in ("context_tokens", "context_usage"):
                if entry["payload"].get(key) is not None:
                    entry["payload"][key] = f"<{key.upper()}>"
        summary.append(entry)
    return _normalize_message_order(summary)


def _normalize_server_version(value: Any) -> Any:
    """Normalize the server version in initialize response to '<VERSION>'."""
    from kimo_cli.constant import NAME

    if isinstance(value, dict):
        value = {k: _normalize_server_version(v) for k, v in value.items()}
        if value.get("name") == NAME and "version" in value:
            value = {**value, "version": "<VERSION>"}
    elif isinstance(value, list):
        value = [_normalize_server_version(v) for v in value]
    return value


def normalize_response(
    msg: dict[str, Any], *, replacements: Mapping[str, str] | None = None
) -> dict[str, Any]:
    if "result" in msg:
        result = normalize_value(msg["result"], replacements=replacements)
        result = _normalize_server_version(result)
        return {"result": result}
    if "error" in msg:
        normalized = {"error": normalize_value(msg["error"], replacements=replacements)}
        return _normalize_server_version(normalized)
    return _normalize_server_version(normalize_value(msg, replacements=replacements))


def base_command() -> list[str]:
    override = os.getenv(WIRE_COMMAND_ENV)
    if override is not None:
        override = override.strip()
    if override:
        parts = shlex.split(override, posix=os.name != "nt")
        if os.name == "nt":
            # posix=False keeps the surrounding quotes of a quoted executable
            # path (`"C:\Program Files\...\agent.exe" run`), and the literal
            # quotes then end up in argv and the binary is never found.
            parts = [_strip_quotes(part) for part in parts]
    else:
        parts = ["uv", "run", "kimo"]
    return [part for part in parts if part != "--wire"]


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _wire_base_command() -> list[str]:
    cmd = base_command()
    if "--wire" not in cmd:
        cmd.append("--wire")
    return cmd


def _normalize_message_order(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = list(messages)
    step_boundaries = {
        "StepBegin",
        "TurnBegin",
        "CompactionBegin",
        # TurnEnd is specified to come after everything else in the turn and a
        # step ends at StepInterrupted. Left out of the boundary set they fell
        # into the last step's `other` bucket and were hoisted in front of
        # anything emitted after them — so a buggy order normalized to the
        # same snapshot as the correct one.
        "TurnEnd",
        "StepInterrupted",
    }
    idx = 0
    while idx < len(normalized):
        if normalized[idx].get("type") != "StepBegin":
            idx += 1
            continue
        start = idx
        end = start + 1
        while end < len(normalized):
            msg_type = normalized[end].get("type")
            if msg_type in step_boundaries:
                break
            end += 1
        block = normalized[start:end]
        normalized[start:end] = _normalize_step_block(block)
        idx = end
    return normalized


def _normalize_step_block(block: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not block or block[0].get("type") != "StepBegin":
        return block
    head = block[:1]
    tail = block[1:]
    if not tail:
        return block
    stream_events: list[dict[str, Any]] = []
    status_updates: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    approvals: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    tool_call_order: list[str] = []
    for msg in tail:
        msg_type = msg.get("type")
        method = msg.get("method")
        if msg_type == "ToolCall":
            payload = msg.get("payload")
            tool_call_id = payload.get("id") if isinstance(payload, dict) else None
            if isinstance(tool_call_id, str) and tool_call_id not in tool_call_order:
                tool_call_order.append(tool_call_id)
        if msg_type in {"ContentPart", "ToolCall", "ToolCallPart"}:
            stream_events.append(msg)
        elif msg_type == "StatusUpdate":
            status_updates.append(msg)
        elif method == "request":
            requests.append(msg)
        elif msg_type == "ApprovalResponse":
            approvals.append(msg)
        elif msg_type == "ToolResult":
            tool_results.append(msg)
        else:
            other.append(msg)
    tool_results = _order_tool_results(tool_results, tool_call_order)
    return head + stream_events + status_updates + requests + approvals + tool_results + other


def _order_tool_results(
    tool_results: list[dict[str, Any]], tool_call_order: list[str]
) -> list[dict[str, Any]]:
    if not tool_call_order:
        return tool_results
    by_id: dict[str, list[dict[str, Any]]] = {}
    unknown: list[dict[str, Any]] = []
    for msg in tool_results:
        payload = msg.get("payload")
        tool_call_id = payload.get("tool_call_id") if isinstance(payload, dict) else None
        if isinstance(tool_call_id, str) and tool_call_id in tool_call_order:
            by_id.setdefault(tool_call_id, []).append(msg)
        else:
            unknown.append(msg)
    ordered: list[dict[str, Any]] = []
    for tool_call_id in tool_call_order:
        ordered.extend(by_id.get(tool_call_id, []))
    ordered.extend(unknown)
    return ordered
