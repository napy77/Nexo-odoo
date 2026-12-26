import base64
import logging

from odoo import api, fields, models

from odoo.addons.nexo_core.lib.client import NexoError

_logger = logging.getLogger(__name__)

REINTENTA = ('network', 'timeout', 'server', 'auth', 'invalid_response')


class AccountMove(models.Model):
    _inherit = 'account.move'

    nexo_subida_at = fields.Datetime('Subida a NexoB2B', copy=False, readonly=True)
    nexo_subida_error = fields.Char('No se subió a NexoB2B', copy=False, readonly=True)

    def _nexo_orders(self):
        return self.sudo().invoice_line_ids.sale_line_ids.order_id.filtered('nexo_orden_id')

    @api.model
    def _nexo_upload_pending(self):
        moves = self.search([
            ('company_id', '=', self.env.company.id), ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
            ('nexo_subida_at', '=', False), ('nexo_subida_error', '=', False),
            ('invoice_line_ids.sale_line_ids.order_id.nexo_orden_id', '!=', False)], limit=20)
        for move in moves:
            try:
                move._nexo_upload()
            except NexoError as e:
                if e.kind in REINTENTA:
                    _logger.warning("NexoB2B mayorista: no se pudo subir la factura %s: %s", move.name, e.kind)
                    return
                move.nexo_subida_error = e.user_message()

    def _nexo_pdf(self):
        self.ensure_one()
        if self.invoice_pdf_report_id:
            return self._get_invoice_legal_documents('pdf')[0]['content']
        return self.env['ir.actions.report'].sudo()._render_qweb_pdf('account.account_invoices', self.ids)[0]

    def _nexo_upload(self):
        """Sube el PDF a cada orden de la factura; NexoB2B la marca facturada."""
        self.ensure_one()
        service = self.env['nexo.mayorista.service'].with_company(self.company_id)
        nombre = f"{self.name.replace('/', '-')}.pdf"
        for so in self._nexo_orders():
            path = f'/store/mayoristas/me/ordenes/{so.nexo_orden_id}/documentos'
            # Si el intento anterior quedó sin respuesta, puede haber llegado.
            if any(d.get('nombre') == nombre for d in service._call('GET', path).get('documentos') or []):
                continue
            content = base64.b64encode(bytes(self._nexo_pdf())).decode()
            service._call('POST', path, json_body={'nombre': nombre, 'tipo': 'factura',
                                                   'archivo_base64': f'data:application/pdf;base64,{content}'})
            so.message_post(body=self.env._("Factura %s subida a NexoB2B.", self.name))
        self.write({'nexo_subida_at': fields.Datetime.now(), 'nexo_subida_error': False})

    def action_nexo_upload(self):
        """Reintentar: la sube el cron en el próximo minuto."""
        self.write({'nexo_subida_error': False})
