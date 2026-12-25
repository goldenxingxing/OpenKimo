# `.opencodereview/` — OCR 误报基线与过滤

本目录存放 open-code-review 全量扫描的**已核验误报基线**（首版建立于 2026-12-25，来源：2026-12-24 全量扫描 771 文件 / 2239 条意见的逐条核验；**未导入任何历史误报记录**）。

## 文件说明

| 文件 | 作用 |
|---|---|
| `false_positives.json` | 误报台账（source of truth）。每条记录 `id / path / start_line / summary / reason / evidence / existing_code / anchor_hash / verified_at`。 |
| `rule.json` | 供 `ocr scan` / `ocr review` 自动加载的提示词规则（`merge_system_rule: true`，不覆盖默认语言规则；每个文件一条 entry，first-match-wins）。**由脚本生成，勿手改。** |
| `sync_rule_from_ledger.py` | 从 `false_positives.json` 重新生成 `rule.json`。 |
| `filter_false_positives.py` | 扫描后过滤：按台账匹配并标记/分离已核验误报，同时检测 stale（代码已变、锚点失效）条目。 |

## 工作机制

1. **扫描时预防**：OCR 自动读取仓库 `.opencodereview/rule.json`，命中文件时把「以下问题已人工核验为误报，禁止再次报告」注入 system prompt（`User-Specific Rules (Mandatory)`）。
2. **扫描后兜底**：`python3 .opencodereview/filter_false_positives.py <scan_result.json> --out <filtered.json>`：
   - 同文件 + `existing_code` 锚点匹配（归一化哈希/包含）或文本相似度 ≥ 0.5 → 标记 `known_false_positive` 并移入 `suppressed_comments`；
   - **stale 自动解封**：每条误报绑定核验时的代码锚点；若当前文件里锚点代码已消失（代码改过），该条标为 `stale_needs_review`、不再抑制（防止代码改动后旧误报条目变成真 bug 被永久屏蔽）。
3. **维护**：新一轮扫描核验出新误报后，向 `false_positives.json` 追加条目（带当时 `existing_code`），再跑 `python3 .opencodereview/sync_rule_from_ledger.py` 更新 `rule.json`。
