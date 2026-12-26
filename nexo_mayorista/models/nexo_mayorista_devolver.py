from odoo import fields, models


class NexoMayoristaDevolver(models.TransientModel):
    _name = 'nexo.mayorista.devolver'
    _description = 'Devolver una orden de NexoB2B al comercio'

    order_id = fields.Many2one('sale.order', required=True, ondelete='cascade')
    mensaje = fields.Text('Mensaje para el comercio', required=True)

    def action_return(self):
        self.ensure_one()
        self.order_id.sudo().nexo_mensaje = self.mensaje
        self.order_id._nexo_put_or_raise('devuelto', mensaje_mayorista=self.mensaje)
        return {'type': 'ir.actions.act_window_close'}
