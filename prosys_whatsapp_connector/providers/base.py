import logging

import requests

from odoo import _

_logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Error returned by a WhatsApp provider.

    ``retryable`` tells the queue whether the message may be sent again
    later (network errors, rate limits, 5xx answers).
    """

    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


MEDIA_TYPES = ('image', 'video', 'audio', 'document', 'sticker')


def _first(value):
    if isinstance(value, list):
        return value[0] if value else {}
    return value or {}


def extract_message_text(message):
    """Return a readable text for an inbound message in Meta format."""
    msg_type = message.get('type')
    if msg_type == 'text':
        return (message.get('text') or {}).get('body') or ''
    if msg_type == 'button':
        return (message.get('button') or {}).get('text') or ''
    if msg_type == 'interactive':
        interactive = message.get('interactive') or {}
        reply = interactive.get('button_reply') or interactive.get('list_reply') or {}
        return reply.get('title') or ''
    if msg_type in ('image', 'video', 'document', 'audio', 'sticker'):
        media = message.get(msg_type) or {}
        return media.get('caption') or media.get('filename') or ''
    if msg_type == 'location':
        loc = message.get('location') or {}
        label = ' - '.join(filter(None, [loc.get('name'), loc.get('address')]))
        coords = '%s, %s' % (loc.get('latitude'), loc.get('longitude'))
        return '%s (%s)' % (label, coords) if label else coords
    if msg_type == 'reaction':
        return (message.get('reaction') or {}).get('emoji') or ''
    if msg_type == 'contacts':
        names = [
            (c.get('name') or {}).get('formatted_name') or ''
            for c in message.get('contacts') or []
        ]
        return ', '.join(filter(None, names))
    return ''


def parse_meta_format(payload):
    """Parse a webhook payload in Meta's format.

    Used by Meta itself and by Taqnyat, whose callbacks follow the same
    ``object / entry / changes / value`` structure.
    Returns a list of normalised dicts with ``kind`` = message | status.
    """
    items = []
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            value = change.get('value') or {}
            if change.get('field') == 'message_template_status_update':
                items.append({
                    'kind': 'template_status',
                    'name': value.get('message_template_name'),
                    'lang': value.get('message_template_language'),
                    'id': str(value.get('message_template_id') or ''),
                    'status': value.get('event'),
                    'reason': value.get('reason'),
                })
                continue
            phone_number_id = (value.get('metadata') or {}).get('phone_number_id')
            names = {
                c.get('wa_id'): (c.get('profile') or {}).get('name')
                for c in value.get('contacts') or []
            }
            for message in value.get('messages') or []:
                msg_type = message.get('type') or 'text'
                media = message.get(msg_type) if msg_type in MEDIA_TYPES else None
                items.append({
                    'media': {
                        'id': media.get('id'),
                        'mime_type': media.get('mime_type'),
                        'filename': media.get('filename'),
                        'link': media.get('link') or media.get('url'),
                    } if isinstance(media, dict) else None,
                    'kind': 'message',
                    'phone_number_id': phone_number_id,
                    'from': message.get('from'),
                    'name': names.get(message.get('from')),
                    'id': message.get('id'),
                    'timestamp': message.get('timestamp'),
                    'type': message.get('type') or 'text',
                    'text': extract_message_text(message),
                    'context_id': (message.get('context') or {}).get('id'),
                })
            for status in value.get('statuses') or []:
                error = _first(status.get('errors'))
                error_text = ' - '.join(filter(None, [
                    str(error.get('code') or ''),
                    error.get('title') or '',
                    (error.get('error_data') or {}).get('details') or error.get('message') or '',
                ]))
                items.append({
                    'kind': 'status',
                    'phone_number_id': phone_number_id,
                    'id': status.get('id'),
                    'status': status.get('status'),
                    'recipient': status.get('recipient_id'),
                    'timestamp': status.get('timestamp'),
                    'error': error_text,
                })
    return items


class BaseProvider:
    """Common behaviour for WhatsApp providers."""

    code = None
    label = 'WhatsApp'
    timeout = 20

    def __init__(self, account):
        self.account = account

    @property
    def env(self):
        # lets odoo's _() translate provider messages in the user's language
        return self.account.env

    # ------------------------------------------------------------------
    # To implement
    # ------------------------------------------------------------------
    def _base_url(self):
        raise NotImplementedError

    def _headers(self):
        raise NotImplementedError

    def test_connection(self):
        """Return a dict with optional keys: display_phone_number, message."""
        raise NotImplementedError

    def send_message(self, to, message):
        """Send ``message`` (Meta message object without ``to``). Return the provider message id."""
        raise NotImplementedError

    def send_text(self, to, body):
        """Send a free-form text message. Return the provider message id."""
        return self.send_message(to, {'type': 'text', 'text': {'preview_url': False, 'body': body}})

    def media_object(self, attachment):
        """Return the media reference for ``attachment``: {'id': ...} or {'link': ...}."""
        raise NotImplementedError

    def download_media(self, media):
        """Download an inbound media. Return (raw bytes, mimetype)."""
        raise NotImplementedError

    def _download(self, url, params=None):
        headers = self._headers()
        headers.pop('Content-Type', None)
        try:
            response = requests.get(url, params=params, headers=headers, timeout=60)
        except requests.exceptions.RequestException as exc:
            raise ProviderError(_('Could not download the media: %s', exc), retryable=True) from exc
        if response.status_code >= 400:
            raise ProviderError(self._error_message(response, {}))
        mimetype = (response.headers.get('Content-Type') or '').split(';')[0].strip()
        return response.content, mimetype

    def list_templates(self):
        """Return the templates of the account as a list of dicts in Meta format."""
        raise NotImplementedError

    def create_template(self, payload):
        """Submit a template for approval. Return a dict with id / status / category."""
        raise NotImplementedError

    def delete_template(self, name, template_id=None):
        raise NotImplementedError

    def parse_callback(self, payload):
        return parse_meta_format(payload)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def format_number(self, number):
        """WhatsApp numbers: international format, digits only."""
        return ''.join(ch for ch in (number or '') if ch.isdigit())

    def _error_message(self, response, data):
        return '%s %s' % (response.status_code, (response.text or '')[:500])

    def _request(self, method, path, payload=None, params=None, files=None, data=None, url=None):
        url = url or (self._base_url() + path)
        headers = self._headers()
        if files:
            headers.pop('Content-Type', None)  # let requests build the multipart body
        try:
            response = requests.request(
                method, url, json=payload, params=params, files=files, data=data,
                headers=headers, timeout=self.timeout if not files else 120,
            )
        except requests.exceptions.RequestException as exc:
            _logger.warning('%s request to %s failed: %s', self.label, url, exc)
            raise ProviderError(
                _('Could not reach %(provider)s: %(error)s', provider=self.label, error=exc),
                retryable=True,
            ) from exc
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            raise ProviderError(
                self._error_message(response, data),
                retryable=response.status_code == 429 or response.status_code >= 500,
            )
        return data
