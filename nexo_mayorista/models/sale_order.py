"""Órdenes de NexoB2B atendidas desde Odoo (DEC-027).

La orden de NexoB2B y el pedido de venta son lo mismo: los datos de allá van en
el `sale.order`. Contrato (apps/backend/src/api):
- GET  /api/v1/mayorista/ordenes?estado=&desde=   clave; las 200 más nuevas
- GET  /api/v1/mayorista/ordenes/:id              clave; sin `presentacion_id` ni sucursal
- GET  /store/mayoristas/me/ordenes/:id           sesión; completo
- PUT  /store/mayoristas/me/ordenes/:id           sesión; {estado, …} con todos sus efectos
- POST /store/mayoristas/me/ordenes/:id/despachar sesión; crea el seguimiento

El estado NO se cambia con la clave: esa ruta no descuenta stock, no avisa al
comercio ni carga la cuenta corriente.
"""
import json
import logging
import re
import unicodedata
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Command
from odoo.tools import float_compare

from odoo.addons.nexo_core.lib.client import NexoError

from .nexo_mayorista_service import KEY, SESSION

_logger = logging.getLogger(__name__)

ESTADOS = [
    ('cargada', 'Nueva'),
    ('confirmado', 'Confirmada'),
    ('armando', 'En preparación'),
    ('listo', 'Lista'),
    ('en_transporte', 'En camino'),
    ('entregado', 'Entregada'),
    ('devuelto', 'Devuelta al comercio'),
    ('cancelado', 'Cancelada'),
]
CAMINO = ['confirmado', 'armando', 'listo', 'en_transporte', 'entregado']
FINALES = ('entregado', 'cancelado')
VENTANA_DIAS = 30
RESPONSABILIDAD = {
    'responsable inscripto': 'l10n_ar.res_IVARI', 'monotributista': 'l10n_ar.res_RM', 'monotributo': 'l10n_ar.res_RM',
    'responsable monotributo': 'l10n_ar.res_RM', 'exento': 'l10n_ar.res_IVAE', 'iva exento': 'l10n_ar.res_IVAE',
    'consumidor final': 'l10n_ar.res_CF',
}


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _plano(text):
    text = unicodedata.normalize('NFD', (text or '').strip().lower())
    return ''.join(c for c in text if unicodedata.category(c) != 'Mn')


def _firma(items):
    """Lo que cambia si el comercio reenvía la orden con otros renglones."""
    return json.dumps(sorted([i.get('nombre') or '', _num(i.get('cantidad')), _num(i.get('precio_unitario'))]
                             for i in items or []))


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    nexo_orden_id = fields.Char('Id en NexoB2B', copy=False, readonly=True, index='btree_not_null')
    nexo_orden_numero = fields.Char('Orden de NexoB2B', copy=False, readonly=True)
    nexo_orden_estado = fields.Selection(ESTADOS, 'Estado en NexoB2B', copy=False, readonly=True, tracking=True)
    nexo_orden_items = fields.Json(copy=False, readonly=True)
    nexo_orden_firma = fields.Char(copy=False, readonly=True)
    nexo_orden_total = fields.Monetary('Total en NexoB2B', copy=False, readonly=True)
    nexo_medio_pago = fields.Char('Medio de pago', copy=False, readonly=True)
    nexo_transporte = fields.Char('Transporte', copy=False, readonly=True)
    nexo_pagada = fields.Boolean('Pagada', copy=False, readonly=True)
    nexo_mensaje = fields.Char('Mensaje al comercio', copy=False, readonly=True)
    nexo_seguimiento_url = fields.Char('Seguimiento', copy=False, readonly=True)
    nexo_paso_pendiente = fields.Selection(ESTADOS, 'Falta avisar', copy=False, readonly=True,
                                           help="El paso ya se hizo en Odoo y NexoB2B todavía no lo sabe. Se reintenta solo.")
    nexo_error = fields.Char('Problema con NexoB2B', copy=False, readonly=True)
    nexo_sin_vincular = fields.Boolean(compute='_compute_nexo_sin_vincular')

    _nexo_orden_uniq = models.Constraint('unique (nexo_orden_id, company_id)', 'Esa orden de NexoB2B ya está en Odoo.')

    @api.depends('order_line.nexo_item', 'order_line.product_id')
    def _compute_nexo_sin_vincular(self):
        for so in self:
            so.nexo_sin_vincular = any(l.nexo_item and not l.product_id for l in so.order_line)

    # ------------------------------------------------------------------
    # Traer órdenes
    # ------------------------------------------------------------------

    @api.model
    def _nexo_sync(self):
        """Trae lo nuevo y lo que cambió, en la compañía actual. Con la clave:
        anda aunque la sesión esté vencida."""
        service, company = self.env['nexo.mayorista.service'], self.env.company
        limite = fields.Datetime.now() - timedelta(days=VENTANA_DIAS)
        desde = max(fields.Datetime.to_datetime(service._get('ordenes_desde')) or limite, limite)
        resumen = {}
        for params in ({'estado': 'cargada'}, {'desde': desde.isoformat() + 'Z'}):
            data = service._call_key('GET', '/api/v1/mayorista/ordenes', params=params)
            if not isinstance(data.get('ordenes'), list):
                raise NexoError('invalid_response')
            resumen.update({o['id']: o for o in data['ordenes']})
        Orders = self.sudo().with_company(company)
        propias = Orders.search([('company_id', '=', company.id), ('nexo_orden_id', '!=', False),
                                 '|', ('nexo_orden_id', 'in', list(resumen)),
                                 ('nexo_orden_estado', 'not in', FINALES)])
        por_id = {so.nexo_orden_id: so for so in propias}
        cambios = [oid for oid, o in resumen.items() if (
            (oid not in por_id and o.get('estado') not in FINALES + ('devuelto',))
            or (oid in por_id and (por_id[oid].nexo_orden_estado != o.get('estado') or (
                o.get('estado') == 'cargada' and por_id[oid].nexo_orden_firma != _firma(o.get('items'))))))]
        # Las abiertas que ya no entran entre las 200 más nuevas.
        cambios += [oid for oid, so in por_id.items() if oid not in resumen and so.nexo_orden_estado not in FINALES]
        n = 0
        for oid in cambios:
            try:
                with self.env.cr.savepoint():
                    Orders._nexo_upsert(service._orden(oid))
                    n += 1
            except NexoError as e:
                # Una orden con problemas no frena a las demás.
                _logger.warning("NexoB2B mayorista: no se pudo leer la orden %s: %s", oid, e.kind)
                if e.kind in ('auth', 'network', 'timeout'):
                    break
            except UserError:
                _logger.exception("NexoB2B mayorista: no se pudo traer la orden %s", oid)
        return n

    @api.model
    def _nexo_upsert(self, o):
        """Crea o actualiza el pedido de venta con el detalle de la orden."""
        company = self.env.company
        estado = o.get('estado')
        if not o.get('id') or estado not in dict(ESTADOS):
            raise NexoError('invalid_response')
        so = self.search([('company_id', '=', company.id), ('nexo_orden_id', '=', o['id'])], limit=1)
        items = o.get('items') or []
        firma = _firma(items)
        vals = {
            'nexo_orden_estado': estado, 'nexo_orden_total': _num(o.get('total')),
            'nexo_medio_pago': o.get('medio_pago_nombre') or False, 'nexo_transporte': o.get('transporte_nombre') or False,
            'nexo_pagada': bool(o.get('is_pagada')), 'nexo_mensaje': o.get('mensaje_mayorista') or False,
        }
        contenido = {'nexo_orden_firma': firma, 'nexo_orden_items': {
            'items': items, 'medio': _num(o.get('costo_medio_pago')), 'transporte': _num(o.get('costo_transporte')),
            'descuento': _num(o.get('monto_descuento'))}}
        old = so.nexo_orden_estado
        if not so:
            partner, envio = self._nexo_partner(o)
            service = self.env['nexo.mayorista.service']
            pricelist = service._pricelist()
            so = self.create({
                **vals, **contenido, 'nexo_orden_id': o['id'], 'nexo_orden_numero': o.get('numero'),
                'company_id': company.id, 'partner_id': partner.id, 'partner_shipping_id': envio.id,
                'client_order_ref': o.get('numero'), 'origin': f"NexoB2B {o.get('numero') or ''}".strip(),
                'note': o.get('notas') or False, 'warehouse_id': service._warehouse().id, 'user_id': False,
                'pricelist_id': pricelist.id if pricelist.currency_id == company.currency_id else False,
                # La firma y el pago en línea de Odoo no van: el pedido ya se cerró en NexoB2B.
                'require_signature': False,
            })
            so._nexo_fill()
            so._nexo_activity(_("Orden nueva de NexoB2B"), _("%(c)s, por %(t)s", c=partner.name, t=so.currency_id.format(so.nexo_orden_total)))
        else:
            cambio = so.nexo_orden_firma != firma
            so.write({**vals, **(contenido if cambio else {})})
            if cambio and so.state in ('draft', 'sent'):
                so._nexo_fill()
                so.message_post(body=_("El comercio cambió la orden en NexoB2B: se rearmaron los renglones."))
            elif cambio:
                so._nexo_activity(_("Cambió la orden en NexoB2B"), _("El pedido ya estaba confirmado y no se tocó."))
        if estado != old:
            so._nexo_apply(old)
        return so

    @api.model
    def _nexo_partner(self, o):
        """(cliente, dirección de entrega). Por el id del comercio, después por
        CUIT; si no está, se crea."""
        c = o.get('comercio') if isinstance(o.get('comercio'), dict) else {
            k: o.get(f'comercio_{k}') for k in ('id', 'nombre', 'cuit', 'email', 'telefono', 'direccion', 'ciudad',
                                                'provincia', 'condicion_fiscal')}
        Partner = self.env['res.partner'].sudo()
        propios = [('company_id', 'in', [False, self.env.company.id]), ('parent_id', '=', False)]
        cuit = re.sub(r'\D', '', c.get('cuit') or '')
        partner = c.get('id') and Partner.search([('nexo_comercio_id', '=', c['id'])] + propios, limit=1) or Partner
        if not partner and len(cuit) == 11:
            partner = Partner.search([('vat', 'in', [cuit, f'{cuit[:2]}-{cuit[2:10]}-{cuit[10]}', f'AR{cuit}'])] + propios,
                                     limit=1)
            if partner and c.get('id') and not partner.nexo_comercio_id:
                partner.nexo_comercio_id = c['id']
        if not partner:
            country = self.env.ref('base.ar')
            provincia = _plano(c.get('provincia'))
            vals = {
                'name': c.get('nombre') or c.get('email') or _("Comercio de NexoB2B"), 'is_company': True,
                'nexo_comercio_id': c.get('id') or False, 'email': c.get('email'), 'phone': c.get('telefono'),
                'street': c.get('direccion'), 'city': c.get('ciudad'), 'country_id': country.id,
                'state_id': next((s.id for s in country.state_ids if provincia and _plano(s.name) == provincia), False),
            }
            resp = RESPONSABILIDAD.get(_plano(c.get('condicion_fiscal')))
            if resp and 'l10n_ar_afip_responsibility_type_id' in Partner._fields:
                vals['l10n_ar_afip_responsibility_type_id'] = self.env.ref(resp).id
            try:
                with self.env.cr.savepoint():
                    partner = Partner.create({**vals, 'vat': cuit or False})
            except ValidationError:
                partner = Partner.create(vals)
                partner.message_post(body=_("El CUIT que tiene en NexoB2B (%s) no es válido: cargalo a mano.", c.get('cuit')))
        envio = partner
        if o.get('sucursal_nombre'):
            envio = partner.child_ids.filtered(lambda p: p.type == 'delivery' and p.name == o['sucursal_nombre'])[:1]
            if not envio:
                envio = Partner.create({'parent_id': partner.id, 'type': 'delivery', 'name': o['sucursal_nombre'],
                                        'street': o.get('sucursal_direccion') or partner.street,
                                        'country_id': partner.country_id.id})
        return partner, envio

    # ------------------------------------------------------------------
    # Renglones
    # ------------------------------------------------------------------

    def _nexo_find(self, item):
        """La presentación vinculada de un renglón. Un pedido reenviado llega
        sin `presentacion_id`: se busca por SKU, o por EAN y nombre."""
        Pres = self.env['nexo.mayorista.presentacion'].sudo()
        base = [('company_id', '=', self.company_id.id)]
        found = Pres
        if item.get('presentacion_id'):
            found = Pres.search(base + [('mp_id', '=', item['presentacion_id'])])
        if not found and item.get('sku'):
            found = Pres.search(base + [('sku', '=', item['sku'])])
        if not found and item.get('ean'):
            found = Pres.search(base + ['|', ('ean', '=', item['ean']), ('ean_propio', '=', item['ean'])])
            if len(found) > 1:
                found = found.filtered(lambda p: p.presentacion == item.get('unidad'))
        return found if len(found) == 1 and found.state == 'vinculado' and found.product_id else Pres

    def _nexo_fill(self):
        """Arma los renglones con el precio de la orden, que es sin IVA. Lo que
        no está vinculado entra sin producto y no deja confirmar."""
        self.ensure_one()
        data = self.nexo_orden_items or {}
        Line = self.env['sale.order.line']
        self.order_line.unlink()
        for n, item in enumerate(data.get('items') or [], 1):
            cantidad, precio = _num(item.get('cantidad')), _num(item.get('precio_unitario'))
            pres = self._nexo_find(item)
            product, vals = pres.product_id, {'uom': self.env.ref('uom.product_uom_unit')}
            if product:
                # Con el empaque cargado se vende «1 caja»; si no, tantas unidades.
                empaque = pres._packaging(product)
                vals['uom'] = empaque or product.uom_id
                if not empaque:
                    cantidad, precio = cantidad * pres.factor, precio / pres.factor
            line = Line.create({
                'order_id': self.id, 'sequence': n, 'product_id': product.id, 'name': item.get('nombre') or '—',
                'product_uom_id': vals['uom'].id, 'product_uom_qty': cantidad, 'nexo_item': n, 'nexo_cantidad': cantidad,
            })
            line.write({'price_unit': self._nexo_price(line, precio), 'discount': 0})
        extras = ((_("Costo del medio de pago (%s)", self.nexo_medio_pago or '—'), data.get('medio')),
                  (_("Costo de transporte (%s)", self.nexo_transporte or '—'), data.get('transporte')),
                  (_("Descuento de NexoB2B"), -(data.get('descuento') or 0)))
        for name, importe in extras:
            if importe:
                Line.create({'order_id': self.id, 'sequence': 900, 'name': name, 'product_uom_qty': 1,
                             'product_id': self.env.ref('nexo_mayorista.product_ajuste').id}).write(
                    {'price_unit': importe, 'discount': 0, 'tax_ids': [Command.clear()]})
        self.nexo_error = _("Hay renglones sin vincular: vinculá la presentación y tocá «Volver a vincular»") \
            if self.nexo_sin_vincular else False
        if not self.nexo_sin_vincular and abs(self.amount_total - self.nexo_orden_total) > 1:
            self.message_post(body=_(
                "El total en Odoo (%(o)s) no es igual al de NexoB2B (%(n)s). Revisá los impuestos de los productos.",
                o=self.amount_total, n=self.nexo_orden_total))

    @api.model
    def _nexo_price(self, line, neto):
        """Precio sin IVA → precio de la línea, según si su impuesto lo incluye."""
        incluidos = line.tax_ids.filtered(lambda t: t.price_include and t.amount_type == 'percent')
        return neto * (1 + sum(incluidos.mapped('amount')) / 100)

    # ------------------------------------------------------------------
    # Cambios que llegan de NexoB2B
    # ------------------------------------------------------------------

    def _nexo_delivered(self):
        return any(p.state == 'done' for p in self._nexo_pickings())

    def _nexo_pickings(self):
        return self.sudo().picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing' and p.state != 'cancel')

    def _nexo_apply(self, old):
        """Lleva el pedido de venta al estado que dice NexoB2B."""
        self.ensure_one()
        so, estado = self.with_context(nexo_sync=True), self.nexo_orden_estado
        if so.nexo_paso_pendiente and estado in CAMINO and CAMINO.index(estado) >= CAMINO.index(so.nexo_paso_pendiente):
            so.write({'nexo_paso_pendiente': False, 'nexo_error': False})
        if estado in CAMINO and so.state in ('draft', 'sent'):
            try:
                with self.env.cr.savepoint():
                    so.action_confirm()
            except UserError as e:
                so.nexo_error = str(e)
                so._nexo_activity(_("Confirmada en NexoB2B, sin confirmar en Odoo"), str(e))
        if estado in ('en_transporte', 'entregado') and not so._nexo_delivered():
            so._nexo_activity(_("Salió según NexoB2B, sin entregar en Odoo"),
                              _("Validá la entrega para que baje el stock."))
        if estado == 'cancelado':
            so.write({'nexo_paso_pendiente': False, 'nexo_error': False})
        if estado == 'cancelado' and so.state != 'cancel':
            if so._nexo_delivered():
                so._nexo_activity(_("Cancelada en NexoB2B, entregada en Odoo"), _("Revisá el stock y la factura."))
            else:
                so._action_cancel()

    def _nexo_activity(self, summary, note):
        token = self.env['nexo.token']._get(KEY, self.company_id)
        user = self.user_id or token.create_uid
        self.activity_schedule('mail.mail_activity_data_todo', summary=summary, note=note, user_id=user.id)

    # ------------------------------------------------------------------
    # Pasos que se hacen en Odoo
    # ------------------------------------------------------------------

    def _nexo_put(self, estado, **vals):
        self.ensure_one()
        service = self.env['nexo.mayorista.service'].with_company(self.company_id)
        try:
            service._call('PUT', f'/store/mayoristas/me/ordenes/{self.nexo_orden_id}', json_body={'estado': estado, **vals})
        except NexoError as e:
            # Un intento anterior sin respuesta pudo haber llegado.
            if e.status != 400 or service._orden(self.nexo_orden_id, session_only=True).get('estado') != estado:
                raise
        self.sudo().write({'nexo_orden_estado': estado})

    def _nexo_put_or_raise(self, estado, **vals):
        """Va último en la operación de Odoo: si NexoB2B lo rechaza, se deshace
        todo y los dos quedan como estaban."""
        try:
            self._nexo_put(estado, **vals)
        except NexoError as e:
            detalle = (e.data or {}).get('detalle')
            texto = e.user_message()
            if isinstance(detalle, list):
                texto += "\n\n" + "\n".join(f"• {d}" for d in detalle)
            raise UserError(texto) from e
        self.sudo().write({'nexo_error': False})

    def _nexo_de_a_una(self):
        """Si la segunda falla, Odoo deshace las dos y NexoB2B ya cambió la
        primera."""
        ordenes = self.filtered('nexo_orden_id')
        if len(ordenes) > 1:
            raise UserError(_("Las órdenes de NexoB2B se confirman y se cancelan de a una."))
        return ordenes

    def _confirmation_error_message(self):
        error = super()._confirmation_error_message()
        if error or not self.nexo_orden_id:
            return error
        if self.nexo_sin_vincular:
            return _("%s tiene renglones sin vincular. Vinculá la presentación en Productos → Presentaciones en NexoB2B "
                     "y tocá «Volver a vincular».", self.nexo_orden_numero)
        if self.env.context.get('nexo_sync'):
            return False
        if self.nexo_orden_estado != 'cargada':
            return _("%(n)s está «%(e)s» en NexoB2B: no se puede confirmar.", n=self.nexo_orden_numero,
                     e=dict(ESTADOS).get(self.nexo_orden_estado))
        lineas = self.order_line.filtered('nexo_item')
        if len(lineas) != len((self.nexo_orden_items or {}).get('items') or []) or any(
                float_compare(l.product_uom_qty, l.nexo_cantidad, precision_digits=2) for l in lineas):
            return _("Las cantidades no son las de la orden de NexoB2B, que no acepta cambios. Tocá «Volver a vincular» "
                     "para recuperarlas, o «Devolver» para que el comercio la corrija.")
        return False

    def action_confirm(self):
        sync = self.env.context.get('nexo_sync')
        orden = self.browse() if sync else self._nexo_de_a_una()
        res = super().action_confirm()
        if orden:
            orden._nexo_put_or_raise('confirmado')
        return res

    def _action_cancel(self):
        sync = self.env.context.get('nexo_sync')
        orden = self.browse() if sync else self._nexo_de_a_una()
        res = super()._action_cancel()
        if orden and orden.nexo_orden_estado != 'cancelado':
            for so in orden:
                if so.nexo_orden_estado not in ('cargada', 'confirmado', 'devuelto'):
                    raise UserError(_("%s ya está en preparación: NexoB2B no deja cancelarla.", so.nexo_orden_numero))
                so._nexo_put_or_raise('cancelado')
        return res

    def action_draft(self):
        cerradas = self.filtered(lambda s: s.nexo_orden_estado == 'cancelado')
        if cerradas:
            raise UserError(_("%s está cancelada en NexoB2B y no se puede reabrir.", cerradas[0].nexo_orden_numero))
        return super().action_draft()

    def _nexo_avanzar(self, destino):
        """Avisa un paso que ya pasó en Odoo. Si no se puede (sesión vencida,
        sin internet), queda pendiente y lo reintenta el cron: no se frena una
        entrega que ya está saliendo."""
        for so in self.sudo():
            so.nexo_paso_pendiente = destino
            try:
                so._nexo_walk(destino)
                so.write({'nexo_paso_pendiente': False, 'nexo_error': False})
            except NexoError as e:
                so.nexo_error = e.user_message()

    def _nexo_walk(self, destino):
        """NexoB2B no deja saltear estados: hace los que falten."""
        self.ensure_one()
        service = self.env['nexo.mayorista.service'].with_company(self.company_id)
        pickings = self._nexo_pickings()
        retira = any(pickings.mapped('nexo_retira'))
        estado = service._orden(self.nexo_orden_id, session_only=True).get('estado')
        if estado not in CAMINO:
            raise NexoError('client', message=_("La orden está «%s» en NexoB2B.", dict(ESTADOS).get(estado, estado)))
        camino = [e for e in CAMINO if not (retira and e == 'en_transporte' and estado != e)]
        self.nexo_orden_estado = estado
        for paso in camino[camino.index(estado) + 1:camino.index(destino) + 1 if destino in camino else None]:
            vals = {}
            if paso == 'listo':
                vals = {'cantidad_bultos': sum(pickings.mapped('nexo_bultos')) or 1,
                        'peso_kg': round(sum(pickings.mapped('shipping_weight')), 2) or None}
            elif paso == 'en_transporte':
                vals = {'numero_guia': ", ".join(g for g in pickings.mapped('nexo_guia') if g) or None}
            self._nexo_put(paso, **vals)
        if self.nexo_orden_estado == 'en_transporte' and not self.nexo_seguimiento_url:
            data = service._call('POST', f'/store/mayoristas/me/ordenes/{self.nexo_orden_id}/despachar', json_body={})
            self.nexo_seguimiento_url = (data.get('envio') or {}).get('tracking_url')

    # ------------------------------------------------------------------
    # Botones
    # ------------------------------------------------------------------

    def action_nexo_refresh(self):
        for so in self.filtered('nexo_orden_id'):
            service = self.env['nexo.mayorista.service'].with_company(so.company_id)
            try:
                so.sudo().with_company(so.company_id)._nexo_upsert(service._orden(so.nexo_orden_id))
            except NexoError as e:
                raise UserError(e.user_message()) from e
            if so.nexo_paso_pendiente:
                so._nexo_avanzar(so.nexo_paso_pendiente)

    def action_nexo_relink(self):
        for so in self.filtered(lambda s: s.nexo_orden_id and s.state in ('draft', 'sent')):
            so._nexo_fill()

    def action_nexo_return(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'name': _("Devolver al comercio"), 'view_mode': 'form', 'target': 'new',
                'res_model': 'nexo.mayorista.devolver', 'context': {'default_order_id': self.id}}

    def action_nexo_delivered(self):
        for so in self.filtered('nexo_orden_id'):
            if so.nexo_orden_estado != 'en_transporte':
                raise UserError(_("Solo se marca entregada una orden en camino."))
            so._nexo_avanzar('entregado')

    # ------------------------------------------------------------------
    # Cron
    # ------------------------------------------------------------------

    @api.model
    def _nexo_cron(self):
        """Cada minuto: órdenes, pasos pendientes y facturas."""
        for company in self.env['nexo.token'].sudo().search([('service', '=', KEY)]).company_id:
            this = self.with_company(company)
            if not this.env['nexo.mayorista.service']._orders_enabled():
                continue
            try:
                with self.env.cr.savepoint():
                    this._nexo_sync()
            except NexoError as e:
                _logger.warning("NexoB2B mayorista (%s): no se pudieron traer las órdenes: %s", company.name, e.kind)
            if not this.env['nexo.token']._valid_token(SESSION):
                continue
            for so in this.search([('company_id', '=', company.id), ('nexo_paso_pendiente', '!=', False)]):
                so._nexo_avanzar(so.nexo_paso_pendiente)
            this.env['account.move']._nexo_upload_pending()

    @api.model
    def _nexo_cron_daily(self):
        """Repaso completo del stock y aviso de sesión por vencer."""
        for company in self.env['nexo.token'].sudo().search([('service', '=', KEY)]).company_id:
            this = self.with_company(company)
            service = this.env['nexo.mayorista.service']
            if not service._orders_enabled():
                continue
            # Una orden confirmada allá y no acá ya bajó el stock de NexoB2B:
            # mandar el de Odoo lo repondría.
            trabadas = this.search_count([('company_id', '=', company.id), ('state', 'in', ('draft', 'sent')),
                                          ('nexo_orden_estado', 'in', CAMINO[:-1])], limit=1)
            if service._push_enabled() and not trabadas:
                this.env['nexo.mayorista.presentacion'].search([('company_id', '=', company.id)])._reset_sent()
            session = this.env['nexo.token']._get(SESSION)
            if not session or (session.expires_at and session.expires_at < fields.Datetime.now() + timedelta(days=1)):
                partner = company.partner_id
                summary = _("Iniciar sesión en NexoB2B")
                if not partner.activity_ids.filtered(lambda a: a.summary == summary):
                    partner.activity_schedule(
                        'mail.mail_activity_data_todo', summary=summary, user_id=this.env['nexo.token']._get(KEY).create_uid.id,
                        note=_("La sesión del mayorista venció o vence en un día. Sin ella no se confirman ni se despachan "
                               "órdenes. Ajustes → Mayorista NexoB2B."))


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    nexo_item = fields.Integer('Renglón en NexoB2B', copy=False, readonly=True)
    nexo_cantidad = fields.Float('Cantidad en NexoB2B', copy=False, readonly=True)


class ResPartner(models.Model):
    _inherit = 'res.partner'

    nexo_comercio_id = fields.Char('Comercio en NexoB2B', copy=False, readonly=True, index='btree_not_null')
