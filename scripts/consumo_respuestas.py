"""Tokens de salida de MIA/BLI (agentes 26 y 39), antes y después de subir el tope a 4096. Solo lectura.

Ejecutar:
    cd /odoo19 && sudo -u odoo odoo-server/env/bin/python3 odoo-server/odoo-bin shell -c /etc/odoo19.conf \\
        -d megatoner2026 --no-http --logfile=/dev/null < /opt/odoo-agents/scripts/consumo_respuestas.py
"""
import glob
import json

CAMBIO = '2026-12-28T15:30:57'  # UTC
ses = {str(s.id) for s in env['jpc.ai.agent.session'].search([]) if s.agent_id.id in (26, 39)}
datos = {}
for archivo in sorted(glob.glob('/opt/odoo-agents/logs/ai_usage-*.jsonl')):
    if archivo[-16:-6] < '2026-12-14':
        continue
    for linea in open(archivo):
        r = json.loads(linea)
        if str(r['session_id']) not in ses:
            continue
        d = datos.setdefault('después' if r['ts'] >= CAMBIO else 'antes', {'turnos': [], 'cortes': 0, 'largas': 0})
        if r['iteration'] == 1 or not d['turnos'] or d['turnos'][-1][0] != r['session_id']:
            d['turnos'].append([r['session_id'], 0])
        d['turnos'][-1][1] += r['output_tokens']
        d['cortes'] += r.get('stop_reason') == 'max_tokens' or (not r.get('stop_reason') and r['output_tokens'] == 1024)
        d['largas'] += r['output_tokens'] > 1024
for nombre, d in datos.items():
    v = sorted(t[1] for t in d['turnos'])
    print('%s: %s respuestas · salida por respuesta: promedio %s, mediana %s, p95 %s · llamadas >1024: %s · cortadas: %s' % (
        nombre, len(v), sum(v) // len(v), v[len(v) // 2], v[int(len(v) * .95)], d['largas'], d['cortes']))
