"""«Cotizar sin existencias» (preventa Blizka, 2026-12-04): con la opción del bot, un producto sin
inventario se muestra SOBRE PEDIDO y se puede agregar a la cotización; sin ella sigue AGOTADO.

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_cotizar_sin_existencias.py
"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

CONTACTO, PEDIDO, TMPL, VAR = 100, 501, 7262, 9001


class FakeOdoo:
    def __init__(self):
        self.creadas = []

    def search_read(self, model, domain=None, fields=None, limit=80, *a, **kw):
        domain = domain or []
        if model == 'product.template':
            if any(isinstance(c, (list, tuple)) and c[0] == 'jpc_search_exact_ids' for c in domain):
                return []  # catálogo simple
            return [{'id': TMPL, 'name': 'Colchón Híbrido Índigo', 'jpc_pos_name': False,
                     'categ_id': [1, 'Colchones'], 'public_categ_ids': [], 'website_url': '/shop/indigo',
                     'default_code': False, 'list_price': 1199900}]
        if model == 'product.product':
            return [{'id': VAR, 'display_name': 'Colchón Híbrido Índigo (140x190)', 'name': 'Colchón Híbrido Índigo',
                     'product_tmpl_id': [TMPL, 'x'], 'qty_available': 0, 'jpc_pos_name': False,
                     'default_code': False}]
        if model == 'sale.order':
            return [{'id': PEDIDO, 'name': 'S501', 'partner_id': [CONTACTO, 'x'], 'state': 'draft'}]
        return []

    def read(self, model, ids, fields=None, **kw):
        if model == 'res.partner':
            return [{'id': i, 'commercial_partner_id': [i, 'x']} for i in ids]
        if model == 'sale.order.line':
            return [{'price_unit': 1199900, 'price_total': 1199900}]
        if model == 'sale.order':
            return [{'id': PEDIDO, 'name': 'S501', 'partner_id': [CONTACTO, 'x'], 'state': 'draft',
                     'amount_total': 1199900}]
        if model == 'product.product':
            return [{'id': VAR, 'name': 'Colchón Híbrido Índigo', 'jpc_pos_name': False, 'default_code': False}]
        return []

    def create(self, model, vals, **kw):
        self.creadas.append((model, vals))
        return 1

    def __getattr__(self, name):
        return lambda *a, **k: []


ok, fail = [], []


def check(n, c, d=''):
    (ok if c else fail).append(n)
    print(f"  [{'OK ' if c else 'FALLA'}] {n}{(' — ' + d) if d and not c else ''}")


def correr(sin_stock, tool, args):
    ctx = {'partner_id': CONTACTO, 'bot_website_id': 7, 'bot_warehouse_id': 37, 'bot_cotiza_sin_stock': sin_stock}
    fake = FakeOdoo()
    T._CATALOGO_SIMPLE_CACHE.clear()
    with patch.object(T, 'get_odoo_client', return_value=fake):
        tools = {t.name: t for t in T.create_odoo_tools(ctx)}
        salida = str(tools[tool].invoke(args))
    return salida, [v for m, v in fake.creadas if m == 'sale.order.line' and v.get('order_id') == PEDIDO]


linea = {'order_id': PEDIDO, 'product_id': VAR, 'cantidad': 1}
salida, lineas = correr(False, 'agregar_linea_cotizacion', linea)
check('sin la opción, un agotado NO entra a la cotización', 'AGOTADO' in salida and not lineas, salida)
salida, lineas = correr(True, 'agregar_linea_cotizacion', linea)
check('con la opción, se agrega la línea', 'AGOTADO' not in salida and len(lineas) == 1, salida)

for tool, args in [('buscar_referencias_mensaje', {'mensaje': 'colchon indigo 140x190'}),
                   ('buscar_producto', {'referencia': 'colchon indigo'})]:
    salida, _ = correr(False, tool, args)
    check(f'{tool} sin la opción marca AGOTADO', 'AGOTADO' in salida and 'SOBRE PEDIDO' not in salida, salida)
    salida, _ = correr(True, tool, args)
    check(f'{tool} con la opción dice SOBRE PEDIDO', 'SOBRE PEDIDO' in salida and 'AGOTADO' not in salida
          and 'nunca prometas fecha' in salida, salida)

print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
