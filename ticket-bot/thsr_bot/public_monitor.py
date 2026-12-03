"""Monitor public website reports without presenting them as verified inventory."""
from datetime import timedelta

from .core import now_taipei
from .monitor import MAX_AGE_SECONDS, SeatMonitor, timestamp


class PublicSeatMonitor(SeatMonitor):
    requires_credentials = False
    wait_before_five = False

    def __init__(self, *, client_factory=None, clock=now_taipei):
        if client_factory is None:
            from .third_party import ThirdPartyClient
            client_factory = ThirdPartyClient
        super().__init__(client_factory=client_factory, clock=clock)
        self._credentials = ('', '')
        self._source_url = 'https://www.opendata.vip/tdx/thsrSeatStatus'
        self._message = '選擇路線後即可開始；不需要金鑰、登入或驗證碼'

    def configure(self, *_):
        raise ValueError('此來源不需要金鑰')

    def snapshot(self):
        with self._lock:
            result = super().snapshot()
            now = self._clock()
            checked = timestamp(self._last_checked)
            expired = (not checked or now - checked > timedelta(seconds=MAX_AGE_SECONDS)
                       or checked > now or self._day != now.date().isoformat())
            rows = []
            for saved in self._rows:
                if self._day == now.date().isoformat() and saved['departure'] <= now.strftime('%H:%M'):
                    continue
                row = dict(saved)
                if expired:
                    row.update(stale=True, available=False, status='查詢結果已過期／請重新查詢')
                rows.append(row)
            result.update(rows=rows, source_url=self._source_url, provider='opendata.vip',
                          source_updated=None, source_date_verified=False,
                          source_notice='網站未提供餘位日期與更新時間，無法確認為最新當日庫存')
            return result

    def _apply(self, observation):
        with self._lock:
            now = self._clock()
            if self._stop.is_set() or self._day != now.date().isoformat():
                return
            self._rows = observation.rows
            self._source_url = observation.source_url
            self._last_checked = now.isoformat()
            self._error_count = 0
            count = sum(row.get('reported_available', False) for row in self._rows)
            self._update('monitoring', f'已讀取網站 {len(self._rows)} 班停靠站參考，其中 {count} 班顯示有位；全程餘位與來源更新時間未確認，不發有位提醒')
