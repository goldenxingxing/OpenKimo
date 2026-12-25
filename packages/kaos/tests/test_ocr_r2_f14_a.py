"""Regression tests for F14 kaos ssh fixes (R19)."""

import errno
from typing import Any, cast

import asyncssh
import pytest

from kaos.ssh import SSHKaos


class _RaisingSFTP:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def stat(self, *_args: object, **_kwargs: object) -> object:
        raise self._exc


def _make_kaos(exc: Exception) -> SSHKaos:
    return SSHKaos(
        connection=cast(Any, None),
        sftp=cast(Any, _RaisingSFTP(exc)),
        home="/",
        cwd="/",
        host="example.test",
    )


@pytest.mark.parametrize(
    ("sftp_exc", "expected_cls", "expected_errno"),
    [
        (asyncssh.SFTPPermissionDenied("denied"), PermissionError, errno.EACCES),
        (asyncssh.SFTPNoSuchFile("missing"), FileNotFoundError, errno.ENOENT),
        (asyncssh.SFTPFailure("failed"), OSError, errno.EIO),
    ],
)
async def test_stat_translates_sftp_status_to_errno(
    sftp_exc: Exception, expected_cls: type[OSError], expected_errno: int
) -> None:
    kaos = _make_kaos(sftp_exc)
    with pytest.raises(expected_cls) as exc_info:
        await kaos.stat("/tmp/x")
    assert exc_info.value.errno == expected_errno
    assert type(exc_info.value) is expected_cls
    assert exc_info.value.__cause__ is sftp_exc
