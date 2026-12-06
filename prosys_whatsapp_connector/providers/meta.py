import hashlib
import hmac

from odoo import _

from .base import BaseProvider, ProviderError


class MetaProvider(BaseProvider):
    """Official Meta WhatsApp Business Cloud API."""

    code = 'meta'
    label = 'Meta WhatsApp Cloud API'

    def _base_url(self):
        version = (self.account.meta_api_version or 'v24.0').strip().strip('/')
        return 'https://graph.facebook.com/%s/' % version

    def _headers(self):
        return {
            'Authorization': 'Bearer %s' % (self.account.meta_access_token or ''),
            'Content-Type': 'application/json',
        }

    def _check_config(self):
        missing = [
            label for field, label in [
                ('meta_phone_number_id', _('Phone Number ID')),
                ('meta_access_token', _('Access Token')),
            ] if not self.account[field]
        ]
        if missing:
            raise ProviderError(_('Missing Meta settings: %s', ', '.join(missing)))

    def _error_message(self, response, data):
        error = (data or {}).get('error') or {}
        if error:
            details = (error.get('error_data') or {}).get('details')
            return ' - '.join(filter(None, [
                str(error.get('code') or response.status_code),
                error.get('message'),
                details,
            ]))
        return super()._error_message(response, data)

    def test_connection(self):
        self._check_config()
        data = self._request(
            'GET', self.account.meta_phone_number_id,
            params={'fields': 'display_phone_number,verified_name,quality_rating'},
        )
        message = _('Connected to %(name)s (quality: %(quality)s).',
                    name=data.get('verified_name') or '-',
                    quality=data.get('quality_rating') or '-')
        if not self.account.meta_app_secret:
            message += ' ' + _('Warning: set the App Secret, otherwise incoming webhooks are rejected.')
        return {
            'display_phone_number': data.get('display_phone_number'),
            'message': message,
        }

    def send_message(self, to, message):
        self._check_config()
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': self.format_number(to),
        }
        payload.update(message)
        data = self._request('POST', '%s/messages' % self.account.meta_phone_number_id, payload=payload)
        messages = data.get('messages') or []
        if not messages or not messages[0].get('id'):
            raise ProviderError(_('Meta did not return a message id: %s', data))
        return messages[0]['id']

    def media_object(self, attachment):
        self._check_config()
        data = self._request(
            'POST', '%s/media' % self.account.meta_phone_number_id,
            files={'file': (attachment.name, attachment.raw, attachment.mimetype)},
            data={'messaging_product': 'whatsapp', 'type': attachment.mimetype},
        )
        if not data.get('id'):
            raise ProviderError(_('Meta did not return a media id: %s', data))
        return {'id': data['id']}

    def download_media(self, media):
        self._check_config()
        if media.get('link'):
            return self._download(media['link'])
        info = self._request('GET', media['id'])
        if not info.get('url'):
            raise ProviderError(_('Meta did not return a download URL for media %s.', media.get('id')))
        raw, mimetype = self._download(info['url'])
        return raw, info.get('mime_type') or mimetype

    def _check_waba(self):
        self._check_config()
        if not self.account.meta_waba_id:
            raise ProviderError(_('Set the WhatsApp Business Account ID to manage templates.'))

    def list_templates(self):
        self._check_waba()
        templates = []
        url = None
        params = {
            'limit': 100,
            'fields': 'id,name,language,status,category,components,rejected_reason',
        }
        path = '%s/message_templates' % self.account.meta_waba_id
        for _page in range(50):
            data = self._request('GET', path, params=None if url else params, url=url)
            templates += data.get('data') or []
            url = (data.get('paging') or {}).get('next')
            if not url:
                break
        return templates

    def create_template(self, payload):
        self._check_waba()
        return self._request('POST', '%s/message_templates' % self.account.meta_waba_id, payload=payload)

    def delete_template(self, name, template_id=None):
        self._check_waba()
        params = {'name': name}
        if template_id:
            params['hsm_id'] = template_id
        return self._request('DELETE', '%s/message_templates' % self.account.meta_waba_id, params=params)

    @staticmethod
    def check_signature(app_secret, raw_body, signature_header):
        """Validate the X-Hub-Signature-256 header sent by Meta."""
        if not app_secret or not signature_header or not signature_header.startswith('sha256='):
            return False
        expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature_header[len('sha256='):])
