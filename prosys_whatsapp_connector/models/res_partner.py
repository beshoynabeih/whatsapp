from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    ps_wa_opt_out = fields.Boolean(
        string='WhatsApp Opt-out', copy=False,
        help='The contact does not want WhatsApp marketing messages. '
             'Utility and authentication templates are still sent.')
    ps_wa_opt_out_date = fields.Datetime(string='WhatsApp Opt-out Date', copy=False)
