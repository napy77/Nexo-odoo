"""Publicar y proponer productos, con las respuestas de
api/store/mayoristas/me/catalogo."""
import base64
import copy
import io

from PIL import Image

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools.binary import BinaryBytes

from odoo.addons.nexo_core.lib.client import NexoError

from .test_nexo_mayorista import SESSION, FakeNexoB2b, MayoristaCase

ACEITE, FIDEOS, CAJA_FIDEOS = '7790002000010', '7790002000027', '17790002000024'
BASE = '/store/mayoristas/me/catalogo'


class FakeCatalogo(FakeNexoB2b):

    def __init__(self):
        super().__init__()
        # El maestro: productos que existen y este mayorista no vende.
        self.maestro = {'pm_aceite': {
            'id': 'pm_aceite', 'nombre': 'Aceite 900 ml', 'ean': ACEITE, 'estado': 'aprobado', 'presentaciones': [
                {'id': 'ap1', 'nombre': 'Unidad', 'factor': 1, 'ean_propio': None},
                {'id': 'ap2', 'nombre': 'Caja', 'factor': 1, 'ean_propio': None}]}}
        self.cortar, self.ocultas = None, {}

    def _mio(self, pid):
        return next((l for l in self.listings if l.get('producto_id') == pid), None)

    def _agregar(self, pid):
        p = self.maestro[pid]
        listing = {'id': f'l_{pid}', 'producto_id': pid, 'nombre': p['nombre'], 'ean': p['ean'], 'activo': True,
                   'aprobado': p['estado'] == 'aprobado', 'producto_estado': p['estado'],
                   'presentaciones': [{**x, 'presentacion_id': x['id'], 'mp_id': None, 'sku': None, 'precio': None,
                                       'stock': None, 'activo': False} for x in p['presentaciones']]}
        self.listings.append(listing)
        return listing

    def _agregar_nuevo(self, body):
        ean = body['ean'] or f'NXB-{len(self.maestro)}'
        if any(p['ean'] == ean for p in self.maestro.values()):
            raise NexoError('server', status=500)
        pid = f'pm_{len(self.maestro)}'
        self.maestro[pid] = {'id': pid, 'nombre': body['nombre'], 'ean': ean, 'estado': 'pendiente', 'presentaciones': [
            {'id': f'{pid}_u', 'nombre': body['unidad_base'], 'factor': 1, 'ean_propio': None if ean.startswith('NXB') else ean}]}
        return self._agregar(pid)

    def resolver(self, pid, estado):
        self.maestro[pid]['estado'] = estado
        self._mio(pid).update(producto_estado=estado, aprobado=estado == 'aprobado')

    def __call__(self, client, method, path, params=None, json_body=None, auth=True):
        params = params or {}
        if not path.startswith(BASE) and path != '/store/taxonomia' or client.token != 'sesion':
            return super().__call__(client, method, path, params, json_body, auth)
        if method == 'PUT' or (path == BASE and method == 'GET' and not {'q', 'listing_id'} & set(params)):
            return super().__call__(client, method, path, params, json_body, auth)
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(json_body)))
        if self.cortar and path.endswith(self.cortar) and method == 'POST':
            if path == BASE:
                # Peor caso: NexoB2B lo guardó y la respuesta no llegó.
                self._agregar_nuevo(json_body)
            raise NexoError('timeout')
        if path == '/store/taxonomia':
            return {'pasillos': [{'id': 'pa1', 'nombre': 'Almacén'}], 'rubros': [{'id': 'ru1', 'nombre': 'Pastas', 'pasillo_id': 'pa1'}],
                    'subrubros': [{'id': 'sr1', 'nombre': 'Secas', 'rubro_id': 'ru1'}]}
        if path == f'{BASE}/buscar':
            ean, q = params.get('ean'), params.get('q')
            return {'productos': [{**copy.deepcopy(p), 'en_mi_catalogo': bool(self._mio(p['id']))}
                                  for p in self.maestro.values() if p['estado'] != 'rechazado' and (
                    (ean and (p['ean'] == ean or any(x['ean_propio'] == ean for x in p['presentaciones'])))
                    or (q and q.split()[0].lower() in p['nombre'].lower()))]}
        if path == BASE and method == 'GET':
            q = params.get('q')
            return {'listings': [copy.deepcopy(l) for l in self.listings if (
                l['id'] == params['listing_id'] if 'listing_id' in params else q in (l['ean'], l['nombre']))]}
        if path == BASE:
            pid = json_body.get('producto_id')
            if not pid:
                return {'listing': {'id': self._agregar_nuevo(json_body)['id']}}
            if self._mio(pid):
                raise NexoError('client', status=409, data={'listing_id': self._mio(pid)['id']})
            return {'listing': {'id': self._agregar(pid)['id']}}
        if path == f'{BASE}/presentaciones':
            listing = self._mio(json_body['producto_id'])
            if json_body['factor'] in self.ocultas:
                raise NexoError('client', status=409, data={'presentacion_id': self.ocultas[json_body['factor']]})
            assert not any(p['factor'] == json_body['factor'] for p in listing['presentaciones'])
            nueva = {'id': f"np_{json_body['factor']:g}", 'nombre': json_body['nombre'], 'factor': json_body['factor'],
                     'ean_propio': json_body['ean_propio']}
            listing['presentaciones'].append({**nueva, 'presentacion_id': nueva['id'], 'mp_id': None})
            return {'presentacion': nueva}
        listing = next(l for l in self.listings if path == f"{BASE}/{l['id']}/presentaciones")
        p = next(x for x in listing['presentaciones'] if x['presentacion_id'] == json_body['presentacion_id'])
        assert not p.get('mp_id'), "No se vuelve a activar lo que ya vende"
        p.update(mp_id=f"mp_{p['presentacion_id']}", precio=json_body['precio'], stock=json_body['stock'],
                 sku=json_body['sku'], activo=True)
        return {'presentacion': p}

    def posts(self):
        return [(p.replace(BASE, ''), b) for m, p, _q, b in self.calls if m == 'POST' and p.startswith(BASE)]


@tagged('post_install', '-at_install')
class TestNexoMayoristaPublicar(MayoristaCase):
    fake_class = FakeCatalogo

    def setUp(self):
        super().setUp()
        self._connect()
        Product = self.env['product.product']
        self.pack = self.env['uom.uom'].create({'name': 'Caja x12 fideos', 'relative_factor': 12,
                                                'relative_uom_id': self.env.ref('uom.product_uom_unit').id})
        self.aceite = Product.create({'name': 'Aceite', 'barcode': ACEITE, 'default_code': 'ACE', 'is_storable': True,
                                      'list_price': 2000, 'taxes_id': [(6, 0, self.tax.ids)]})
        self.fideos = Product.create({'name': 'Fideos 500 g', 'barcode': FIDEOS, 'default_code': 'FID', 'is_storable': True,
                                      'list_price': 100, 'taxes_id': [(6, 0, self.tax.ids)], 'uom_ids': [(6, 0, self.pack.ids)]})
        self.env['product.uom'].create({'product_id': self.fideos.id, 'uom_id': self.pack.id, 'barcode': CAJA_FIDEOS})
        self._inventory(self.fideos, 30)

    def _open(self, product):
        action = product.action_nexo_mayorista_publish()
        return self.env['nexo.mayorista.publicar'].browse(action['res_id'])

    def _pres(self, product):
        return self.Pres.search([('product_id', '=', product.id), ('state', '=', 'vinculado')], order='factor')

    def test_existing_product_is_only_added(self):
        wizard = self._open(self.aceite)
        self.assertEqual((wizard.maestro_id, wizard.maestro_nombre), ('pm_aceite', 'Aceite 900 ml'))
        self.assertFalse(self.fake.posts(), "Abrir la ventana no escribe")
        self.assertEqual(wizard.line_ids.mapped('nombre'), ['Unidad', 'Caja'])
        # La caja del maestro dice factor 1: no viene tildada y se corrige acá.
        self.assertEqual(wizard.line_ids.mapped('publicar'), [True, False])
        wizard.line_ids[1].publicar = True
        with self.assertRaisesRegex(UserError, 'mismas unidades'):
            wizard.action_publish()
        self.assertFalse(self.fake.posts())
        wizard.line_ids[1].write({'publicar': True, 'factor': 6})
        wizard.line_ids[0].publicar = False
        wizard.action_publish()
        self.assertEqual([p for p, _b in self.fake.posts()], ['', '/l_pm_aceite/presentaciones'])
        self.assertEqual(self.fake.posts()[1][1], {'presentacion_id': 'ap2', 'precio': 12000, 'stock': 0, 'sku': 'ACE-X6'})
        self.assertEqual((self._pres(self.aceite).factor, self._pres(self.aceite).aprobacion), (6, 'aprobado'))
        self.assertEqual(self.aceite.nexo_mayorista_estado, 'aprobado')

    def test_new_product_is_proposed_with_box(self):
        png = io.BytesIO()
        Image.new('RGBA', (300, 200), (200, 10, 10, 120)).save(png, 'PNG')
        self.fideos.image_1920 = BinaryBytes(png.getvalue())
        wizard = self._open(self.fideos)
        self.assertEqual((wizard.maestro_id, wizard.alicuota_iva), (False, '21'))
        self.assertEqual([(l.nombre, l.factor, l.precio, l.stock) for l in wizard.line_ids],
                         [('Unidad', 1, 100, 30), ('Caja x12 fideos', 12, 1200, 2)])
        Cat = self.env['nexo.mayorista.categoria']
        wizard.write({'marca': 'Demo', 'pasillo_id': Cat.search([('nexo_id', '=', 'pa1')]).id,
                      'rubro_id': Cat.search([('nexo_id', '=', 'ru1')]).id})
        wizard.action_publish()
        body = self.fake.posts()[0][1]
        self.assertEqual((body['ean'], body['alicuota_iva'], body['pasillo_id'], body['rubro_id'], body['subrubro_id']),
                         (FIDEOS, 21, 'pa1', 'ru1', None))
        prefijo, datos = body['imagen_url_base64'].split(',')
        self.assertEqual(prefijo, 'data:image/jpeg;base64')
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(datos))).format, 'JPEG')
        unidad, caja = self._pres(self.fideos)
        self.assertEqual((unidad.sku, caja.sku, caja.ean_propio, caja.aprobacion), ('FID', 'FID-X12', CAJA_FIDEOS, 'pendiente'))
        self.fake.calls.clear()
        self.Pres._push()
        self.assertFalse(self.fake.synced(), "Recién publicado: no hay nada que mandar")

    def test_interrupted_publish_continues(self):
        for corte in (BASE, '/presentaciones'):
            self.fake.cortar = corte
            with self.assertRaisesRegex(UserError, 'sigue desde donde'):
                self._open(self.fideos).action_publish()
        self.fake.cortar = None
        self.fake.calls.clear()
        wizard = self._open(self.fideos)
        self.assertTrue(wizard.maestro_id)
        wizard.action_publish()
        self.assertNotIn('', [p for p, _b in self.fake.posts()], "No se propone de nuevo")
        self.assertEqual(len(self._pres(self.fideos)), 2)
        self.assertEqual(sum(p['ean'] == FIDEOS for p in self.fake.maestro.values()), 1)

    def test_without_barcode_is_not_duplicated(self):
        self.fideos.barcode = False
        self.fake.maestro['pm_x'] = {'id': 'pm_x', 'nombre': 'Fideos otros', 'ean': '779', 'estado': 'aprobado', 'presentaciones': []}
        wizard = self._open(self.fideos)
        self.assertIn('Fideos otros — 779', wizard.parecidos)
        self.fake.cortar = '/presentaciones'
        with self.assertRaises(UserError):
            wizard.action_publish()
        self.fake.cortar = None
        self._open(self.fideos).action_publish()
        self.assertEqual(sum(p['nombre'] == 'Fideos 500 g' for p in self.fake.maestro.values()), 1)
        self.assertEqual(self._pres(self.fideos)[0].ean[:4], 'NXB-')

    def test_add_box_later_keeps_unit(self):
        wizard = self._open(self.fideos)
        wizard.line_ids[1].publicar = False
        wizard.action_publish()
        self.fake.calls.clear()
        wizard = self._open(self.fideos)
        self.assertEqual(wizard.line_ids.mapped('ya_publicada'), [True, False])
        wizard.action_publish()
        self.assertEqual(self._pres(self.fideos).mapped('factor'), [1, 12])
        with self.assertRaises(UserError):
            self._open(self.fideos).action_publish()

    def test_approval_and_rejection_are_told(self):
        self._open(self.fideos).action_publish()
        pid = next(k for k, p in self.fake.maestro.items() if p['ean'] == FIDEOS)
        self.service._cron_approvals()
        self.assertFalse(self.fideos.product_tmpl_id.activity_ids)
        self.fake.resolver(pid, 'aprobado')
        self.service._cron_approvals()
        self.service._cron_approvals()
        self.assertEqual(len(self.fideos.product_tmpl_id.activity_ids), 1)
        self.assertEqual(set(self._pres(self.fideos).mapped('aprobacion')), {'aprobado'})
        self.fake.resolver(pid, 'pendiente')
        self.Pres.action_read_catalog()
        self.fake.resolver(pid, 'rechazado')
        self.service._cron_approvals()
        self.fideos.product_tmpl_id.invalidate_recordset(['nexo_mayorista_estado'])
        self.assertEqual(self.fideos.nexo_mayorista_estado, 'rechazado')

    def test_rejected_barcode_is_explained(self):
        self.fake.maestro['pm_aceite']['estado'] = 'rechazado'
        with self.assertRaisesRegex(UserError, 'rechazado antes'):
            self._open(self.aceite).action_publish()

    def test_needs_push_price_and_session(self):
        self.fideos.list_price = 0
        with self.assertRaisesRegex(UserError, 'Sin precio'):
            self._open(self.fideos).action_publish()
        self.service._set_push(False)
        with self.assertRaisesRegex(UserError, 'solo lee'):
            self._open(self.fideos)
        self.service._set_push(True)
        self.env['nexo.token']._get(SESSION).write({'expires_at': '2020-01-01'})
        with self.assertRaises(UserError):
            self._open(self.fideos)
        self.assertFalse(self.fake.posts())
