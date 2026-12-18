"""confirmar_orden no confirma sin NIT/cédula (canal 6354, S72579, 2026-12-17).

MIA pidió datos y forma de pago en el mismo mensaje; el cliente solo contestó «contra entrega» y se
confirmó un pedido sin cédula. Correo y teléfono NO bloquean (un cliente con usuario oculto puede no tenerlo).

Check PURO: Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_confirmar_exige_documento.py
"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

fallas = 0


def check(nombre, cond):
    global fallas
    fallas += not cond
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


class Fake:
    def __init__(self, datos):
        self.datos = datos
        self.confirmadas = []

    def execute_kw(self, model, method, args=None, kwargs=None):
        if method == 'jwb_ids_del_cliente':
            return list(args[-1])
        if method == 'jwb_consultar_datos_facturacion':
            if isinstance(self.datos, Exception):
                raise self.datos
            return self.datos
        if method == 'action_confirm':
            self.confirmadas.append(args[0])
        return True

    def _orden(self):
        return [{'id': 9, 'name': 'S9', 'state': 'draft', 'amount_total': 59300, 'partner_id': [5, 'X']}]

    def read(self, model, ids, fields=None, **k):
        return self._orden() if model == 'sale.order' else []

    def search_read(self, model, domain=None, fields=None, *a, **k):
        return self._orden() if model == 'sale.order' else []

    def __getattr__(self, name):
        return lambda *a, **k: []


def datos(doc=True, correo=True, tel=True, completo=None):
    d = {'ok': True, 'tiene_documento': doc, 'tiene_correo': correo, 'tiene_telefono': tel,
         'direcciones': [{'id': 1}]}
    d['completo'] = (doc and correo and tel) if completo is None else completo
    return d


def confirmar(d, ctx=None):
    f = Fake(d)
    with patch.object(T, 'get_odoo_client', return_value=f):
        t = {x.name: x for x in T.create_odoo_tools(ctx or {'channel_id': 77, 'partner_id': 5, 'bot_id': 2})}
        return t['confirmar_orden'].invoke({'order_id': 9}), f.confirmadas


r, c = confirmar(datos(doc=False, tel=False))
check('sin cédula (caso Daniel) NO confirma', not c and 'NO se confirmó' in r and 'NIT/cédula' in r)
check('  y no pide el teléfono como requisito', 'teléfono' not in r)
r, c = confirmar(datos(correo=False))
check('solo falta el correo: SÍ confirma (no es obligatorio)', c == [[9]] and 'confirmada' in r)
r, c = confirmar(datos(doc=False, correo=False))
check('sin cédula ni correo: pide solo la cédula', not c and 'NIT/cédula' in r and 'correo' not in r.split('NO se confirmó')[1].split('.')[0])
r, c = confirmar(datos(tel=False))
check('solo falta el teléfono: SÍ confirma', c == [[9]] and 'confirmada' in r)
r, c = confirmar(datos())
check('datos completos: confirma', c == [[9]] and 'confirmada' in r)
r, c = confirmar(RuntimeError('caído'))
check('si la consulta falla, no frena la venta', c == [[9]])
r, c = confirmar(True)
check('respuesta rara de Odoo: no revienta y confirma', c == [[9]])
r, c = confirmar(datos(doc=False), ctx={'partner_id': 5, 'bot_id': 15})
check('sin chat (asistente interno) no cambia', c == [[9]])

# Control del executor: el mensaje no puede pedir la cédula y preguntar el pago a la vez.
import inspect  # noqa: E402
import app.agents.executor as X  # noqa: E402
DANIEL = ("Para facturar me faltan tu NIT o cédula, tu correo y tu teléfono de contacto. 🪪📧 "
          "¿Cómo prefieres pagar: PSE, transferencia o contra entrega? 💳")
check('detecta el mensaje del caso Daniel', X._pide_documento_y_pago(DANIEL))
check('detecta «necesito tu cédula… ¿Cómo prefieres pagar?»',
      X._pide_documento_y_pago("Para facturarte necesito tu NIT o cédula. ¿Cómo prefieres pagar: PSE o transferencia?"))
check('solo pide la cédula: no actúa',
      not X._pide_documento_y_pago("Para facturar me faltan tu NIT o cédula y tu correo. ¿Me los compartes?"))
check('solo pregunta el pago: no actúa',
      not X._pide_documento_y_pago("¿Cómo prefieres pagar: PSE, transferencia o contra entrega? 💳"))
check('confirmación «pagas al domiciliario» + pide cédula: no actúa',
      not X._pide_documento_y_pago("Pagas al domiciliario cuando recibas. Para la factura me faltan tu NIT o cédula."))
check('el control está en los dos caminos del executor',
      inspect.getsource(X).count("_pide_documento_y_pago(output)") == 2)
sys.exit(1 if fallas else 0)
