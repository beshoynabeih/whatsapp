import json

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import plaintext2html


class PsWaComposer(models.TransientModel):
    _name = 'ps.wa.composer'
    _description = 'Send WhatsApp Template'

    res_model = fields.Char(required=True, readonly=True)
    res_ids = fields.Char(required=True, readonly=True)
    record_count = fields.Integer(compute='_compute_records')
    allowed_template_ids = fields.Many2many('ps.wa.template', compute='_compute_allowed_templates')
    template_id = fields.Many2one(
        'ps.wa.template', string='Template', required=True,
        domain="[('id', 'in', allowed_template_ids)]")
    account_id = fields.Many2one(related='template_id.account_id')
    phone = fields.Char(
        string='WhatsApp Number', compute='_compute_phone', store=True, readonly=False,
        help='Only used when sending to a single document.')
    preview = fields.Html(compute='_compute_preview', sanitize=False)
    warning = fields.Char(compute='_compute_preview')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        ctx = self.env.context
        model = res.get('res_model') or ctx.get('active_model')
        ids = ctx.get('active_ids') or ([ctx['active_id']] if ctx.get('active_id') else [])
        if model and not res.get('res_ids') and ids:
            res['res_ids'] = json.dumps(ids)
        if model:
            res['res_model'] = model
        return res

    def _get_records(self):
        self.ensure_one()
        try:
            ids = json.loads(self.res_ids or '[]')
        except ValueError:
            ids = []
        return self.env[self.res_model].browse(ids).exists() if self.res_model else self.env['res.partner']

    @api.depends('res_ids')
    def _compute_records(self):
        for wizard in self:
            wizard.record_count = len(wizard._get_records())

    @api.depends('res_model')
    def _compute_allowed_templates(self):
        user_groups = self.env.user.groups_id
        for wizard in self:
            templates = self.env['ps.wa.template'].search([
                ('model', '=', wizard.res_model), ('status', '=', 'approved'),
                ('account_id.active', '=', True),
            ])
            wizard.allowed_template_ids = templates.filtered(
                lambda t: not t.group_ids or t.group_ids & user_groups)

    @api.depends('template_id')
    def _compute_phone(self):
        for wizard in self:
            records = wizard._get_records()
            if wizard.env.context.get('default_phone'):
                wizard.phone = wizard.env.context['default_phone']
            elif wizard.template_id and len(records) == 1:
                wizard.phone = records._ps_wa_format_path(wizard.template_id.phone_field)
            else:
                wizard.phone = False

    @api.depends('template_id', 'phone')
    def _compute_preview(self):
        for wizard in self:
            records = wizard._get_records()
            wizard.preview = False
            wizard.warning = False
            if not wizard.template_id or not records:
                continue
            record = records[0]
            template = wizard.template_id
            _components, text = template._ps_wa_send_components(record)
            header = Markup()
            if template.header_type in ('image', 'video', 'document'):
                label = template.report_id.name if template.header_type == 'document' and template.report_id \
                    else template.header_attachment_id.name or dict(
                        template._fields['header_type'].selection)[template.header_type]
                header = Markup('<p><i class="fa fa-paperclip"/> <i>%s</i></p>') % label
            wizard.preview = Markup(
                '<div style="background:#e7f5ec;border-radius:10px;padding:10px;max-width:420px;">%s%s</div>'
            ) % (header, plaintext2html(text))
            warnings = []
            missing = [r for r in records if not wizard._ps_wa_number_for(r)]
            if missing:
                warnings.append(_('%(count)s of %(total)s documents have no valid WhatsApp number '
                                  'and will be skipped.', count=len(missing), total=len(records)))
            if template.category == 'MARKETING':
                opted_out = [r for r in records if template._ps_wa_partner_for(r).ps_wa_opt_out]
                if opted_out:
                    warnings.append(_('%s recipient(s) opted out of marketing messages and will be skipped.',
                                      len(opted_out)))
            wizard.warning = ' '.join(warnings) or False

    def _ps_wa_number_for(self, record):
        phone = self.phone if len(self._get_records()) == 1 and self.phone else None
        return self.template_id._ps_wa_number_for(record, phone)

    def action_send(self):
        self.ensure_one()
        template = self.template_id
        if template not in self.allowed_template_ids:
            raise UserError(_('You are not allowed to send this template.'))
        records = self._get_records()
        sent, skipped = template._ps_wa_send_to_records(
            records, phone=self.phone if len(records) == 1 else None)
        if not sent:
            raise UserError(_('No message was sent:\n%s', '\n'.join(
                '%s: %s' % item for item in skipped)))
        message = _('%s WhatsApp message(s) queued.', len(sent))
        if skipped:
            message += ' ' + _('Skipped: %s', ', '.join('%s (%s)' % item for item in skipped[:10]))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('WhatsApp'),
                'message': message,
                'type': 'warning' if skipped else 'success',
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }
