"""«HP 230X» no es el 30X, y papel/cintas/etiquetas no son tintas (dic-2026).

Check PURO de las funciones de texto: no toca la base ni la red.

Ejecutar:
    cd /opt/odoo-agents && .venv/bin/python eval/checks/check_230_y_sobre_pedido.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import app.odoo.tools as T  # noqa: E402

ok, fail = [], []


def check(nombre, cond):
    (ok if cond else fail).append(nombre)
    print(f"  [{'OK ' if cond else 'FALLA'}] {nombre}")


for t in ('230X', 'hp 230x', 'HP230A', '4 toner hp 230x con chip', '230 A'):
    check(f'ambiguo: {t}', bool(T._aclarar_230(t)))
for t in ('CF230X', 'cf 230a', '230X M227', 'tóner 30X 230X', 'W2300X', '1230X', '230', 'TN230', '5230A', 'HP 30A'):
    check(f'no ambiguo: {t}', not T._aclarar_230(t))
TINTA = {'name': 'Botella de Tinta Epson 664', 'categ_name': 'Cartucho Tinta'}
CINTA = {'name': 'Cinta Epson ERC-38', 'categ_name': 'Cintas'}
for t in ('ribbon cera 110mm x 300m', 'papel carta 75 g', 'cinta LX-350', 'etiquetas 30x25'):
    check(f'una tinta no sirve para: {t}', T._es_otro_producto(t, TINTA))
check('una cinta sí sirve para: cinta ERC-38', not T._es_otro_producto('cinta ERC-38', CINTA))
for t in ('tinta 664', 'impresora Epson L3150', 'HP 85A'):
    check(f'sin cambios: {t}', not T._es_otro_producto(t, TINTA))
print(f"\n{len(ok)} OK, {len(fail)} fallas")
sys.exit(1 if fail else 0)
