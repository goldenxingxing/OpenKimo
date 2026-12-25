#!/usr/bin/env python3
"""Post-filter an open-code-review `ocr scan` JSON result against .opencodereview/false_positives.json.

Usage:
  python3 .opencodereview/filter_false_positives.py <scan_result.json> [--out <filtered.json>] [--repo <repo_root>]

Behavior:
- Matches each scan comment to a ledger entry with same path by:
    1) anchor: normalized `existing_code` hash equals stored anchor_hash (or substring containment), OR
    2) lexical similarity of comment content vs entry.summary/reason >= 0.5 (Jaccard over CJK chars + ASCII tokens).
- Staleness check: recompute anchor presence in the CURRENT file text; if an anchor no longer exists
  (code changed since verification), that entry is marked `stale_needs_review` and NOT used for suppression.
- Output: writes filtered JSON (comments gain `known_false_positive`, `matched_fp_id` via suppressed_comments),
  keeps a separate `suppressed_comments` list in the JSON and prints a summary.
Read-only except optional --out file. Never deletes scan comments.
"""
from __future__ import annotations
import argparse, hashlib, json, re
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = HERE / "false_positives.json"


def norm_code(s: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", ln).rstrip() for ln in (s or "").splitlines()]
    return "\n".join(ln.strip() for ln in lines if ln.strip())


def anchor_hash(s: str) -> str:
    return hashlib.sha256(norm_code(s).encode("utf-8")).hexdigest()


def tokens(s: str) -> set[str]:
    s = s or ""
    cjk = set(re.findall(r"[\u4e00-\u9fff]", s))
    words = set(w.lower() for w in re.findall(r"[A-Za-z0-9_]+", s) if len(w) >= 3)
    return cjk | words


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def anchor_in_text(anchor_norm: str, file_text: str) -> bool:
    if not anchor_norm:
        return False
    if anchor_norm in norm_code(file_text):
        return True
    compact_a = re.sub(r"\s+", "", anchor_norm)
    compact_h = re.sub(r"\s+", "", file_text)
    return bool(compact_a) and compact_a in compact_h


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scan_json")
    ap.add_argument("--out", default=None)
    ap.add_argument("--repo", default=str(HERE.parent))
    args = ap.parse_args()

    repo = Path(args.repo)
    ledger = json.loads(LEDGER.read_text())
    entries = ledger.get("entries", [])
    by_path = {}
    for e in entries:
        by_path.setdefault(e["path"], []).append(e)

    stale_ids = set()
    file_cache = {}
    for e in entries:
        p = repo / e["path"]
        if p.exists():
            if e["path"] not in file_cache:
                try:
                    file_cache[e["path"]] = p.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    file_cache[e["path"]] = ""
            if not anchor_in_text(norm_code(e.get("existing_code", "")), file_cache[e["path"]]):
                stale_ids.add(e["id"])
        else:
            stale_ids.add(e["id"])

    scan = json.loads(Path(args.scan_json).read_text())
    comments = scan.get("comments") if isinstance(scan, dict) else scan
    suppressed = []
    remaining = []
    for c in comments:
        if not isinstance(c, dict):
            remaining.append(c)
            continue
        path = c.get("path") or c.get("file_path") or c.get("filePath")
        cand = []
        for e in by_path.get(path, []):
            if e["id"] in stale_ids:
                continue
            code_norm = norm_code(c.get("existing_code") or "")
            anchor_norm = norm_code(e.get("existing_code") or "")
            if anchor_norm and code_norm and (anchor_norm in code_norm or code_norm in anchor_norm):
                cand.append((1.0, e))
                continue
            sim = jaccard(tokens(c.get("content", "")), tokens((e.get("summary", "") + " " + e.get("reason", ""))))
            if sim >= 0.5:
                cand.append((sim, e))
        if cand:
            cand.sort(key=lambda kv: -kv[0])
            score, best = cand[0]
            cc = dict(c)
            cc["known_false_positive"] = True
            cc["matched_fp_id"] = best["id"]
            cc["match_score"] = round(score, 3)
            suppressed.append(cc)
        else:
            remaining.append(c)

    out_obj = dict(scan) if isinstance(scan, dict) else {}
    out_obj["comments"] = remaining
    out_obj["suppressed_comments"] = suppressed
    out_obj["false_positive_filter"] = {
        "ledger_entries": len(entries),
        "stale_entries": sorted(stale_ids),
        "suppressed": len(suppressed),
        "remaining": len(remaining),
    }
    if args.out:
        Path(args.out).write_text(json.dumps(out_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "input_comments": len(comments),
        "suppressed_as_known_false_positive": len(suppressed),
        "remaining": len(remaining),
        "stale_entries_needing_review": sorted(stale_ids),
        "written_to": args.out,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
