from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class IrActionsServer(models.Model):
    _inherit = 'ir.actions.server'

    state = fields.Selection(
        selection_add=[('ps_whatsapp', 'Send WhatsApp')],
        ondelete={'ps_whatsapp': 'cascade'})
    ps_wa_template_id = fields.Many2one(
        'ps.wa.template', string='WhatsApp Template', ondelete='restrict',
        domain="[('model_id', '=', model_id), ('status', '=', 'approved')]")

    @api.constrains('state', 'model_id', 'ps_wa_template_id')
    def _check_ps_wa_template(self):
        for action in self.filtered(lambda a: a.state == 'ps_whatsapp'):
            if not action.ps_wa_template_id:
                raise ValidationError(_('Choose the WhatsApp template to send.'))
            if action.ps_wa_template_id.model_id != action.model_id:
                raise ValidationError(_('The WhatsApp template must apply to %s.', action.model_id.name))

    def _run_action_ps_whatsapp_multi(self, eval_context=None):
        eval_context = eval_context or {}
        records = eval_context.get('records') or eval_context.get('record')
        if not records:
            return False
        template = self.ps_wa_template_id.sudo()
        if template.status != 'approved':
            raise UserError(_('The WhatsApp template %s is not approved.', template.name))
        template._ps_wa_send_to_records(records)
        return False
