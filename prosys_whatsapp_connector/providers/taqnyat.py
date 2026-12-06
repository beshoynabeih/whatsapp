from odoo import _

from .base import BaseProvider, ProviderError, parse_meta_format

TAQNYAT_DEFAULT_URL = 'https://api.taqnyat.sa/wa/v2/'

# Legacy Taqnyat delivery states -> Meta-style states
LEGACY_STATES = {
    'queued': 'accepted',
    'dispatched': 'accepted',
    'sent': 'sent',
    'delivered': 'delivered',
    'read': 'read',
    'deleted': 'failed',
    'failed': 'failed',
    'no_opt_in': 'failed',
    'no_capability': 'failed',
}


class TaqnyatProvider(BaseProvider):
    """Taqnyat WhatsApp Business API (Saudi Meta Business Solution Provider)."""

    code = 'taqnyat'
    label = 'Taqnyat'

    def _base_url(self):
        url = (self.account.taqnyat_base_url or TAQNYAT_DEFAULT_URL).strip()
        # Taqnyat requires the trailing slash on every URL
        return url if url.endswith('/') else url + '/'

    def _headers(self):
        return {
            'Authorization': 'Bearer %s' % (self.account.taqnyat_token or ''),
            'Content-Type': 'application/json',
        }

    def _check_config(self):
        if not self.account.taqnyat_token:
            raise ProviderError(_('Missing Taqnyat Bearer token.'))

    def _error_message(self, response, data):
        if response.status_code == 401:
            return _('401 - Taqnyat rejected the Bearer token. Check that it is valid and enabled for WhatsApp.')
        if isinstance(data, dict):
            # Taqnyat answers e.g. {"message": "402", "reason": "not allow to send to the number"}
            reason = data.get('reason') or data.get('detail') or data.get('errors') or data.get('error')
            code = data.get('message') or response.status_code
            if reason:
                return '%s - %s' % (code, reason)
            if data.get('message'):
                return '%s - %s' % (response.status_code, data['message'])
        return super()._error_message(response, data)

    def test_connection(self):
        self._check_config()
        count = len(self._template_list(self._request('GET', 'templates/')))
        return {'message': _('Taqnyat accepted the token (%s templates found).', count)}

    def send_message(self, to, message):
        self._check_config()
        payload = {'to': self.format_number(to)}
        payload.update(message)
        data = self._request('POST', 'messages/', payload=payload)
        message_id = self._extract_message_id(data)
        if not message_id:
            raise ProviderError(_('Taqnyat did not return a message id: %s', data))
        return message_id

    def media_object(self, attachment):
        """Taqnyat takes media by public link: use a tokenised Odoo URL."""
        attachment = attachment.sudo()
        if not attachment.access_token:
            attachment.generate_access_token()
        base = self.account.get_base_url()
        return {'link': '%s/web/content/%s?access_token=%s&download=true' % (
            base, attachment.id, attachment.access_token)}

    def download_media(self, media):
        self._check_config()
        if media.get('link'):
            return self._download(media['link'])
        return self._download(self._base_url() + 'templates/media/', params={'media_id': media.get('id')})

    @staticmethod
    def _template_list(data):
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ('waba_templates', 'templates', 'data', 'results'):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    def list_templates(self):
        self._check_config()
        return self._template_list(self._request('GET', 'templates/'))

    def create_template(self, payload):
        self._check_config()
        payload = dict(payload, allow_category_change=True)
        return self._request('POST', 'templates/', payload=payload)

    def delete_template(self, name, template_id=None):
        self._check_config()
        payload = {'name': name}
        if template_id:
            payload['id'] = template_id
        return self._request('DELETE', 'templates/', payload=payload)

    @staticmethod
    def _extract_message_id(data):
        if not isinstance(data, dict):
            return False
        for key in ('statuses', 'messages'):
            value = data.get(key)
            if isinstance(value, list):
                value = value[0] if value else {}
            if isinstance(value, dict):
                message_id = value.get('message_id') or value.get('id')
                if message_id:
                    return message_id
        return data.get('message_id') or False

    def parse_callback(self, payload):
        if payload.get('entry'):
            return parse_meta_format(payload)
        return self._parse_legacy(payload)

    @staticmethod
    def _parse_legacy(payload):
        """Older Taqnyat callback: {type, statuses[], contacts[], notifications[]}."""
        items = []
        names = {}
        for contact in payload.get('contacts') or []:
            names[contact.get('wa_id') or contact.get('from')] = (
                (contact.get('profile') or {}).get('name') or contact.get('name'))
        for notif in payload.get('notifications') or []:
            message = notif.get('message') or {}
            msg_type = message.get('type') or 'text'
            text = message.get('body') or message.get('caption') or ''
            if not text and isinstance(message.get('text'), dict):
                text = message['text'].get('body') or ''
            elif not text and isinstance(message.get('text'), str):
                text = message['text']
            media = message.get(msg_type) if isinstance(message.get(msg_type), dict) else None
            if not media and msg_type in ('image', 'video', 'audio', 'document', 'sticker', 'voice'):
                media = message
            items.append({
                'media': {
                    'id': media.get('id'),
                    'mime_type': media.get('mime_type'),
                    'filename': media.get('filename'),
                    'link': media.get('url') or media.get('link'),
                } if media else None,
                'kind': 'message',
                'from': notif.get('from'),
                'name': names.get(notif.get('from')),
                'id': notif.get('message_id'),
                'timestamp': notif.get('timestamp'),
                'type': msg_type,
                'text': text,
                'context_id': (notif.get('replying_to') or {}).get('message_id'),
            })
        for status in payload.get('statuses') or []:
            state = LEGACY_STATES.get(status.get('state'), status.get('state'))
            items.append({
                'kind': 'status',
                'id': status.get('message_id'),
                'status': state,
                'recipient': status.get('recipient'),
                'timestamp': status.get('timestamp'),
                'error': status.get('details') if state == 'failed' else '',
            })
        return items
