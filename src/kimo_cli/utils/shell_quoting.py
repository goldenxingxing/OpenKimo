"""Defensive rewrites applied to shell commands before execution.

The model occasionally hallucinates Windows CMD syntax even when running on
git-bash (which is POSIX). One such hallucination has caused real damage:
``cmd 2>nul`` in git-bash creates a literal file named ``nul`` in cwd, which
is a Windows reserved device name that breaks ``git add .`` / ``git clone``.

The fix here mirrors claude-code's ``rewriteWindowsNullRedirect``
(see anthropics/claude-code#4928): rewrite the bad redirect to ``/dev/null``
before the command reaches the shell.
"""

from __future__ import annotations

import re

# Match `>nul`, `> NUL`, `2>nul`, `&>nul`, `>>nul` (case-insensitive),
# but NOT `>null`, `>nullable`, `>nul.txt`, `cat nul.txt`.
#
# Group 1 captures the redirect operator + optional whitespace, so the rewrite
# preserves the original spacing (e.g. `2> nul` -> `2> /dev/null`).
_NUL_REDIRECT = re.compile(r"(\d?&?>+\s*)[Nn][Uu][Ll](?=\s|$|[|&;)\n])")


def rewrite_windows_null_redirect(command: str, *, on_windows: bool) -> str:
    """Rewrite Windows-style ``>nul`` redirects to POSIX ``/dev/null``.

    Only active when ``on_windows`` is True. On Linux/macOS, ``>nul`` is a
    legitimate redirect to a file named ``nul`` and must not be rewritten.

    The regex's lookahead requires a shell-meaningful character after ``nul``
    (whitespace, end-of-string, or one of ``|&;)\\n``). Quoted spans are skipped
    entirely, since rewriting inside string literals would corrupt user data.
    """
    if not on_windows:
        return command
    return "".join(
        segment if quoted else _NUL_REDIRECT.sub(r"\1/dev/null", segment)
        for quoted, segment in _split_quoted(command)
    )


def _split_quoted(command: str) -> list[tuple[bool, str]]:
    """Split ``command`` into ``(is_quoted, text)`` segments.

    Quote state follows POSIX rules closely enough for this rewrite: inside
    double quotes a backslash escapes the next character; an unclosed quote
    leaves the trailing text quoted (conservative: never rewritten).
    """
    segments: list[tuple[bool, str]] = []
    buf: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        ch = command[index]
        if quote is None:
            if ch in ("'", '"'):
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                quote = ch
            buf.append(ch)
            index += 1
            continue
        buf.append(ch)
        if ch == "\\" and quote == '"' and index + 1 < len(command):
            buf.append(command[index + 1])
            index += 2
            continue
        if ch == quote:
            segments.append((True, "".join(buf)))
            buf = []
            quote = None
        index += 1
    if buf:
        segments.append((quote is not None, "".join(buf)))
    return segments
