"""Observed in89 homepage -> seat selection; never submits an order or payment."""
from __future__ import annotations

from datetime import date
import math
import re
import time
from urllib.parse import urlparse, parse_qs

HOME_URL = 'https://www.in89cinemax.com/index.aspx?TheaterId=17'
DEFAULT_MOVIE = '《復仇者聯盟:終局之戰》加碼重映 IMAX 特別場-2D IMAX(英語)'


def validate_config(raw):
    result = dict(raw)
    movie = str(raw.get('movie', raw.get('movie_label', DEFAULT_MOVIE))).strip()
    if not movie or len(movie) > 180 or 'IMAX' not in movie:
        raise ValueError('請填入官網完整 IMAX 電影名稱。')
    result['movie'] = movie
    result['date'] = date.fromisoformat(str(raw.get('date', '2026-09-27'))).isoformat()
    result['time'] = str(raw.get('time', '13:40'))
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', result['time']):
        raise ValueError('場次時間必須為 HH:MM。')
    for key, default, minimum, maximum in [('count', 1, 1, 4), ('interval', 5, 3, 120), ('timeout', 0, 0, 7200)]:
        value = raw.get(key, default)
        if isinstance(value, bool):
            raise ValueError(f'{key} 必須為整數。')
        number = float(value)
        if not math.isfinite(number) or not number.is_integer() or not minimum <= number <= maximum:
            raise ValueError(f'{key} 必須介於 {minimum} 與 {maximum}。')
        result[key] = int(number)
    result['preferred_row'] = str(raw.get('preferred_row', '')).strip().upper()
    if result['preferred_row'] and not re.fullmatch('[A-Z]{1,2}', result['preferred_row']):
        raise ValueError('偏好排數請填英文字母。')
    result['auto_next'] = raw.get('auto_next', False)
    if not isinstance(result['auto_next'], bool):
        raise ValueError('auto_next 必須為布林值。')
    return result


def official_url(url):
    p = urlparse(url)
    return (p.scheme == 'https' and p.hostname == 'www.in89cinemax.com'
            and p.port in (None, 443) and not p.username and not p.password
            and parse_qs(p.query).get('TheaterId') == ['17'])


SNAPSHOT_JS = r'''() => {
 const rows = [...document.querySelectorAll('.seat-row')];
 const seats = [];
 rows.forEach((row, ri) => {
   let segment=0, position=0;
   for (const el of row.children) {
     if (el.matches('label.seat-trail')) { segment++; position++; continue; }
     if (!el.matches('label[for]')) continue;
     const id=el.getAttribute('for');
     const input=document.getElementById(id);
     const match=/^([A-Z]+)-(\d+)$/.exec(id);
     if (!match) {position++; continue;}
     seats.push({id, row:match[1], number:Number(match[2]), row_index:ri,
       segment, position:position++, available:!!input && input.matches('input.seatbox[type=checkbox]')
         && !input.disabled && input.getAttribute('data-name')==='一般座位'
         && input.getAttribute('data-specially')==='0', checked:!!input?.checked});
   }
 });
 return {url:location.href, title:document.title, ready_state:document.readyState,
   summary:document.querySelector('.order-infor')?.innerText || '', seats,
   selected:[...document.querySelectorAll('.seat-list input:checked')].map(x=>x.id),
   movie_options:[...document.querySelectorAll('select')].map(x=>[...x.options].map(o=>({value:o.value,text:o.text,disabled:o.disabled}))),
   modal:[...document.querySelectorAll('.swal-overlay--show-modal .swal-text')].map(x=>x.innerText).join('\n')};
}'''


def choose_seats(seats, count, preferred_row=''):
    """Contiguous physical positions; never cross an aisle or use special seats."""
    if not seats:
        return []
    middle_row = max(s['row_index'] for s in seats) * 0.6
    middle_pos = (min(s['position'] for s in seats) + max(s['position'] for s in seats)) / 2
    groups = []
    for start in seats:
        group = [s for s in seats if s['row'] == start['row'] and s['segment'] == start['segment']
                 and start['position'] <= s['position'] < start['position'] + count]
        if len(group) != count or not all(s['available'] and not s['checked'] for s in group):
            continue
        numbers = sorted(s['number'] for s in group)
        if numbers[-1] - numbers[0] != count - 1:
            continue
        score = (bool(preferred_row and start['row'] != preferred_row),
                 abs(start['row_index'] - middle_row),
                 abs(sum(s['position'] for s in group) / count - middle_pos))
        groups.append((score, group))
    return min(groups, key=lambda x: x[0])[1] if groups else []


def target_matches(snapshot, config):
    if not official_url(snapshot['url']):
        return False
    p = urlparse(snapshot['url'])
    if p.path.lower() != '/order_field.aspx':
        return False
    if parse_qs(p.query).get('select_movie') != [config['movie']]:
        return False
    summary = snapshot['summary']
    return (re.search(r'選擇日期：\s*' + re.escape(config['date']) + r'\s', summary) is not None
            and re.search(r'選擇場次：\s*' + re.escape(config['time']) + r'\s*-\s*IMAX廳', summary) is not None
            and '嘉義影食匯' in summary and re.search(r'放映版本：\s*2D\s+IMAX', summary) is not None)


def get_page(browser):
    pages = [p for context in browser.contexts for p in context.pages
             if urlparse(p.url).hostname == 'www.in89cinemax.com']
    if len(pages) != 1 or not official_url(pages[0].url):
        raise ValueError('專用 Chrome 必須只有一個嘉義 in89 官方分頁。')
    pages[0].set_default_timeout(8000)
    return pages[0]


def inspect_page():
    from playwright.sync_api import sync_playwright
    from .browser import CDP_URL, verify_browser
    verify_browser()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL)
        page = get_page(browser)
        data = page.evaluate(SNAPSHOT_JS)
        data['available'] = sum(s['available'] for s in data['seats'])
        return data


def dismiss_known_notice(page):
    close = page.get_by_role('button', name='Close (Esc)', exact=True)
    if close.count() and close.is_visible():
        close.click()
    modal = page.locator('.swal-overlay--show-modal')
    if modal.count() and modal.is_visible():
        text = modal.inner_text()
        if '您現在所訂購為「嘉義影食匯_in89豪華影城」電影票' in text:
            modal.get_by_role('button', name='OK', exact=True).click()
        else:
            raise ValueError('官網出現提示，已保留頁面供人工處理：' + text[:200])


def wait_option(page, index, predicate, stop, seconds=8):
    until = time.monotonic() + seconds
    while not stop.is_set() and time.monotonic() < until:
        if not official_url(page.url) or urlparse(page.url).path.lower() != '/index.aspx':
            raise ValueError('等待場次時頁面已變更，已停止。')
        lists = page.evaluate(SNAPSHOT_JS)['movie_options']
        matches = [o for o in lists[index] if o['value'] and not o['disabled'] and predicate(o['text'])] if len(lists) > index else []
        if len(matches) > 1:
            raise ValueError('同一條件符合多個場次，請人工核對。')
        if matches:
            return matches[0]
        stop.wait(0.3)
    return None


def enter_target_once(page, config, stop):
    page.goto(HOME_URL, wait_until='domcontentloaded')
    dismiss_known_notice(page)
    for index, predicate in [
        (1, lambda text: text == config['movie']),
        (2, lambda text: text.startswith(config['date'] + ' ')),
        (3, lambda text: text.startswith(config['time'] + ' (IMAX廳')),
    ]:
        option = wait_option(page, index, predicate, stop)
        if option is None or stop.is_set():
            return False
        page.locator('select').nth(index).select_option(option['value'])
    if stop.is_set():
        return False
    page.get_by_role('button', name='立即訂票').click()
    page.wait_for_url('**/order_field.aspx?**', timeout=15000)
    page.locator('.seat-list').wait_for(state='visible', timeout=15000)
    dismiss_known_notice(page)
    return True


def safe_to_retry(snapshot, config):
    if not official_url(snapshot.get('url', '')) or snapshot.get('selected'):
        return False
    if snapshot.get('modal'):
        return False
    path = urlparse(snapshot['url']).path.lower()
    return ((path == '/index.aspx' and len(snapshot.get('movie_options', [])) == 4)
            or (path == '/order_field.aspx' and target_matches(snapshot, config)
                and bool(snapshot.get('seats'))))


class FlowStopped(Exception):
    pass


def read_snapshot(page, stop, publish=None):
    """Wait through transient navigation/context failures without touching the page."""
    from playwright.sync_api import Error as BrowserOperationError
    failures = 0
    while not stop.is_set():
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
            if snapshot.get('ready_state') == 'loading':
                stop.wait(1)
                continue
            return snapshot
        except BrowserOperationError as exc:
            if getattr(page, 'is_closed', lambda: False)():
                raise ValueError('專用瀏覽器分頁已關閉，請重新開啟後開始任務。') from None
            failures += 1
            if publish and (failures == 1 or failures % 10 == 0):
                publish({'status':'recovering', 'message':
                         f'頁面暫時無法讀取（{type(exc).__name__}），等待恢復中；任務未停止。'})
            stop.wait(min(10, 2 + failures))
    raise FlowStopped()


def refresh_target_once(page, config, stop):
    snapshot = page.evaluate(SNAPSHOT_JS)
    if snapshot['selected'] or not target_matches(snapshot, config) or snapshot.get('modal'):
        raise ValueError('目前頁面已有選位或狀態改變，已停止重整。')
    if stop.is_set():
        return False
    page.reload(wait_until='domcontentloaded', timeout=15000)
    page.wait_for_function("() => !!document.querySelector('.seat-list') || document.querySelectorAll('select').length === 4", timeout=15000)
    dismiss_known_notice(page)
    return True


def enter_target(page, config, stop, publish=None, deadline=None, refresh=False):
    """Retry only pre-selection navigation with positively verified page state."""
    from playwright.sync_api import Error as BrowserOperationError
    attempt = 0
    while True:
        if stop.is_set() or (deadline is not None and time.monotonic() >= deadline):
            return False
        try:
            return refresh_target_once(page, config, stop) if refresh else enter_target_once(page, config, stop)
        except BrowserOperationError as exc:
            # Read-only verification must succeed before another navigation.
            snapshot = read_snapshot(page, stop, publish)
            if not safe_to_retry(snapshot, config):
                raise ValueError('場次載入失敗，目前頁面無法安全重試；請核對登入、提示或選位。') from None
            refresh = urlparse(snapshot['url']).path.lower() == '/order_field.aspx'
            delay = min(30, max(config['interval'], 3) * (attempt + 1))
            if deadline is not None:
                delay = max(0, min(delay, deadline - time.monotonic()))
            if publish:
                publish({'status': 'retrying', 'message':
                         f'場次載入暫時失敗（{type(exc).__name__}），{delay:g} 秒後重試；尚未選位。'})
            stop.wait(delay)
            attempt += 1
    return False


def run(config, stop, publish):
    from playwright.sync_api import sync_playwright
    from .browser import CDP_URL, verify_browser
    config = validate_config(config)
    verify_browser()
    deadline = time.monotonic() + config['timeout'] if config['timeout'] else math.inf
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL)
        page = get_page(browser)
        mutated = False
        try:
            while not stop.is_set() and time.monotonic() < deadline:
                snap = read_snapshot(page, stop, publish)
                if snap['selected']:
                    raise ValueError('頁面已有選位，保留現場供人工完成；不重整或重複訂票。')
                path = urlparse(page.url).path.lower()
                if path == '/order_field.aspx':
                    if not target_matches(snap, config):
                        raise ValueError('目前座位頁與指定片名、日期、時間不一致。')
                elif path != '/index.aspx' or not official_url(page.url):
                    raise ValueError('目前不是首頁或相符座位頁，請先人工確認訂單／登入狀態。')
                if path == '/index.aspx':
                    publish({'status':'searching', 'message':'正在尋找指定 IMAX 電影及場次。'})
                    if not enter_target(page, config, stop, publish, deadline):
                        publish({'status':'waiting', 'message':'指定場次尚未出現，等待下次查詢。'})
                        stop.wait(config['interval'])
                        continue
                    snap = read_snapshot(page, stop, publish)
                if stop.is_set() or time.monotonic() >= deadline:
                    break
                if not target_matches(snap, config):
                    raise ValueError('進入的座位頁與目標不一致，已停止。')
                dismiss_known_notice(page)
                group = choose_seats(snap['seats'], config['count'], config['preferred_row'])
                if group:
                    ids = [s['id'] for s in group]
                    publish({'status':'selecting', 'message':'找到一般座位：' + '、'.join(ids)})
                    for seat in group:
                        if stop.is_set() or time.monotonic() >= deadline:
                            break
                        fresh = read_snapshot(page, stop, publish)
                        if not target_matches(fresh, config):
                            raise ValueError('選位過程場次變更，已停止。')
                        current = next((s for s in fresh['seats'] if s['id'] == seat['id']), None)
                        if not current or not current['available'] or current['checked']:
                            raise ValueError('座位狀態改變，請人工核對；不重複送出。')
                        mutated = True
                        page.locator(f'.seat-list label[for="{seat["id"]}"]').click()
                        if not page.locator(f'input[id="{seat["id"]}"]').is_checked():
                            raise ValueError('選位未確認成功，已保留頁面。')
                    fresh = read_snapshot(page, stop, publish)
                    if stop.is_set() or time.monotonic() >= deadline:
                        publish({'status':'stopped' if stop.is_set() else 'timeout','message':'已停止或達等待上限；如有選位請人工核對。'})
                        return
                    if sorted(fresh['selected']) != sorted(ids) or not target_matches(fresh, config):
                        raise ValueError('讀回的選位與目標不一致，請人工處理。')
                    if config['auto_next']:
                        # Exactly one transition; never retries a possibly submitted request.
                        page.locator('a[href="#next"]').click()
                        publish({'status':'handoff','message':'已選位並按一次下一步，請在官網確認結果、登入／選票及付款；尚未購票成功。','seats':ids})
                    else:
                        publish({'status':'handoff','message':'已勾選座位，請立即在官網按下一步完成購票；尚未確認保留或付款。','seats':ids})
                    return
                publish({'status':'waiting','message':'沒有符合張數的同排一般座位，等待釋票。',
                         'available':sum(s['available'] for s in snap['seats'])})
                if stop.wait(config['interval']):
                    break
                # Only leave an exact target seat page with no selected seats.
                fresh = read_snapshot(page, stop, publish)
                if fresh['selected'] or not target_matches(fresh, config):
                    raise ValueError('頁面已有人為操作或逾時，停止重試並保留現場。')
                if not enter_target(page, config, stop, publish, deadline, refresh=True):
                    continue
            publish({'status':'stopped' if stop.is_set() else 'timeout',
                     'message':'已停止。' if stop.is_set() else '等待已達設定上限，未完成購票。'})
        except FlowStopped:
            publish({'status':'stopped', 'message':'已停止；如有選位請在原瀏覽器核對。'})
        except Exception as exc:
            message = str(exc)[:350] if isinstance(exc, ValueError) else f'瀏覽器操作未完成（{type(exc).__name__}），請檢查官網頁面、連線及登入狀態。'
            publish({'status':'needs_attention' if mutated else 'error',
                     'message':message + (' 已可能選位，請人工核對，勿重複下單。' if mutated else '')})
