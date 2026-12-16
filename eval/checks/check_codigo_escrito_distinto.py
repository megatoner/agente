"""«M-MLTD111S» y «M432FDN» son códigos conocidos escritos de otra forma (dic-2026).

Check PURO de las funciones de texto: no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_codigo_escrito_distinto.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

ok, fail = [], []


def check(nombre, cond):
    (ok if cond else fail).append(nombre)
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


for texto, codigo in (('M-MLTD111S', 'mltd111s'), ('M432FDN', '432fdn'), ('CF283AMXTS', 'cf283a'),
                      ('W1105Xsc', 'w1105x'), ('TK 3402', 'tk3402')):
    check(f'{texto} → {codigo}', codigo in T._variantes_codigo(texto))
check('«Pro 400 M401dne» no inventa «pro400»', 'pro400' not in T._variantes_codigo('LaserJet Pro 400 M401dne'))
for t in ('664', 'necesito 2 cajas', 'motor M432FDN', 'chip W1105X', ''):
    check(f'sin variantes: {t!r}', not T._variantes_codigo(t))
print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
