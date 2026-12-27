import math

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain

from odoo.addons.nexo_core.lib.client import NexoError

from .nexo_mayorista_service import SESSION

BATCH = 500
# NexoB2B nombra hasta 50 referencias sin encontrar por llamada.
MAX_NOT_FOUND = 50
APROBACION = [('aprobado', 'Publicado'), ('pendiente', 'Pendiente'), ('rechazado', 'Rechazado')]


class NexoMayoristaPresentacion(models.Model):
    """Una presentación del catálogo del mayorista en NexoB2B (botella, caja…)
    y el producto de Odoo que le corresponde.

    En NexoB2B cada presentación tiene su precio y su stock; en Odoo son un
    mismo producto, y `factor` dice cuántas unidades de Odoo trae.
    """
    _name = 'nexo.mayorista.presentacion'
    _description = 'Presentación del mayorista en NexoB2B'
    _order = 'name, factor_nexo, id'

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company,
                                 ondelete='cascade', index=True)
    mayorista_id = fields.Char('Id del mayorista', required=True, readonly=True)
    mp_id = fields.Char('Id de la presentación', required=True, readonly=True, index=True)
    listing_id = fields.Char('Id en el catálogo', required=True, readonly=True)
    name = fields.Char('Producto en NexoB2B', required=True, readonly=True)
    presentacion = fields.Char('Presentación', readonly=True)
    ean = fields.Char('EAN del producto', readonly=True)
    ean_propio = fields.Char('EAN de la presentación', readonly=True)
    sku = fields.Char('SKU en NexoB2B', readonly=True)
    factor_nexo = fields.Float('Unidades según NexoB2B', readonly=True)
    activo = fields.Boolean('Publicada', readonly=True)
    aprobacion = fields.Selection(APROBACION, 'Aprobación', readonly=True, default='aprobado',
                                  help="Un producto propuesto no lo ven los comercios hasta que NexoB2B lo aprueba.")
    en_catalogo = fields.Boolean('En el catálogo', default=True, readonly=True)
    precio_nexo = fields.Float('Precio en NexoB2B', digits='Product Price', readonly=True)
    stock_nexo = fields.Integer('Stock en NexoB2B', readonly=True)
    leido_at = fields.Datetime('Leído', readonly=True)

    product_id = fields.Many2one('product.product', 'Producto en Odoo', ondelete='set null', index=True,
                                 domain="[('company_id', 'in', (False, company_id))]")
    factor = fields.Float('Unidades por presentación', default=1.0, required=True,
                          help="Cuántas unidades del producto de Odoo trae esta presentación. "
                               "Una caja de 12 botellas: 12. Si en Odoo la caja es un producto aparte: 1.")
    match_by = fields.Selection([
        ('sku', 'SKU'), ('ean_propio', 'EAN de la presentación'), ('ean', 'EAN del producto'), ('manual', 'A mano'),
    ], 'Encontrado por', readonly=True)
    state = fields.Selection([
        ('sin_producto', 'Sin producto'),
        ('propuesto', 'Para confirmar'),
        ('vinculado', 'Vinculado'),
        ('ignorado', 'No sincronizar'),
    ], 'Estado', default='sin_producto', required=True, readonly=True, index=True)

    precio_odoo = fields.Float('Precio en Odoo', digits='Product Price', compute='_compute_odoo',
                               help="Sin IVA, por presentación, según la lista de precios elegida en Ajustes.")
    stock_odoo = fields.Integer('Stock en Odoo', compute='_compute_odoo',
                                help="Presentaciones enteras que se pueden armar con lo libre del depósito, menos el margen.")
    precio_raro = fields.Boolean(compute='_compute_odoo')
    sin_referencia = fields.Boolean('Sin código para sincronizar', compute='_compute_sin_referencia')
    precio_enviado = fields.Float(digits='Product Price', readonly=True)
    stock_enviado = fields.Integer(readonly=True)
    enviado_at = fields.Datetime('Enviado', readonly=True)
    error = fields.Char('Aviso', readonly=True)

    _mp_company_uniq = models.Constraint('unique (mp_id, company_id)', 'La presentación ya está cargada en esta compañía.')
    _factor_positive = models.Constraint('CHECK (factor > 0)', 'Las unidades por presentación tienen que ser más que cero.')

    # ------------------------------------------------------------------
    # Precio y stock de Odoo
    # ------------------------------------------------------------------

    @api.depends('product_id', 'factor', 'company_id', 'precio_nexo')
    def _compute_odoo(self):
        for company, records in self.grouped('company_id').items():
            values = records.with_company(company)._odoo_values()
            for record in records:
                precio, stock = values[record.id or record._origin.id]
                record.precio_odoo = precio or 0.0
                record.stock_odoo = stock or 0
                # Una diferencia grande suele ser un factor mal cargado.
                record.precio_raro = bool(precio and record.precio_nexo
                                          and not 0.6 <= precio / record.precio_nexo <= 1.7)

    def _odoo_values(self):
        """{id: (precio sin IVA o None, stock o None)} por presentación."""
        service = self.env['nexo.mayorista.service']
        company = self.env.company
        margin, pricelist = service._margin(), service._pricelist().sudo()
        products = self.product_id.sudo().with_company(company).with_context(warehouse_id=service._warehouse().id)
        # Lo confirmado sin reservar tampoco se ofrece: NexoB2B ya lo descontó.
        free = {p.id: min(p.free_qty, p.qty_available - p.outgoing_qty) for p in products if p.is_storable}
        by_id = {p.id: p for p in products}
        result = {}
        for record in self:
            product = by_id.get(record.product_id.id)
            if not product or record.factor <= 0:
                result[record.id or record._origin.id] = (None, None)
                continue
            stock = None
            if product.id in free:
                # El épsilon evita que 3 cajas de 0,1 den 2 por redondeo.
                stock = max(math.floor((free[product.id] - margin) / record.factor + 1e-6), 0)
            result[record.id or record._origin.id] = (record._odoo_price(product, pricelist), stock)
        return result

    def _packaging(self, product):
        """El empaque del producto en Odoo que trae las mismas unidades."""
        return product.uom_ids.filtered(lambda u: abs(u.factor / product.uom_id.factor - self.factor) < 1e-6)[:1]

    def _odoo_price(self, product, pricelist):
        """Precio de la presentación, en pesos y sin IVA."""
        self.ensure_one()
        company = self.env.company
        pesos = self.env.ref('base.ARS', raise_if_not_found=False) or company.currency_id
        # Si el producto tiene ese empaque, valen las reglas de precio del
        # empaque; si no, el precio por cantidad de tantas unidades.
        uom = self._packaging(product)
        if pricelist and uom:
            price = pricelist._get_product_price(product, 1.0, currency=pesos, uom=uom)
        elif pricelist:
            price = pricelist._get_product_price(product, self.factor, currency=pesos) * self.factor
        else:
            price = product.currency_id._convert(product.lst_price, pesos, company, round=False) * self.factor
        taxes = product.taxes_id.filtered(lambda t: t.company_id in company.parent_ids)
        if any(taxes.mapped('price_include')):
            price = taxes.compute_all(price, currency=pesos, product=product)['total_excluded']
        return pesos.round(price) or None

    # ------------------------------------------------------------------
    # Referencia para NexoB2B
    # ------------------------------------------------------------------

    @api.depends('sku', 'ean', 'ean_propio', 'factor_nexo')
    def _compute_sin_referencia(self):
        refs = self._references()
        for record in self:
            record.sin_referencia = not refs.get(record.id)

    def _references(self):
        """{id: {'sku'|'ean': código}} solo si NexoB2B lo resuelve a esa única
        presentación.

        `/sync` con un EAN actualiza TODAS las presentaciones que coinciden: con
        el del producto, todas las de factor 1. Hay cajas cargadas con factor 1,
        y recibirían el precio de la botella. Acá se repite esa regla con el
        catálogo leído y se descarta lo que toque más de una.
        """
        result = {}
        for company, records in self.grouped('company_id').items():
            eans = {e for r in records for e in (r.ean, r.ean_propio) if e}
            vecinos = self.sudo().search([
                ('company_id', '=', company.id), ('en_catalogo', '=', True),
                '|', ('ean', 'in', list(eans)), ('ean_propio', 'in', list(eans))]) if eans else self.browse()
            por_ean = {}
            for v in vecinos:
                for ean in {v.ean, v.ean_propio} - {False}:
                    por_ean.setdefault(ean, []).append(v)
            for record in records:
                if record.sku:
                    result[record.id] = {'sku': record.sku}
                    continue
                for ean in (record.ean_propio, record.ean):
                    if not ean:
                        continue
                    candidatas = por_ean.get(ean, [])
                    tocadas = ([c for c in candidatas if c.ean_propio == ean]
                               or [c for c in candidatas if c.factor_nexo == 1])
                    if [c.id for c in tocadas] == [record.id]:
                        result[record.id] = {'ean': ean}
                        break
        return result

    # ------------------------------------------------------------------
    # Leer el catálogo y proponer vínculos
    # ------------------------------------------------------------------

    def action_read_catalog(self):
        """Trae el catálogo y propone el producto de cada presentación. Solo
        lee en NexoB2B."""
        service = self.env['nexo.mayorista.service']
        service._check_user()
        try:
            self._refresh_catalog()
        except NexoError as e:
            raise UserError(e.user_message()) from e
        self.search([('company_id', '=', self.env.company.id), ('en_catalogo', '=', True),
                     ('state', '=', 'sin_producto')])._propose()
        action = self.env['ir.actions.act_window']._for_xml_id('nexo_mayorista.nexo_mayorista_presentacion_action')
        return {**action, 'target': 'main'}

    @api.model
    def _refresh_catalog(self):
        """Actualiza lo leído de NexoB2B, sin proponer vínculos."""
        service = self.env['nexo.mayorista.service']
        listings, completo = service._fetch_catalog()
        vistos = self._store_listings(listings)
        if completo:
            self.search([('company_id', '=', self.env.company.id), ('mp_id', 'not in', list(vistos))]).write(
                {'en_catalogo': False})
        service._set('catalogo_at', fields.Datetime.to_string(fields.Datetime.now()))

    @api.model
    def _store_listings(self, listings):
        """Guarda lo leído. Devuelve los `mp_id` vistos."""
        company = self.env.company
        mayorista_id = self.env['nexo.token']._get(SESSION).account_id
        actuales = {r.mp_id: r for r in self.search([('company_id', '=', company.id)])}
        now, vistos = fields.Datetime.now(), set()
        for listing in listings:
            for p in listing.get('presentaciones') or []:
                # Sin mp_id existe en el maestro pero el mayorista no la vende.
                if not p.get('mp_id'):
                    continue
                vistos.add(p['mp_id'])
                vals = {
                    'mayorista_id': mayorista_id, 'listing_id': listing['id'],
                    'name': listing.get('nombre') or '—', 'presentacion': p.get('nombre'),
                    'ean': listing.get('ean') or False, 'ean_propio': p.get('ean_propio') or False,
                    'sku': p.get('sku') or False, 'factor_nexo': float(p.get('factor') or 1),
                    'aprobacion': self._aprobacion(listing),
                    'activo': bool(p.get('activo') and listing.get('activo')), 'en_catalogo': True,
                    'precio_nexo': float(p.get('precio') or 0), 'stock_nexo': int(float(p.get('stock') or 0)),
                    'leido_at': now,
                }
                record = actuales.get(p['mp_id'])
                if record:
                    antes = record.factor_nexo
                    record.write(vals)
                    if abs(antes - record.factor_nexo) > 1e-6:
                        record._factor_changed(antes)
                else:
                    actuales[p['mp_id']] = self.create({
                        **vals, 'mp_id': p['mp_id'], 'company_id': company.id, 'factor': vals['factor_nexo'] or 1.0})
        return vistos

    def _factor_changed(self, antes):
        """NexoB2B corrigió cuántas unidades trae. Con el vínculo viejo, una caja
        que pasó de 1 a 6 seguiría saliendo a precio de botella: se frena el
        envío hasta que alguien lo confirme (CR-0005)."""
        self.ensure_one()
        ahora = self.factor_nexo
        # El producto de Odoo es esa caja, o las unidades salieron del empaque
        # de Odoo: no dependen de NexoB2B.
        propio = self.match_by == 'ean_propio' or (self.match_by == 'sku' and self.factor == 1)
        if propio or abs(self.factor - ahora) < 1e-6:
            return
        vals = {}
        if abs(self.factor - antes) < 1e-6:
            vals['factor'] = ahora
        frenar = self.state == 'vinculado'
        if frenar:
            vals.update(state='propuesto', error=_(
                "NexoB2B cambió las unidades de %(antes)g a %(ahora)g: revisalas y volvé a confirmar",
                antes=antes, ahora=ahora))
        if vals:
            self.write(vals)
        if frenar and self.product_id:
            self.product_id.product_tmpl_id.activity_schedule(
                'mail.mail_activity_data_todo', user_id=self._notify_user().id,
                summary=_("Cambiaron las unidades en NexoB2B: %s", self.presentacion or self.name),
                note=_("Pasaron de %(antes)g a %(ahora)g. Odoo dejó de mandar su precio y su stock: revisalo en "
                       "Ventas → Productos → Presentaciones en NexoB2B y confirmá el vínculo.", antes=antes, ahora=ahora))

    def _notify_user(self):
        """Quien trajo la presentación o, si la trajo el cron, quien conectó."""
        self.ensure_one()
        if self.create_uid and self.create_uid != self.env.ref('base.user_root'):
            return self.create_uid
        return self.env['nexo.token']._get(SESSION).create_uid or self.env.user

    @api.model
    def _aprobacion(self, listing):
        # Rechazar o no haber aprobado todavía dejan `aprobado` en falso.
        estado = listing.get('producto_estado') or 'aprobado'
        if estado == 'aprobado' and listing.get('aprobado') is False:
            return 'pendiente'
        return estado if estado in dict(APROBACION) else 'pendiente'

    @api.model
    def _check_approvals(self):
        """Relee los productos pendientes y avisa los que se resolvieron."""
        pendientes = self.search([('company_id', '=', self.env.company.id), ('aprobacion', '=', 'pendiente'),
                                  ('en_catalogo', '=', True)])
        service = self.env['nexo.mayorista.service']
        for listing_id, records in pendientes.grouped('listing_id').items():
            listings = service._call('GET', '/store/mayoristas/me/catalogo',
                                     params={'listing_id': listing_id}).get('listings') or []
            if not listings:
                records.write({'en_catalogo': False})
                continue
            self._store_listings(listings)
            estado = records[0].aprobacion
            if estado == 'pendiente':
                continue
            for product in records.product_id:
                product.product_tmpl_id.activity_schedule(
                    'mail.mail_activity_data_todo', user_id=records[0]._notify_user().id,
                    summary=_("NexoB2B aprobó el producto") if estado == 'aprobado' else _("NexoB2B rechazó el producto"),
                    note=_("Ya lo ven los comercios.") if estado == 'aprobado'
                    else _("No lo ven los comercios. NexoB2B no informa el motivo: consultalo con ellos."))

    @api.model
    def _sku_for(self, product, factor):
        code = product.default_code
        return code and (code if factor == 1 else f"{code}-X{factor:g}")

    def _propose(self):
        """Busca el producto por SKU, por EAN de la presentación y por EAN del
        producto, en ese orden. Solo propone: lo confirma una persona."""
        company = self.env.company
        Product = self.env['product.product']
        en_compania = Domain('company_id', 'in', [False, company.id])
        codigos = [c for r in self for c in (r.sku, r.ean, r.ean_propio) if c]
        por_sku, por_barcode = {}, {}
        for p in Product.search(en_compania & Domain('default_code', 'in', codigos)):
            por_sku.setdefault(p.default_code, []).append(p)
        for p in Product.search(en_compania & Domain('barcode', 'in', codigos)):
            por_barcode[p.barcode] = p
        empaques = {u.barcode: u for u in self.env['product.uom'].search([('barcode', 'in', codigos)])}
        for r in self:
            if r.sku and len(por_sku.get(r.sku, [])) == 1:
                # El SKU es de la presentación: el producto de Odoo es ESA caja.
                product, factor, by = por_sku[r.sku][0], 1.0, 'sku'
            elif r.ean_propio and r.ean_propio != r.ean and r.ean_propio in por_barcode:
                product, factor, by = por_barcode[r.ean_propio], 1.0, 'ean_propio'
            elif r.ean_propio in empaques:
                empaque = empaques[r.ean_propio]
                product, by = empaque.product_id, 'ean_propio'
                factor = empaque.uom_id.factor / product.uom_id.factor
            elif r.ean in por_barcode:
                product, factor, by = por_barcode[r.ean], r.factor_nexo or 1.0, 'ean'
            else:
                continue
            r.write({'product_id': product.id, 'factor': factor, 'match_by': by, 'state': 'propuesto'})

    def write(self, vals):
        if 'product_id' in vals and 'state' not in vals:
            # Elegido a mano en la lista: queda para confirmar.
            vals = {**vals, 'match_by': 'manual' if vals['product_id'] else False,
                    'state': 'propuesto' if vals['product_id'] else 'sin_producto'}
        if {'product_id', 'factor'} & set(vals):
            vals = {**vals, 'enviado_at': False}
        return super().write(vals)

    def _reset_sent(self):
        self.write({'enviado_at': False})

    def action_confirm(self):
        self.env['nexo.mayorista.service']._check_user()
        elegidas = self.filtered('product_id')
        if not elegidas:
            raise UserError(_("Elegí primero el producto de Odoo de cada presentación."))
        # En grupo no se confirma lo que tiene un precio muy distinto: suele ser
        # una caja con las unidades mal cargadas, y saldría a precio de botella.
        raras = elegidas.filtered('precio_raro') if len(self) > 1 else self.browse()
        raras.write({'error': _("El precio es muy distinto al de NexoB2B: revisá las unidades y confirmala sola")})
        (elegidas - raras).write({'state': 'vinculado', 'error': False, 'enviado_at': False})

    def action_ignore(self):
        self.env['nexo.mayorista.service']._check_user()
        self.write({'state': 'ignorado', 'error': False})

    def action_reopen(self):
        self.env['nexo.mayorista.service']._check_user()
        for record in self:
            record.state = 'propuesto' if record.product_id else 'sin_producto'

    def action_assign_sku(self):
        """Le pone un SKU en NexoB2B a las que no tienen un código que las
        distinga. Es una escritura en el catálogo real del mayorista."""
        service = self.env['nexo.mayorista.service']
        service._check_user()
        if not service._push_enabled():
            raise UserError(_("Odoo está en «solo lee». Prendé «Mandar precio y stock a NexoB2B» en Ajustes."))
        usados = set(self.search([('company_id', '=', self.env.company.id)]).filtered('sku').mapped('sku'))
        for record in self.filtered(lambda r: r.state == 'vinculado' and r.sin_referencia):
            code = record.product_id.default_code
            if not code:
                record.error = _("El producto de Odoo no tiene referencia interna: cargala para usarla de SKU")
                continue
            sku = self._sku_for(record.product_id, record.factor)
            if sku in usados:
                record.error = _("El SKU %s ya lo usa otra presentación", sku)
                continue
            try:
                service._call('PUT', f'/store/mayoristas/me/catalogo/{record.listing_id}/presentaciones/{record.mp_id}',
                              json_body={'sku': sku})
            except NexoError as e:
                record.error = e.user_message()
                if e.kind == 'auth':
                    break
                continue
            usados.add(sku)
            record.write({'sku': sku, 'error': False, 'enviado_at': False})

    # ------------------------------------------------------------------
    # Mandar precio y stock
    # ------------------------------------------------------------------

    @api.model
    def _push(self):
        """Manda lo que cambió desde el último envío. Precio y stock son
        absolutos: si no hubo respuesta, se manda de nuevo sin riesgo.

        Se compara con lo último enviado y no con lo que tiene NexoB2B: allá el
        stock baja al confirmar una orden, y mandar el de Odoo sin que haya
        cambiado repondría unidades ya vendidas.
        """
        records = self.search([('company_id', '=', self.env.company.id), ('state', '=', 'vinculado'),
                               ('en_catalogo', '=', True), ('product_id', '!=', False)])
        values, refs = records._odoo_values(), records._references()
        items = []
        for record in records:
            precio, stock = values[record.id]
            ref = refs.get(record.id)
            if not ref:
                aviso = _("NexoB2B no puede distinguirla de otra presentación: ponele un SKU")
                if record.error != aviso:
                    record.error = aviso
                continue
            item = {}
            # Precio 0 en NexoB2B es «sin publicar»: nunca se manda por omisión.
            if precio and (not record.enviado_at or abs(precio - record.precio_enviado) >= 0.005):
                item['precio'] = precio
            if stock is not None and (not record.enviado_at or stock != record.stock_enviado):
                item['stock'] = stock
            if item:
                items.append((record, {**ref, **item}))
        return sum(self._send_batch(items[i:i + BATCH]) for i in range(0, len(items), BATCH))

    def _send_batch(self, items):
        if not items:
            return 0
        data = self.env['nexo.mayorista.service']._call_key(
            'POST', '/api/v1/mayorista/sync', json_body={'items': [item for _r, item in items]})
        faltan = set(data.get('referencias_no_encontradas') or [])
        if len(items) > MAX_NOT_FOUND and (data.get('no_encontrados') or 0) > len(faltan):
            # No los nombró a todos: en tandas chicas se sabe cuáles son.
            return sum(self._send_batch(items[i:i + MAX_NOT_FOUND]) for i in range(0, len(items), MAX_NOT_FOUND))
        errores = data.get('errores') or []
        now, sent = fields.Datetime.now(), 0
        for record, item in items:
            tipo = 'sku' if 'sku' in item else 'ean'
            codigo = item[tipo]
            rechazo = next((e for e in errores if e.startswith(f'{codigo}: ')), None)
            vals = {'enviado_at': now, 'error': False}
            if 'precio' in item:
                vals['precio_enviado'] = item['precio']
            if 'stock' in item:
                vals['stock_enviado'] = item['stock']
            if rechazo:
                vals['error'] = rechazo
            elif f'{tipo} {codigo}' in faltan:
                vals['error'] = _("NexoB2B no la encontró por %(tipo)s %(codigo)s: volvé a leer el catálogo",
                                  tipo=tipo.upper(), codigo=codigo)
            else:
                sent += 1
                if 'precio' in item:
                    vals['precio_nexo'] = item['precio']
                if 'stock' in item:
                    vals['stock_nexo'] = item['stock']
            record.write(vals)
        return sent

    def action_push_now(self):
        """Botón de la lista: manda ahora lo que cambió."""
        service = self.env['nexo.mayorista.service']
        service._check_user()
        if not service._push_enabled():
            raise UserError(_("Odoo está en «solo lee». Prendé «Mandar precio y stock a NexoB2B» en Ajustes."))
        service._refresh_catalog_if_due(force=True)
        try:
            sent = self.env['nexo.mayorista.presentacion']._push()
        except NexoError as e:
            raise UserError(e.user_message()) from e
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': 'NexoB2B', 'type': 'success',
            'message': _("%s presentaciones actualizadas en NexoB2B.", sent) if sent else _("No había cambios para mandar."),
            'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'}}}
