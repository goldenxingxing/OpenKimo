from __future__ import annotations

import json
from pathlib import Path

from inline_snapshot import snapshot

from tests_e2e.wire_helpers import (
    build_approval_response,
    build_shell_tool_call,
    collect_until_response,
    make_home_dir,
    make_work_dir,
    send_initialize,
    start_wire,
    summarize_messages,
    write_scripted_config,
)


def _session_dir(home_dir: Path, work_dir: Path) -> Path:
    # Sessions live inside the work directory since the session-layout move;
    # the old share_dir/sessions/<md5> location is legacy-read only.
    return work_dir / "session-data"


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    return len(path.read_text(encoding="utf-8").splitlines())


def _count_behavioral_lines(path: Path) -> int:
    """JSONL event count excluding wiki service noise.

    Whether the wiki service emits a lifecycle notification depends on the
    host, so raw line counts drift by one between machines; behavior-relevant
    events do not.
    """
    if not path.exists():
        return 0
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            count += 1
            continue
        # wire.jsonl lines wrap the event in {"timestamp", "message": ...}.
        event = msg.get("message", msg) if isinstance(msg, dict) else {}
        params = event if isinstance(event, dict) else {}
        if params.get("type") == "Notification" and str(
            (params.get("payload") or {}).get("type", "")
        ).startswith("wiki."):
            continue
        count += 1
    return count


def _read_roles(path: Path) -> list[str]:
    if not path.exists():
        return []
    roles: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        roles.append(json.loads(line)["role"])
    return roles


def test_session_files_created(tmp_path) -> None:
    config_path = write_scripted_config(tmp_path, ["text: hello"])
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)
    session_id = "e2e-session"

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        extra_args=["--session", session_id],
        yolo=True,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "hi"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-1")
        assert resp.get("result", {}).get("status") == "finished"
    finally:
        wire.close()

    session_dir = _session_dir(home_dir, work_dir) / session_id
    context_file = session_dir / "context.jsonl"
    wire_file = session_dir / "wire.jsonl"
    assert context_file.exists()
    assert wire_file.exists()
    assert context_file.stat().st_size > 0
    assert wire_file.stat().st_size > 0
    assert sorted(p.name for p in session_dir.iterdir()) == snapshot(
        ["context.jsonl", "evolution", "notifications", "state.json", "wire.jsonl"]
    )


def test_continue_session_appends(tmp_path) -> None:
    config_path = write_scripted_config(tmp_path, ["text: first", "text: second"])
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        yolo=True,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "first"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-1")
        assert resp.get("result", {}).get("status") == "finished"
    finally:
        wire.close()

    session_root = _session_dir(home_dir, work_dir)
    session_ids = [p.name for p in session_root.iterdir() if p.is_dir()]
    assert len(session_ids) == 1
    session_id = session_ids[0]
    session_dir = session_root / session_id
    context_file = session_dir / "context.jsonl"
    wire_file = session_dir / "wire.jsonl"
    context_before = _count_lines(context_file)
    wire_before = _count_behavioral_lines(wire_file)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        extra_args=["--continue"],
        yolo=True,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-2",
                "method": "prompt",
                "params": {"user_input": "second"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-2")
        assert resp.get("result", {}).get("status") == "finished"
    finally:
        wire.close()

    context_after = _count_lines(context_file)
    wire_after = _count_behavioral_lines(wire_file)
    assert context_after > context_before
    assert wire_after > wire_before
    assert {
        "context_before": context_before,
        "context_after": context_after,
        "wire_before": wire_before,
        "wire_after": wire_after,
    } == snapshot({"context_before": 5, "context_after": 9, "wire_before": 6, "wire_after": 11})
    assert _read_roles(context_file) == snapshot(
        [
            "_system_prompt",
            "_checkpoint",
            "user",
            "_checkpoint",
            "assistant",
            "_checkpoint",
            "user",
            "_checkpoint",
            "assistant",
        ]
    )


def test_clear_context_rotates(tmp_path) -> None:
    config_path = write_scripted_config(tmp_path, ["text: hello"])
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        yolo=True,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "hi"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-1")
        assert resp.get("result", {}).get("status") == "finished"

        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-2",
                "method": "prompt",
                "params": {"user_input": "/clear"},
            }
        )
        resp, messages = collect_until_response(wire, "prompt-2")
        assert resp.get("result", {}).get("status") == "finished"
        assert summarize_messages(messages) == snapshot(
            [
                {
                    "method": "event",
                    "type": "TurnBegin",
                    "payload": {"user_input": "/clear", "todos": None},
                },
                {
                    "method": "event",
                    "type": "ContentPart",
                    "payload": {
                        "type": "text",
                        "cwd": "<work_dir>",
                        "text": "The context has been cleared.",
                    },
                },
                {
                    "method": "event",
                    "type": "StatusUpdate",
                    "payload": {
                        "context_usage": "<CONTEXT_USAGE>",
                        "context_tokens": "<CONTEXT_TOKENS>",
                        "max_context_tokens": 100000,
                        "token_usage": None,
                        "message_id": None,
                        "plan_mode": None,
                        "thinking_suppressed": None,
                        "yolo": None,
                        "mcp_status": None,
                        "waiting_on_background": None,
                        "background_tasks": None,
                    },
                },
                {"method": "event", "type": "TurnEnd", "payload": {"interrupt_reason": None}},
            ]
        )
    finally:
        wire.close()

    session_root = _session_dir(home_dir, work_dir)
    session_ids = [p.name for p in session_root.iterdir() if p.is_dir()]
    assert len(session_ids) == 1
    session_dir = session_root / session_ids[0]
    context_file = session_dir / "context.jsonl"
    assert _read_roles(context_file) == snapshot(["_system_prompt"])
    rotated = sorted(
        p.name
        for p in session_dir.iterdir()
        if p.is_file() and p.name.startswith("context_") and p.suffix == ".jsonl"
    )
    assert rotated == snapshot(["context_1.jsonl"])
    assert _read_roles(session_dir / rotated[0]) == snapshot(
        ["_system_prompt", "_checkpoint", "user", "_checkpoint", "assistant"]
    )


def test_manual_compact(tmp_path) -> None:
    scripts = [
        "text: hello",
        "text: compacted summary",
    ]
    config_path = write_scripted_config(tmp_path, scripts)
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        yolo=True,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "hi"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-1")
        assert resp.get("result", {}).get("status") == "finished"

        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-2",
                "method": "prompt",
                "params": {"user_input": "/compact"},
            }
        )
        resp, messages = collect_until_response(wire, "prompt-2")
        assert resp.get("result", {}).get("status") == "finished"
        assert summarize_messages(messages) == snapshot(
            [
                {
                    "method": "event",
                    "type": "TurnBegin",
                    "payload": {"user_input": "/compact", "todos": None},
                },
                {"method": "event", "type": "CompactionBegin", "payload": {}},
                {"method": "event", "type": "CompactionEnd", "payload": {"success": True}},
                {
                    "method": "event",
                    "type": "ContentPart",
                    "payload": {
                        "type": "text",
                        "cwd": "<work_dir>",
                        "text": "The context has been compacted.",
                    },
                },
                {
                    "method": "event",
                    "type": "StatusUpdate",
                    "payload": {
                        "context_usage": "<CONTEXT_USAGE>",
                        "context_tokens": "<CONTEXT_TOKENS>",
                        "max_context_tokens": 100000,
                        "token_usage": None,
                        "message_id": None,
                        "plan_mode": None,
                        "thinking_suppressed": None,
                        "yolo": None,
                        "mcp_status": None,
                        "waiting_on_background": None,
                        "background_tasks": None,
                    },
                },
                {"method": "event", "type": "TurnEnd", "payload": {"interrupt_reason": None}},
            ]
        )
    finally:
        wire.close()


def test_manual_compact_with_usage(tmp_path) -> None:
    """Compaction with enough messages to trigger an actual LLM call that returns usage."""
    scripts = [
        "text: hello\nusage: input_other=10 output=5",
        "text: I'm good\nusage: input_other=30 output=8",
        "text: compacted summary\nusage: input_other=50 output=20",
    ]
    config_path = write_scripted_config(tmp_path, scripts)
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        yolo=True,
    )
    try:
        send_initialize(wire)

        # Two rounds of conversation to build up context beyond max_preserved_messages=2
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "hi"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-1")
        assert resp.get("result", {}).get("status") == "finished"

        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-2",
                "method": "prompt",
                "params": {"user_input": "how are you"},
            }
        )
        resp, _ = collect_until_response(wire, "prompt-2")
        assert resp.get("result", {}).get("status") == "finished"

        # Now compact — this triggers a real compaction LLM call (script 3)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-3",
                "method": "prompt",
                "params": {"user_input": "/compact"},
            }
        )
        resp, messages = collect_until_response(wire, "prompt-3")
        assert resp.get("result", {}).get("status") == "finished"

        # Verify context_usage is non-zero (usage.output=20 + preserved text estimate)
        status_msg = [m for m in messages if m.get("params", {}).get("type") == "StatusUpdate"]
        assert len(status_msg) == 1
        context_usage = status_msg[0]["params"]["payload"]["context_usage"]
        assert context_usage > 0, "context_usage should be non-zero after compaction with usage"
    finally:
        wire.close()


def test_replay_streams_wire_history(tmp_path) -> None:
    scripts = [
        "\n".join(
            [
                "text: step1",
                build_shell_tool_call("tc-1", "echo ok"),
            ]
        ),
        "text: done",
    ]
    config_path = write_scripted_config(tmp_path, scripts)
    work_dir = make_work_dir(tmp_path)
    home_dir = make_home_dir(tmp_path)

    wire = start_wire(
        config_path=config_path,
        config_text=None,
        work_dir=work_dir,
        home_dir=home_dir,
        extra_args=["--session", "replay-session"],
        yolo=False,
    )
    try:
        send_initialize(wire)
        wire.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt-1",
                "method": "prompt",
                "params": {"user_input": "run shell"},
            }
        )
        resp, _ = collect_until_response(
            wire,
            "prompt-1",
            request_handler=lambda msg: build_approval_response(msg, "approve"),
        )
        assert resp.get("result", {}).get("status") == "finished"

        wire.send_json({"jsonrpc": "2.0", "id": "replay-1", "method": "replay"})
        resp, messages = collect_until_response(wire, "replay-1")
        assert resp.get("result", {}).get("status") == "finished"
        assert resp.get("result", {}).get("requests") == 0
        # The server-counted total includes wiki lifecycle notifications whose
        # presence is host-dependent; pin the behavioral event count and the
        # accounting identity instead.
        wiki_noise = [
            m
            for m in messages
            if m.get("params", {}).get("type") == "Notification"
            and str((m.get("params", {}).get("payload") or {}).get("type", "")).startswith("wiki.")
        ]
        behavioral = [m for m in messages if m not in wiki_noise]
        # Every stored event must arrive in the replay stream (host-dependent
        # wiki notifications included); the behavioral count is what we pin.
        assert resp.get("result", {}).get("events") == len(messages)
        assert {"status": "finished", "events": len(behavioral), "requests": 0} == snapshot(
            {"status": "finished", "events": 10, "requests": 0}
        )
        assert summarize_messages(messages) == snapshot(
            [
                {
                    "method": "event",
                    "type": "TurnBegin",
                    "payload": {"user_input": "run shell", "todos": None},
                },
                {"method": "event", "type": "StepBegin", "payload": {"n": 1}},
                {
                    "method": "event",
                    "type": "ContentPart",
                    "payload": {"type": "text", "cwd": "<work_dir>", "text": "step1"},
                },
                {
                    "method": "event",
                    "type": "ToolCall",
                    "payload": {
                        "type": "function",
                        "id": "tc-1",
                        "function": {"name": "Shell", "arguments": '{"command": "echo ok"}'},
                        "extras": None,
                    },
                },
                {
                    "method": "event",
                    "type": "StatusUpdate",
                    "payload": {
                        "context_usage": None,
                        "context_tokens": None,
                        "max_context_tokens": None,
                        "token_usage": None,
                        "message_id": None,
                        "plan_mode": False,
                        "thinking_suppressed": False,
                        "yolo": None,
                        "mcp_status": None,
                        "waiting_on_background": None,
                        "background_tasks": None,
                    },
                },
                {
                    "method": "event",
                    "type": "ToolResult",
                    "payload": {
                        "tool_call_id": "tc-1",
                        "return_value": {
                            "is_error": False,
                            "output": "ok\n",
                            "message": "Command executed successfully.",
                            "display": [],
                            "extras": None,
                        },
                    },
                },
                {"method": "event", "type": "StepBegin", "payload": {"n": 2}},
                {
                    "method": "event",
                    "type": "ContentPart",
                    "payload": {"type": "text", "cwd": "<work_dir>", "text": "done"},
                },
                {
                    "method": "event",
                    "type": "StatusUpdate",
                    "payload": {
                        "context_usage": None,
                        "context_tokens": None,
                        "max_context_tokens": None,
                        "token_usage": None,
                        "message_id": None,
                        "plan_mode": False,
                        "thinking_suppressed": False,
                        "yolo": None,
                        "mcp_status": None,
                        "waiting_on_background": None,
                        "background_tasks": None,
                    },
                },
                {"method": "event", "type": "TurnEnd", "payload": {"interrupt_reason": None}},
            ]
        )
    finally:
        wire.close()
