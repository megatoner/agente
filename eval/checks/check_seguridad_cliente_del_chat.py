"""Seguridad: en un chat de WhatsApp las tools solo ven y envían documentos del cliente de ESE chat.

Auditoría H-08/H-10 (2026-12-04, BLI): partner_id / order_id / invoice_id / picking_id los escribe
el modelo y casi ninguna tool comprobaba que fueran del cliente. Bastaba otro número —por error o
porque el cliente lo pedía («muéstrame las facturas de la empresa X»)— para listar facturas, deuda,
pedidos, o para enviar al chat la factura en PDF o un enlace de pago de otra empresa. Medido en
30 días: 740 llamadas con partner_id de los agentes 26/39, 2 apuntaban a otra empresa.

Ahora, con channel_id en el contexto, el cliente es el del chat y la pertenencia la decide Odoo
(`discuss.channel.jwb_ids_del_cliente`). Sin channel_id (asistente interno, MIA Call) no cambia.

Check PURO: el cliente de Odoo es un doble en memoria; no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_seguridad_cliente_del_chat.py
"""
import os
import sys
from unittest.mock import patch

# La raíz del repo donde vive ESTE archivo (sirve igual en una copia de trabajo).
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

CHAT, CONTACTO, EMPRESA, OTRA = 77, 100, 10, 20
# Qué es de quién (lo que respondería Odoo).
PROPIOS = {
    'res.partner': {CONTACTO, EMPRESA},
    'sale.order': {501},
    'account.move': {601},
    'stock.picking': {701},
    'helpdesk.ticket': {801},
}
DUENO_PEDIDO = {501: EMPRESA, 502: OTRA}
COMERCIAL = {CONTACTO: EMPRESA, EMPRESA: EMPRESA, OTRA: OTRA}


class FakeOdoo:
    def __init__(self, falla_seguridad=False):
        self.llamadas = []
        self.falla_seguridad = falla_seguridad

    def read(self, model, ids, fields=None, **kw):
        self.llamadas.append(('read', model, list(ids)))
        if model == 'res.partner':
            return [{'id': i, 'commercial_partner_id': [COMERCIAL.get(i, i), 'x']} for i in ids]
        return []

    def search_read(self, model, domain=None, fields=None, limit=80, *a, **kw):
        self.llamadas.append(('search_read', model, domain))
        if model == 'sale.order':
            for c in domain or []:
                if isinstance(c, (list, tuple)) and c[:2] == ('id', '=') and c[2] in DUENO_PEDIDO:
                    return [{'id': c[2], 'name': f'S{c[2]}', 'partner_id': [DUENO_PEDIDO[c[2]], 'x']}]
            return []
        if model == 'res.partner':
            return [{'id': i, 'name': f'P{i}', 'vat': 'NIT', 'phone': '', 'email': '', 'city': '',
                     'credit': 0, 'debit': 999} for i in (EMPRESA, OTRA)]
        return []

    def execute_kw(self, model, method, args=None, kwargs=None):
        self.llamadas.append(('execute_kw', model, method, args, kwargs))
        if method == 'jwb_ids_del_cliente':
            if self.falla_seguridad:
                raise RuntimeError('Odoo caído')
            _ids, modelo, ids = args
            return [i for i in ids if i in PROPIOS.get(modelo, set())]
        return {'ok': True, 'factura': 'GMI1', 'email': 'x@example.invalid', 'adjuntos': []}

    def __getattr__(self, name):  # cualquier otra cosa del cliente: inofensiva
        return lambda *a, **k: []


def herramientas(ctx, fake):
    with patch.object(T, 'get_odoo_client', return_value=fake):
        return {t.name: t for t in T.create_odoo_tools(ctx)}


ok, fail = [], []


def check(n, c, d=''):
    (ok if c else fail).append(n)
    print(f"  [{'OK ' if c else 'FALLA'}] {n}{(' — ' + d) if d else ''}")


def dominios(fake, model):
    return [str(c[2]) for c in fake.llamadas if c[0] == 'search_read' and c[1] == model]


CHAT_CTX = {'channel_id': CHAT, 'partner_id': CONTACTO}

print('— En un chat, el cliente es el del chat —')
f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
t['listar_facturas'].invoke({'partner_id': OTRA})
d = ' '.join(dominios(f, 'account.move'))
check('listar_facturas de OTRA empresa consulta la del chat', str(EMPRESA) in d and f"'child_of', {OTRA}" not in d, d)

f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
t['estado_de_cuenta'].invoke({'partner_id': OTRA})
check('estado_de_cuenta nunca consulta a OTRA', f"{OTRA})" not in ' '.join(str(c) for c in f.llamadas if c[0] != 'execute_kw'))

f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
t['listar_facturas'].invoke({'partner_id': EMPRESA})
check('listar_facturas de su propia empresa sigue funcionando', str(EMPRESA) in ' '.join(dominios(f, 'account.move')))

print('— Documentos de otro cliente: no se consultan ni se envían —')
for tool, args, modelo in [
    ('obtener_factura', {'invoice_id': 602}, 'account.move'),
    ('enviar_factura_whatsapp', {'invoice_id': 602}, 'account.move'),
    ('generar_link_pago', {'invoice_id': 602}, 'account.move'),
    ('enviar_link_pago_whatsapp', {'invoice_id': 602}, 'account.move'),
    ('enviar_factura_pdf_whatsapp', {'invoice_id': 602}, 'account.move'),
    ('enviar_factura_completa_correo', {'invoice_id': 602, 'email': 'x@example.invalid'}, 'account.move'),
    ('enviar_firma_entrega', {'picking_id': 702}, 'stock.picking'),
    ('obtener_ticket', {'ticket_id': 802}, 'helpdesk.ticket'),
    ('obtener_cotizacion', {'order_id': 502}, 'sale.order'),
    ('generar_link_cotizacion', {'order_id': 502}, 'sale.order'),
    ('enviar_cotizacion_whatsapp', {'order_id': 502}, 'sale.order'),
    ('estado_entrega', {'order_id': 502}, 'sale.order'),
]:
    if tool not in t:
        check(f'{tool} existe', False)
        continue
    f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
    out = str(t[tool].invoke(args))
    otras = [c for c in f.llamadas if c[0] == 'execute_kw' and c[2] != 'jwb_ids_del_cliente']
    lecturas = [c for c in f.llamadas if c[0] == 'read' and c[1] == modelo]
    check(f'{tool} niega lo ajeno', 'no pertenece al cliente' in out and not otras and not lecturas, out[:70])

print('— Lo propio sí —')
f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
out = t['enviar_factura_completa_correo'].invoke({'invoice_id': 601, 'email': 'x@example.invalid'})
envio = [c for c in f.llamadas if c[0] == 'execute_kw' and c[2] == 'jwb_enviar_factura_completa_correo']
check('factura propia por correo se envía y pasa el chat a Odoo', envio and envio[0][4] == {'channel_id': CHAT}, str(envio)[:90])
f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
out = t['obtener_cotizacion'].invoke({'order_id': 501})
check('cotización propia se consulta', 'no pertenece' not in out and any(c[:2] == ('read', 'sale.order') for c in f.llamadas))

print('— Búsqueda de clientes desde un chat —')
f = FakeOdoo(); t = herramientas(CHAT_CTX, f)
out = t['buscar_cliente'].invoke({'query': 'empresa'})
check('buscar_cliente solo devuelve al propio cliente', f'ID:{EMPRESA}' in out and f'ID:{OTRA}' not in out, out)

print('— Chat sin cliente identificado / Odoo no responde —')
f = FakeOdoo(); t = herramientas({'channel_id': CHAT, 'partner_id': 0}, f)
out = t['listar_facturas'].invoke({'partner_id': OTRA})
check('sin cliente en el chat: no lista nada de nadie', 'No tengo identificado' in out and not dominios(f, 'account.move'), out[:60])
f = FakeOdoo(falla_seguridad=True); t = herramientas(CHAT_CTX, f)
out = t['obtener_factura'].invoke({'invoice_id': 601})
check('si Odoo no responde la comprobación, se niega', 'no pertenece' in out, out[:60])

print('— Fuera de un chat (asistente interno, MIA Call): sin cambios —')
f = FakeOdoo(); t = herramientas({}, f)
t['listar_facturas'].invoke({'partner_id': OTRA})
check('sin channel_id usa el partner que pide el agente', str(OTRA) in ' '.join(dominios(f, 'account.move')))
check('sin channel_id no consulta la regla de seguridad',
      not any(c[0] == 'execute_kw' and c[2] == 'jwb_ids_del_cliente' for c in f.llamadas))
f = FakeOdoo(); t = herramientas({}, f)
out = t['buscar_cliente'].invoke({'query': 'empresa'})
check('sin channel_id buscar_cliente devuelve todos', f'ID:{OTRA}' in out)

print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
