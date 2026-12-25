"""MIA no pregunta entrega y forma de pago en el mismo mensaje (canal 4403, 2026-12-24). Check PURO.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_una_pregunta_entrega_pago.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
from app.agents.executor import _pregunta_entrega_y_pago as ambas  # noqa: E402

fallas = 0


def check(nombre, cond):
    global fallas
    fallas += not cond
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


PAGO = '¿Cómo prefieres pagar: PSE, transferencia o contra entrega? 💳'
DOBLES = [
    'Total $16.500\n¿Te la enviamos a *CL 110 70 22, Medellín* o la recoges en la tienda?\n¿Y cómo prefieres pagar: PSE, transferencia o contra entrega?',
    '¿Te lo enviamos a *CL 75 70 143 AP 202, Medellín*?\n' + PAGO,
    '¿Deseas que lo enviemos a domicilio o lo recoges en nuestra tienda?\n' + PAGO,
    '¿Te lo enviamos a CR 41 16, Medellín?\nCuéntame también cómo prefieres pagar: PSE, transferencia o contra entrega.',
    '¿Te la enviamos a *CL 7 SUR 51, Medellín*?\n¿Pagas igual que la vez pasada, contra entrega en efectivo?',
    '¿Es correcta esa dirección?\n' + PAGO,
]
SOLAS = [
    '¿Te lo enviamos a *CR 50 52 96, Medellín*?',
    PAGO,
    '¿Pagas contra entrega en efectivo al domiciliario, como la vez pasada?',
    '¿Cómo prefieres pagar: PSE, transferencia o en la tienda al recoger?',
    'Entregamos a domicilio en Medellín.\n' + PAGO,
    'Te lo enviamos a CL 5 65 00.\n' + PAGO,
    '¿Cuántas unidades necesitas y te las enviamos a la CR 50?',
]
for i, t in enumerate(DOBLES, 1):
    check(f'doble {i} detectada', ambas(t))
for i, t in enumerate(SOLAS, 1):
    check(f'una sola {i} no se toca', not ambas(t))
sys.exit(1 if fallas else 0)
