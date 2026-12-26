from odoo import api, models

from .nexo_mayorista_service import SESSION


class NexoLog(models.Model):
    _inherit = 'nexo.log'

    @api.model
    def _diagnostic_sections(self):
        sections = super()._diagnostic_sections()
        service = self.env['nexo.mayorista.service']
        status = service.get_status()
        Presentacion = self.env['nexo.mayorista.presentacion'].sudo()
        company = ('company_id', '=', self.env.company.id)
        sections[SESSION] = {
            'url': service._server()[0],
            'sesion': status['session_message'],
            'clave': '***' if status['key'] else None,
            'manda_precio_y_stock': service._push_enabled(),
            'recibe_ordenes': service._orders_enabled(),
            'deposito': service._warehouse().display_name,
            'lista_de_precios': service._pricelist().display_name or None,
            'presentaciones': {s: Presentacion.search_count([company, ('state', '=', s)])
                               for s in ('sin_producto', 'propuesto', 'vinculado', 'ignorado')},
            'con_aviso': Presentacion.search_count([company, ('error', '!=', False)]),
            'prueba_conexion': service.test_connection() if status['session'] or status['key'] else None,
        }
        return sections
