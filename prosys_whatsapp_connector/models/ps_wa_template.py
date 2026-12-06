import json
import logging
import re

from markupsafe import Markup

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import format_amount, format_date, format_datetime, plaintext2html

from ..providers import ProviderError

_logger = logging.getLogger(__name__)

VAR_RE = re.compile(r'{{\s*(\d+)\s*}}')
STATUS_MAP = {
    'APPROVED': 'approved',
    'PENDING': 'pending',
    'IN_APPEAL': 'pending',
    'PENDING_DELETION': 'disabled',
    'REJECTED': 'rejected',
    'PAUSED': 'paused',
    'DISABLED': 'disabled',
    'DELETED': 'disabled',
}


def _var_numbers(text):
    return sorted({int(n) for n in VAR_RE.findall(text or '')})


class PsWaTemplate(models.Model):
    _name = 'ps.wa.template'
    _description = 'WhatsApp Template'
    _inherit = ['mail.thread']
    _order = 'sequence, name, id'

    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    account_id = fields.Many2one('ps.wa.account', required=True, ondelete='cascade', tracking=True)
    company_id = fields.Many2one(related='account_id.company_id', store=True)
    template_name = fields.Char(
        string='Technical Name', required=True, copy=False, tracking=True,
        help='Name of the template at Meta / Taqnyat: lowercase letters, digits and underscores.')
    lang_code = fields.Char(
        string='Language Code', required=True, default='ar', tracking=True,
        help='WhatsApp language code, e.g. ar, en, en_US.')
    category = fields.Selection(
        [('MARKETING', 'Marketing'), ('UTILITY', 'Utility'), ('AUTHENTICATION', 'Authentication')],
        required=True, default='UTILITY', tracking=True)
    status = fields.Selection([
        ('draft', 'Draft'),
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('paused', 'Paused'),
        ('disabled', 'Disabled'),
    ], default='draft', required=True, readonly=True, copy=False, tracking=True)
    rejection_reason = fields.Char(readonly=True, copy=False)
    provider_template_id = fields.Char(string='Provider Template ID', readonly=True, copy=False)

    model_id = fields.Many2one(
        'ir.model', string='Applies To', required=True, ondelete='cascade',
        default=lambda self: self.env['ir.model']._get('res.partner'),
        domain=[('transient', '=', False)],
        help='Documents this template can be sent from (adds a WhatsApp action on them).')
    model = fields.Char(related='model_id.model', store=True, string='Model Name')
    phone_field = fields.Char(
        string='Phone Field', required=True, default='mobile',
        help='Path of the phone field on the document, e.g. partner_id.mobile on a sales order.')

    header_type = fields.Selection([
        ('none', 'None'), ('text', 'Text'), ('image', 'Image'),
        ('video', 'Video'), ('document', 'Document'),
    ], default='none', required=True)
    header_text = fields.Char()
    header_attachment_id = fields.Many2one(
        'ir.attachment', string='Header File',
        help='Fixed image / video / document sent with every message.')
    report_id = fields.Many2one(
        'ir.actions.report', string='Header Report',
        domain="[('model', '=', model), ('report_type', '=', 'qweb-pdf')]",
        help='For document headers: attach this PDF report of the document (e.g. the invoice).')
    body = fields.Text(required=True, help='Use {{1}}, {{2}}... for variables.')
    footer_text = fields.Char(string='Footer')
    variable_ids = fields.One2many('ps.wa.template.variable', 'template_id', string='Variables', copy=True)
    button_ids = fields.One2many('ps.wa.template.button', 'template_id', string='Buttons', copy=True)

    group_ids = fields.Many2many(
        'res.groups', string='Allowed Groups',
        help='Only these groups can send this template. Empty = every WhatsApp user.')
    preview = fields.Html(compute='_compute_preview', sanitize=False)

    _sql_constraints = [
        ('template_uniq', 'unique(account_id, template_name, lang_code)',
         'A template with this technical name and language already exists for this account.'),
    ]

    # ------------------------------------------------------------------
    # Constraints / computes
    # ------------------------------------------------------------------
    @api.constrains('template_name')
    def _check_template_name(self):
        for template in self:
            if not re.fullmatch(r'[a-z0-9_]+', template.template_name or ''):
                raise ValidationError(_(
                    'The technical name may only contain lowercase letters, digits and underscores.'))

    @api.constrains('model_id', 'phone_field')
    def _check_phone_field(self):
        for template in self:
            self.env[template.model]._ps_wa_check_path(template.phone_field)

    @api.onchange('name')
    def _onchange_name(self):
        if self.name and not self.template_name:
            self.template_name = re.sub(r'[^a-z0-9_]+', '_', self.name.lower()).strip('_')

    @api.onchange('model_id')
    def _onchange_model_id(self):
        if self.model and self.model != 'res.partner':
            Model = self.env[self.model]
            if 'partner_id' in Model._fields:
                self.phone_field = 'partner_id.mobile'
        self.report_id = False

    @api.depends('body', 'header_type', 'header_text', 'footer_text', 'variable_ids.demo_value',
                 'button_ids.text', 'button_ids.button_type')
    def _compute_preview(self):
        for template in self:
            template.preview = template._ps_wa_render_html(
                {var.key: var.demo_value or '{{%s}}' % var.position for var in template.variable_ids})

    def _ps_wa_render_html(self, values):
        """Small chat-bubble preview; ``values`` maps 'body_1' -> text."""
        from markupsafe import escape

        def fill(text, line):
            return VAR_RE.sub(lambda m: str(values.get('%s_%s' % (line, m.group(1)), m.group(0))), text or '')

        parts = []
        if self.header_type == 'text' and self.header_text:
            parts.append('<b>%s</b>' % escape(fill(self.header_text, 'header')))
        elif self.header_type in ('image', 'video', 'document'):
            parts.append('<i>[%s]</i>' % escape(dict(self._fields['header_type'].selection)[self.header_type]))
        parts.append(str(escape(fill(self.body, 'body'))).replace('\n', '<br/>'))
        if self.footer_text:
            parts.append('<small class="text-muted">%s</small>' % escape(self.footer_text))
        buttons = ''.join(
            '<div class="border-top text-center text-primary py-1">%s</div>' % escape(b.text)
            for b in self.button_ids)
        return (
            '<div style="background:#e7f5ec;border-radius:10px;padding:10px;max-width:360px;'
            'white-space:normal;">%s%s</div>' % ('<br/>'.join(parts), buttons))

    # ------------------------------------------------------------------
    # Variables
    # ------------------------------------------------------------------
    def _ps_wa_expected_variables(self):
        self.ensure_one()
        expected = [('body', n) for n in _var_numbers(self.body)]
        if self.header_type == 'text':
            expected += [('header', n) for n in _var_numbers(self.header_text)]
        for button in self.button_ids.filtered(lambda b: b.button_type == 'url' and b.url_type == 'dynamic'):
            expected.append(('button', button.sequence_index))
        return expected

    def _ps_wa_sync_variables(self):
        for template in self:
            expected = template._ps_wa_expected_variables()
            existing = {(v.line_type, v.position): v for v in template.variable_ids}
            commands = [Command.unlink(v.id) for key, v in existing.items() if key not in expected]
            for line_type, position in expected:
                if (line_type, position) not in existing:
                    commands.append(Command.create({
                        'line_type': line_type, 'position': position, 'value_type': 'free_text',
                    }))
            if commands:
                template.with_context(ps_wa_no_sync=True).write({'variable_ids': commands})

    @api.model_create_multi
    def create(self, vals_list):
        templates = super().create(vals_list)
        templates._ps_wa_sync_variables()
        templates._ps_wa_ensure_binding()
        return templates

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get('ps_wa_no_sync') and {
                'body', 'header_text', 'header_type', 'button_ids'} & set(vals):
            self._ps_wa_sync_variables()
        if 'model_id' in vals:
            self._ps_wa_ensure_binding()
        return res

    def _ps_wa_ensure_binding(self):
        """Add a 'WhatsApp' entry in the Action menu of each template model."""
        Action = self.env['ir.actions.act_window'].sudo()
        for model in self.mapped('model_id'):
            if Action.search_count([('res_model', '=', 'ps.wa.composer'),
                                    ('binding_model_id', '=', model.id)]):
                continue
            Action.create({
                'name': _('Send WhatsApp'),
                'res_model': 'ps.wa.composer',
                'view_mode': 'form',
                'target': 'new',
                'binding_model_id': model.id,
                'binding_view_types': 'list,form',
                'groups_id': [Command.link(self.env.ref('prosys_whatsapp_connector.group_ps_wa_user').id)],
            })

    # ------------------------------------------------------------------
    # Provider payloads
    # ------------------------------------------------------------------
    def _ps_wa_example(self, line_type, numbers):
        demo = {(v.line_type, v.position): v.demo_value for v in self.variable_ids}
        return [demo.get((line_type, n)) or 'sample' for n in numbers]

    def _ps_wa_create_payload(self):
        self.ensure_one()
        components = []
        if self.header_type == 'text' and self.header_text:
            header = {'type': 'HEADER', 'format': 'TEXT', 'text': self.header_text}
            numbers = _var_numbers(self.header_text)
            if numbers:
                header['example'] = {'header_text': self._ps_wa_example('header', numbers)}
            components.append(header)
        elif self.header_type != 'none':
            raise UserError(_(
                'Templates with an image, video or document header must be created in the Meta / '
                'Taqnyat portal (the example file is uploaded there), then synchronised here.'))
        body = {'type': 'BODY', 'text': self.body}
        numbers = _var_numbers(self.body)
        if numbers:
            body['example'] = {'body_text': [self._ps_wa_example('body', numbers)]}
        components.append(body)
        if self.footer_text:
            components.append({'type': 'FOOTER', 'text': self.footer_text})
        if self.button_ids:
            components.append({'type': 'BUTTONS', 'buttons': [b._ps_wa_create_payload() for b in self.button_ids]})
        return {
            'name': self.template_name,
            'language': self.lang_code,
            'category': self.category,
            'components': components,
        }

    def action_submit(self):
        for template in self:
            try:
                data = template.account_id._get_provider().create_template(template._ps_wa_create_payload())
            except ProviderError as exc:
                raise UserError(_('The template was not accepted:\n%s', exc)) from exc
            data = data if isinstance(data, dict) else {}
            template.write({
                'status': STATUS_MAP.get(str(data.get('status') or 'PENDING').upper(), 'pending'),
                'provider_template_id': data.get('id') or template.provider_template_id,
                'rejection_reason': False,
            })
        return True

    def action_sync_status(self):
        self.mapped('account_id').action_sync_templates()

    def action_reset_draft(self):
        self.write({'status': 'draft'})

    def action_delete_remote(self):
        for template in self:
            try:
                template.account_id._get_provider().delete_template(
                    template.template_name, template.provider_template_id)
            except ProviderError as exc:
                raise UserError(_('Could not delete the template:\n%s', exc)) from exc
            template.write({'status': 'disabled', 'active': False})

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    def _ps_wa_value(self, variable, record):
        if variable.value_type == 'free_text':
            return variable.free_text or ''
        if variable.value_type == 'user_name':
            return self.env.user.name
        if variable.value_type == 'portal_url':
            if hasattr(record, 'get_portal_url'):
                return record.get_base_url() + record.sudo().get_portal_url()
            return record.get_base_url()
        return record._ps_wa_format_path(variable.field_name)

    def _ps_wa_send_components(self, record):
        """Return (components, rendered_text) for ``record``."""
        self.ensure_one()
        values = {}
        for variable in self.variable_ids:
            value = self._ps_wa_value(variable, record)
            if variable.line_type != 'button' and not str(value).strip():
                value = '-'  # WhatsApp rejects empty parameters
            values[variable.key] = str(value)
        components = []
        if self.header_type == 'text':
            params = [{'type': 'text', 'text': values['header_%s' % n]} for n in _var_numbers(self.header_text)]
            if params:
                components.append({'type': 'header', 'parameters': params})
        params = [{'type': 'text', 'text': values['body_%s' % n]} for n in _var_numbers(self.body)]
        if params:
            components.append({'type': 'body', 'parameters': params})
        for button in self.button_ids.filtered(lambda b: b.button_type == 'url' and b.url_type == 'dynamic'):
            components.append({
                'type': 'button', 'sub_type': 'url', 'index': str(button.sequence_index),
                'parameters': [{'type': 'text', 'text': values.get('button_%s' % button.sequence_index, '')}],
            })

        def fill(text, line):
            return VAR_RE.sub(lambda m: values.get('%s_%s' % (line, m.group(1)), m.group(0)), text or '')

        text = fill(self.body, 'body')
        if self.header_type == 'text' and self.header_text:
            text = '*%s*\n%s' % (fill(self.header_text, 'header'), text)
        if self.footer_text:
            text += '\n_%s_' % self.footer_text
        return components, text

    def _ps_wa_header_attachment(self, record):
        """Return the ir.attachment to send as media header (or empty)."""
        self.ensure_one()
        Attachment = self.env['ir.attachment']
        if self.header_type not in ('image', 'video', 'document'):
            return Attachment
        if self.header_type == 'document' and self.report_id:
            report = self.report_id.sudo()
            pdf, _ftype = report._render_qweb_pdf(report.report_name, res_ids=record.ids)
            filename = '%s.pdf' % re.sub(r'[\\/:*?"<>|]', '_', record.display_name or report.name)
            return Attachment.sudo().create({
                'name': filename,
                'raw': pdf,
                'mimetype': 'application/pdf',
                'res_model': record._name,
                'res_id': record.id,
            })
        return self.header_attachment_id.sudo()

    @staticmethod
    def _ps_wa_partner_for(record):
        if record._name == 'res.partner':
            return record
        if 'partner_id' in record._fields and record.partner_id:
            return record.partner_id
        return record.env['res.partner']

    def _ps_wa_number_for(self, record, phone=None):
        self.ensure_one()
        phone = phone or record._ps_wa_format_path(self.phone_field)
        return self.account_id.sudo()._ps_wa_normalize_number(phone) if phone else False

    def _ps_wa_send_to_records(self, records, phone=None):
        """Queue this template for each of ``records``.

        ``phone`` overrides the number (single record only).
        Returns (ps.wa.message recordset, list of (record name, reason) skipped).
        """
        self.ensure_one()
        template = self
        account = template.account_id.sudo()
        Message = self.env['ps.wa.message'].sudo()
        sent = Message
        skipped = []
        if not account.active:
            raise UserError(_('The WhatsApp account %s is archived.', account.name))
        for record in records:
            number = template._ps_wa_number_for(record, phone if len(records) == 1 else None)
            if not number:
                skipped.append((record.display_name, _('no WhatsApp number')))
                continue
            partner = self._ps_wa_partner_for(record) or account._ps_wa_find_or_create_partner(number)
            if template.category == 'MARKETING' and partner.ps_wa_opt_out:
                skipped.append((record.display_name, _('opted out of marketing messages')))
                continue
            channel = account._ps_wa_get_channel(number, partner)
            components, text = template._ps_wa_send_components(record)
            attachment = template._ps_wa_header_attachment(record)
            payload = {
                'type': 'template',
                'template': {
                    'name': template.template_name,
                    'language': {'code': template.lang_code},
                    'components': components,
                },
            }
            body = Markup('<p><i>%s</i></p>') % _('Template: %s', template.name) + plaintext2html(text)
            mail_message = channel.sudo().with_context(ps_wa_skip_send=True).message_post(
                body=body,
                author_id=self.env.user.partner_id.id,
                message_type='comment',
                subtype_xmlid='mail.mt_comment',
                attachment_ids=attachment.ids,
            )
            if hasattr(record, 'message_post'):
                record.message_post(
                    body=Markup('<p><b>%s</b></p>') % _('WhatsApp sent to +%(number)s (%(template)s)',
                                                        number=number, template=template.name)
                    + plaintext2html(text),
                    message_type='notification',
                    subtype_xmlid='mail.mt_note',
                )
            sent |= Message.create({
                'account_id': account.id,
                'direction': 'out',
                'state': 'outgoing',
                'phone': number,
                'partner_id': partner.id,
                'channel_id': channel.id,
                'mail_message_id': mail_message.id,
                'message_type': 'template',
                'template_id': template.id,
                'payload': json.dumps(payload),
                'attachment_id': attachment.id,
                'header_type': template.header_type if attachment else False,
                'body': text,
                'res_model': record._name,
                'res_id': record.id,
            })
        if sent:
            sent._ps_wa_trigger_queue()
        return sent, skipped

    # ------------------------------------------------------------------
    # Synchronisation from the provider
    # ------------------------------------------------------------------
    @api.model
    def _ps_wa_handle_status(self, account, item):
        domain = [('account_id', '=', account.id)]
        if item.get('id'):
            domain += ['|', ('provider_template_id', '=', item['id']), ('template_name', '=', item.get('name'))]
        else:
            domain += [('template_name', '=', item.get('name'))]
        if item.get('lang'):
            domain += [('lang_code', '=', item['lang'])]
        status = STATUS_MAP.get(str(item.get('status') or '').upper())
        if not status:
            return
        reason = item.get('reason') if item.get('reason') not in (None, 'NONE') else False
        self.sudo().with_context(active_test=False).search(domain).write(
            {'status': status, 'rejection_reason': reason})

    @api.model
    def _ps_wa_vals_from_provider(self, account, data):
        components = {(c.get('type') or '').upper(): c for c in data.get('components') or []}
        header = components.get('HEADER') or {}
        header_format = (header.get('format') or '').lower()
        buttons = (components.get('BUTTONS') or {}).get('buttons') or []
        vals = {
            'status': STATUS_MAP.get(str(data.get('status') or '').upper(), 'pending'),
            'category': (data.get('category') or 'UTILITY').upper()
            if (data.get('category') or '').upper() in ('MARKETING', 'UTILITY', 'AUTHENTICATION') else 'UTILITY',
            'provider_template_id': data.get('id') or False,
            'rejection_reason': data.get('rejected_reason') if data.get('rejected_reason') not in (None, 'NONE') else False,
            'body': (components.get('BODY') or {}).get('text') or '-',
            'footer_text': (components.get('FOOTER') or {}).get('text') or False,
            'header_type': header_format if header_format in ('text', 'image', 'video', 'document') else 'none',
            'header_text': header.get('text') if header_format == 'text' else False,
        }
        return vals, buttons

    @api.model
    def _ps_wa_sync_from_provider(self, account):
        remote = account._get_provider().list_templates()
        Template = self.with_context(active_test=False).sudo()
        seen = Template
        for data in remote:
            name = data.get('name')
            lang = data.get('language') or data.get('lang') or 'ar'
            if isinstance(lang, dict):
                lang = lang.get('code') or 'ar'
            if not name:
                continue
            vals, buttons = self._ps_wa_vals_from_provider(account, data)
            template = Template.search([
                ('account_id', '=', account.id), ('template_name', '=', name), ('lang_code', '=', lang),
            ], limit=1)
            button_cmds = [Command.clear()] + [
                Command.create(self.env['ps.wa.template.button']._ps_wa_vals_from_provider(b, i))
                for i, b in enumerate(buttons)
            ]
            if template:
                if template.status == 'draft' and vals['status'] == 'pending' and not data.get('status'):
                    vals.pop('status')
                template.write(dict(vals, button_ids=button_cmds))
            else:
                template = Template.create(dict(
                    vals, name=name.replace('_', ' ').capitalize(), template_name=name, lang_code=lang,
                    account_id=account.id, button_ids=button_cmds))
            seen |= template
        return seen


class PsWaTemplateVariable(models.Model):
    _name = 'ps.wa.template.variable'
    _description = 'WhatsApp Template Variable'
    _order = 'line_type, position'

    template_id = fields.Many2one('ps.wa.template', required=True, ondelete='cascade')
    model = fields.Char(related='template_id.model')
    line_type = fields.Selection(
        [('header', 'Header'), ('body', 'Body'), ('button', 'Button URL')], required=True, readonly=True)
    position = fields.Integer(required=True, readonly=True)
    key = fields.Char(compute='_compute_key')
    name = fields.Char(compute='_compute_key', string='Variable')
    value_type = fields.Selection([
        ('field', 'Document Field'),
        ('free_text', 'Fixed Text'),
        ('user_name', 'Sender Name'),
        ('portal_url', 'Portal Link'),
    ], required=True, default='field', string='Value')
    field_name = fields.Char(string='Field Path', help='e.g. partner_id.name, amount_total, name')
    free_text = fields.Char(string='Text')
    demo_value = fields.Char(string='Example', help='Example value sent to Meta for approval and used in the preview.')

    @api.depends('line_type', 'position')
    def _compute_key(self):
        for variable in self:
            variable.key = '%s_%s' % (variable.line_type, variable.position)
            variable.name = '%s {{%s}}' % (
                dict(self._fields['line_type'].selection).get(variable.line_type, ''), variable.position)

    @api.constrains('value_type', 'field_name')
    def _check_field_name(self):
        for variable in self.filtered(lambda v: v.value_type == 'field'):
            if not variable.field_name:
                raise ValidationError(_('Set the field path of variable %s.', variable.name))
            self.env[variable.template_id.model]._ps_wa_check_path(variable.field_name)


class PsWaTemplateButton(models.Model):
    _name = 'ps.wa.template.button'
    _description = 'WhatsApp Template Button'
    _order = 'sequence, id'

    template_id = fields.Many2one('ps.wa.template', required=True, ondelete='cascade')
    sequence = fields.Integer(default=10)
    sequence_index = fields.Integer(compute='_compute_sequence_index', help='Position used by WhatsApp (0-based).')
    button_type = fields.Selection(
        [('quick_reply', 'Quick Reply'), ('url', 'Visit Website'), ('phone', 'Call Number')],
        required=True, default='quick_reply')
    text = fields.Char(required=True)
    url = fields.Char(help='For dynamic URLs end the address with {{1}}.')
    url_type = fields.Selection([('static', 'Static'), ('dynamic', 'Dynamic')], default='static')
    phone_number = fields.Char()

    @api.depends('template_id.button_ids', 'sequence')
    def _compute_sequence_index(self):
        for button in self:
            ordered = button.template_id.button_ids.sorted(lambda b: (b.sequence, b.id or 0))
            button.sequence_index = list(ordered).index(button) if button in ordered else 0

    def _ps_wa_create_payload(self):
        self.ensure_one()
        if self.button_type == 'quick_reply':
            return {'type': 'QUICK_REPLY', 'text': self.text}
        if self.button_type == 'phone':
            return {'type': 'PHONE_NUMBER', 'text': self.text, 'phone_number': self.phone_number}
        payload = {'type': 'URL', 'text': self.text, 'url': self.url}
        if self.url_type == 'dynamic':
            payload['example'] = [(self.url or '').replace('{{1}}', 'example')]
        return payload

    @api.model
    def _ps_wa_vals_from_provider(self, data, index):
        btype = (data.get('type') or '').upper()
        vals = {'sequence': index, 'text': data.get('text') or '-'}
        if btype == 'URL':
            vals.update(button_type='url', url=data.get('url'),
                        url_type='dynamic' if '{{' in (data.get('url') or '') else 'static')
        elif btype == 'PHONE_NUMBER':
            vals.update(button_type='phone', phone_number=data.get('phone_number'))
        else:
            vals['button_type'] = 'quick_reply'
        return vals


class Base(models.AbstractModel):
    _inherit = 'base'

    def _ps_wa_check_path(self, path):
        """Raise if ``path`` (e.g. partner_id.mobile) is not a valid field path on this model."""
        model = self
        for part in (path or '').split('.'):
            field = model._fields.get(part)
            if not field:
                raise ValidationError(_('"%(path)s" is not a valid field path on %(model)s.',
                                        path=path, model=self._description))
            if field.relational:
                model = self.env[field.comodel_name]
        return True

    def _ps_wa_format_path(self, path):
        """Readable value of ``path`` on this record (dates, amounts, selections, relations)."""
        self.ensure_one()
        record = self.sudo()
        value, field, owner = record, None, record
        for part in (path or '').split('.'):
            if not value:
                return ''
            owner = value[:1]
            field = owner._fields[part]
            value = owner[part]
        if field is None or value is False or value is None:
            return ''
        if isinstance(value, models.BaseModel):
            return ', '.join(value.mapped('display_name'))
        if field.type == 'monetary':
            currency_field = getattr(field, 'currency_field', None) or 'currency_id'
            currency = owner[currency_field] if currency_field in owner._fields else False
            return format_amount(self.env, value, currency or self.env.company.currency_id)
        if field.type == 'date':
            return format_date(self.env, value)
        if field.type == 'datetime':
            return format_datetime(self.env, value)
        if field.type == 'selection':
            return dict(field._description_selection(self.env)).get(value, value)
        if field.type == 'float':
            return '%g' % value
        return str(value)
