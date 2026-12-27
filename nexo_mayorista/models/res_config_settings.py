from odoo import _, api, fields, models

from .nexo_mayorista_service import KEY, SESSION


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    nexo_mayorista_url = fields.Char('URL de la API de NexoB2B', config_parameter='nexo_mayorista.url')
    nexo_mayorista_publishable_key = fields.Char('Clave publicable de NexoB2B',
                                                 config_parameter='nexo_mayorista.publishable_key')
    nexo_mayorista_show_server = fields.Boolean(compute='_compute_nexo_mayorista_show_server')
    nexo_mayorista_session_status = fields.Char('Sesión del mayorista', compute='_compute_nexo_mayorista_status')
    nexo_mayorista_key_status = fields.Char('Clave del mayorista', compute='_compute_nexo_mayorista_status')
    nexo_mayorista_push = fields.Boolean('Mandar precio y stock a NexoB2B', compute='_compute_nexo_mayorista_push',
                                         store=True, readonly=False)
    nexo_mayorista_ordenes = fields.Boolean('Recibir órdenes de NexoB2B', compute='_compute_nexo_mayorista_ordenes',
                                            store=True, readonly=False)
    nexo_mayorista_warehouse_id = fields.Many2one(
        'stock.warehouse', 'Depósito para NexoB2B', domain="[('company_id', '=', company_id)]",
        compute='_compute_nexo_mayorista_warehouse_id', store=True, readonly=False)
    nexo_mayorista_pricelist_id = fields.Many2one(
        'product.pricelist', 'Lista de precios para NexoB2B', domain="[('company_id', 'in', (False, company_id))]",
        compute='_compute_nexo_mayorista_pricelist_id', store=True, readonly=False)
    nexo_mayorista_margen = fields.Integer('Margen de stock', compute='_compute_nexo_mayorista_margen',
                                           store=True, readonly=False)

    @api.depends_context('uid')
    def _compute_nexo_mayorista_show_server(self):
        """El servidor es siempre el nuestro: se muestra solo en modo desarrollador."""
        self.nexo_mayorista_show_server = self.env.user.has_group('base.group_no_one')

    @api.depends('company_id')
    def _compute_nexo_mayorista_status(self):
        for settings in self:
            status = self.env['nexo.mayorista.service'].with_company(settings.company_id).get_status()
            settings.nexo_mayorista_session_status = status['session_message']
            settings.nexo_mayorista_key_status = status['key_message']

    # Uno por campo: con un compute compartido, dar un valor deja vacíos los demás.
    @api.depends('company_id')
    def _compute_nexo_mayorista_push(self):
        for settings in self:
            settings.nexo_mayorista_push = self.env['nexo.mayorista.service']._push_enabled(settings.company_id)

    @api.depends('company_id')
    def _compute_nexo_mayorista_warehouse_id(self):
        for settings in self:
            settings.nexo_mayorista_warehouse_id = self.env['nexo.mayorista.service']._warehouse(settings.company_id)

    @api.depends('company_id')
    def _compute_nexo_mayorista_pricelist_id(self):
        for settings in self:
            settings.nexo_mayorista_pricelist_id = self.env['nexo.mayorista.service']._pricelist(settings.company_id)

    @api.depends('company_id')
    def _compute_nexo_mayorista_margen(self):
        for settings in self:
            settings.nexo_mayorista_margen = self.env['nexo.mayorista.service']._margin(settings.company_id)

    @api.depends('company_id')
    def _compute_nexo_mayorista_ordenes(self):
        for settings in self:
            settings.nexo_mayorista_ordenes = self.env['nexo.mayorista.service']._orders_enabled(settings.company_id)

    def set_values(self):
        super().set_values()
        service, company = self.env['nexo.mayorista.service'], self.company_id
        service._set('warehouse_id', self.nexo_mayorista_warehouse_id.id, company)
        service._set('pricelist_id', self.nexo_mayorista_pricelist_id.id, company)
        service._set('margen', max(self.nexo_mayorista_margen, 0), company)
        service._set_orders(self.nexo_mayorista_ordenes, company)
        service._set_push(self.nexo_mayorista_push, company)

    def _nexo_mayorista_connect(self, mode, name):
        return {'type': 'ir.actions.act_window', 'name': name, 'res_model': 'nexo.mayorista.connect',
                'view_mode': 'form', 'target': 'new', 'context': {
                    'default_mode': mode, 'default_email': self.env['nexo.token']._get(SESSION).login_email}}

    def action_nexo_mayorista_login(self):
        return self._nexo_mayorista_connect('session', _("Iniciar sesión en NexoB2B"))

    def action_nexo_mayorista_key(self):
        return self._nexo_mayorista_connect('key', _("Cargar la clave de API"))

    def action_nexo_mayorista_logout(self):
        self.env['nexo.token']._clear(SESSION)
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_nexo_mayorista_remove_key(self):
        self.env['nexo.token']._clear(KEY)
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_nexo_mayorista_test(self):
        result = self.env['nexo.mayorista.service'].test_connection()
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'NexoB2B', 'message': result['message'],
            'type': 'success' if result['ok'] else 'danger', 'sticky': not result['ok']}}

    def action_nexo_mayorista_read(self):
        return self.env['nexo.mayorista.presentacion'].action_read_catalog()

    def action_nexo_mayorista_list(self):
        return self.env['ir.actions.act_window']._for_xml_id('nexo_mayorista.nexo_mayorista_presentacion_action')

    def action_nexo_log(self):
        return self.env['ir.actions.act_window']._for_xml_id('nexo_core.nexo_log_action')
