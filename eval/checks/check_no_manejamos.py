"""PURO (no toca Odoo): «Lo que no manejamos» (2026-12-18).

- escalar_a_asesor consulta la lista solo cuando el motivo habla de un producto que falta.
- registrar_solicitud_asesor y escalar_a_asesor devuelven la instrucción «no lo manejamos» cuando Odoo coincide.
"""
import ast
import pathlib
import re
import sys

SRC = pathlib.Path(__file__).resolve().parents[2] / "app" / "odoo" / "tools.py"
texto = SRC.read_text()
ok = fallos = 0


def check(cond, nombre):
    global ok, fallos
    if cond:
        ok += 1
        print("OK  ", nombre)
    else:
        fallos += 1
        print("FALLA", nombre)


arbol = ast.parse(texto)
regex = None
for nodo in arbol.body:
    if isinstance(nodo, ast.Assign) and getattr(nodo.targets[0], "id", "") == "_RE_MOTIVO_PRODUCTO":
        regex = eval(compile(ast.Expression(nodo.value), "x", "eval"), {"re": re})
check(regex is not None, "existe _RE_MOTIVO_PRODUCTO")
for m in ("Producto no encontrado en catálogo: limpiador Liquitron", "Cliente pide Pad mouse x12, no está en catálogo",
          "Repuesto no encontrado (rodillo pickup HP 137fnw)", "Quiere recargar sus cartuchos",
          "No aparece la impresora Zebra ZD621"):
    check(bool(regex.search(m)), "consulta la lista: " + m)
for m in ("Reclamo: el tóner llegó dañado", "Pide descuento especial por volumen", "Cliente molesto por la demora"):
    check(not regex.search(m), "no consulta la lista: " + m)

check(texto.count('"jwb_no_manejamos"') == 1, "escalar_a_asesor llama jwb_no_manejamos")
check('if res.get("no_manejamos"):' in texto, "registrar_solicitud_asesor atiende no_manejamos")
check("def _respuesta_no_manejamos(res):" in texto, "existe _respuesta_no_manejamos")
i_esc = texto.index("def escalar_a_asesor(")
i_nm = texto.index('"jwb_no_manejamos"', i_esc)
i_ctx = texto.index('"v3_escalate": True', i_esc)
check(i_nm < i_ctx, "se consulta ANTES de marcar la escalación")

print(f"\n{ok} OK, {fallos} fallos")
sys.exit(1 if fallos else 0)
