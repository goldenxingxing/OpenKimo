"""Regression tests for OCR fix package pkg_023 (app/kernel_server.py)."""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _load_kernel_server() -> types.ModuleType:
    """Load app/kernel_server.py with a stub for its Jupyter dependency."""
    if "jupyter_kernel" not in sys.modules:
        stub = types.ModuleType("jupyter_kernel")

        class JupyterKernel:  # pragma: no cover - never instantiated here
            pass

        stub.JupyterKernel = JupyterKernel  # type: ignore[attr-defined]
        sys.modules["jupyter_kernel"] = stub

    spec = importlib.util.spec_from_file_location(
        "kernel_server__ocr_fix_pkg_023", APP_DIR / "kernel_server.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def server() -> types.ModuleType:
    return _load_kernel_server()


class FakeKernel:
    def __init__(self) -> None:
        self.reset_calls = 0
        self.interrupt_calls = 0
        self.raise_on_reset: Exception | None = None
        self.connection_success = True

    def reset_kernel(self) -> dict[str, Any]:
        self.reset_calls += 1
        if self.raise_on_reset is not None:
            raise self.raise_on_reset
        return {
            "success": True,
            "message": "reset",
            "old_connection_file": "old.json",
            "new_connection_file": "new.json",
        }

    def interrupt_kernel(self) -> dict[str, Any]:
        self.interrupt_calls += 1
        return {"success": True, "message": "interrupted", "kernel_pid": 42}

    def get_connection_info(self) -> dict[str, Any]:
        if not self.connection_success:
            return {"success": False, "message": "kernel is gone"}
        return {
            "success": True,
            "connection_file": "/tmp/kernel.json",
            "connection_info": {"key": "secret", "shell_port": 1234},
            "kernel_alive": True,
            "kernel_pid": 42,
        }


@pytest.fixture
def client(server: types.ModuleType, monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    fake = FakeKernel()
    monkeypatch.setattr(server, "kernel_instance", fake)
    return TestClient(server.app), fake


def test_cors_middleware_is_not_installed(server: types.ModuleType, client) -> None:
    from fastapi.middleware.cors import CORSMiddleware

    assert all(m.cls is not CORSMiddleware for m in server.app.user_middleware)
    http, _ = client
    response = http.get("/kernel/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_connection_failure_reports_http_error_like_sibling_endpoints(client) -> None:
    http, fake = client
    fake.connection_success = False

    connection = http.get("/kernel/connection")
    connection_file = http.get("/kernel/connection-file")

    assert connection.status_code == 500
    assert connection_file.status_code == 500
    assert connection.json()["detail"] == "kernel is gone"


def test_connection_success_still_redacts_the_signing_key(client) -> None:
    http, _ = client
    response = http.get("/kernel/connection")
    assert response.status_code == 200
    assert response.json()["connection_info"]["key"] == "<redacted>"
    assert response.json()["connection_info"]["shell_port"] == 1234


@pytest.mark.parametrize(
    ("path", "attribute"),
    [("/kernel/reset", "reset_calls"), ("/kernel/interrupt", "interrupt_calls")],
)
def test_concurrent_mutation_fails_fast_with_conflict(
    server: types.ModuleType, client, path: str, attribute: str
) -> None:
    http, fake = client
    assert server._kernel_mutation_lock.acquire(blocking=False)
    try:
        response = http.post(path)
    finally:
        server._kernel_mutation_lock.release()

    assert response.status_code == 409
    assert getattr(fake, attribute) == 0


def test_mutation_releases_the_lock_after_success(server: types.ModuleType, client) -> None:
    http, _ = client
    assert http.post("/kernel/reset").status_code == 200

    assert server._kernel_mutation_lock.acquire(blocking=False)
    server._kernel_mutation_lock.release()


def test_mutation_releases_the_lock_after_failure(server: types.ModuleType, client) -> None:
    http, fake = client
    fake.raise_on_reset = RuntimeError("boom")
    assert http.post("/kernel/reset").status_code == 500

    assert server._kernel_mutation_lock.acquire(blocking=False)
    server._kernel_mutation_lock.release()


def test_non_loopback_warning_names_real_management_routes(
    server: types.ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        server._warn_if_non_loopback("0.0.0.0")

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "0.0.0.0" in messages
    assert "/kernel/connection" in messages
    assert "/kernel/connection-file" in messages
    assert "/kernel/status" in messages
    assert "/kernel/reset" in messages
    assert "/kernel/interrupt" in messages
    assert "unauthenticated" in messages
    assert "/connection-info" not in messages


def test_loopback_bind_is_not_warned(
    server: types.ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        server._warn_if_non_loopback("127.0.0.1")

    assert not [record for record in caplog.records if "non-loopback" in record.getMessage()]
