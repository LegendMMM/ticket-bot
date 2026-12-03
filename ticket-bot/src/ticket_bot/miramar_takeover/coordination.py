"""Thread-safe seat claims shared by Miramar jobs, optionally persisted locally."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from uuid import UUID


def _job_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError("座位協調需要有效的任務 ID。")
    return value


def _event_key(identity: Mapping[str, str]) -> str:
    if not isinstance(identity, Mapping):
        raise ValueError("座位協調需要明確的電影與場次 ID。")
    try:
        movie_id = str(UUID(identity.get("movie_id", "")))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("座位協調的電影 ID 格式錯誤。") from exc
    session = identity.get("session", "")
    if not isinstance(session, str) or not re.fullmatch(r"[1-9][0-9]{0,11}", session):
        raise ValueError("座位協調的場次 ID 格式錯誤。")
    return f"{movie_id}:{session}"


def _seat_keys(keys: list[str]) -> set[str]:
    if not isinstance(keys, list) or not keys or any(
        not isinstance(key, str) or not key.strip() for key in keys
    ) or len(set(keys)) != len(keys):
        raise ValueError("座位保留清單必須包含不重複的完整座位 key。")
    return set(keys)


class SeatCoordinator:
    """Coordinate all jobs in one controller, without expiring uncertain claims.

    A claim is not proof of a cinema reservation. It only prevents another local
    job from selecting the same seat while the outcome remains unresolved.
    Use one coordinator per controller. A registry persists claims across
    controller restarts; explicit ``release(job_id)`` clears them after review.
    """

    def __init__(self, registry_path: str | Path | None = None):
        self.registry_path = Path(registry_path) if registry_path is not None else None
        self._lock = threading.RLock()
        self._claims: dict[str, dict[str, set[str]]] = {}
        if self.registry_path is not None and self.registry_path.exists():
            self._claims = self._load()

    def _load(self) -> dict[str, dict[str, set[str]]]:
        try:
            payload = json.loads(self.registry_path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict) or set(payload) != {"version", "jobs"}:
                raise ValueError("Invalid registry")
            if type(payload["version"]) is not int or payload["version"] != 1:
                raise ValueError("Unsupported registry version")
            if not isinstance(payload["jobs"], dict):
                raise ValueError("Invalid jobs")
            claims = {}
            occupied: dict[str, set[str]] = {}
            for job_id, records in payload["jobs"].items():
                _job_id(job_id)
                if not isinstance(records, list) or not records:
                    raise ValueError("Invalid job claims")
                claims[job_id] = {}
                for record in records:
                    if not isinstance(record, dict) or set(record) != {"movie_id", "session", "seats"}:
                        raise ValueError("Invalid claim")
                    event = _event_key(record)
                    keys = _seat_keys(record["seats"])
                    if event in claims[job_id] or keys & occupied.get(event, set()):
                        raise ValueError("Conflicting saved claims")
                    claims[job_id][event] = keys
                    occupied.setdefault(event, set()).update(keys)
            return claims
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError("美麗華座位保留紀錄無法驗證；請先人工檢查，勿直接清除。") from exc

    def _persist(self, claims: dict[str, dict[str, set[str]]]) -> None:
        if self.registry_path is None:
            return
        jobs = {}
        for job_id, events in claims.items():
            jobs[job_id] = []
            for event, keys in sorted(events.items()):
                movie_id, session = event.split(":", 1)
                jobs[job_id].append({"movie_id": movie_id, "session": session, "seats": sorted(keys)})
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.registry_path.parent,
                prefix=self.registry_path.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump({"version": 1, "jobs": jobs}, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.registry_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def claimed_by_others(self, identity: Mapping[str, str], job_id: str) -> set[str]:
        event = _event_key(identity)
        _job_id(job_id)
        with self._lock:
            return {
                key for owner, events in self._claims.items() if owner != job_id
                for key in events.get(event, set())
            }

    def claim(self, job_id: str, identity: Mapping[str, str], keys: list[str]) -> bool:
        """Atomically add the entire group, or leave every existing claim intact."""
        _job_id(job_id)
        event = _event_key(identity)
        desired = _seat_keys(keys)
        with self._lock:
            if any(desired & events.get(event, set()) for owner, events in self._claims.items() if owner != job_id):
                return False
            if desired.issubset(self._claims.get(job_id, {}).get(event, set())):
                return True
            updated = {owner: {key: set(value) for key, value in events.items()} for owner, events in self._claims.items()}
            updated.setdefault(job_id, {}).setdefault(event, set()).update(desired)
            self._persist(updated)
            self._claims = updated
            return True

    def count_for_job(self, job_id: str) -> int:
        _job_id(job_id)
        with self._lock:
            return sum(len(keys) for keys in self._claims.get(job_id, {}).values())

    def release(self, job_id: str) -> None:
        """Release a job after its selected seats/order have been checked manually."""
        _job_id(job_id)
        with self._lock:
            if job_id not in self._claims:
                return
            updated = {owner: events for owner, events in self._claims.items() if owner != job_id}
            self._persist(updated)
            self._claims = updated
