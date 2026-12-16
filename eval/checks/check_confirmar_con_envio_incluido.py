"""Al confirmar un pedido que YA lleva el domicilio no se vuelve a preguntar la entrega (canal 1847, 2026-12-16).

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_confirmar_con_envio_incluido.py
"""
import inspect
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.agents.executor as X  # noqa: E402
import app.odoo.tools as T  # noqa: E402

fallas = 0


def check(nombre, cond):
    global fallas
    fallas += not cond
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


class Fake:
    def __init__(self, envio):
        self.envio = envio

    def execute_kw(self, model, method, args=None, kwargs=None):
        return list(args[-1]) if method == 'jwb_ids_del_cliente' else True

    def _orden(self):
        return [{'id': 9, 'name': 'S9', 'state': 'draft', 'amount_total': 89000, 'partner_id': [5, 'X']}]

    def read(self, model, ids, fields=None, **k):
        return self._orden() if model == 'sale.order' else []

    def search_read(self, model, domain=None, fields=None, *a, **k):
        if model == 'sale.order':
            return self._orden()
        return [{'id': 1}] if model == 'sale.order.line' and self.envio else []

    def __getattr__(self, name):
        return lambda *a, **k: []


def confirmar(envio):
    with patch.object(T, 'get_odoo_client', return_value=Fake(envio)):
        t = {x.name: x for x in T.create_odoo_tools({'channel_id': 77, 'partner_id': 5, 'bot_id': 2})}
        return t['confirmar_orden'].invoke({'order_id': 9})


r = confirmar(True)
check('con domicilio en el pedido lo dice', 'confirmada' in r and 'ENVIO_YA_INCLUIDO' in r)
r = confirmar(False)
check('sin domicilio no lo dice: el control sigue actuando', 'confirmada' in r and 'ENVIO_YA_INCLUIDO' not in r)
check('los dos controles del executor lo respetan', inspect.getsource(X).count('"ENVIO_YA_INCLUIDO" not in') == 2)
sys.exit(1 if fallas else 0)
