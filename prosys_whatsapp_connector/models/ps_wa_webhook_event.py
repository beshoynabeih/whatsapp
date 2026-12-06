import json
import logging
from datetime import timedelta

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


class PsWaWebhookEvent(models.Model):
    """Raw callback received from a provider.

    Callbacks are stored first and processed afterwards, so nothing is
    lost if processing fails and the provider never needs to retry.
    """

    _name = 'ps.wa.webhook.event'
    _description = 'WhatsApp Webhook Event'
    _order = 'id desc'

    account_id = fields.Many2one('ps.wa.account', required=True, ondelete='cascade', index=True)
    provider = fields.Selection(related='account_id.provider', store=True)
    payload = fields.Text(required=True)
    state = fields.Selection(
        [('new', 'New'), ('done', 'Processed'), ('error', 'Error')],
        default='new', required=True, index=True)
    error = fields.Text()
    processed_date = fields.Datetime()

    def _process(self):
        Message = self.env['ps.wa.message']
        for event in self:
            account = event.account_id
            items = account._get_provider().parse_callback(json.loads(event.payload))
            for item in items:
                if item['kind'] == 'message':
                    account._ps_wa_handle_inbound(item)
                elif item['kind'] == 'status':
                    Message._ps_wa_handle_status(account, item)
                elif item['kind'] == 'template_status':
                    self.env['ps.wa.template']._ps_wa_handle_status(account, item)
            event.write({'state': 'done', 'error': False, 'processed_date': fields.Datetime.now()})

    def _process_safe(self):
        for event in self:
            try:
                with self.env.cr.savepoint():
                    event._process()
            except Exception as exc:
                _logger.exception('WhatsApp webhook event %s failed', event.id)
                event.write({'state': 'error', 'error': str(exc)})

    def action_reprocess(self):
        self.write({'state': 'new', 'error': False})
        self._process_safe()

    @api.autovacuum
    def _gc_processed_events(self):
        limit = fields.Datetime.now() - timedelta(days=30)
        self.search([('state', '=', 'done'), ('create_date', '<', limit)]).unlink()

    def _compute_display_name(self):
        for event in self:
            event.display_name = _('Event #%s', event.id)
