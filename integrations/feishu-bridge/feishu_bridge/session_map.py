"""飞书用户 open_id -> OpenKimo session_id 映射持久化。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class SessionMap:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._map: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                # 合法 JSON 也可能是 null/list/数字；非对象一律回退空映射。
                self._map = data if isinstance(data, dict) else {}
        except Exception as e:
            print(f"[session_map] load failed ({self.path}): {e}", flush=True)
            self._map = {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 原子写：先写同目录临时文件再 os.replace，避免进程中途崩溃把
            # JSON 截成半个文件——下次 _load() 会记录错误并重置为 {}，丢掉全部映射。
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(self._map, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except Exception as e:
            print(f"[session_map] persist failed: {e}")

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._map.get(key)

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._map[key] = value
            self._save()

    def drop(self, key: str) -> None:
        with self._lock:
            if key in self._map:
                del self._map[key]
                self._save()
