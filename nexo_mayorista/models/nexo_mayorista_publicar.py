"""Publicar un producto de Odoo en NexoB2B.

Contrato (api/store/mayoristas/me/catalogo, siempre con la sesión):
- GET  /buscar?ean=                    maestro; trae `presentaciones` y `en_mi_catalogo`
- POST /  {producto_id}                lo suma a mi catálogo; 409 con `listing_id` si ya está
- POST /  {nombre, ean, …}             lo propone: queda `pendiente` y con la unidad cargada
- POST /presentaciones                 propone una caja; 409 con `presentacion_id` si ya existe
- POST /:listing/presentaciones        la vende: precio, stock y SKU

Son varias llamadas y NexoB2B no las deshace. Cada paso mira primero qué hay,
así que si se corta a la mitad, tocar «Publicar» otra vez sigue desde ahí.
"""
import base64

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.image import image_process

from odoo.addons.nexo_core.lib.client import NexoError

ALICUOTAS = [('0', '0 %'), ('10.5', '10,5 %'), ('21', '21 %'), ('27', '27 %')]
CATALOGO = '/store/mayoristas/me/catalogo'
MAX_IMAGEN = 2_800_000   # caracteres del data URI que acepta NexoB2B


class NexoMayoristaCategoria(models.Model):
    """Copia de pasillos, rubros y subrubros, para poder elegirlos."""
    _name = 'nexo.mayorista.categoria'
    _description = 'Categoría de NexoB2B'
    _order = 'name'

    name = fields.Char('Nombre', required=True, readonly=True)
    nexo_id = fields.Char(required=True, readonly=True, index=True)
    nivel = fields.Selection([('pasillo', 'Pasillo'), ('rubro', 'Rubro'), ('subrubro', 'Subrubro')], required=True,
                             readonly=True)
    parent_nexo_id = fields.Char(readonly=True)
    active = fields.Boolean(default=True, readonly=True)

    _nexo_uniq = models.Constraint('unique (nexo_id)', 'La categoría ya está cargada.')

    @api.model
    def _refresh(self):
        data = self.env['nexo.mayorista.service']._call('GET', '/store/taxonomia')
        Cat = self.sudo().with_context(active_test=False)
        actuales, vistos = {c.nexo_id: c for c in Cat.search([])}, set()
        for nivel, clave, padre in (('pasillo', 'pasillos', None), ('rubro', 'rubros', 'pasillo_id'),
                                    ('subrubro', 'subrubros', 'rubro_id')):
            for t in data.get(clave) or []:
                vals = {'name': t.get('nombre') or '—', 'nivel': nivel, 'active': True,
                        'parent_nexo_id': (padre and t.get(padre)) or False}
                vistos.add(t['id'])
                cat = actuales.get(t['id'])
                if not cat:
                    Cat.create({**vals, 'nexo_id': t['id']})
                elif any(cat[k] != v for k, v in vals.items()):
                    cat.write(vals)
        if vistos:
            Cat.search([('nexo_id', 'not in', list(vistos))]).write({'active': False})


class NexoMayoristaPublicar(models.TransientModel):
    _name = 'nexo.mayorista.publicar'
    _description = 'Publicar un producto en NexoB2B'

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    product_id = fields.Many2one('product.product', 'Producto', required=True, ondelete='cascade', readonly=True)
    maestro_id = fields.Char(readonly=True)
    maestro_nombre = fields.Char('En NexoB2B se llama', readonly=True)
    listing_id = fields.Char(readonly=True)
    parecidos = fields.Text(readonly=True)

    ean = fields.Char('Código de barras', related='product_id.barcode')
    nombre = fields.Char('Nombre')
    marca = fields.Char('Marca')
    descripcion = fields.Text('Descripción')
    unidad_base = fields.Char('Unidad', default='Unidad', help="Cómo se llama la unidad suelta: Unidad, Botella, Kg…")
    alicuota_iva = fields.Selection(ALICUOTAS, 'IVA')
    pasillo_id = fields.Many2one('nexo.mayorista.categoria', 'Pasillo', domain="[('nivel', '=', 'pasillo')]")
    rubro_id = fields.Many2one('nexo.mayorista.categoria', 'Rubro',
                               domain="[('nivel', '=', 'rubro'), ('parent_nexo_id', '=', pasillo_nexo_id)]")
    subrubro_id = fields.Many2one('nexo.mayorista.categoria', 'Subrubro',
                                  domain="[('nivel', '=', 'subrubro'), ('parent_nexo_id', '=', rubro_nexo_id)]")
    pasillo_nexo_id = fields.Char(related='pasillo_id.nexo_id')
    rubro_nexo_id = fields.Char(related='rubro_id.nexo_id')
    con_foto = fields.Boolean('Mandar la foto', default=True)
    tiene_foto = fields.Boolean(compute='_compute_tiene_foto')
    line_ids = fields.One2many('nexo.mayorista.publicar.linea', 'wizard_id', 'Presentaciones')

    @api.depends('product_id')
    def _compute_tiene_foto(self):
        for wizard in self:
            wizard.tiene_foto = bool(wizard.product_id.image_1024)

    @api.onchange('pasillo_id')
    def _onchange_pasillo(self):
        if self.rubro_id.parent_nexo_id != self.pasillo_id.nexo_id:
            self.rubro_id = False

    @api.onchange('rubro_id')
    def _onchange_rubro(self):
        if self.subrubro_id.parent_nexo_id != self.rubro_id.nexo_id:
            self.subrubro_id = False

    # ------------------------------------------------------------------
    # Abrir la ventana
    # ------------------------------------------------------------------

    @api.model
    def _open(self, product):
        """Busca el producto en NexoB2B y arma la ventana. No escribe allá."""
        service = self.env['nexo.mayorista.service']
        service._check_user()
        if not service._push_enabled():
            raise UserError(_("Odoo está en «solo lee». Prendé «Mandar precio y stock a NexoB2B» en Ajustes → "
                              "Mayorista NexoB2B para poder publicar."))
        try:
            self.env['nexo.mayorista.categoria']._refresh()
            maestro = self._find_maestro(product)
            parecidos = False
            if not maestro and not product.barcode:
                data = service._call('GET', f'{CATALOGO}/buscar', params={'q': product.name, 'pageSize': 5})
                parecidos = "\n".join(f"{p.get('nombre')} — {p.get('ean') or '—'}" for p in data.get('productos') or [])
            listing = self._find_listing(product, maestro)
        except NexoError as e:
            raise UserError(e.user_message()) from e
        taxes = product.taxes_id.filtered(lambda t: t.company_id in self.env.company.parent_ids
                                          and t.amount_type == 'percent')
        tasas = {f'{t.amount:g}' for t in taxes} & dict(ALICUOTAS).keys()
        wizard = self.create({
            'product_id': product.id, 'nombre': product.name, 'parecidos': parecidos or False,
            # La marca es un campo de `nexo_b2b`, que puede no estar instalado.
            'marca': 'nexo_marca' in product._fields and product.nexo_marca,
            'descripcion': product.description_sale or False,
            'alicuota_iva': tasas.pop() if len(tasas) == 1 else False,
            'maestro_id': (maestro or listing).get('producto_id') or maestro.get('id') or False,
            'maestro_nombre': (maestro or listing).get('nombre') or False, 'listing_id': listing.get('id') or False,
            'line_ids': [fields.Command.create(v) for v in self._lines(product, maestro, listing)],
        })
        return {'type': 'ir.actions.act_window', 'name': _("Publicar en NexoB2B"), 'res_model': self._name,
                'res_id': wizard.id, 'view_mode': 'form', 'target': 'new'}

    @api.model
    def _find_maestro(self, product):
        if not product.barcode:
            return {}
        data = self.env['nexo.mayorista.service']._call('GET', f'{CATALOGO}/buscar', params={'ean': product.barcode})
        encontrados = data.get('productos') or []
        # El código puede ser de una presentación de otro: gana el del producto.
        exactos = [p for p in encontrados if p.get('ean') == product.barcode] or encontrados
        if len(exactos) > 1:
            raise UserError(_("Ese código de barras está en más de un producto de NexoB2B (%s). Resolvelo en el portal.",
                              ", ".join(p.get('nombre') or '—' for p in exactos)))
        return exactos[0] if exactos else {}

    @api.model
    def _get_listing(self, **params):
        """Los productos de mi catálogo que devuelve esa búsqueda."""
        return self.env['nexo.mayorista.service']._call('GET', CATALOGO, params=params).get('listings') or []

    @api.model
    def _find_listing(self, product, maestro):
        """El producto en mi catálogo, si ya está."""
        previo = self.env['nexo.mayorista.presentacion'].search([
            ('company_id', '=', self.env.company.id), ('product_id', '=', product.id), ('en_catalogo', '=', True),
            ('state', '=', 'vinculado')], limit=1)
        if previo and not maestro:
            return next(iter(self._get_listing(listing_id=previo.listing_id)), {})
        if maestro.get('en_mi_catalogo'):
            return next((l for l in self._get_listing(q=maestro.get('ean') or maestro.get('nombre'), pageSize=200)
                         if l.get('producto_id') == maestro['id']), {})
        if not maestro and not product.barcode:
            # Una propuesta sin código que quedó a la mitad: por el nombre.
            return next((l for l in self._get_listing(q=product.name, pageSize=200)
                         if l.get('nombre') == product.name and (l.get('ean') or '').startswith('NXB-')), {})
        return {}

    @api.model
    def _lines(self, product, maestro, listing):
        """Las presentaciones que ya existen en NexoB2B más la unidad y los
        empaques de Odoo que falten."""
        vinculos = {r.mp_id: r for r in self.env['nexo.mayorista.presentacion'].search([
            ('company_id', '=', self.env.company.id), ('product_id', '=', product.id)])}
        lines, factores = [], set()
        for p in (listing or maestro).get('presentaciones') or []:
            factor = float(p.get('factor') or 1)
            vinculo = vinculos.get(p.get('mp_id'))
            # En NexoB2B hay cajas que dicen traer 1 unidad: solo la primera
            # viene tildada, o la caja saldría a precio de botella.
            sugerida = factor == 1 and factor not in factores
            factores.add(factor)
            lines.append({
                'presentacion_id': p.get('presentacion_id') or p.get('id'), 'nombre': p.get('nombre') or '—',
                'factor': vinculo.factor if vinculo else factor, 'ean_propio': p.get('ean_propio') or False,
                'ya_publicada': bool(p.get('mp_id')), 'publicar': sugerida and not p.get('mp_id')})
        if 1 not in factores:
            lines.insert(0, {'nombre': _("Unidad"), 'factor': 1, 'publicar': not lines, 'es_unidad': not lines})
        codigos = {u.uom_id: u.barcode for u in self.env['product.uom'].search([('product_id', '=', product.id)])}
        for uom in product.uom_ids:
            factor = uom.factor / product.uom_id.factor
            if factor > 1 and factor not in factores:
                lines.append({'nombre': uom.name, 'factor': factor, 'ean_propio': codigos.get(uom) or False,
                              'publicar': True})
        return lines

    # ------------------------------------------------------------------
    # Publicar
    # ------------------------------------------------------------------

    def action_publish(self):
        self.ensure_one()
        service = self.env['nexo.mayorista.service']
        service._check_user()
        lines = self.line_ids.filtered(lambda l: l.publicar and not l.ya_publicada)
        if not lines:
            raise UserError(_("Elegí al menos una presentación para publicar."))
        por_factor = (lines | self.line_ids.filtered('ya_publicada')).grouped('factor')
        for line in lines:
            if len(por_factor[line.factor]) > 1:
                raise UserError(_("%s dicen traer las mismas unidades y saldrían al mismo precio. Corregí las unidades.",
                                  ", ".join(por_factor[line.factor].mapped('nombre'))))
        sin_precio = lines.filtered(lambda l: not l.precio)
        if sin_precio:
            raise UserError(_("Sin precio en Odoo no se publica: %s.", ", ".join(sin_precio.mapped('nombre'))))
        try:
            listing = self._ensure_listing()
            for line in lines:
                self._activate(listing, line)
            listing = self._get_listing(listing_id=listing['id'])[0]
        except NexoError as e:
            raise UserError(_("%s\n\nLo que ya se cargó en NexoB2B queda. Podés volver a tocar «Publicar en NexoB2B»: "
                              "sigue desde donde quedó.", e.user_message())) from e
        self._link(listing, lines)
        pendiente = listing.get('producto_estado') != 'aprobado'
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'NexoB2B', 'type': 'success', 'sticky': pendiente,
            'message': _("Propuesto. Lo van a ver los comercios cuando NexoB2B lo apruebe; Odoo te avisa.") if pendiente
            else _("Publicado: ya está en tu catálogo de NexoB2B."),
            'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'}}}

    def _ensure_listing(self):
        """El producto en mi catálogo; si falta se suma, y si no existe se
        propone. Vuelve a buscar: pudo quedar hecho en un intento anterior."""
        service = self.env['nexo.mayorista.service']
        maestro = self._find_maestro(self.product_id)
        listing = self._find_listing(self.product_id, maestro)
        if listing:
            return listing
        body = {'producto_id': maestro['id']} if maestro else self._proposal()
        try:
            listing_id = (service._call('POST', CATALOGO, json_body=body).get('listing') or {}).get('id')
        except NexoError as e:
            listing_id = e.status == 409 and (e.data or {}).get('listing_id')
            if not listing_id:
                if not maestro and e.kind == 'server' and self.product_id.barcode:
                    # El código es único en NexoB2B y la búsqueda no muestra los rechazados.
                    raise NexoError('server', status=e.status, message=_(
                        "NexoB2B no aceptó la propuesta. Puede que ese código de barras ya se haya rechazado antes: "
                        "consultalo con NexoB2B.")) from e
                raise
        if not listing_id:
            raise NexoError('invalid_response')
        listings = self._get_listing(listing_id=listing_id)
        if not listings:
            raise NexoError('invalid_response')
        return listings[0]

    def _proposal(self):
        if not (self.nombre or '').strip() or not self.alicuota_iva:
            raise UserError(_("Completá el nombre y el IVA del producto."))
        body = {
            'nombre': self.nombre.strip(), 'ean': self.product_id.barcode or None, 'marca': self.marca or None,
            'descripcion': self.descripcion or None, 'unidad_base': (self.unidad_base or '').strip() or 'Unidad',
            'alicuota_iva': float(self.alicuota_iva), 'pasillo_id': self.pasillo_id.nexo_id or None,
            'rubro_id': self.rubro_id.nexo_id or None, 'subrubro_id': self.subrubro_id.nexo_id or None,
        }
        if self.con_foto and self.tiene_foto:
            jpg = image_process(bytes(self.product_id.image_1024), size=(1024, 1024), quality=85, output_format='JPEG')
            uri = f'data:image/jpeg;base64,{base64.b64encode(jpg).decode()}'
            if len(uri) <= MAX_IMAGEN:
                body['imagen_url_base64'] = uri
        return body

    def _match(self, listing, line):
        """La presentación de NexoB2B que corresponde a la línea."""
        existentes = listing.get('presentaciones') or []
        for prueba in (lambda p: line.presentacion_id and p['presentacion_id'] == line.presentacion_id,
                       lambda p: line.ean_propio and p.get('ean_propio') == line.ean_propio,
                       lambda p: not line.presentacion_id and float(p.get('factor') or 1) == line.factor):
            encontradas = [p for p in existentes if prueba(p)]
            if len(encontradas) == 1:
                return encontradas[0]
        return {}

    def _activate(self, listing, line):
        service = self.env['nexo.mayorista.service']
        p = self._match(listing, line)
        if p.get('mp_id'):
            line.presentacion_id = p['presentacion_id']
            return
        presentacion_id = p.get('presentacion_id')
        if not presentacion_id:
            try:
                presentacion_id = service._call('POST', f'{CATALOGO}/presentaciones', json_body={
                    'producto_id': listing['producto_id'], 'nombre': line.nombre, 'factor': line.factor,
                    'ean_propio': line.ean_propio or None})['presentacion']['id']
            except NexoError as e:
                # Otro mayorista la propuso y todavía no se aprobó: no se ve,
                # pero sirve la misma.
                presentacion_id = e.status == 409 and (e.data or {}).get('presentacion_id')
                if not presentacion_id:
                    raise
        line.presentacion_id = presentacion_id
        service._call('POST', f"{CATALOGO}/{listing['id']}/presentaciones", json_body={
            'presentacion_id': presentacion_id, 'precio': line.precio, 'stock': line.stock,
            'sku': line._sku() or None})

    def _link(self, listing, lines):
        """Deja vinculadas las presentaciones recién publicadas: precio y stock
        siguen saliendo solos."""
        Pres = self.env['nexo.mayorista.presentacion']
        por_presentacion = {p['presentacion_id']: p.get('mp_id') for p in listing.get('presentaciones') or []}
        Pres._store_listings([listing])
        for line in lines:
            record = Pres.search([('company_id', '=', self.company_id.id),
                                  ('mp_id', '=', por_presentacion.get(line.presentacion_id) or '-')])
            if not record:
                continue
            precio, stock = line.precio, line.stock
            record.write({'product_id': self.product_id.id, 'factor': line.factor, 'match_by': 'manual',
                          'state': 'vinculado', 'error': False})
            record.write({'enviado_at': fields.Datetime.now(), 'precio_enviado': precio, 'stock_enviado': stock})


class NexoMayoristaPublicarLinea(models.TransientModel):
    _name = 'nexo.mayorista.publicar.linea'
    _description = 'Presentación a publicar en NexoB2B'

    wizard_id = fields.Many2one('nexo.mayorista.publicar', required=True, ondelete='cascade')
    presentacion_id = fields.Char(readonly=True)
    publicar = fields.Boolean('Publicar', default=True)
    ya_publicada = fields.Boolean('Ya la vendés', readonly=True)
    es_unidad = fields.Boolean(readonly=True)
    nombre = fields.Char('Presentación', required=True)
    factor = fields.Float('Unidades', default=1.0, required=True)
    ean_propio = fields.Char('Código de barras')
    precio = fields.Float('Precio sin IVA', digits='Product Price', compute='_compute_valores')
    stock = fields.Integer('Stock', compute='_compute_valores')

    _factor_min = models.Constraint('CHECK (factor >= 1)', 'Una presentación trae al menos una unidad.')

    @api.depends('factor', 'wizard_id.product_id')
    def _compute_valores(self):
        Pres = self.env['nexo.mayorista.presentacion']
        for line in self:
            temp = Pres.new({'product_id': line.wizard_id.product_id.id, 'factor': line.factor,
                             'company_id': line.wizard_id.company_id.id})
            precio, stock = next(iter(temp.with_company(line.wizard_id.company_id)._odoo_values().values()))
            line.precio, line.stock = precio or 0.0, stock or 0

    def _sku(self):
        """El mismo SKU que pone «Poner SKU en NexoB2B»; nada si ya está usado."""
        sku = self.env['nexo.mayorista.presentacion']._sku_for(self.wizard_id.product_id, self.factor)
        usado = sku and self.env['nexo.mayorista.presentacion'].search_count([
            ('company_id', '=', self.wizard_id.company_id.id), ('sku', '=', sku)], limit=1)
        return False if usado else sku
