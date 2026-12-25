"""飞书用户 open_id -> OpenKimo session_id 映射持久化。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

_MISSING = object()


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
                # 对象里也只保留字符串键值：非字符串的值（如数字/列表）会被
                # 当成 session_id 拼进 WebSocket URL，按缺失处理更安全。
                if isinstance(data, dict):
                    self._map = {
                        k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)
                    }
                else:
                    self._map = {}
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
            print(f"[session_map] persist failed: {e}", flush=True)
            # 写盘失败必须让调用方知道：以前吞掉异常会让内存与磁盘不一致，
            # 例如 drop() 报成功但重启后旧映射又“复活”。
            raise

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._map.get(key)

    def set(self, key: str, value: str) -> None:
        with self._lock:
            previous = self._map.get(key, _MISSING)
            self._map[key] = value
            try:
                self._save()
            except Exception:
                # 写盘失败则回滚内存，避免内存与磁盘各说各话。
                if previous is _MISSING:
                    self._map.pop(key, None)
                else:
                    self._map[key] = previous  # type: ignore[assignment]
                raise

    def drop(self, key: str) -> None:
        with self._lock:
            if key not in self._map:
                return
            previous = self._map.pop(key)
            try:
                self._save()
            except Exception:
                self._map[key] = previous
                raise
