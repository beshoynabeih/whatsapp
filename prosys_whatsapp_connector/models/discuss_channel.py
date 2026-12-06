import json
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext

SESSION_WINDOW = timedelta(hours=24)
MB = 1024 * 1024
# WhatsApp size limits per media type
MEDIA_LIMITS = {'image': 5 * MB, 'video': 16 * MB, 'audio': 16 * MB, 'document': 100 * MB}
IMAGE_TYPES = ('image/jpeg', 'image/png')
VIDEO_TYPES = ('video/mp4', 'video/3gpp')
AUDIO_TYPES = ('audio/aac', 'audio/mp4', 'audio/amr', 'audio/mpeg', 'audio/ogg', 'audio/opus')


def media_type_for(mimetype):
    mimetype = (mimetype or '').split(';')[0].strip()
    if mimetype in IMAGE_TYPES:
        return 'image'
    if mimetype in VIDEO_TYPES:
        return 'video'
    if mimetype in AUDIO_TYPES:
        return 'audio'
    return 'document'


class DiscussChannel(models.Model):
    _inherit = 'discuss.channel'

    ps_wa_account_id = fields.Many2one(
        'ps.wa.account', string='WhatsApp Account', index=True, ondelete='set null')
    ps_wa_number = fields.Char(string='WhatsApp Number', index=True)
    ps_wa_partner_id = fields.Many2one('res.partner', string='WhatsApp Contact')
    ps_wa_last_inbound = fields.Datetime(string='Last Customer Message')
    ps_wa_window_end = fields.Datetime(
        string='Reply Window Ends', compute='_compute_ps_wa_window')
    ps_wa_window_open = fields.Boolean(
        string='Reply Window Open', compute='_compute_ps_wa_window')

    _sql_constraints = [
        ('ps_wa_number_account_uniq', 'unique(ps_wa_account_id, ps_wa_number)',
         'There is already a WhatsApp conversation for this number on this account.'),
    ]

    @api.depends('ps_wa_last_inbound')
    def _compute_ps_wa_window(self):
        now = fields.Datetime.now()
        for channel in self:
            end = channel.ps_wa_last_inbound and channel.ps_wa_last_inbound + SESSION_WINDOW
            channel.ps_wa_window_end = end
            channel.ps_wa_window_open = bool(end and end > now)

    @api.returns('mail.message', lambda value: value.id)
    def message_post(self, **kwargs):
        send = (
            len(self) == 1
            and self.ps_wa_account_id
            and not self.env.context.get('ps_wa_skip_send')
            and kwargs.get('message_type') == 'comment'
            and self.env.user._is_internal()
            and kwargs.get('author_id') in (None, False, self.env.user.partner_id.id)
        )
        text = ''
        attachments = self.env['ir.attachment']
        if send:
            text = html2plaintext(kwargs.get('body') or '').strip()
            attachments = self.env['ir.attachment'].browse(kwargs.get('attachment_ids') or []).sudo()
            if not text and not attachments:
                raise UserError(_('The WhatsApp message is empty.'))
            if not self.ps_wa_window_open:
                raise UserError(_(
                    'The 24-hour WhatsApp reply window for this conversation is closed. '
                    'WhatsApp only allows free messages within 24 hours of the customer\'s last '
                    'message; outside it, send an approved template '
                    '(WhatsApp > Conversations > Send Template).'))
            for attachment in attachments:
                media_type = media_type_for(attachment.mimetype)
                limit = MEDIA_LIMITS[media_type]
                if (attachment.file_size or 0) > limit:
                    raise UserError(_(
                        '%(file)s is too large for WhatsApp (%(type)s files are limited to %(size)s MB).',
                        file=attachment.name, type=media_type, size=limit // (1024 * 1024)))
        message = super().message_post(**kwargs)
        if send:
            Message = self.env['ps.wa.message'].sudo()
            vals = {
                'account_id': self.ps_wa_account_id.id,
                'direction': 'out',
                'state': 'outgoing',
                'phone': self.ps_wa_number,
                'partner_id': self.ps_wa_partner_id.id,
                'channel_id': self.id,
                'mail_message_id': message.id,
            }
            to_create = []
            caption_used = False
            for attachment in attachments:
                media_type = media_type_for(attachment.mimetype)
                media = {}
                if media_type == 'document':
                    media['filename'] = attachment.name
                if text and not caption_used and media_type in ('image', 'video', 'document'):
                    media['caption'] = text
                    caption_used = True
                to_create.append(dict(
                    vals, message_type=media_type, body=media.get('caption') or attachment.name,
                    attachment_id=attachment.id,
                    payload=json.dumps({'type': media_type, media_type: media})))
            if text and not caption_used:
                to_create.insert(0, dict(vals, message_type='text', body=text))
            Message.create(to_create)._ps_wa_trigger_queue()
        return message

    def action_ps_wa_send_template(self):
        self.ensure_one()
        if not self.ps_wa_partner_id:
            raise UserError(_('This conversation has no contact.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Send WhatsApp Template'),
            'res_model': 'ps.wa.composer',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_res_model': 'res.partner',
                'default_res_ids': '[%s]' % self.ps_wa_partner_id.id,
                'default_phone': '+%s' % self.ps_wa_number,
            },
        }

    def action_ps_wa_open_discuss(self):
        self.ensure_one()
        active_id = 'discuss.channel_%s' % self.id
        return {
            'type': 'ir.actions.client',
            'tag': 'mail.action_discuss',
            'context': {'active_id': active_id},
            'params': {'active_id': active_id},
        }
