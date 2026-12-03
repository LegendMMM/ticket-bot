"""Persistent Miramar jobs; browser assignment is server-owned, never client input."""
from __future__ import annotations

import json
import re
import socket
import threading
from uuid import uuid4

from miramar_bot import browser
from ticket_bot.miramar_takeover.coordination import SeatCoordinator


class JobManager:
    def __init__(self, default, factory):
        self.lock = threading.RLock()
        self.factory = factory
        self.root = default.config_path.parent / 'miramar-jobs'
        self.registry = self.root / 'registry.json'
        self.coordinator = SeatCoordinator(self.root / 'claims.json')
        default.coordinator = self.coordinator
        self.jobs = {'default': default}
        self.error = ''
        try:
            if self.registry.exists():
                data = json.loads(self.registry.read_text(encoding='utf-8'))
                if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('jobs'), list):
                    raise ValueError('Invalid registry')
                ids, ports = set(), set()
                for item in data['jobs']:
                    if (not isinstance(item, dict) or set(item) != {'id', 'name', 'port'}
                            or not isinstance(item['id'], str) or not re.fullmatch(r'[0-9a-f]{12}', item['id'])
                            or not isinstance(item['name'], str) or not 1 <= len(item['name'].strip()) <= 60
                            or type(item['port']) is not int or not 19444 <= item['port'] <= 19543
                            or item['id'] in ids or item['port'] in ports):
                        raise ValueError('Invalid job')
                    ids.add(item['id'])
                    ports.add(item['port'])
                for item in data['jobs']:
                    self.jobs[item['id']] = self._controller(item)
        except (OSError, ValueError, TypeError, KeyError):
            self.error = '多任務紀錄無法讀取；已保留原檔，暫停新增任務。'

    def _controller(self, item):
        return self.factory(self.root / item['id'] / 'config.json',
                            managed_browser=browser.ManagedBrowser(item['port']),
                            job_id=item['id'], job_name=item['name'], coordinator=self.coordinator)

    def _definitions(self, skip=None):
        return [{'id': key, 'name': value.job_name, 'port': value.browser.CDP_PORT}
                for key, value in self.jobs.items() if key not in ('default', skip)]

    def _write(self, definitions):
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.registry.with_suffix('.tmp')
        temporary.write_text(json.dumps({'version': 1, 'jobs': definitions}, ensure_ascii=False), encoding='utf-8')
        temporary.replace(self.registry)

    def _editable(self, job_id):
        """Caller holds self.lock. The default job lives outside the registry and stays as it is."""
        if self.error:
            raise ValueError(self.error)
        job = self.get(job_id)
        if job_id == 'default':
            raise ValueError('預設任務不能改名或刪除。')
        return job

    def rename(self, job_id, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise ValueError('任務名稱需為1至60字。')
        with self.lock:
            job = self._editable(job_id)
            with job.lock:
                previous, job.job_name = job.job_name, name.strip()
                try:
                    self._write(self._definitions())
                except OSError:
                    job.job_name = previous
                    raise ValueError('任務名稱無法儲存，請再試一次。') from None
            return {'id': job_id, 'name': job.job_name, 'port': job.browser.CDP_PORT}

    def delete(self, job_id):
        """Drop a job from the list and release its seat claims. Its Chrome profile and files stay on disk."""
        with self.lock:
            job = self._editable(job_id)
            with job.lock:
                job._idle()
                try:
                    self._write(self._definitions(skip=job_id))
                except OSError:
                    raise ValueError('任務清單無法儲存，請再試一次。') from None
                del self.jobs[job_id]
            self.coordinator.release(job_id)

    def get(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise ValueError('找不到指定任務。')
            return self.jobs[job_id]

    def snapshots(self):
        with self.lock:
            result = []
            for job_id, job in self.jobs.items():
                state = job.snapshot()
                result.append({'id': job_id, 'name': job.job_name, 'port': state['cdp_port'],
                               'status': state['status'], 'running': state['running'],
                               'claims': self.coordinator.count_for_job(job_id)})
            return result

    def create(self, name, copy_from=None):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise ValueError('任務名稱需為1至60字。')
        with self.lock:
            if self.error:
                raise ValueError(self.error)
            used = {job.browser.CDP_PORT for job in self.jobs.values()}
            port = None
            for candidate in range(19444, 19544):
                if candidate in used:
                    continue
                with socket.socket() as probe:
                    try:
                        probe.bind(('127.0.0.1', candidate))
                    except OSError:
                        continue
                port = candidate
                break
            if port is None:
                raise ValueError('沒有可用的美麗華專用瀏覽器連接埠。')
            source = self.get(copy_from) if copy_from is not None else None
            item = {'id': uuid4().hex[:12], 'name': name.strip(), 'port': port}
            job = self._controller(item)
            if source is not None:
                with source.lock:
                    job.config = {**source.config, 'sale_time': source.config.get('sale_time', '') if source.config.get('target_mode') == 'discover' else ''}
                if job.config.get('target_url') or job.config.get('target_mode') == 'discover':
                    job._save(job.config)
            # Snapshot notification preferences, never expose the webhook in responses.
            settings_path = (source or self.jobs['default']).notifier.settings_path
            if settings_path.is_file():
                job.notifier.settings_path.parent.mkdir(parents=True, exist_ok=True)
                job.notifier.settings_path.write_bytes(settings_path.read_bytes())
            self._write(self._definitions() + [item])
            self.jobs[item['id']] = job
            return item
