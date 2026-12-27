"""NexoB2B simulado: se reemplaza NexoClient.request.

Las respuestas y la forma de resolver un EAN salen de
apps/backend/src/api/v1/mayorista/sync/route.ts y api/store/mayoristas.
"""
import copy
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, TransactionCase, new_test_user, tagged

from odoo.addons.nexo_core.lib.client import NEXOB2B_PUBLISHABLE_KEY, NEXOB2B_URL, NexoClient, NexoError

KEY = 'nxmay_abcdef0123456789_no_es_real'
PASSWORD = 'clave-de-prueba-no-real'
SESSION, CLAVE = 'nexob2b_mayorista', 'nexob2b_mayorista_clave'
YERBA, VINO, CAJA_VINO = '7790001000011', '7790001000028', '17790001000025'


def pres(mp, nombre, factor, **kw):
    return {'mp_id': mp, 'presentacion_id': f'pp_{mp}', 'nombre': nombre, 'factor': factor, 'ean_propio': None,
            'sku': None, 'precio': 100, 'stock': 1, 'activo': True, **kw}


class FakeNexoB2b:

    def __init__(self):
        self.listings = [
            {'id': 'l1', 'nombre': 'Yerba 1 kg', 'ean': YERBA, 'activo': True, 'presentaciones': [
                pres('mp1', 'Unidad', 1), pres('mp2', 'Caja x12', 12, sku='YER-C12', precio=1200),
                {**pres(None, 'Pallet', 600), 'precio': None, 'stock': None}]},
            # Como en los datos reales: la caja también dice factor 1.
            {'id': 'l2', 'nombre': 'Vino', 'ean': VINO, 'activo': True, 'presentaciones': [
                pres('mp3', 'BOTELLA', 1), pres('mp4', 'CAJA', 1)]},
            {'id': 'l3', 'nombre': 'No está en Odoo', 'ean': 'NXB-9', 'activo': True, 'presentaciones': [
                pres('mp5', 'Unidad', 1)]},
        ]
        self.calls, self.fail, self.preview = [], None, KEY[:12] + '*' * 20

    def mp(self, mp_id):
        return next(p for l in self.listings for p in l['presentaciones'] if p['mp_id'] == mp_id)

    def _sync(self, items):
        filas = [(l, p) for l in self.listings for p in l['presentaciones'] if p['mp_id']]
        faltan, actualizados = [], 0
        for it in items:
            rows = [p for _l, p in filas if it.get('sku') and p['sku'] == it['sku']]
            if not rows and it.get('ean'):
                rows = ([p for _l, p in filas if p['ean_propio'] == it['ean']]
                        or [p for l, p in filas if l['ean'] == it['ean'] and p['factor'] == 1])
            if not rows:
                faltan.append(' / '.join(f'{k} {it[k]}' for k in ('sku', 'ean') if it.get(k)))
            for p in rows:
                p.update({k: it[k] for k in ('precio', 'stock') if k in it})
                actualizados += 1
        res = {'ok': True, 'actualizados': actualizados, 'no_encontrados': len(faltan)}
        return {**res, 'referencias_no_encontradas': faltan[:50]} if faltan else res

    def __call__(self, client, method, path, params=None, json_body=None, auth=True):
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(json_body)))
        if self.fail:
            raise NexoError(self.fail)
        if path == '/store/mayoristas/auth':
            if json_body['password'] != PASSWORD:
                raise NexoError('auth', status=401)
            return {'token': 'sesion', 'mayorista': {'id': 'may_1', 'nombre': 'Mayorista de Prueba'},
                    'usuario': {'nombre': 'Mayorista de Prueba', 'es_owner': True}}
        if path.startswith('/api/v1/'):
            if client.token != KEY or client.auth_header != 'X-API-Key':
                raise NexoError('auth', status=401)
            return {'ordenes': []} if path.endswith('/ordenes') else self._sync(json_body['items'])
        if client.token != 'sesion':
            raise NexoError('auth', status=401)
        if path == '/store/mayoristas/me/api-key':
            return {'nexo_api_key': {'key_preview': self.preview, 'activa': True}}
        if path == '/store/mayoristas/me/catalogo':
            return {'listings': copy.deepcopy(self.listings) if (params or {}).get('page', 1) == 1 else [],
                    'total': len(self.listings), 'page': 1, 'totalPages': 1}
        if method == 'PUT' and '/presentaciones/' in path:
            self.mp(path.rsplit('/', 1)[1]).update(json_body)
            return {'presentacion': {}}
        raise AssertionError(f"Ruta no simulada: {method} {path}")

    def synced(self):
        return [i for m, p, _q, b in self.calls if p == '/api/v1/mayorista/sync' for i in b['items']]


class MayoristaCase(TransactionCase):
    fake_class = FakeNexoB2b

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.service = cls.env['nexo.mayorista.service']
        cls.Pres = cls.env['nexo.mayorista.presentacion']
        cls.stock = cls.service._warehouse().lot_stock_id
        cls.tax = cls.env['account.tax'].create({
            'name': 'IVA 21 % prueba mayorista', 'amount': 21, 'amount_type': 'percent', 'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded', 'company_id': cls.env.company.id})
        Product = cls.env['product.product']
        cls.yerba = Product.create({'name': 'Yerba', 'barcode': YERBA, 'default_code': 'YER', 'is_storable': True,
                                    'list_price': 1000.0, 'taxes_id': [(6, 0, cls.tax.ids)]})
        cls.vino = Product.create({'name': 'Vino', 'barcode': VINO, 'default_code': 'VIN', 'is_storable': True,
                                   'list_price': 500.0, 'taxes_id': [(6, 0, [])]})

    def setUp(self):
        super().setUp()
        self.env['nexo.token'].sudo().search([('service', 'in', (SESSION, CLAVE))]).unlink()
        self.Pres.search([]).unlink()
        # La base de prueba puede tener órdenes reales: acá no se miran.
        self.env['sale.order'].search([('nexo_orden_id', '!=', False)]).write({'nexo_orden_id': False})
        for name in ('push', 'ordenes', 'ordenes_desde', 'margen', 'pricelist_id', 'warehouse_id', 'catalogo_at'):
            self.service._set(name, '')
        self.env['ir.config_parameter'].sudo().set_str('nexo_mayorista.url', 'https://api.nexob2b.test')
        self.fake = self.fake_class()
        patcher = patch.object(NexoClient, 'request', autospec=True, side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _connect(self, push=True):
        self.service.login('a@b.test', PASSWORD)
        self.service.set_key(KEY)
        self.service._set_push(push)
        self.Pres.action_read_catalog()
        self.fake.calls.clear()

    def _p(self, mp_id):
        return self.Pres.search([('mp_id', '=', mp_id)])

    def _inventory(self, product, qty):
        self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': product.id, 'location_id': self.stock.id, 'inventory_quantity': qty}).action_apply_inventory()


@tagged('post_install', '-at_install')
class TestNexoMayorista(MayoristaCase):

    # -- Conexión ----------------------------------------------------------

    def test_password_and_key_are_never_columns(self):
        Wizard = self.env['nexo.mayorista.connect']
        self.assertFalse(Wizard._fields['password'].store or Wizard._fields['api_key'].store)
        Wizard.create({'mode': 'session', 'email': 'a@b.test', 'password': PASSWORD})
        self.assertEqual(self.env['nexo.token']._valid_token(SESSION), 'sesion')
        Wizard.create({'mode': 'key', 'api_key': f' {KEY} '})
        self.assertEqual(self.env['nexo.token']._valid_token(CLAVE), KEY)
        with self.assertRaises(UserError):
            Wizard.create({'mode': 'session', 'email': 'a@b.test', 'password': 'otra'})

    def test_connect_form(self):
        form = Form(self.env['nexo.mayorista.connect'].with_context(default_mode='session'))
        form.email, form.password = 'a@b.test', PASSWORD
        self.assertFalse(form.save().password)
        self.assertTrue(self.service.get_status()['session'])

    def test_key_of_another_mayorista_is_rejected(self):
        self.service.login('a@b.test', PASSWORD)
        self.fake.preview = 'nxmay_999999' + '*' * 20
        with self.assertRaises(UserError):
            self.service.set_key(KEY)
        self.assertFalse(self.env['nexo.token']._get(CLAVE))

    def test_key_needs_session(self):
        with self.assertRaises(UserError):
            self.service.set_key(KEY)

    def test_only_admin_connects(self):
        user = new_test_user(self.env, 'ventas.mayorista', groups='sales_team.group_sale_manager')
        with self.assertRaises(AccessError):
            self.service.with_user(user).login('a@b.test', PASSWORD)

    # -- Vínculo -----------------------------------------------------------

    def test_read_only_proposes(self):
        self._connect()
        self.assertFalse(self._p('mp1').filtered(lambda r: r.state != 'propuesto'))
        self.assertEqual(self._p('mp1').product_id, self.yerba)
        self.assertEqual((self._p('mp2').product_id, self._p('mp2').factor), (self.yerba, 12))
        self.assertEqual(self._p('mp5').state, 'sin_producto')
        self.assertEqual(len(self.Pres.search([])), 5, "El pallet que no vende no entra")
        self.Pres._push()
        self.assertFalse(self.fake.calls, "Sin confirmar no se manda nada")

    def test_sku_means_the_odoo_product_is_that_box(self):
        caja = self.env['product.product'].create({'name': 'Caja de yerba', 'default_code': 'YER-C12'})
        self._connect()
        self.assertEqual((self._p('mp2').product_id, self._p('mp2').factor), (caja, 1))

    def test_packaging_barcode_gives_factor(self):
        pack = self.env.ref('uom.product_uom_pack_6')
        self.vino.uom_ids = pack
        self.env['product.uom'].create({'product_id': self.vino.id, 'uom_id': pack.id, 'barcode': CAJA_VINO})
        self.fake.mp('mp4')['ean_propio'] = CAJA_VINO
        self._connect()
        self.assertEqual((self._p('mp4').product_id, self._p('mp4').factor), (self.vino, 6))

    def test_reread_keeps_manual_factor_and_marks_missing(self):
        self._connect()
        self._p('mp4').factor = 6
        self._p('mp4').action_confirm()
        self.fake.listings.pop(0)
        self.Pres.action_read_catalog()
        self.assertEqual((self._p('mp4').factor, self._p('mp4').state), (6, 'vinculado'))
        self.assertFalse(self._p('mp1').en_catalogo)

    def _todos(self, record):
        return record.product_id.product_tmpl_id.activity_ids.filtered(lambda a: 'unidades' in (a.summary or ''))

    def test_factor_fixed_in_nexob2b_stops_the_box(self):
        """CR-0005: la caja figuraba con 1 unidad y la corrigen a 6."""
        self.fake.mp('mp3')['sku'], self.fake.mp('mp4')['sku'] = 'BOT', 'CAJ'
        self._connect()
        botella, caja = self._p('mp3'), self._p('mp4')
        botella.action_confirm()
        caja.action_confirm()
        self.service._cron_push()
        self.assertEqual(self.fake.mp('mp4')['precio'], 500, "Con 1 unidad sale a precio de botella")

        self.fake.mp('mp4')['factor'] = 6
        self.vino.list_price = 600.0
        self.service._cron_push()
        self.assertEqual(caja.state, 'vinculado', "Dentro de la hora no relee")
        self.service._set('catalogo_at', '2020-01-01 00:00:00')
        self.vino.list_price = 700.0
        self.service._cron_push()
        self.assertEqual((caja.state, caja.factor), ('propuesto', 6))
        self.assertIn('de 1 a 6', caja.error)
        self.assertEqual(self.fake.mp('mp4')['precio'], 600, "Frenada: no sale el precio nuevo")
        self.assertEqual(self.fake.mp('mp3')['precio'], 700, "La botella sigue")
        self.assertEqual(self._todos(caja).user_id, caja._notify_user())
        self.assertEqual(len(self._todos(caja)), 1)

        caja.action_confirm()
        self.service._cron_push()
        self.assertEqual((self.fake.mp('mp4')['precio'], caja.error), (4200, False))

    def test_factor_already_right_or_own_box_is_not_stopped(self):
        self._connect()
        caja = self._p('mp4')
        caja.factor = 6
        caja.action_confirm()
        propia = self._p('mp2')
        propia.write({'match_by': 'sku', 'factor': 1, 'state': 'vinculado'})
        self.fake.mp('mp4')['factor'] = 6
        self.fake.mp('mp2')['factor'] = 10
        self.Pres.action_read_catalog()
        self.assertEqual((caja.state, caja.factor), ('vinculado', 6), "Ya estaba corregida a mano")
        self.assertEqual((propia.state, propia.factor), ('vinculado', 1), "En Odoo ese producto es la caja")

    def test_factor_updates_unconfirmed_link(self):
        self._connect()
        self.fake.mp('mp4')['factor'] = 6
        self.Pres.action_read_catalog()
        self.assertEqual((self._p('mp4').state, self._p('mp4').factor), ('propuesto', 6))
        self.assertFalse(self._todos(self._p('mp4')))

    def test_changing_product_needs_confirmation_again(self):
        self._connect()
        self._p('mp1').action_confirm()
        self._p('mp1').product_id = self.vino
        self.assertEqual((self._p('mp1').state, self._p('mp1').match_by), ('propuesto', 'manual'))

    def test_bulk_confirm_holds_odd_prices(self):
        self.fake.mp('mp3')['precio'], self.fake.mp('mp4')['precio'] = 500, 3000
        self._connect()
        botella, caja = self._p('mp3'), self._p('mp4')
        (botella | caja).action_confirm()
        self.assertEqual((botella.state, caja.state), ('vinculado', 'propuesto'))
        self.assertTrue(caja.error)
        caja.factor = 6
        (botella | caja).action_confirm()
        self.assertEqual((caja.state, caja.error), ('vinculado', False))

    # -- Referencias -------------------------------------------------------

    def test_shared_ean_is_never_sent(self):
        """Botella y caja con factor 1 y sin SKU: el EAN tocaría las dos."""
        self._connect()
        botella, caja = self._p('mp3'), self._p('mp4')
        botella.action_confirm()
        caja.action_confirm()
        self.Pres._push()
        self.assertFalse(self.fake.synced())
        self.assertTrue(botella.sin_referencia and botella.error and caja.error)

        caja.factor = 6
        (botella | caja).action_assign_sku()
        self.assertEqual((self.fake.mp('mp3')['sku'], self.fake.mp('mp4')['sku']), ('VIN', 'VIN-X6'))
        self.Pres._push()
        self.assertEqual((self.fake.mp('mp3')['precio'], self.fake.mp('mp4')['precio']), (500, 3000))
        self.assertFalse(botella.error or caja.error)

    # -- Precio y stock ----------------------------------------------------

    def test_push_net_price_and_whole_boxes_only_changes(self):
        self._connect()
        self._inventory(self.yerba, 30)
        self._p('mp1').action_confirm()
        self._p('mp2').action_confirm()
        self.assertEqual(self.Pres._push(), 2)
        self.assertEqual((self.fake.mp('mp1')['precio'], self.fake.mp('mp1')['stock']), (1000, 30), "Sin IVA")
        self.assertEqual((self.fake.mp('mp2')['precio'], self.fake.mp('mp2')['stock']), (12000, 2))

        self.fake.calls.clear()
        self.Pres._push()
        self.assertFalse(self.fake.calls, "Sin cambios no se llama")
        self._inventory(self.yerba, 5)
        self.Pres._push()
        self.assertEqual(self.fake.synced(), [{'ean': YERBA, 'stock': 5}, {'sku': 'YER-C12', 'stock': 0}])

    def test_stock_sold_in_nexob2b_is_not_restored(self):
        self._connect()
        self._inventory(self.yerba, 30)
        self._p('mp1').action_confirm()
        self.Pres._push()
        self.fake.mp('mp1')['stock'] = 20
        self.Pres.action_read_catalog()
        self.Pres._push()
        self.assertEqual(self.fake.mp('mp1')['stock'], 20)
        self.assertEqual(self._p('mp1').stock_nexo, 20)

    def test_reserved_and_margin_are_not_offered(self):
        self._connect()
        self.service._set('margen', 3)
        self._inventory(self.yerba, 30)
        order = self.env['sale.order'].create({
            'partner_id': self.env['res.partner'].create({'name': 'Cliente'}).id,
            'order_line': [(0, 0, {'product_id': self.yerba.id, 'product_uom_qty': 10})]})
        order.action_confirm()
        self._p('mp1').action_confirm()
        self.Pres._push()
        self.assertEqual(self.fake.mp('mp1')['stock'], 17)

    def test_pricelist_quantity_and_tax_included(self):
        pricelist = self.env['product.pricelist'].create({
            'name': 'Mayorista prueba', 'currency_id': self.env.ref('base.ARS').id, 'item_ids': [
                (0, 0, {'applied_on': '3_global', 'compute_price': 'fixed', 'fixed_price': 900, 'min_quantity': 0}),
                (0, 0, {'applied_on': '3_global', 'compute_price': 'fixed', 'fixed_price': 800, 'min_quantity': 12})]})
        self.service._set('pricelist_id', pricelist.id)
        self._connect()
        self.assertEqual((self._p('mp1').precio_odoo, self._p('mp2').precio_odoo), (900, 9600))
        self.tax.price_include_override = 'tax_included'
        self.Pres.invalidate_model()
        self.assertAlmostEqual(self._p('mp1').precio_odoo, 743.80, 2)

    def test_zero_price_is_not_sent(self):
        self.yerba.list_price = 0
        self._connect()
        self._inventory(self.yerba, 4)
        self._p('mp1').action_confirm()
        self.Pres._push()
        self.assertEqual(self.fake.synced(), [{'ean': YERBA, 'stock': 4}])

    def test_read_only_mode_and_turning_on(self):
        self._connect(push=False)
        self._p('mp1').action_confirm()
        self.service._cron_push()
        self.assertFalse(self.fake.calls)
        with self.assertRaises(UserError):
            self.Pres.action_push_now()
        self._p('mp1').write({'enviado_at': fields.Datetime.now(), 'precio_enviado': 1000})
        self.service._set_push(True)
        self.service._cron_push()
        self.assertEqual(self.fake.mp('mp1')['precio'], 1000, "Al prender se manda todo")

    def test_push_works_with_expired_session(self):
        self._connect()
        self._p('mp1').action_confirm()
        self.env['nexo.token']._get(SESSION).expires_at = '2020-01-01'
        self.service._cron_push()
        self.assertEqual(self.fake.mp('mp1')['precio'], 1000)
        self.assertIn('vencida', self.service.get_status()['session_message'])

    def test_failure_is_retried_and_not_found_is_reported(self):
        self._connect()
        self._p('mp1').action_confirm()
        self.fake.fail = 'timeout'
        self.service._cron_push()
        self.assertFalse(self._p('mp1').enviado_at)
        self.fake.fail = None
        self.fake.listings.pop(0)
        self.service._cron_push()
        self.assertIn(YERBA, self._p('mp1').error)

    def test_many_not_found_are_all_named(self):
        self._connect()
        base = self._p('mp1')
        extra = self.Pres.concat([base.copy({
            'mp_id': f'x{i}', 'sku': f'NO-{i}', 'product_id': self.yerba.id, 'state': 'vinculado'}) for i in range(60)])
        self.Pres._push()
        self.assertTrue(all(extra.mapped('error')))

    def test_server_is_ours_and_not_asked(self):
        ICP = self.env['ir.config_parameter'].sudo()
        for key in ('nexo_mayorista.url', 'nexo_b2b.url', 'nexo_mayorista.publishable_key', 'nexo_b2b.publishable_key'):
            ICP.set_str(key, '')
        self.assertEqual(self.service._server(), (NEXOB2B_URL, NEXOB2B_PUBLISHABLE_KEY))
        self.assertFalse(self.env['res.config.settings'].create({}).nexo_mayorista_show_server)

    def test_settings_and_diagnostic(self):
        self._connect()
        settings = self.env['res.config.settings'].create({'nexo_mayorista_margen': 4})
        self.assertTrue(settings.nexo_mayorista_push)
        settings.set_values()
        self.assertEqual(self.service._margin(), 4)
        section = self.env['nexo.log']._diagnostic_sections()[SESSION]
        self.assertNotIn(KEY, str(section))
        self.assertTrue(section['prueba_conexion']['ok'])
