{
    'name': 'WhatsApp Business Connector (Meta Cloud API & Taqnyat)',
    'version': '17.0.3.0.3',
    'summary': 'Send and receive WhatsApp messages from Odoo Discuss through '
               'the official Meta WhatsApp Cloud API or Taqnyat',
    'description': """
WhatsApp Business Connector
===========================
* Connect one or more WhatsApp Business numbers (Meta Cloud API or Taqnyat).
* Receive customer messages as Discuss conversations.
* Reply from Discuss inside the 24-hour customer service window.
* WhatsApp templates: create and submit for approval, sync status, map variables
  to document fields, text / image / video / document (PDF report) headers, buttons.
* Send templates from any document (Action > Send WhatsApp), one or many at once.
* Images, videos, audio and documents in both directions inside Discuss.
* "Send WhatsApp" action for Automation Rules and server actions.
* Opt-out / opt-in by keyword (STOP, إيقاف...): marketing templates are skipped.
* Delivery and read statuses, failure reasons and a full message log.
* English and Arabic.
""",
    'category': 'Discuss',
    'author': 'ProSys Technology',
    'website': 'https://www.prosys-sa.com',
    'support': 'support@prosys-sa.com',
    'license': 'OPL-1',
    'depends': ['mail'],
    'external_dependencies': {'python': ['requests']},
    'data': [
        'security/ps_wa_security.xml',
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/ps_wa_account_views.xml',
        'views/ps_wa_template_views.xml',
        'wizard/ps_wa_composer_views.xml',
        'views/ps_wa_message_views.xml',
        'views/ps_wa_webhook_event_views.xml',
        'views/discuss_channel_views.xml',
        'views/inherited_views.xml',
        'views/menus.xml',
    ],
    'images': ['static/description/icon.png'],
    'application': True,
    'installable': True,
}
