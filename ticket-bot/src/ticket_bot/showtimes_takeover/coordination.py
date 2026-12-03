"""Process-local seat reservations for independent ShowTimes workers.

These are NOT website reservations. Active selections are protected from manual
cleanup; old runs and confirmed-abandoned booking flows can release their claims.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable


class SeatCoordinator:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._claims: dict[str, dict[str, str]] = {}
        self._active_owners: set[str] = set()

    def begin_run(self, owner: str) -> int:
        """Replace an inactive run without exposing an active worker's seats."""
        job_id = owner.split(":", 1)[0]
        if not job_id or not owner.startswith(f"{job_id}:"):
            raise ValueError("Seat owner must include job and run identifiers")
        with self._lock:
            if any(
                active != owner and active.startswith(f"{job_id}:")
                for active in self._active_owners
            ):
                raise ValueError("This job already has an active seat owner")
            cleared = self.clear_job(job_id)["cleared_count"]
            self._active_owners.add(owner)
            return cleared

    def end_run(self, owner: str) -> None:
        with self._lock:
            self._active_owners.discard(owner)

    def clear_job(self, job_id: str) -> dict[str, int]:
        """Clear stale records while keeping the current run's atomic claim."""
        with self._lock:
            before = self.count_for_job(job_id)
            owners = {
                owner for claims in self._claims.values() for owner in claims.values()
                if owner.startswith(f"{job_id}:") and owner not in self._active_owners
            }
            for owner in owners:
                self.release(owner)
            retained = self.count_for_job(job_id)
            return {
                "cleared_count": before - retained,
                "retained_count": retained,
                "reservation_count": retained,
            }

    def blocked(self, event_key: str, owner: str) -> set[str]:
        with self._lock:
            return {
                key for key, held_by in self._claims.get(event_key, {}).items()
                if held_by != owner
            }

    def claim(self, event_key: str, owner: str, keys: Iterable[str]) -> bool:
        """Atomically reserve a whole seat group, replacing this owner's group."""
        wanted = {str(key) for key in keys if key}
        if not event_key or not owner:
            return False
        with self._lock:
            claims = self._claims.setdefault(event_key, {})
            if any(claims.get(key, owner) != owner for key in wanted):
                return False
            for key in list(claims):
                if claims[key] == owner and key not in wanted:
                    del claims[key]
            claims.update(dict.fromkeys(wanted, owner))
            if not claims:
                self._claims.pop(event_key, None)
            return True

    def release(self, owner: str, event_key: str | None = None) -> None:
        with self._lock:
            for event in list(self._claims):
                if event_key is not None and event != event_key:
                    continue
                claims = self._claims[event]
                for key in list(claims):
                    if claims[key] == owner:
                        del claims[key]
                if not claims:
                    del self._claims[event]

    def release_job(self, job_id: str) -> None:
        with self._lock:
            owners = {
                owner for claims in self._claims.values() for owner in claims.values()
                if owner.startswith(f"{job_id}:")
            }
            for owner in owners:
                self.release(owner)

    def count_for_job(self, job_id: str) -> int:
        with self._lock:
            return sum(
                owner.startswith(f"{job_id}:")
                for claims in self._claims.values() for owner in claims.values()
            )
