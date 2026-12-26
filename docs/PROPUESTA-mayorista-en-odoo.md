# Propuesta: un mayorista de NexoB2B que usa Odoo

25/12/2026. Las tres etapas están **PARCIALES**: programadas y probadas solo con NexoB2B simulado (DEC-026, DEC-027 y DEC-028). Sale de leer el código de NexoB2B del 24/12/2026 (`444a030`), no de probar contra producción.

Módulo nuevo `nexo_mayorista`, sobre `nexo_core` y `sale_stock`. No depende de `nexo_b2b`, que es el lado del comercio: una empresa puede instalar uno o los dos.

## Las dos llaves de NexoB2B
| | Clave de API del mayorista (`nxmay_`) | Sesión del portal (JWT) |
|---|---|---|
| Vence | No | A los 7 días |
| Precio y stock masivo (hasta 5000 por llamada) | Sí | De a una presentación |
| Leer órdenes | Sí | Sí |
| Cambiar el estado | Sí, pero **incompleto** | Completo |
| Catálogo propio, proponer productos, despacho, subir la factura | No existe | Sí |

**Cambiar el estado con la clave solo escribe el estado.** Con la sesión del portal, además:
- controla y descuenta el stock al confirmar, y lo devuelve al cancelar;
- avisa al comercio (mail, push y WhatsApp);
- carga el pedido en la cuenta corriente cuando sale;
- guarda bultos, peso, número de guía y el mensaje de una devolución.

**Recomendación:** la clave para lo automático (precio, stock, traer órdenes) y la sesión para lo que hace una persona (estados, productos nuevos, factura). La contraseña no se guarda (DEC-003): hay que volver a entrar cada 7 días. Si la sesión venció, el cambio de estado queda pendiente y se avisa. Cuando NexoB2B complete la clave (`PARA-NEXOB2B_de-NEXO-ODOO_api-de-mayorista.md`), se deja la sesión de lado.

## 1. Vincular los productos
- Se lee el catálogo del mayorista (`GET /store/mayoristas/me/catalogo`) y se propone el vínculo por SKU o EAN. El mayorista confirma.
- El vínculo es por **presentación**: botella y caja son dos renglones en NexoB2B, y en Odoo son un producto con su factor.
- Arranca en «solo lee», como `nexo_pos` (DEC-018): primero muestra las diferencias, y escribe cuando se lo prende.

## 2. Precio y stock
- **Precio:** el de la lista de Odoo que se elija, neto sin IVA y por presentación. Los descuentos por comercio siguen en las listas de NexoB2B, que se aplican encima.
- **Stock:** lo libre del depósito elegido (a mano menos reservado), dividido por el factor y redondeado para abajo. Se manda el valor total, no la diferencia: repetir un envío no hace daño.
- Sale cada 5 minutos, solo lo que cambió desde el último envío. Con «Recibir órdenes» prendido, además hay un repaso completo por día, salvo que haya una orden confirmada en NexoB2B y sin confirmar en Odoo: mandaría de nuevo unidades ya vendidas.
- **Límite conocido:** NexoB2B lleva el stock de cada presentación por separado. Con 12 unidades, ofrece 12 botellas y también 1 caja de 12. Hasta el próximo envío podría vender las dos. Se puede poner un margen de seguridad.

## 3. Proponer productos nuevos
- Desde el producto de Odoo, «Publicar en NexoB2B». Primero se busca el EAN: si ya está en el maestro, se agrega al catálogo y no se propone nada.
- Si no está, se propone con nombre, marca, IVA, foto (hasta 1,5 MB) y pasillo, rubro y subrubro elegidos de la lista de NexoB2B.
- Queda «pendiente» hasta que lo apruebe el administrador de NexoB2B. Odoo lo consulta cada hora y avisa si se aprobó o se rechazó.

## 4. La orden, de punta a punta
El cron la trae cada minuto. No se usa el webhook: no viene firmado, avisa solo la orden nueva y obliga a tener Odoo abierto a internet.

| En Odoo | En NexoB2B |
|---|---|
| Entra como presupuesto; el cliente se busca por CUIT y se crea si falta | `cargada` |
| «Confirmar» | `confirmado` |
| «Devolver» con mensaje al comercio | `devuelto` |
| Empezar a preparar la entrega | `armando` |
| Entrega preparada, con cantidad de bultos | `listo` |
| Validar la entrega, con número de guía | `en_transporte`, y se crea el seguimiento |
| Retiro en el local | de `listo` a `entregado` |
| «Entregado», o el comercio confirma que lo recibió | `entregado` |
| Factura publicada: sube el PDF | marca «facturada» |

- **Precios:** se respetan los de la orden. Odoo no los recalcula.
- **Confirmar es todo o nada.** Odoo confirma y, en la misma operación, lo pide a NexoB2B; si lo rechaza (por ejemplo, sin stock), Odoo deshace lo suyo.
- **La entrega no se frena.** Si al validarla la sesión está vencida o no hay internet, el aviso queda pendiente y se reintenta cada minuto.
- **Entrega parcial:** NexoB2B no la tiene. Se avisa «en camino» cuando sale la última parte.
- **Cancelación o reenvío del comercio:** Odoo lo ve en la próxima consulta. Si reenvía una orden devuelta, se actualizan los renglones.
- **Un renglón sin vincular** no frena la orden: entra marcado y no deja confirmar hasta resolverlo.

## Etapas
1. Conexión, vínculo, precio y stock.
2. Órdenes, de `cargada` a `entregado`, y la factura.
3. Proponer productos.

Queda afuera por ahora: cobranzas y cuenta corriente, aceptar comercios nuevos, listas de precio por comercio, rutas y vendedores.

## Pendiente de validar
- Si los costos de medio de pago y transporte de la orden llevan IVA. El código los suma al total sin separarlo.
- La primera prueba real, con «Mayorista de Prueba». La hace German.
- Generar una clave nueva **anula la anterior**: si el mayorista ya tiene otro sistema conectado, se corta.
