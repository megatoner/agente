"""Preventa Blizka (2026-12-04): la lista de la web descuenta en PORCENTAJE, así que Odoo deja el precio lleno en
price_unit y el 35 % aparte. En el catálogo simple se informa el precio que de verdad se cobra; en los demás no cambia.

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_precio_preventa_catalogo.py
"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
import app.odoo.tools as T  # noqa: E402

CONTACTO, VAR = 100, 9001


class FakeOdoo:
    def __init__(self, con_terminos):
        self.con_terminos = con_terminos

    def search_read(self, model, domain=None, fields=None, limit=80, *a, **kw):
        if model == 'product.template':
            if any(isinstance(c, (list, tuple)) and c[0] == 'jpc_search_exact_ids' for c in (domain or [])):
                return [{'id': 1}] if self.con_terminos else []
            return [{'id': 7262, 'name': 'Colchón Híbrido Índigo', 'jpc_pos_name': 'BLZ-IND', 'categ_id': [1, 'C'],
                     'public_categ_ids': [], 'website_url': '/shop/indigo', 'default_code': False,
                     'list_price': 1199900}]
        if model == 'product.product':
            base = {'name': 'Colchón Híbrido Índigo', 'product_tmpl_id': [7262, 'x'], 'qty_available': 0,
                    'jpc_pos_name': False, 'default_code': False}
            return [dict(base, id=VAR, display_name='Colchón Híbrido Índigo (140x190)',
                         website_url='/shop/indigo?attribute_values=2234,2243,2238'),
                    dict(base, id=VAR + 1, display_name='Colchón Híbrido Índigo (160x190)',
                         website_url='/shop/indigo?attribute_values=2235,2238,2243')]
        return []

    def read(self, model, ids, fields=None, **kw):
        if model == 'res.partner':
            return [{'id': i, 'commercial_partner_id': [i, 'x']} for i in ids]
        if model == 'sale.order.line':
            return [{'price_unit': 1199900, 'discount': 35, 'price_total': 779935, 'price_subtotal': 655407,
                     'product_id': [VAR, 'Colchón Híbrido Índigo'], 'product_uom_qty': 1}]
        if model == 'sale.order':
            return [{'id': 501, 'name': 'S501', 'partner_id': [CONTACTO, 'x'], 'state': 'draft', 'order_line': [1],
                     'amount_untaxed': 655407, 'amount_tax': 124528, 'amount_total': 779935, 'date_order': ''}]
        return []

    def create(self, model, vals, **kw):
        return 1

    def __getattr__(self, name):
        return lambda *a, **k: []


ok, fail = [], []


def check(n, c, d=''):
    (ok if c else fail).append(n)
    print(f"  [{'OK ' if c else 'FALLA'}] {n}{(' — ' + d) if d and not c else ''}")


def correr(contexto, con_terminos, tool, args):
    T._CATALOGO_SIMPLE_CACHE.clear()
    with patch.object(T, 'get_odoo_client', return_value=FakeOdoo(con_terminos)):
        tools = {t.name: t for t in T.create_odoo_tools(dict({'partner_id': CONTACTO}, **contexto))}
        return str(tools[tool].invoke(args))


BLIZKA = {'bot_website_id': 7, 'bot_cotiza_sin_stock': True, 'bot_site_url': 'https://tienda.test'}
precio = {'product_id': VAR, 'partner_id': CONTACTO}
solo_precio = lambda s: s.split('Precio unitario:')[1].split('(')[0] if 'Precio unitario:' in s else s

s = correr(BLIZKA, False, 'obtener_precio', precio)
check('obtener_precio en Blizka: unitario con el 35 %', '779' in solo_precio(s) and 'antes' in s, s)
for tool, args in [('buscar_referencias_mensaje', {'mensaje': 'colchon indigo 140x190'}),
                   ('buscar_producto', {'referencia': 'colchon indigo'})]:
    s = correr(BLIZKA, False, tool, args)
    check(f'{tool} en Blizka muestra el precio de preventa como PRECIO_x1',
          '779' in s.split('PRECIO_x1:')[1].split('|')[0], s)
s = correr(BLIZKA, False, 'obtener_cotizacion', {'order_id': 501})
linea = next((ln for ln in s.splitlines() if ln.strip().startswith('•')), s)
check('obtener_cotizacion en Blizka: la línea muestra el unitario con descuento', '779' in linea and '199' not in linea, s)
s = correr(BLIZKA, False, 'buscar_producto', {'referencia': 'colchon indigo'})
check('buscar_producto en Blizka usa el nombre, no el código corto', 'Índigo' in s and 'BLZ-IND' not in s, s)
for tool, args in [('buscar_referencias_mensaje', {'mensaje': 'colchon indigo 140x190'}),
                   ('buscar_producto', {'referencia': 'colchon indigo'})]:
    s = correr(BLIZKA, False, tool, args)
    check(f'{tool} en Blizka da también el precio de lista y el descuento',
          'PRECIO_LISTA:' in s and '199' in s and 'DESCUENTO:35%' in s and 'muéstrale los dos' in s, s)
    s2 = correr(BLIZKA, False, tool, args)
    check(f'{tool} en Blizka da el enlace con solo la medida elegida',
          'URL_MEDIDA:https://tienda.test/shop/indigo?attribute_values=2234' in s2
          and 'attribute_values=2234,' not in s2, s2)
    s = correr({}, True, tool, args)
    check(f'{tool} en bot sin restricción: sin precio de lista', 'PRECIO_LISTA' not in s, s)
s = correr({'bot_website_id': 1}, True, 'obtener_precio', precio)
check('catálogo con términos (Megatoner): sin cambio', '199' in solo_precio(s) and 'antes' not in s, s)
s = correr({}, True, 'obtener_precio', precio)
check('bot sin restricción: sin cambio', '199' in solo_precio(s) and 'antes' not in s, s)

print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
