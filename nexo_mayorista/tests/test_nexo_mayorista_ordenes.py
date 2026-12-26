"""Órdenes contra un NexoB2B simulado, con las transiciones y los efectos de
api/store/mayoristas/me/ordenes/[id]/route.ts."""
import copy
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.nexo_core.lib.client import NexoError

from .test_nexo_mayorista import KEY, SESSION, VINO, YERBA, FakeNexoB2b, MayoristaCase

TRANSICIONES = {
    'cargada': ['confirmado', 'devuelto', 'cancelado'], 'confirmado': ['armando', 'cancelado'], 'armando': ['listo'],
    'listo': ['en_transporte', 'entregado'], 'en_transporte': ['entregado'], 'devuelto': ['cancelado'],
    'entregado': [], 'cancelado': [],
}


def item(nombre, mp, cantidad, precio, iva=21, **kw):
    neto = cantidad * precio
    return {'nombre': nombre, 'presentacion_id': mp, 'sku': None, 'ean': None, 'unidad': 'Unidad', 'cantidad': cantidad,
            'precio_unitario': precio, 'alicuota_iva': iva, 'subtotal': neto * (1 + iva / 100), **kw}


class FakeOrdenes(FakeNexoB2b):

    def __init__(self):
        super().__init__()
        self.ordenes, self.docs, self.sin_stock, self.rota = {}, {}, False, None

    def add(self, oid='o1', items=None, **kw):
        items = items or [item('Yerba 1 kg', 'mp1', 2, 1000, ean=YERBA), item('Yerba x12', 'mp2', 1, 11000)]
        self.ordenes[oid] = {
            'id': oid, 'numero': f'ORD-{oid}', 'estado': 'cargada', 'created_at': '2099-01-01', 'notas': 'Por la mañana',
            'items': items, 'total': sum(i['subtotal'] for i in items), 'costo_medio_pago': 0, 'costo_transporte': 0,
            'monto_descuento': 0, 'medio_pago_nombre': 'Transferencia', 'transporte_nombre': 'Propio', 'is_pagada': False,
            'comercio': {'id': 'com_1', 'nombre': 'Kiosco Prueba', 'cuit': '30-50001091-2', 'email': 'k@k.test',
                         'telefono': '11', 'direccion': 'Calle 1', 'ciudad': 'Rosario', 'provincia': 'Santa Fe',
                         'condicion_fiscal': 'Responsable Inscripto'}, **kw}
        return self.ordenes[oid]

    def __call__(self, client, method, path, params=None, json_body=None, auth=True):
        if '/ordenes' not in path:
            return super().__call__(client, method, path, params, json_body, auth)
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(json_body)))
        if self.fail:
            raise NexoError(self.fail)
        clave = path.startswith('/api/v1/')
        if client.token != (KEY if clave else 'sesion'):
            raise NexoError('auth', status=401)
        resto = path.split('/ordenes')[1].strip('/').split('/')
        if not resto[0]:
            estado = (params or {}).get('estado')
            return {'ordenes': [copy.deepcopy(o) for o in self.ordenes.values() if not estado or o['estado'] == estado]}
        if resto[0] == self.rota:
            raise NexoError('server', status=500)
        orden = self.ordenes[resto[0]]
        if resto[1:] == ['documentos']:
            docs = self.docs.setdefault(orden['id'], [])
            if method == 'POST':
                docs.append(json_body)
            return {'documentos': docs}
        if resto[1:] == ['despachar']:
            assert orden['estado'] == 'en_transporte'
            return {'envio': {'tracking_url': 'https://nexob2b.test/seguimiento/x'}}
        if method == 'PUT':
            assert not clave, "El estado nunca se cambia con la clave"
            estado = json_body['estado']
            if estado not in TRANSICIONES[orden['estado']]:
                raise NexoError('client', status=400, detail='No se puede pasar')
            if estado == 'confirmado' and self.sin_stock:
                raise NexoError('client', status=400, detail='Stock insuficiente', data={'detalle': ['Yerba (disponible: 1)']})
            if estado == 'listo':
                assert json_body['cantidad_bultos']
            orden.update(json_body)
            return {'orden': orden}
        o = copy.deepcopy(orden)
        if clave:
            o.update({f'comercio_{k}': v for k, v in o.pop('comercio').items()})
            for i in o['items']:
                i.pop('presentacion_id')
        return {'orden': o}

    def pasos(self):
        return [b['estado'] for m, p, _q, b in self.calls if m == 'PUT' and '/ordenes/' in p]


@tagged('post_install', '-at_install')
class TestNexoMayoristaOrdenes(MayoristaCase):
    fake_class = FakeOrdenes

    def setUp(self):
        super().setUp()
        self.SO = self.env['sale.order']
        self._connect(push=False)
        (self._p('mp1') | self._p('mp2')).write({'state': 'vinculado'})
        self._inventory(self.yerba, 100)
        self.service._set_orders(True)

    def _traer(self, oid='o1', **kw):
        self.fake.add(oid, **kw)
        self.SO._nexo_sync()
        return self._so(oid)

    def _so(self, oid='o1'):
        return self.SO.search([('nexo_orden_id', '=', oid)])

    def _entregar(self, so, **vals):
        picking = so.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        picking.write({'nexo_bultos': 2, **vals})
        picking.button_validate()
        return picking

    def test_order_becomes_quotation(self):
        so = self._traer()
        self.assertEqual((so.state, so.nexo_orden_estado, so.nexo_orden_numero), ('draft', 'cargada', 'ORD-o1'))
        self.assertEqual(so.order_line.mapped('product_uom_qty'), [2, 12], "La caja sin empaque entra en unidades")
        self.assertAlmostEqual(so.amount_total, 15730, delta=0.5)
        self.assertEqual((so.partner_id.name, so.partner_id.state_id.name), ('Kiosco Prueba', 'Santa Fe'))
        self.assertEqual(len(so.activity_ids), 1)
        self.SO._nexo_sync()
        self.assertEqual(len(self._so()), 1)
        otra = self._traer('o2')
        self.assertEqual(otra.partner_id, so.partner_id)

    def test_partner_by_cuit_and_branch(self):
        partner = self.env['res.partner'].create({'name': 'Ya estaba', 'vat': '30500010912', 'country_id': self.env.ref('base.ar').id})
        so = self._traer(sucursal_nombre='Centro', sucursal_direccion='San Martín 5')
        self.assertEqual(so.partner_id, partner)
        self.assertEqual((so.partner_shipping_id.parent_id, so.partner_shipping_id.street), (partner, 'San Martín 5'))

    def test_invalid_cuit_does_not_stop_order(self):
        comercio = dict(self.fake.add('x')['comercio'], id='com_9', cuit='30-11111111-1')
        self.fake.ordenes.clear()
        self.assertTrue(self._traer(comercio=comercio).partner_id)

    def test_packaging_costs_and_discount(self):
        pack = self.env['uom.uom'].create({'name': 'Caja x12 prueba', 'relative_factor': 12,
                                           'relative_uom_id': self.yerba.uom_id.id})
        self.yerba.uom_ids = pack
        so = self._traer(costo_transporte=500, monto_descuento=200, total=15730 + 300)
        self.assertEqual((so.order_line[1].product_uom_id, so.order_line[1].product_uom_qty), (pack, 1))
        self.assertAlmostEqual(so.amount_total, 16030, delta=0.5)

    def test_unlinked_line_blocks_until_linked(self):
        so = self._traer(items=[item('Vino', 'mp3', 1, 500, iva=0, ean=VINO)])
        self.assertTrue(so.nexo_sin_vincular and so.nexo_error)
        with self.assertRaises(UserError):
            so.action_confirm()
        self._p('mp3').write({'state': 'vinculado'})
        so.action_nexo_relink()
        self.assertFalse(so.nexo_sin_vincular or so.nexo_error)
        self.assertEqual(so.order_line.product_id, self.vino)

    def test_confirm_reserves_and_offers_less(self):
        so = self._traer()
        so.action_confirm()
        self.assertEqual((so.state, so.nexo_orden_estado, self.fake.pasos()), ('sale', 'confirmado', ['confirmado']))
        self.assertEqual(self._p('mp1')._odoo_values()[self._p('mp1').id][1], 86)

    def test_no_stock_in_nexob2b_leaves_quotation(self):
        so = self._traer()
        self.fake.sin_stock = True
        with self.assertRaisesRegex(UserError, 'disponible: 1'), self.env.cr.savepoint():
            so.action_confirm()
        so.invalidate_recordset()
        self.assertEqual((so.state, so.nexo_orden_estado), ('draft', 'cargada'))

    def test_confirm_retry_after_lost_answer(self):
        so = self._traer()
        self.fake.ordenes['o1']['estado'] = 'confirmado'
        so.action_confirm()
        self.assertEqual((so.state, so.nexo_orden_estado), ('sale', 'confirmado'))

    def test_changed_quantity_and_several_at_once_are_refused(self):
        so = self._traer()
        so |= self._traer('o2')
        with self.assertRaises(UserError):
            so.action_confirm()
        so[0].order_line[0].product_uom_qty = 1
        with self.assertRaises(UserError):
            so[0].action_confirm()
        self.assertFalse(self.fake.pasos())

    def test_return_and_resend(self):
        so = self._traer()
        self.env['nexo.mayorista.devolver'].create({'order_id': so.id, 'mensaje': 'Tengo 1'}).action_return()
        self.assertEqual((so.nexo_orden_estado, self.fake.ordenes['o1']['mensaje_mayorista']), ('devuelto', 'Tengo 1'))
        with self.assertRaises(UserError):
            so.action_confirm()
        # El reenvío pierde el presentacion_id.
        self.fake.ordenes['o1'].update(estado='cargada', items=[item('Yerba 1 kg', None, 1, 1000, ean=YERBA)], total=1210)
        self.SO._nexo_sync()
        self.assertEqual((so.nexo_orden_estado, so.order_line.product_id, so.order_line.product_uom_qty),
                         ('cargada', self.yerba, 1))

    def test_delivery_walks_every_state(self):
        so = self._traer()
        so.action_confirm()
        with self.assertRaises(UserError):
            so.picking_ids.button_validate()
        so.picking_ids.action_nexo_preparing()
        self._entregar(so, nexo_guia='G-7')
        self.assertEqual(self.fake.pasos(), ['confirmado', 'armando', 'listo', 'en_transporte'])
        self.assertEqual((self.fake.ordenes['o1']['cantidad_bultos'], self.fake.ordenes['o1']['numero_guia']), (2, 'G-7'))
        self.assertTrue(so.nexo_seguimiento_url)
        so.action_nexo_delivered()
        self.assertEqual(so.nexo_orden_estado, 'entregado')

    def test_pickup_skips_transport(self):
        so = self._traer()
        so.action_confirm()
        self._entregar(so, nexo_retira=True)
        self.assertEqual(self.fake.pasos(), ['confirmado', 'armando', 'listo', 'entregado'])

    def test_delivery_without_session_is_retried(self):
        so = self._traer()
        so.action_confirm()
        self.env['nexo.token']._get(SESSION).write({'expires_at': '2020-01-01'})
        self.assertEqual(self._entregar(so).state, 'done', "La mercadería sale igual")
        self.assertTrue(so.nexo_paso_pendiente == 'en_transporte' and so.nexo_error)
        self.SO._nexo_cron()
        self.assertEqual(so.nexo_orden_estado, 'confirmado')
        self.env['nexo.token']._get(SESSION).write({'expires_at': False})
        self.SO._nexo_cron()
        self.assertEqual((so.nexo_orden_estado, so.nexo_paso_pendiente, so.nexo_error), ('en_transporte', False, False))

    def test_partial_delivery_waits_for_the_rest(self):
        so = self._traer()
        so.action_confirm()
        picking = so.picking_ids
        picking.nexo_bultos = 1
        picking.move_ids[0].quantity = 1
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(so.nexo_orden_estado, 'confirmado')
        self._entregar(so)
        self.assertEqual(so.nexo_orden_estado, 'en_transporte')
        self.assertEqual(self.fake.ordenes['o1']['cantidad_bultos'], 3)

    def test_cancel_both_ways(self):
        so = self._traer()
        so.action_confirm()
        so._action_cancel()
        self.assertEqual(self.fake.ordenes['o1']['estado'], 'cancelado')
        with self.assertRaises(UserError):
            so.action_draft()
        otra = self._traer('o2')
        self.fake.ordenes['o2']['estado'] = 'cancelado'
        self.SO._nexo_sync()
        self.assertEqual(otra.state, 'cancel')

    def test_cancel_refused_while_preparing(self):
        so = self._traer()
        so.action_confirm()
        so.picking_ids.action_nexo_preparing()
        with self.assertRaises(UserError):
            so._action_cancel()

    def test_confirmed_in_portal_is_confirmed_here_before_push(self):
        so = self._traer()
        (self._p('mp1') | self._p('mp2')).write({'state': 'vinculado', 'precio_raro': False})
        self.service._set_push(True)
        self.fake.ordenes['o1']['estado'] = 'confirmado'
        self.service._cron_push()
        self.assertEqual(so.state, 'sale')
        self.assertFalse(self.fake.pasos())
        self.assertEqual(self._p('mp1').stock_enviado, 86)

    def test_key_only_and_broken_order_do_not_stop_the_rest(self):
        self.env['nexo.token']._get(SESSION).write({'expires_at': '2020-01-01'})
        self.fake.add('rota')
        self.fake.rota = 'rota'
        so = self._traer(items=[item('Yerba 1 kg', 'mp1', 2, 1000, ean=YERBA)])
        self.assertEqual((so.order_line.product_id, so.partner_id.city), (self.yerba, 'Rosario'))
        self.assertFalse(self._so('rota'))

    def test_old_orders_in_progress_are_not_imported(self):
        self.fake.add('vieja', estado='devuelto')
        self.fake.add('lista', estado='entregado')
        self.SO._nexo_sync()
        self.assertFalse(self._so('vieja') | self._so('lista'))

    def test_invoice_is_uploaded_once(self):
        so = self._traer()
        so.action_confirm()
        self._entregar(so)
        move = so._create_invoices()
        move.action_post()
        with patch.object(type(move), '_nexo_pdf', lambda self: b'%PDF-1.4 prueba'):
            self.SO._nexo_cron()
            self.SO._nexo_cron()
        self.assertEqual([d['tipo'] for d in self.fake.docs['o1']], ['factura'])
        self.assertTrue(move.nexo_subida_at)
        self.assertTrue(self.fake.docs['o1'][0]['archivo_base64'].startswith('data:application/pdf;base64,'))

    def test_invoice_pdf_is_a_pdf(self):
        so = self._traer()
        so.action_confirm()
        self._entregar(so)
        move = so._create_invoices()
        move.action_post()
        # En los tests Odoo no llama a wkhtmltopdf salvo que se lo pidan.
        pdf = move.with_context(force_report_rendering=True)._nexo_pdf()
        self.assertEqual(bytes(pdf)[:4], b'%PDF')

    def test_daily_pass_waits_for_stuck_orders(self):
        so = self._traer()
        self.service._set_push(True)
        self._p('mp1').enviado_at = '2020-01-01'
        so.write({'nexo_orden_estado': 'confirmado'})
        self.SO._nexo_cron_daily()
        self.assertTrue(self._p('mp1').enviado_at)
        so.write({'nexo_orden_estado': 'cargada'})
        self.SO._nexo_cron_daily()
        self.assertFalse(self._p('mp1').enviado_at, "El próximo envío manda todo")
