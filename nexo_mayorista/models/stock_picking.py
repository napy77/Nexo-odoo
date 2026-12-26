from odoo import _, fields, models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    nexo_orden_estado = fields.Selection(related='sale_id.nexo_orden_estado', string='Estado en NexoB2B')
    nexo_bultos = fields.Integer('Bultos', copy=False)
    nexo_guia = fields.Char('Número de guía', copy=False)
    nexo_retira = fields.Boolean('Retira en el local', copy=False,
                                 help="Al validar, la orden pasa de «Lista» a «Entregada» sin transporte.")

    def _nexo_check_bultos(self):
        for picking in self:
            if picking.nexo_bultos <= 0 and picking.nexo_orden_estado in ('confirmado', 'armando'):
                raise UserError(_("Indicá la cantidad de bultos: NexoB2B se la avisa al comercio."))

    def action_nexo_preparing(self):
        self.sudo().sale_id._nexo_avanzar('armando')

    def action_nexo_ready(self):
        self._nexo_check_bultos()
        self.sudo().sale_id._nexo_avanzar('listo')

    def button_validate(self):
        self.filtered(lambda p: p.picking_type_code == 'outgoing' and p.sudo().sale_id.nexo_orden_id)._nexo_check_bultos()
        return super().button_validate()

    def _action_done(self):
        res = super()._action_done()
        for so in self.filtered(lambda p: p.picking_type_code == 'outgoing').sudo().sale_id.filtered('nexo_orden_id'):
            pickings = so._nexo_pickings()
            # NexoB2B no tiene entregas parciales: se avisa cuando sale todo.
            if all(p.state == 'done' for p in pickings):
                so._nexo_avanzar('entregado' if any(pickings.mapped('nexo_retira')) else 'en_transporte')
        return res
