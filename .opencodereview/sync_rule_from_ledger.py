#!/usr/bin/env python3
"""Regenerate OpenKimo/.opencodereview/rule.json from false_positives.json.

Source of truth is false_positives.json; never hand-edit rule.json.
Usage: python3 .opencodereview/sync_rule_from_ledger.py
"""
import json, re, collections
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = HERE / "false_positives.json"
RULE = HERE / "rule.json"


def short(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


ledger = json.loads(LEDGER.read_text())
by_file = collections.defaultdict(list)
for e in ledger.get("entries", []):
    by_file[e["path"]].append(e)

rules = []
for path in sorted(by_file):
    arr = sorted(by_file[path], key=lambda x: x.get("id", ""))
    lines = ["以下问题已人工核验为误报（2026-12-25 全量扫描核验），审查本文件时禁止再次报告："]
    for i, e in enumerate(arr, 1):
        lines.append(
            f"{i}. [{e['id']}] 原意见摘要：{short(e.get('summary', ''), 110)} —— 误报原因：{short(e.get('reason', ''), 140)} 反证：{short(e.get('evidence', ''), 150)}"
        )
    lines.append("（说明：本规则只豁免上述已核验的误报模式；同一文件里出现的新问题仍须正常报告。）")
    rules.append({"path": path, "rule": "\n".join(lines), "merge_system_rule": True})

RULE.write_text(json.dumps({"rules": rules}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"rule.json regenerated: {len(rules)} file entries from {sum(len(v) for v in by_file.values())} false positives")
