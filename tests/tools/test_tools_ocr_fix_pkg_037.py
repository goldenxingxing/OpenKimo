"""Regression tests for OCR fix package pkg_037 (media type detection)."""

from __future__ import annotations

from kimo_cli.tools.file.utils import detect_file_type

_ASF_HEADER = b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c" + b"\x00" * 64
_FTYP_ISOM = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
_GZIP = b"\x1f\x8b\x08\x00" + b"\x00" * 64


# ---------------------------------------------------------------------------
# C1028: ASF containers with an audio suffix are not uploaded as video
# ---------------------------------------------------------------------------


def test_wma_with_asf_magic_is_not_classified_as_video() -> None:
    result = detect_file_type("voice memo.wma", header=_ASF_HEADER)

    assert result.kind == "unknown"
    assert result.mime_type == ""


def test_wmv_with_asf_magic_stays_video() -> None:
    result = detect_file_type("clip.wmv", header=_ASF_HEADER)

    assert result.kind == "video"
    assert result.mime_type == "video/x-ms-wmv"


# ---------------------------------------------------------------------------
# C1030: generic ISO BMFF (`isom`) files are not uploaded as video
# ---------------------------------------------------------------------------


def test_m4a_with_ftyp_magic_is_not_classified_as_video() -> None:
    result = detect_file_type("recording.m4a", header=_FTYP_ISOM)

    assert result.kind == "unknown"
    assert result.mime_type == ""


def test_mp4_with_ftyp_magic_stays_video() -> None:
    result = detect_file_type("clip.mp4", header=_FTYP_ISOM)

    assert result.kind == "video"
    assert result.mime_type == "video/mp4"


# ---------------------------------------------------------------------------
# C1031: compressed SVG (.svgz) is gzip bytes, not inline SVG
# ---------------------------------------------------------------------------


def test_svgz_is_not_reported_as_inline_svg() -> None:
    with_header = detect_file_type("diagram.svgz", header=_GZIP)
    without_header = detect_file_type("diagram.svgz")

    assert with_header.kind == "unknown"
    assert with_header.mime_type == ""
    assert without_header.kind == "unknown"
    assert without_header.mime_type == ""
