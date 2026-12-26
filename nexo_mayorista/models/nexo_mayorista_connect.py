from odoo import api, fields, models


class NexoMayoristaConnect(models.TransientModel):
    """Ventana para iniciar sesión o cargar la clave.

    La contraseña y la clave no son columnas: se usan en el `inverse`, al
    crear el registro, y no llegan nunca a la tabla (DEC-003).
    """
    _name = 'nexo.mayorista.connect'
    _description = 'Conectar el mayorista con NexoB2B'

    mode = fields.Selection([('session', 'Sesión'), ('key', 'Clave')], required=True, default='session')
    email = fields.Char('Email')
    password = fields.Char('Contraseña', compute='_compute_secret', inverse='_inverse_password')
    api_key = fields.Char('Clave de API', compute='_compute_secret', inverse='_inverse_api_key')

    @api.depends('mode')
    def _compute_secret(self):
        self.password = False
        self.api_key = False

    def _inverse_password(self):
        for wizard in self.filtered(lambda w: w.mode == 'session' and w.password):
            self.env['nexo.mayorista.service'].login((wizard.email or '').strip(), wizard.password)

    def _inverse_api_key(self):
        for wizard in self.filtered(lambda w: w.mode == 'key' and w.api_key):
            self.env['nexo.mayorista.service'].set_key(wizard.api_key)

    def action_done(self):
        return {'type': 'ir.actions.client', 'tag': 'reload'}
