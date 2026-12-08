"""Persistent task identities with independent controllers and browser profiles."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
import threading
from uuid import uuid4

from ticket_bot.web.storage import SettingsStore, atomic_write


# Including the main task. Each task gets its own Chrome port (9400+) and profile.
MAX_JOBS = 12


@dataclass
class Job:
    id: str
    name: str
    debug_port: int
    controller: object
    settings: SettingsStore


def _tag(job: Job) -> None:
    """讓任務的 controller 知道自己是哪個任務，提醒才接得到 Discord 上對的狀態卡。"""
    try:
        job.controller.job_ref = f"v:{job.id}"
    except AttributeError:
        pass


class JobRegistry:
    def __init__(self, root: Path, default_controller, default_settings, factory, port_open):
        self.root = root
        self.lock = threading.RLock()
        self.factory = factory
        self.port_open = port_open
        self.jobs = {"default": Job("default", "主要任務", 9222, default_controller, default_settings)}
        _tag(self.jobs["default"])
        manifest = root / "jobs.json"
        if manifest.exists():
            for item in json.loads(manifest.read_text(encoding="utf-8")):
                identity, port = item["id"], item["debug_port"]
                if (not isinstance(identity, str) or len(identity) != 32
                        or any(c not in "0123456789abcdef" for c in identity)
                        or not isinstance(port, int) or not 9400 <= port <= 9999
                        or identity in self.jobs or any(j.debug_port == port for j in self.jobs.values())):
                    raise ValueError("多任務設定格式不正確")
                self.jobs[identity] = Job(identity, str(item["name"])[:60], port, factory(),
                                          SettingsStore(root / identity / "settings.json"))
                _tag(self.jobs[identity])

    def get(self, identity: str) -> Job:
        with self.lock:
            if identity not in self.jobs:
                raise ValueError("找不到搶票任務，請重新選擇")
            return self.jobs[identity]

    def create(self, name: str = "") -> Job:
        with self.lock:
            if len(self.jobs) >= MAX_JOBS:
                raise ValueError(f"最多同時保留 {MAX_JOBS} 個任務，避免過度佔用電腦資源")
            used = {job.debug_port for job in self.jobs.values()}
            used.add(int(self.jobs["default"].settings.read().get("attach_debug_port", 9222)))
            port = next((p for p in range(9400, 10000) if p not in used and not self.port_open(p)), None)
            if port is None:
                raise ValueError("沒有可用的瀏覽器連接埠")
            identity = uuid4().hex
            job = Job(identity, name.strip()[:60] or f"搶票任務 {len(self.jobs) + 1}", port,
                      self.factory(), SettingsStore(self.root / identity / "settings.json"))
            self._persist([*self.jobs.values(), job])
            self.jobs[identity] = job
            _tag(job)
            return job

    def _persist(self, jobs) -> None:
        entries = [dict(id=j.id, name=j.name, debug_port=j.debug_port) for j in jobs if j.id != "default"]
        atomic_write(self.root / "jobs.json", json.dumps(entries, ensure_ascii=False, indent=2))

    def rename(self, identity: str, name: str) -> Job:
        with self.lock:
            job = self.get(identity)
            if job.id == "default":
                raise ValueError("主要任務不能改名")
            clean = str(name or "").strip()[:60]
            if not clean:
                raise ValueError("請輸入任務名稱")
            previous, job.name = job.name, clean
            try:
                self._persist(self.jobs.values())
            except OSError:
                job.name = previous
                raise
            return job

    def remove(self, identity: str) -> None:
        """Forget a stopped task. Its Chrome profile folder is kept on disk."""
        with self.lock:
            job = self.get(identity)
            if job.id == "default":
                raise ValueError("主要任務不能刪除")
            if job.controller.snapshot()["running"]:
                raise ValueError("任務執行中，請先停止再刪除")
            self._persist([j for j in self.jobs.values() if j.id != identity])
            del self.jobs[identity]

    def browser_port(self, job: Job) -> int:
        """The Chrome debugging port this task drives right now."""
        if job.id != "default" or job.controller.snapshot()["running"]:
            return job.debug_port
        try:
            return int(job.settings.read().get("attach_debug_port", job.debug_port))
        except (TypeError, ValueError):
            return job.debug_port

    @staticmethod
    def _summary(job: Job) -> dict:
        """What the task is set to buy, so several tasks can be told apart."""
        try:
            values = job.settings.read()
        except (OSError, ValueError):
            values = {}
        scheduled = values.get("sale_time_enabled") is True
        date, clock = str(values.get("sale_time_date") or ""), str(values.get("sale_time_time") or "")
        return dict(showtime=str(values.get("selected_showtime_value") or ""),
                    ticket_count=str(values.get("ticket_count") or ""),
                    ticket_type=str(values.get("ticket_type") or ""),
                    sale_at=f"{date} {clock}" if scheduled and date and clock else "")

    def snapshots(self) -> list[dict]:
        with self.lock:
            jobs = list(self.jobs.values())
            ports = {j.id: self.browser_port(j) for j in jobs}
        # Probe every task's Chrome port at once so N tasks cost one timeout.
        unique = sorted(set(ports.values()))
        with ThreadPoolExecutor(max_workers=max(1, len(unique))) as pool:
            open_by_port = dict(zip(unique, pool.map(lambda port: bool(self.port_open(port)), unique)))
        with self.lock:
            items = []
            for j in jobs:
                snap = j.controller.snapshot()
                port = ports[j.id]
                logs = snap.get("logs") or []
                items.append(dict(id=j.id, name=j.name, debug_port=port,
                                  status=snap["status"], running=snap["running"],
                                  phase=snap.get("phase", "idle"),
                                  last_log=str(logs[-1]) if logs else "",
                                  blocked_reason=str(snap.get("blocked_reason") or ""),
                                  summary=self._summary(j),
                                  browser_open=open_by_port[port]))
            return items

    def check_port(self, job: Job, port: int) -> None:
        with self.lock:
            for other in self.jobs.values():
                if other.id == job.id:
                    continue
                reserved = other.debug_port
                if other.id == "default":
                    reserved = int(other.settings.read().get("attach_debug_port", 9222))
                if other.controller.snapshot()["running"]:
                    reserved = other.debug_port
                if port == reserved:
                    raise ValueError("這個瀏覽器連接埠已分配給另一個任務")
