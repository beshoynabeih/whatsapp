import logging
import mimetypes
import re
import secrets

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import plaintext2html

from ..providers import ProviderError, get_provider
from ..providers.taqnyat import TAQNYAT_DEFAULT_URL

try:
    import phonenumbers
except ImportError:  # pragma: no cover
    phonenumbers = None

_logger = logging.getLogger(__name__)

MANAGER_GROUP = 'prosys_whatsapp_connector.group_ps_wa_manager'


def _new_secret():
    return secrets.token_urlsafe(24)


class PsWaAccount(models.Model):
    _name = 'ps.wa.account'
    _description = 'WhatsApp Business Account'
    _inherit = ['mail.thread']
    _order = 'sequence, id'

    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        'res.company', string='Company', default=lambda self: self.env.company)
    provider = fields.Selection(
        [('meta', 'Meta WhatsApp Cloud API'), ('taqnyat', 'Taqnyat')],
        required=True, default='taqnyat', tracking=True)
    connection_state = fields.Selection(
        [('draft', 'Not Tested'), ('ok', 'Connected'), ('error', 'Error')],
        default='draft', readonly=True, copy=False, tracking=True)
    connection_message = fields.Char(readonly=True, copy=False)
    display_phone_number = fields.Char(
        string='WhatsApp Number', help='Number shown to customers (filled by Test Connection for Meta).')
    default_country_id = fields.Many2one(
        'res.country', string='Default Country',
        default=lambda self: self.env.ref('base.sa', raise_if_not_found=False),
        help='Used to complete local phone numbers (e.g. 05xxxxxxxx) with the country code.')
    notify_user_ids = fields.Many2many(
        'res.users', string='Responsible Users', domain=[('share', '=', False)],
        default=lambda self: self.env.user,
        help='Users added to every WhatsApp conversation of this account.')

    # Meta Cloud API
    meta_app_id = fields.Char(string='App ID', groups=MANAGER_GROUP)
    meta_app_secret = fields.Char(string='App Secret', groups=MANAGER_GROUP, copy=False)
    meta_waba_id = fields.Char(string='WhatsApp Business Account ID', groups=MANAGER_GROUP)
    meta_phone_number_id = fields.Char(string='Phone Number ID', groups=MANAGER_GROUP, index=True)
    meta_access_token = fields.Char(string='Access Token', groups=MANAGER_GROUP, copy=False)
    meta_api_version = fields.Char(string='Graph API Version', default='v24.0', groups=MANAGER_GROUP)
    webhook_verify_token = fields.Char(
        string='Webhook Verify Token', default=lambda self: _new_secret(), copy=False, groups=MANAGER_GROUP)

    # Taqnyat
    taqnyat_token = fields.Char(string='Bearer Token', groups=MANAGER_GROUP, copy=False)
    taqnyat_base_url = fields.Char(string='API Base URL', default=TAQNYAT_DEFAULT_URL, groups=MANAGER_GROUP)
    callback_secret = fields.Char(default=lambda self: _new_secret(), copy=False, groups=MANAGER_GROUP)

    callback_url = fields.Char(compute='_compute_callback_url', groups=MANAGER_GROUP)

    opt_out_keywords = fields.Char(
        string='Opt-out Keywords', default='STOP,UNSUBSCRIBE,إيقاف,الغاء,إلغاء الاشتراك',
        help='Comma-separated. A customer sending one of these words stops receiving marketing templates.')
    opt_in_keywords = fields.Char(
        string='Opt-in Keywords', default='START,SUBSCRIBE,اشتراك',
        help='Comma-separated. A customer sending one of these words receives marketing templates again.')

    channel_ids = fields.One2many('discuss.channel', 'ps_wa_account_id', string='Conversations')
    template_ids = fields.One2many('ps.wa.template', 'account_id', string='Templates')
    template_count = fields.Integer(compute='_compute_counts')
    channel_count = fields.Integer(compute='_compute_counts')
    message_count = fields.Integer(compute='_compute_counts')

    _sql_constraints = [
        ('meta_phone_number_id_uniq', 'unique(meta_phone_number_id)',
         'This Meta Phone Number ID is already used by another WhatsApp account.'),
    ]

    @api.depends('provider', 'callback_secret')
    def _compute_callback_url(self):
        for account in self:
            base = account.get_base_url()
            if account.provider == 'meta':
                account.callback_url = '%s/ps_wa/webhook/meta' % base
            elif account.id:
                account.callback_url = '%s/ps_wa/webhook/taqnyat/%s/%s' % (
                    base, account.id, account.callback_secret)
            else:
                account.callback_url = _('Save the account to get the callback URL.')

    def _compute_counts(self):
        channel_data = self.env['discuss.channel'].sudo()._read_group(
            [('ps_wa_account_id', 'in', self.ids)], ['ps_wa_account_id'], ['__count'])
        channels = {account.id: count for account, count in channel_data}
        message_data = self.env['ps.wa.message'].sudo()._read_group(
            [('account_id', 'in', self.ids)], ['account_id'], ['__count'])
        messages = {account.id: count for account, count in message_data}
        template_data = self.env['ps.wa.template'].sudo()._read_group(
            [('account_id', 'in', self.ids)], ['account_id'], ['__count'])
        templates = {account.id: count for account, count in template_data}
        for account in self:
            account.template_count = templates.get(account.id, 0)
            account.channel_count = channels.get(account.id, 0)
            account.message_count = messages.get(account.id, 0)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _get_provider(self):
        self.ensure_one()
        return get_provider(self.sudo())

    def action_test_connection(self):
        self.ensure_one()
        try:
            info = self._get_provider().test_connection()
        except ProviderError as exc:
            # no raise: the error state must be saved, a raise would roll it back
            self.write({'connection_state': 'error', 'connection_message': str(exc)[:250]})
            return self._ps_wa_notify(_('Connection failed: %s', exc), 'danger', sticky=True)
        vals = {'connection_state': 'ok', 'connection_message': (info.get('message') or '')[:250]}
        if info.get('display_phone_number'):
            vals['display_phone_number'] = info['display_phone_number']
        self.write(vals)
        return self._ps_wa_notify(vals['connection_message'] or _('Connection successful.'), 'success')

    def _ps_wa_notify(self, message, notif_type='success', sticky=False):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('WhatsApp'),
                'message': message,
                'type': notif_type,
                'sticky': sticky,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def action_regenerate_secrets(self):
        for account in self:
            account.sudo().write({
                'webhook_verify_token': _new_secret(),
                'callback_secret': _new_secret(),
            })

    def action_sync_templates(self):
        count = 0
        for account in self:
            try:
                count += len(self.env['ps.wa.template']._ps_wa_sync_from_provider(account))
            except ProviderError as exc:
                raise UserError(_('Template synchronisation failed for %(account)s:\n%(error)s',
                                  account=account.name, error=exc)) from exc
        return self._ps_wa_notify(_('%s template(s) synchronised.', count), 'success')

    @api.model
    def _cron_sync_templates(self):
        for account in self.search([]):
            try:
                self.env['ps.wa.template']._ps_wa_sync_from_provider(account)
                self.env.cr.commit()
            except Exception:  # keep syncing the other accounts
                self.env.cr.rollback()
                _logger.exception('WhatsApp: template sync failed for account %s', account.id)

    def action_open_templates(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'prosys_whatsapp_connector.action_ps_wa_templates')
        action['domain'] = [('account_id', '=', self.id)]
        action['context'] = {'default_account_id': self.id}
        return action

    def action_open_channels(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'prosys_whatsapp_connector.action_ps_wa_channels')
        action['domain'] = [('ps_wa_account_id', '=', self.id)]
        return action

    def action_open_messages(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'prosys_whatsapp_connector.action_ps_wa_messages')
        action['domain'] = [('account_id', '=', self.id)]
        return action

    # ------------------------------------------------------------------
    # Phone numbers and partners
    # ------------------------------------------------------------------
    def _ps_wa_normalize_number(self, number, international=False):
        """Return the number as international digits without '+' or '00'.

        ``international=True`` is used for numbers coming from WhatsApp,
        which are always international already.
        """
        self.ensure_one()
        if not number:
            return False
        raw = str(number).strip()
        digits = re.sub(r'\D', '', raw)
        if not digits:
            return False
        if international:
            return digits[2:] if digits.startswith('00') else digits
        country = self.default_country_id or self.company_id.country_id
        if phonenumbers:
            try:
                parsed = phonenumbers.parse(raw, country.code if country else None)
                if phonenumbers.is_possible_number(parsed):
                    return phonenumbers.format_number(
                        parsed, phonenumbers.PhoneNumberFormat.E164).lstrip('+')
            except phonenumbers.NumberParseException:
                pass
        if raw.startswith('+'):
            return digits
        if digits.startswith('00'):
            return digits[2:]
        code = str(country.phone_code) if country and country.phone_code else ''
        if code and digits.startswith('0'):
            return code + digits.lstrip('0')
        if code and len(digits) <= 10 and not digits.startswith(code):
            return code + digits
        return digits

    def _ps_wa_find_partner(self, number):
        """Find a contact whose phone or mobile matches ``number`` (international digits)."""
        self.ensure_one()
        tail = number[-9:]
        # tolerate spaces, dashes and brackets stored in phone fields
        pattern = '%' + '%'.join(tail) + '%'
        Partner = self.env['res.partner'].sudo()
        candidates = Partner.search(
            ['|', ('mobile', 'ilike', pattern), ('phone', 'ilike', pattern)],
            limit=50, order='id')
        for partner in candidates:
            for value in (partner.mobile, partner.phone):
                if value and self._ps_wa_normalize_number(value) == number:
                    return partner
        return Partner

    def _ps_wa_find_or_create_partner(self, number, name=None):
        partner = self._ps_wa_find_partner(number)
        if not partner:
            partner = self.env['res.partner'].sudo().create({
                'name': name or '+%s' % number,
                'mobile': '+%s' % number,
                'company_id': self.company_id.id or False,
            })
        return partner

    # ------------------------------------------------------------------
    # Conversations
    # ------------------------------------------------------------------
    def _ps_wa_member_partner_ids(self):
        users = self.notify_user_ids or self.create_uid
        return users.partner_id.ids

    def _ps_wa_ensure_members(self, channel):
        wanted = set(self._ps_wa_member_partner_ids())
        missing = wanted - set(channel.channel_member_ids.partner_id.ids)
        if missing:
            self.env['discuss.channel.member'].sudo().create([
                {'channel_id': channel.id, 'partner_id': partner_id} for partner_id in missing
            ])

    def _ps_wa_get_channel(self, number, partner):
        """Return the Discuss conversation for ``number`` on this account."""
        self.ensure_one()
        Channel = self.env['discuss.channel'].sudo()
        channel = Channel.search([
            ('ps_wa_account_id', '=', self.id), ('ps_wa_number', '=', number),
        ], limit=1)
        if channel:
            if partner and channel.ps_wa_partner_id != partner:
                channel.ps_wa_partner_id = partner
            self._ps_wa_ensure_members(channel)
            return channel
        member_ids = self._ps_wa_member_partner_ids()
        channel = Channel.with_context(mail_create_nolog=True).create({
            'name': '%s (+%s)' % (partner.name, number) if partner else '+%s' % number,
            'channel_type': 'channel',
            'description': _('WhatsApp conversation via %s', self.name),
            'group_public_id': self.env.ref('prosys_whatsapp_connector.group_ps_wa_user').id,
            'ps_wa_account_id': self.id,
            'ps_wa_number': number,
            'ps_wa_partner_id': partner.id if partner else False,
            'channel_member_ids': [Command.create({'partner_id': pid}) for pid in member_ids],
        })
        # creation may add the current (technical) user: keep only responsible users
        channel.channel_member_ids.filtered(
            lambda m: m.partner_id.id not in member_ids).sudo().unlink()
        return channel

    def _ps_wa_keyword_match(self, text, keywords):
        words = {k.strip().lower() for k in (keywords or '').split(',') if k.strip()}
        return (text or '').strip().lower() in words

    def _ps_wa_download_attachment(self, item, channel):
        """Download the inbound media of ``item`` as an attachment of ``channel``."""
        media = item.get('media') or {}
        if not media.get('id') and not media.get('link'):
            return self.env['ir.attachment']
        raw, mimetype = self._get_provider().download_media(media)
        mimetype = media.get('mime_type') or mimetype or 'application/octet-stream'
        name = media.get('filename')
        if not name:
            extension = mimetypes.guess_extension(mimetype.split(';')[0].strip()) or ''
            name = 'whatsapp_%s%s' % (item.get('type') or 'file', extension)
        return self.env['ir.attachment'].sudo().create({
            'name': name,
            'raw': raw,
            'mimetype': mimetype.split(';')[0].strip(),
            'res_model': 'discuss.channel',
            'res_id': channel.id,
        })

    def _ps_wa_handle_inbound(self, item):
        """Store an inbound WhatsApp message and post it in Discuss."""
        self.ensure_one()
        Message = self.env['ps.wa.message'].sudo()
        if item.get('id') and Message.search_count([
                ('account_id', '=', self.id), ('provider_message_id', '=', item['id'])]):
            return Message  # duplicate delivery of the same webhook
        number = self._ps_wa_normalize_number(item.get('from'), international=True)
        if not number:
            return Message
        partner = self._ps_wa_find_or_create_partner(number, item.get('name'))
        channel = self._ps_wa_get_channel(number, partner)
        msg_type = item.get('type') or 'text'
        text = item.get('text') or ''
        attachment = self.env['ir.attachment']
        if item.get('media'):
            try:
                attachment = self._ps_wa_download_attachment(item, channel)
            except Exception as exc:  # the text must arrive even if the file does not
                _logger.warning('WhatsApp: media download failed for %s: %s', item.get('id'), exc)
                label = _('[%s received, download failed]', msg_type)
                text = '%s %s' % (label, text) if text else label
        elif msg_type != 'text':
            label = _('[%s received]', msg_type)
            text = '%s %s' % (label, text) if text else label
        channel.sudo().ps_wa_last_inbound = fields.Datetime.now()
        mail_message = channel.sudo().with_context(ps_wa_skip_send=True).message_post(
            body=plaintext2html(text) if text else '',
            author_id=partner.id,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
            attachment_ids=attachment.ids,
        )
        # opt-out / opt-in keywords
        if msg_type in ('text', 'button', 'interactive') and text:
            note = False
            if self._ps_wa_keyword_match(text, self.opt_out_keywords) and not partner.ps_wa_opt_out:
                partner.sudo().write({'ps_wa_opt_out': True, 'ps_wa_opt_out_date': fields.Datetime.now()})
                note = _('The contact opted out of WhatsApp marketing messages.')
            elif self._ps_wa_keyword_match(text, self.opt_in_keywords) and partner.ps_wa_opt_out:
                partner.sudo().write({'ps_wa_opt_out': False, 'ps_wa_opt_out_date': False})
                note = _('The contact opted in again to WhatsApp marketing messages.')
            if note:
                channel.sudo().with_context(ps_wa_skip_send=True).message_post(
                    body=note, message_type='notification', subtype_xmlid='mail.mt_note')
        return Message.create({
            'account_id': self.id,
            'direction': 'in',
            'state': 'received',
            'phone': number,
            'partner_id': partner.id,
            'channel_id': channel.id,
            'mail_message_id': mail_message.id,
            'message_type': msg_type,
            'body': text,
            'attachment_id': attachment.id,
            'provider_message_id': item.get('id'),
        })
