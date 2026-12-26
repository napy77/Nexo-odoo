from odoo import _, fields, models
from odoo.exceptions import UserError

from .nexo_mayorista_presentacion import APROBACION


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    nexo_mayorista_estado = fields.Selection(APROBACION, 'En NexoB2B', compute='_compute_nexo_mayorista_estado')

    def _compute_nexo_mayorista_estado(self):
        records = self.env['nexo.mayorista.presentacion'].sudo().search([
            ('company_id', '=', self.env.company.id), ('state', '=', 'vinculado'), ('en_catalogo', '=', True),
            ('product_id.product_tmpl_id', 'in', self.ids)])
        for tmpl in self:
            estados = set(records.filtered(lambda r: r.product_id.product_tmpl_id == tmpl).mapped('aprobacion'))
            tmpl.nexo_mayorista_estado = next((e for e in ('rechazado', 'pendiente', 'aprobado') if e in estados), False)

    def action_nexo_mayorista_publish(self):
        self.ensure_one()
        if len(self.product_variant_ids) != 1:
            raise UserError(_("El producto tiene variantes: abrí la que querés publicar."))
        return self.product_variant_ids.action_nexo_mayorista_publish()


class ProductProduct(models.Model):
    _inherit = 'product.product'

    def action_nexo_mayorista_publish(self):
        self.ensure_one()
        return self.env['nexo.mayorista.publicar']._open(self)
