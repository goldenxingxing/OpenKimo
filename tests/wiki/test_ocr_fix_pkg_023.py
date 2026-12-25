"""Regression tests for OCR fix package pkg_023 (wiki models)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from kimo_cli.wiki.models import (
    WikiCandidate,
    has_sensitive_url_parameters,
    has_url_credentials,
    validate_relative_source_path,
)

_NOW = datetime(2026, 7, 24, tzinfo=UTC)


def _page(**overrides: Any) -> dict[str, Any]:
    page: dict[str, Any] = {
        "logical_path": "concepts/example.md",
        "title": "Example",
        "created": _NOW.isoformat(),
        "updated": _NOW.isoformat(),
        "tags": [],
        "sources": [],
        "body": "# Example\n\nBody.\n",
        "revision": 0,
    }
    page.update(overrides)
    return page


def _candidate(*, wrapped: bool, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"page": _page(**overrides)}
    if not wrapped:
        entry = {**_page(**overrides), "expected_revision": None}
    return {
        "summary": "create example page",
        "pages": [entry],
        "sources": [],
        "value": "medium",
    }


def test_integer_zero_revision_is_still_promoted_to_one() -> None:
    for wrapped in (False, True):
        candidate = WikiCandidate.model_validate(_candidate(wrapped=wrapped))
        assert candidate.pages[0].page.revision == 1


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("revision", [False, 0.0])
def test_non_integer_zero_revision_is_not_promoted(wrapped: bool, revision: Any) -> None:
    with pytest.raises(ValidationError):
        WikiCandidate.model_validate(
            _candidate(wrapped=wrapped, revision=revision),
        )


@pytest.mark.parametrize(
    "value",
    [
        "docs/notes.md",
        "notes.md",
    ],
)
def test_portable_source_paths_stay_accepted(value: str) -> None:
    assert validate_relative_source_path(value) == value


@pytest.mark.parametrize(
    "value",
    [
        ".env ",
        "id_rsa.",
        "docs/.env ",
        "docs/id_rsa:stream",
        ".env::$DATA",
        ":$DATA",
        "sub /file.md",
    ],
)
def test_windows_normalization_aliases_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        validate_relative_source_path(value)


_MALFORMED_CREDENTIAL_URL = "https://[::1?api_key=supersecretvalue123"


def test_sensitive_parameters_fail_closed_on_unparseable_url() -> None:
    assert has_sensitive_url_parameters(_MALFORMED_CREDENTIAL_URL) is True


def test_unparseable_url_counts_as_credential_bearing() -> None:
    assert has_url_credentials(_MALFORMED_CREDENTIAL_URL) is True
