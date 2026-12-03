"""Discord delivery using the existing ShowTimes destination, without exposing secrets."""
from pathlib import Path
import re

import httpx

ENV_PATH = Path(__file__).resolve().parents[1] / 'showtimes_bot' / '.env'
TERMINAL = {'handoff', 'needs_attention', 'error', 'timeout'}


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
            labels = {'handoff': '已選位，請立即接手（尚未付款）',
                      'needs_attention': '選位流程異常，請核對現場',
                      'error': '任務異常停止', 'timeout': '等待已逾時，未完成購票'}
            label = 'Discord 測試通知（沒有執行購票）' if test else labels.get(status, '需要人工確認')
            seats = '、'.join(map(str, result.get('seats', []))) or '未確認，請查看原瀏覽器'
            details = (f"嘉義影食匯｜{config.get('date', '')} {config.get('time', '')}\n"
                       f"張數：{config.get('count', '')}｜座位：{seats}\n"
                       + ('選位後已按一次下一步。\n' if status == 'handoff' and config.get('auto_next') else '')
                       + '請回到 in89 專用 Chrome 完成登入、票種與付款。\n尚未付款；選位不代表訂單成立，期限以官網倒數為準。')
            payload = {'username': 'Ticket Bot', 'allowed_mentions': {'parse': []},
                       'embeds': [{'title': str(config.get('movie', 'in89 IMAX'))[:256],
                                   'description': f'狀態：**{label}**\n\n{details}',
                                   'color': 0x03B2F8,
                                   'fields': [{'name': '平台', 'value': 'in89', 'inline': True}]}]}
            if settings['mention']:
                payload['content'] = f"<@{settings['mention']}>"
                payload['allowed_mentions']['users'] = [settings['mention']]
            # Never log webhook URLs, response bodies or transport exceptions.
            with httpx.Client(timeout=10, follow_redirects=False) as client:
                response = client.post(settings['webhook'], json=payload)
            return 'sent' if response.status_code in (200, 204) else 'failed'
        except Exception:
            return 'failed'
