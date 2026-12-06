import json
import logging

from werkzeug.exceptions import Forbidden, NotFound

from odoo import SUPERUSER_ID, http
from odoo.http import request
from odoo.tools import consteq

from ..providers.meta import MetaProvider

_logger = logging.getLogger(__name__)


class PsWaWebhookController(http.Controller):

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _env(self):
        return request.env(user=SUPERUSER_ID)

    def _store_and_process(self, account, payload):
        event = self._env()['ps.wa.webhook.event'].create({
            'account_id': account.id,
            'payload': json.dumps(payload),
        })
        # Process right away so the message appears instantly in Discuss;
        # if anything fails the event stays stored and the cron retries it.
        event._process_safe()
        return request.make_response('OK', headers=[('Content-Type', 'text/plain')])

    @staticmethod
    def _read_json():
        raw = request.httprequest.get_data()
        try:
            return raw, json.loads(raw or b'{}')
        except ValueError:
            return raw, None

    # ------------------------------------------------------------------
    # Meta Cloud API
    # ------------------------------------------------------------------
    @http.route('/ps_wa/webhook/meta', type='http', auth='public', methods=['GET'], csrf=False)
    def meta_verify(self, **kwargs):
        """Webhook verification handshake requested by Meta."""
        token = kwargs.get('hub.verify_token') or ''
        if kwargs.get('hub.mode') != 'subscribe' or not token:
            raise Forbidden()
        accounts = self._env()['ps.wa.account'].search([('provider', '=', 'meta')])
        if not any(a.webhook_verify_token and consteq(a.webhook_verify_token, token) for a in accounts):
            _logger.warning('WhatsApp: Meta webhook verification with an unknown token')
            raise Forbidden()
        return request.make_response(kwargs.get('hub.challenge') or '', headers=[('Content-Type', 'text/plain')])

    @http.route('/ps_wa/webhook/meta', type='http', auth='public', methods=['POST'], csrf=False)
    def meta_webhook(self, **kwargs):
        raw, payload = self._read_json()
        if not isinstance(payload, dict):
            raise Forbidden()
        phone_number_id = next((
            (change.get('value') or {}).get('metadata', {}).get('phone_number_id')
            for entry in payload.get('entry') or []
            for change in entry.get('changes') or []
            if (change.get('value') or {}).get('metadata')
        ), None)
        Account = self._env()['ps.wa.account']
        account = Account
        if phone_number_id:
            account = Account.search([
                ('provider', '=', 'meta'), ('meta_phone_number_id', '=', phone_number_id),
            ], limit=1)
        else:
            # template status updates carry the WhatsApp Business Account id instead
            waba_id = next((entry.get('id') for entry in payload.get('entry') or [] if entry.get('id')), None)
            if waba_id:
                account = Account.search([('provider', '=', 'meta'), ('meta_waba_id', '=', str(waba_id))], limit=1)
        if not account:
            _logger.warning('WhatsApp: no account for Meta webhook (phone number id %s)', phone_number_id)
            raise NotFound()
        signature = request.httprequest.headers.get('X-Hub-Signature-256')
        if not MetaProvider.check_signature(account.meta_app_secret, raw, signature):
            _logger.warning('WhatsApp: invalid Meta signature for account %s', account.id)
            raise Forbidden()
        return self._store_and_process(account, payload)

    # ------------------------------------------------------------------
    # Taqnyat
    # ------------------------------------------------------------------
    @http.route('/ps_wa/webhook/taqnyat/<int:account_id>/<string:secret>',
                type='http', auth='public', methods=['POST'], csrf=False)
    def taqnyat_webhook(self, account_id, secret, **kwargs):
        # Taqnyat does not sign callbacks: the secret in the URL authenticates them.
        account = self._env()['ps.wa.account'].browse(account_id).exists()
        if (not account or account.provider != 'taqnyat' or not account.active
                or not account.callback_secret or not consteq(account.callback_secret, secret)):
            raise Forbidden()
        _raw, payload = self._read_json()
        if not isinstance(payload, dict):
            return request.make_response('IGNORED')
        return self._store_and_process(account, payload)
