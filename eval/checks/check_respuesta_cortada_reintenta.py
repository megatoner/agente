"""Una respuesta cortada por el tope de tokens y sin texto se reintenta una vez (canal 2474, 2026-12-28). Check PURO.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_respuesta_cortada_reintenta.py
"""
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
from app.agents import executor  # noqa: E402

fallas = 0
registro = []
executor.log_usage = lambda *a, **k: registro.append(k.get('stop_reason'))


def check(nombre, cond):
    global fallas
    fallas += not cond
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


def resp(stop, texto=None):
    bloques = [NS(type='thinking')] + ([NS(type='text', text=texto)] if texto else [])
    return NS(stop_reason=stop, content=bloques,
              usage=NS(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0))


def correr(respuestas, max_tokens=4096):
    pedidos = []

    def create(**kw):
        pedidos.append(kw)
        return respuestas[len(pedidos) - 1]

    llm = NS(_client=NS(messages=NS(create=create)))
    salida = executor._run_with_anthropic_client(
        llm, 'x', [{'role': 'user', 'content': 'hola'}], [], {}, 5, None, 's', max_tokens=max_tokens)[0]
    return salida, pedidos


salida, pedidos = correr([resp('max_tokens'), resp('end_turn', 'Sí lo manejamos')])
check('reintenta y responde', salida == 'Sí lo manejamos' and len(pedidos) == 2)
check('el reintento no arrastra la respuesta cortada', len(pedidos[1]['messages']) == 1)
salida, pedidos = correr([resp('max_tokens'), resp('max_tokens'), resp('end_turn', 'x')])
check('reintenta una sola vez', salida == '' and len(pedidos) == 2)
salida, pedidos = correr([resp('max_tokens', 'Texto a medias')])
check('con texto no reintenta', salida == 'Texto a medias' and len(pedidos) == 1)
check('tope 4096', correr([resp('end_turn', 'x')])[1][0]['max_tokens'] == 4096)
check('respeta un tope menor del agente', correr([resp('end_turn', 'x')], 1500)[1][0]['max_tokens'] == 1500)
check('tope mayor se recorta', correr([resp('end_turn', 'x')], 9000)[1][0]['max_tokens'] == 4096)
check('registra el motivo de corte', 'max_tokens' in registro)
print('FALLAS:', fallas)
sys.exit(1 if fallas else 0)
