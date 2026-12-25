"""配置加载：config.json（不入库），缺失字段用默认值。"""

from __future__ import annotations

import json
import math
from pathlib import Path

DEFAULTS: dict = {
    "feishu_app_id": "",
    "feishu_app_secret": "",
    "openkimo_base_url": "http://127.0.0.1:5494",
    "openkimo_token": "",
    "data_dir": "data",
    "timeout_seconds": 600,
    "show_thinking": True,
    "group_chat_enabled": False,
}


_BOOL_FIELDS = ("show_thinking", "group_chat_enabled")
_STR_FIELDS = (
    "feishu_app_id",
    "feishu_app_secret",
    "openkimo_base_url",
    "openkimo_token",
    "data_dir",
)


def _validate_config(cfg: dict) -> None:
    """Reject values that downstream code would misinterpret or crash on."""
    for key in _BOOL_FIELDS:
        if not isinstance(cfg[key], bool):
            raise ValueError(f"{key} 必须是布尔值 (true/false)，实际为 {cfg[key]!r}")
    for key in _STR_FIELDS:
        if not isinstance(cfg[key], str):
            raise ValueError(f"{key} 必须是字符串，实际为 {cfg[key]!r}")
    if not cfg["data_dir"].strip():
        raise ValueError("data_dir 不能为空")
    if not cfg["openkimo_base_url"].strip():
        raise ValueError("openkimo_base_url 不能为空")
    timeout = cfg["timeout_seconds"]
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(f"timeout_seconds 必须是正数，实际为 {timeout!r}")


def load_config(base_dir: Path) -> dict:
    cfg = dict(DEFAULTS)
    path = base_dir / "config.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config.json root must be a JSON object")
            cfg.update(data)
            _validate_config(cfg)
        except Exception as e:
            raise SystemExit(f"配置文件解析失败 {path}: {e}") from e
    if not cfg["feishu_app_id"] or not cfg["feishu_app_secret"]:
        raise SystemExit(
            f"请先在 {path} 填入 feishu_app_id / feishu_app_secret"
            f"（可复制 config.example.json 改名）"
        )
    return cfg
