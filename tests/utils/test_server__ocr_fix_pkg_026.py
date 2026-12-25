"""OCR fix regressions for kimo_cli.utils.server (pkg_026)."""

from __future__ import annotations

import errno
import socket
import types

import pytest

import kimo_cli.utils.server as server_module
from kimo_cli.utils.server import (
    _prepare_probe_socket,
    find_available_port,
    is_local_host,
    print_banner,
)


class TestIsLocalHostLoopback:
    def test_other_loopback_addresses(self) -> None:
        assert is_local_host("127.0.0.2") is True
        assert is_local_host("127.1.2.3") is True

    def test_case_and_trailing_dot(self) -> None:
        assert is_local_host("LOCALHOST") is True
        assert is_local_host("localhost.") is True

    def test_bracketed_ipv6(self) -> None:
        assert is_local_host("[::1]") is True

    def test_non_loopback_still_false(self) -> None:
        assert is_local_host("0.0.0.0") is False
        assert is_local_host("10.0.0.1") is False
        assert is_local_host("example.com") is False


class TestPrintBannerEmpty:
    def test_empty_banner(self, capsys: pytest.CaptureFixture[str]) -> None:
        print_banner([])
        assert capsys.readouterr().out

    def test_only_hr(self, capsys: pytest.CaptureFixture[str]) -> None:
        print_banner(["<hr>"])
        assert "+" in capsys.readouterr().out


class _FakeSocket:
    def __init__(self, bind_errors: list[BaseException | None]) -> None:
        self._bind_errors = list(bind_errors)
        self.options: list[tuple[int, int, int]] = []
        self.bind_calls = 0

    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def setsockopt(self, level: int, optname: int, value: int) -> None:
        self.options.append((level, optname, value))

    def bind(self, _addr: tuple[str, int]) -> None:
        self.bind_calls += 1
        error = self._bind_errors.pop(0) if self._bind_errors else None
        if error is not None:
            raise error


class TestProbeSocketOptions:
    def test_posix_sets_reuseaddr(self) -> None:
        sock = _FakeSocket([])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server_module, "sys", types.SimpleNamespace(platform="linux"))
            _prepare_probe_socket(sock)  # type: ignore[arg-type]
        assert (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) in sock.options

    def test_windows_never_sets_reuseaddr(self) -> None:
        sock = _FakeSocket([])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server_module, "sys", types.SimpleNamespace(platform="win32"))
            _prepare_probe_socket(sock)  # type: ignore[arg-type]
        assert not any(opt[1] == socket.SO_REUSEADDR for opt in sock.options)
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            assert (socket.SOL_SOCKET, exclusive, 1) in sock.options


class TestFindAvailablePortErrors:
    def test_non_busy_oserror_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = _FakeSocket([OSError(errno.EACCES, "permission denied")])
        monkeypatch.setattr(server_module.socket, "socket", lambda *_a, **_k: sock)
        with pytest.raises(OSError) as excinfo:
            find_available_port("127.0.0.1", 20000, max_attempts=5)
        assert excinfo.value.errno == errno.EACCES
        assert sock.bind_calls == 1

    def test_busy_port_moves_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sock = _FakeSocket([OSError(errno.EADDRINUSE, "in use"), None])
        monkeypatch.setattr(server_module.socket, "socket", lambda *_a, **_k: sock)
        assert find_available_port("127.0.0.1", 20000, max_attempts=5) == 20001
        assert sock.bind_calls == 2
