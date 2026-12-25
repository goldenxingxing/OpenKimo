"""Refuse to run a second copy of the tray app on Windows.

Two copies cannot share the port: the first one binds it and the second one's
uvicorn dies with WinError 10048 on every attempt, forever. Nothing in the UI
says so — the browser keeps talking to whichever instance won, and a session
that loses its socket just reports "lost connection".

The guard is a named kernel mutex. Windows keeps it alive only while a handle
is open, so a crashed or force-killed instance releases it automatically —
unlike a pidfile, which has to be cleaned up by the process that can no longer
run. The handle is held for the process lifetime on purpose: releasing it would
re-open the window this closes.

Note the scope. This stops a *second tray app*. It does not help when the tray
was force-killed and left its uvicorn child holding the port — no app is
running then, so there is nothing for the mutex to collide with. That case is
what the orphan reaper in ``app_main.server`` is for.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5

# SDDL: DACL granting Everyone GENERIC_ALL. A Global\ mutex created with the
# default DACL can only be opened by the user who created it, so a second user's
# tray app would get ERROR_ACCESS_DENIED instead of "already exists" and the
# guard would never see the first instance.
_SDDL_EVERYONE_FULL = "D:(A;;GA;;;WD)"
_SDDL_REVISION_1 = 1

# Handle kept at module scope: the mutex lives exactly as long as this process.
_handle: int | None = None


def _security_attributes(ctypes, wintypes):  # noqa: ANN001, ANN202
    """SECURITY_ATTRIBUTES granting Everyone access, or None on failure.

    Returns ``(attributes, descriptor)`` — the caller must keep the descriptor
    alive until CreateMutexW has copied it.
    """
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        wintypes.PULONG,
    ]
    convert.restype = wintypes.BOOL
    descriptor = wintypes.LPVOID()
    if not convert(_SDDL_EVERYONE_FULL, _SDDL_REVISION_1, ctypes.byref(descriptor), None):
        return None, None

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    attributes = _SecurityAttributes()
    attributes.nLength = ctypes.sizeof(_SecurityAttributes)
    attributes.lpSecurityDescriptor = descriptor
    attributes.bInheritHandle = False
    return attributes, descriptor


def acquire(app_name: str) -> bool:
    """Claim the single-instance mutex. False means another copy owns it.

    Never raises: a machine where the mutex cannot be created (an unusual
    security policy, a non-Windows host) is better served by launching than by
    refusing to start.
    """
    global _handle
    if sys.platform != "win32":
        return True

    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPCVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL

        # "Global\" so the scope matches what the mutex guards: the web port
        # (KIMO_WEB_PORT defaults to 5494 for every user, so a second logon
        # session would otherwise start its own instance and fight over the
        # same port — its supervisor even reaps the first one's uvicorn).
        name = f"Global\\{app_name}-tray-singleton"
        attributes = None
        descriptor = None
        try:
            attributes, descriptor = _security_attributes(ctypes, wintypes)
        except Exception:
            log.exception("could not build the mutex security descriptor; using the default")
        handle = kernel32.CreateMutexW(
            ctypes.byref(attributes) if attributes is not None else None,
            False,
            name,
        )
        if descriptor is not None:
            kernel32.LocalFree(descriptor)
        if not handle:
            error = ctypes.get_last_error()
            if error == _ERROR_ACCESS_DENIED:
                # The global mutex exists but belongs to someone we cannot
                # open: another instance is running. Refusing beats starting a
                # second copy that would fight over port 5494.
                log.warning("Global mutex exists but cannot be opened; another instance is running")
                return False
            log.warning("CreateMutexW failed (err=%s); starting anyway", error)
            return True
        if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        _handle = handle
        return True
    except Exception:
        log.exception("single-instance check failed; starting anyway")
        return True
