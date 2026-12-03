"""Discord delivery using the existing ShowTimes destination, without exposing secrets."""
from pathlib import Path
import re

import httpx

ENV_PATH = Path(__file__).resolve().parents[1] / 'showtimes_bot' / '.env'
TERMINAL = {'awaiting_payment', 'handoff', 'needs_attention', 'login_required', 'error', 'timeout'}


class DiscordNotifier:
    def __init__(self, env_path=ENV_PATH):
        self.env_path = Path(env_path)

    def settings(self):
        values = {}
        if self.env_path.is_file():
            for line in self.env_path.read_text(encoding='utf-8-sig').splitlines():
                key, sep, value = line.partition('=')
                if sep:
                    values[key.strip()] = value.strip().strip('"').strip("'")
        webhook = values.get('DISCORD_WEBHOOK_URL', '')
        valid = bool(re.fullmatch(r'https://(?:discord(?:app)?\.com|canary\.discord\.com|ptb\.discord\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+', webhook))
        mention = values.get('DISCORD_MENTION_USER_ID', '')
        return {'webhook': webhook if valid else '',
                'enabled': values.get('DISCORD_ENABLED', 'true').lower() not in {'false', '0', 'no', 'off'},
                'mention': mention if mention.isdigit() else ''}

    def public_status(self):
        try:
            settings = self.settings()
            return {'configured': bool(settings['webhook']), 'enabled': settings['enabled'],
                    'mention_enabled': bool(settings['mention']), 'source': '秀泰共用設定'}
        except Exception:
            return {'configured': False, 'enabled': False, 'mention_enabled': False, 'source': '設定讀取失敗'}

    def deliver(self, config, result, test=False):
        try:
            settings = self.settings()
            if not settings['enabled']:
                return 'disabled'
            if not settings['webhook']:
                return 'not_configured'
            status = result.get('status')
            labels = {'awaiting_payment': '已到訂單資訊，請立即接手付款（尚未付款）',
                      'login_required': '需要重新登入，請回專用 Chrome 接手',
                      'handoff': '已選位，請立即接手（尚未付款）',
                      'needs_attention': '選位流程異常，請核對現場',
                      'error': '任務異常停止', 'timeout': '等待已逾時，未完成購票'}
            label = 'Discord 測試通知（沒有執行購票）' if test else labels.get(status, '需要人工確認')
            seats = '、'.join(map(str, result.get('seats', []))) or '未確認，請查看原瀏覽器'
            target = config.get('target', {})
            details = (f"{target.get('cinema', '')}｜{target.get('date', '')} {target.get('time', '')}\n"
                       f"影廳：{target.get('screen', '')}｜規格：{target.get('format', '')}\n"
                       f"張數：{config.get('count', '')}｜票種：{config.get('ticket_name', '全票')}\n"
                       f"座位：{seats}\n"
                       '請回到新光專用 Chrome 接手。\n'
                       '尚未付款；購票結果與付款期限以官網為準。')
            payload = {'username': 'Ticket Bot', 'allowed_mentions': {'parse': []},
                       'embeds': [{'title': str(target.get('movie') or '新光影城通知')[:256],
                                   'description': f'狀態：**{label}**\n\n{details}',
                                   'color': 0x03B2F8,
                                   'fields': [{'name': '平台', 'value': '新光影城', 'inline': True}]}]}
            if settings['mention']:
                payload['content'] = f"<@{settings['mention']}>"
                payload['allowed_mentions']['users'] = [settings['mention']]
            # Never log webhook URLs, response bodies or transport exceptions.
            with httpx.Client(timeout=10, follow_redirects=False) as client:
                response = client.post(settings['webhook'], json=payload)
            return 'sent' if response.status_code in (200, 204) else 'failed'
        except Exception:
            return 'failed'
