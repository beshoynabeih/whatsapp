import json
import logging

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..providers import ProviderError

_logger = logging.getLogger(__name__)

MAX_RETRIES = 3
# Higher rank wins: a late "delivered" status never overrides "read".
STATE_RANK = {'outgoing': 0, 'accepted': 1, 'sent': 2, 'delivered': 3, 'read': 4}


class PsWaMessage(models.Model):
    _name = 'ps.wa.message'
    _description = 'WhatsApp Message'
    _order = 'id desc'
    _rec_name = 'phone'

    account_id = fields.Many2one('ps.wa.account', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='account_id.company_id', store=True)
    direction = fields.Selection([('in', 'Incoming'), ('out', 'Outgoing')], required=True, index=True)
    state = fields.Selection([
        ('outgoing', 'In Queue'),
        ('accepted', 'Accepted by Provider'),
        ('sent', 'Sent'),
        ('delivered', 'Delivered'),
        ('read', 'Read'),
        ('received', 'Received'),
        ('failed', 'Failed'),
        ('cancel', 'Cancelled'),
    ], required=True, default='outgoing', index=True)
    phone = fields.Char(string='WhatsApp Number', required=True)
    partner_id = fields.Many2one('res.partner', string='Contact', index=True)
    channel_id = fields.Many2one('discuss.channel', string='Conversation', ondelete='set null', index=True)
    mail_message_id = fields.Many2one('mail.message', ondelete='set null')
    message_type = fields.Char(default='text')
    body = fields.Text()
    provider_message_id = fields.Char(string='Provider Message ID', index=True, copy=False)
    provider_state = fields.Char(copy=False)
    failure_reason = fields.Text(copy=False)
    retry_count = fields.Integer(copy=False)
    template_id = fields.Many2one('ps.wa.template', string='Template', ondelete='set null')
    payload = fields.Text(help='WhatsApp message object sent to the provider (templates).')
    attachment_id = fields.Many2one('ir.attachment', string='Header File', ondelete='set null')
    header_type = fields.Char()
    res_model = fields.Char(string='Document Model', index=True)
    res_id = fields.Many2oneReference(string='Document ID', model_field='res_model')

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    def _ps_wa_trigger_queue(self):
        cron = self.env.ref('prosys_whatsapp_connector.ir_cron_ps_wa_queue', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def _ps_wa_send(self, auto_commit=False):
        for message in self.filtered(lambda m: m.direction == 'out' and m.state == 'outgoing'):
            try:
                provider_id = message._ps_wa_send_one()
            except ProviderError as exc:
                if exc.retryable and message.retry_count + 1 < MAX_RETRIES:
                    message.retry_count += 1
                else:
                    message._ps_wa_set_failed(str(exc))
            except Exception as exc:  # never block the queue on one message
                _logger.exception('WhatsApp message %s could not be sent', message.id)
                message._ps_wa_set_failed(str(exc))
            else:
                message.write({
                    'state': 'accepted',
                    'provider_message_id': provider_id,
                    'failure_reason': False,
                })
            if auto_commit:
                self.env.cr.commit()

    def _ps_wa_send_one(self):
        self.ensure_one()
        provider = self.account_id._get_provider()
        if not self.payload:
            return provider.send_text(self.phone, self.body or '')
        message = json.loads(self.payload)
        if message.get('type') != 'template':
            # free media message: add the uploaded file / link to the media object
            media_type = message['type']
            if self.attachment_id:
                message[media_type] = dict(message.get(media_type) or {}, **provider.media_object(self.attachment_id))
            return provider.send_message(self.phone, message)
        if self.attachment_id and self.header_type in ('image', 'video', 'document'):
            media = dict(provider.media_object(self.attachment_id))
            if self.header_type == 'document':
                media['filename'] = self.attachment_id.name
            header = {'type': 'header', 'parameters': [{'type': self.header_type, self.header_type: media}]}
            message['template']['components'] = [header] + [
                c for c in message['template'].get('components', []) if c.get('type') != 'header']
        return provider.send_message(self.phone, message)

    def action_open_document(self):
        self.ensure_one()
        if not self.res_model or not self.res_id:
            raise UserError(_('This message is not linked to a document.'))
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.res_model,
            'res_id': self.res_id,
            'view_mode': 'form',
        }

    def _ps_wa_set_failed(self, reason):
        self.write({'state': 'failed', 'failure_reason': reason})
        for message in self.filtered('channel_id'):
            message.channel_id.sudo().with_context(ps_wa_skip_send=True).message_post(
                body=Markup('<p><b>%s</b> %s</p>') % (_('WhatsApp message not delivered:'), reason),
                message_type='notification',
                subtype_xmlid='mail.mt_note',
            )

    @api.model
    def _cron_process_queue(self, limit=100):
        """Process pending webhook events, then send queued messages."""
        events = self.env['ps.wa.webhook.event'].search([('state', '=', 'new')], limit=200, order='id')
        events._process_safe()
        self.env.cr.commit()
        to_send = self.search([('direction', '=', 'out'), ('state', '=', 'outgoing')], limit=limit, order='id')
        to_send._ps_wa_send(auto_commit=True)
        if self.search_count([('direction', '=', 'out'), ('state', '=', 'outgoing')], limit=1) and len(to_send) == limit:
            self._ps_wa_trigger_queue()

    # ------------------------------------------------------------------
    # Delivery statuses
    # ------------------------------------------------------------------
    @api.model
    def _ps_wa_handle_status(self, account, item):
        if not item.get('id'):
            return
        messages = self.sudo().search([
            ('account_id', '=', account.id), ('provider_message_id', '=', item['id']),
            ('direction', '=', 'out'),
        ])
        status = item.get('status')
        for message in messages:
            message.provider_state = status
            if status == 'failed':
                if message.state not in ('delivered', 'read', 'failed'):
                    message._ps_wa_set_failed(item.get('error') or _('Rejected by WhatsApp.'))
            elif status in STATE_RANK and STATE_RANK[status] > STATE_RANK.get(message.state, -1):
                message.state = status

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def action_retry(self):
        to_retry = self.filtered(lambda m: m.direction == 'out' and m.state in ('failed', 'cancel'))
        if not to_retry:
            raise UserError(_('Only failed or cancelled outgoing messages can be retried.'))
        to_retry.write({'state': 'outgoing', 'retry_count': 0, 'failure_reason': False})
        self._ps_wa_trigger_queue()

    def action_cancel(self):
        self.filtered(lambda m: m.state == 'outgoing').write({'state': 'cancel'})

    def action_open_channel(self):
        self.ensure_one()
        if not self.channel_id:
            raise UserError(_('This message has no conversation.'))
        return self.channel_id.action_ps_wa_open_discuss()
