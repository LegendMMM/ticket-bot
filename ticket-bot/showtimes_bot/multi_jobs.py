"""In-memory job registry; each worker owns its browser port and Flask state."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Callable
from uuid import uuid4


class MultiJobManager:
    def __init__(self, coordinator, registry_path: Path | None = None) -> None:
        self.coordinator = coordinator
        self.lock = threading.RLock()
        self.notification_lock = threading.RLock()
        self.apps: dict[str, object] = {}
        self.browser_ports: set[int] = set()
        self._next_port = 9334
        self.registry_path = registry_path
        self.registry_error = ""

    def restore(self, factory: Callable) -> None:
        path = self.registry_path
        if path is None or not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise ValueError("unsupported registry")
            definitions = payload["jobs"]
            if not isinstance(definitions, list):
                raise ValueError("invalid jobs")
            ids, ports = set(), set()
            for item in definitions:
                if not isinstance(item, dict):
                    raise ValueError("invalid job")
                job_id, name, port = item.get("id"), item.get("name"), item.get("debug_port")
                if (
                    not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{12}", job_id)
                    or not isinstance(name, str) or not name.strip() or len(name) > 60
                    or type(port) is not int or not 9334 <= port <= 65535
                    or job_id in ids or port in ports
                ):
                    raise ValueError("invalid job definition")
                ids.add(job_id)
                ports.add(port)
            for item in definitions:
                factory(item["id"], item["name"], item["debug_port"])
            default_name, default = payload.get("default_name"), self.apps.get("default")
            if default is not None and isinstance(default_name, str) and 0 < len(default_name.strip()) <= 60:
                default.config["SHOWTIMES_JOB_NAME"] = default_name.strip()
            if ports:
                self._next_port = max(ports) + 1
        except (OSError, ValueError, KeyError, TypeError):
            self.registry_error = "多開任務紀錄無法讀取；已保留原檔，暫停新增與刪除任務。"

    def _persist(self, *, excluded: str | None = None) -> None:
        if self.registry_error:
            raise RuntimeError(self.registry_error)
        if self.registry_path is None:
            return
        definitions = [
            {"id": job_id, "name": app.config["SHOWTIMES_JOB_NAME"], "debug_port": app.config["SHOWTIMES_DEBUG_PORT"]}
            for job_id, app in self.apps.items()
            if job_id not in {"default", excluded}
        ]
        path = self.registry_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                temporary = handle.name
                payload = {"version": 1, "jobs": definitions}
                default = self.apps.get("default")
                if default is not None and default.config["SHOWTIMES_JOB_NAME"] != "預設任務":
                    payload["default_name"] = default.config["SHOWTIMES_JOB_NAME"]
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            os.replace(temporary, path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def register(self, app) -> None:
        with self.lock:
            self.apps[app.config["SHOWTIMES_JOB_ID"]] = app

    def get(self, job_id: str):
        with self.lock:
            return self.apps.get(job_id)

    def snapshot(self, app) -> dict:
        job_id = app.config["SHOWTIMES_JOB_ID"]
        return {
            "id": job_id,
            "name": app.config["SHOWTIMES_JOB_NAME"],
            "debug_port": app.config["SHOWTIMES_DEBUG_PORT"],
            "running": bool(app.bot_state["running"]),
            "status": "starting" if app.start_lock.locked() and not app.bot_state["running"] else app.bot_state["status"],
            "url": "/" if job_id == "default" else f"/jobs/{job_id}/",
            "reservation_count": self.coordinator.count_for_job(job_id),
        }

    def list_jobs(self) -> list[dict]:
        with self.lock:
            return [self.snapshot(app) for app in self.apps.values()]

    def create(self, name: str, factory: Callable, is_port_open: Callable):
        with self.lock:
            if self.registry_error:
                raise RuntimeError(self.registry_error)
            default = self.apps.get("default")
            if default is not None and (
                default.start_lock.locked()
                or (default.bot_state["running"] and not default.config.get("SHOWTIMES_RUN_COORDINATED", False))
            ):
                raise RuntimeError("請先停止預設任務再新增多開，讓所有任務從開始就共用座位避讓。")
            reserved = {app.config["SHOWTIMES_DEBUG_PORT"] for app in self.apps.values()}
            while self._next_port <= 65535 and (
                self._next_port in reserved or is_port_open(self._next_port)
            ):
                self._next_port += 1
            if self._next_port > 65535:
                raise ValueError("沒有可用的秀泰 Chrome 連接埠。")
            port = self._next_port
            self._next_port += 1
            job_id = uuid4().hex[:12]
            app = factory(job_id, name or f"任務 {len(self.apps) + 1}", port)
            self.apps[job_id] = app
            try:
                self._persist()
            except (OSError, RuntimeError):
                self.apps.pop(job_id, None)
                raise
            return self.snapshot(app)

    def rename(self, job_id: str, name: str) -> dict:
        with self.lock:
            app = self.apps.get(job_id)
            if app is None:
                raise KeyError(job_id)
            clean = str(name or "").strip()
            if not clean or len(clean) > 60:
                raise ValueError("任務名稱需為 1 到 60 字。")
            previous, app.config["SHOWTIMES_JOB_NAME"] = app.config["SHOWTIMES_JOB_NAME"], clean
            try:
                self._persist()
            except (OSError, RuntimeError):
                app.config["SHOWTIMES_JOB_NAME"] = previous
                raise
            return self.snapshot(app)

    def validate_port(self, job_id: str, port: int) -> None:
        with self.lock:
            if not 1024 <= port <= 65535 or port == 9222:
                raise ValueError("請使用有效的秀泰 Chrome 連接埠，不能使用威秀的 9222。")
            app = self.apps[job_id]
            if job_id != "default" and port != app.config["SHOWTIMES_DEBUG_PORT"]:
                raise ValueError("多開任務的 Chrome 連接埠固定，不能改用其他任務的瀏覽器。")
            if any(
                other_id != job_id and other.config["SHOWTIMES_DEBUG_PORT"] == port
                for other_id, other in self.apps.items()
            ):
                raise ValueError("這個 Chrome 連接埠已分配給其他秀泰任務。")

    def update_notification_settings(self, **settings) -> None:
        with self.notification_lock, self.lock:
            for app in self.apps.values():
                app.bot_state.update(settings)

    def delete(self, job_id: str) -> None:
        with self.lock:
            if job_id == "default":
                raise ValueError("預設任務不能刪除。")
            app = self.apps.get(job_id)
            if app is None:
                raise KeyError(job_id)
            if not app.start_lock.acquire(blocking=False):
                raise RuntimeError("任務正在啟動，請先等候或停止。")
            try:
                if app.bot_state["running"]:
                    raise RuntimeError("請先停止任務，等候清理完成後再刪除。")
                self._persist(excluded=job_id)
                app.config["SHOWTIMES_JOB_DELETED"] = True
                self.coordinator.release_job(job_id)
                del self.apps[job_id]
            finally:
                app.start_lock.release()
