# Para el equipo de NexoB2B. De Nexo-odoo, 25 de diciembre de 2026

Vamos a conectar a un **mayorista** que usa Odoo: precio, stock, productos nuevos y el pedido hasta la entrega. Leímos el código del 24/12 (`444a030`); no lo probamos contra producción. Para hacerlo solo con la clave `nxmay_` faltan estas cosas.

## 1. `PUT /api/v1/mayorista/ordenes/:id` cambia el estado y nada más (prioridad alta)
El `PUT /store/mayoristas/me/ordenes/:id` del portal hace esto y el de la clave no:
- Controla y descuenta stock al confirmar, y lo devuelve al cancelar.
- Avisa al comercio (`notificarCambioEstado`).
- Carga el pedido en la cuenta corriente al salir (`cargarPedido`) y lo revierte al devolver.
- Impide cancelar un pedido facturado.
- Pide `cantidad_bultos` para `listo`, y guarda peso, `numero_guia` y `mensaje_mayorista`.

**Afecta hoy a cualquier ERP que use esa ruta:** el comercio no se entera, y un pedido en cuenta corriente sale sin quedar anotado.

**Pedimos** que las dos rutas usen la misma función.

## 2. Un pedido devuelto y reenviado pierde `presentacion_id` (prioridad alta)
`POST /store/ordenes/:id/reenviar` borra los renglones y los crea de nuevo sin `presentacion_id` ni `listing_id`. `descontarStockDePedido` saltea los renglones sin `presentacion_id`, así que al confirmar ese pedido **no se descuenta stock**, tampoco desde el portal.

## 3. `sync` con el EAN del producto puede tocar varias presentaciones (prioridad alta)
Sin `ean_propio` que coincida, `POST /api/v1/mayorista/sync` actualiza **todas** las presentaciones con `factor = 1`. Hay cajas cargadas con factor 1 («Vino Reserva Malbec 750 Ml Las Perdices», informado el 23/11): un ERP que mande el EAN de la botella le pone a la caja el precio de la botella.

**Pedimos** que, si coincide más de una, no actualice ninguna y lo informe en `errores`. Odoo ya lo evita de su lado: en ese caso no manda nada y pide un SKU.

## 4. Lo que falta con la clave (prioridad media)
- Leer el catálogo propio, con id de presentación, SKU, EAN, factor, precio, stock y estado.
- Buscar en el maestro por EAN, agregar un producto y proponer uno nuevo.
- Subir la factura o el remito, y crear el envío (`despachar`).

Mientras tanto usamos la sesión del portal, que vence a los 7 días: el mayorista tiene que volver a entrar todas las semanas.

## 5. En `GET /api/v1/mayorista/ordenes` (prioridad media)
- `presentacion_id` en cada renglón. Hoy solo vienen `sku` y `ean`, y un renglón sin SKU no dice si es la botella o la caja.
- `actualizadas_desde`. Hoy `desde` filtra por fecha de creación, con tope de 200 y sin páginas: una cancelación del comercio se ve solo releyendo todo.
- Sucursal de entrega, transporte y medio de pago. El detalle no trae la sucursal.

## 6. Una clave por sistema (prioridad baja)
`POST /store/mayoristas/me/api-key` anula la clave anterior. Un mayorista con dos sistemas conectados corta uno al generar la del otro.

## 7. Dos detalles
- `PUT` y `DELETE /store/mayoristas/me/catalogo/:listing_id` leen `app_metadata.mayorista_id`, que el login no pone: contestarían siempre 401.
- ¿Los costos de medio de pago y de transporte de la orden incluyen IVA? Lo necesitamos para facturar.
