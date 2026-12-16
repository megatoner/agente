"""Una dirección que el cliente ya dictó o eligió no se le vuelve a preguntar.

Caso Juan Carlos Gomez (canal 6318, 2026-12-16): tocó «domicilio», dictó la dirección, quedó
guardada y fijada en el pedido S72222, y MIA volvió a preguntarle la entrega. La causa:
`consultar_datos_facturacion` respondía «1 sola, confirmar con el cliente si es esta» aunque
el cliente la hubiera acabado de dar.

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_direccion_dictada_no_se_repregunta.py
"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

DIR = {'id': 5, 'etiqueta': 'Principal', 'calle': 'CR 54 54 59', 'ciudad': 'Medellín', 'codigo_postal': '050010'}
OTRA = dict(DIR, id=6, calle='CL 10 20 30')
ok, fail = [], []


def check(nombre, cond):
    (ok if cond else fail).append(nombre)
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


class FakeOdoo:
    def __init__(self, confirmada=None, direcciones=(DIR,), orden=True):
        self.confirmada, self.direcciones, self.orden = confirmada, list(direcciones), orden

    def execute_kw(self, model, method, args=None, kwargs=None):
        if method == 'jwb_consultar_datos_facturacion':
            res = {'ok': True, 'completo': True, 'tiene_documento': True, 'tipo_documento': 'NIT',
                   'numero_documento': '1', 'nombre': 'X', 'tiene_correo': True, 'correo': 'x@example.invalid',
                   'tiene_telefono': True, 'telefono': '1', 'payment_term': 'Pago de Contado',
                   'es_credito': False, 'escribe_la_empresa': False, 'direcciones': self.direcciones}
            if self.confirmada is not None:
                res['direccion_confirmada_id'] = self.confirmada
            return res
        if method == 'jwb_completar_datos_facturacion':
            return {'ok': True, 'resumen': {'direccion': dict(
                DIR, partner_id=5, geocodificado=True, ya_existia=False, orden_actualizada=self.orden)}}
        return []

    def __getattr__(self, name):
        return lambda *a, **k: []


def tool(nombre, fake, args):
    with patch.object(T, 'get_odoo_client', return_value=fake):
        t = {x.name: x for x in T.create_odoo_tools({'channel_id': 77, 'partner_id': 5})}
        return t[nombre].invoke(args)


PIDE = 'confirmar con el cliente si es esta'
NO = 'NO vuelvas a preguntarle'
DICTA = {'via_principal': 'CR', 'numero_1': '54', 'numero_2': '54', 'numero_puerta': '59', 'ciudad': 'Medellín'}

print('1) consultar_datos_facturacion')
o = tool('consultar_datos_facturacion', FakeOdoo(confirmada=5), {})
check('confirmada: dice que no la vuelva a preguntar', NO in o and PIDE not in o)
check('confirmada: nombra la dirección', 'CR 54 54 59' in o)
check('confirmada: el método de pago sigue pendiente', 'pregunta método de pago' in o)
o = tool('consultar_datos_facturacion', FakeOdoo(confirmada=5, direcciones=(DIR, OTRA)), {})
check('confirmada entre varias: no pregunta cuál usar', NO in o and 'preguntar cuál usar' not in o)
o = tool('consultar_datos_facturacion', FakeOdoo(confirmada=0), {})
check('sin confirmar: la sigue confirmando', PIDE in o and NO not in o)
o = tool('consultar_datos_facturacion', FakeOdoo(), {})
check('Odoo sin el dato nuevo: se comporta como antes', PIDE in o and NO not in o)
o = tool('consultar_datos_facturacion', FakeOdoo(confirmada=0, direcciones=()), {})
check('sin direcciones: la pide', 'hay que pedirla' in o)

print('2) completar_datos_facturacion')
o = tool('completar_datos_facturacion', FakeOdoo(), DICTA)
check('recién dictada: cuenta como confirmada', 'CONFIRMADA' in o and 'NO le preguntes' in o)
o = tool('completar_datos_facturacion', FakeOdoo(orden=False), DICTA)
check('sin pedido donde fijarla: no la da por confirmada', 'CONFIRMADA' not in o)

print(f"\n{len(ok)} OK · {len(fail)} FALLAS")
sys.exit(1 if fail else 0)
