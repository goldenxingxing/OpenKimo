"""Regression tests for W11 clipboard/console/session-picker/editor/wiki fixes."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kimo_cli.ui.shell import session_picker as picker_mod
from kimo_cli.ui.shell.console import _ansi_color_system
from kimo_cli.utils import clipboard as clip_mod
from kimo_cli.utils import editor as editor_mod
from kimo_cli.wiki.intent import detect_durable_intent

# --- M051: Linux text/uri-list clipboard fallback ---


def test_parse_uri_list_decodes_files_and_ignores_noise() -> None:
    payload = (
        "# copied files\r\n"
        "\r\n"
        "file:///tmp/report%20final.pdf\r\n"
        "  # indented comment\n"
        "https://example.com/remote.pdf\n"
        "file://localhost/tmp/local%2Bfile.txt\n"
        "file://otherhost/share/remote-mount.txt\n"
        "file:///tmp/unicode-%E4%B8%AD.txt\n"
        "not a uri\n"
    )
    assert clip_mod._parse_uri_list(payload) == [
        Path("/tmp/report final.pdf"),
        Path("/tmp/local+file.txt"),
        Path("/tmp/unicode-中.txt"),
    ]


def test_parse_uri_list_empty_and_only_non_file() -> None:
    assert clip_mod._parse_uri_list("") == []
    assert clip_mod._parse_uri_list("# comment\nhttps://example.com/a\n") == []


def test_grab_uri_list_linux_requests_target_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(clip_mod.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        if args[0] == "xclip":
            raise subprocess.TimeoutExpired(args, 3)
        return SimpleNamespace(
            returncode=0,
            stdout=b"file:///tmp/my%20video.mp4\r\n",
            stderr=b"",
        )

    monkeypatch.setattr(clip_mod.subprocess, "run", fake_run)

    assert clip_mod._grab_uri_list_linux() == [Path("/tmp/my video.mp4")]
    assert calls == [
        ["xclip", "-selection", "clipboard", "-t", "text/uri-list", "-o"],
        ["wl-paste", "-t", "text/uri-list"],
    ]


def test_grab_media_linux_uses_uri_list_when_png_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc = tmp_path / "notes file.pdf"
    doc.write_bytes(b"%PDF fake")

    monkeypatch.setattr(clip_mod.sys, "platform", "linux")
    monkeypatch.setattr(clip_mod, "_grab_image_linux", lambda: None)
    monkeypatch.setattr(clip_mod, "_grab_uri_list_linux", lambda: [doc])

    result = clip_mod.grab_media_from_clipboard()
    assert result is not None
    assert result.images == ()
    assert result.file_paths == (doc,)


def test_grab_media_linux_returns_none_when_uri_list_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clip_mod.sys, "platform", "linux")
    monkeypatch.setattr(clip_mod, "_grab_image_linux", lambda: None)
    monkeypatch.setattr(clip_mod, "_grab_uri_list_linux", lambda: [])
    assert clip_mod.grab_media_from_clipboard() is None


# --- console TERM color parsing ---


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("screen-256color-bce", "256"),
        ("tmux-256color", "256"),
        ("xterm-256color", "256"),
        ("xterm-256color-bce", "256"),
        ("xterm", "standard"),
        ("screen", "standard"),
        ("dumb", "standard"),
        ("xterm-16color", "standard"),
    ],
)
def test_ansi_color_system_term_segments(
    monkeypatch: pytest.MonkeyPatch, term: str, expected: str
) -> None:
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.setenv("TERM", term)
    assert _ansi_color_system() == expected


def test_ansi_color_system_truecolor_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "screen-256color-bce")
    monkeypatch.setenv("COLORTERM", "truecolor")
    assert _ansi_color_system() == "truecolor"


# --- session_picker home abbreviation boundary ---


@pytest.mark.parametrize(
    ("work_dir", "expected"),
    [
        ("/Users/alice", "~"),
        ("/Users/alice/proj", "~/proj"),
        ("/Users/alice2/proj", "/Users/alice2/proj"),
        ("/Users/alice2", "/Users/alice2"),
        ("/Users/bob/proj", "/Users/bob/proj"),
    ],
)
def test_shorten_work_dir_home_boundary(
    monkeypatch: pytest.MonkeyPatch, work_dir: str, expected: str
) -> None:
    monkeypatch.setattr(picker_mod.Path, "home", lambda: Path("/Users/alice"))
    assert picker_mod._shorten_work_dir(work_dir, max_len=100) == expected


def test_shorten_work_dir_root_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(picker_mod.Path, "home", lambda: Path("/"))
    assert picker_mod._shorten_work_dir("/", max_len=100) == "~"
    assert picker_mod._shorten_work_dir("/proj", max_len=100) == "~/proj"


# --- editor whitespace-only EDITOR/VISUAL ---


def test_whitespace_editor_falls_back_to_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "   ")
    monkeypatch.setattr(
        editor_mod.shutil, "which", lambda name: "/usr/bin/vi" if name == "vi" else None
    )
    assert editor_mod.get_editor_command() == ["vi"]


def test_whitespace_visual_falls_through_to_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VISUAL", "\t \n ")
    monkeypatch.setenv("EDITOR", "nano")
    assert editor_mod.get_editor_command() == ["nano"]


def test_whitespace_configured_and_invalid_env_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VISUAL", "vim 'unterminated")
    monkeypatch.setenv("EDITOR", "   ")
    monkeypatch.setattr(
        editor_mod.shutil, "which", lambda name: "/usr/bin/nano" if name == "nano" else None
    )
    assert editor_mod.get_editor_command("  ") == ["nano"]


def test_edit_text_in_editor_whitespace_env_uses_detected_editor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "   ")
    monkeypatch.setattr(
        editor_mod.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "nano" else None
    )
    launched: list[list[str]] = []

    def fake_call(cmd: list[str], **_kwargs: Any) -> int:
        launched.append(cmd)
        return 1

    monkeypatch.setattr(editor_mod.subprocess, "call", fake_call)
    assert editor_mod.edit_text_in_editor("hello") is None
    assert len(launched) == 1
    assert launched[0][0] == "nano"
    assert len(launched[0]) == 2


# --- M068: wiki intent English negations ---


@pytest.mark.parametrize(
    "text",
    [
        "I didn't remember this",
        "did not remember this",
        "I don’t remember this",
        "I didn’t remember this",
        "doesn't remember that",
        "does not remember this",
        "won't remember this",
        "will not remember this",
        "can't remember this",
        "cannot remember this",
        "can not remember this",
        "shouldn't remember this",
        "should not remember this",
        "I couldn't remember this, please save this",
        "I wouldn't remember this",
        "don't ever remember this",
        "DIDN'T MEMORIZE THIS",
    ],
)
def test_durable_intent_english_aux_negations_do_not_match(text: str) -> None:
    assert detect_durable_intent(text) is None


@pytest.mark.parametrize(
    ("text", "family"),
    [
        ("remember this", "remember"),
        ("Please remember this rule.", "remember"),
        ("Could you remember that for later?", "remember"),
        ("I can remember this now, remember this.", "remember"),
        ("From now on, I prefer concise reports.", "preference"),
        ("请记住这个发布规则。", "remember"),
    ],
)
def test_durable_intent_positive_controls_still_match(text: str, family: str) -> None:
    result = detect_durable_intent(text)
    assert result is not None
    assert result.family == family
