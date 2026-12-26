"""Phase-2 batch 3: release.yml draft/promote, tag preflight, notary gate, pinned quick start."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _checkout_steps(job: dict) -> list[dict]:
    return [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout")]


def test_release_is_created_as_draft_and_promoted_after_all_builds() -> None:
    jobs = _load()["jobs"]
    create_step = jobs["create-release"]["steps"][0]
    assert create_step["with"]["draft"] is True

    promote = jobs["promote"]
    assert set(promote["needs"]) == {"release", "build-macos", "build-macos-intel", "build-windows"}
    run = "\n".join(str(s.get("run", "")) for s in promote["steps"])
    assert ".dmg" in run and ".exe" in run
    # promote runs without a checkout, so gh needs an explicit repo context.
    assert 'gh release view "$TAG" --repo "$GITHUB_REPOSITORY"' in run
    assert 'gh release edit "$TAG" --repo "$GITHUB_REPOSITORY" --draft=false' in run
    assert promote["permissions"]["contents"] == "write"

    # Uploading via softprops/action-gh-release with its default draft=false
    # republished the draft as soon as the first installer finished; use
    # `gh release upload` instead so only the promote job flips draft=false.
    for name in ("build-macos", "build-macos-intel", "build-windows"):
        job = jobs[name]
        uses = [str(step.get("uses", "")) for step in job["steps"]]
        assert not any("action-gh-release" in u for u in uses), name
        run = "\n".join(str(step.get("run", "")) for step in job["steps"])
        assert "gh release upload" in run and "--clobber" in run, name


def test_preflight_validates_tag_and_all_checkouts_use_its_commit_sha() -> None:
    jobs = _load()["jobs"]
    preflight = jobs["preflight"]
    assert "commit_sha" in preflight["outputs"]
    run = "\n".join(str(s.get("run", "")) for s in preflight["steps"])
    assert "git ls-remote" in run
    assert "refs/tags/${TAG}^{}" in run
    assert "GITHUB_REF_TYPE" in run

    for name in ("release", "build-macos", "build-macos-intel", "build-windows"):
        job = jobs[name]
        needs = job["needs"]
        assert "preflight" in needs
        assert "create-release" in needs
        for step in _checkout_steps(job):
            assert step["with"]["ref"] == "${{ needs.preflight.outputs.commit_sha }}"


def test_quick_start_uses_the_release_tag_not_main_and_pins_images() -> None:
    body = _load()["jobs"]["create-release"]["steps"][0]["with"]["body"]
    assert (
        "raw.githubusercontent.com/goldenxingxing/OpenKimo/${{ inputs.tag }}/docker-compose.yml"
        in body
    )
    assert (
        "raw.githubusercontent.com/goldenxingxing/OpenKimo/${{ inputs.tag }}/.env.example" in body
    )
    assert "/main/docker-compose.yml" not in body
    assert "curl -fLO" in body
    assert "KIMO_IMAGE_TAG=${{ inputs.tag }}" in body
    assert "${{ env.SANDBOX_IMAGE }}:${{ inputs.tag }}" in body


def test_notarization_requires_all_three_secrets() -> None:
    jobs = _load()["jobs"]
    for name in ("build-macos", "build-macos-intel"):
        gate = jobs[name]["env"]["HAS_NOTARY_KEY"]
        for secret in (
            "APPLE_NOTARIZATION_KEY_P8",
            "APPLE_NOTARIZATION_KEY_ID",
            "APPLE_NOTARIZATION_ISSUER_ID",
        ):
            assert secret in gate
        assert gate.count("!= ''") == 3
