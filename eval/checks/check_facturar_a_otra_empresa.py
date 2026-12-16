"""El pedido a nombre de otra empresa del grupo (caso Alejandro Pineda, canal 4302, 2026-12-16).

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_facturar_a_otra_empresa.py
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
    """Contacto 5 de la empresa 50; la miembro es la 60."""
    def __init__(self, res=None):
        self.res, self.creadas, self.rpc = res, [], []

    def execute_kw(self, model, method, args=None, kwargs=None):
        self.rpc.append((method, args))
        if method == 'jwb_ids_del_cliente':
            return [i for i in args[-1] if i in (5, 50)]
        if method == 'jwb_facturar_a_empresa':
            if self.res is None:
                raise RuntimeError('caído')
            return self.res
        return []

    def read(self, model, ids, fields=None, **k):
        if model == 'res.partner':
            return [{'id': i, 'name': 'X', 'commercial_partner_id': [60 if i == 60 else 50, 'E']} for i in ids]
        if model == 'sale.order':
            return [{'id': 9, 'name': 'S9', 'state': 'draft', 'amount_total': 100, 'partner_id': [50, 'E']}]
        return []

    def search_read(self, model, domain=None, fields=None, **k):
        return self.read(model, [5]) if model == 'res.partner' else []

    def create(self, model, vals, *a, **k):
        self.creadas.append((model, vals))
        return 9

    def __getattr__(self, name):
        return lambda *a, **k: []


def tools(fake, **ctx):
    with patch.object(T, 'get_odoo_client', return_value=fake):
        return {x.name: x for x in T.create_odoo_tools(
            dict({'channel_id': 77, 'partner_id': 5, 'bot_id': 2}, **ctx))}


def cliente_de_la_cotizacion(f, t):
    try:
        t['crear_cotizacion'].invoke({'partner_id': 5})
    except Exception as e:
        print('   (crear_cotizacion:', e, ')')
    return [v.get('partner_id') for m, v in f.creadas if m == 'sale.order'][-1:]


f = Fake()
check('sin empresa en uso, va a la del contacto', cliente_de_la_cotizacion(f, tools(f)) == [50])
f = Fake()
t = tools(f, empresas_pedido={'propia': 'E', 'en_uso_id': 60, 'en_uso': 'M', 'relacionadas': ['M']})
check('con empresa en uso, va a ella', cliente_de_la_cotizacion(f, t) == [60])
f = Fake({'ok': True, 'empresa_id': 60, 'mensaje': 'listo M'})
t = tools(f)
r = t['facturar_a_otra_empresa'].invoke({'empresa': 'M'})
check('devuelve lo que dice Odoo y pide contarlo', 'listo M' in r and 'cuéntaselo tú' in r)
check('llama al canal correcto', ('jwb_facturar_a_empresa', [[77], 'M', 'actual']) in f.rpc)
check('vale en el mismo turno', cliente_de_la_cotizacion(f, t) == [60])
f.res = {'ok': True, 'empresa_id': 0, 'mensaje': 'propia'}
t['facturar_a_otra_empresa'].invoke({'empresa': 'E'})
check('puede volver a la propia', cliente_de_la_cotizacion(f, t) == [50])
f = Fake({'ok': True, 'empresa_id': 0, 'mensaje': 'propia'})
t = tools(f, empresas_pedido={'propia': 'E', 'en_uso_id': 0, 'relacionadas': ['M'], 'por_elegir': True})
r = t['crear_cotizacion'].invoke({'partner_id': 5})
check('sin elegir empresa no crea la cotización y pide preguntar', not f.creadas and '¿Para cuál empresa' in r)
t['facturar_a_otra_empresa'].invoke({'empresa': 'E', 'para': 'nuevo'})
check('elegida la propia, ya la crea', cliente_de_la_cotizacion(f, t) == [50])
r = tools(Fake())['facturar_a_otra_empresa'].invoke({'empresa': 'M'})
check('si Odoo falla: no confirmar y escalar', 'NO confirmes' in r and 'escalar_a_asesor' in r)
print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
