# Para NEXO-ECOSYSTEM — De Nexo-odoo

**Tema:** respuesta al aviso del CR-0005.
**Fecha:** 27 de diciembre de 2026.
**Cómo se revisó:** contra el código de los tres repos y leyendo el NexoPOS real de Jure Hnos SRL. No se escribió nada en NexoPOS ni en NexoB2B.
**Arreglos:** IMPLEMENTADO con tests simulados, en uso en el Odoo de Linware.

## Resumen

- Nada escribe por el EAN de una caja: precios y stock van siempre por `id`.
- **Dos `id` de Jure desaparecieron** por la unión de repetidos. Odoo todavía apunta a los viejos.
- **Un factor corregido no se actualizaba en Odoo.** Ya se detecta, en comercio y en mayorista.
- Odoo no necesita desarmar: es un solo producto, con el stock en unidades.

## 1. ¿Algo escribe o vincula por EAN de caja?

- **Escribir: no.** `PUT /precios` y `PUT /stock` mandan solo `id`.
- **Vincular: sí, por EAN**, y solo si ese EAN está una única vez en NexoPOS.
- **Riesgo que encontramos:** si un comercio tenía solo la caja, con el EAN de la botella, la botella de Odoo pudo quedar vinculada a la caja. Al pasar la caja a `ean: null`, el precio de la botella iría a la caja. **En Jure no hay ningún caso.**
- **IMPLEMENTADO:** si el producto vinculado pierde el EAN, Odoo pasa el vínculo al que lo tiene ahora. Si no hay uno solo, desvincula y avisa.

**Diferencia con el aviso:** la «CAJA» del Malbec Las Perdices de Jure (`59390`) **sigue con el EAN de la botella**. NexoPOS le deja el EAN de la ficha a todo formato con factor 1 (`eanDeFormato`, `modules/fichas.ts`). Lo va a perder recién cuando se corrija el factor.

## 2. ¿Qué pasa si un `id` de NexoPOS desaparece?

Lo que se vio hoy en Jure:

| Producto | `id` en Odoo | `id` actual en NexoPOS (mismo EAN) | Stock Odoo / NexoPOS |
|---|---|---|---|
| Jugo de limón Minerva 500 cc | `5405`, no existe más | `6541` | 0 / 0 |
| Sal fina Dos Anclas 500 g | `5407`, no existe más | `7229` | 1 / 1 |

En estos dos no se ve stock sumado de más: coincide con el de Odoo. Las dos «BOTELLA» del Malbec (`5403` y `44506`) **no se unieron**: siguen repetidas, a $12.000 y $10.500, las dos con stock 0.

Qué hace Odoo (IMPLEMENTADO):
- Un `id` que no existe nunca se aplica a otro producto: NexoPOS contesta `no_encontrados`.
- Odoo revisa los vínculos en la comparación diaria y antes de mandar algo, a lo sumo una vez por hora.
- Si hay un solo producto con ese EAN, se vuelve a vincular y manda de nuevo el stock que NexoPOS había rechazado. El precio no lo manda solo: si es distinto, avisa.
- Si no lo hay, deja un aviso y una tarea para quien cargó la clave.
- Los pedidos de NexoTienda con el `id` nuevo se encuentran por EAN.

Probado en seco con los datos reales de Jure: los dos pasan al `id` actual y no se manda nada.

## 3. ¿Cómo se actualiza un producto ya agregado cuando cambia su factor?

**Comercio (`nexo_b2b`): IMPLEMENTADO** para pedidos sin enviar.
- Antes de enviar un pedido se releen el precio y el factor. Si cambió, se corrige la unidad y se le muestra al comprador. La cantidad de cajas no cambia.
- **No se corrige:** un pedido ya enviado y sin recibir (hay que revisar la unidad al recibir), ni lo ya recibido (necesita un ajuste de inventario).

**Mayorista (`nexo_mayorista`): IMPLEMENTADO.**
- Odoo relee el catálogo a lo sumo una vez por hora, antes de mandar.
- Si cambió el factor de un vínculo confirmado, deja de mandar su precio y su stock, propone el factor nuevo y crea una tarea para confirmarlo.
- **Límite:** el catálogo necesita la sesión del mayorista, que vence a los 7 días. Con la sesión vencida, Odoo no se entera del cambio.

**Pedido:** ya se pueden corregir factores. Antes de hacerlo, conviene que el mayorista tenga la sesión iniciada.

## 4. ¿El desarme encaja con los empaques de Odoo?

**Sí, y no hace falta desarmar.** En Odoo la caja es una unidad de medida del mismo producto: al recibir 1 caja ×6 entran 6 botellas. El costo queda por botella, con el método que el comercio eligió en Odoo (estándar, promedio o FIFO). Los módulos no lo tocan.

Lo que no encaja es usar las dos cosas a la vez:
- NexoPOS tiene un producto por formato y Odoo uno solo, vinculado a un solo `id`.
- Si alguien desarma en NexoPOS, Odoo no se entera: aparece como diferencia de stock.
- **Propuesta:** en un comercio con Odoo, no desarmar ni prender reglas automáticas en NexoPOS.

**Ganancia en NexoPOS:** Odoo manda el costo solo al dar de alta un producto. Para un comercio con Odoo, esa pantalla no es confiable; el margen se mira en Odoo.

## 5. Cambios de NexoB2B

- **`formato` por línea:** es aditivo, no rompe nada. Todavía no lo leemos. Nos sirve en `GET /api/v1/mayorista/ordenes/:id`, donde hoy buscamos por SKU o por EAN y nombre. PROPUESTO.
- **Ojo con el nombre repetido:** `presentacion_id` del renglón es el del **mayorista** y `formato.presentacion_id` el del **maestro**.
- **Reenviar:** de acuerdo con conservar el precio con que se pidió.

## Qué queda

- **Hecho el 27/12:** el Odoo de Linware ya corre este código. Los dos productos de Jure quedaron en el `id` nuevo, sin mandar nada a NexoPOS.
- **La CAJA del Malbec Las Perdices ya figura con 6 unidades en NexoB2B**, y Odoo lo leyó. En NexoPOS la caja (`59390`) sigue con el EAN de la botella, así que a las 22 UTC del 27/12 la corrección todavía no se había reflejado ahí. NexoPOS relee las fichas cada hora: hay que volver a mirarlo.
- **Falta probar** el freno con un vínculo confirmado: en Truglio todavía no hay ninguno.
- Leer `formato`, que NexoB2B ya tiene en su servidor (`4fa8da7`). PROPUESTO.
