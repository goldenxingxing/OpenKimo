#!/usr/bin/env python3
"""Benchmark the parts of computer use that are ours (not the driver).

Two numbers decide what a computer-use turn costs:

* **frames sent** — every screenshot is an image in the model's context, so a
  read that returns an unchanged frame is pure cost. ``--frames`` replays a
  sequence of reads and reports how many actually carried an image.
  Suppression is capped at ``MAX_IDENTICAL_FRAMES`` repeats (so the model can
  recover after compaction drops the earlier image), which means one send per
  ``MAX_IDENTICAL_FRAMES + 1`` reads no matter how long the screen sits still:
  keep ``--change-every`` at or below ``MAX_IDENTICAL_FRAMES + 1``, or the ratio
  reports the cap rather than the data. The default does, and the output says so
  when you do not.
* **our overhead** — the per-call work in the Python layer (dedup hashing and
  secure-row masking; the browser binding cache is not timed) stays in the
  hundreds of microseconds, so a regression shows up as a number instead of a
  feeling.

Both benchmarks always run; ``--json`` is the only output switch. The driver
itself is not exercised: no TCC permission, no desktop, runs anywhere.

    python scripts/bench_cua.py
    python scripts/bench_cua.py --frames 500 --change-every 4 --json
"""

from __future__ import annotations

import argparse
import base64
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kimo_cli.tools.computer import shared  # noqa: E402
from kimo_cli.tools.computer.observe import MAX_IDENTICAL_FRAMES, ComputerObserve  # noqa: E402


def _observe() -> ComputerObserve:
    """An observe tool without a Runtime: only the frame cache is needed."""
    tool = object.__new__(ComputerObserve)
    tool._frames = {}
    tool._frame_seq = 0
    return tool


class _ImageContent:
    """The shape the driver returns (``data_base64`` + ``mime_type``).

    Feeding raw ``bytes`` would skip the base64 decode ``_image_bytes`` does on
    the real path, and the timed number would then hide a regression there.
    """

    def __init__(self, payload: bytes) -> None:
        self.data_base64 = base64.b64encode(payload).decode()
        self.mime_type = "image/jpeg"


def bench_frames(total: int, change_every: int, frame_bytes: int) -> dict[str, Any]:
    tool = _observe()
    frame = _ImageContent(b"\x00" * frame_bytes)
    sent = 0
    # Only ``_with_frame`` is timed. Building the synthetic frame base64-encodes
    # it, which a real read never pays (the driver hands back encoded data);
    # timing that too dominated ``ms_per_read`` at ``--change-every 1``.
    elapsed = 0.0
    for i in range(total):
        if i and i % change_every == 0:
            # Unique per change: a repeating value would be deduped as "no
            # change" and make the headline ratio meaningless.
            frame = _ImageContent(f"frame-{i}".encode().ljust(frame_bytes, b"\x00"))  # new screen
        started = time.perf_counter()
        _, images = tool._with_frame("window:1:2", "tree", [frame])
        elapsed += time.perf_counter() - started
        sent += 1 if images else 0
    return {
        "reads": total,
        "images_sent": sent,
        "images_deduped": total - sent,
        "dedup_ratio": round(1 - sent / total, 4) if total else 0.0,
        "ms_per_read": round(elapsed / total * 1000, 4) if total else 0.0,
        # A forced resend needs a run of identical frames longer than the cap can
        # suppress, i.e. ``change_every`` above ``MAX_IDENTICAL_FRAMES + 1``, and
        # enough reads for such a run to happen at all. Up to that boundary the
        # ratio is the data itself (k=5 with the default cap is 80% either way).
        "resend_cap": MAX_IDENTICAL_FRAMES,
        "at_cap": change_every > MAX_IDENTICAL_FRAMES + 1 and total > MAX_IDENTICAL_FRAMES + 1,
    }


def bench_overhead(frame_bytes: int, tree_bytes: int, rounds: int) -> dict[str, Any]:
    tool = _observe()
    tree = "\n".join(f'AXButton "button {i}"' for i in range(tree_bytes // 24))
    secure_tree = tree.replace('AXButton "button 1"', 'AXSecureTextField "Password"', 1)

    # One stand-in for every round: the digest runs even when the frame is
    # suppressed, so the timing still covers decode + hash.
    payload = _ImageContent(b"\x01" * frame_bytes)
    frame_ns: list[int] = []
    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        tool._with_frame("window:1:2", "tree", [payload])
        frame_ns.append(time.perf_counter_ns() - t0)

    mask_ns: list[int] = []
    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        shared.mask_secure_rows(secure_tree)
        mask_ns.append(time.perf_counter_ns() - t0)

    def p50p95(samples: list[int]) -> tuple[float, float]:
        if not samples:
            return 0.0, 0.0
        ordered = sorted(samples)
        p50 = statistics.median(ordered)
        p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
        return p50 / 1000, p95 / 1000  # µs

    f50, f95 = p50p95(frame_ns)
    m50, m95 = p50p95(mask_ns)
    return {
        "frame_dedup_us_p50": round(f50, 2),
        "frame_dedup_us_p95": round(f95, 2),
        "mask_us_p50": round(m50, 2),
        "mask_us_p95": round(m95, 2),
        "tree_chars": len(secure_tree),
        "frame_bytes": frame_bytes,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Benchmark the computer-use layer")
    parser.add_argument("--frames", type=int, default=200, help="reads to replay")
    parser.add_argument(
        "--change-every",
        type=int,
        default=MAX_IDENTICAL_FRAMES,
        help="every Nth read shows a new screen; keep it at or below the resend cap + 1 "
        f"({MAX_IDENTICAL_FRAMES + 1}) or the resend cap, not the data, drives the ratio",
    )
    parser.add_argument("--frame-bytes", type=int, default=120_000, help="size of one JPEG")
    parser.add_argument("--tree-bytes", type=int, default=40_000, help="size of one tree text")
    parser.add_argument("--rounds", type=int, default=200, help="overhead rounds")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    # Clamp to the ranges the numbers are meaningful in: a zero-size frame is
    # not decodable (so it skips dedup), and negative counts report all-zero or
    # self-contradictory results.
    frame_bytes = max(1, args.frame_bytes)
    result = {
        "frames": bench_frames(max(0, args.frames), max(1, args.change_every), frame_bytes),
        "overhead": bench_overhead(frame_bytes, max(0, args.tree_bytes), max(0, args.rounds)),
    }

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    f, o = result["frames"], result["overhead"]
    cap_note = (
        f" — capped by the {f['resend_cap']}-repeat resend limit, so this is not"
        f" the dedup itself; rerun with --change-every {f['resend_cap'] + 1}"
        if f["at_cap"]
        else ""
    )
    print(
        f"frames: {f['reads']} reads, {f['images_sent']} with an image, "
        f"{f['images_deduped']} deduped ({f['dedup_ratio']:.0%}{cap_note}), "
        f"{f['ms_per_read']} ms/read"
    )
    print(
        f"overhead: frame dedup {o['frame_dedup_us_p50']} µs p50 / "
        f"{o['frame_dedup_us_p95']} µs p95 ({o['frame_bytes'] // 1024} KB frame)"
    )
    print(
        f"          secure masking {o['mask_us_p50']} µs p50 / "
        f"{o['mask_us_p95']} µs p95 ({o['tree_chars']} chars)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
