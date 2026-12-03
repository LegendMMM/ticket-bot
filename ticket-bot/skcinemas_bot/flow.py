"""New Shin Kong seat-map adapter, based on the official 2026-09-27 DOM.

No order submission, payment, credentials, or CAPTCHA handling. A selected seat
is a local UI selection; only the cinema can confirm a reservation.
"""
from __future__ import annotations

from datetime import date
import json
import re
import time
from urllib.parse import urlparse

TARGET_FIELDS = ('movie', 'cinema', 'date', 'time', 'screen', 'format')


def official_url(url):
    try:
        p = urlparse(url)
        return (p.scheme == 'https' and p.hostname == 'www.skcinemas.com'
                and p.port in (None, 443) and not p.username and not p.password)
    except (ValueError, TypeError):
        return False


def validate_config(raw):
    if not isinstance(raw, dict):
        raise ValueError('設定格式不正確。')
    allowed = {'target', 'count', 'interval', 'timeout', 'mode', 'preferred_row', 'auto_next', 'ticket_name'}
    if set(raw) - allowed:
        raise ValueError('不支援此設定欄位。')
    target = raw.get('target')
    if not isinstance(target, dict):
        raise ValueError('請先讀取官網目標座位圖。')
    clean = {}
    for key in TARGET_FIELDS:
        value = target.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 250:
            raise ValueError('場次資訊不完整，請重新讀取官網座位圖。')
        clean[key] = value.strip()
    try:
        clean['date'] = date.fromisoformat(clean['date']).isoformat()
    except ValueError:
        raise ValueError('場次日期格式錯誤。') from None
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', clean['time']):
        raise ValueError('場次時間格式錯誤。')
    clean['source_url'] = ''  # Display metadata is never used as a navigation instruction.
    result = {'target': clean}
    for key, default, minimum, maximum in [('count', 1, 1, 4), ('interval', 5, 3, 300), ('timeout', 0, 0, 7200)]:
        value = raw.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f'{key} 必須介於 {minimum} 至 {maximum}。')
        result[key] = value
    result['mode'] = raw.get('mode', 'center')
    if result['mode'] not in ('center', 'right', 'manual'):
        raise ValueError('選位模式不正確。')
    row = raw.get('preferred_row', '')
    if not isinstance(row, str) or not re.fullmatch(r'[A-Za-z0-9-]{0,10}', row):
        raise ValueError('偏好排請填官網排號，例如 4 或 1-。')
    result['preferred_row'] = row
    result['auto_next'] = raw.get('auto_next', False)
    if type(result['auto_next']) is not bool:
        raise ValueError('自動下一步格式不正確。')
    name = raw.get('ticket_name', '全票')
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise ValueError('請填一般票種完整名稱，最多 80 字。')
    result['ticket_name'] = name.strip()
    return result


SNAPSHOT_JS = r'''() => {
 const visible=e=>!!e && e.getClientRects().length>0 && getComputedStyle(e).visibility!=='hidden';
 const norm=s=>(s||'').replace(/\s+/g,' ').trim();
 const summary=document.querySelector('#selected-count')?.closest('.col-lg-4');
 const lines=[...(summary?.querySelectorAll('p.lh-1')||[])].map(e=>norm(e.innerText));
 const field=p=>lines.find(t=>t.startsWith(p))?.slice(p.length).trim()||'';
 const date=(field('場次：').match(/\d{4}\/\d{2}\/\d{2}/)||[''])[0].replaceAll('/','-');
 const clock=document.querySelector('.fa-clock')?.parentElement;
 const start=(norm(clock?.innerText).match(/\b\d{2}:\d{2}\b/)||[''])[0];
 const target={movie:norm(summary?.querySelector('h5')?.innerText),cinema:field('影城：'),
   date,time:start,screen:field('影廳：'),format:field('規格：'),source_url:''};
 const seats=[...document.querySelectorAll('#seat_map_windows .seat-item')].map((e,index)=>{
   let data={};try{data=JSON.parse(e.getAttribute('data-position')||'{}')}catch{}
   const p=data.position||{}; const rect=e.getBoundingClientRect();
   const valid=Number.isInteger(p.areaNumber)&&Number.isInteger(p.rowIndex)&&Number.isInteger(p.columnIndex);
   return {index,key:valid?`${p.areaNumber}:${p.rowIndex}:${p.columnIndex}`:'',
     row:e.getAttribute('data-physical-name')||'',number:e.getAttribute('data-seat-id')||'',
     area:p.areaNumber,row_index:p.rowIndex,column:p.columnIndex,x:rect.x,y:rect.y,width:rect.width,
     raw_position:e.getAttribute('data-position'),
     checked:e.classList.contains('skc_bg'),
     available:valid&&visible(e)&&data.status===0&&data.seatStyle===0&&e.classList.contains('bg-white')
       &&!e.classList.contains('seat-empty')&&!e.classList.contains('skc_bg_red_wheelchair'),
     ordinary:valid&&data.seatStyle===0&&/^\d+$/.test(e.getAttribute('data-seat-id')||'')};
 }).filter(s=>s.key);
 const modals=[...document.querySelectorAll('.modal.show')].filter(visible).map(e=>({id:e.id,text:norm(e.innerText)}));
 return {url:location.href,ready_state:document.readyState,target,seats,
  selected:seats.filter(s=>s.checked).map(s=>s.key),
  selected_count:Number(document.querySelector('#selected-count')?.textContent?.trim()||0),
  selected_text:norm(document.querySelector('#selected-seats')?.innerText),modals,
  seat_map:visible(document.querySelector('#seat_map_windows')),
  next_visible:visible(document.querySelector('#sumbit')),
  available:seats.filter(s=>s.available&&s.ordinary).length};
}'''

# The last DOM guard and reload run in one JS task, so a user's selection cannot
# land between the check and refresh. Only this verified empty seat page reloads.
RELOAD_JS = r'''target => {
 const s=(''' + SNAPSHOT_JS + r''')();
 const keys=['movie','cinema','date','time','screen','format'];
 if(location.origin!=='https://www.skcinemas.com'||location.pathname.toLowerCase()!=='/booking/booking'
   ||s.ready_state!=='complete'||!s.seat_map||s.selected.length||s.selected_count||s.modals.length
   ||!keys.every(k=>s.target[k]===target[k])) return false;
 location.reload(); return true;
}'''


def target_matches(snapshot, target):
    return (official_url(snapshot.get('url', ''))
            and urlparse(snapshot['url']).path.lower() == '/booking/booking'
            and snapshot.get('seat_map') is True
            and all(snapshot.get('target', {}).get(k) == target.get(k) for k in TARGET_FIELDS))


def choose_seats(seats, count, mode='center', preferred_row=''):
    """Require consecutive Vista columns AND physical proximity.

    Shin Kong physical numbering reverses direction at the central aisle, so
    numeric seat IDs alone are not a measure of adjacency.
    """
    ordinary = [s for s in seats if s.get('ordinary')]
    if not ordinary:
        return []
    mid_x = (min(s['x'] for s in ordinary) + max(s['x'] for s in ordinary)) / 2
    rows = sorted({(s['y'], s['row']) for s in ordinary})
    target_y = next((y for y, row in rows if row == preferred_row), rows[min(3, len(rows)-1)][0])
    groups = []
    for start in ordinary:
        group = [s for s in ordinary if s['area'] == start['area'] and s['row_index'] == start['row_index']
                 and start['column'] <= s['column'] < start['column'] + count]
        if len(group) != count or len({s['column'] for s in group}) != count:
            continue
        if not all(s['available'] and not s['checked'] for s in group):
            continue
        physical = sorted(group, key=lambda s:s['x'])
        if any(b['x']-a['x'] > min(a['width'], b['width'])*2
               or abs(b['y']-a['y']) > 2 for a,b in zip(physical, physical[1:])):
            continue
        x = sum(s['x'] for s in group) / count
        score = (start['y'], -x) if mode == 'right' else (abs(start['y']-target_y) + abs(x-mid_x), abs(x-mid_x))
        groups.append((score, group))
    return min(groups, key=lambda item:item[0])[1] if groups else []


def get_page(browser):
    pages = [p for c in browser.contexts for p in c.pages if urlparse(p.url).hostname == 'www.skcinemas.com']
    if len(pages) != 1 or not official_url(pages[0].url):
        raise ValueError('專用 Chrome 必須只保留一個新光官方分頁。')
    pages[0].set_default_timeout(8000)
    return pages[0]


def inspect_page():
    from playwright.sync_api import sync_playwright
    from .browser import CDP_URL, verify_managed_browser
    verify_managed_browser()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL)
        snapshot = get_page(browser).evaluate(SNAPSHOT_JS)
        if not snapshot.get('seat_map'):
            raise ValueError('請先在官網選擇影城、電影及場次，進入座位圖後再讀取。')
        validate_config({'target': snapshot['target']})
        return snapshot


def _notice(snapshot):
    modals = snapshot.get('modals', [])
    if any(m.get('id') == 'login-modal' for m in modals):
        return 'login_required', '請在新光專用 Chrome 完成會員登入，再重新開始。'
    if modals:
        return 'needs_attention', '官網出現提示，已保留現場；請處理提示後重新開始。'
    return None


def cinema_notice(snapshot, target):
    modals = snapshot.get('modals', [])
    expected = f'提醒 你現在所訂購為 ⌈新光影城{target["cinema"]}⌋ 電影票 確定'
    return (len(modals) == 1 and modals[0].get('id') == 'cinemaNameModal'
            and ' '.join(modals[0].get('text', '').split()) == expected)


def recoverable_cinema_notice(snapshot, target):
    return (target_matches(snapshot, target) and snapshot.get('ready_state') == 'complete'
            and not snapshot.get('selected') and snapshot.get('selected_count') == 0
            and cinema_notice(snapshot, target))


def drive(page, config, stop, publish):
    """Only refresh a verified, unselected seat map. Never retry mutations."""
    started = time.monotonic()
    failures = 0
    notice_attempted = False
    def finish(status, message, **extra):
        result = {'status':status, 'message':message, **extra}
        publish(result)
        return result
    while not stop.is_set():
        if config['timeout'] and time.monotonic()-started >= config['timeout']:
            return finish('timeout', '等待時間已到，尚未取得座位。')
        try:
            snapshot = page.evaluate(SNAPSHOT_JS)
        except Exception:
            if page.is_closed():
                return finish('error', '專用分頁已關閉。')
            failures += 1
            if failures >= 6:
                return finish('needs_attention', '頁面連續無法讀取，已停止並保留現場。')
            publish({'status':'recovering','message':'頁面暫時無法讀取，等待恢復中。'})
            stop.wait(min(30, failures*3))
            continue
        failures = 0
        if snapshot.get('ready_state') != 'complete':
            stop.wait(0.5)
            continue
        if cinema_notice(snapshot, config['target']) and target_matches(snapshot, config['target']):
            if notice_attempted:
                return finish('needs_attention', '影城提醒仍未關閉，請人工確認。')
            if stop.is_set():
                break
            notice_attempted = True
            try:
                page.locator('#cinemaNameModal button[data-bs-dismiss="modal"]').click()
            except Exception:
                return finish('needs_attention', '影城提醒未能關閉，請人工確認。')
            stop.wait(0.3)
            continue
        notice_attempted = False
        notice = _notice(snapshot)
        if notice:
            return finish(*notice)
        if not target_matches(snapshot, config['target']):
            return finish('needs_attention', '頁面或場次已變更，已停止；請重新核對目標。')
        if snapshot['selected'] or snapshot['selected_count']:
            if config['mode'] == 'manual' and len(snapshot['selected']) == config['count'] == snapshot['selected_count']:
                return advance(page, snapshot, config, stop, finish)
            if config['mode'] != 'manual':
                return finish('needs_attention', '已有選位，已保留現場；不重整或覆蓋。')
        if config['mode'] == 'manual':
            publish({'status':'waiting_manual','message':'請在官網手動選滿指定張數。'})
            stop.wait(0.5)
            continue
        group = choose_seats(snapshot['seats'], config['count'], config['mode'], config['preferred_row'])
        if group:
            expected = set()
            for seat in group:
                if stop.is_set():
                    return finish('stopped', '已停止，請至官網確認保留中的選位。')
                current = page.evaluate(SNAPSHOT_JS)
                notice = _notice(current)
                if notice:
                    return finish(*notice)
                fresh = next((s for s in current['seats'] if s['key']==seat['key']), None)
                if (not target_matches(current, config['target']) or set(current['selected']) != expected
                        or current['selected_count'] != len(expected) or not fresh or not fresh['available']):
                    return finish('needs_attention', '選位前頁面或座位狀態改變，已保留現場。')
                if stop.is_set():
                    return finish('stopped', '已停止，沒有繼續點選座位。')
                try:
                    # Bind the exact position/status attribute, not its moving DOM index.
                    position = json.dumps(fresh['raw_position'], ensure_ascii=False)
                    page.locator(f'#seat_map_windows .seat-item.bg-white[data-position={position}]').click(delay=80)
                    expected.add(seat['key'])
                    deadline = time.monotonic()+3
                    while not stop.is_set():
                        current = page.evaluate(SNAPSHOT_JS)
                        notice = _notice(current)
                        if notice:
                            return finish(*notice)
                        if not target_matches(current, config['target']):
                            return finish('needs_attention', '選位後場次改變，已停止。')
                        if set(current['selected'])==expected and current['selected_count']==len(expected):
                            break
                        if time.monotonic() >= deadline:
                            return finish('needs_attention', '無法確認選位結果，已停止；不重複點擊或重整。')
                        stop.wait(0.15)
                except Exception:
                    return finish('needs_attention', '選位結果不確定，請人工檢查；不重送操作。')
            return advance(page, current, config, stop, finish)
        publish({'status':'waiting','message':f'目前無 {config["count"]} 張合適連座，持續等待釋票。','available':snapshot['available']})
        if stop.wait(config['interval']):
            break
        # Re-read immediately before reload: user selection during the wait must win.
        try:
            check = page.evaluate(SNAPSHOT_JS)
            if recoverable_cinema_notice(check, config['target']):
                # The site's advisory may arrive several seconds after load.
                # Return to the same strict dismiss handler; never reload through it.
                continue
            if (not target_matches(check, config['target']) or check['selected'] or check['selected_count']
                    or check.get('modals') or check.get('ready_state') != 'complete'):
                return finish('needs_attention', '等待期間頁面有變更，已停止重整並保留現場。')
            if stop.is_set():
                break
            if page.evaluate(RELOAD_JS, config['target']) is False:
                latest = page.evaluate(SNAPSHOT_JS)
                if recoverable_cinema_notice(latest, config['target']):
                    continue
                return finish('needs_attention', '重整前偵測到頁面變更，已保留現場。')
            stop.wait(0.5)
        except Exception:
            publish({'status':'recovering','message':'重新載入尚未完成，將先讀取頁面確認狀態。'})
    return finish('stopped', '已停止，官方頁面保留供你接手。')


def advance(page, snapshot, config, stop, finish):
    seats = [f'{s["row"]}排{s["number"]}號' for s in snapshot['seats'] if s['key'] in snapshot['selected']]
    if stop.is_set():
        return finish('stopped', '已停止，已選座位保留在官網。', seats=seats)
    if not config['auto_next']:
        return finish('handoff', '已選位，請到官網按「開始訂位」繼續。尚未成立訂單或付款。', seats=seats)
    try:
        current = page.evaluate(SNAPSHOT_JS)
        if (not target_matches(current, config['target']) or current.get('modals')
                or set(current['selected']) != set(snapshot['selected'])
                or current['selected_count'] != config['count'] or not current['next_visible']):
            return finish('needs_attention', '送出選位前狀態改變，請至官網接手。', seats=seats)
        if stop.is_set():
            return finish('stopped', '已停止，沒有送出選位。', seats=seats)
        page.locator('#sumbit').click(delay=80)
    except Exception:
        return finish('needs_attention', '開始訂位的結果不確定，請至官網確認；不自動重送。', seats=seats)
    from .checkout import continue_checkout
    expected = [f'{s["row"]}-{s["number"]}' for s in snapshot['seats'] if s['key'] in snapshot['selected']]
    return continue_checkout(page, config, expected, stop, finish)


def run(raw, stop, publish):
    from playwright.sync_api import sync_playwright
    from .browser import CDP_URL, verify_managed_browser
    config = validate_config(raw)
    if stop.is_set():
        publish({'status':'stopped','message':'已停止。'})
        return
    verify_managed_browser()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL)
        # Exiting Playwright disconnects transport; never browser.close() user Chrome.
        return drive(get_page(browser), config, stop, publish)
