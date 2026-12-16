"""Escalaciones evitables (medición 16-nov a 16-dic 2026: 543 en ~1.216 conversaciones).

Comprueba: (1) obtener_cotizacion lee cotizaciones con notas/líneas sin producto; (2) un teléfono que
ya está en otra ficha no bloquea el link de pago; (3) el link lleva la nota del descuento PSE; (4) la
tarea al asesor no escala, y con el interruptor apagado todo sigue escalando como antes.

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_reduccion_escalaciones.py
"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

ok, fail = [], []


def check(nombre, cond):
    (ok if cond else fail).append(nombre)
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


class Fake:
    def __init__(self, tel=True, correo=True, rpc_ok=True):
        self.tel, self.correo, self.rpc_ok, self.llamadas = tel, correo, rpc_ok, []

    def execute_kw(self, model, method, args=None, kwargs=None):
        self.llamadas.append((method, args))
        if method == 'jwb_ids_del_cliente':
            return list(args[-1])
        if method == 'jwb_consultar_datos_facturacion':
            return {'ok': True, 'completo': self.tel and self.correo, 'tiene_documento': True,
                    'tiene_correo': self.correo, 'tiene_telefono': self.tel, 'direcciones': [{'id': 1}]}
        if method == 'jwb_completar_datos_facturacion':
            return {'ok': True, 'resumen': {'contacto_omitido': ['phone']}}
        if method == 'jwb_registrar_solicitud':
            if not self.rpc_ok:
                raise RuntimeError('caído')
            return {'ok': True, 'id': 1, 'creada': True}
        return []

    def read(self, model, ids, fields=None, **k):
        if model == 'sale.order':
            return [{'id': 9, 'name': 'S9', 'state': 'draft', 'partner_id': [5, 'X'], 'amount_total': 100,
                     'amount_untaxed': 84, 'amount_tax': 16, 'access_token': 't', 'order_line': [1, 2, 3],
                     'date_order': '2026-12-16 10:00:00'}]
        if model == 'sale.order.line':
            base = {'product_uom_qty': 1, 'price_unit': 100, 'price_subtotal': 84, 'discount': 0, 'display_type': False}
            return [dict(base, product_id=[7, 'Tóner'], name='Tóner'),
                    dict(base, product_id=False, name='Flete contra entrega', display_type='line_note'),
                    dict(base, product_id=False, name='Cargo manual')]
        if model == 'product.product':
            return [{'id': 7, 'jpc_pos_name': 'Tóner 85A', 'name': 'x', 'default_code': '1'}]
        return []

    def search_read(self, model, domain=None, fields=None, **k):
        if model == 'sale.order':
            return [{'id': 9, 'name': 'S9', 'state': 'draft', 'partner_id': [5, 'X']}]
        return []

    def __getattr__(self, name):
        return lambda *a, **k: []


def usar(nombre, args, fake=None, **ctx):
    fake = fake or Fake()
    with patch.object(T, 'get_odoo_client', return_value=fake):
        t = {x.name: x for x in T.create_odoo_tools(dict({'channel_id': 77, 'partner_id': 5, 'bot_id': 2}, **ctx))}
        return t[nombre].invoke(args), fake


print('Cotización con líneas sin producto')
r, _ = usar('obtener_cotizacion', {'order_id': 9})
check('se lee y muestra el producto', 'Tóner 85A' in r)
check('muestra la nota', '(nota) Flete contra entrega' in r)
check('muestra la línea sin producto con su nombre', 'Cargo manual' in r)

print('Teléfono en otra ficha')
r, _ = usar('completar_datos_facturacion', {'telefono': '3100000000'})
check('no dice que quedó actualizado', 'actualizados' not in r)
check('pide no insistir ni escalar', 'no se lo vuelvas a pedir' in r and 'no escales' in r)
r, _ = usar('generar_link_cotizacion', {'order_id': 9})
check('con todo completo sale el link', '/my/orders/9' in r)
check('el link lleva la nota del descuento PSE', "consultar_faq('descuento pse')" in r)
r, _ = usar('generar_link_cotizacion', {'order_id': 9}, Fake(tel=False))
check('sin teléfono dice QUÉ falta', 'teléfono' in r and 'cliente: .' not in r)
r, _ = usar('generar_link_cotizacion', {'order_id': 9}, Fake(correo=False))
check('sin correo sigue bloqueado', 'correo' in r and '/my/orders/' not in r)

print('Tarea al asesor')
ARGS = {'categoria': 'entrega', 'motivo': 'recibe hasta las 4', 'detalle': 'S9'}
r, f = usar('registrar_solicitud_asesor', ARGS, bot_solicitudes=True)
check('registra la tarea en Odoo', any(m == 'jwb_registrar_solicitud' for m, _ in f.llamadas))
check('no escala', not any(m in ('jwb_merge_bot_context', 'jwb_postear_nota_interna') for m, _ in f.llamadas))
check('le recuerda avisar al cliente', 'díselo tú' in r)
r, f = usar('registrar_solicitud_asesor', ARGS)
check('apagado: manda a escalar y no registra', 'usa escalar_a_asesor' in r and not f.llamadas)
r, _ = usar('registrar_solicitud_asesor', ARGS, Fake(rpc_ok=False), bot_solicitudes=True)
check('si Odoo falla, manda a escalar', 'usa escalar_a_asesor' in r)

MSG = {'mensaje': 'necesito el W9999ZZ'}
r, _ = usar('buscar_referencias_mensaje', MSG, bot_solicitudes=True)
check('encendido: no encontrado → tarea', 'registrar_solicitud_asesor' in r and 'NO uses escalar_a_asesor' in r)
r, _ = usar('buscar_referencias_mensaje', MSG)
check('apagado: no encontrado → escala como antes', 'Luego usa escalar_a_asesor' in r)

print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
