"""Conexión de un mayorista con NexoB2B.

Contrato leído del código de NexoB2B (apps/backend/src/api):
- POST /store/mayoristas/auth          → {token, mayorista, usuario}; vence a los 7 días
- GET  /store/mayoristas/me/api-key    → {nexo_api_key: {key_preview, activa…}}
- GET  /store/mayoristas/me/catalogo   → {listings[], total, page, pageSize (máx. 200)}
- PUT  /store/mayoristas/me/catalogo/:listing/presentaciones/:mp → solo lo que viene
- GET  /api/v1/mayorista/ordenes       → con la clave
- POST /api/v1/mayorista/sync          → con la clave; hasta 5000, stock y precio absolutos

Dos llaves: la clave `nxmay_…` (no vence) para lo automático y la sesión para
lo que la clave no puede hacer. La contraseña no se guarda (DEC-003).
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.nexo_core.lib.client import NEXOB2B_PUBLISHABLE_KEY, NEXOB2B_URL, NexoClient, NexoError

_logger = logging.getLogger(__name__)

SESSION = 'nexob2b_mayorista'
KEY = 'nexob2b_mayorista_clave'
KEY_PREFIX = 'nxmay_'
PREVIEW_LEN = 12      # caracteres de la clave que muestra NexoB2B
PAGE_SIZE = 200
CATALOG_EVERY = timedelta(hours=1)
SYNC_TIMEOUT = 60     # /sync resuelve fila por fila


class NexoMayoristaService(models.AbstractModel):
    _name = 'nexo.mayorista.service'
    _description = 'Servicio NexoB2B para mayoristas'

    # ------------------------------------------------------------------
    # Configuración
    # ------------------------------------------------------------------

    @api.model
    def _check_user(self):
        if not self.env.user.has_group('sales_team.group_sale_manager'):
            raise AccessError(_("Necesitás ser administrador de Ventas para usar la conexión del mayorista con NexoB2B."))

    @api.model
    def _check_admin(self):
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_("Solo un administrador puede conectar la compañía con NexoB2B."))

    @api.model
    def _get(self, name, company=None):
        company = company or self.env.company
        return self.env['ir.config_parameter'].sudo().get_str(f'nexo_mayorista.{name}.{company.id}')

    @api.model
    def _set(self, name, value, company=None):
        company = company or self.env.company
        self.env['ir.config_parameter'].sudo().set_str(f'nexo_mayorista.{name}.{company.id}', str(value or ''))

    @api.model
    def _server(self):
        """URL y clave publicable. Si ya está el conector del comercio
        (`nexo_b2b`), se usan las suyas mientras no se carguen otras."""
        ICP = self.env['ir.config_parameter'].sudo()
        return (ICP.get_str('nexo_mayorista.url') or ICP.get_str('nexo_b2b.url') or NEXOB2B_URL,
                ICP.get_str('nexo_mayorista.publishable_key') or ICP.get_str('nexo_b2b.publishable_key')
                or NEXOB2B_PUBLISHABLE_KEY)

    @api.model
    def _warehouse(self, company=None):
        company = company or self.env.company
        warehouse = self.env['stock.warehouse'].browse(int(self._get('warehouse_id', company) or 0)).exists()
        return warehouse or self.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)

    @api.model
    def _pricelist(self, company=None):
        """La lista de precios elegida; vacía = el precio de venta del producto."""
        return self.env['product.pricelist'].browse(int(self._get('pricelist_id', company) or 0)).exists()

    @api.model
    def _margin(self, company=None):
        return max(int(self._get('margen', company) or 0), 0)

    @api.model
    def _push_enabled(self, company=None):
        """Apagado, Odoo solo lee: no escribe en NexoB2B. Viene apagado para
        que conectar una base de prueba no le pise los precios (DEC-017)."""
        return self._get('push', company) == '1'

    @api.model
    def _orders_enabled(self, company=None):
        return self._get('ordenes', company) == '1'

    @api.model
    def _set_orders(self, enabled, company=None):
        """Al prenderlo se traen las órdenes nuevas y las que entren desde hoy;
        las que ya estaban en marcha se terminan en el portal."""
        if enabled and not self._orders_enabled(company):
            self._set('ordenes_desde', fields.Datetime.to_string(fields.Datetime.now()), company)
        self._set('ordenes', '1' if enabled else '0', company)

    @api.model
    def _set_push(self, enabled, company=None):
        company = company or self.env.company
        if enabled and not self._push_enabled(company):
            # Mientras estuvo apagado pudieron cambiar allá: se manda todo.
            self.env['nexo.mayorista.presentacion'].sudo().search([('company_id', '=', company.id)])._reset_sent()
        self._set('push', '1' if enabled else '0', company)

    # ------------------------------------------------------------------
    # Cliente
    # ------------------------------------------------------------------

    @api.model
    def _connector(self):
        module = self.env['ir.module.module'].sudo().search([('name', '=', 'nexo_mayorista')], limit=1)
        return f"odoo/{module.latest_version or '20.0'}"

    @api.model
    def _client(self, token=None, **kwargs):
        url, publishable = self._server()
        return NexoClient(url, publishable, token=token, connector=self._connector(),
                          on_call=self.env['nexo.log']._on_call(SESSION), **kwargs)

    @api.model
    def _call(self, method, path, params=None, json_body=None):
        """Con la sesión del portal."""
        Token = self.env['nexo.token']
        token = Token._valid_token(SESSION)
        if not token:
            raise NexoError('auth', message=_(
                "La sesión del mayorista con NexoB2B venció o no se inició. Iniciá sesión en Ajustes → Mayorista NexoB2B."))
        return self._client(token).request(method, path, params=params, json_body=json_body)

    @api.model
    def _call_key(self, method, path, params=None, json_body=None, key=None, timeout=SYNC_TIMEOUT):
        """Con la clave de API."""
        key = key or self.env['nexo.token']._valid_token(KEY)
        if not key:
            raise NexoError('auth', message=_("No hay una clave de API del mayorista cargada en Ajustes → Mayorista NexoB2B."))
        client = self._client(key, auth_header='X-API-Key', timeout=timeout)
        try:
            return client.request(method, path, params=params, json_body=json_body)
        except NexoError as e:
            if e.kind == 'auth':
                raise NexoError('auth', status=e.status, request_id=e.request_id, message=_(
                    "NexoB2B rechazó la clave de API: se generó otra o se dio de baja. Cargá la nueva en Ajustes.")) from e
            raise

    # ------------------------------------------------------------------
    # Sesión y clave
    # ------------------------------------------------------------------

    @api.model
    def login(self, email, password):
        """Guarda solo el token. La contraseña no se guarda ni se registra."""
        self._check_admin()
        try:
            data = self._client().request('POST', '/store/mayoristas/auth',
                                          json_body={'email': email, 'password': password}, auth=False)
        except NexoError as e:
            raise UserError(_("Email o contraseña incorrectos.") if e.kind == 'auth' else e.user_message()) from e
        mayorista, usuario = data.get('mayorista') or {}, data.get('usuario') or {}
        if not data.get('token') or not mayorista.get('id'):
            raise UserError(NexoError('invalid_response').user_message())
        Token = self.env['nexo.token']
        clave = Token._get(KEY)
        if clave and clave.account_id != mayorista['id']:
            raise UserError(_("La clave cargada es de otro mayorista (%s). Quitala antes de conectar esta cuenta.",
                              clave.account_name))
        otra = self.env['nexo.mayorista.presentacion'].sudo().search_count([
            ('company_id', '=', self.env.company.id), ('mayorista_id', '!=', mayorista['id'])], limit=1)
        if otra:
            raise UserError(_("Los productos de esta compañía están vinculados con otro mayorista. "
                              "Borrá esas presentaciones antes de cambiar de cuenta."))
        Token._store(SESSION, data['token'], account_id=mayorista['id'], account_name=mayorista.get('nombre'),
                     user_name=False if usuario.get('es_owner') else usuario.get('nombre'), login_email=email)

    @api.model
    def set_key(self, key):
        """Comprueba la clave y la guarda. `/sync` no dice de quién es, así que
        se compara con la que muestra la sesión: una clave de otro mayorista le
        cambiaría los precios a otro."""
        self._check_admin()
        key = (key or '').strip()
        if not key.startswith(KEY_PREFIX):
            raise UserError(_("Pegá la clave que empieza con «nxmay_», del portal de NexoB2B → API."))
        try:
            activa = self._call('GET', '/store/mayoristas/me/api-key').get('nexo_api_key') or {}
            if (activa.get('key_preview') or '')[:PREVIEW_LEN] != key[:PREVIEW_LEN]:
                raise UserError(_("Esa no es la clave activa del mayorista que inició sesión. Revisá que no se haya generado otra."))
            self._call_key('GET', '/api/v1/mayorista/ordenes', params={'desde': fields.Date.to_string(fields.Date.today())},
                           key=key)
        except NexoError as e:
            raise UserError(e.user_message()) from e
        session = self.env['nexo.token']._get(SESSION)
        self.env['nexo.token']._store(KEY, key, account_id=session.account_id, account_name=session.account_name)

    @api.model
    def get_status(self):
        Token = self.env['nexo.token']
        session, key = Token._get(SESSION), Token._get(KEY)
        if Token._valid_token(SESSION):
            sesion = _("Sesión de %(m)s (%(u)s)", m=session.account_name, u=session.user_name or _("dueño"))
            if session.expires_at:
                sesion = _("%(s)s, hasta el %(f)s", s=sesion,
                           f=fields.Date.context_today(self, session.expires_at).strftime('%d/%m'))
        else:
            sesion = _("Sesión vencida: iniciá sesión de nuevo") if session else _("Sin sesión")
        return {
            'session': bool(Token._valid_token(SESSION)), 'key': bool(key),
            'session_message': sesion,
            'key_message': _("Clave cargada, de %s", key.account_name) if key else _("Sin clave"),
        }

    @api.model
    def test_connection(self):
        partes, ok = [], True
        for nombre, call in (
            (_("Sesión"), lambda: self._call('GET', '/store/mayoristas/me/catalogo', params={'pageSize': 1})),
            (_("Clave"), lambda: self._call_key('GET', '/api/v1/mayorista/ordenes', timeout=15, params={
                'desde': fields.Date.to_string(fields.Date.today())})),
        ):
            try:
                call()
                partes.append(_("%s: anda.", nombre))
            except NexoError as e:
                ok = False
                partes.append(f"{nombre}: {e.user_message()}")
        return {'ok': ok, 'message': " ".join(partes)}

    # ------------------------------------------------------------------
    # Catálogo
    # ------------------------------------------------------------------

    @api.model
    def _fetch_catalog(self):
        """Todo el catálogo del mayorista. Devuelve (listings, completo): la
        paginación ordena solo por nombre y puede saltear alguno."""
        listings, page = {}, 1
        while True:
            data = self._call('GET', '/store/mayoristas/me/catalogo', params={'page': page, 'pageSize': PAGE_SIZE})
            for listing in data.get('listings') or []:
                listings[listing['id']] = listing
            if page >= (data.get('totalPages') or 0) or not data.get('listings'):
                return list(listings.values()), len(listings) >= (data.get('total') or len(listings))
            page += 1

    @api.model
    def _refresh_catalog_if_due(self, force=False):
        """Relee el catálogo antes de mandar, a lo sumo una vez por hora: es lo
        único que dice si NexoB2B cambió las unidades de una presentación. Sin
        sesión, o si falla, se manda igual con lo último leído."""
        if not self.env['nexo.token']._valid_token(SESSION):
            return
        last = self._get('catalogo_at')
        if not force and last and fields.Datetime.now() - fields.Datetime.to_datetime(last) < CATALOG_EVERY:
            return
        try:
            with self.env.cr.savepoint():
                self.env['nexo.mayorista.presentacion']._refresh_catalog()
        except NexoError as e:
            _logger.warning("NexoB2B mayorista (%s): no se pudo releer el catálogo: %s", self.env.company.name, e.kind)

    @api.model
    def _orden(self, orden_id, session_only=False):
        """El detalle de una orden. Con la sesión viene completo; con la clave
        falta la sucursal y el id de cada presentación."""
        if session_only or self.env['nexo.token']._valid_token(SESSION):
            try:
                return self._call('GET', f'/store/mayoristas/me/ordenes/{orden_id}').get('orden') or {}
            except NexoError as e:
                if session_only or e.kind not in ('auth', 'forbidden'):
                    raise
        return self._call_key('GET', f'/api/v1/mayorista/ordenes/{orden_id}').get('orden') or {}

    # ------------------------------------------------------------------
    # Cron
    # ------------------------------------------------------------------

    @api.model
    def _cron_push(self):
        for company in self.env['nexo.token'].sudo().search([('service', '=', KEY)]).company_id:
            if not self._push_enabled(company):
                continue
            try:
                if self._orders_enabled(company):
                    # Lo confirmado en el portal tiene que estar reservado en
                    # Odoo antes de mandar el stock, o se repondría.
                    self.env['sale.order'].with_company(company)._nexo_sync()
                with self.env.cr.savepoint():
                    self.with_company(company)._refresh_catalog_if_due()
                    self.env['nexo.mayorista.presentacion'].with_company(company)._push()
            except NexoError as e:
                _logger.warning("NexoB2B mayorista (%s): no se pudo mandar precio y stock: %s", company.name, e.kind)

    @api.model
    def _cron_approvals(self):
        for company in self.env['nexo.token'].sudo().search([('service', '=', SESSION)]).company_id:
            this = self.with_company(company)
            if not this.env['nexo.token']._valid_token(SESSION):
                continue
            try:
                with self.env.cr.savepoint():
                    this.env['nexo.mayorista.presentacion']._check_approvals()
            except NexoError as e:
                _logger.warning("NexoB2B mayorista (%s): no se pudo leer la aprobación: %s", company.name, e.kind)
