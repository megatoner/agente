"""JPC Odoo tools for the AI agent server."""
from langchain.tools import tool
from typing import List, Dict, Any, Optional
from app.odoo.client import OdooClient, get_odoo_client
from app.odoo.caja_tools import create_caja_tools
import json
import logging
import re
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _fmt_currency(amount) -> str:
    try:
        return f"${float(amount):,.0f} COP"
    except Exception:
        return str(amount)


def _fmt_date(date_str: str) -> str:
    if not date_str or date_str == "False":
        return "N/A"
    try:
        from datetime import datetime
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
        months = ["ene","feb","mar","abr","may","jun","jul","ago","sep","oct","nov","dic"]
        return f"{d.day} {months[d.month-1]} {d.year}"
    except Exception:
        return str(date_str)[:10]


def _m2o(field) -> str:
    if isinstance(field, (list, tuple)) and len(field) > 1:
        return str(field[1])
    return str(field) if field else "N/A"


# ── Repuestos de impresora (cilindro, almohadilla, fusor...) ────────────────
# Si el cliente pide un repuesto, la referencia NO debe resolverse como
# cartucho/toner/tinta. Ej: "cilindros 105" no es el toner HP 105A.
_PART_TYPES = {
    'cilindro': ['cilindro', 'cilindros', 'drum', 'drums', 'tambor',
                 'tambores', 'unidad de imagen'],
    'almohadilla': ['almohadilla', 'almohadillas', 'pad', 'pads'],
    'fusor': ['fusor', 'fusores', 'fuser'],
    'rodillo': ['rodillo', 'rodillos', 'roller', 'rollers'],
    'cuchilla': ['cuchilla', 'cuchillas', 'blade', 'wiper'],
    'cabezal': ['cabezal', 'cabezales'],
    'banda': ['banda de transferencia', 'transfer belt'],
    'repuesto': ['repuesto', 'repuestos'],
}
_PART_ALIAS_ALL = sorted({a for _als in _PART_TYPES.values() for a in _als})
_PART_ALIAS_RE = re.compile(
    r'(?<![a-zA-Z])(?:' + '|'.join(re.escape(a) for a in _PART_ALIAS_ALL) + r')(?![a-zA-Z])',
    re.IGNORECASE,
)
# Palabras que indican consumible normal — resetean la asociacion de repuesto
_CARTUCHO_RE = re.compile(r'\b(toner|t[oó]ner|cartuchos?|tintas?|botellas?|cintas?)\b', re.IGNORECASE)
_NOMBRES_REPUESTO = {
    'cilindro': 'cilindro/drum',
    'almohadilla': 'almohadilla',
    'fusor': 'fusor',
    'rodillo': 'rodillo',
    'cuchilla': 'cuchilla/blade',
    'cabezal': 'cabezal',
    'banda': 'banda de transferencia',
    'repuesto': 'repuesto',
}


# ── Resumen de variantes (colores/chip) ────────────────────────────────────
_COLOR_EMOJI = {
    'negro': '⚫', 'negra': '⚫', 'black': '⚫',
    'cian': '🔵', 'cyan': '🔵', 'azul': '🔵',
    'magenta': '🔴',
    'amarillo': '🟡', 'amarilla': '🟡', 'yellow': '🟡',
    'rojo': '🔴', 'red': '🔴',
    'verde': '🟢', 'green': '🟢',
    'gris': '⚪', 'gray': '⚪', 'grey': '⚪',
    'tricolor': '🌈', 'color': '🌈',
    'con chip': '🔧', 'chip integrado': '🔧',
    'sin chip': '🔩',
}
_COLOR_ORDEN = [
    'con chip', 'chip integrado', 'sin chip',
    'negro', 'negra', 'black',
    'cian', 'cyan', 'azul', 'magenta',
    'amarillo', 'amarilla', 'yellow',
    'rojo', 'red', 'verde', 'green',
    'gris', 'gray', 'grey', 'tricolor', 'color',
]


def _extraer_distinctor(nombre):
    """Extrae el diferenciador (color, chip) del nombre del producto.

    Retorna (etiqueta_capitalizada, emoji).
    """
    n = (nombre or '').lower()
    for kw in _COLOR_ORDEN:
        if kw in n:
            label = 'Con chip' if kw in ('con chip', 'chip integrado') else kw.capitalize()
            return label, _COLOR_EMOJI.get(kw, '•')
    return None, '•'


def _es_megatoner_u_original(prod):
    categ = (prod.get('categ_name') or '').lower()
    return 'megatoner' in categ or 'original' in categ


def _es_megatoner(prod):
    categ = (prod.get('categ_name') or '').lower()
    return 'megatoner' in categ or 'compatible' in categ


# ── Intención del cliente: color y línea (Megatoner / Original) ───────────────
# «GT52 amarillo megatoner» pide UN producto: la botella amarilla compatible. Antes el color y
# «megatoner» se descartaban como ruido y el cliente recibía las 6 opciones (3 colores × 2 líneas), o
# —en `buscar_referencias_mensaje`— se elegía el más vendido aunque fuera de otro color. Solo se
# usan los colores que NO admiten confusión (negro, amarillo, cian/azul, magenta, tricolor): «rojo»
# o «red» podrían ser otra tinta (p. ej. Epson Red) y descartar la buena.
_COLORES_PEDIDOS = {
    'negro': r'negr[oa]s?|blacks?',
    'amarillo': r'amarill[oa]s?|yellow',
    'cian': r'cian(?:es)?|cyan|azul(?:es)?',
    'magenta': r'magentas?',
    'tricolor': r'tricolor(?:es)?',
}
_RE_COLORES_PEDIDOS = {
    c: re.compile(r'(?<![a-z0-9])(?:' + pat + r')(?![a-z0-9])') for c, pat in _COLORES_PEDIDOS.items()
}
# «compatible con mi HP…» / «compatible para…» es «que le sirve a mi impresora», NO la línea genérica: solo
# cuenta como línea cuando no va seguido de con/para/a/de.
_RE_QUIERE_COMPATIBLE = re.compile(
    r'(?<![a-z0-9])(?:megatoner|compatibles?(?!\s+(?:con|para|a|de)(?![a-z0-9]))|generic[oa]s?)(?![a-z0-9])')
_RE_QUIERE_ORIGINAL = re.compile(r'(?<![a-z0-9])(?:original(?:es)?|oem|genuin[oa]s?)(?![a-z0-9])')


def _sin_tildes(texto):
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', (texto or '').lower()) if unicodedata.category(c) != 'Mn')


def _colores_en(texto):
    """Colores canónicos que nombra un texto: {'amarillo', 'cian', ...}."""
    t = _sin_tildes(texto)
    return {c for c, rx in _RE_COLORES_PEDIDOS.items() if rx.search(t)}


def _linea_pedida(texto):
    """'compatible' | 'original' | None según lo que pide el cliente. Si nombra las dos, None."""
    t = _sin_tildes(texto)
    comp, orig = bool(_RE_QUIERE_COMPATIBLE.search(t)), bool(_RE_QUIERE_ORIGINAL.search(t))
    if comp and not orig:
        return 'compatible'
    if orig and not comp:
        return 'original'
    return None


def _es_compatible(prod):
    return 'megatoner' in (prod.get('jpc_marca') or '').lower() or _es_megatoner(prod)


def _colores_de(prod):
    """Colores del producto: primero el atributo Color, y si no lo trae, el nombre."""
    return _colores_en(prod.get('color_attr')) or _colores_en(prod.get('name'))


# Modo del catálogo restringido por bot: {(categ_ids): (es_simple, hora)}. Ver `_catalogo_simple`.
_CATALOGO_SIMPLE_CACHE = {}


def _estrechar_por_intencion(prods, texto):
    """Deja solo los productos que coinciden con el color y la línea que el cliente nombró.

    Nunca vacía la lista: si nada coincide con lo pedido (p. ej. pidió «original» y solo hay
    compatibles) se conserva lo que había — ante la duda, mostrar. Cada criterio se aplica por
    separado, así que un color sin coincidencia no anula la línea pedida, ni al revés.
    """
    if len(prods) < 2:
        return prods
    out = prods
    colores = _colores_en(texto)
    if colores:
        coinciden = [p for p in out if _colores_de(p) & colores]
        if coinciden:
            out = coinciden
    linea = _linea_pedida(texto)
    if linea:
        coinciden = [p for p in out if _es_compatible(p) == (linea == 'compatible')]
        if coinciden:
            out = coinciden
    if len(out) != len(prods):
        logger.info("intención del cliente (%s%s) deja %d/%d producto(s) ref=%r",
                    ','.join(sorted(colores)) or '-', ' ' + linea if linea else '', len(out), len(prods), texto)
    return out


# ── Código de cartucho PROPIO de la marca nombrada («canon crg137») ───────────────
# Al nombrar una marca («canon», «kyocera»…) el filtro de marca deja solo los productos cuya marca OEM es esa. Un
# compatible registrado con OTRA marca OEM (el tóner CF283X de Megatoner, OEM «HP», que sirve para el cartucho Canon
# CRG-137) quedaba escondido: «canon crg137» respondía «No encontré» aunque «crg137» sí lo encontraba. Si con el
# filtro no hay resultado, se reintenta SIN filtro, pero SOLO con un código que lleve el prefijo propio de esa marca
# (CRG = Canon, TK = Kyocera, TN/DR/LC = Brother, MLT/CLT = Samsung) y SOLO por coincidencia exacta. Nunca con un
# número suelto («canon 137» no puede resucitar el Kyocera TK-137) ni con un código de otra marca («canon 83X»).
_CODIGO_PROPIO_DE_MARCA = {
    'canon': r'(?<![a-z0-9])crg[\s-]?\d{2,4}[a-z]{0,2}(?![a-z0-9])',
    'kyocera': r'(?<![a-z0-9])tk[\s-]?\d{3,4}[a-z]{0,2}(?![a-z0-9])',
    'brother': r'(?<![a-z0-9])(?:tn|dr|lc)[\s-]?\d{2,4}[a-z]{0,3}(?![a-z0-9])',
    'samsung': r'(?<![a-z0-9])(?:mlt|clt)[\s-]?[a-z]?\d{3,4}[a-z]{0,2}(?![a-z0-9])',
}


# Prefijo de cartucho separado de su número («CRG-137», «CRG 137», «TK 137», «CF-283X»).
# `REF_PAT` de buscar_referencias_mensaje parte el texto por ahí y se quedaba SOLO con el número: «CRG-137» era
# «137» y resolvía, con confianza ✅ y dejándolo en el carrito, al Tóner Kyocera TK-137 (producto de otra marca).
# Se une el prefijo a su número antes de detectar las referencias, con DOS reglas de prudencia (medidas con
# mensajes reales: las direcciones colombianas traen «LC 11» = local y «CC 85» = centro comercial, y unirlas
# inventaba referencias que no existen, con su falso «PRODUCTO_NO_ENCONTRADO»):
#   · con ESPACIO o guion solo CRG y TK (no chocan con abreviaturas de direcciones);
#   · con guion únicamente TN, DR, CF, CE, CB. Quedan fuera CC y LC (centro comercial / local).
# Siempre seguido de 2+ dígitos: no toca «HP-85A» ni «MLT-D203L» (la letra tras el guion no es un dígito).
_RE_PREFIJO_CARTUCHO = re.compile(
    r'(?<![A-Za-z0-9])(?:(crg|tk)[\s-]+|(tn|dr|cf|ce|cb)-)(?=\d{2,})', re.IGNORECASE)


# «M432FDN», «M4103FDW»: HP antepone M (MFP) al modelo y el catálogo lo tiene como «432fdn». Se exige un sufijo
# de IMPRESORA de 2+ letras: la impresora «M125a» no usa el tóner 125A, ni «M1500X» es una impresora.
_RE_M_IMPRESORA = re.compile(r'm(\d{3,4}(?:c?d[nw]|f?d[nw]|f[nw]|nw|c?fd[nw]|snw|sdw|dne|dwe|fdne|fdwe|nfw|fnw))')
# Repuestos y accesorios: su código no es el del cartucho de esa impresora.
_RE_NO_CARTUCHO = re.compile(r'\b(cajas?|mantenimiento|motor|cables?|repuestos?|rodillos?|chips?|placa|tarjeta)\b',
                             re.IGNORECASE)


def _norm_codigo(texto):
    return re.sub(r'[^a-z0-9]', '', (texto or '').lower())


def _variantes_codigo(texto):
    """Otras formas de escribir el mismo código, normalizadas (solo letras y números), la más fiel primero.

    Último recurso cuando ninguna fuente encontró nada: «M-MLTD111S» → mltd111s (= «MLT-D111S»), «M432FDN» →
    432fdn, «CF283AMXTS» → cf283a, «W1105Xsc» → w1105x, «TK 3402» → tk3402. Solo códigos con letras y 2+
    dígitos: un número suelto es ambiguo y lo atienden las demás fases.
    """
    if _RE_NO_CARTUCHO.search(texto or ''):
        return []
    tokens = re.findall(r'[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*', texto or '')
    bases = list(tokens)
    for a, b in zip(tokens, tokens[1:]):
        # «LaserJet Pro 400 M401dne»: «Pro 400» es el nombre de la serie, no un código.
        if a.lower() not in ('pro', 'mfp', 'jet', 'tank', 'plus', 'de', 'con', 'para', 'por') and \
                re.fullmatch(r'[A-Za-z]{2,4}', a) and re.match(r'[A-Za-z]?\d', b):
            bases.append(a + b)
    out = []

    def agregar(v):
        if len(v) >= 4 and len(re.findall(r'\d', v)) >= 2 and not v.isdigit() and v not in out:
            out.append(v)

    for t in bases:
        formas = [t]
        sin_m = re.sub(r'^M[-_](?=[A-Za-z])', '', t, flags=re.IGNORECASE)   # prefijo de los códigos de la casa
        if sin_m != t:
            formas.append(sin_m)
        for f in formas:
            n = _norm_codigo(f)
            agregar(n)
            agregar(re.sub(r'(?<=\d)([axy]?)mxts$', r'\1', n))     # código de otro fabricante de compatibles
            agregar(re.sub(r'(?<=\d[axy])(?:sc|cc)$', '', n))       # sc/cc = sin chip / con chip
            m = _RE_M_IMPRESORA.fullmatch(n)
            if m:
                agregar(m.group(1))
    return out


def _codigos_propios_de_marca(marca, texto):
    """Candidatos a término exacto: el código con el prefijo propio de `marca` tal como se escribió y sin
    guion/espacio («CRG-137» → ['CRG-137', 'CRG137']). Vacío si la marca no tiene prefijo propio o no hay código."""
    patron = _CODIGO_PROPIO_DE_MARCA.get((marca or '').strip().lower())
    if not patron:
        return []
    out = []
    for m in re.finditer(patron, texto or '', re.IGNORECASE):
        for cand in (m.group(0), re.sub(r'[\s-]', '', m.group(0))):
            if cand not in out:
                out.append(cand)
    return out


def _trigger_resumen(prods):
    """Decide si mostrar resumen de texto en lugar de tarjetas.

    Trigger A: 4+ productos de cualquier tipo -> siempre resumen, nunca tarjetas.
    Trigger B: 2+ productos con el mismo jpc_pos_name (ej: con chip / sin chip).
    Trigger C: 2 productos donde al menos uno tiene chip_attr definido (evita
               que el LLM asuma chip status por su conocimiento previo).
    """
    if len(prods) < 2:
        return False
    if len(prods) >= 4:
        return True  # Siempre resumen para 4+ productos
    names = [p.get('name') or '' for p in prods]
    if len(set(names)) == 1:
        return True
    # Trigger C: cualquier producto con chip_attr → generar resumen estructurado
    if len(prods) == 2 and any(p.get('chip_attr') for p in prods):
        return True
    return False


def _detectar_repuesto(texto):
    """Retorna el tipo de repuesto mencionado en el texto, o None."""
    t = (texto or '').lower()
    for tipo, aliases in _PART_TYPES.items():
        pat = '|'.join(re.escape(a) for a in aliases)
        if re.search(r'(?<![a-zA-Z])(?:' + pat + r')(?![a-zA-Z])', t):
            return tipo
    return None


# «HP 230A/230X» a secas son DOS cartuchos: el CF230A/X («30A/30X», monocromo M203/M227) y el
# W2300-W2303 («230A/230X», color 4201/4301/4303). El catálogo solo tiene el primero y se ofrecía
# siempre, aunque el cliente pidiera el juego de 4 colores.
_RE_230 = re.compile(r'(?<![A-Za-z0-9])(?:hp\s?)?230\s?([AX])(?![A-Za-z0-9])', re.IGNORECASE)
_RE_230_MONO = re.compile(r'CF\s?230|M\s?203|M\s?227|LBP\s?16|CRG|\b051\b|(?<!\d)30[AX]\b', re.IGNORECASE)


def _aclarar_230(texto):
    """Instrucción para no confundir los dos «230», o '' si el texto no es ambiguo."""
    m = _RE_230.search(texto or '')
    if not m or _RE_230_MONO.search(texto):
        return ''
    v = m.group(1).upper()
    return (
        f"⚠️ «230{v}» es ambiguo: son dos cartuchos HP distintos. NO ofrezcas ni cotices ninguno todavía.\n"
        f"- CF230{v} (también 30{v}): negro, impresoras M203/M227. Sí está en catálogo: busca 'CF230{v}'.\n"
        f"- 230{v} de color (W2300{v} negro, W2301{v} cian, W2302{v} amarillo, W2303{v} magenta): impresoras "
        f"Color LaserJet 4201/4301/4303. Búscalo como 'W2300{v}'.\n"
        "Si el cliente ya dijo el modelo de impresora o pidió colores, usa esa pista y no preguntes; si no, "
        "pregúntale el modelo de la impresora."
    )


# Lo que se consigue SOBRE PEDIDO (decisión del usuario, 2026-12-16): no está en el catálogo, un
# asesor lo cotiza. De cintas hay algunas en catálogo.
_RE_SOBRE_PEDIDO = re.compile(
    r'\b(papel(?:es)?|resmas?|etiquetas?|stickers?|ribbons?|cintas?|cabezal(?:es)?|plotters?|impresoras?)\b',
    re.IGNORECASE)
# Motivo de escalar que habla de un producto que falta: se revisa antes «Lo que no manejamos» (Odoo).
_RE_MOTIVO_PRODUCTO = re.compile(
    r'no\s+(?:est[aá]|aparece|lo\s+tenemos|se\s+encontr|encontr)|cat[aá]logo|no\s+(?:lo\s+)?manej|recarg',
    re.IGNORECASE)
# Con estas palabras el producto DEBE ser eso: «ribbon 110mm x 300m» ofrecía tintas Epson 664 por los números.
_RE_SOLO_ESO = (
    (re.compile(r'\b(papel|resma)', re.IGNORECASE), re.compile(r'papel|resma', re.IGNORECASE)),
    (re.compile(r'\b(etiqueta|sticker)', re.IGNORECASE), re.compile(r'etiqueta|sticker|r[oó]tulo', re.IGNORECASE)),
    (re.compile(r'\b(ribbon|cintas?)\b', re.IGNORECASE), re.compile(r'cinta|ribbon', re.IGNORECASE)),
)


def _es_otro_producto(texto, producto):
    """True si el texto pide papel, etiquetas o cinta y el producto hallado es otra cosa."""
    nombre = "%s %s" % (producto.get('name') or '', producto.get('categ_name') or '')
    return any(pide.search(texto or '') and not es.search(nombre) for pide, es in _RE_SOLO_ESO)


def _msg_repuesto_no_encontrado(busqueda_tipo, referencia, instruccion_fn=None):
    """Mensaje guia para el LLM cuando un repuesto pedido no esta en catalogo.

    busqueda_tipo viene empaquetado: 'repuesto_no_encontrado:<tipo>[:<parciales>]'.
    instruccion_fn: _instruccion_producto_no_disponible del bot actual (closure
    de create_odoo_tools) — construye el punto 2 a partir de la config del bot
    en vez de un texto fijo. Si no se pasa (compatibilidad), usa el texto de
    siempre.
    """
    partes = busqueda_tipo.split(':', 2)
    tipo = partes[1] if len(partes) > 1 else 'repuesto'
    parciales = partes[2] if len(partes) > 2 else ''
    nombre = _NOMBRES_REPUESTO.get(tipo, tipo)
    if instruccion_fn:
        punto_2 = "2. " + instruccion_fn(
            'repuesto_no_encontrado', referencia,
            default_mensaje=(
                f"Ese repuesto ({nombre}) no está en nuestro catálogo en línea por el "
                f"momento. Voy a pasar tu conversación a un asesor para que verifique "
                f"disponibilidad y precio. 🙏"
            ),
            default_escalar=True,
            motivo_escalar=f"Repuesto no encontrado ({nombre}): {referencia}",
        )
    else:
        punto_2 = (
            "2. Informa al cliente que ese repuesto no esta en el catalogo en linea y que un asesor "
            "verificara disponibilidad y precio. Luego usa escalar_a_asesor con el motivo."
        )
    lines = [
        f"⚠️ El cliente pidio un REPUESTO ({nombre}): '{referencia}'.",
        f"NO hay {nombre} en el catalogo para esa referencia.",
        "REGLAS OBLIGATORIAS:",
        f"1. NO ofrezcas toners, cartuchos ni tintas de esa referencia como si fueran el {nombre} pedido.",
        punto_2,
        "3. Si en el mismo mensaje el cliente pidio ADEMAS cartuchos/toners/tintas, "
        "busca cada uno con una llamada separada.",
    ]
    if parciales:
        lines.append(
            "Coincidencias parciales en catalogo (pueden NO ser compatibles): " + parciales
            + ". Solo mencionalas indicando el modelo exacto al que corresponden "
            "y pregunta al cliente si le sirve."
        )
    return "\n".join(lines)




AVISO_RESPONDER = (
    " AHORA ENVÍALE ESTE TEXTO AL CLIENTE, TAL CUAL, EN TU RESPUESTA: esta tool NO le manda nada por su cuenta — solo prepara el texto/link, y si tú no lo copias en tu respuesta el cliente se queda sin nada, sin que nadie se entere."
)

# Se agrega a toda tool que devuelve el link del portal de una FACTURA. Esa
# página ya trae el botón para descargar el PDF; sin esta instrucción, si el
# cliente pedía "el PDF" después de recibir el link, el agente no sabía que el
# link lo cubre y escalaba a un asesor sin necesidad.
AVISO_PDF_DESDE_LINK = (
    "\n\n📎 SI EL CLIENTE PIDE EL PDF / LA COPIA DESPUÉS DE RECIBIR ESTE LINK: "
    "dile que abra el enlace y descargue el PDF desde el botón de descarga "
    "(\"Descargar\") de esa página. NO escales a un asesor por esto. Escala "
    "solo si responde que el link no abre o que no ve el botón."
)


_FAQ_PALABRAS_VACIAS = {
    "de", "del", "la", "las", "el", "los", "un", "una", "unos", "unas", "y", "o", "en", "para", "por",
    "con", "que", "al", "mi", "su", "sus", "se", "me", "es", "cual", "cuales", "como", "donde", "cuando",
    "hay", "tiene", "tienen", "sobre", "info", "informacion",
}


def _faq_norm(texto) -> str:
    """Minúsculas y sin tildes: «consignación» y «consignacion» son lo mismo."""
    import unicodedata
    base = unicodedata.normalize("NFD", str(texto or "").lower())
    return "".join(c for c in base if unicodedata.category(c) != "Mn")


def _faqs_por_palabras(faqs, tema, bot_id=None, limite=3):
    """Respaldo de `consultar_faq`: FAQs que coinciden por PALABRAS, de mejor a peor.

    `consultar_faq` busca `pregunta ilike tema` con la frase ENTERA, pero `pregunta` es una lista
    de palabras clave («consignación, datos bancarios, cuenta bancaria, …»): «datos bancarios»
    aparece en ella y «datos bancarios transferencia» no, así que según la frase que escribiera el
    modelo la FAQ existía o no. Caso CONCEPCION CECILIA ESPINAL MAZO (573205726837, 2026-11-19):
    pidió pagar por transferencia, el agente buscó tres frases distintas, ninguna calzó, y escaló
    teniendo la FAQ de datos bancarios activa (9 fallos iguales desde el 12-nov).

    Puntúa por palabra del tema (sin tildes, ignorando artículos y preposiciones): una palabra en
    `pregunta` vale 2 y en `respuesta` vale 1. Se acepta si alguna palabra está en `pregunta`, o si
    en `respuesta` coinciden al menos min(2, nº de palabras) — así «transferencia» a secas llega a
    la FAQ de datos bancarios aunque esa palabra solo esté en el texto. Ante igual puntaje gana la
    FAQ propia del bot sobre la global, y luego la de menor `sequence`.
    """
    import re as _re
    palabras = []
    for w in _re.findall(r"[a-z0-9]+", _faq_norm(tema)):
        if len(w) >= 3 and w not in _FAQ_PALABRAS_VACIAS and w not in palabras:
            palabras.append(w)
    if not palabras:
        return []
    candidatas = []
    for f in faqs or []:
        p, r = _faq_norm(f.get("pregunta")), _faq_norm(f.get("respuesta"))
        en_p = sum(1 for w in palabras if w in p)
        en_r = sum(1 for w in palabras if w in r)
        if en_p == 0 and en_r < min(2, len(palabras)):
            continue
        bot = f.get("bot_id")
        propia = 1 if (bot_id and bot and (bot[0] if isinstance(bot, (list, tuple)) else bot) == bot_id) else 0
        candidatas.append((2 * en_p + en_r, propia, -(f.get("sequence") or 0), f))
    candidatas.sort(key=lambda c: c[:3], reverse=True)
    return [c[3] for c in candidatas[:limite]]


_PALABRAS_NUM = {
    'un': 1, 'uno': 1, 'una': 1, 'dos': 2, 'tres': 3, 'cuatro': 4, 'cinco': 5, 'seis': 6,
    'siete': 7, 'ocho': 8, 'nueve': 9, 'diez': 10, 'once': 11, 'doce': 12,
}
_ALT_NUM = 'dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce'


def _numeros_en_palabras(texto):
    """Docenas y cantidades en palabras que van DESPUÉS de una referencia → dígitos.

    «media docena» → 6, «una docena»/«docena» → 12, «dos docenas» → 24, y «664 dos» → «664 2».
    Una palabra suelta solo se convierte si lo que la precede es una referencia (token con algún dígito) y
    lo que la sigue es fin de texto, puntuación, «y», «cajas» o «unidades»: «tengo la 664 para dos» y
    «necesito dos» no se tocan. «un/una/uno» solo cuentan junto a «caja(s)» (si no, son el artículo). Las
    cantidades ANTES de la referencia («dos 664») las lee `_RE_CANT_ANTES` por su cuenta.
    """
    import re as _r
    t = _r.sub(r'\bmedia\s+docena\b', '6', texto, flags=_r.IGNORECASE)
    t = _r.sub(
        r'\b(\d{1,2}|un|uno|una|' + _ALT_NUM + r')\s+docenas?\b',
        lambda m: str((int(m.group(1)) if m.group(1).isdigit() else _PALABRAS_NUM[m.group(1).lower()]) * 12),
        t, flags=_r.IGNORECASE)
    t = _r.sub(r'\bdocena\b', '12', t, flags=_r.IGNORECASE)

    # «caja» sin número = UNA caja: «caja de 105x», «caja 105x», «105x por caja». Solo si va con una
    # referencia (token con dígito) y si no hay ya una cantidad delante («2 caja», «una caja», «media caja»).
    def _caja_sola(m):
        previo = t[:m.start()].rstrip().rsplit(None, 1)
        if previo and (previo[-1].isdigit() or previo[-1].lower() in _PALABRAS_NUM or previo[-1].lower() == 'media'):
            return m.group(0)
        return '1 ' + m.group(0)

    t = _r.sub(
        r'\bcaja\b(?=\s+(?:(?:de|del)\s+)?(?:(?:tintas?|cartuchos?|toners?|t[oó]ners?)\s+)?(?:\w*\d\w*))',
        _caja_sola, t, flags=_r.IGNORECASE)
    t = _r.sub(r'(\S*\d\S*)\s+(?:por|x|en|la)\s+caja\b', r'\1 1 caja', t, flags=_r.IGNORECASE)

    def _post(m):
        previo, pal, resto = m.group(1), m.group(2).lower(), m.group(3)
        if not _r.search(r'\d', previo):
            return m.group(0)
        if pal in ('un', 'uno', 'una') and not _r.match(r'\s*cajas?\b', resto, _r.IGNORECASE):
            return m.group(0)
        return '%s %d%s' % (previo, _PALABRAS_NUM[pal], resto)

    return _r.sub(
        r'(\S+)\s+(' + _ALT_NUM + r'|un|uno|una)\b(\s*cajas?\b|\s*$|\s*[,.;]|\s+y\b|\s+unidades?\b|\s+unds?\b)',
        _post, t, flags=_r.IGNORECASE)


def create_odoo_tools(odoo_context: Optional[Dict[str, Any]] = None):
    """Factory that creates all JPC Odoo tools."""
    odoo = get_odoo_client()

    ch_id = (odoo_context or {}).get("channel_id")
    _phone = (odoo_context or {}).get("phone", "")
    _partner_id = int((odoo_context or {}).get("partner_id") or 0)
    _session_id = int((odoo_context or {}).get("session_id") or 0)
    # Carrito de estado persistido en jwb_bot_context
    _cart = (odoo_context or {}).get("cart") or {}
    # Almacén del bot para filtro de stock (0 = sin restricción)
    _warehouse_id = int((odoo_context or {}).get("bot_warehouse_id") or 0)
    # OJO: la clave es 'warehouse_id'. Odoo 19 lee
    # context['warehouse_id'] or context['search_warehouse']
    # (stock/models/product.py:356) y 'warehouse' a secas se IGNORA en silencio:
    # qty_available devuelve entonces el stock de TODOS los almacenes.
    # Caso real 2026-08-22 (MEGATINTAS): el bot Distribuidor ofreció 7 tintas 544
    # agotadas en su almacén porque existían en el de Usuario Final; un asesor
    # tuvo que apagar el bot.
    _wh_ctx = {"warehouse_id": _warehouse_id} if _warehouse_id else {}
    if not _warehouse_id and odoo_context:  # sin contexto = salud/listado, no hay conversación
        # Sin almacén, qty_available suma TODOS: el bot puede ofrecer lo que su
        # bodega no tiene. Es config faltante, no un modo de operación — se avisa
        # en vez de fallar callado, que fue lo que dejó pasar el caso MEGATINTAS
        # cuatro meses. Los tres bots tienen almacén desde 2026-08-23.
        logger.warning(
            "STOCK SIN FILTRAR: el bot no tiene bot_warehouse_id; qty_available "
            "sumará todos los almacenes y puede ofrecer productos agotados en el "
            "suyo. Configurar 'Almacén' en jpc.whatsapp.bot.config."
        )
    # Preventa (2026-12-04, Blizka): se cotiza aunque no haya inventario; al cliente se le dice que es
    # sobre pedido, sin fecha. Lo activa el bot en Odoo («Cotizar sin existencias»); apagado = como siempre.
    _sin_stock_ok = bool((odoo_context or {}).get("bot_cotiza_sin_stock"))
    # El bot puede dejarle una tarea al asesor sin pausarse (registrar_solicitud_asesor).
    _solicitudes = bool((odoo_context or {}).get("bot_solicitudes") and (odoo_context or {}).get("channel_id"))
    # Lista de precios del bot (se aplica a nuevas cotizaciones)
    _bot_pricelist_id = int((odoo_context or {}).get("bot_pricelist_id") or 0)
    # Política cuando un producto NO tiene regla en la pricelist del bot:
    #   'list_price' (default) → Odoo cae al precio de lista de la ficha
    #   'hide'                 → el producto no se muestra al cliente
    _price_fallback = str((odoo_context or {}).get("price_fallback") or "list_price").strip()
    # ID del bot de WhatsApp (para aviso de búsqueda similar)
    _bot_id = int((odoo_context or {}).get("bot_id") or 0)
    # Catálogo restringido por categoría (2026-11-01, bot Blizka): si el bot trae
    # categorías, SOLO se buscan/cotizan productos dentro de ellas (child_of). Vacío =
    # sin restricción (Megatoner: comportamiento idéntico al de siempre).
    _bot_categ_ids = [int(c) for c in ((odoo_context or {}).get("bot_categ_ids") or []) if c]
    # Sitio web del catálogo (2026-11-22): manda sobre las categorías. El bot solo ofrece lo que se
    # vende en ese sitio ("Sitio web" / "Se vende en los sitios" del producto) y, a diferencia de la
    # web, lo SIN asignar no entra. Sin sitio ni categorías = sin restricción (Megatoner clásico).
    _bot_website_id = int((odoo_context or {}).get("bot_website_id") or 0)
    _bot_restringido = bool(_bot_website_id or _bot_categ_ids)

    def _dom_catalogo(prefijo=""):
        """Dominio del catálogo del bot sobre product.template (prefijo='') o product.product
        (prefijo='product_tmpl_id.'). Una sola definición para todos los candados."""
        if _bot_website_id:
            return ["|", (prefijo + "website_id", "=", _bot_website_id),
                    (prefijo + "jpc_website_ids", "in", [_bot_website_id])]
        if _bot_categ_ids:
            return [(prefijo + "categ_id", "child_of", _bot_categ_ids)]
        return []
    # URL base de los enlaces de producto de este bot (default: Megatoner).
    _bot_site_url = (
        str((odoo_context or {}).get("bot_site_url") or "").strip().rstrip("/")
        or "https://www.megatoner.co"
    )
    # El bot solo responde con las FAQs propias (no las globales de Megatoner).
    _faq_solo_propias = bool((odoo_context or {}).get("faq_solo_propias"))
    # Dónde busca productos este bot: lista ORDENADA de fuentes ACTIVAS configurada en Odoo
    # («Dónde busca productos el bot», pestaña Ventas): [{tipo, atributo_id, coincidencia,
    # es_impresora}]. Ausente o vacía = el orden de siempre (exacto → similar → impresoras
    # compatibles → Sku OEM), así que un bot sin la lista, o un Odoo que aún no la manda, se
    # comporta exactamente igual que antes de existir esta configuración.
    _fuentes_busqueda = [
        f for f in ((odoo_context or {}).get("busqueda_fuentes") or [])
        if isinstance(f, dict) and f.get("tipo")
    ]

    # Empresa relacionada (miembro/principal) a cuyo nombre se arma el pedido de este chat; 0 = la del
    # contacto. Mutable: facturar_a_otra_empresa la cambia y vale desde ese mismo turno.
    _empresa_uso = {"id": int(((odoo_context or {}).get("empresas_pedido") or {}).get("en_uso_id") or 0),
                    "elegir": bool(((odoo_context or {}).get("empresas_pedido") or {}).get("por_elegir"))}
    _FALTA_EMPRESA = (
        "⏸️ NO se creó la cotización: falta saber para cuál empresa es. Pregúntale AHORA «¿Para cuál empresa es este "
        "pedido?» con los nombres de [A NOMBRE DE QUIÉN VA EL PEDIDO]. Si ya lo dijo en esta conversación, llama "
        "facturar_a_otra_empresa(empresa, para='nuevo') con ese nombre (sirve también para la propia) y vuelve a "
        "crearla. No escales por esto.")

    def _cliente_del_pedido(pid):
        """A nombre de quién nace una cotización."""
        return _empresa_uso["id"] or _commercial_id(pid) or pid

    _commercial_cache = {}

    def _commercial_id(pid=None):
        """ID de la empresa (commercial_partner_id) del partner dado o del cliente del chat.

        Las cotizaciones/facturas quedan a nombre de la EMPRESA aunque escriba un
        contacto individual — toda validación de pertenencia y búsqueda por cliente
        debe usar este ID como raíz del child_of. Retorna el mismo id si el partner
        no tiene empresa padre; 0 si no hay partner.
        """
        base = int(pid or _partner_id or 0)
        if not base:
            return 0
        if base in _commercial_cache:
            return _commercial_cache[base]
        cid = base
        try:
            rows = odoo.read("res.partner", [base], ["commercial_partner_id"])
            cp = rows[0].get("commercial_partner_id") if rows else None
            cp_id = cp[0] if isinstance(cp, (list, tuple)) else int(cp or 0)
            cid = cp_id or base
        except Exception:
            pass
        _commercial_cache[base] = cid
        return cid

    _respuesta_producto_cache = {}

    def _obtener_respuesta_producto(categoria, referencia="", default_mensaje="", default_escalar=True):
        """Config por bot (jpc.whatsapp.bot.producto.respuesta) de mensaje +
        escalar para una categoría de "producto no disponible". Si el bot no
        tiene esa categoría configurada, cae al default hardcodeado (mismo
        comportamiento de siempre) — así activar la tabla no rompe bots sin
        configurar. {referencia} en el mensaje se reemplaza por el texto real.
        """
        cache_key = (_bot_id, categoria)
        if cache_key in _respuesta_producto_cache:
            mensaje, escalar = _respuesta_producto_cache[cache_key]
        else:
            mensaje, escalar = default_mensaje, default_escalar
            if _bot_id:
                try:
                    res = odoo.execute_kw(
                        "jpc.whatsapp.bot.config", "jwb_obtener_respuesta_producto",
                        [[_bot_id], categoria],
                    )
                    if res and res.get("ok"):
                        mensaje = res.get("mensaje") or default_mensaje
                        escalar = bool(res.get("escalar_a_asesor"))
                except Exception as e:
                    logger.warning("_obtener_respuesta_producto categoria=%s: %s", categoria, e)
            _respuesta_producto_cache[cache_key] = (mensaje, escalar)
        return (mensaje or "").replace("{referencia}", referencia or ""), escalar

    def _instruccion_producto_no_disponible(categoria, referencia, default_mensaje,
                                             default_escalar=True, motivo_escalar=None):
        """Arma la instrucción completa para el LLM (mensaje + qué hacer con
        escalar_a_asesor) a partir de la config de _obtener_respuesta_producto."""
        mensaje, escalar = _obtener_respuesta_producto(
            categoria, referencia, default_mensaje, default_escalar,
        )
        partes = [f"Dile al cliente algo como: '{mensaje}'"]
        if escalar and _solicitudes:
            motivo = motivo_escalar or f"{categoria}: {referencia}"
            _pedido = ""
            if _RE_SOBRE_PEDIDO.search(referencia or ''):
                _pedido = (
                    "\nSi lo que quiere es COMPRAR papel, una impresora, un cabezal o una cinta (no el "
                    "cartucho de su impresora): dile que eso lo manejamos SOBRE PEDIDO y que un asesor le "
                    "confirma precio y tiempo; pide antes la referencia y la cantidad si faltan."
                )
            return (
                "Dile al cliente que esa referencia no la ves en el catálogo en línea y que le dejas la "
                "consulta a un asesor para que revise disponibilidad y precio con proveedores y le escriba "
                "por este mismo chat. NO digas que transfieres la conversación, no prometas hora y ofrécele "
                "seguir con lo demás que necesite.\n"
                f"Usa registrar_solicitud_asesor(categoria='producto', motivo='{motivo}', detalle=...) con "
                "cantidad, marca y modelo de impresora si los dio. NO uses escalar_a_asesor por esto."
                + _pedido
            )
        if escalar:
            motivo = motivo_escalar or f"{categoria}: {referencia}"
            partes.append(f"Luego usa escalar_a_asesor con motivo '{motivo}'.")
        else:
            partes.append("NO escales por esto — ya quedó resuelto informando al cliente.")
        return "\n".join(partes)

    # ── Seguridad: el cliente es SIEMPRE el del chat (auditoría H-08/H-10, 2026-12-04) ──
    # Muchas tools reciben partner_id / order_id / invoice_id / picking_id que escribe el modelo.
    # Antes casi ninguna comprobaba que fueran del cliente del chat: bastaba otro número —por error
    # o porque el cliente lo pedía— para listar facturas, deuda o pedidos de otra empresa, o para
    # recibir su factura o un enlace de pago con token de acceso. En una conversación de WhatsApp
    # (hay channel_id) la decisión la toma Odoo con `discuss.channel.jwb_ids_del_cliente`: su
    # empresa, más lo que nosotros pusimos en ese chat (carrito, plantillas enviadas a ese número).
    # Sin channel_id (asistente interno de ventas, MIA Call) no cambia nada.
    _MODO_CLIENTE = bool(ch_id)
    _NO_ES_DEL_CLIENTE = (
        "❌ Ese documento no pertenece al cliente de este chat: no se consultó ni se envió nada. "
        "Nunca compartas datos de otros clientes. Si el cliente asegura que es suyo, pídele el "
        "número exacto (factura o pedido) o escala a un asesor."
    )
    _SIN_CLIENTE = (
        "❌ No tengo identificado al cliente de este chat, así que no puedo consultar sus datos. "
        "Pídele su NIT o cédula (completar_datos_facturacion) o escala a un asesor."
    )

    def _ids_del_cliente(modelo, ids):
        """De `ids`, los que el cliente del chat puede ver. Sin chat: todos (sin cambios).
        Ante un error responde [] (falla cerrado: un «sí» equivocado entrega datos ajenos)."""
        ids = [int(i) for i in (ids or []) if i]
        if not _MODO_CLIENTE:
            return ids
        if not ids:
            return []
        try:
            return odoo.execute_kw("discuss.channel", "jwb_ids_del_cliente", [[ch_id], modelo, ids]) or []
        except Exception as e:
            logger.error("SEGURIDAD jwb_ids_del_cliente canal=%s %s %s: %s — se niega", ch_id, modelo, ids, e)
            return []

    _TODOS_LOS_ESTADOS = ("draft", "sent", "sale", "done", "cancel")

    def _es_doc_del_cliente(modelo, doc_id):
        return bool(_ids_del_cliente(modelo, [doc_id]))

    def _cliente_del_chat(pid=None):
        """partner_id que puede usar la tool. En un chat: el pedido si es del cliente (su empresa, un
        contacto suyo o la empresa de un pedido que le enviamos); si no, el del chat. 0 = no hay
        cliente identificado (la tool debe negarse a mostrar datos privados)."""
        pid = int(pid or 0)
        if not _MODO_CLIENTE:
            return pid
        if pid and pid != _partner_id:
            if _es_doc_del_cliente("res.partner", pid):
                return pid
            logger.warning("SEGURIDAD: el modelo pidió partner_id=%s y el cliente del chat=%s es otro — "
                           "se usa el del chat (canal=%s)", pid, _partner_id, ch_id)
        return _partner_id

    def _es_del_cliente(order_partner):
        """True si order_partner (m2o de sale.order.partner_id) es el cliente actual,
        su empresa, o un contacto de ella."""
        if not _partner_id:
            return True
        opid = order_partner[0] if isinstance(order_partner, (list, tuple)) else int(order_partner or 0)
        _cid = _commercial_id()
        if opid in (_partner_id, _cid):
            return True
        try:
            return bool(odoo.search_read(
                "res.partner",
                [("id", "child_of", _cid), ("id", "=", opid)], ["id"], 1,
            ))
        except Exception:
            return False

    def _resolver_order_id_cliente(order_id: int, estados=("draft", "sent", "sale")):
        """Valida que order_id pertenezca al cliente actual (o su empresa); si no,
        intenta resolverlo por nombre dentro de la familia del cliente (cubre el caso
        de que el LLM haya confundido el order_id numérico con los dígitos del NOMBRE
        de la cotización, ej. 'S53654' -> 53654, que puede coincidir por azar con el
        ID real de una orden de OTRO cliente).

        Retorna (order_id_resuelto, record) o (None, None) si no se pudo resolver de
        forma segura para este cliente — en ese caso el llamador NO debe operar sobre
        el order_id original.
        """
        recs = odoo.search_read(
            "sale.order",
            [("id", "=", order_id), ("state", "in", list(estados))],
            ["id", "name", "partner_id"], limit=1,
        )
        if recs and (_es_doc_del_cliente("sale.order", order_id) if _MODO_CLIENTE
                     else _es_del_cliente(recs[0].get("partner_id"))):
            return order_id, recs[0]

        if not _partner_id:
            # Sin cliente en contexto no hay forma segura de validar: fuera de un chat se usa tal
            # cual (asistente interno); en un chat se niega (lo del carrito ya pasó arriba).
            if _MODO_CLIENTE:
                return None, None
            return (order_id, recs[0]) if recs else (None, None)

        alt = odoo.search_read(
            "sale.order",
            [
                ("partner_id", "child_of", _commercial_id()),
                ("name", "ilike", str(order_id)),
                ("state", "in", list(estados)),
            ],
            ["id", "name", "partner_id"], limit=1,
        )
        if alt:
            if recs:
                logger.warning(
                    "_resolver_order_id_cliente: order_id=%s no pertenece al partner %s "                    "(es de partner=%s) — resuelto como %s (ID:%s) por nombre",
                    order_id, _partner_id, recs[0].get("partner_id"), alt[0]["name"], alt[0]["id"],
                )
            return alt[0]["id"], alt[0]

        return None, None

    def _verificar_stock_o_sugerir(product_id: int, cantidad: float = 1.0):
        """Bloquea agregar a una cotización un producto sin stock suficiente en el
        almacén del bot. Si está agotado, busca variantes hermanas (ej. con
        chip/sin chip del mismo tóner — MISMO código entre paréntesis del
        jpc_pos_name, ej. '(M-W1500X)', aunque el jpc_pos_name completo difiera
        porque incluye la palabra 'con chip'/'sin chip') que SÍ tengan stock,
        para poder ofrecerlas de inmediato en vez de solo rechazar.

        Retorna None si hay stock suficiente (puede proceder). Si no, retorna un
        mensaje de error con instrucción para el agente — el llamador NO debe
        crear la línea.
        """
        if _sin_stock_ok:
            return None
        try:
            prods = odoo.search_read(
                "product.product", [("id", "=", product_id)],
                ["qty_available", "jpc_pos_name", "name", "product_tmpl_id"],
                limit=1,
                **({"context": _wh_ctx} if _warehouse_id else {}),
            )
        except Exception as e:
            logger.warning("_verificar_stock_o_sugerir: error leyendo producto=%s: %s", product_id, e)
            return None  # no bloquear por un error de lectura — mejor dejar pasar
        if not prods:
            return None
        p = prods[0]
        disponible = p.get("qty_available") or 0
        if disponible >= cantidad:
            return None

        nombre = p.get("jpc_pos_name") or p.get("name") or f"producto {product_id}"
        msg = (
            f"❌ '{nombre}' está AGOTADO (disponible: {disponible:.0f}, solicitado: "
            f"{cantidad:.0f}). NO se agregó a la cotización.\n"
        )
        try:
            pos_name = p.get("jpc_pos_name") or ""
            tmpl = p.get("product_tmpl_id")
            tmpl_id = tmpl[0] if isinstance(tmpl, (list, tuple)) else tmpl
            m = re.search(r'\(([^)]+)\)', pos_name)
            codigo = m.group(1).strip() if m else ""
            codigo_base = re.sub(r'\s*sc$', '', codigo, flags=re.IGNORECASE).strip()
            if codigo_base:
                hermanos = odoo.search_read(
                    "product.template",
                    [("jpc_pos_name", "ilike", codigo_base), ("id", "!=", tmpl_id), ("active", "=", True), ("is_published", "=", True)],
                    ["id"], limit=10,
                )
                tmpl_ids = [h["id"] for h in hermanos]
                if tmpl_ids:
                    variantes = odoo.search_read(
                        "product.product",
                        [("product_tmpl_id", "in", tmpl_ids), ("active", "=", True), ("is_published", "=", True)],
                        ["id", "default_code", "display_name", "qty_available"],
                        limit=10,
                        **({"context": _wh_ctx} if _warehouse_id else {}),
                    )
                    alternativas = [v for v in variantes if (v.get("qty_available") or 0) >= cantidad]
                    if alternativas:
                        msg += "Alternativas disponibles (misma referencia, otra variante):\n"
                        for v in alternativas:
                            msg += (f"  • {v.get('display_name')} (product_id={v['id']}) — "
                                    f"stock: {v.get('qty_available'):.0f}\n")
                        msg += "Ofrécele estas opciones al cliente en vez de la agotada."
                    else:
                        msg += _instruccion_producto_no_disponible(
                            'agotado_cotizacion', nombre,
                            default_mensaje=(
                                "No tengo suficiente stock de ese producto para la "
                                "cantidad que necesitas en este momento."
                            ),
                            default_escalar=False,
                            motivo_escalar=f"Producto agotado sin alternativas: {nombre}",
                        )
                else:
                    msg += _instruccion_producto_no_disponible(
                        'agotado_cotizacion', nombre,
                        default_mensaje=(
                            "No tengo suficiente stock de ese producto para la "
                            "cantidad que necesitas en este momento."
                        ),
                        default_escalar=False,
                        motivo_escalar=f"Producto agotado sin alternativas: {nombre}",
                    )
        except Exception as e:
            logger.warning("_verificar_stock_o_sugerir: error buscando alternativas: %s", e)
            msg += _instruccion_producto_no_disponible(
                'agotado_cotizacion', nombre,
                default_mensaje=(
                    "No tengo suficiente stock de ese producto para la "
                    "cantidad que necesitas en este momento."
                ),
                default_escalar=False,
                motivo_escalar=f"Producto agotado sin alternativas: {nombre}",
            )
        return msg

    def _merge_bot_context(updates: dict):
        """Fusiona updates en jwb_bot_context del canal sin sobrescribir otras claves."""
        if not ch_id:
            return
        try:
            odoo.execute_kw(
                "discuss.channel", "jwb_merge_bot_context",
                [[ch_id], json.dumps(updates, ensure_ascii=False)],
            )
        except Exception as e:
            logger.warning("_merge_bot_context: %s", e)

    def _get_carrito_id() -> int | None:
        """Retorna el ID del carrito abierto para este canal, creándolo si no existe."""
        if not ch_id:
            return None
        try:
            existing = odoo.search_read(
                "jpc.whatsapp.bot.carrito",
                [["channel_id", "=", ch_id], ["state", "=", "open"]],
                ["id"], limit=1,
            )
            if existing:
                return existing[0]["id"]
            vals = {"channel_id": ch_id, "state": "open"}
            if _session_id:
                vals["session_id"] = _session_id
            if _partner_id:
                vals["partner_id"] = _partner_id
            return odoo.create("jpc.whatsapp.bot.carrito", vals)
        except Exception as e:
            logger.warning("_get_carrito_id: %s", e)
            return None

    def _upsert_carrito_linea(
        product_id: int,
        product_name: str,
        search_term: str = "",
        tarjeta_mostrada: bool = False,
        precio_mostrado: bool = False,
        precio_unit: float = 0.0,
        precio_total: float = 0.0,
        qty_solicitada: float | None = None,
    ) -> int | None:
        """Crea o actualiza una línea de carrito para el producto dado."""
        carrito_id = _get_carrito_id()
        if not carrito_id:
            return None
        try:
            existing = odoo.search_read(
                "jpc.whatsapp.bot.carrito.linea",
                [["carrito_id", "=", carrito_id], ["product_id", "=", product_id]],
                ["id"], limit=1,
            )
            vals = {"product_name": product_name, "tarjeta_mostrada": tarjeta_mostrada}
            if search_term:
                vals["search_term"] = search_term
            if precio_mostrado:
                vals["precio_mostrado"] = True
                vals["precio_unit"] = precio_unit
                vals["precio_total"] = precio_total
            if qty_solicitada is not None:
                vals["qty_solicitada"] = qty_solicitada
            if existing:
                odoo.execute_kw(
                    "jpc.whatsapp.bot.carrito.linea", "write",
                    [[existing[0]["id"]], vals],
                )
                return existing[0]["id"]
            vals.update({
                "carrito_id": carrito_id,
                "product_id": product_id,
                "search_term": search_term or "",
                "qty_solicitada": 0.0,
                "seleccionado_cotizar": True,
            })
            return odoo.create("jpc.whatsapp.bot.carrito.linea", vals)
        except Exception as e:
            logger.warning("_upsert_carrito_linea product=%s: %s", product_id, e)
            return None

    def _actualizar_carrito_linea_cotizada(
        product_id: int,
        product_name: str,
        sale_order_line_id: int,
        qty: float,
        order_id: int,
    ):
        """Actualiza la línea del carrito cuando el producto ya fue agregado a la cotización."""
        try:
            carrito = odoo.search_read(
                "jpc.whatsapp.bot.carrito",
                [["channel_id", "=", ch_id], ["state", "in", ["open", "quoted"]]],
                ["id"], limit=1,
            )
            if not carrito:
                return
            carrito_id = carrito[0]["id"]
            linea = odoo.search_read(
                "jpc.whatsapp.bot.carrito.linea",
                [["carrito_id", "=", carrito_id], ["product_id", "=", product_id]],
                ["id"], limit=1,
            )
            if linea:
                odoo.execute_kw(
                    "jpc.whatsapp.bot.carrito.linea", "write",
                    [[linea[0]["id"]], {
                        "sale_order_line_id": sale_order_line_id,
                        "qty_solicitada": qty,
                        "product_name": product_name,
                    }],
                )
            odoo.execute_kw(
                "jpc.whatsapp.bot.carrito", "write",
                [[carrito_id], {"sale_order_id": order_id, "state": "quoted"}],
            )
        except Exception as e:
            logger.warning("_actualizar_carrito_linea_cotizada: %s", e)

    def _quitar_carrito_linea_cotizada(product_id: int):
        """Al quitar un producto de la cotización, desvincula su línea en el carrito
        (deja de contar como cotizada y como seleccionada para cotizar)."""
        try:
            carrito = odoo.search_read(
                "jpc.whatsapp.bot.carrito",
                [["channel_id", "=", ch_id], ["state", "in", ["open", "quoted"]]],
                ["id"], limit=1,
            )
            if not carrito:
                return
            linea = odoo.search_read(
                "jpc.whatsapp.bot.carrito.linea",
                [["carrito_id", "=", carrito[0]["id"]], ["product_id", "=", product_id]],
                ["id"], limit=1,
            )
            if linea:
                odoo.execute_kw(
                    "jpc.whatsapp.bot.carrito.linea", "write",
                    [[linea[0]["id"]], {
                        "sale_order_line_id": False,
                        "seleccionado_cotizar": False,
                    }],
                )
        except Exception as e:
            logger.warning("_quitar_carrito_linea_cotizada: %s", e)

    def _base_url():
        # bot_agent (least-privilege) no tiene acceso directo a ir.config_parameter
        # (endurecimiento de seguridad 2026-07-08) — se usa jwb_get_base_url, que
        # expone SOLO este valor puntual vía sudo() del lado Odoo.
        try:
            return odoo.execute_kw("jpc.whatsapp.bot.config", "jwb_get_base_url", []) or ""
        except Exception as e:
            logger.warning("_base_url: %s", e)
            return ""

    def _ficha_producto(ids: list, max_prods: int = 3) -> str:
        """Ficha de producto lista para copiar, en UN solo mensaje.

        Sustituye al envío automático de tarjetas. La tarjeta la mandaba el CÓDIGO
        como efecto secundario de buscar, antes de que el modelo hubiera decidido
        si el producto era el correcto, así que el cliente recibía dos mensajes y
        el segundo podía contradecir al primero (caso Hernan 2026-08-23: tarjeta
        del Tóner HP 12A seguida de "tu DeskJet usa HP 61"). Ahora esto solo
        DEVUELVE texto; enviarlo o no es decisión del modelo.

        Los precios los calcula Odoo con la configuración del bot —dos listas en
        Usuario Final, unidad/caja en Distribuidor— para que no puedan inventarse.
        """
        if not ch_id:
            return ""
        ids_cut = ids[:max(1, min(3, int(max_prods)))]
        try:
            result = odoo.execute_kw(
                "discuss.channel", "jwb_texto_producto",
                [[ch_id], ids_cut],
            )
            if not isinstance(result, dict):
                return ""
            if result.get("errors"):
                logger.warning("_ficha_producto: %s", result["errors"][:2])
            return result.get("texto") or ""
        except Exception:
            logger.exception("_ficha_producto: error RPC")
            return ""

    _precio_canal_cache = {}

    def _tiene_precio_canal(product_id):
        """True si el producto tiene regla aplicable (qty=1) en la pricelist del bot.

        Usado con price_fallback='hide': sin regla, Odoo caería al precio de
        lista de la ficha del producto — que puede no ser el precio del canal.
        """
        if not _bot_pricelist_id:
            return True
        if product_id in _precio_canal_cache:
            return _precio_canal_cache[product_id]
        ok = True
        try:
            prod = odoo.read("product.product", [product_id], ["product_tmpl_id", "categ_id"])
            if prod:
                tmpl = prod[0].get("product_tmpl_id")
                tmpl_id = tmpl[0] if isinstance(tmpl, (list, tuple)) else int(tmpl or 0)
                categ = prod[0].get("categ_id")
                categ_id = categ[0] if isinstance(categ, (list, tuple)) else int(categ or 0)
                domain = [
                    ("pricelist_id", "=", _bot_pricelist_id),
                    ("min_quantity", "<=", 1),
                    "|", "|", "|",
                    ("product_id", "=", product_id),
                    ("product_tmpl_id", "=", tmpl_id),
                    ("applied_on", "=", "3_global"),
                    "&", ("applied_on", "=", "2_product_category"),
                    ("categ_id", "parent_of", categ_id),
                ]
                ok = bool(odoo.search_read("product.pricelist.item", domain, ["id"], 1))
            else:
                ok = False
        except Exception as e:
            logger.warning("_tiene_precio_canal product=%s: %s", product_id, e)
            ok = True  # ante la duda, no ocultar
        _precio_canal_cache[product_id] = ok
        return ok

    _precio_cliente_cache = {}
    _precio_lista_cache = {}  # {product_id: (precio de lista, % de descuento)}, solo si hay descuento

    def _txt_lista(product_id):
        """Precio normal y descuento de un producto en promoción, para mostrar los dos al cliente."""
        if product_id not in _precio_lista_cache:
            return ""
        lleno, dcto = _precio_lista_cache[product_id]
        return f" | PRECIO_LISTA:{_fmt_currency(lleno)} | DESCUENTO:{dcto:.0f}%"

    _REGLA_PRECIO_LISTA = (
        "PRECIO_x1 es el que se cobra; PRECIO_LISTA es el precio normal. Si el cliente pregunta por precios "
        "o promociones, muéstrale los dos y el porcentaje de descuento."
    )

    def _precio_neto(linea):
        """Precio unitario que de verdad se cobra, desde una línea de pedido.

        En el catálogo simple (Blizka) la preventa es una regla en PORCENTAJE: Odoo deja el precio
        lleno en price_unit y el descuento aparte, y se le informaba al cliente el precio sin el 35 %
        que la web sí aplica (2026-12-04). Fuera de ese catálogo no cambia nada.
        """
        precio = float(linea.get("price_unit") or 0)
        if _bot_restringido and _catalogo_simple():
            precio *= 1 - float(linea.get("discount") or 0) / 100.0
        return precio

    def _get_product_price_for_client(product_id, partner_id):
        """Precio unitario a qty=1 con la pricelist del bot (default_pricelist_id). Retorna float o None."""
        if not partner_id:
            return None
        # Cada llamada crea y borra una sale.order: en un mismo turno se pedía el
        # precio del mismo producto varias veces (listado, resumen, tarjeta) y se
        # pagaba entero cada vez. El precio no cambia dentro del turno.
        _ck = (product_id, partner_id)
        if _ck in _precio_cliente_cache:
            return _precio_cliente_cache[_ck]
        try:
            order_vals = {
                "partner_id": partner_id,
                "state": "draft",
                "payment_method_id": 215,
            }
            if _bot_pricelist_id:
                order_vals["pricelist_id"] = _bot_pricelist_id
            order_id = odoo.create("sale.order", order_vals)
            line_id = odoo.create("sale.order.line", {
                "order_id": order_id,
                "product_id": product_id,
                "product_uom_qty": 1.0,
            })
            lines = odoo.read("sale.order.line", [line_id], ["price_unit", "discount"])
            odoo.execute_kw("sale.order", "unlink", [[order_id]])
            if lines:
                _precio = _precio_neto(lines[0])
                _lleno = float(lines[0].get("price_unit") or 0)
                if _precio < _lleno:
                    _precio_lista_cache[product_id] = (_lleno, float(lines[0].get("discount") or 0))
                _precio_cliente_cache[_ck] = _precio
                return _precio
        except Exception as e:
            logger.warning("_get_product_price_for_client product=%s: %s", product_id, e)
        return None

    def _precio_es_vendible(product_id):
        """False si el producto calcula un precio de 0 con la pricelist del bot.

        Un $0 nunca es un precio real: es una regla de pricelist rota o faltante.
        Caso real 2026-08-23 (lista 11 'Canales'): el HP 38A/42X/45A y el HP 37A
        calculaban $0 por reglas duplicadas, y el bot Distribuidor los ofrecía
        gratis — ya se materializó en el pedido S48158 (2 unidades a $0).

        `obtener_precio` ya bloqueaba el $0 al cotizar, pero el producto igual
        aparecía en el listado y en el resumen: el cliente lo veía ofrecido y solo
        al pedirlo se escalaba. Ante la duda (sin partner, o error de cálculo) se
        devuelve True: ocultar de más dejaría al cliente sin ver productos buenos.
        """
        if not _partner_id:
            return True
        precio = _get_product_price_for_client(product_id, _partner_id)
        if precio is None:
            return True
        return precio > 0

    # ── CLIENTES ──────────────────────────────────────────────────────────

    @tool
    def obtener_cliente_whatsapp() -> str:
        """Identificar automáticamente al cliente del chat de WhatsApp actual.

        USA ESTA HERRAMIENTA PRIMERO si necesitas el partner_id del cliente.
        Si partner_id > 0 en odoo_context, el cliente ya está identificado y
        NO necesitas llamar esta herramienta — usa directamente ese partner_id.
        """
        ctx = odoo_context or {}
        _partner_id = ctx.get("partner_id")
        _partner_name = ctx.get("partner_name", "")
        _partner_vat = ctx.get("partner_vat", "")
        _partner_city = ctx.get("partner_city", "")

        if _partner_id and int(_partner_id) > 0 and _partner_name:
            return (
                f"✅ Cliente identificado:\n"
                f"ID: {_partner_id}\n"
                f"Nombre: {_partner_name}\n"
                f"NIT/CC: {_partner_vat or 'N/A'}\n"
                f"Teléfono: {_phone or 'N/A'}\n"
                f"Ciudad: {_partner_city or 'N/A'}"
            )

        if _partner_id and int(_partner_id) > 0:
            try:
                recs = odoo.read(
                    "res.partner", [int(_partner_id)],
                    ["id","name","vat","phone","email","city","credit","debit"]
                )
                if recs:
                    p = recs[0]
                    return (
                        f"✅ Cliente identificado:\n"
                        f"ID: {p['id']}\n"
                        f"Nombre: {p.get('name','N/A')}\n"
                        f"NIT/CC: {p.get('vat','N/A')}\n"
                        f"Teléfono: {p.get('phone','N/A')}\n"
                        f"Ciudad: {p.get('city','N/A')}\n"
                        f"Deuda pendiente: {_fmt_currency(p.get('debit',0))}"
                    )
            except Exception as e:
                logger.warning("obtener_cliente_whatsapp: error leyendo partner_id=%s: %s", _partner_id, e)

        if _phone:
            clean = "".join(c for c in _phone if c.isdigit())[-8:]
            try:
                partners = odoo.search_read(
                    "res.partner",
                    [("phone", "ilike", clean)],
                    ["id","name","vat","phone","city","credit","debit"],
                    1,
                )
                if partners:
                    p = partners[0]
                    return (
                        f"✅ Cliente identificado por teléfono:\n"
                        f"ID: {p['id']}\n"
                        f"Nombre: {p.get('name','N/A')}\n"
                        f"NIT/CC: {p.get('vat','N/A')}\n"
                        f"Teléfono: {p.get('phone','N/A')}\n"
                        f"Ciudad: {p.get('city','N/A')}\n"
                        f"Deuda pendiente: {_fmt_currency(p.get('debit',0))}"
                    )
            except Exception as e:
                logger.warning("obtener_cliente_whatsapp: error buscando por teléfono: %s", e)

        return (
            "⚠️ Cliente no identificado en el sistema.\n"
            "Teléfono del canal: " + (_phone or "no disponible") + "\n"
            "Solicita al cliente su nombre o empresa para registrarlo."
        )

    @tool
    def consultar_faq(tema: str) -> str:
        """Consultar preguntas frecuentes de la empresa: métodos de pago, garantía, envíos,
        horario, devoluciones, documentos corporativos (RUT, cámara de comercio,
        certificado bancario, etc). USAR para políticas/procesos generales, no para
        productos específicos.

        Si la respuesta indica un documento disponible, usa enviar_documento_faq(faq_id)
        para enviarlo — respeta la instrucción de confirmación si la trae.
        """
        bot_id = (odoo_context or {}).get("bot_id")
        campos = ["id", "pregunta", "respuesta", "categoria", "bot_id",
                  "documento_filename", "requiere_confirmacion"]
        try:
            # Buscar FAQs que coincidan: primero específicas del bot, luego globales
            domain_bot = [
                ("active", "=", True),
                ("pregunta", "ilike", tema),
            ]
            if bot_id:
                domain_bot.append(("bot_id", "=", bot_id))
            faqs = odoo.search_read("jpc.whatsapp.bot.faq", domain_bot, campos, limit=3)
            # Si no encontró del bot específico, buscar globales
            if not faqs and bot_id and not _faq_solo_propias:
                faqs = odoo.search_read(
                    "jpc.whatsapp.bot.faq",
                    [("active", "=", True), ("pregunta", "ilike", tema), ("bot_id", "=", False)],
                    campos, limit=3,
                )
            if not faqs:
                # Respaldo por palabras (ver _faqs_por_palabras): la búsqueda de arriba exige la frase
                # entera dentro de la lista de palabras clave de la FAQ y fallaba según cómo la escribiera
                # el modelo. Solo corre si lo anterior no encontró nada: lo que hoy funciona no cambia.
                if bot_id:
                    dom_c = [("active", "=", True), ("bot_id", "=", bot_id)] if _faq_solo_propias else [
                        ("active", "=", True), ("bot_id", "in", [bot_id, False])]
                else:
                    dom_c = [("active", "=", True)]
                candidatas = odoo.search_read(
                    "jpc.whatsapp.bot.faq", dom_c, campos + ["sequence"], limit=300)
                faqs = _faqs_por_palabras(candidatas, tema, bot_id=bot_id)
                if faqs:
                    logger.info("consultar_faq: respaldo por palabras tema=%r → faq %s",
                                tema, [f.get("id") for f in faqs])
            if not faqs:
                return f"No encontré información sobre '{tema}'. Escala al asesor si es urgente."

            partes = []
            for f in faqs:
                texto = f.get("respuesta", "") or ""
                nombre_doc = f.get("documento_filename")
                if nombre_doc:
                    if f.get("requiere_confirmacion"):
                        texto += (
                            f"\n[Tengo el documento '{nombre_doc}' listo, pero esta FAQ "
                            f"requiere confirmación previa — NO lo envíes todavía. Pregúntale "
                            f"al cliente si esto es exactamente lo que necesita. Solo si "
                            f"confirma explícitamente, llama "
                            f"enviar_documento_faq(faq_id={f['id']}).]"
                        )
                    else:
                        texto += (
                            f"\n[Documento disponible: '{nombre_doc}'. Usa "
                            f"enviar_documento_faq(faq_id={f['id']}) para enviarlo.]"
                        )
                if texto:
                    partes.append(texto)
            return "\n\n".join(partes)
        except Exception as e:
            logger.warning("consultar_faq: %s", e)
            return f"No pude consultar la información sobre '{tema}'."

    @tool
    def enviar_documento_faq(faq_id: int) -> str:
        """Enviar por WhatsApp el documento adjunto de una FAQ (ej: certificado bancario,
        RUT, cámara de comercio). Usa el faq_id retornado por consultar_faq.

        Si consultar_faq indicó que esa FAQ requiere confirmación previa, NO llames esta
        tool hasta que el cliente haya confirmado explícitamente que es lo que necesita.
        """
        if not ch_id:
            return "No hay canal activo para enviar el documento."
        try:
            result = odoo.execute_kw(
                "jpc.whatsapp.bot.funciones.negocio",
                "action_enviar_documento_faq_agente",
                [[]],
                {"faq_id": faq_id, "channel_id": ch_id},
            )
            return result or "✅ Documento enviado."
        except Exception as e:
            return f"Error enviando el documento: {str(e)}"

    @tool
    def buscar_cliente(query: str = "", phone: str = "", limit: int = 5) -> str:
        """Buscar un cliente en Odoo por nombre, NIT, email o teléfono."""
        if phone:
            clean = "".join(c for c in phone if c.isdigit())[-8:]
            domain = [("phone", "ilike", clean)]
        elif query:
            domain = ["|", "|", ("name", "ilike", query),
                      ("vat", "ilike", query), ("email", "ilike", query)]
        else:
            domain = [("customer_rank", ">", 0)]
        partners = odoo.search_read(
            "res.partner", domain,
            ["id","name","vat","phone","email","city","credit","debit"], limit)
        if _MODO_CLIENTE and partners:
            # Seguridad: desde un chat solo se ve al propio cliente (su empresa y contactos), nunca
            # el NIT, teléfono o deuda de otra empresa.
            _ok = set(_ids_del_cliente("res.partner", [p["id"] for p in partners]))
            partners = [p for p in partners if p["id"] in _ok]
        if not partners:
            return "No se encontraron clientes con ese criterio."
        lines = []
        for p in partners:
            saldo = (p.get("debit") or 0)
            lines.append(f"ID:{p['id']} | {p.get('name','')} | NIT:{p.get('vat','N/A')} | "
                         f"Tel:{p.get('phone','N/A')} | "
                         f"Ciudad:{p.get('city','N/A')} | Deuda:{_fmt_currency(saldo)}")
        return "\n".join(lines)

    @tool
    def registrar_cliente(nombre: str, telefono: str = "", email: str = "",
                          nit: str = "", ciudad: str = "") -> str:
        """Registrar un nuevo cliente en Odoo. Retorna el ID creado."""
        vals = {"name": nombre, "customer_rank": 1}
        if telefono: vals["phone"] = telefono
        if email:    vals["email"] = email
        if nit:      vals["vat"] = nit
        if ciudad:   vals["city"] = ciudad
        new_id = odoo.create("res.partner", vals)
        return f"Cliente registrado — ID:{new_id} | {nombre}"

    @tool
    def obtener_perfil_cliente(client_id: int) -> str:
        """Obtener perfil completo de un cliente: datos, saldo, deuda."""
        client_id = _cliente_del_chat(client_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not client_id:
            return _SIN_CLIENTE
        recs = odoo.read("res.partner", [client_id],
                         ["name","vat","phone","email","city","street",
                          "credit","debit","customer_rank"])
        if not recs:
            return f"Cliente ID {client_id} no encontrado."
        p = recs[0]
        return (f"Cliente: {p.get('name')}\nNIT: {p.get('vat','N/A')}\n"
                f"Tel: {p.get('phone','N/A')}\n"
                f"Email: {p.get('email','N/A')}\nCiudad: {p.get('city','N/A')}\n"
                f"Deuda pendiente: {_fmt_currency(p.get('debit',0))}\n"
                f"A favor (crédito): {_fmt_currency(p.get('credit',0))}")

    @tool
    def consultar_datos_facturacion() -> str:
        """Verifica si el cliente ya tiene los datos para facturar y despachar: NIT/cédula,
        nombre, correo, teléfono y dirección de envío. Llamar ANTES de pedirle cualquier
        dato (justo cuando confirma domicilio o recogida) — así solo se pregunta lo que falta.
        """
        if not ch_id:
            return "Sin canal activo, no se puede consultar."
        try:
            res = odoo.execute_kw(
                "discuss.channel", "jwb_consultar_datos_facturacion", [[ch_id]]
            )
        except Exception as e:
            logger.warning("consultar_datos_facturacion: %s", e)
            return "No se pudo consultar el estado de los datos del cliente."
        if not res or not res.get("ok"):
            return (res or {}).get("error") or "No se pudo consultar los datos del cliente."

        lineas = [f"¿Completo para facturar?: {'SÍ' if res['completo'] else 'NO'}"]
        if res["tiene_documento"]:
            lineas.append(f"Documento: {res['tipo_documento']} {res['numero_documento']}")
        else:
            lineas.append("Documento (NIT/cédula): NO tiene — hay que pedirlo.")
        lineas.append(f"Nombre: {res.get('nombre') or 'N/A'}")
        if res.get("empresa_en_uso"):
            lineas.append(f"(El pedido va a nombre de {res['empresa_en_uso']}: estos datos son los de esa empresa.)")
        lineas.append(f"Correo: {res['correo']}" if res["tiene_correo"] else "Correo: NO tiene — hay que pedirlo.")
        lineas.append(f"Teléfono: {res['telefono']}" if res["tiene_telefono"] else "Teléfono: NO tiene — hay que pedirlo.")
        _term = res.get("payment_term") or "Pago de Contado"
        if res.get("es_credito"):
            lineas.append(f"Términos de pago: {_term} (CRÉDITO — NO preguntes método de pago, solo confirma el pedido)")
        else:
            lineas.append(f"Términos de pago: {_term} (CONTADO — pregunta método de pago antes de cerrar, ver sección 7b)")
        direcciones = res.get("direcciones") or []
        _conf_id = res.get("direccion_confirmada_id") or 0
        _conf = next((d for d in direcciones if d["id"] == _conf_id), None)
        if _conf:
            # El cliente ya la dictó o la eligió para este pedido (caso canal 6318,
            # 2026-12-16: la dictó y MIA le volvió a preguntar si era esa).
            lineas.append(
                f"Dirección de envío: YA CONFIRMADA por el cliente y fijada en el pedido — "
                f"{_conf['etiqueta']} — {_conf['calle']}, {_conf['ciudad']}. "
                "NO vuelvas a preguntarle si es esa ni si es domicilio o recogida; sigue con lo "
                "que falte. Solo cámbiala si el cliente lo pide."
            )
        elif not direcciones:
            lineas.append("Direcciones de envío: NINGUNA guardada — hay que pedirla.")
        elif len(direcciones) == 1:
            d = direcciones[0]
            lineas.append(
                f"Dirección de envío (1 sola, confirmar con el cliente si es esta): "
                f"ID:{d['id']} | {d['etiqueta']} — {d['calle']}, {d['ciudad']}"
            )
            lineas.append(
                "Cuando el cliente confirme, llama "
                f"seleccionar_direccion_envio(order_id, {d['id']}) para fijarla en el pedido "
                "— si no la fijas, el pedido puede quedar con OTRA dirección de la empresa."
            )
        else:
            lineas.append(f"Direcciones de envío guardadas ({len(direcciones)}, preguntar cuál usar):")
            for d in direcciones:
                lineas.append(f"  - ID:{d['id']} | {d['etiqueta']} — {d['calle']}, {d['ciudad']}")
            lineas.append(
                "Cuando el cliente elija una, llama seleccionar_direccion_envio(order_id, direccion_id) "
                "con el ID elegido para fijarla en el pedido — si no la fijas, el pedido puede quedar "
                "con OTRA dirección de la empresa, distinta de la que confirmó el cliente."
            )
        # Solo si YA hay algo guardado y quien escribe ES la empresa (no un
        # empleado): si el cliente da una dirección NUEVA que no coincide con
        # ninguna de arriba, se le puede preguntar si prefiere actualizar la
        # principal (permanente) o guardar una dirección de envío adicional.
        # Con un empleado NUNCA se pregunta esto (no tiene autoridad sobre la
        # dirección fiscal/DIAN de la empresa) — completar_datos_facturacion
        # ya crea una dirección nueva automáticamente en ese caso, sin pedir
        # confirmación. Caso real: GYM PLUS / GYMPLUS ROBLEDO S.A.S.,
        # canal 846, 2026-08-04.
        if direcciones and res.get("escribe_la_empresa"):
            lineas.append(
                "Quien escribe ES la empresa (no un empleado). Si te da una dirección "
                "NUEVA (que no sea ninguna de las de arriba), puedes preguntarle: "
                "'¿actualizamos tu dirección principal o la guardamos como una dirección "
                "de envío adicional?'. Solo si pide expresamente reemplazar la principal, "
                "pasa actualizar_direccion_principal=true en completar_datos_facturacion "
                "junto con la dirección — si no dice nada o prefiere una nueva, no pases "
                "ese parámetro (se crea una dirección adicional, sin tocar la principal)."
            )
        return "\n".join(lineas)

    def _estado_datos_facturacion():
        """Chequeo server-side de datos de facturación, independiente de si el LLM
        llamó consultar_datos_facturacion() en este turno. Se usa como guard antes
        de cerrar una venta (generar_link_cotizacion / confirmar_cotizacion_y_link_pago)
        porque confiar solo en que el prompt lo pida no es suficiente — se observó un
        caso real donde el agente saltó el chequeo y mandó el link sin NIT ni correo.

        Retorna (completo: bool, faltantes: str). Si la consulta falla, retorna
        completo=True (no bloquear la venta por un problema de infraestructura —
        mismo principio de "no bloquear" del resto del flujo de datos_facturacion)."""
        if not ch_id:
            return True, ""
        try:
            res = odoo.execute_kw(
                "discuss.channel", "jwb_consultar_datos_facturacion", [[ch_id]]
            )
        except Exception as e:
            logger.warning("_estado_datos_facturacion: %s", e)
            return True, ""
        if not isinstance(res, dict) or not res.get("ok"):
            return True, ""
        if res.get("completo"):
            return True, ""
        faltantes = []
        if not res.get("tiene_documento"):
            faltantes.append("NIT/cédula")
        if not res.get("tiene_correo"):
            faltantes.append("correo")
        if not (res.get("direcciones") or []):
            faltantes.append("dirección de envío")
        if not res.get("tiene_telefono"):
            faltantes.append("teléfono")
        if not faltantes:
            # «Incompleto» sin nada concreto que pedir: bloquear aquí deja al cliente sin poder pagar.
            return True, ""
        return False, ", ".join(faltantes)

    @tool
    def completar_datos_facturacion(
        tipo_documento: str = "",
        numero_documento: str = "",
        razon_social: str = "",
        correo: str = "",
        telefono: str = "",
        via_principal: str = "",
        numero_1: str = "",
        complemento_1: str = "",
        direccional_1: str = "",
        numero_2: str = "",
        complemento_2: str = "",
        direccional_2: str = "",
        numero_puerta: str = "",
        interior: str = "",
        interior_numero: str = "",
        interior_2: str = "",
        interior_numero_2: str = "",
        barrio: str = "",
        ciudad: str = "",
        departamento: str = "",
        indicaciones: str = "",
        nombre_sede: str = "",
        actualizar_direccion_principal: bool = False,
    ) -> str:
        """Guarda en Odoo los datos de facturación/envío que el cliente dio: documento,
        correo, teléfono y/o una dirección de envío. Llenar SOLO lo que el cliente
        respondió; no inventar valores. tipo_documento: 'nit' o 'cedula'. Si mandó
        foto del RUT, usar el NIT y la razón social de ese documento.

        Dirección (nomenclatura vial colombiana): via_principal código ('CR','CL',
        'AV','DG','TV'), numero_1 (ej '74'), complemento_1 (letra), numero_2/
        complemento_2 (tras el '#'), numero_puerta (tras el '-'), direccional_1/2
        (Norte/Sur/Oriente/Occidente), interior/interior_numero (ej 'Apartamento'/'301').
        ciudad es OBLIGATORIA para el código postal — si falta, preguntarla antes de llamar.

        La dirección se procesa sola, sin necesidad de otra llamada aparte: 1) si ya
        coincide con una guardada (de él o de la empresa), se reutiliza esa, sin crear
        duplicados; 1b) si coincide con MÁS DE UNA a la vez (ambigua), NO se crea ni se
        fija nada — la respuesta trae las opciones para que le preguntes al cliente cuál
        es, y luego uses seleccionar_direccion_envio con la que elija; 2) si no coincide
        con ninguna, se guarda como principal (primera vez) o como dirección de envío
        ADICIONAL nueva; 3) en el caso 1 o 2 queda fijada automáticamente como la
        dirección de envío del pedido activo — no hace falta llamar
        seleccionar_direccion_envio después de esto.
        actualizar_direccion_principal=true SOLO tiene efecto cuando quien escribe ES la
        empresa (ver aviso "escribe_la_empresa" en consultar_datos_facturacion) y el
        cliente pidió expresamente reemplazar su dirección principal en vez de crear una
        nueva — con un empleado este parámetro se ignora siempre.
        """
        if not ch_id:
            return "Sin canal activo, no se puede guardar."

        vals = {}
        if tipo_documento:
            vals["tipo_documento"] = tipo_documento.strip().lower()
        if numero_documento:
            vals["numero_documento"] = numero_documento.strip()
        if razon_social:
            vals["razon_social"] = razon_social.strip()
        if correo:
            vals["correo"] = correo.strip()
        if telefono:
            vals["telefono"] = telefono.strip()
        if actualizar_direccion_principal:
            vals["actualizar_direccion_principal"] = True
        if nombre_sede:
            vals["nombre_sede"] = nombre_sede.strip()

        _direccion_map = {
            "via_principal_code": via_principal, "numero_1": numero_1,
            "complemento_1": complemento_1, "direccional_1_code": direccional_1,
            "numero_2": numero_2, "complemento_2": complemento_2,
            "direccional_2_code": direccional_2, "numero_puerta": numero_puerta,
            "interior_code": interior, "interior_numero": interior_numero,
            "interior_code_2": interior_2, "interior_numero_2": interior_numero_2,
            "barrio": barrio, "ciudad": ciudad, "departamento": departamento,
            "indicaciones": indicaciones,
        }
        direccion = {k: v.strip() for k, v in _direccion_map.items() if v}
        if direccion:
            vals["direccion"] = direccion

        if not vals:
            return "No se recibió ningún dato para guardar."

        try:
            res = odoo.execute_kw(
                "discuss.channel", "jwb_completar_datos_facturacion", [[ch_id], vals]
            )
        except Exception as e:
            logger.warning("completar_datos_facturacion: %s", e)
            return "No se pudieron guardar los datos, intenta de nuevo."

        if not res or not res.get("ok"):
            return (res or {}).get("error") or "No se pudieron guardar los datos."

        resumen = res.get("resumen", {})
        partes = []
        if resumen.get("documento"):
            d = resumen["documento"]
            partes.append(
                f"Documento guardado: {d['tipo'].upper()} {d['numero']} — {d['nombre']}"
                + (" (ese documento ya existía, se vinculó a ese contacto)" if d.get("vinculado_a_existente") else "")
            )
        if resumen.get("documento_error"):
            partes.append(f"⚠️ {resumen['documento_error']}")
        if resumen.get("direccion"):
            dd = resumen["direccion"]
            if dd.get("ambigua"):
                _sim = "; ".join(
                    f"ID:{s['id']} {s['etiqueta']} ({s['calle']})" for s in dd.get("similares", [])
                )
                partes.append(
                    f"⚠️ Esa dirección coincide con MÁS DE UNA ya guardada ({_sim}) — "
                    "NO se creó ninguna dirección nueva ni se tocó el pedido todavía. "
                    "Pregúntale al cliente cuál de estas es exactamente (o si es una dirección "
                    "distinta a ambas) antes de seguir. Si elige una de las guardadas, usa "
                    "seleccionar_direccion_envio(order_id, ID) con el ID indicado — NUNCA "
                    "vuelvas a llamar completar_datos_facturacion con esta misma dirección "
                    "esperando que se cree, eso sería el mismo duplicado otra vez."
                )
            else:
                cp_txt = dd["codigo_postal"] if dd.get("geocodificado") else "PENDIENTE (un asesor la completará)"
                if dd.get("ya_existia"):
                    partes.append(
                        f"Dirección: coincide con una que ya teníamos guardada — "
                        f"{dd['etiqueta']} — {dd['calle']}, {dd['ciudad']}"
                    )
                else:
                    partes.append(
                        f"Dirección guardada: {dd['etiqueta']} — {dd['calle']}, {dd['ciudad']} — Código postal: {cp_txt}"
                    )
                if dd.get("orden_actualizada"):
                    partes.append(
                        "Ya quedó fijada como la dirección de envío del pedido activo "
                        "— no hace falta llamar seleccionar_direccion_envio. El cliente la acaba "
                        "de dar: cuenta como CONFIRMADA. NO le preguntes si es esa ni si es "
                        "domicilio o recogida; puedes mencionarla en el resumen y sigue con lo "
                        "que falte (p. ej. el método de pago)."
                    )
        if resumen.get("direccion_error"):
            partes.append(f"⚠️ {resumen['direccion_error']}")
        _omitidos = resumen.get("contacto_omitido") or []
        if _omitidos:
            _cuales = " y ".join({"phone": "El teléfono", "email": "El correo"}.get(c, c) for c in _omitidos)
            partes.append(
                f"ℹ️ {_cuales} que dio el cliente ya está en otra ficha, así que no se guardó en la suya. "
                "Es normal y NO es un problema: no se lo menciones, no se lo vuelvas a pedir y no escales "
                "por esto. Sigue con la venta."
            )
        if not partes:
            partes.append("Datos de contacto (correo/teléfono) actualizados.")
        return "\n".join(partes)

    @tool
    def seleccionar_direccion_envio(order_id: int, direccion_id: int) -> str:
        """Fija la dirección de envío del pedido a una de las direcciones EXISTENTES
        devueltas por consultar_datos_facturacion (usa el ID de esa lista, NUNCA
        inventes uno). Llamar SIEMPRE que el cliente confirme o elija cuál de las
        direcciones YA GUARDADAS usar — sin esto el pedido puede quedar con otra
        dirección de la empresa, distinta de la que el cliente confirmó.
        NO hace falta llamarla cuando el cliente da una dirección NUEVA: eso se
        maneja con completar_datos_facturacion, que ya la fija sola en el pedido."""
        if not ch_id:
            return "Sin canal activo, no se puede aplicar la dirección."
        try:
            res = odoo.execute_kw(
                "discuss.channel", "jwb_seleccionar_direccion_envio",
                [[ch_id], order_id, direccion_id],
            )
        except Exception as e:
            logger.warning("seleccionar_direccion_envio: %s", e)
            return "No se pudo fijar la dirección de envío en el pedido."
        if not res or not res.get("ok"):
            return (res or {}).get("error") or "No se pudo fijar la dirección de envío."
        d = res["direccion"]
        return f"✅ Dirección de envío fijada: {d['etiqueta']} — {d['calle']}, {d['ciudad']}"

    # ── PRODUCTOS ─────────────────────────────────────────────────────────

    # IDs de categorías raíz de consumibles
    _CONSUMABLE_CATS = [15, 16, 17, 18]
    # ID del atributo "Impresoras Compatibles" en Odoo
    _ATTR_COMPAT_IMPRESORA = 14
    # ID del atributo "Sku OEM" (referencia cartucho)
    _ATTR_SKU_OEM = 13

    _CONSUMABLE_STOP_DEFAULT = {
        "toner", "tóner", "cartucho", "tinta", "drum", "chip", "impresora",
        "printer", "laser", "láser", "inkjet", "generico", "genérico",
        "original", "compatible", "mfp", "mpf",
    }

    def _get_stop_words() -> set:
        bot_id = (odoo_context or {}).get("bot_id")
        if bot_id:
            try:
                rec = odoo.read("jpc.whatsapp.bot.config", [bot_id], ["printer_stop_words"])
                raw = (rec or [{}])[0].get("printer_stop_words") or ""
                if raw.strip():
                    return {w.strip().lower() for w in raw.splitlines() if len(w.strip()) > 1}
            except Exception:
                pass
        return set(_CONSUMABLE_STOP_DEFAULT)

    def _buscar_por_atributo_impresora(termino: str) -> list:
        """Busca IDs de product.product cuyo atributo 'Impresoras Compatibles' coincide."""
        try:
            attr_vals = odoo.search_read(
                "product.attribute.value",
                [("attribute_id", "=", _ATTR_COMPAT_IMPRESORA),
                 ("name", "ilike", termino)],
                ["id", "name"], 30
            )
            # Límite de palabra: "85x" no debe matchear embebido en un nombre de
            # impresora sin separador como "M2885Xpress" (ilike es substring puro
            # y no distingue eso de una impresora real "85x").
            _boundary = re.compile(
                r'(?<![a-zA-Z0-9])' + re.escape(termino) + r'(?![a-zA-Z0-9])',
                re.IGNORECASE,
            )
            attr_vals = [v for v in attr_vals if _boundary.search(v.get("name") or "")]
            if not attr_vals:
                return []
            av_ids = [v["id"] for v in attr_vals]
            ptavs = odoo.search_read(
                "product.template.attribute.value",
                [("product_attribute_value_id", "in", av_ids)],
                ["product_tmpl_id"], 50
            )
            if not ptavs:
                return []
            # Filtrar templates no publicados
            pub_tmpls = odoo.search_read(
                "product.template",
                [("id", "in", list({p["product_tmpl_id"][0] for p in ptavs if p.get("product_tmpl_id")})),
                 ("active", "=", True), ("is_published", "=", True)],
                ["id"], 20,
            )
            tmpl_ids = [t["id"] for t in pub_tmpls]
            if not tmpl_ids:
                return []
            prods = odoo.search_read(
                "product.product",
                [("product_tmpl_id", "in", tmpl_ids),
                 ("sale_ok", "=", True),
                 ("active", "=", True)],
                ["id", "name", "default_code", "qty_available", "product_tmpl_id"], 12,
                context=_wh_ctx if _warehouse_id else None,
            )
            if _warehouse_id:
                prods = [p for p in prods if (p.get("qty_available") or 0) > 0]
            return prods[:6]
        except Exception as e:
            logger.warning("_buscar_por_atributo_impresora: %s", e)
            return []

    def _buscar_por_sku_oem(referencia: str) -> list:
        """Busca productos por atributo 'Sku OEM' (referencia de cartucho)."""
        try:
            attr_vals = odoo.search_read(
                "product.attribute.value",
                [("attribute_id", "=", _ATTR_SKU_OEM),
                 ("name", "ilike", referencia)],
                ["id"], 10
            )
            if not attr_vals:
                return []
            av_ids = [v["id"] for v in attr_vals]
            ptavs = odoo.search_read(
                "product.template.attribute.value",
                [("product_attribute_value_id", "in", av_ids)],
                ["product_tmpl_id"], 20
            )
            if not ptavs:
                return []
            # Filtrar templates no publicados
            pub_tmpls = odoo.search_read(
                "product.template",
                [("id", "in", list({p["product_tmpl_id"][0] for p in ptavs if p.get("product_tmpl_id")})),
                 ("active", "=", True), ("is_published", "=", True)],
                ["id"], 20,
            )
            tmpl_ids = [t["id"] for t in pub_tmpls]
            if not tmpl_ids:
                return []
            prods = odoo.search_read(
                "product.product",
                [("product_tmpl_id", "in", tmpl_ids),
                 ("sale_ok", "=", True),
                 ("active", "=", True)],
                ["id", "name", "default_code", "qty_available", "product_tmpl_id"], 12,
                context=_wh_ctx if _warehouse_id else None,
            )
            if _warehouse_id:
                prods = [p for p in prods if (p.get("qty_available") or 0) > 0]
            return prods[:6]
        except Exception as e:
            logger.warning("_buscar_por_sku_oem: %s", e)
            return []

    # ── Fuentes de búsqueda configurables (código interno, nombre, atributos) ──────────
    # Hasta ahora solo se buscaba por términos (exacto/similar) y por los atributos
    # «Impresoras compatibles» y «Sku OEM»: el código interno (`default_code`) NUNCA se
    # buscaba, aunque el cliente lo pida tal cual lo ve en sus cotizaciones (caso 121070:
    # 415 variantes publicadas con código y ninguna encontrable por él).
    def _pasos_busqueda():
        """[(paso, fuente|None)] en el orden configurado para este bot.

        Pasos: exacto, similar, impresora, sku (con la lógica propia de siempre), y los nuevos:
        codigo, nombre, atributo. Un paso de la lista que repite uno ya incluido se ignora."""
        legado = [("exacto", None), ("similar", None), ("impresora", None), ("sku", None)]
        if not _fuentes_busqueda:
            return legado
        pasos, vistos = [], set()
        for f in _fuentes_busqueda:
            t = f.get("tipo")
            if t == "atributo":
                try:
                    aid = int(f.get("atributo_id") or 0)
                except (TypeError, ValueError):
                    aid = 0
                if not aid:
                    continue
                if f.get("es_impresora") or aid == _ATTR_COMPAT_IMPRESORA:
                    paso = "impresora"
                elif aid == _ATTR_SKU_OEM:
                    paso = "sku"
                else:
                    paso = "atributo"
            elif t in ("exacto", "similar", "codigo", "nombre"):
                paso = t
            else:
                continue
            if paso != "atributo":
                if paso in vistos:
                    continue
                vistos.add(paso)
            pasos.append((paso, f))
        return pasos or legado

    def _coincide_texto(valor, termino, modo):
        """¿`valor` coincide con `termino` según el modo? Sin distinguir mayúsculas.
        exacta = igual · inicio = empieza una palabra · palabra = palabra completa · contiene."""
        v = (valor or "").lower().strip()
        t = (termino or "").lower().strip()
        if not v or not t:
            return False
        if modo == "exacta":
            return v == t
        if modo == "contiene":
            return t in v
        patron = r"(?<![a-z0-9])" + re.escape(t).replace(r"\ ", r"\s+")
        if modo == "palabra":
            patron += r"(?![a-z0-9])"
        return re.search(patron, v) is not None

    def _modo_efectivo(termino, modo):
        """Los números sueltos de 1 a 3 dígitos nunca usan «contiene» (580 ≠ L6580)."""
        if modo == "contiene" and re.fullmatch(r"\d{1,3}", termino or ""):
            return "inicio"
        return modo or "exacta"

    def _buscar_por_codigo(termino, modo, tmpl_filter=None) -> list:
        """IDs de product.template cuyo código interno (default_code) coincide. Solo publicados."""
        termino = (termino or "").strip()
        if not termino:
            return []
        modo = _modo_efectivo(termino, modo)
        try:
            dom = [("default_code", "ilike", termino), ("active", "=", True),
                   ("sale_ok", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                dom.append(("product_tmpl_id", "in", tmpl_filter))
            recs = odoo.search_read("product.product", dom, ["id", "default_code", "product_tmpl_id"], limit=100)
        except Exception as e:
            logger.warning("_buscar_por_codigo(%r): %s", termino, e)
            return []
        ids = []
        for r in recs:
            if _coincide_texto(r.get("default_code"), termino, modo):
                tid = r["product_tmpl_id"][0] if isinstance(r.get("product_tmpl_id"), (list, tuple)) else r.get("product_tmpl_id")
                if tid and tid not in ids:
                    ids.append(tid)
        return ids[:10]

    def _buscar_por_nombre(termino, modo, tmpl_filter=None) -> list:
        """IDs de product.template cuyo nombre coincide. Solo con el texto completo (nunca por
        palabra suelta: «epson» devolvería medio catálogo). Solo publicados."""
        termino = (termino or "").strip()
        if len(termino) < 3:
            return []
        modo = _modo_efectivo(termino, modo)
        try:
            dom = [("name", "ilike", termino), ("active", "=", True),
                   ("sale_ok", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                dom.append(("id", "in", tmpl_filter))
            recs = odoo.search_read("product.template", dom, ["id", "name", "jpc_pos_name"], limit=200)
        except Exception as e:
            logger.warning("_buscar_por_nombre(%r): %s", termino, e)
            return []
        return [r["id"] for r in recs
                if _coincide_texto(r.get("name"), termino, modo)
                or _coincide_texto(r.get("jpc_pos_name"), termino, modo)][:10]

    def _buscar_por_atributo_valor(attr_id, termino, modo, tmpl_filter=None) -> list:
        """IDs de product.template con un valor del atributo `attr_id` que coincide. Solo publicados."""
        termino = (termino or "").strip()
        if not termino or not attr_id:
            return []
        modo = _modo_efectivo(termino, modo)
        try:
            vals = odoo.search_read(
                "product.attribute.value",
                [("attribute_id", "=", int(attr_id)), ("name", "ilike", termino)],
                ["id", "name"], limit=100)
            vals = [v for v in vals if _coincide_texto(v.get("name"), termino, modo)]
            if not vals:
                return []
            ptavs = odoo.search_read(
                "product.template.attribute.value",
                [("product_attribute_value_id", "in", [v["id"] for v in vals])],
                ["product_tmpl_id"], limit=200)
            cand = list({p["product_tmpl_id"][0] for p in ptavs if p.get("product_tmpl_id")})
            if not cand:
                return []
            dom = [("id", "in", cand), ("active", "=", True),
                   ("sale_ok", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                dom.append(("id", "in", tmpl_filter))
            return [r["id"] for r in odoo.search_read("product.template", dom, ["id"], limit=10)]
        except Exception as e:
            logger.warning("_buscar_por_atributo_valor(%s, %r): %s", attr_id, termino, e)
            return []

    def _marcas_distintas(tmpl_ids) -> set:
        """Marcas OEM distintas entre esas plantillas (para no ofrecer un HP y un Canon a la vez
        cuando el cliente no dijo la marca)."""
        try:
            return {m["jpc_marca_oem_id"][1]
                    for m in odoo.read("product.template", tmpl_ids, ["jpc_marca_oem_id"])
                    if m.get("jpc_marca_oem_id")}
        except Exception as e:
            logger.warning("_marcas_distintas: %s", e)
            return set()

    def _por_codigo_normalizado(texto, tmpl_filter=None, solo_exactos=False):
        """(tmpl_ids, 'exacta'|'similar') del término de búsqueda que es el MISMO código escrito de otra forma
        (ver _variantes_codigo). Igualdad completa, nunca parcial; con marcas OEM distintas no se elige.
        Con marca nombrada (`tmpl_filter`) valen los de esa marca y los que tienen «Megatoner» como marca OEM."""
        for v in _variantes_codigo(texto):
            # Un modelo de impresora («M426fdw») puede usar varios cartuchos: antes de las demás fases no se
            # fija en su término exacto, o se perdería el 26A y quedaría solo el 26X.
            if solo_exactos and re.search(r'\d(?:c?f?d[nw]e?|f[nw]|nw|snw|sdw|n?fw)$', v):
                continue
            numero = max(re.findall(r'\d+', v), key=len)
            try:
                term_ids = [t["id"] for t in odoo.search_read(
                    "jpc.product.search.term", [("name", "ilike", numero)], ["id", "name"], limit=2000)
                    if _norm_codigo(t["name"]) == v]
                if not term_ids:
                    continue
                campos = (("jpc_search_exact_ids", "exacta"), ("jpc_search_similar_ids", "similar"))
                for campo, tipo in campos[:1] if solo_exactos else campos:
                    dom = [(campo, "in", term_ids), ("active", "=", True), ("is_published", "=", True)]
                    if tmpl_filter is not None:
                        dom += ["|", ("id", "in", tmpl_filter), ("jpc_marca_oem_id.name", "=ilike", "megatoner")]
                    ids = [p["id"] for p in odoo.search_read("product.template", dom, ["id"], limit=10)]
                    if ids and len(_marcas_distintas(ids)) <= 1:
                        logger.info("_por_codigo_normalizado: %r resuelto como %r (%s) tmpl=%s", texto, v, tipo, ids)
                        return ids, tipo
            except Exception as e:
                logger.warning("_por_codigo_normalizado: %s", e)
                return [], None
        return [], None

    def _enrich_prods(prods):
        """Agrega jpc_pos_name y URL del sitio web (megatoner.co) a cada product.product."""
        if not prods:
            return prods
        tmpl_ids = []
        for p in prods:
            tmpl_raw = p.get("product_tmpl_id")
            if isinstance(tmpl_raw, (list, tuple)) and tmpl_raw:
                tmpl_ids.append(int(tmpl_raw[0]))
            elif tmpl_raw:
                tmpl_ids.append(int(tmpl_raw))
        if not tmpl_ids:
            for p in prods:
                p.setdefault("product_url", "")
            return prods
        try:
            tmpls = odoo.search_read(
                "product.template",
                [("id", "in", tmpl_ids)],
                ["id", "jpc_pos_name", "name", "website_url"],
                limit=10,
            )
            pos_name_map = {t["id"]: (t.get("jpc_pos_name") or t.get("name") or "") for t in tmpls}
            url_map = {
                t["id"]: (_bot_site_url + t["website_url"])
                if t.get("website_url") else ""
                for t in tmpls
            }
            for p in prods:
                tmpl_raw = p.get("product_tmpl_id")
                tid = int(tmpl_raw[0]) if isinstance(tmpl_raw, (list, tuple)) else (int(tmpl_raw) if tmpl_raw else None)
                if tid:
                    p["name"] = pos_name_map.get(tid, p.get("name", p.get("default_code", "")))
                    p["product_url"] = url_map.get(tid, "")
                else:
                    p["product_url"] = ""
        except Exception as e:
            logger.warning("_enrich_prods: %s", e)
            for p in prods:
                p.setdefault("product_url", "")
        return prods

    def _build_resumen(ref, prods):
        """Resumen de variantes: emoji-primero, ref+color, sku-oem, precio por linea.

        Formato:
          Tenemos el *HP 206A* en 4 colores, todos sin chip:

          ⚫ 206A Negro (W2110A) — $64,800
          🔵 206A Cian (W2111A) — $64,800
          🔴 206A Magenta (W2112A) — $64,800
          🟡 206A Amarillo (W2113A) — $64,800

          ⚠️ Estos son *sin chip* — el chip se reutiliza del toner original.
          ¿Cuáles colores necesitas y en qué cantidad? 😊
        """
        _COLOR_KWS = [kw for kw in _COLOR_ORDEN if 'chip' not in kw]

        def _map_color(color_val):
            n = (color_val or '').lower()
            for kw in _COLOR_KWS:
                if kw in n:
                    return kw.capitalize(), _COLOR_EMOJI.get(kw, '\u2022')
            label = (color_val or '').split(' -')[0].strip().split('/')[0].strip()
            return label, '\u2022'

        # Enriquecer items con atributos
        items = []
        for p in prods:
            color_label, color_emoji = _map_color(p.get('color_attr', ''))
            chip_lower = p.get('chip_attr', '').lower()
            sku_oem = p.get('sku_oem', '')
            referencia = p.get('referencia_attr', '')

            # Determinar chip_label desde el atributo (no desde el nombre del producto)
            if 'chip integrado' in chip_lower or 'con chip' in chip_lower:
                chip_label = 'Con chip'
                chip_emoji = '🔧'
            elif 'sin chip' in chip_lower:
                chip_label = 'Sin chip'
                chip_emoji = '🔩'
            else:
                chip_label = ''
                chip_emoji = color_emoji  # mantener emoji de color si no hay chip

            # Si no hay referencia del atributo, extraerla del nombre (ej: "206A" de jpc_pos_name)
            if not referencia:
                m = re.search(r'\b([A-Z0-9]{3,6}[A-Z]|[0-9]{3,4})\b', p.get('name') or '')
                referencia = m.group(1) if m else ''

            # Si no hay sku_oem del atributo, intentar extraer del nombre
            if not sku_oem:
                m = re.search(r'\b([A-Z]{1,2}\d{3,5}[A-Z])\b', p.get('name') or '')
                sku_oem = m.group(1) if m else ''

            price = None
            if _partner_id:
                price = _get_product_price_for_client(p['id'], _partner_id)

            items.append({
                'product_id': p['id'],
                'referencia': referencia,
                'color_label': color_label,
                'color_emoji': color_emoji,
                'chip_lower': chip_lower,
                'chip_label': chip_label,
                'chip_emoji': chip_emoji,
                'sku_oem': sku_oem,
                'price': price,
                'en_stock': p.get('en_stock', True),
                'categ_name': (p.get('categ_name') or '').lower(),
                'jpc_marca': (p.get('jpc_marca') or '').strip(),
            })

        # Chip uniforme
        todos_sin_chip = bool(items) and all('sin chip' in i['chip_lower'] for i in items)
        todos_con_chip = bool(items) and all(
            ('con chip' in i['chip_lower'] or 'chip integrado' in i['chip_lower'])
            for i in items
        )

        # Detectar si es mixto (Original + Megatoner según jpc_marca)
        _es_meg = lambda i: 'megatoner' in (i.get('jpc_marca') or '').lower()
        _n_meg = sum(1 for i in items if _es_meg(i))
        _es_mixto = bool(items) and 0 < _n_meg < len(items)

        # Es escenario de colores: todos con color reconocido; no aplica si es mixto
        _COLOR_SET = {
            'negro', 'cian', 'magenta', 'amarillo', 'azul', 'rojo',
            'violeta', 'verde', 'gris', 'photo', 'cyan', 'yellow', 'black', 'blanco', 'color',
        }
        es_colores = (not _es_mixto) and bool(items) and all(
            any(ck in (i['color_label'] or '').lower() for ck in _COLOR_SET)
            for i in items
        )
        # Si hay colores repetidos (ej: 2 variantes "Negro"), el color NO es el
        # diferenciador — no es escenario de colores (será chip u opciones).
        _colores_unicos = {(i['color_label'] or '').strip().lower() for i in items}
        if es_colores and len(_colores_unicos) < len(items):
            es_colores = False

        # Familia de referencia (usar referencia del primer item si todos la tienen)
        refs = list({i['referencia'] for i in items if i['referencia']})
        familia = refs[0] if len(refs) == 1 else ref

        # Encabezado
        chip_str = 'sin chip' if todos_sin_chip else ('con chip' if todos_con_chip else '')
        # Detectar si el chip es el único diferenciador (colores iguales, chip distinto o todos con chip)
        _color_labels = [i['color_label'] for i in items]
        _chip_labels = [i['chip_label'] for i in items]
        # Chips distintos entre items (ej: uno con chip y otro sin chip) →
        # el chip es el diferenciador real cuando el color se repite.
        _chips_distintos = len(set(_chip_labels)) > 1 and any(_chip_labels)
        _use_chip_per_line = (
            (bool(chip_str) or _chips_distintos) and
            not es_colores and
            (len(set(_color_labels)) <= 1 or not all(_color_labels))
        )
        if es_colores:
            header = f'Tenemos el *{familia}* en {len(items)} colores'
        elif len(items) == 2 and (chip_str or _chips_distintos):
            header = f'Tenemos el *{familia}* en 2 versiones'
        else:
            header = f'Tenemos *{familia}* en {len(items)} opciones'
        if chip_str and not _use_chip_per_line:
            header += f', todos {chip_str}'
        header += ':'

        def _fmt_line(i, tipo_label='', use_chip=False):
            ref_part = f' ({i["sku_oem"]})' if i['sku_oem'] else ''
            # Cuando chip es el diferenciador, usar chip_label como etiqueta principal
            if use_chip and i.get('chip_label'):
                nombre = i['chip_label']
                if i['referencia'] and i['referencia'] != familia:
                    nombre = f'{nombre} — {i["referencia"]}'
                emoji = i.get('chip_emoji', i['color_emoji'])
            else:
                nombre = f'{i["referencia"]} {i["color_label"]}' if i['referencia'] else i['color_label']
                emoji = i['color_emoji']
            if tipo_label:
                nombre = f'{nombre} {tipo_label}'
            line = f'* {emoji} *{nombre}*{ref_part}'
            if i['price'] and i['price'] > 0:
                line += f' — {_fmt_currency(i["price"])}'
            if not i['en_stock']:
                line += ' ❌ agotado'
            return line

        if _es_mixto:
            meg_items = [i for i in items if _es_meg(i)]
            orig_items = [i for i in items if not _es_meg(i)]
            lines = [header, '']
            if meg_items:
                lines.append('Compatible Megatoner')
                for i in meg_items:
                    lines.append(_fmt_line(i, 'Megatoner'))
            if orig_items:
                if meg_items:
                    lines.append('')
                lines.append('Originales')
                for i in orig_items:
                    lines.append(_fmt_line(i, 'Original'))
            lines.append('')
            lines.append('¿Cuál versión y color necesitas y en qué cantidad? \U0001f60a')
        else:
            lines = [header, '']
            for i in items:
                lines.append(_fmt_line(i, use_chip=_use_chip_per_line))
            lines.append('')
            if todos_sin_chip:
                lines.append(
                    '⚠️ Estos son *sin chip* — el chip se reutiliza del tóner original.'
                )
                lines.append('')
            elif _chips_distintos and any('sin chip' in i['chip_lower'] for i in items):
                lines.append(
                    '⚠️ El *sin chip* requiere reutilizar el chip del tóner original.'
                )
                lines.append('')
            lines.append(
                '¿Cuáles colores necesitas y en qué cantidad? \U0001f60a'
                if es_colores else
                '¿Cuál opción necesitas y en qué cantidad? \U0001f60a'
            )

        texto = '\n'.join(lines)
        logger.info('_build_resumen: formateado ref=%r prods=%d', ref, len(prods))
        # Mapa nombre→product_id para que el LLM no re-busque al agregar al carrito
        _pid_lines = []
        for i in items:
            _tipo = 'Megatoner' if _es_meg(i) else ('Original' if _es_mixto else '')
            _lbl = f'{i["color_label"]} {_tipo}'.strip() if _tipo else i['color_label']
            # Si el chip es el diferenciador, incluirlo en la etiqueta para que
            # el LLM no confunda dos items con el mismo color (ej: 2x "Negro").
            if _use_chip_per_line and i['chip_label']:
                _lbl = f'{i["chip_label"]} {_lbl}'.strip()
            _pid_lines.append(f'  {_lbl} → product_id={i["product_id"]}')
        _pid_map = '\n'.join(_pid_lines)
        return (
            texto +
            f'\n\n[INSTRUCCION: Envía este texto EXACTAMENTE al cliente sin modificar.\n'
            f'NO envíes tarjetas individuales (enviar_tarjeta_producto) ni llames buscar_referencias_mensaje para estos productos — ya fue presentado el resumen.\n'
            f'Para agregar al carrito cuando el cliente elija, usa estos product_id (NO vuelvas a buscar):\n'
            f'{_pid_map}\n'
            f'Si el cliente vuelve a preguntar por catálogo, llama buscar_producto de nuevo.]'
        )


    def _buscar_repuesto_directo(tipo, texto_ref):
        """Busca repuestos por nombre de producto (no por search terms de cartuchos).

        Retorna (tmpl_ids, parciales). tmpl_ids = matches confiables por
        referencia/modelo; parciales = nombres de candidatos que solo
        coinciden por marca u otra palabra (pueden no ser compatibles).
        """
        import re as _re
        aliases = _PART_ALIAS_ALL if tipo == 'repuesto' else _PART_TYPES[tipo]
        # Tokens de referencia: el texto sin las palabras de repuesto
        ref_rep = _PART_ALIAS_RE.sub(' ', texto_ref or '')
        rep_tokens = [t for t in _re.findall(r'[a-zA-Z0-9]+', ref_rep) if len(t) >= 3]
        # Candidatos: nombre contiene un alias del tipo; el tipo generico
        # ademas incluye la categoria de repuestos.
        name_dom = [('name', 'ilike', a) for a in aliases]
        dom = ['|'] * (len(name_dom) - 1) + name_dom
        if tipo == 'repuesto':
            dom = ['|', ('categ_id.complete_name', 'ilike', 'repuesto')] + dom
        try:
            cands = odoo.search_read(
                'product.template', [('active', '=', True), ('is_published', '=', True)] + dom,
                ['id', 'name'], limit=80,
            )
        except Exception as e:
            logger.warning('_buscar_repuesto_directo(%s): %s', tipo, e)
            return [], []

        def _tok_in_name(tok, nm):
            nm = nm or ''
            if _re.fullmatch(r'\d+', tok):
                return bool(_re.search(r'(?<!\d)' + _re.escape(tok) + r'(?!\d)', nm))
            return tok.lower() in nm.lower()

        # Token con digitos = referencia/modelo (fuerte); sin digitos = marca (debil)
        strong = [t for t in rep_tokens if _re.search(r'\d', t)]
        weak = [t for t in rep_tokens if not _re.search(r'\d', t)]
        hits = [c for c in cands if any(_tok_in_name(t, c['name']) for t in strong)]
        if not strong and not weak:
            # Pregunta generica ("¿venden almohadillas?") → mostrar lo que hay
            hits = cands[:5]
        if hits:
            return [c['id'] for c in hits[:5]], []
        parciales = [c['name'] for c in cands
                     if any(_tok_in_name(t, c['name']) for t in weak)][:3]
        return [], parciales

    # ── Catálogo restringido por categoría (bot Blizka, 2026-11-01) ────────────
    # Solo se activa si el bot trae `bot_categ_ids`. Los productos de hogar no
    # tienen términos de búsqueda de impresoras (jpc.product.search.term), así que
    # el motor de Fases 1-3 no los encuentra: se busca por nombre/categoría dentro
    # de las categorías permitidas. Las MEDIDAS son variantes con precio propio, por
    # eso se listan todas en vez de un único "representante".
    _STOP_CATALOGO = {
        "necesito", "quiero", "quisiera", "cotizame", "cotizar", "cotizacion", "precio",
        "precios", "valor", "cuanto", "cuesta", "vale", "hola", "buenas", "buenos", "dias",
        "tardes", "noches", "tienen", "tiene", "hay", "para", "con", "sin", "una", "uno",
        "unos", "unas", "por", "favor", "que", "los", "las", "del", "mas", "mis", "como",
        "unidad", "unidades", "medida", "medidas", "comprar", "compra", "pedido", "favor",
        "gracias", "info", "informacion", "ver", "muestrame", "mandame", "enviame",
    }

    def _norm_txt(s):
        import unicodedata
        s = unicodedata.normalize("NFD", (s or "").lower())
        return "".join(c for c in s if unicodedata.category(c) != "Mn")

    def _catalogo_categorias_buscar(texto):
        """IDs de product.template (dentro de las categorías del bot) que mejor
        coinciden con el texto. Coincidencia por palabras sobre nombre + categoría,
        sin acentos y con plural simple. Devuelve los de mayor puntaje (máx. 8)."""
        import re as _r
        toks = []
        for w in _r.findall(r"[a-z0-9]+", _norm_txt(texto)):
            if len(w) < 3 or w in _STOP_CATALOGO or w.isdigit():
                continue  # los números son medidas/cantidades, no identifican producto
            if w.endswith("es") and len(w) > 5:
                w = w[:-2]
            elif w.endswith("s") and len(w) > 3:
                w = w[:-1]
            toks.append(w)
        if not toks:
            return []
        rows = odoo.search_read(
            "product.template",
            [*_dom_catalogo(), ("active", "=", True),
             ("is_published", "=", True)],
            ["id", "name", "jpc_pos_name", "categ_id"],
            limit=300,
        )
        scored = []
        for r in rows:
            categ = r["categ_id"][1] if isinstance(r.get("categ_id"), (list, tuple)) else ""
            hay = _norm_txt(" ".join([r.get("name") or "", r.get("jpc_pos_name") or "", categ]))
            hits = sum(1 for t in toks if t in hay)
            if hits:
                scored.append((hits, r["id"]))
        if not scored:
            return []
        best = max(h for h, _ in scored)
        return [i for h, i in sorted(scored, key=lambda x: (-x[0], x[1])) if h == best][:8]

    def _catalogo_simple():
        """True = catálogo SIN términos de búsqueda (Blizka: colchones, almohadas...): se busca por
        nombre/categoría y se responde con el formato de catálogo. False = el bot no restringe, o
        sus categorías tienen productos con términos de búsqueda (cartuchos): se usa el motor normal
        (códigos, términos, atributos) y las categorías actúan solo como CANDADO sobre el resultado.

        Caso real Majo Taborda (573235909230, 2026-11-22): el bot Usuario Final se
        restringió a cartuchos, tintas, cintas e impresoras; la búsqueda por nombre descartaba los
        números («667», «3635») y las palabras de <3 letras («HP»), así que «no encontró» el HP 667
        ni el 150A, que sí existen y están en esas categorías. Ante cualquier error al decidirlo se
        usa el comportamiento de siempre (simple), que es el más conservador.
        """
        if not _bot_restringido:
            return False
        import time as _t
        clave = (_bot_website_id, tuple(sorted(_bot_categ_ids)))
        hit = _CATALOGO_SIMPLE_CACHE.get(clave)
        if hit and _t.time() - hit[1] < 600:
            return hit[0]
        try:
            con_terminos = bool(odoo.search_read(
                "product.template",
                [*_dom_catalogo(), ("active", "=", True),
                 ("jpc_search_exact_ids", "!=", False)],
                ["id"], limit=1,
            ))
        except Exception as e:
            logger.warning("_catalogo_simple: no se pudo decidir (%s); se usa el modo simple", e)
            return True
        _CATALOGO_SIMPLE_CACHE[clave] = (not con_terminos, _t.time())
        return not con_terminos

    def _filtrar_por_categorias_bot(prods):
        """Deja solo los productos dentro de las categorías del bot (y sus hijas). Falla CERRADO."""
        if not prods or not _bot_restringido:
            return prods
        try:
            ok = {r["id"] for r in odoo.search_read(
                "product.product",
                [("id", "in", [p["id"] for p in prods]), *_dom_catalogo("product_tmpl_id.")],
                ["id"], limit=len(prods),
            )}
        except Exception as e:
            logger.warning("_filtrar_por_categorias_bot: %s", e)
            return []
        return [p for p in prods if p["id"] in ok]

    def _producto_permitido(product_id):
        """True si el producto está en las categorías del bot (o el bot no restringe).
        Falla CERRADO: ante un error de lectura no se deja pasar."""
        if not _bot_restringido:
            return True
        try:
            return bool(odoo.search_read(
                "product.product",
                [("id", "=", int(product_id)), *_dom_catalogo("product_tmpl_id.")],
                ["id"], limit=1,
            ))
        except Exception as e:
            logger.warning("_producto_permitido(%s): %s", product_id, e)
            return False

    def _enlaces_por_medida(vs):
        """{variant_id: enlace que abre la página con esa medida ya seleccionada}. Odoo trae en website_url TODOS los
        valores de la variante; aquí se deja solo el que la distingue de sus hermanas (…?attribute_values=2234)."""
        if not _bot_site_url:
            return {}
        grupos = {}
        for v in vs:
            url = v.get("website_url") or ""
            if "?attribute_values=" not in url:
                continue
            base, valores = url.split("?attribute_values=", 1)
            grupos.setdefault(base, []).append((v["id"], valores.split(",")))
        out = {}
        for base, hermanas in grupos.items():
            comunes = set.intersection(*(set(vals) for _i, vals in hermanas))
            for vid, vals in hermanas:
                propios = [x for x in vals if x not in comunes]
                if propios:
                    out[vid] = f"{_bot_site_url}{base}?attribute_values={','.join(propios)}"
        return out

    def _variantes_catalogo(tmpl_ids):
        """{tmpl_id: [{id, medida, precio}]} con TODAS las variantes publicadas que
        tienen precio real (>0) con la lista del bot. 'medida' sale del paréntesis
        final del display_name, ej. '(140x190)'."""
        out = {}
        if not tmpl_ids:
            return out
        vs = odoo.search_read(
            "product.product",
            [("product_tmpl_id", "in", tmpl_ids), ("active", "=", True), ("is_published", "=", True)],
            ["id", "display_name", "product_tmpl_id", "qty_available", "website_url"], limit=200,
            **({"context": _wh_ctx} if _warehouse_id else {}),
        )
        enlaces = _enlaces_por_medida(vs)
        for v in vs:
            tid = v["product_tmpl_id"][0] if isinstance(v["product_tmpl_id"], (list, tuple)) else v["product_tmpl_id"]
            dn = v.get("display_name") or ""
            medida = dn[dn.rfind("(") + 1:-1].strip() if dn.endswith(")") and "(" in dn else ""
            precio = _get_product_price_for_client(v["id"], _partner_id) if _partner_id else None
            if precio is None or precio <= 0:
                continue
            out.setdefault(tid, []).append({
                "id": v["id"], "medida": medida, "precio": precio,
                "stock": v.get("qty_available") or 0,
                "url": enlaces.get(v["id"], ""),
            })
        for tid in out:
            out[tid].sort(key=lambda x: x["medida"])
        return out

    _REGLA_URL_MEDIDA = (
        "Si el cliente ya eligió la medida, envía la URL_MEDIDA de esa medida (abre la página con ella ya "
        "seleccionada). Cópiala completa y exacta."
    )

    _REGLA_SOBRE_PEDIDO = (
        "SOBRE PEDIDO = hoy no hay existencias, pero SÍ se vende normal. Es una marca interna: NO le digas al "
        "cliente «sobre pedido». Explica la entrega con la campaña vigente de tus instrucciones (si no hay, un "
        "asesor le confirma el tiempo); nunca prometas fecha distinta a esa ni entrega inmediata."
    )

    def _formato_catalogo(ref, prods, medida_pedida=None):
        """Texto para el agente con producto → variantes (ID, medida, precio)."""
        tmpl_ids = []
        for p in prods:
            t = p.get("product_tmpl_id")
            tmpl_ids.append(int(t[0] if isinstance(t, (list, tuple)) else t))
        variantes = _variantes_catalogo(tmpl_ids)
        lines = [f"Encontré {len(prods)} producto(s) de Blizka para '{ref}'."]
        for p in prods:
            t = p.get("product_tmpl_id")
            tid = int(t[0] if isinstance(t, (list, tuple)) else t)
            vs = variantes.get(tid) or []
            if not vs:
                continue
            cab = f"NOMBRE_EXACTO:{p.get('name', '')}"
            if p.get("product_url"):
                cab += f" | URL_PRODUCTO:{p['product_url']}"
            lines.append("  - " + cab)
            for v in vs:
                med = f"Medida:{v['medida']} | " if v["medida"] else ""
                if v["stock"] > 0 or _sin_stock_ok:
                    existencias = f"Stock:{v['stock']:.0f}" if v["stock"] > 0 else "SOBRE PEDIDO"
                    lines.append(
                        f"      • ID:{v['id']} | {med}PRECIO_x1:{_fmt_currency(v['precio'])}"
                        f"{_txt_lista(v['id'])} | {existencias}"
                        + (f" | URL_MEDIDA:{v['url']}" if v["url"] else "")
                    )
                else:
                    lines.append(f"      • ID:{v['id']} | {med}❌ AGOTADO (no cotizar)")
        lines.append("")
        lines.append("⚠️ REGLAS OBLIGATORIAS PARA TU RESPUESTA AL CLIENTE:")
        lines.append("1. Usa EXACTAMENTE el NOMBRE_EXACTO. No cambies ni abrevies el nombre.")
        lines.append("2. El PRECIO depende de la MEDIDA (cada medida es un ID distinto). Si el "
                     "cliente no dijo la medida, pregúntala (o muestra el rango de precios) ANTES de "
                     "cotizar; nunca asumas una medida.")
        lines.append("3. Al cotizar usa el ID de la variante con la medida que eligió el cliente.")
        lines.append("4. Si das un enlace, usa EXACTAMENTE la URL_PRODUCTO. Nunca armes URLs.")
        lines.append("5. No inventes medidas, materiales ni garantías: solo lo que digan la ficha o las FAQs.")
        if any("SOBRE PEDIDO" in ln for ln in lines):
            lines.append("6. " + _REGLA_SOBRE_PEDIDO)
        if any("PRECIO_LISTA" in ln for ln in lines):
            lines.append("7. " + _REGLA_PRECIO_LISTA)
        if any("URL_MEDIDA" in ln for ln in lines):
            lines.append("8. " + _REGLA_URL_MEDIDA)
        return "\n".join(lines)

    _NUM_PALABRAS = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4,
                     "cinco": 5, "seis": 6}

    def _cantidad_en_texto(seg):
        """Cantidad explícita en un segmento ('2 unidades', 'dos', '3 almohadas'),
        o None. Un número suelto de 2-3 dígitos NO es cantidad: es una medida."""
        import re as _r
        low = _norm_txt(seg)
        m = _r.search(r"(\d{1,2})\s*(?:u\b|uds?\b|und\w*|unidad\w*)", low)
        if m:
            return int(m.group(1))
        m = _r.search(r"\b(un|una|uno|dos|tres|cuatro|cinco|seis)\b", low)
        if m:
            return _NUM_PALABRAS[m.group(1)]
        # Número de 1-2 dígitos seguido de una palabra ("quiero 2 colchón"); el
        # (?!\d) evita tomar "14" de "140" y el (?!\s*x) evita "100 x 190".
        m = _r.search(r"(?<![\d.,])(\d{1,2})(?![\d.,])(?!\s*[x×*])\s+[a-z]", low)
        if m and int(m.group(1)) < 20:
            return int(m.group(1))
        return None

    def _medida_en_texto(seg):
        """Ancho/medida pedida: '140x190' → '140x190'; un número 80-220 suelto → '140'."""
        import re as _r
        low = _norm_txt(seg)
        m = _r.search(r"(\d{2,3})\s*[x×*]\s*(\d{3})", low)
        if m:
            return f"{m.group(1)}x{m.group(2)}"
        for n in _r.findall(r"(?<!\d)(\d{2,3})(?!\d)", low):
            if 80 <= int(n) <= 220:
                return n
        return None

    def _referencias_catalogo(mensaje):
        """Equivalente de buscar_referencias_mensaje para bots con catálogo
        restringido: una línea PRODUCT_ID por variante (medida), con stock."""
        import re as _r
        segs = [s.strip() for s in _r.split(
            r"[,;+\n]|\by\s+(?=\d|un\b|una\b|dos\b|tres\b)", mensaje, flags=_r.I) if s and s.strip()]
        lines = []
        for seg in segs or [mensaje]:
            prods = _buscar_producto_core(seg)[0]
            if not prods:
                lines.append(
                    f"[PRODUCTO_NO_ENCONTRADO: {seg}] No está en el catálogo de este bot. "
                    "Pregúntale al cliente qué tipo de producto busca (colchón, almohada, cama, "
                    "sofá) y la medida. NO escales por esto."
                )
                continue
            qty = _cantidad_en_texto(seg)
            medida = _medida_en_texto(seg)
            tmpl_ids = []
            for p in prods:
                t = p.get("product_tmpl_id")
                tmpl_ids.append(int(t[0] if isinstance(t, (list, tuple)) else t))
            variantes = _variantes_catalogo(tmpl_ids)
            varios = len(prods) > 1
            for p in prods:
                t = p.get("product_tmpl_id")
                tid = int(t[0] if isinstance(t, (list, tuple)) else t)
                vs = variantes.get(tid) or []
                if medida:
                    elegidas = [v for v in vs if v["medida"].split("x")[0] == medida.split("x")[0]
                                and (("x" not in medida) or v["medida"] == medida)]
                    vs = elegidas or vs
                    medida_ok = bool(elegidas)
                else:
                    medida_ok = len(vs) == 1
                for v in vs:
                    nombre = p.get("name", "") + (f" ({v['medida']})" if v["medida"] else "")
                    if v["stock"] <= 0 and not _sin_stock_ok:
                        estado = "❌ AGOTADO (no cotizar)"
                    else:
                        estado = "✅" if (medida_ok and not varios) else "⚠️ confirmar producto/medida"
                    q = qty if qty is not None else 1
                    lines.append(
                        f"PRODUCT_ID:{v['id']} | {nombre} | Qty:{q} | {estado} | "
                        + (f"Stock:{v['stock']:.0f}" if v["stock"] > 0 or not _sin_stock_ok else "SOBRE PEDIDO")
                        + f" | PRECIO_x1:{_fmt_currency(v['precio'])}{_txt_lista(v['id'])}"
                        + (f" | URL_MEDIDA:{v['url']}" if v["url"] else "")
                    )
            if qty is None:
                lines.append(f"(No se detectó cantidad para '{seg}': asume 1 solo si el cliente "
                             "no la dijo en ningún mensaje; si no, pregúntala.)")
        lines.append("Cada medida tiene su propio ID y precio: cotiza SOLO la que el cliente eligió.")
        if any("PRECIO_LISTA" in ln for ln in lines):
            lines.append(_REGLA_PRECIO_LISTA)
        if any("URL_MEDIDA" in ln for ln in lines):
            lines.append(_REGLA_URL_MEDIDA)
        if any("SOBRE PEDIDO" in ln for ln in lines):
            lines.append(_REGLA_SOBRE_PEDIDO)
        return "\n".join(lines)

    def _buscar_producto_core(referencia: str):
        """Búsqueda normal + aprendizaje desde el fabricante cuando no hay nada.

        Si el catálogo no encuentra la referencia y el texto parece un modelo de impresora,
        se consulta SOLO el sitio del fabricante (app/odoo/fabricante_impresoras.py); si el
        sitio confirma qué cartuchos usa y los manejamos, el modelo queda registrado como
        término de similitud de esos productos y la búsqueda se repite. Cualquier duda =
        no se escribe nada y el resultado es el de siempre. No aplica a bots con catálogo
        restringido (Blizka: no vende cartuchos).
        """
        def _con_candado(res):
            """Bot con categorías y catálogo de cartuchos: el motor normal busca y las categorías
            solo dejan pasar lo suyo (nunca se muestra ni se cotiza lo de fuera)."""
            if _bot_restringido and res[0] and not _catalogo_simple():
                prods = _filtrar_por_categorias_bot(res[0])
                if len(prods) != len(res[0]):
                    logger.info("_buscar_producto_core: candado por categoría %d→%d ref=%r",
                                len(res[0]), len(prods), referencia)
                    return (prods, [p["id"] for p in prods if p.get("en_stock")],
                            res[2], res[3] if prods else 'ninguna')
            return res

        res = _con_candado(_buscar_producto_core_base(referencia))
        if res[0] and not _catalogo_simple() and any(_es_otro_producto(referencia, p) for p in res[0]):
            prods = [p for p in res[0] if not _es_otro_producto(referencia, p)]
            res = (prods, [p["id"] for p in prods if p.get("en_stock")], res[2], res[3] if prods else 'similar')
        if not res[0] and res[3].startswith('ambigua_marca') and _es_otro_producto(referencia, {}):
            # «papel carta 500 hojas 75 g» preguntaba por la marca de la impresora («500»).
            res = ([], [], res[2], 'similar')
        if res[0] or res[3] != 'ninguna' or _catalogo_simple():
            return res
        from app.odoo import fabricante_impresoras as _fab
        if _fab.aprender_impresora(odoo, referencia, ch_id, _bot_id).get('aprendido'):
            return _con_candado(_buscar_producto_core_base(referencia))
        return res

    def _buscar_producto_core_base(referencia: str):
        """Busca productos y retorna (prods, ids, ref_display, busqueda_tipo).

        busqueda_tipo: 'exacta' | 'similar' | 'atributo' | 'ninguna'
                       | 'repuesto_no_encontrado:<tipo>[:parciales]'.
        Cuando busqueda_tipo != 'exacta', se envia aviso previo al cliente.
        """
        import re as _re

        ref = referencia.strip()
        # NOTA: 'tambor' y 'drum' NO van aqui \u2014 son tipos de repuesto, no ruido.
        # Colores (salvo 'negro', que ya estaba) agregados 2026-10-01: Fase 3
        # (_buscar_por_sku_oem/_buscar_por_atributo_impresora) hace ilike con la
        # CADENA COMPLETA contra el valor del atributo (ej. 'CC533A/CE413A/CF383A'),
        # asi que un color sin limpiar ('magenta CE413A') nunca hace match aunque
        # el codigo solo si lo haga. Caso real IST INGENIERIA (573165803563,
        # 2026-09-30): pidio toner magenta para la M475dw, MIA ofrecio amarillo y
        # cian (sus terminos exactos 'CE412A'/'CE411A' si estaban bien vinculados
        # en Fase 1 y nunca llegaban a Fase 3), pero el termino exacto 'CE413A'
        # 'megatoner' (2026-11-16): es el nombre de la casa, no la marca de la impresora. Está dada de
        # alta como marca OEM (solo 3 productos) y `_get_marca_filter` la tomaba por tal: «664 megatoner»
        # restringía el catálogo a esos 3 y respondía «No encontré» (54 filas en «Términos no
        # encontrados», todas del bot Usuario Final). Se quita como ruido, igual que 'original'. Si se
        # agrega otra palabra a esta lista hay que agregarla también a `_RE_MODIFICADORES` del módulo
        # de Odoo (`jwb_busqueda_fuente.py`), que es lo que usa el reconciliador.
        # (magenta) estaba SIN vincular a ningun producto (dato roto, corregido
        # aparte) y caia a Fase 3, donde 'magenta CE413A' ya no encontraba nada.
        # Limpiar el color de entrada deja Fase 3 funcionando como red de
        # seguridad real pase lo que pase con el catalogo de terminos exactos,
        # igual que ya protegia a 'negro'.
        _MODIFIERS = _re.compile(
            r'\b(toner|t[o\u00f3]ner|cartucho|tinta|ink|cartridge|'
            r'sin|con|chip|negro|negra|black|cian|cyan|azul|magenta|'
            r'amarillo|amarilla|yellow|rojo|red|verde|green|gris|gray|grey|'
            r'tricolor|color|original|compatible|megatoner|nuevo|nueva|'
            r'para|de|del|la|el|los|las|y|o|a|en|un|una)\b',
            _re.IGNORECASE,
        )
        ref_clean = _MODIFIERS.sub(' ', ref).strip()
        ref_clean = _re.sub(r' {2,}', ' ', ref_clean)
        if ref_clean:
            ref = ref_clean
        tokens = sorted(_re.findall(r'[a-zA-Z0-9]+', ref), key=len, reverse=True)

        def _tmpl_to_prods(tmpl_ids):
            if not tmpl_ids:
                return []
            tmpls = odoo.search_read(
                "product.template",
                [("id", "in", tmpl_ids)],
                ["id", "jpc_pos_name", "name", "website_url", "categ_id", "jpc_marca"],
                limit=20,
            )
            # Catálogo simple (Blizka): el nombre corto de caja es un código interno (BLZ-ALM-F3P)
            # que al cliente no le dice nada; se usa el nombre del producto.
            _nombre_llano = _bot_restringido and _catalogo_simple()
            pos_name_map = {t["id"]: (t["name"] if _nombre_llano else (t["jpc_pos_name"] or t["name"])) for t in tmpls}
            url_map = {
                t["id"]: (_bot_site_url + t["website_url"])
                if t.get("website_url") else ""
                for t in tmpls
            }
            # categ_id viene como [id, "Categoria / Subcategoria"]
            categ_map = {
                t["id"]: (t["categ_id"][1] if isinstance(t["categ_id"], (list, tuple)) and len(t["categ_id"]) > 1 else "")
                for t in tmpls
            }
            marca_map = {t["id"]: (t.get("jpc_marca") or "").strip() for t in tmpls}
            # Obtener TODAS las variantes (incluyendo agotados) para mostrar resumen de colores.
            # qty_available en domain no respeta warehouse context en Odoo 19 — filtrar en Python.
            all_variants = odoo.search_read(
                "product.product",
                [("product_tmpl_id", "in", tmpl_ids), ("active", "=", True), ("is_published", "=", True)],
                ["id", "default_code", "qty_available", "product_tmpl_id", "display_name"],
                limit=30,
                context=_wh_ctx if _warehouse_id else None,
            )

            # Agrupar por template — una entrada por template con representante e info de variantes
            _by_tmpl = {}
            for p in all_variants:
                tid = p["product_tmpl_id"][0] if isinstance(p["product_tmpl_id"], list) else p["product_tmpl_id"]
                _by_tmpl.setdefault(tid, []).append(p)

            def _var_label(p, tmpl_name):
                dn = p.get("display_name", "") or ""
                # "Template Name (Atributo)" → extraer el atributo entre paréntesis
                if "(" in dn and dn.endswith(")"):
                    return dn[dn.rfind("(")+1:-1].strip()
                code = p.get("default_code", "")
                return code if code else tmpl_name

            # ── Atributos Color, Chip y Sku OEM por template ────────────────
            _tmpl_attr_map = {}
            try:
                _ptav = odoo.search_read(
                    "product.template.attribute.value",
                    [("product_tmpl_id", "in", tmpl_ids), ("ptav_active", "=", True)],
                    ["product_tmpl_id", "attribute_id", "product_attribute_value_id"],
                    limit=500,
                )
                for _r in _ptav:
                    _tid = _r["product_tmpl_id"][0] if isinstance(_r["product_tmpl_id"], list) else _r["product_tmpl_id"]
                    _aname = (_r["attribute_id"][1] if isinstance(_r["attribute_id"], list) else "").strip().lower()
                    _vname = (_r["product_attribute_value_id"][1] if isinstance(_r["product_attribute_value_id"], list) else "").strip()
                    _tmpl_attr_map.setdefault(_tid, {})[_aname] = _vname
            except Exception as _ae:
                logger.warning("_tmpl_to_prods: attrs error: %s", _ae)

            result = []
            for tmpl_id in tmpl_ids:
                variants = _by_tmpl.get(tmpl_id, [])
                if not variants:
                    continue
                tmpl_name = pos_name_map.get(tmpl_id, "")
                tmpl_url = url_map.get(tmpl_id, "")
                in_stock = [p for p in variants if (p.get("qty_available") or 0) > 0]
                agotados = [p for p in variants if (p.get("qty_available") or 0) <= 0]
                rep = dict(in_stock[0] if in_stock else agotados[0])
                rep["name"] = tmpl_name
                rep["product_url"] = tmpl_url
                rep["en_stock"] = bool(in_stock)
                rep["categ_name"] = categ_map.get(tmpl_id, "")
                rep["jpc_marca"] = marca_map.get(tmpl_id, "")
                # Atributos clave para resumen de colores
                _tattrs = _tmpl_attr_map.get(tmpl_id, {})
                rep["color_attr"] = _tattrs.get("color", "")
                rep["chip_attr"] = _tattrs.get("chip", "")
                _raw_sku = _tattrs.get("sku oem", "")
                rep["sku_oem"] = _raw_sku.split(":", 1)[-1].strip() if ":" in _raw_sku else _raw_sku
                _raw_ref = _tattrs.get("referencia", "")
                rep["referencia_attr"] = _raw_ref.split(":", 1)[-1].strip() if ":" in _raw_ref else _raw_ref
                # Resumen de variantes solo cuando hay más de 1 variante
                if len(variants) > 1:
                    rep["variantes_resumen"] = [
                        {"nombre": _var_label(v, tmpl_name), "en_stock": (v.get("qty_available") or 0) > 0}
                        for v in (in_stock + agotados)
                    ]
                else:
                    rep["variantes_resumen"] = []
                result.append(rep)
            return result[:20]

        # Bot con catálogo restringido por categoría (Blizka): búsqueda propia por
        # nombre/categoría y SALIDA TEMPRANA — las fases de abajo son de impresoras.
        if _bot_restringido and _catalogo_simple():
            _t_ids = _catalogo_categorias_buscar(referencia)
            # El stock SÍ se respeta (por variante/medida, en el almacén del bot):
            # _tmpl_to_prods ya marca en_stock según qty_available con _wh_ctx.
            _prods_c = _tmpl_to_prods(_t_ids) if _t_ids else []
            if _prods_c and _price_fallback == 'hide':
                _prods_c = [p for p in _prods_c if _tiene_precio_canal(p["id"])]
            if _prods_c and _partner_id:
                _prods_c = [p for p in _prods_c if _precio_es_vendible(p["id"])]
                if not _prods_c:
                    return [], [], ref, 'sin_precio_canal'
            if not _prods_c:
                return [], [], ref, 'ninguna'
            return _prods_c, [p["id"] for p in _prods_c], ref, 'exacta'

        # Familias de impresora → línea de consumible. Una DeskJet nunca usa
        # tóner y una LaserJet nunca usa botella de tinta, así que la palabra de
        # familia en la consulta es un dato duro para descartar, no una pista.
        _FAMILIAS = (
            ('tinta', ('deskjet', 'desk jet', 'officejet', 'office jet', 'inkjet',
                       'ink jet', 'ink tank', 'inktank', 'smart tank', 'smarttank',
                       'ecotank', 'eco tank', 'envy', 'stylus', 'pixma', 'maxify')),
            ('laser', ('laserjet', 'laser jet', 'colorlaserjet', 'color laser',
                       'laserbase', 'imageclass')),
        )

        def _familia_impresora(texto):
            """'tinta' | 'laser' | None según la familia nombrada en la consulta."""
            t = (texto or '').lower()
            for familia, palabras in _FAMILIAS:
                if any(w in t for w in palabras):
                    return familia
            return None

        def _familia_compatible(prod, familia):
            """¿El producto pertenece a la línea de consumible de esa familia?

            Se decide por la CATEGORÍA, no por el nombre: el Tóner HP 12A no dice
            'laserjet' en su nombre, pero su categoría es 'Cartucho Laser'. Sin
            categoría no se descarta nada — ante la duda, mostrar.
            """
            categ = (prod.get('categ_name') or '').lower()
            if not categ:
                return True
            es_tinta = 'tinta' in categ
            es_laser = 'laser' in categ or 'láser' in categ or 'toner' in categ or 'tóner' in categ
            if not es_tinta and not es_laser:
                return True
            return es_tinta if familia == 'tinta' else es_laser

        def _exact(term, tmpl_filter=None):
            # Dos pasos: primero encontrar IDs de terminos exactos, luego templates.
            term_recs = odoo.search_read(
                "jpc.product.search.term",
                [("name", "=ilike", term)],
                ["id"], limit=20,
            )
            if not term_recs:
                return []
            term_ids = [t["id"] for t in term_recs]
            domain = [("jpc_search_exact_ids", "in", term_ids), ("active", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                domain.append(("id", "in", tmpl_filter))
            recs = odoo.search_read("product.template", domain, ["id"], limit=10)
            return [r["id"] for r in recs]

        def _similar(term, tmpl_filter=None):
            domain = [("jpc_search_similar_ids.name", "ilike", term), ("active", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                domain.append(("id", "in", tmpl_filter))
            recs = odoo.search_read("product.template", domain, ["id"], limit=10)
            return [r["id"] for r in recs]

        def _similar_numero_completo(token, tmpl_filter=None):
            """Similar con limite de numero completo: '141' no devuelve '1410' ni '5141'."""
            nums = _re.findall(r'\d+', token)
            if not nums:
                return _similar(token, tmpl_filter)
            num_str = nums[0]
            boundary = _re.compile(r'(?<!\d)' + _re.escape(num_str) + r'(?!\d)', _re.IGNORECASE)
            term_recs = odoo.search_read(
                "jpc.product.search.term",
                [("name", "ilike", num_str), ("search_type", "=", "similar")],
                ["id", "name"], limit=100,
            )
            matching_ids = [r["id"] for r in term_recs if boundary.search(r["name"])]
            if not matching_ids:
                return []
            domain = [("jpc_search_similar_ids", "in", matching_ids), ("active", "=", True), ("is_published", "=", True)]
            if tmpl_filter is not None:
                domain.append(("id", "in", tmpl_filter))
            recs = odoo.search_read("product.template", domain, ["id"], limit=10)
            return [r["id"] for r in recs]

        # ── Detección de marca OEM ────────────────────────────────────────────
        _marca_detectada = {}   # {'nombre': 'Canon'} cuando _get_marca_filter reconoce una marca

        def _get_marca_filter(ref_text):
            """Detecta marca OEM en el texto. Retorna (tmpl_filter, ref_sin_marca).
            tmpl_filter es None si no hay marca o no hay productos con esa marca.

            Reconoce la marca como palabra separada ("HP 106A") y también
            pegada al inicio de un token seguido de dígitos ("HP4103"). En
            este segundo caso SOLO dispara si el prefijo coincide con una
            marca/alias real de jpc.product.brand.oem — nunca con una letra
            genérica. Esto evita falsos positivos: "M400"/"P1102" son
            nomenclatura propia del fabricante (MFP/Printer), no marcas, y
            deben quedar intactos.
            """
            try:
                marcas = odoo.search_read(
                    "jpc.product.brand.oem",
                    [("active", "=", True)],
                    ["id", "name", "aliases"],
                    limit=100,
                )
            except Exception:
                return None, ref_text
            if not marcas:
                return None, ref_text
            lookup = {}
            for m in marcas:
                lookup[m["name"].strip().lower()] = m["id"]
                for alias in (m.get("aliases") or "").split(","):
                    a = alias.strip().lower()
                    if a:
                        lookup[a] = m["id"]
            ref_tokens = _re.findall(r'[a-zA-Z0-9]+', ref_text.lower())

            brand_id = None
            brand_token = None      # texto exacto a reemplazar en ref_text
            brand_replacement = ''  # por qué reemplazarlo (vacío o el resto pegado)

            # 1) Marca como palabra separada (comportamiento original).
            for tok in ref_tokens:
                if tok in lookup:
                    brand_id = lookup[tok]
                    brand_token = tok
                    break

            # 2) Marca pegada al inicio de un token, seguida de dígito
            #    (ej. "HP4103" -> marca "hp" + resto "4103"). Se prueban las
            #    claves de marca más largas primero (ej. "hpe" antes que
            #    "hp") para no cortar de más.
            if not brand_id:
                marca_keys_sorted = sorted(lookup.keys(), key=len, reverse=True)
                for tok in ref_tokens:
                    for key in marca_keys_sorted:
                        if len(tok) > len(key) and tok.startswith(key) and tok[len(key)].isdigit():
                            brand_id = lookup[key]
                            brand_token = tok
                            brand_replacement = tok[len(key):]
                            break
                    if brand_id:
                        break

            if not brand_id:
                return None, ref_text
            try:
                # SIN límite bajo: con limit=500 y 519 templates HP, los últimos
                # en orden alfabético (ej: "Tóner HP U4...") quedaban fuera del
                # filtro y eran invisibles en toda búsqueda que mencionara "hp"
                tmpls = odoo.search_read(
                    "product.template",
                    [("jpc_marca_oem_id", "=", brand_id), ("active", "=", True), ("is_published", "=", True)],
                    ["id"], limit=5000,
                )
            except Exception:
                return None, ref_text
            if not tmpls:
                return None, ref_text
            tmpl_ids_marca = [t["id"] for t in tmpls]
            ref_sin = _re.sub(
                r'(?<![a-zA-Z0-9])' + _re.escape(brand_token) + r'(?![a-zA-Z0-9])',
                brand_replacement, ref_text, flags=_re.IGNORECASE,
            ).strip()
            ref_sin = _re.sub(r' {2,}', ' ', ref_sin).strip()
            logger.debug("_buscar_producto_core: marca OEM detectada id=%s token=%r, ref_sin=%r", brand_id, brand_token, ref_sin)
            _marca_detectada['nombre'] = next((m["name"] for m in marcas if m["id"] == brand_id), '')
            return tmpl_ids_marca, ref_sin or ref_text

        _tmpl_filter, ref_busq = _get_marca_filter(ref)
        tokens_busq = sorted(_re.findall(r'[a-zA-Z0-9]+', ref_busq), key=len, reverse=True) if ref_busq != ref else tokens

        # ── Ruta dedicada para repuestos: NUNCA responder con cartuchos ─────
        _repuesto_tipo = _detectar_repuesto(referencia)
        if _repuesto_tipo:
            rep_tmpl_ids, rep_parciales = _buscar_repuesto_directo(_repuesto_tipo, ref)
            if rep_tmpl_ids:
                prods = _tmpl_to_prods(rep_tmpl_ids)
                if prods:
                    ids = [p["id"] for p in prods if p.get("en_stock")]
                    logger.info(
                        "_buscar_producto_core: repuesto '%s' tipo=%s -> tmpl=%s",
                        ref, _repuesto_tipo, rep_tmpl_ids,
                    )
                    return prods, ids, ref, 'exacta'
            bt = 'repuesto_no_encontrado:%s' % _repuesto_tipo
            if rep_parciales:
                bt += ':' + ' | '.join(rep_parciales)
            logger.info(
                "_buscar_producto_core: repuesto '%s' tipo=%s sin match (parciales=%s)",
                ref, _repuesto_tipo, rep_parciales,
            )
            return [], [], ref, bt

        prods = []
        busqueda_tipo = 'ninguna'

        # Fase 2: busqueda similar (silenciosa — el aviso se lanza solo si llega a Fase 3)
        # Refs "cortas" (<2 digitos, ej. U4, M6) NUNCA entran aqui: el ilike
        # parcial de "similar" es demasiado propenso a falsos positivos con
        # un solo digito. Puro-digito sigue exigiendo 3+ (ambiguo con cantidad).
        def _valido_para_similar(t):
            if _re.fullmatch(r'\d+', t):
                return len(t) >= 3
            return len(_re.findall(r'\d', t)) >= 2

        # Orden de búsqueda configurable por bot («Dónde busca productos el bot»). Sin lista
        # configurada el orden es el de siempre: exacto → similar → impresoras → Sku OEM.
        # Cada rama conserva su lógica original; solo cambia el orden en que se prueban.
        for _paso, _fuente in _pasos_busqueda():
            if prods:
                break
            if _paso == 'exacto':
                # Fase 1: busqueda exacta en jpc_search_exact_ids
                tmpl_ids = _exact(ref_busq, _tmpl_filter)
                if not tmpl_ids:
                    for tok in tokens_busq:
                        if len(tok) < 3:
                            continue
                        tmpl_ids = _exact(tok, _tmpl_filter)
                        if tmpl_ids:
                            break
                if not tmpl_ids:
                    # El mismo código escrito de otra forma, ANTES de adivinar por el número: «105XSC»
                    # daba tintas Epson 774 y «151XSC» un tóner Ricoh.
                    tmpl_ids = _por_codigo_normalizado(ref, _tmpl_filter, solo_exactos=True)[0]
                if tmpl_ids:
                    busqueda_tipo = 'exacta'
                    prods = _tmpl_to_prods(tmpl_ids)

            elif _paso == 'similar':
                if not prods and _valido_para_similar(ref_busq):
                    busqueda_tipo = 'similar'
                    valid_tokens = [t for t in tokens_busq if _valido_para_similar(t)]

                    # Número puro: respetar el límite de número completo, igual que en la
                    # búsqueda por token. `_similar` a secas hace ilike '%122%', que matchea
                    # el término '4122' (LaserJet 4122, del tóner HP 12A) y devuelve un
                    # producto sin relación. Caso real 2026-08-23 (Hernan, 573103720445):
                    # buscar 'HP 122' devolvía el Tóner HP 12A. La regla ya existía en
                    # `_similar_numero_completo` pero solo se aplicaba al fallback por
                    # token, no a esta primera llamada con la referencia completa.
                    if _re.fullmatch(r'\d+', ref_busq):
                        tmpl_ids = _similar_numero_completo(ref_busq, _tmpl_filter)
                    else:
                        tmpl_ids = _similar(ref_busq, _tmpl_filter)
                    if not tmpl_ids:
                        if len(valid_tokens) >= 2:
                            # Interseccion de tokens: evita que un token generico devuelva demasiados
                            token_results = []
                            for tok in valid_tokens:
                                # Numero puro: respetar limite (141 != 1410)
                                if _re.fullmatch(r'\d+', tok):
                                    tok_ids = set(_similar_numero_completo(tok, _tmpl_filter))
                                else:
                                    tok_ids = set(_similar(tok, _tmpl_filter))
                                if not tok_ids:
                                    base = _re.sub(r'[a-zA-Z]+$', '', tok)
                                    if base and base != tok and len(base) >= 3:
                                        if _re.fullmatch(r'\d+', base):
                                            tok_ids = set(_similar_numero_completo(base, _tmpl_filter))
                                        else:
                                            tok_ids = set(_similar(base, _tmpl_filter))
                                if tok_ids:
                                    token_results.append(tok_ids)
                            if token_results:
                                token_results.sort(key=lambda s: len(s))
                                intersection = token_results[0]
                                for other in token_results[1:]:
                                    narrowed = intersection & other
                                    if narrowed:
                                        intersection = narrowed
                                tmpl_ids = list(intersection)
                            else:
                                tmpl_ids = []
                        else:
                            # Un solo token
                            for tok in valid_tokens:
                                if _re.fullmatch(r'\d+', tok):
                                    tmpl_ids = _similar_numero_completo(tok, _tmpl_filter)
                                else:
                                    tmpl_ids = _similar(tok, _tmpl_filter)
                                if tmpl_ids:
                                    break
                                base = _re.sub(r'[a-zA-Z]+$', '', tok)
                                if base and base != tok and len(base) >= 3:
                                    if _re.fullmatch(r'\d+', base):
                                        tmpl_ids = _similar_numero_completo(base, _tmpl_filter)
                                    else:
                                        tmpl_ids = _similar(base, _tmpl_filter)
                                    if tmpl_ids:
                                        break
                    if tmpl_ids:
                        # Ambigüedad de marca: el cliente no dio marca (_tmpl_filter is None,
                        # _get_marca_filter no detectó HP/Samsung/etc en el mensaje) y el match
                        # por número suelto cae en templates de MARCAS OEM distintas (ej: HP
                        # LaserJet 2015 vs Samsung ML-2015, mismo "2015" por coincidencia).
                        # Si el cliente ya dio la marca, _tmpl_filter ya viene acotado y esto
                        # nunca dispara.
                        if _tmpl_filter is None and len(tmpl_ids) > 1:
                            try:
                                _marca_check = odoo.read(
                                    "product.template", tmpl_ids, ["jpc_marca_oem_id"],
                                )
                                _marcas_presentes = {
                                    m["jpc_marca_oem_id"][1] for m in _marca_check
                                    if m.get("jpc_marca_oem_id")
                                }
                            except Exception as _e:
                                logger.warning("_buscar_producto_core: error chequeando marca ambigua: %s", _e)
                                _marcas_presentes = set()
                            if len(_marcas_presentes) > 1:
                                _marcas_txt = ", ".join(sorted(_marcas_presentes))
                                logger.info(
                                    "_buscar_producto_core: '%s' ambiguo entre marcas %s (tmpl=%s)",
                                    ref, _marcas_txt, tmpl_ids,
                                )
                                return [], [], ref, f'ambigua_marca:{_marcas_txt}'
                        prods = _tmpl_to_prods(tmpl_ids)

            elif _paso == 'impresora':
                prods = _enrich_prods(_buscar_por_atributo_impresora(ref))
                if prods:
                    busqueda_tipo = 'atributo'
            elif _paso == 'sku':
                prods = _enrich_prods(_buscar_por_sku_oem(ref))
                if prods:
                    busqueda_tipo = 'atributo'
            elif _paso == 'codigo':
                # Código interno (default_code). Un código identifica UN producto: coincidencia
                # exacta por defecto, y también por token (un código lleva dígitos).
                _modo_f = (_fuente or {}).get('coincidencia') or 'exacta'
                tmpl_ids = _buscar_por_codigo(ref_busq, _modo_f, _tmpl_filter)
                if not tmpl_ids:
                    for tok in tokens_busq:
                        if len(tok) < 4 or not any(c.isdigit() for c in tok):
                            continue
                        tmpl_ids = _buscar_por_codigo(tok, _modo_f, _tmpl_filter)
                        if tmpl_ids:
                            break
                if tmpl_ids:
                    busqueda_tipo = 'exacta'
                    prods = _tmpl_to_prods(tmpl_ids)
            elif _paso in ('nombre', 'atributo'):
                _modo_f = (_fuente or {}).get('coincidencia') or ('inicio' if _paso == 'nombre' else 'contiene')
                if _paso == 'nombre':
                    tmpl_ids = _buscar_por_nombre(ref_busq, _modo_f, _tmpl_filter)
                else:
                    tmpl_ids = _buscar_por_atributo_valor((_fuente or {}).get('atributo_id'), ref_busq, _modo_f, _tmpl_filter)
                if tmpl_ids and _tmpl_filter is None and len(tmpl_ids) > 1:
                    # Sin marca en el mensaje, un match parcial puede caer en marcas distintas
                    # (HP vs Canon): se pregunta cuál, igual que en la fase similar.
                    _marcas_pres = _marcas_distintas(tmpl_ids)
                    if len(_marcas_pres) > 1:
                        return [], [], ref, 'ambigua_marca:' + ', '.join(sorted(_marcas_pres))
                if tmpl_ids:
                    busqueda_tipo = 'similar' if _paso == 'nombre' else 'atributo'
                    prods = _tmpl_to_prods(tmpl_ids)

        # «canon crg137»: con la marca nombrada y sin resultado, se reintenta el código propio de esa marca sin
        # el filtro de marca (ver _CODIGO_PROPIO_DE_MARCA).
        if not prods and _tmpl_filter is not None:
            for _cand in _codigos_propios_de_marca(_marca_detectada.get('nombre'), ref_busq):
                _ids_cand = _exact(_cand, None)
                if _ids_cand:
                    prods = _tmpl_to_prods(_ids_cand)
                    if prods:
                        busqueda_tipo = 'exacta'
                        logger.info("_buscar_producto_core: código propio de %s %r resuelto sin filtro de marca ref=%r",
                                    _marca_detectada.get('nombre'), _cand, ref)
                        break

        # Último recurso: el mismo código escrito de otra forma («M-MLTD111S», «M432FDN», «CF283AMXTS»).
        if not prods:
            _ids_norm, _tipo_norm = _por_codigo_normalizado(ref, _tmpl_filter)
            if _ids_norm:
                prods = _tmpl_to_prods(_ids_norm)
                if prods:
                    busqueda_tipo = _tipo_norm

        # Registrar el término como «no encontrado» SOLO si ninguna fuente lo resolvió. Antes se
        # registraba al entrar a la fase 3, sin saber aún si un atributo lo resolvía, y la lista de
        # «Términos no encontrados» se llenaba de productos que sí existen.
        if not prods and ch_id and _bot_id:
            try:
                odoo.execute_kw(
                    'jpc.whatsapp.bot.config', 'enviar_aviso_busqueda_similar',
                    [[_bot_id], ch_id, ref],
                )
            except Exception as _e:
                logger.warning("_buscar_producto_core: aviso atributo error: %s", _e)

        # Asegurar flag en_stock para resultados de fallback (atributo/sku que no pasan por _tmpl_to_prods)
        for p in prods:
            if "en_stock" not in p:
                p["en_stock"] = (p.get("qty_available") or 0) > 0

        # Familia de impresora: un mismo número de modelo existe en la línea de
        # tinta y en la de láser, y son consumibles incompatibles. La palabra que
        # las distingue ('deskjet', 'laserjet') se descartaba: no tiene 2 dígitos,
        # así que `_valido_para_similar` la rechaza y la búsqueda se queda solo
        # con el número. Caso real 2026-08-23 (Hernan, 573103720445): "hp deskjet
        # 3050" devolvió el Tóner HP 12A, porque el término '3050' está ligado a
        # ese tóner por la LaserJet 3050 — correcto para láser, incompatible con
        # una DeskJet, que es de tinta y usa HP 122 en Colombia.
        _fam = _familia_impresora(referencia)
        if _fam and prods:
            _coinciden = [p for p in prods if _familia_compatible(p, _fam)]
            if _coinciden and len(_coinciden) != len(prods):
                logger.info(
                    "_buscar_producto_core: familia %r descarta %d/%d resultado(s) "
                    "de otra línea ref=%r", _fam, len(prods) - len(_coinciden),
                    len(prods), ref,
                )
                prods = _coinciden
            elif not _coinciden:
                # Todo lo encontrado es de la otra línea: devolver eso sería peor
                # que no encontrar nada — el cliente compraría un consumible que
                # no le sirve. Se trata como "no existe" y escala a un asesor.
                logger.warning(
                    "FAMILIA INCOMPATIBLE: ref=%r es %r pero los %d resultado(s) son "
                    "de la otra línea — no se ofrece ninguno", ref, _fam, len(prods),
                )
                return [], [], ref, 'ninguna'

        # Política de precio del bot: ocultar productos sin regla en la pricelist
        if _price_fallback == 'hide' and prods:
            _con_precio = [p for p in prods if _tiene_precio_canal(p["id"])]
            if len(_con_precio) != len(prods):
                logger.info(
                    "_buscar_producto_core: %d/%d producto(s) oculto(s) sin regla en pricelist=%s ref=%r",
                    len(prods) - len(_con_precio), len(prods), _bot_pricelist_id, ref,
                )
            if not _con_precio:
                return [], [], ref, 'sin_precio_canal'
            prods = _con_precio
        # Un precio de 0 no se muestra NUNCA, en ningún bot: no es un producto
        # gratis, es una regla de pricelist rota. Va aparte del bloque 'hide' de
        # arriba —que solo mira si EXISTE una regla— porque una regla puede existir
        # y valer 0 (lista 11 'Canales': HP 38A y HP 37A, 2026-08-23). Aplica a
        # listado, resumen y tarjetas a la vez, que es lo que ve el cliente.
        if prods and _partner_id:
            _vendibles = [p for p in prods if _precio_es_vendible(p["id"])]
            if len(_vendibles) != len(prods):
                _ocultos = [p["id"] for p in prods if p not in _vendibles]
                logger.warning(
                    "PRECIO $0: %d producto(s) ocultado(s) por calcular precio 0 en "
                    "pricelist=%s ref=%r ids=%s — revisar reglas de esa lista",
                    len(prods) - len(_vendibles), _bot_pricelist_id, ref, _ocultos,
                )
            if not _vendibles:
                return [], [], ref, 'sin_precio_canal'
            prods = _vendibles
        # Si el cliente nombró color y/o línea («GT52 amarillo megatoner»), se muestra ESE producto.
        prods = _estrechar_por_intencion(prods, referencia)
        # ids solo incluye productos en stock (para envío de tarjetas)
        ids = [p["id"] for p in prods if p.get("en_stock")]
        return prods, ids, ref, busqueda_tipo

    def _chip_label(chip_attr: str) -> str:
        """'Con chip'/'Sin chip' a partir del valor crudo del atributo Chip, o ''
        si el producto no tiene ese atributo. Cuando hay un solo valor (caso
        normal fuera de _build_resumen), esto es un HECHO ya confirmado —
        no algo que el LLM deba preguntarle al cliente."""
        c = (chip_attr or '').lower()
        if 'sin chip' in c:
            return 'Sin chip'
        if 'con chip' in c or 'chip integrado' in c:
            return 'Con chip'
        return ''

    def _format_producto_output(ref: str, prods: list, tarjeta_result: str) -> str:
        lines = [f"Encontré {len(prods)} producto(s) para '{ref}'."]
        hay_agotados = any(not p.get("en_stock", True) for p in prods)
        hay_chip_info = False
        for p in prods:
            en_stock = p.get("en_stock", True)
            qty = p.get("qty_available", 0)
            url_txt = p.get("product_url", "")
            chip_txt = _chip_label(p.get("chip_attr", ""))
            if chip_txt:
                hay_chip_info = True

            if not en_stock:
                # Producto agotado — no tiene precio ni tarjeta
                parts = [
                    f"NOMBRE_EXACTO:{p.get('name', '')}",
                    f"ID:{p['id']}",
                    f"Ref:{p.get('default_code', 'N/A')}",
                ]
                if chip_txt:
                    parts.append(f"Chip:{chip_txt}")
                parts.append("❌ AGOTADO")
                lines.append("  - " + " | ".join(parts))
            else:
                stock_txt = f"Stock:{qty:.0f}" if qty is not None else ""
                precio_str = ""
                if _partner_id:
                    price = _get_product_price_for_client(p["id"], _partner_id)
                    # price <= 0 no es un precio real (regla de pricelist rota/faltante,
                    # no un producto gratis) — no mostrarlo como si lo fuera. La tool
                    # obtener_precio (llamada SIEMPRE antes de cotizar/agregar) es la
                    # que realmente bloquea con la categoría precio_invalido; acá solo
                    # se evita filtrar un "$0" en el listado de candidatos.
                    if price is not None and price > 0:
                        precio_str = _fmt_currency(price)
                parts = [
                    f"NOMBRE_EXACTO:{p.get('name', '')}",
                    f"ID:{p['id']}",
                    f"Ref:{p.get('default_code', 'N/A')}",
                ]
                if chip_txt:
                    parts.append(f"Chip:{chip_txt}")
                if stock_txt:
                    parts.append(stock_txt)
                if precio_str:
                    parts.append(f"PRECIO_x1:{precio_str}")
                if url_txt:
                    parts.append(f"URL_PRODUCTO:{url_txt}")
                lines.append("  - " + " | ".join(parts))

            # Resumen de variantes de color (cuando hay más de 1 variante bajo el mismo template)
            variantes = p.get("variantes_resumen", [])
            if variantes:
                partes_var = []
                for v in variantes:
                    icon = "✅" if v["en_stock"] else "❌ agotado"
                    partes_var.append(f"{v['nombre']} {icon}")
                lines.append(f"    🎨 Variantes: {' | '.join(partes_var)}")

        if hay_agotados:
            _mensaje_agotado, _escalar_agotado = _obtener_respuesta_producto(
                'agotado_busqueda', ref,
                default_mensaje="Ese producto está agotado en este momento 😕 En cuanto tengamos disponibilidad te aviso.",
                default_escalar=False,
            )
            lines.append(
                f"Para los productos ❌ AGOTADO, dile al cliente algo como: '{_mensaje_agotado}'"
                + (f" Luego usa escalar_a_asesor con motivo 'Producto agotado: {ref}'."
                   if _escalar_agotado else " NO escales solo por esto.")
            )

        lines.append("")
        if tarjeta_result:
            lines.append("📋 FICHA LISTA PARA ENVIAR — copia este bloque TAL CUAL:")
            lines.append("")
            lines.append(tarjeta_result)
            lines.append("")
            lines.append("⚠️ CÓMO USARLA — UN SOLO MENSAJE:")
            lines.append("   - Copia el bloque EXACTO: nombre, precios y enlace no se tocan.")
            lines.append("     Los precios salen de la lista de ESTE bot; si los reescribes, mientes.")
            lines.append("   - Añade tu saludo antes y la pregunta de intención al final,")
            lines.append("     todo dentro del MISMO mensaje. Nunca mandes dos.")
            lines.append("   - NO repitas el nombre del producto fuera del bloque: ya está ahí.")
            lines.append("   - Si NO es el producto que el cliente pide, NO envíes el bloque:")
            lines.append("     dilo y busca de nuevo o escala. Enviar la ficha equivocada es peor")
            lines.append("     que no enviar nada — el cliente ve un precio que no le sirve.")
            if hay_agotados:
                lines.append("   - MENCIONA los productos agotados (❌ AGOTADO) e indica que no están disponibles")
            if any(p.get("variantes_resumen") for p in prods):
                lines.append("   - Si hay variantes de color, menciona cuáles están disponibles y cuáles agotadas")
            if hay_chip_info:
                lines.append("   - Chip:X ya es un dato CONFIRMADO del producto — NO le preguntes al cliente si lo quiere con o sin chip")
        else:
            lines.append("⚠️ REGLAS OBLIGATORIAS PARA TU RESPUESTA AL CLIENTE:")
            lines.append("1. Usa EXACTAMENTE el NOMBRE_EXACTO. No cambies, abrevies ni reformules el nombre del producto.")
            lines.append("2. El precio que menciones al cliente DEBE SER EXACTAMENTE el PRECIO_x1 (precio unitario a 1 unidad con la pricelist del cliente).")
            lines.append("3. Si incluyes un enlace, usa EXACTAMENTE la URL_PRODUCTO. NUNCA inventes ni construyas un enlace diferente.")
            if hay_agotados:
                lines.append("4. Para productos ❌ AGOTADO: infórmale al cliente que no está disponible. No des precio ni URL.")
            if hay_chip_info:
                lines.append("5. Chip:X ya es un dato CONFIRMADO del producto — NO le preguntes al cliente si lo quiere con o sin chip.")
        return "\n".join(lines)

    @tool
    def buscar_producto(referencia: str) -> str:
        """Buscar productos por referencia de cartucho o modelo de impresora.
        SOLO para consulta de precio SIN intención de compra: envía tarjetas WhatsApp
        con imagen y precio. Usa NOMBRE_EXACTO, PRECIO_x1 y URL_PRODUCTO retornados,
        textualmente.
        """
        if _aclarar_230(referencia):
            return _aclarar_230(referencia)
        prods, ids, ref, busqueda_tipo = _buscar_producto_core(referencia)
        if not prods and _bot_restringido and _catalogo_simple() and busqueda_tipo == 'ninguna':
            return (
                f"No encontré '{referencia}' en el catálogo de este bot. "
                "Dile al cliente que no lo encuentras con ese nombre y pregúntale qué "
                "tipo de producto busca (colchón, almohada, cama, sofá) y la medida. "
                "NO escales por esto y NO ofrezcas productos de otras líneas."
            )
        if not prods:
            if busqueda_tipo == 'sin_precio_canal':
                return (
                    f"Encontré '{referencia}' en catálogo pero SIN precio configurado "
                    f"para la lista de precios de este canal.\n"
                    + _instruccion_producto_no_disponible(
                        'sin_precio_canal', referencia,
                        default_mensaje=(
                            "Encontré esa referencia en catálogo, pero no tengo el precio "
                            "confirmado para dártelo con seguridad. Voy a pasar tu "
                            "conversación a un asesor para que te lo confirme. 🙏"
                        ),
                        default_escalar=True,
                        motivo_escalar=f"Producto sin precio en lista del canal: {referencia}",
                    )
                )
            if busqueda_tipo.startswith('repuesto_no_encontrado'):
                return _msg_repuesto_no_encontrado(busqueda_tipo, referencia, _instruccion_producto_no_disponible)
            if busqueda_tipo.startswith('ambigua_marca'):
                _marcas = busqueda_tipo.split(':', 1)[1] if ':' in busqueda_tipo else ''
                return (
                    f"La referencia '{referencia}' coincide con productos de más de una "
                    f"marca ({_marcas}) — es un número de modelo que distintos fabricantes "
                    f"reutilizan. NO elijas ni cotices ninguno todavía. Pregúntale al "
                    f"cliente cuál marca/impresora tiene (ej: '¿tu impresora es {_marcas}?') "
                    f"y vuelve a llamar esta tool con la marca incluida en la referencia."
                )
            return (
                f"No encontre productos para '{referencia}'.\n"
                + _instruccion_producto_no_disponible(
                    'no_existe', referencia,
                    default_mensaje=(
                        "No encuentro esta referencia en nuestro catálogo actualmente, "
                        "pero no te preocupes 😊 Voy a transferir tu conversación a uno de "
                        "nuestros asesores para que consulte la disponibilidad con "
                        "nuestros proveedores locales y pueda prepararte una cotización "
                        "ajustada a lo que necesitas."
                    ),
                    default_escalar=True,
                    motivo_escalar=f"Producto no encontrado en catálogo: {referencia}",
                )
            )
        logger.info("buscar_producto: '%s' -> IDs=%s", ref, ids)
        if _bot_restringido and _catalogo_simple():
            return _formato_catalogo(ref, prods)
        # Resumen de variantes: mixto (Megatoner+Original) -> todo junto en secciones
        _meg_prods = [p for p in prods if _es_megatoner(p)]
        _es_mixto_pre = bool(_meg_prods) and len(_meg_prods) < len(prods)
        if _es_mixto_pre:
            if _trigger_resumen(prods):
                return _build_resumen(ref, prods)
        else:
            if _trigger_resumen(_meg_prods):
                return _build_resumen(ref, _meg_prods)
            if _trigger_resumen(prods):
                return _build_resumen(ref, prods)
        # Registrar en carrito — precio_mostrado=True porque la tarjeta incluye precio
        if ids and ch_id:
            _upsert_carrito_linea(
                product_id=ids[0],
                product_name=prods[0].get("name") or ref,
                search_term=ref,
                tarjeta_mostrada=True,
                precio_mostrado=True,
            )
        tarjeta_result = _ficha_producto(ids, max_prods=3)
        return _format_producto_output(ref, prods, tarjeta_result)

    @tool
    def buscar_producto_cotizacion(referencia: str) -> str:
        """Buscar productos para cotización: envía tarjetas WhatsApp y registra hasta 3
        resultados en el carrito con precio a qty=1. USAR con intención de compra.
        Si el cliente elige uno: seleccionar_linea_carrito(product_id).
        Si pide otra cantidad: obtener_precio(product_id, partner_id, qty).
        """
        if _aclarar_230(referencia):
            return _aclarar_230(referencia)
        prods, ids, ref, busqueda_tipo = _buscar_producto_core(referencia)
        if not prods:
            if busqueda_tipo == 'sin_precio_canal':
                return (
                    f"Encontré '{referencia}' en catálogo pero SIN precio configurado "
                    f"para la lista de precios de este canal.\n"
                    + _instruccion_producto_no_disponible(
                        'sin_precio_canal', referencia,
                        default_mensaje=(
                            "Encontré esa referencia en catálogo, pero no tengo el precio "
                            "confirmado para dártelo con seguridad. Voy a pasar tu "
                            "conversación a un asesor para que te lo confirme. 🙏"
                        ),
                        default_escalar=True,
                        motivo_escalar=f"Producto sin precio en lista del canal: {referencia}",
                    )
                )
            if busqueda_tipo.startswith('repuesto_no_encontrado'):
                return _msg_repuesto_no_encontrado(busqueda_tipo, referencia, _instruccion_producto_no_disponible)
            if busqueda_tipo.startswith('ambigua_marca'):
                _marcas = busqueda_tipo.split(':', 1)[1] if ':' in busqueda_tipo else ''
                return (
                    f"La referencia '{referencia}' coincide con productos de más de una "
                    f"marca ({_marcas}) — es un número de modelo que distintos fabricantes "
                    f"reutilizan. NO elijas ni cotices ninguno todavía. Pregúntale al "
                    f"cliente cuál marca/impresora tiene (ej: '¿tu impresora es {_marcas}?') "
                    f"y vuelve a llamar esta tool con la marca incluida en la referencia."
                )
            return (
                f"No encontre productos para '{referencia}'.\n"
                + _instruccion_producto_no_disponible(
                    'no_existe', referencia,
                    default_mensaje=(
                        "No encuentro esta referencia en nuestro catálogo actualmente, "
                        "pero no te preocupes 😊 Voy a transferir tu conversación a uno de "
                        "nuestros asesores para que consulte la disponibilidad con "
                        "nuestros proveedores locales y pueda prepararte una cotización "
                        "ajustada a lo que necesitas."
                    ),
                    default_escalar=True,
                    motivo_escalar=f"Producto no encontrado en catálogo: {referencia}",
                )
            )
        logger.info("buscar_producto_cotizacion: '%s' -> IDs=%s", ref, ids)
        # Resumen de variantes: mixto (Megatoner+Original) -> todo junto en secciones
        _meg_prods2 = [p for p in prods if _es_megatoner(p)]
        _es_mixto_pre2 = bool(_meg_prods2) and len(_meg_prods2) < len(prods)
        if _es_mixto_pre2:
            if _trigger_resumen(prods):
                return _build_resumen(ref, prods)
        else:
            if _trigger_resumen(_meg_prods2):
                return _build_resumen(ref, _meg_prods2)
            if _trigger_resumen(prods):
                return _build_resumen(ref, prods)
        # Enviar tarjetas WhatsApp para todos los productos encontrados
        tarjeta_result = _ficha_producto(ids, max_prods=3)
        # Registrar TODOS los productos en el carrito con precio a qty=1
        if ids and ch_id:
            for prod_data, prod_id in zip(prods[:3], ids[:3]):
                prod_name = prod_data.get("jpc_pos_name") or prod_data.get("name") or ref
                precio_unit = 0.0
                precio_total = 0.0
                precio_mostrado = False
                if _partner_id:
                    try:
                        order_id = odoo.create("sale.order", {
                            "partner_id": _partner_id,
                            "state": "draft",
                            "payment_method_id": 215,
                            # Sin la pricelist del bot esto calculaba con la del
                            # cliente (o la genérica) y guardaba en el carrito un
                            # precio distinto del que el bot debe cobrar.
                            **({"pricelist_id": _bot_pricelist_id} if _bot_pricelist_id else {}),
                        })
                        line_id = odoo.create("sale.order.line", {
                            "order_id": order_id,
                            "product_id": prod_id,
                            "product_uom_qty": 1.0,
                        })
                        sol_lines = odoo.read("sale.order.line", [line_id],
                                              ["price_unit", "price_total"])
                        odoo.execute_kw("sale.order", "unlink", [[order_id]])
                        if sol_lines:
                            precio_unit = float(sol_lines[0].get("price_unit") or 0)
                            precio_total = float(sol_lines[0].get("price_total") or 0)
                            precio_mostrado = True
                    except Exception as e:
                        logger.warning("buscar_producto_cotizacion precio product=%s: %s", prod_id, e)
                _upsert_carrito_linea(
                    product_id=prod_id,
                    product_name=prod_name,
                    search_term=ref,
                    tarjeta_mostrada=True,
                    precio_mostrado=precio_mostrado,
                    precio_unit=precio_unit,
                    precio_total=precio_total,
                )
        return _format_producto_output(ref, prods, tarjeta_result)

    # ── PRECIOS ─────────────────────────────────────────────────────────────────

    @tool
    def obtener_precio(product_id: int, partner_id: int, qty: float = 1.0) -> str:
        """Obtener el precio real de un producto para un cliente con su lista de precios.

        USAR SIEMPRE antes de informar un precio al cliente.
        Aplica la pricelist real del cliente en Odoo (descuentos, condiciones especiales).
        """
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        if not _producto_permitido(product_id):
            return (
                f"❌ El producto {product_id} no pertenece al catálogo de este bot. "
                f"No informes su precio."
            )
        if _price_fallback == 'hide' and not _tiene_precio_canal(product_id):
            return (
                f"❌ El producto {product_id} NO tiene precio configurado en la lista "
                f"de precios de este canal. NO informes precio de lista ni lo inventes. "
                f"Dile al cliente que confirmas el precio con un asesor y usa "
                f"escalar_a_asesor si lo necesita."
            )
        try:
            order_vals = {
                "partner_id": partner_id,
                "state": "draft",
                "payment_method_id": 215,
            }
            if _bot_pricelist_id:
                order_vals["pricelist_id"] = _bot_pricelist_id
            order_id = odoo.create("sale.order", order_vals)
            line_id = odoo.create("sale.order.line", {
                "order_id": order_id,
                "product_id": product_id,
                "product_uom_qty": qty,
            })
            lines = odoo.read("sale.order.line", [line_id],
                              ["price_unit", "price_subtotal", "price_total", "product_id", "discount"])
            odoo.execute_kw("sale.order", "unlink", [[order_id]])
            if not lines:
                return f"No se pudo calcular el precio del producto {product_id}."
            li = lines[0]
            price    = li.get("price_unit", 0)
            total    = li.get("price_total", 0)
            discount = li.get("discount", 0)
            prod_name = (li.get("product_id") or [None, str(product_id)])[1]
            desc_txt = f" (descuento {discount:.0f}%)" if discount else ""
            neto = _precio_neto(li)
            if neto != float(price):  # catálogo simple: el unitario ya con el descuento
                desc_txt = f" (ya con {discount:.0f}% de descuento; antes {_fmt_currency(price)})"
                price = neto
            # price <= 0 no es un precio real (regla de pricelist rota/faltante o
            # producto sin costo cargado) — nunca debe llegar al cliente como si lo
            # fuera. Detección nueva: antes no había ningún chequeo acá, así que un
            # $0 calculado se le informaba tal cual (caso real: CARCNN4730/Generica,
            # 2026-08-03 — root cause distinto, is_published, pero el síntoma fue
            # justo este: "$1 COP" mostrado como precio real).
            if price <= 0:
                return _instruccion_producto_no_disponible(
                    'precio_invalido', prod_name,
                    default_mensaje=(
                        "Tengo un inconveniente para confirmarte el precio de este "
                        "producto en este momento. Voy a pasar tu conversación a un "
                        "asesor para que te lo confirme. 🙏"
                    ),
                    default_escalar=True,
                    motivo_escalar=f"Precio inválido calculado (${price:.0f}) para {prod_name} (product_id={product_id})",
                )
            # Actualizar carrito: precio y cantidad solicitada
            if ch_id:
                upd = dict(
                    product_id=product_id,
                    product_name=prod_name,
                    precio_mostrado=True,
                    precio_unit=float(price),
                    precio_total=float(total),
                )
                if qty != 1.0:
                    upd["qty_solicitada"] = qty
                _upsert_carrito_linea(**upd)
            return (
                f"💰 {prod_name}\n"
                f"Precio unitario: {_fmt_currency(price)}{desc_txt}\n"
                f"Total con IVA ({qty:.0f} uds): {_fmt_currency(total)}"
            )
        except Exception as e:
            logger.exception("obtener_precio: error")
            try:
                prods = odoo.read("product.product", [product_id], ["name", "lst_price"])
                if prods:
                    p = prods[0]
                    return (
                        f"💰 {p['name']}\n"
                        f"Precio base: {_fmt_currency(p['lst_price'])}\n"
                        f"(precio aproximado, pricelist no disponible)"
                    )
            except Exception:
                pass
            return f"❌ Error consultando precio: {str(e)[:200]}"

    @tool
    def crear_cotizacion(partner_id: int, nota: str = "") -> str:
        """Crear una cotización vacía para un cliente. Retorna el ORDER_ID numérico que
        debes usar en agregar_linea_cotizacion y generar_link_cotizacion — no confundir
        con invoice_id.
        """
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        # Usar la empresa (commercial_partner_id) en lugar del contacto individual
        if _empresa_uso["elegir"]:
            return _FALTA_EMPRESA
        effective_partner_id = _cliente_del_pedido(partner_id)
        vals = {
            "partner_id": effective_partner_id,
            "state": "draft",
            "payment_method_id": 215,
        }
        if _bot_pricelist_id:
            vals["pricelist_id"] = _bot_pricelist_id
        # El almacén también es configuración del bot. Sin esto la orden tomaba el
        # almacén por defecto del usuario bot_agent: de los pedidos del bot
        # Distribuidor, 108 salieron de GRUPO-MED-UF y solo 33 de su GRUPO-MED-DIS,
        # así que se cotizaba stock de una bodega y se despachaba de otra.
        if _warehouse_id:
            vals["warehouse_id"] = _warehouse_id
        if nota:
            vals["note"] = nota
        new_id = odoo.create("sale.order", vals)
        recs = odoo.read("sale.order", [new_id], ["name"])
        name = recs[0]["name"] if recs else str(new_id)
        return (
            f"COTIZACION_CREADA: {name} | ORDER_ID={new_id}\n"
            f"Menciona el numero {name} en tu respuesta al cliente.\n"
            f"Para el link de pago usa: generar_link_cotizacion(order_id={new_id})\n"
            f"NUNCA uses generar_link_pago ni enviar_link_pago_whatsapp con este ID — son para facturas."
        )

    @tool
    def agregar_linea_cotizacion(order_id: int, product_id: int, cantidad: float = 1.0) -> str:
        """Agregar o actualizar un producto en una cotización (si la línea ya existe,
        actualiza la cantidad). Aplica la pricelist del cliente automáticamente.
        order_id = ID numérico de BD retornado por crear_cotizacion — NO el número
        del nombre de la cotización (S47836 tiene un ID interno distinto).
        """
        order_id, order_rec = _resolver_order_id_cliente(order_id, estados=("draft", "sent"))
        if not order_id:
            return (
                f"❌ Cotización no encontrada o no pertenece al cliente actual — "
                f"NO se agregó la línea. Verifica el ORDER_ID (usa el numérico de "
                f"crear_cotizacion/agregar_linea_cotizacion, no los dígitos del nombre "
                f"ni un código de referencia de producto); si el cliente ya tiene una "
                f"cotización abierta, usa listar_pedidos_cliente para encontrar su ORDER_ID "
                f"real — NO llames crear_cotizacion de nuevo, crearías una duplicada."
            )
        orders = [order_rec]

        if not _producto_permitido(product_id):
            return (
                f"❌ El producto {product_id} no pertenece al catálogo que atiende este "
                f"bot. NO se agregó a la cotización. Dile al cliente que por esta línea "
                f"solo atiendes los productos de este catálogo y ofrécele los de "
                f"ese catálogo; no escales por esto."
            )
        _stock_error = _verificar_stock_o_sugerir(product_id, cantidad)
        if _stock_error:
            return _stock_error

        prods = odoo.read("product.product", [product_id], ["name", "jpc_pos_name", "default_code"])
        if not prods:
            return f"Producto {product_id} no encontrado."
        order_name = orders[0]["name"]
        ref = prods[0].get("default_code") or ""
        nombre = prods[0].get("jpc_pos_name") or prods[0]["name"]
        label = ref if ref else nombre

        # Si el producto ya está en la orden, actualizar cantidad en vez de agregar línea nueva
        existing = odoo.search_read(
            "sale.order.line",
            [("order_id", "=", order_id), ("product_id", "=", product_id)],
            ["id"], limit=1,
        )
        if existing:
            line_id = existing[0]["id"]
            odoo.execute_kw("sale.order.line", "write", [[line_id], {"product_uom_qty": cantidad}])
            line_data = odoo.read("sale.order.line", [line_id], ["price_unit", "price_total"])
            price_unit  = line_data[0]["price_unit"]  if line_data else 0
            price_total = line_data[0]["price_total"] if line_data else 0
            _actualizar_carrito_linea_cotizada(product_id, nombre, line_id, cantidad, order_id)
            return (f"✅ {order_name} — {label} × {cantidad:.0f} uds = "
                    f"{_fmt_currency(price_total)} (IVA incluido) [actualizado]")

        line_id = odoo.create("sale.order.line", {
            "order_id": order_id, "product_id": product_id,
            "product_uom_qty": cantidad,
        })
        line_data = odoo.read("sale.order.line", [line_id], ["price_unit", "price_total"])
        price_unit  = line_data[0]["price_unit"]  if line_data else 0
        price_total = line_data[0]["price_total"] if line_data else 0
        _actualizar_carrito_linea_cotizada(product_id, nombre, line_id, cantidad, order_id)
        return (f"✅ {order_name} — {label} × {cantidad:.0f} uds = "
                f"{_fmt_currency(price_total)} (IVA incluido)")

    @tool
    def quitar_linea_cotizacion(order_id: int, product_id: int) -> str:
        """Quitar un producto de una cotización en borrador o enviada — usar cuando el
        cliente pide sacar una referencia de la cotización ("quítame el X", "solo
        déjame los Y", "ese no lo quiero"). Después de quitarlo, informa al cliente el
        nuevo total y sigue el flujo normal (NO escales por esto).

        order_id = ID numérico de BD (el de crear_cotizacion / listar_pedidos_cliente),
        no los dígitos del nombre. product_id = ID del producto a quitar (el mismo que
        se usó en agregar_linea_cotizacion; si no lo tienes, míralo con obtener_cotizacion).

        No toca cotizaciones ya confirmadas ni facturas. Si el producto es el único de
        la cotización, no la deja vacía: lo informa para que confirmes con el cliente si
        quiere cancelar todo.
        """
        order_id, order_rec = _resolver_order_id_cliente(order_id, estados=("draft", "sent"))
        if not order_id:
            return (
                "❌ Cotización no encontrada o no pertenece al cliente actual — "
                "NO se quitó nada. Verifica el ORDER_ID (usa el numérico de "
                "crear_cotizacion/agregar_linea_cotizacion, no los dígitos del nombre); "
                "si el cliente ya tiene una cotización abierta, usa listar_pedidos_cliente "
                "para encontrar su ORDER_ID real."
            )
        order_name = order_rec["name"]

        lines = odoo.search_read(
            "sale.order.line",
            [("order_id", "=", order_id)],
            ["id", "product_id", "product_uom_qty", "display_type"],
        )
        producto_lines = [l for l in lines if l.get("product_id") and not l.get("display_type")]
        objetivo = [l for l in producto_lines if l["product_id"][0] == product_id]

        if not objetivo:
            if producto_lines:
                actuales = "; ".join(
                    f"{_m2o(l.get('product_id'))} (product_id={l['product_id'][0]})"
                    for l in producto_lines
                )
                return (
                    f"El producto {product_id} no está en la cotización {order_name}. "
                    f"Líneas actuales: {actuales}. Vuelve a llamar con el product_id correcto."
                )
            return f"La cotización {order_name} no tiene líneas de producto para quitar."

        if len(producto_lines) <= len(objetivo):
            return (
                f"⚠️ {_m2o(objetivo[0]['product_id'])} es el único producto de la "
                f"cotización {order_name} — no la quito para no dejarla vacía. Si el "
                f"cliente ya no quiere nada, confírmalo y usa limpiar_carrito; si quiere "
                f"cambiarlo por otro, agrega primero el nuevo con agregar_linea_cotizacion "
                f"y vuelve a quitar este."
            )

        prods = odoo.read("product.product", [product_id], ["jpc_pos_name", "name", "default_code"])
        label = product_id
        if prods:
            label = prods[0].get("default_code") or prods[0].get("jpc_pos_name") or prods[0]["name"]

        try:
            odoo.execute_kw("sale.order.line", "unlink", [[l["id"] for l in objetivo]])
        except Exception as e:
            logger.error("quitar_linea_cotizacion: order_id=%s product_id=%s error=%s",
                         order_id, product_id, e)
            return (f"No pude quitar {label} de la cotización automáticamente: {e}. "
                    f"Solicita a tu asesor que lo ajuste.")

        _quitar_carrito_linea_cotizada(product_id)
        logger.info("quitar_linea_cotizacion: order_id=%s product_id=%s removido", order_id, product_id)

        totales = odoo.read("sale.order", [order_id],
                            ["amount_untaxed", "amount_tax", "amount_total"])
        restantes = odoo.search_read(
            "sale.order.line",
            [("order_id", "=", order_id)],
            ["product_id", "product_uom_qty", "price_subtotal", "display_type"],
        )
        items = [
            f"  • {_m2o(l.get('product_id'))} × {l.get('product_uom_qty', 0):.0f} = "
            f"{_fmt_currency(l.get('price_subtotal', 0))}"
            for l in restantes if l.get("product_id") and not l.get("display_type")
        ]
        t = totales[0] if totales else {}
        return (
            f"✅ Quité {label} de la cotización {order_name}.\n"
            + ("\n".join(items) + "\n" if items else "")
            + f"Subtotal: {_fmt_currency(t.get('amount_untaxed', 0))}\n"
            f"IVA: {_fmt_currency(t.get('amount_tax', 0))}\n"
            f"Total (con IVA): {_fmt_currency(t.get('amount_total', 0))}\n\n"
            f"Informa al cliente el nuevo total y continúa el flujo normal "
            f"(entrega/pago). NO escales por este cambio."
        )

    @tool
    def obtener_cotizacion(order_id: int) -> str:
        """Obtener detalles de una cotización: cliente, estado, líneas, subtotal, IVA y total."""
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        recs = odoo.read("sale.order", [order_id],
                         ["name","partner_id","state","amount_untaxed","amount_tax",
                          "amount_total","date_order","order_line"])
        if not recs:
            return f"Cotización {order_id} no encontrada."
        o = recs[0]
        state_map = {"draft":"Borrador","sent":"Enviada","sale":"Confirmada",
                     "cancel":"Cancelada","done":"Finalizada"}
        lines_text = ""
        if o.get("order_line"):
            lines = odoo.read("sale.order.line", o["order_line"],
                              ["product_id","product_uom_qty","price_unit","price_subtotal","discount",
                               "name","display_type"])
            prod_ids = [l["product_id"][0] for l in lines if l.get("product_id")]
            prod_names = {}
            if prod_ids:
                pp = odoo.read("product.product", prod_ids, ["jpc_pos_name", "name", "default_code"])
                prod_names = {p["id"]: (p.get("jpc_pos_name") or p.get("name") or p.get("default_code")) for p in pp}
            items = []
            for l in lines:
                # Notas y secciones (p. ej. «el flete se paga contra entrega») vienen sin producto:
                # `l["product_id"][0]` reventaba y MIA no podía leer la cotización (187 veces en un mes).
                if l.get("display_type"):
                    if (l.get("name") or "").strip():
                        items.append(f"  (nota) {l['name'].strip()}")
                    continue
                _prod = l.get("product_id")
                _nombre = (prod_names.get(_prod[0]) or _m2o(_prod)) if _prod else (l.get("name") or "Sin producto")
                items.append(f"  • {_nombre} "
                             f"{_fmt_currency(_precio_neto(l))} × {l.get('product_uom_qty') or 0:.0f} = "
                             f"{_fmt_currency(l.get('price_subtotal',0))}")
            lines_text = "\nProductos:\n" + "\n".join(items)
        return (f"Cotización: {o.get('name')}\nCliente: {_m2o(o.get('partner_id'))}\n"
                f"Estado: {state_map.get(o.get('state',''), o.get('state',''))}\n"
                f"Fecha: {_fmt_date(str(o.get('date_order','') or ''))}\n"
                f"Subtotal (antes de IVA): {_fmt_currency(o.get('amount_untaxed',0))}\n"
                f"IVA: {_fmt_currency(o.get('amount_tax',0))}\n"
                f"Total (con IVA): {_fmt_currency(o.get('amount_total',0))}{lines_text}\n\n"
                f"IMPORTANTE: la diferencia entre el subtotal y el total es SIEMPRE el IVA. "
                f"NO hay cargo de envío/domicilio salvo que aparezca como línea de producto "
                f"explícita arriba — nunca inventes ni asumas un costo de envío.")

    @tool
    def registrar_espera_respuesta(mensaje_followup: str = "") -> str:
        """Registra que el bot quedó esperando respuesta del cliente. Llamar al final de
        cada respuesta que espera decisión (tarjetas de precio, resumen de cotización,
        pregunta). Si no responde en 5 min, Odoo envía mensaje_followup automáticamente —
        nunca lo dejes vacío; usa un texto acorde al contexto
        (ej: "¿Te interesa que te prepare una cotización? 😊").
        """
        if not _session_id:
            return "ok (sin sesión)"
        try:
            odoo.execute_kw(
                "jpc.ai.agent.session", "action_set_followup",
                [[_session_id], mensaje_followup or "", 5],
            )
            return "⏳ Follow-up programado en 5 min si no hay respuesta."
        except Exception as e:
            logger.warning("registrar_espera_respuesta: %s", e)
            return "ok"

    @tool
    def confirmar_orden(order_id: int) -> str:
        """Confirmar una cotización y convertirla en pedido de venta, SIN facturar.

        USAR para contra entrega, y también para clientes de CRÉDITO (ver
        "Términos de pago" en consultar_datos_facturacion): en ambos casos
        se confirma el pedido pero la factura la genera después un asesor
        manualmente — no factures tú automáticamente, reduce errores y deja
        el control de facturación al equipo de cartera.
        """
        order_id, order_rec = _resolver_order_id_cliente(order_id, estados=("draft", "sent"))
        if not order_id:
            return (
                f"❌ Cotización no encontrada o no pertenece al cliente actual — "                f"NO se confirmó nada. Verifica el ORDER_ID (usa el numérico de "                f"crear_cotizacion/agregar_linea_cotizacion, no los dígitos del nombre)."
            )
        # Sin NIT/cédula no se confirma (caso Daniel Puentes, canal 6354, S72579, 2026-12-17: contra
        # entrega confirmado sin cédula; el guard solo existía en el link de pago). Correo y teléfono NO
        # bloquean (decisión del usuario): un cliente con usuario oculto (BSUID) puede no tener teléfono.
        _completo, _faltan = _estado_datos_facturacion()
        _faltan_conf = [f for f in (_faltan or "").split(", ") if f == "NIT/cédula"]
        if not _completo and _faltan_conf:
            return (
                f"⚠️ NO se confirmó el pedido — faltan datos de facturación del cliente: "
                f"{', '.join(_faltan_conf)}. La cotización y su domicilio siguen guardados. Pídele SOLO "
                f"eso en un mensaje corto (explícale que es para su factura), y cuando responda llama "
                f"completar_datos_facturacion y vuelve a llamar confirmar_orden. Si el cliente se niega "
                f"a darlos, usa escalar_a_asesor con motivo 'Cliente no quiere dar datos de facturación'."
            )
        try:
            odoo.execute_kw("sale.order", "action_confirm", [[order_id]])
            recs = odoo.read("sale.order", [order_id], ["name", "amount_total"])
            if not recs:
                return f"✅ Orden {order_id} confirmada."
            # El domicilio puede venir de un turno anterior: lo que manda es el pedido, no qué tools se
            # llamaron en este (caso canal 1847, 2026-12-16: se volvió a preguntar domicilio o recogida).
            _envio = ""
            if odoo.search_read("sale.order.line", [("order_id", "=", order_id), ("is_delivery", "=", True)],
                                ["id"], limit=1):
                _envio = (" ENVIO_YA_INCLUIDO: el domicilio y la dirección ya quedaron en el pedido; NO vuelvas "
                          "a preguntar si es domicilio o recogida.")
            name = recs[0]["name"]
            total = recs[0].get("amount_total", 0)
            return (f"✅ Orden {name} confirmada — Total: {_fmt_currency(total)}. "
                    f"Usa este total exacto al confirmarle al cliente, no un valor calculado de memoria." + _envio)
        except Exception as e:
            return f"Error al confirmar: {str(e)}"

    @tool
    def enviar_cotizacion_whatsapp(order_id: int) -> str:
        """Obtener el enlace de portal de una cotización para compartir con el cliente.

        REGLA: Esta herramienta genera el ÚNICO link válido de cotización.
        NUNCA construyas ni inventes el link — siempre llama esta herramienta.
        Envía al cliente el texto completo que retorna esta herramienta sin modificarlo.
        """
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        # Garantizar que el access_token exista antes de leerlo
        try:
            odoo.execute_kw("sale.order", "_portal_ensure_token", [[order_id]])
        except Exception:
            pass
        recs = odoo.read("sale.order", [order_id], ["name","amount_total","partner_id","access_token"])
        if not recs:
            return f"Cotización {order_id} no encontrada."
        o = recs[0]
        token = o.get("access_token") or ""
        _hay_envio = bool(odoo.search_read(
            "sale.order.line",
            [("order_id", "=", order_id), ("is_delivery", "=", True)],
            ["id"], limit=1))
        url = f"{_base_url()}/my/orders/{order_id}"
        if token:
            url += f"?access_token={token}"
        return (f"📋 *{o.get('name')}* — {_fmt_currency(o.get('amount_total',0))}\n"
                f"🔗 {url}\n"
                f"(enlace para {_m2o(o.get('partner_id'))})") + (
                    "" if _hay_envio else
                    "\n\n⚠️ OBLIGATORIO en tu mensaje al cliente: este valor NO incluye "
                    "el envío. Dile que si lo quiere a domicilio, te lo indique ANTES de "
                    "pagar. No agregues envío si el cliente no lo pidió.") + AVISO_RESPONDER

    # ── FACTURAS ──────────────────────────────────────────────────────────

    @tool
    def listar_facturas(partner_id: int, limit: int = 5, nombre: str = "") -> str:
        """Listar las facturas de un cliente. Si el cliente pide una factura por número
        (ej: POS3247), pasa nombre='POS3247' para filtrar. Incluye ID interno para usar
        con enviar_factura_whatsapp o enviar_factura_pdf_whatsapp."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        domain = [
            ("partner_id", "child_of", _commercial_id(partner_id) or partner_id),
            ("move_type", "in", ["out_invoice", "out_receipt"]),
            ("state", "=", "posted"),
        ]
        if nombre:
            domain.append(("name", "ilike", nombre))
        invs = odoo.search_read(
            "account.move", domain,
            ["id","name","invoice_date","amount_total","amount_residual","payment_state"],
            limit)
        if not invs:
            msg = f"No se encontró la factura '{nombre}' para este cliente." if nombre else \
                  "No se encontraron facturas para este cliente."
            return msg
        state_map = {"not_paid":"Pendiente","partial":"Parcial","paid":"Pagada",
                     "in_payment":"En pago","reversed":"Anulada"}
        lines = []
        for inv in invs:
            state = state_map.get(inv.get("payment_state",""), inv.get("payment_state",""))
            e = "✅" if inv.get("payment_state") == "paid" else "⏳"
            lines.append(f"{e} {inv.get('name')} (ID:{inv.get('id')}) | "
                         f"{_fmt_date(str(inv.get('invoice_date','') or ''))} | "
                         f"Total:{_fmt_currency(inv.get('amount_total',0))} | "
                         f"Saldo:{_fmt_currency(inv.get('amount_residual',0))} | {state}")
        return "\n".join(lines)

    @tool
    def obtener_factura(invoice_id: int) -> str:
        """Obtener detalles de una factura. SOLO usar con IDs obtenidos de listar_facturas
        para el partner del cliente actual — nunca con IDs inventados o de sesiones anteriores."""
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        if not _partner_id:
            return "Error: no hay partner_id del cliente en el contexto."
        recs = odoo.read("account.move", [invoice_id],
                         ["name","partner_id","invoice_date","invoice_date_due",
                          "amount_total","amount_residual","payment_state"])
        if not recs:
            return f"Factura {invoice_id} no encontrada."
        inv = recs[0]
        # Validar que la factura pertenece al cliente
        inv_partner = inv.get("partner_id")
        inv_partner_id = inv_partner[0] if isinstance(inv_partner, (list, tuple)) else inv_partner
        allowed = odoo.search_read(
            "res.partner", [("id", "child_of", _commercial_id() or _partner_id), ("id", "=", inv_partner_id)], ["id"], 1)
        if not allowed:
            return f"Error: la factura {inv.get('name')} no pertenece a este cliente."
        state_map = {"not_paid":"Pendiente","partial":"Pago parcial","paid":"Pagada",
                     "in_payment":"En pago","reversed":"Anulada"}
        return (f"Factura: {inv.get('name')}\nCliente: {_m2o(inv.get('partner_id'))}\n"
                f"Fecha: {_fmt_date(str(inv.get('invoice_date','') or ''))}\n"
                f"Vencimiento: {_fmt_date(str(inv.get('invoice_date_due','') or ''))}\n"
                f"Total: {_fmt_currency(inv.get('amount_total',0))}\n"
                f"Saldo: {_fmt_currency(inv.get('amount_residual',0))}\n"
                f"Estado: {state_map.get(inv.get('payment_state',''), inv.get('payment_state',''))}")

    @tool
    def enviar_factura_whatsapp(invoice_id: int) -> str:
        """Generar link de portal de una factura. SOLO usar con IDs obtenidos de listar_facturas
        para el cliente actual. NUNCA usar IDs de sesiones anteriores ni inventados.
        NO usar cuando el cliente pide 'copia de factura' — usar enviar_factura_pdf_whatsapp.
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        if not _partner_id:
            return "Error: no hay partner_id del cliente en el contexto."
        recs = odoo.read("account.move", [invoice_id],
                         ["name","amount_total","amount_residual","partner_id"])
        if not recs:
            return f"Factura {invoice_id} no encontrada."
        inv = recs[0]
        # Validar que la factura pertenece al cliente
        inv_partner = inv.get("partner_id")
        inv_partner_id = inv_partner[0] if isinstance(inv_partner, (list, tuple)) else inv_partner
        allowed = odoo.search_read(
            "res.partner", [("id", "child_of", _commercial_id() or _partner_id), ("id", "=", inv_partner_id)], ["id"], 1)
        if not allowed:
            return f"Error: la factura {inv.get('name')} no pertenece a este cliente. Usa listar_facturas para obtener IDs válidos."
        try:
            odoo.execute_kw("account.move", "_portal_ensure_token", [[invoice_id]])
        except Exception:
            pass
        _efw_token = (odoo.read("account.move", [invoice_id], ["access_token"]) or [{}])[0].get("access_token") or ""
        url = f"{_base_url()}/my/invoices/{invoice_id}"
        if _efw_token:
            url += f"?access_token={_efw_token}"
        return (f"📄 *{inv.get('name')}*\n"
                f"Total:{_fmt_currency(inv.get('amount_total',0))} | "
                f"Pendiente:{_fmt_currency(inv.get('amount_residual',0))}\n"
                f"🔗 {url}") + AVISO_RESPONDER + AVISO_PDF_DESDE_LINK

    @tool
    def estado_de_cuenta(partner_id: int) -> str:
        """Obtener el estado de cuenta del cliente: deuda total, deuda vencida y el
        detalle de facturas pendientes. Cada línea ya trae la marca "⚠️ VENCIDA"
        cuando corresponde — es un cálculo exacto por fecha, NO la recalcules ni la
        infieras tú (ej. asumiendo que solo la más antigua está vencida): repite
        tal cual qué facturas están marcadas."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        from datetime import date as _date

        invs = odoo.search_read(
            "account.move",
            [("partner_id","child_of",_commercial_id(partner_id) or partner_id),("move_type","=","out_invoice"),
             ("payment_state","in",["not_paid","partial"])],
            ["name","invoice_date_due","amount_residual"], 20)
        if not invs:
            return "✅ El cliente no tiene facturas pendientes."

        invs.sort(key=lambda i: i.get("invoice_date_due") or "")
        hoy = _date.today()
        total = sum(i.get("amount_residual",0) for i in invs)
        total_vencido = 0.0
        detalle = []
        for inv in invs:
            due_str = str(inv.get("invoice_date_due","") or "")
            vencida = False
            if due_str:
                try:
                    vencida = _date.fromisoformat(due_str[:10]) < hoy
                except ValueError:
                    pass
            if vencida:
                total_vencido += inv.get("amount_residual",0)
            marca = " ⚠️ VENCIDA" if vencida else ""
            detalle.append(f"  • {inv.get('name')} | Vence:{_fmt_date(due_str)} | "
                            f"{_fmt_currency(inv.get('amount_residual',0))}{marca}")

        header = [f"💳 Deuda total: {_fmt_currency(total)}"]
        if total_vencido:
            header.append(f"⚠️ Deuda vencida: {_fmt_currency(total_vencido)}")
        header.append("")
        return "\n".join(header + detalle)

    @tool
    def generar_link_pago(invoice_id: int) -> str:
        """Generar link de pago para una FACTURA ya emitida (account.move).

        SOLO para facturas emitidas — NO para cotizaciones (sale.order).
        Si el cliente quiere pagar una COTIZACION usa generar_link_cotizacion(order_id=...).
        Si confundes order_id con invoice_id enviaras el link de otro cliente.
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            odoo.execute_kw("account.move", "_portal_ensure_token", [[invoice_id]])
        except Exception:
            pass
        recs = odoo.read("account.move", [invoice_id], ["name","amount_residual","move_type","access_token"])
        if not recs:
            return f"Factura {invoice_id} no encontrada."
        inv = recs[0]
        if inv.get("move_type","") not in ("out_invoice","out_receipt",""):
            return f"El ID {invoice_id} no es una factura de venta. Para cotizaciones usa generar_link_cotizacion."
        _glp_token = inv.get("access_token") or ""
        url = f"{_base_url()}/my/invoices/{invoice_id}"
        if _glp_token:
            url += f"?access_token={_glp_token}"
        return (f"🔗 Enlace de pago — {inv.get('name')}\n"
                f"Saldo: {_fmt_currency(inv.get('amount_residual',0))}\n{url}") + AVISO_PDF_DESDE_LINK

    @tool
    def enviar_link_pago_whatsapp(invoice_id: int) -> str:
        """Texto con link de pago de una FACTURA emitida (account.move) para WhatsApp.

        SOLO para facturas emitidas — NO para cotizaciones (sale.order).
        Si el cliente quiere pagar una COTIZACION usa generar_link_cotizacion(order_id=...).
        Si confundes order_id con invoice_id enviaras datos de otro cliente.
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            odoo.execute_kw("account.move", "_portal_ensure_token", [[invoice_id]])
        except Exception:
            pass
        recs = odoo.read("account.move", [invoice_id], ["name","amount_residual","access_token"])
        if not recs:
            return f"Factura {invoice_id} no encontrada."
        inv = recs[0]
        _elp_token = inv.get("access_token") or ""
        url = f"{_base_url()}/my/invoices/{invoice_id}"
        if _elp_token:
            url += f"?access_token={_elp_token}"
        return (f"💳 *{inv.get('name')}*\n"
                f"Valor a pagar: {_fmt_currency(inv.get('amount_residual',0))}\n"
                f"🔗 {url}") + AVISO_RESPONDER + AVISO_PDF_DESDE_LINK

    @tool
    def generar_link_cotizacion(order_id: int) -> str:
        """Generar el link del portal para que el cliente revise y pague su cotización.
        USAR cuando pidan "link de pago", "link", "el pago", "cómo pago". El pago
        confirma la orden automáticamente; el bot NO confirma ni factura.
        NUNCA uses confirmar_cotizacion_y_link_pago.
        """
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        _completo, _faltan = _estado_datos_facturacion()
        if not _completo:
            return (
                f"⚠️ NO generes el link todavía — faltan datos de facturación del "
                f"cliente: {_faltan}. Llama consultar_datos_facturacion() para ver "
                f"el detalle completo, pídele SOLO lo que falta en un único mensaje "
                f"corto, y cuando responda llama completar_datos_facturacion con lo "
                f"que haya dado. Si el cliente se niega a darlos, usa "
                f"escalar_a_asesor con motivo 'Cliente no quiere dar datos de "
                f"facturación'. Recién con los datos completos vuelve a llamar "
                f"generar_link_cotizacion."
            )
        try:
            # Garantizar que el access_token exista (órdenes nuevas lo tienen vacío)
            try:
                odoo.execute_kw("sale.order", "_portal_ensure_token", [[order_id]])
            except Exception:
                pass
            orders = odoo.read("sale.order", [order_id],
                               ["name", "amount_total", "access_token", "state"])
            if not orders:
                return f"❌ Cotización ID:{order_id} no encontrada."
            order = orders[0]
            token = order.get("access_token") or ""
            _hay_envio = bool(odoo.search_read(
                "sale.order.line",
                [("order_id", "=", order_id), ("is_delivery", "=", True)],
                ["id"], limit=1))
            # Si _portal_ensure_token no genero el token, escribirlo directamente
            if not token:
                import uuid as _uuid
                token = str(_uuid.uuid4())
                try:
                    odoo.write("sale.order", [order_id], {"access_token": token})
                except Exception:
                    token = ""
            url = f"{_base_url()}/my/orders/{order_id}"
            if token:
                url += f"?access_token={token}"
            return (
                f"💳 *{order['name']}*\n"
                f"Total: {_fmt_currency(order.get('amount_total', 0))}\n"
                f"🔗 {url}"
            ) + ("" if _hay_envio else
                 "\n\n⚠️ OBLIGATORIO en tu mensaje al cliente: este valor NO incluye "
                 "el envío. Dile que si lo quiere a domicilio, te lo indique ANTES de "
                 "pagar. No agregues envío si el cliente no lo pidió.") + AVISO_RESPONDER + AVISO_DESCUENTO_PSE
        except Exception as e:
            logger.exception("generar_link_cotizacion: error")
            return f"❌ Error generando link: {str(e)[:200]}"

    @tool
    def confirmar_cotizacion_y_link_pago(order_id: int) -> str:
        """Confirmar una cotización y generar el link de pago para el cliente.

        USAR cuando el cliente acepta pagar. Confirma la orden → crea factura → retorna link.
        NUNCA uses generar_link_pago ni enviar_link_pago_whatsapp para cotizaciones — usa esta.
        """
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        _completo, _faltan = _estado_datos_facturacion()
        if not _completo:
            return (
                f"⚠️ NO confirmes la orden todavía — faltan datos de facturación del "
                f"cliente: {_faltan}. Llama consultar_datos_facturacion() para ver "
                f"el detalle completo, pídele SOLO lo que falta en un único mensaje "
                f"corto, y cuando responda llama completar_datos_facturacion con lo "
                f"que haya dado. Si el cliente se niega a darlos, usa "
                f"escalar_a_asesor con motivo 'Cliente no quiere dar datos de "
                f"facturación'. Recién con los datos completos vuelve a llamar "
                f"confirmar_cotizacion_y_link_pago."
            )
        try:
            orders = odoo.read("sale.order", [order_id], ["name", "state"])
            if not orders:
                return f"❌ Cotización ID:{order_id} no encontrada."
            order = orders[0]
            order_name = order["name"]

            # Confirmar si sigue en borrador
            if order["state"] in ("draft", "sent"):
                odoo.execute_kw("sale.order", "action_confirm", [[order_id]])

            # Buscar factura existente ligada a esta orden
            existing = odoo.search_read(
                "account.move",
                [("invoice_origin", "=", order_name),
                 ("move_type", "=", "out_invoice"),
                 ("state", "!=", "cancel")],
                ["id", "name", "amount_residual", "state"], limit=1,
            )
            if existing:
                inv_rec = existing[0]
                invoice_id = inv_rec["id"]
                if inv_rec["state"] == "draft":
                    odoo.execute_kw("account.move", "action_post", [[invoice_id]])
            else:
                # Crear factura usando el wizard público (Odoo 19: _create_invoices es privado)
                wizard_id = odoo.create("sale.advance.payment.inv", {
                    "advance_payment_method": "delivered",
                    "sale_order_ids": [[6, 0, [order_id]]],
                })
                odoo.execute_kw("sale.advance.payment.inv", "create_invoices", [[wizard_id]])
                # Buscar la factura recién creada
                new_invs = odoo.search_read(
                    "account.move",
                    [("invoice_origin", "=", order_name),
                     ("move_type", "=", "out_invoice"),
                     ("state", "!=", "cancel")],
                    ["id", "state"], limit=1,
                )
                if not new_invs:
                    return f"❌ No se pudo crear la factura para {order_name}."
                invoice_id = new_invs[0]["id"]
                if new_invs[0]["state"] == "draft":
                    odoo.execute_kw("account.move", "action_post", [[invoice_id]])

            try:
                odoo.execute_kw("account.move", "_portal_ensure_token", [[invoice_id]])
            except Exception:
                pass
            inv_data = odoo.read("account.move", [invoice_id], ["name", "amount_residual", "access_token"])
            if not inv_data:
                return "❌ Error al leer la factura generada."
            inv = inv_data[0]
            _inv_token = inv.get("access_token") or ""
            url = f"{_base_url()}/my/invoices/{invoice_id}"
            if _inv_token:
                url += f"?access_token={_inv_token}"
            # Marcar carrito como confirmado
            try:
                if ch_id:
                    carriots = odoo.search_read(
                        "jpc.whatsapp.bot.carrito",
                        [["channel_id", "=", ch_id], ["sale_order_id", "=", order_id]],
                        ["id"], limit=1,
                    )
                    if carriots:
                        odoo.execute_kw(
                            "jpc.whatsapp.bot.carrito", "write",
                            [[carriots[0]["id"]], {"state": "confirmed"}],
                        )
            except Exception:
                pass
            return (
                f"✅ {order_name} confirmada.\n"
                f"💳 *{inv['name']}*\n"
                f"Valor a pagar: {_fmt_currency(inv.get('amount_residual', 0))}\n"
                f"🔗 {url}"
            )
        except Exception as e:
            logger.exception("confirmar_cotizacion_y_link_pago: error")
            return f"❌ Error al confirmar cotización: {str(e)[:200]}"

    # ── PEDIDOS ───────────────────────────────────────────────────────────

    @tool
    def listar_pedidos_cliente(partner_id: int, limit: int = 5, estado: str = "sale") -> str:
        """Listar pedidos/cotizaciones de un cliente, de la más reciente a la más antigua.
        estado: draft=borradores, sent=enviadas, sale=confirmados, done=entregados, all=todos.
        Incluye el ID interno para agregar_linea_cotizacion o estado_entrega.
        USAR PROACTIVAMENTE con estado="sale" cuando el cliente hable de compra recurrente
        ("lo de siempre", "el pedido habitual", "lo que compramos cada mes") para deducir
        qué necesita sin pedirle la referencia.
        """
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        import datetime as _dt
        estado_filter = {
            "draft": ["draft"],
            "sent": ["sent"],
            "sale": ["sale"],
            "done": ["done"],
            "all": ["draft", "sent", "sale", "done"],
        }.get(estado, ["sale"])
        # child_of sobre la empresa: los pedidos quedan a nombre del commercial_partner_id
        # aunque el LLM pase el id del contacto que escribe
        domain = [
            ("partner_id", "child_of", _commercial_id(partner_id) or partner_id),
            ("state", "in", estado_filter),
        ]
        # Borradores: solo los creados hoy — evitar retomar cotizaciones de dias anteriores
        if estado == "draft":
            _hoy = _dt.datetime.utcnow().strftime("%Y-%m-%d")
            domain.append(("create_date", ">=", _hoy + " 00:00:00"))
        orders = odoo.search_read(
            "sale.order",
            domain,
            ["id","name","date_order","amount_total","state"], limit)
        if not orders:
            return f"No se encontraron pedidos con estado={estado} para este cliente."
        state_map = {"draft":"⏳ Borrador","sent":"Enviada","sale":"Confirmado","done":"Entregado","cancel":"Cancelado"}
        return "\n".join(
            f"📦 {o.get('name')} (ID:{o.get('id')}) | {_fmt_date(str(o.get('date_order','') or ''))} | "
            f"{_fmt_currency(o.get('amount_total',0))} | {state_map.get(o.get('state',''),o.get('state',''))}"
            for o in orders)
    _PICKING_FIELDS_ENTREGA = [
        "name", "state", "scheduled_date", "date_done",
        "x_estado_logistico", "x_entregado_at", "carrier_id", "carrier_tracking_ref",
    ]

    def _carrier_map(picks):
        """delivery.carrier.id -> {'name','in_store'} para los pickings dados.

        in_store distingue 'recoger en tienda' (no hay transportista real,
        el cliente viene por el pedido) de un envío real (ruta propia o
        transportadora tercera)."""
        ids = {p["carrier_id"][0] for p in picks if p.get("carrier_id")}
        if not ids:
            return {}
        carriers = odoo.read("delivery.carrier", list(ids), ["name", "delivery_type", "tracking_url"])
        return {
            c["id"]: {
                "name": c.get("name") or "",
                "in_store": c.get("delivery_type") == "in_store",
                "tracking_url": (c.get("tracking_url") or "").strip(),
            }
            for c in carriers
        }

    def _tracking_link(url: str, guia: str) -> tuple:
        """(url_lista, lleva_guia) a partir del campo 'Enlace de seguimiento'
        (delivery.carrier.tracking_url). ('', False) si no hay nada configurado.

        Odoo documenta el placeholder `<shipmenttrackingnumber>` en ese campo
        (delivery_carrier.py: "Use <shipmenttrackingnumber> as a placeholder in
        your URL"). Se aceptan además otros marcadores comunes por si alguien
        los configuró a mano.

        Si la URL no trae placeholder, se entrega tal cual: es la página de
        rastreo genérica y el cliente debe teclear la guía ahí. `lleva_guia`
        distingue los dos casos para poder decírselo bien.

        Muchas se cargan sin protocolo ('www.x.com/rastreo'); WhatsApp no las
        vuelve enlace tocable, así que se les antepone https://.
        """
        url = (url or "").strip()
        if not url:
            return "", False
        guia = (guia or "").strip()
        lleva = False
        for marcador in ("<shipmenttrackingnumber>", "{tracking}", "{guia}", "{ref}", "%s"):
            if marcador in url:
                url = url.replace(marcador, guia)
                lleva = True
                break
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url.lstrip("/")
        return url, lleva

    def _fmt_estado_envio(pick, carriers, ruta_info=None):
        """(icono, estado, fecha, lineas_extra) para un stock.picking.

        x_estado_logistico == 'entregada' es la confirmación REAL de entrega al
        cliente (etapa logística de jpc_ruta; el booleano x_entregado se eliminó
        el 2026-08-27 y pedirlo a Odoo rompía TODA consulta de estado, caso
        Rituales Universal 2026-09-21) — state=='done' solo
        significa que el picking se validó (mercancía alistada/despachada), NO que
        el cliente ya la recibió. No tratar 'done' como entregado.

        ruta_info (dict de _ruta_info, opcional): si el ÚLTIMO intento de ruta
        quedó 'fallida', la etapa puede seguir en 'entregada' por un bug de datos
        del toggle manual (11 pickings reales confirmados 2026-08-12) — sin
        este chequeo se muestra "✅ Entregado" arriba y "⚠️ Entrega NO
        completada" en la sub-línea de ruta, un mensaje contradictorio para
        el cliente. Con ruta_info disponible, la parada fallida manda.
        """
        carrier = pick.get("carrier_id")
        carrier_id = carrier[0] if isinstance(carrier, list) else carrier
        info = carriers.get(carrier_id, {})
        es_recoge_tienda = info.get("in_store", False)
        ruta_fallida = bool(ruta_info) and ruta_info.get("estado") == "fallida"

        if pick.get("x_estado_logistico") == "entregada" and not ruta_fallida:
            icon, estado = "✅", "Entregado"
            fecha = _fmt_date(str(pick.get("x_entregado_at") or pick.get("date_done") or ""))
        elif pick.get("state") == "done":
            if es_recoge_tienda:
                icon, estado = "🏪", "Listo para recoger en tienda"
            else:
                icon, estado = "🚚", "Despachado (en camino — entrega aún no confirmada)"
            fecha = _fmt_date(str(pick.get("date_done") or pick.get("scheduled_date") or ""))
        else:
            pick_state_map = {"draft": "Borrador", "waiting": "Esperando",
                               "confirmed": "Confirmado", "assigned": "Listo para despachar"}
            icon, estado = "🚚", pick_state_map.get(pick.get("state", ""), pick.get("state", ""))
            fecha = _fmt_date(str(pick.get("scheduled_date") or ""))

        extra = []
        if not es_recoge_tienda and info.get("name"):
            extra.append(f"Transportista: {info['name']}")
        # Con guía de rastreo el envío NO va con nuestros mensajeros sino con una
        # transportadora externa: el cliente rastrea en el sitio de ella, y no hay
        # ETA de ruta ni firma nuestra que ofrecerle.
        guia = (pick.get("carrier_tracking_ref") or "").strip()
        if guia:
            extra.append(f"📦 Envío con transportadora externa | Guía de rastreo: {guia}")
            link, lleva_guia = _tracking_link(info.get("tracking_url", ""), guia)
            if link and lleva_guia:
                extra.append(f"    Link de rastreo directo: {link}")
                extra.append(
                    "    Ese link ya lleva la guía incrustada: dáselo al cliente "
                    "TEXTUALMENTE, tal cual, sin modificarlo ni acortarlo."
                )
            elif link:
                extra.append(f"    Página de rastreo: {link}")
                extra.append(
                    "    Esa página NO lleva la guía incrustada: dale el link Y la "
                    "guía, y aclárale que debe ingresar la guía ahí para ver el estado."
                )
            else:
                extra.append(
                    f"    No hay link de rastreo configurado para {info.get('name') or 'esta transportadora'}. "
                    "Dale la guía y el nombre de la transportadora para que rastree en el sitio de ella. "
                    "NO inventes una URL."
                )
        return icon, estado, fecha, extra

    # ── Módulo de ruta (jpc_ruta): hora real, novedad y firma ────────────────
    # Ventanas horarias por jornada. Salen de 983 entregas reales de 60 días
    # (percentiles 10-90 de la hora de finalización). NO usar eta_plan para
    # prometerle una hora al cliente: sobre 878 entregas, la mediana llega 73
    # min después del plan y solo 1 de cada 3 cae dentro de la hora siguiente.
    _VENTANA_JORNADA = {
        "manana": "entre las 9:00 a. m. y la 1:00 p. m.",
        "tarde": "entre las 12:00 m. y las 5:00 p. m.",
        "todo": "en el transcurso del día",
    }
    _NOVEDAD_LABEL = {
        "cerrado": "el local estaba cerrado",
        "no_recibieron": "no quisieron recibir el pedido",
        "direccion_errada": "la dirección estaba errada",
        "cliente_ausente": "el cliente no se encontraba",
        "sin_dinero": "no tenían el dinero para el pago contra entrega",
        "otro": "hubo una novedad",
    }
    _RUTA_FIELDS = [
        "picking_id", "ruta_id", "sequence", "is_delivered", "estado_parada",
        "novedad", "comentarios", "fecha_hora_finalizacion", "parent_jornada",
        "parent_date", "parent_state",
    ]

    def _hora_local(dt_utc: str) -> str:
        """'2026-07-31 20:36:14' (UTC) -> '3:36 p. m.' (Bogotá, UTC-5 fijo).

        Colombia no tiene horario de verano, así que el offset es constante.
        Se calcula aquí en vez de leer el campo *_display del modelo porque
        ese compute depende del timezone del usuario RPC (bot_agent), que no
        necesariamente es America/Bogota.
        """
        import datetime as _d
        try:
            dt = _d.datetime.strptime(str(dt_utc)[:19], "%Y-%m-%d %H:%M:%S") - _d.timedelta(hours=5)
            h = dt.hour % 12 or 12
            return f"{h}:{dt.minute:02d} {'a. m.' if dt.hour < 12 else 'p. m.'}"
        except Exception:
            return ""

    def _ruta_info(picking_ids: list) -> dict:
        """picking_id -> dict con estado de la parada en la ruta. {} si no aplica."""
        if not picking_ids:
            return {}
        try:
            lineas = odoo.search_read(
                "jpc.ruta.line",
                [("picking_id", "in", list(picking_ids))],
                _RUTA_FIELDS, limit=200, order="id desc",
            ) or []
        except Exception as e:
            logger.warning("_ruta_info: %s", e)
            return {}
        # Contar paradas por ruta para el "parada X de Y"
        ruta_ids = {l["ruta_id"][0] for l in lineas if l.get("ruta_id")}
        totales = {}
        for rid in ruta_ids:
            try:
                totales[rid] = odoo.execute_kw(
                    "jpc.ruta.line", "search_count", [[("ruta_id", "=", rid)]],
                )
            except Exception:
                pass
        # ¿Cuáles de esas paradas tienen firma REAL capturada? El Binary es
        # attachment=True, así que el archivo vive en ir.attachment. Hay que
        # comprobarlo: no todas las entregas quedan firmadas, y anunciarle al
        # modelo una firma inexistente lo lleva a prometérsela al cliente.
        con_firma = set()
        if lineas:
            try:
                atts = odoo.search_read(
                    "ir.attachment",
                    [("res_model", "=", "jpc.ruta.line"),
                     ("res_field", "=", "firma_cliente"),
                     ("res_id", "in", [l["id"] for l in lineas])],
                    ["res_id"], limit=200,
                ) or []
                con_firma = {a["res_id"] for a in atts}
            except Exception as e:
                logger.warning("_ruta_info firmas: %s", e)

        out = {}
        for l in lineas:
            pid = l["picking_id"][0] if l.get("picking_id") else None
            if not pid or pid in out:      # order=id desc -> nos quedamos con la más reciente
                continue
            rid = l["ruta_id"][0] if l.get("ruta_id") else None
            out[pid] = {
                "linea_id": l["id"],
                "tiene_firma": l["id"] in con_firma,
                # is_delivered también queda True en entregas FALLIDAS (bug
                # confirmado en jpc_ruta_fallida_wizard.py, 33 casos reales en
                # BD) — sin el estado_parada != 'fallida' de abajo esto
                # reportaría "✅ Entregado" en una entrega que en realidad no
                # se completó.
                "entregado": bool(l.get("is_delivered")) and (l.get("estado_parada") or "") != "fallida",
                "estado": l.get("estado_parada") or "",
                "novedad": l.get("novedad") or "",
                "comentarios": (l.get("comentarios") or "").strip(),
                "hora_real": _hora_local(l.get("fecha_hora_finalizacion") or ""),
                "jornada": l.get("parent_jornada") or "",
                "fecha_ruta": l.get("parent_date") or "",
                "secuencia": l.get("sequence") or 0,
                "total_paradas": totales.get(rid, 0),
            }
        return out

    def _linea_ruta_texto(info: dict) -> list:
        """Líneas de texto para el agente a partir de la info de ruta."""
        if not info:
            return []
        out = []
        if info["entregado"]:
            if info["hora_real"]:
                out.append(f"🕒 Entregado a las {info['hora_real']} (dato real de la ruta)")
            if info["tiene_firma"]:
                out.append(
                    "📝 Hay firma de recibido: usa enviar_firma_entrega(picking_id=...) "
                    "SOLO si el cliente la pide o dice que no recibió el pedido."
                )
            else:
                out.append(
                    "📝 SIN firma digital de esta entrega — no le ofrezcas ni le prometas "
                    "una prueba de entrega firmada."
                )
        elif info["estado"] == "fallida" or info["novedad"]:
            motivo = _NOVEDAD_LABEL.get(info["novedad"], "hubo una novedad")
            out.append(f"⚠️ Entrega NO completada: {motivo}")
            if info["comentarios"]:
                out.append(f"    Nota del mensajero: {info['comentarios'][:200]}")
        else:
            pos = ""
            if info["secuencia"] and info["total_paradas"]:
                pos = f" (parada {info['secuencia']} de {info['total_paradas']})"
            ventana = _VENTANA_JORNADA.get(info["jornada"], "")
            if ventana:
                out.append(f"🚚 En ruta hoy{pos} — llega aproximadamente {ventana}")
            else:
                out.append(f"🚚 En ruta{pos}")
            out.append(
                "    IMPORTANTE: esa franja es un ESTIMADO de la ruta, no una hora exacta. "
                "Dísela como aproximada; NUNCA prometas una hora puntual."
            )
        return out

    def _texto_pickings(pids: list) -> list:
        """Líneas de texto (icono/estado/fecha, transportadora+guía+link si es
        transportadora externa, o ruta/franja/hora-real/firma si es mensajero
        propio) para los pickings de UN pedido. Compartido entre estado_entrega
        y consultar_estado_pedido_cliente — un solo lugar para mantener esta
        lógica y para que un fix (ej. fallida-vs-entregado) beneficie a ambas
        tools en vez de arreglarse una vez y quedar roto en la otra."""
        if not pids:
            return ["  ⏳ Sin despacho generado aún"]
        lines = []
        picks = odoo.read("stock.picking", pids, _PICKING_FIELDS_ENTREGA)
        active_picks = [p for p in picks if p.get("state") != "cancel"]
        cancelled_picks = [p for p in picks if p.get("state") == "cancel"]
        carriers = _carrier_map(active_picks)
        rutas = _ruta_info([p["id"] for p in active_picks])
        for pick in active_picks:
            icon, estado, fecha, extra = _fmt_estado_envio(pick, carriers, rutas.get(pick["id"]))
            lines.append(
                f"  {icon} {pick.get('name')} (picking_id={pick['id']}) | {estado} | {fecha}"
            )
            for ex in extra:
                lines.append(f"      {ex}")
            # Datos del módulo de ruta (hora real, novedad, firma, posición).
            # Solo aplican a envíos con mensajero propio: si hay guía de
            # rastreo el paquete lo lleva una transportadora externa y no
            # existe parada de ruta ni firma nuestra.
            if not (pick.get("carrier_tracking_ref") or "").strip():
                for rl in _linea_ruta_texto(rutas.get(pick["id"])):
                    lines.append(f"      {rl}")
        if not active_picks and cancelled_picks:
            lines.append("  ⚠️ El despacho fue cancelado pero el pedido sigue activo — puede estar pendiente de reprogramación")
        return lines

    @tool
    def estado_entrega(order_id: int) -> str:
        """Consultar el estado de entrega de un pedido: estado del pedido, de cada envío,
        y si está en ruta la posición y franja horaria aproximada. Si ya se entregó informa
        la hora real y si quedó firma de recibido."""
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        recs = odoo.read("sale.order", [order_id], ["name","state","picking_ids"])
        if not recs:
            return f"Pedido {order_id} no encontrado."
        o = recs[0]
        order_state_map = {"sale":"Confirmado (activo)","done":"Cerrado","cancel":"Cancelado","draft":"Borrador"}
        order_state = order_state_map.get(o.get("state",""), o.get("state",""))
        lines = [f"Pedido: {o.get('name')} — Estado del pedido: {order_state}"]
        lines.extend(_texto_pickings(o.get("picking_ids", [])))
        return "\n".join(lines)


    @tool
    def enviar_firma_entrega(picking_id: int) -> str:
        """Enviar al cliente por WhatsApp la firma que dio al recibir un despacho entregado.
        El picking_id sale de estado_entrega. Usar SOLO si el cliente pide la prueba de
        entrega o dice que no recibió el pedido. Si no hay firma capturada, díselo — no la
        inventes.
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('stock.picking', picking_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        if not ch_id:
            return "Sin canal de WhatsApp activo — no se puede enviar la firma."
        try:
            return odoo.execute_kw(
                "jpc.whatsapp.bot.funciones.negocio",
                "action_enviar_firma_entrega_agente",
                [[]],
                {"picking_id": int(picking_id), "channel_id": ch_id},
            )
        except Exception as e:
            logger.exception("enviar_firma_entrega picking=%s", picking_id)
            return f"No se pudo enviar la firma: {str(e)[:200]}"

    @tool
    def consultar_pedidos_cliente(partner_id: int, limit: int = 5) -> str:
        """Consultar pedidos recientes del cliente con estado de pedido y estado de envío por separado (transportista y guía de rastreo si aplica)."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        orders = odoo.search_read(
            "sale.order",
            [("partner_id", "child_of", _commercial_id(partner_id) or partner_id), ("state", "in", ["sale", "done"])],
            ["name", "date_order", "amount_total", "state", "picking_ids"],
            limit,
        )
        if not orders:
            return "No se encontraron pedidos para este cliente."

        state_map_order = {"sale": "Confirmado (activo)", "done": "Cerrado", "cancel": "Cancelado"}

        lines = []
        for o in orders:
            fecha_pedido = _fmt_date(str(o.get("date_order", "") or ""))
            estado_pedido = state_map_order.get(o.get("state", ""), o.get("state", ""))
            total = _fmt_currency(o.get("amount_total", 0))
            lines.append(f"📦 *{o.get('name')}* — {fecha_pedido} | {total} | Pedido: {estado_pedido}")

            pids = o.get("picking_ids") or []
            if pids:
                picks = odoo.read("stock.picking", pids, _PICKING_FIELDS_ENTREGA)
                active = [p for p in picks if p.get("state") != "cancel"]
                cancelled = [p for p in picks if p.get("state") == "cancel"]
                carriers = _carrier_map(active)
                for pick in active:
                    icon, estado, fecha, extra = _fmt_estado_envio(pick, carriers)
                    lines.append(f"  {icon} Envío {pick.get('name')} | {estado} | {fecha}")
                    for ex in extra:
                        lines.append(f"      {ex}")
                if not active and cancelled:
                    lines.append("  ⚠️ Envío cancelado — pedido activo, despacho pendiente de reprogramación")
            else:
                lines.append("  ⏳ Sin despacho generado aún")

        return "\n".join(lines)


    @tool
    def enviar_factura_pdf_whatsapp(invoice_id: int) -> str:
        """Enviar la copia de una factura en PDF por WhatsApp y correo al cliente.
        USAR SIEMPRE que el cliente pida: "copia de factura", "envíame la factura",
        "necesito mi factura", "me mandas la factura", "factura en PDF".
        Requiere el ID interno obtenido de listar_facturas (el número después de "ID:").
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        if not ch_id:
            return "No hay canal activo para enviar el PDF."
        try:
            result = odoo.execute_kw(
                "jpc.whatsapp.bot.funciones.negocio",
                "action_enviar_factura_pdf_agente",
                [[]],
                {"invoice_id": invoice_id, "channel_id": ch_id},
            )
            return result or "✅ PDF enviado."
        except Exception as e:
            return f"Error enviando PDF: {str(e)}"

    @tool
    def enviar_factura_completa_correo(invoice_id: int, email: str) -> str:
        """Reenviar una factura YA emitida por correo con el paquete legal completo
        (PDF + XML/CUDE aceptado por la DIAN) — el mismo adjunto que se envía al
        validar la factura, no un PDF suelto.

        USAR cuando el cliente pida la factura "completa", "con el XML", "la
        electrónica", o la pida a un correo específico de facturación (puede ser
        distinto al registrado). NO uses enviar_factura_pdf_whatsapp para esto —
        esa solo manda un PDF por WhatsApp, sin XML.
        Requiere el ID interno obtenido de listar_facturas (el número después de "ID:").
        """
        if _MODO_CLIENTE and not _es_doc_del_cliente('account.move', invoice_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            result = odoo.execute_kw(
                "account.move", "jwb_enviar_factura_completa_correo",
                [[invoice_id], email],
                # Con el chat, Odoo comprueba también que la factura sea del cliente.
                {"channel_id": ch_id} if ch_id else None,
            )
        except Exception as e:
            return f"Error enviando la factura: {str(e)[:200]}"

        if not result or not result.get("ok"):
            return f"❌ {(result or {}).get('error', 'No se pudo enviar la factura.')}"

        return (
            f"✅ Factura {result['factura']} enviada a {result['email']} "
            f"con el PDF y el XML/CUDE de la DIAN.\n"
            "⚠️ SIGUIENTE PASO: dile al cliente que ya la enviaste a ese correo y "
            "PREGÚNTALE si le llegó (que revise también spam). NO escales a un asesor "
            "por esto: solo si el cliente responde que NO le llegó o que el correo es "
            "otro, corrige el correo y reenvía; escala únicamente si tras reenviar "
            "sigue sin llegarle."
        )

    # ── TICKETS / SOPORTE ─────────────────────────────────────────────────

    @tool
    def listar_tickets_cliente(partner_id: int, limit: int = 5) -> str:
        """Listar los tickets de soporte de un cliente."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        try:
            tickets = odoo.search_read(
                "helpdesk.ticket", [("partner_id","=",partner_id)],
                ["name","create_date","stage_id"], limit)
        except Exception:
            return "El módulo de helpdesk no está disponible."
        if not tickets:
            return "No se encontraron tickets para este cliente."
        return "\n".join(
            f"🎫 {t.get('name')} | {_fmt_date(str(t.get('create_date',''))[:10])} | "
            f"Estado:{_m2o(t.get('stage_id'))}"
            for t in tickets)

    @tool
    def crear_ticket_garantia(partner_id: int, asunto: str, descripcion: str = "") -> str:
        """Crear un ticket de soporte o garantía para un cliente."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        try:
            ticket_id = odoo.create("helpdesk.ticket", {
                "name": asunto, "partner_id": partner_id, "description": descripcion})
            return f"✅ Ticket creado — ID:{ticket_id} | {asunto}"
        except Exception as e:
            return f"Error creando ticket: {str(e)}"

    @tool
    def obtener_ticket(ticket_id: int) -> str:
        """Obtener detalles de un ticket de soporte por su ID."""
        if _MODO_CLIENTE and not _es_doc_del_cliente('helpdesk.ticket', ticket_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            recs = odoo.read("helpdesk.ticket", [ticket_id],
                             ["name","partner_id","stage_id","description","create_date"])
            if not recs:
                return f"Ticket {ticket_id} no encontrado."
            t = recs[0]
            return (f"Ticket: {t.get('name')}\nCliente: {_m2o(t.get('partner_id'))}\n"
                    f"Estado: {_m2o(t.get('stage_id'))}\n"
                    f"Fecha: {_fmt_date(str(t.get('create_date',''))[:10])}\n"
                    f"Descripción: {t.get('description','N/A')}")
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def actualizar_ticket(ticket_id: int, nota: str = "") -> str:
        """Agregar una nota interna a un ticket de soporte."""
        if _MODO_CLIENTE and not _es_doc_del_cliente('helpdesk.ticket', ticket_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            if nota:
                odoo.execute_kw("helpdesk.ticket", "message_post", [[ticket_id]],
                                {"body": nota, "message_type": "comment",
                                 "subtype_xmlid": "mail.mt_note"})
            return f"✅ Ticket {ticket_id} actualizado."
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def verificar_garantia(partner_id: int, product_name: str = "") -> str:
        """Verificar si un cliente tiene tickets de garantía activos."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        try:
            domain = [("partner_id","=",partner_id)]
            if product_name:
                domain.append(("name","ilike",product_name))
            tickets = odoo.search_read("helpdesk.ticket", domain, ["name","stage_id"], 5)
            if not tickets:
                return "No se encontraron garantías activas."
            return "\n".join(f"🎫 {t.get('name')} | {_m2o(t.get('stage_id'))}" for t in tickets)
        except Exception as e:
            return f"Helpdesk no disponible: {str(e)}"

    @tool
    def registrar_solucion(ticket_id: int, solucion: str) -> str:
        """Registrar la solución aplicada a un ticket de soporte."""
        if _MODO_CLIENTE and not _es_doc_del_cliente('helpdesk.ticket', ticket_id):  # seguridad
            return _NO_ES_DEL_CLIENTE
        try:
            odoo.execute_kw("helpdesk.ticket", "message_post", [[ticket_id]],
                            {"body": f"✅ Solución: {solucion}", "message_type": "comment",
                             "subtype_xmlid": "mail.mt_note"})
            return f"✅ Solución registrada en ticket {ticket_id}."
        except Exception as e:
            return f"Error: {str(e)}"

    # ── CARTERA ───────────────────────────────────────────────────────────

    @tool
    def registrar_pago(partner_id: int, amount: float, invoice_id: int = 0, nota: str = "") -> str:
        """Anotar un pago de cliente (requiere confirmación posterior en Odoo)."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        if _MODO_CLIENTE and invoice_id and not _es_doc_del_cliente('account.move', invoice_id):
            return _NO_ES_DEL_CLIENTE
        msg = f"💰 Pago anotado: {_fmt_currency(amount)}"
        if nota: msg += f" — {nota}"
        if invoice_id: msg += f" (factura ID:{invoice_id})"
        try:
            odoo.execute_kw("res.partner", "message_post", [[partner_id]],
                            {"body": msg, "message_type": "comment"})
        except Exception:
            pass
        return f"✅ {msg}\n⚠️ Requiere confirmación en Odoo."

    @tool
    def listar_pagos(partner_id: int, limit: int = 5) -> str:
        """Listar los pagos recientes de un cliente."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        pays = odoo.search_read(
            "account.payment",
            [("partner_id","=",partner_id),("payment_type","=","inbound")],
            ["name","date","amount","state"], limit)
        if not pays:
            return "No se encontraron pagos para este cliente."
        state_map = {"draft":"Borrador","posted":"Confirmado","cancel":"Cancelado"}
        return "\n".join(
            f"💰 {p.get('name')} | {_fmt_date(str(p.get('date','') or ''))} | "
            f"{_fmt_currency(p.get('amount',0))} | {state_map.get(p.get('state',''),p.get('state',''))}"
            for p in pays)

    @tool
    def enviar_estado_cuenta_whatsapp(partner_id: int) -> str:
        """Generar el texto del estado de cuenta para enviar por WhatsApp. Cada línea
        ya trae la marca "⚠️ VENCIDA" cuando corresponde — es un cálculo exacto por
        fecha, NO la recalcules ni la infieras tú (ej. asumiendo que solo la más
        antigua está vencida): repite tal cual el texto que devuelve esta tool."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        from datetime import date as _date

        invs = odoo.search_read(
            "account.move",
            [("partner_id","child_of",_commercial_id(partner_id) or partner_id),("move_type","=","out_invoice"),
             ("payment_state","in",["not_paid","partial"])],
            ["name","invoice_date_due","amount_residual"], 10)
        if not invs:
            return "✅ El cliente no tiene saldo pendiente." + AVISO_RESPONDER

        invs.sort(key=lambda i: i.get("invoice_date_due") or "")
        hoy = _date.today()
        total = sum(i.get("amount_residual",0) for i in invs)
        total_vencido = 0.0
        recs = odoo.read("res.partner", [partner_id], ["name"])
        pname = recs[0]["name"] if recs else "Cliente"

        detalle = []
        for inv in invs:
            due_str = str(inv.get("invoice_date_due","") or "")
            vencida = False
            if due_str:
                try:
                    vencida = _date.fromisoformat(due_str[:10]) < hoy
                except ValueError:
                    pass
            if vencida:
                total_vencido += inv.get("amount_residual",0)
            marca = " ⚠️ VENCIDA" if vencida else ""
            detalle.append(f"  • {inv.get('name')} | Vence:{_fmt_date(due_str)} | "
                            f"{_fmt_currency(inv.get('amount_residual',0))}{marca}")

        lines = [f"📊 *Estado de cuenta — {pname}*",
                 f"Saldo total: *{_fmt_currency(total)}*"]
        if total_vencido:
            lines.append(f"⚠️ Saldo vencido: *{_fmt_currency(total_vencido)}*")
        lines.append("")
        return "\n".join(lines + detalle) + AVISO_RESPONDER

    @tool
    def crear_acuerdo_pago(partner_id: int, plan_descripcion: str) -> str:
        """Registrar un acuerdo de pago con un cliente."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        msg = f"🤝 Acuerdo de pago: {plan_descripcion}"
        try:
            odoo.execute_kw("res.partner", "message_post", [[partner_id]],
                            {"body": msg, "message_type": "comment"})
        except Exception:
            pass
        return f"✅ {msg}"

    # ── WHATSAPP / ESCALACIÓN ─────────────────────────────────────────────

    @tool
    def escalar_a_asesor(motivo: str, resumen: str = "") -> str:
        """Transfiere la conversación a un asesor humano y detiene las respuestas del bot.

        USAR cuando: el cliente expresa molestia o reclamo formal, pide descuento especial /
        negociación / crédito, o no puedes resolver con tus herramientas.

        Si SOLO pide "un asesor" sin decir para qué: pregúntale UNA vez qué necesita antes de
        escalar (ver el bloque "Cuando el cliente PIDE UN ASESOR" del prompt) — la mitad de esos
        casos los resuelves tú en un mensaje. Si ya se lo preguntaste, o muestra molestia o prisa,
        escala sin insistir.

        Antes de llamar: envía UN mensaje cálido genérico ("Un asesor de nuestro equipo te
        escribirá pronto. 🙏") — sin nombre de asesor ni hora prometida. Después de llamar,
        no respondas nada más: el asesor toma el control.

        motivo: razón específica.
        resumen: OBLIGATORIO — el caso explicado para que el asesor lo atienda SIN leerse la
        conversación entera: qué buscaba el cliente, qué le mostraste, en qué punto quedó el
        pedido (nº de cotización y total si hay) y qué pidió textualmente. Un resumen como
        "el cliente solicita atención de un asesor" no le sirve de nada a quien recibe el caso.
        """
        if ch_id and _RE_MOTIVO_PRODUCTO.search(motivo or ""):
            # Lo que no manejamos no se escala (bots sin tareas al asesor, o si MIA escala en vez de dejar tarea).
            try:
                _nm = odoo.execute_kw("discuss.channel", "jwb_no_manejamos", [[ch_id], motivo])
            except Exception as _e:
                logger.warning("escalar_a_asesor: no se pudo consultar lo que no manejamos canal=%s: %s", ch_id, _e)
                _nm = None
            if isinstance(_nm, dict) and _nm.get("ok"):
                return _respuesta_no_manejamos(_nm)
        if ch_id:
            _esc_at = datetime.now(timezone.utc).isoformat()
            _merge_bot_context({"v3_escalate": True, "v3_escalate_motivo": motivo, "v3_escalate_at": _esc_at})
            try:
                partes = ["🤖 Bot escaló la conversación"]
                if motivo:
                    partes.append("Motivo: " + motivo)
                if resumen:
                    partes.append("Contexto: " + resumen)
                # En qué paso quedó el pedido. Va SIEMPRE, no depende de que el
                # agente se acuerde de contarlo: es el dato que le dice al
                # asesor qué falta para cerrar (dirección, método de pago,
                # informar el total...) sin releerse la conversación.
                try:
                    _pend = odoo.execute_kw(
                        "jpc.whatsapp.bot.carrito", "jwb_pendientes_del_canal", [ch_id])
                    if _pend:
                        partes.append("Falta en el pedido: " + _pend)
                except Exception:
                    logger.debug("escalar_a_asesor: sin checklist para canal=%s", ch_id)
                odoo.execute_kw(
                    "discuss.channel", "jwb_postear_nota_interna",
                    [[ch_id], " — ".join(partes)],
                )
            except Exception as _e:
                logger.warning("escalar_a_asesor: no pudo postear nota canal=%s: %s", ch_id, _e)
        return "ESCALADO_OK: asesor humano tomara el control. No respondas mas mensajes."

    def _respuesta_no_manejamos(res):
        """Lo pidió algo de «Lo que no manejamos» (Odoo › WhatsApp Bot › Configuración): no hay tarea ni asesor.
        Caso Grand Prix Mensajero (canal 6347, 2026-12-17): limpiador para celulares prometido a un asesor."""
        _resp = (res.get("respuesta") or "").strip()
        return (
            f"🚫 NO se pasó al asesor: eso NO lo manejamos (grupo «{res.get('grupo') or ''}»). Díselo al cliente "
            "con amabilidad y en pocas palabras"
            + (f", con esta idea: «{_resp}»" if _resp else "")
            + ". De ESO no digas que un asesor lo revisa ni que lo consultas con proveedores, y no lo escales. Si en "
              "el mismo pedido venía otro producto que SÍ es de nuestra línea (tóner, tinta, cartucho, impresora, "
              "papel o repuesto) y tampoco lo encontraste, vuelve a llamar la herramienta SOLO con ese otro producto "
              "en el motivo. Si no, ofrécele ayuda con tóner, tinta o cartuchos para su impresora."
        )

    @tool
    def registrar_solicitud_asesor(categoria: str, motivo: str, detalle: str = "") -> str:
        """Deja una TAREA a un asesor y TÚ SIGUES atendiendo (no pausa ni transfiere el chat).

        Úsala en vez de escalar_a_asesor para: 'producto' (referencia, repuesto o impresora que no
        está en el catálogo), 'entrega' (horario, día, portería u observación para el mensajero;
        guía de transportadora que aún no aparece en el pedido),
        'servicio' (técnico, mantenimiento o visita; antes pide equipo, falla, dirección y horario)
        'contacto' (correo o dato de cartera/contabilidad, o certificados que el cliente envía) y
        'otro' (p. ej. cotización en PDF por correo). NO la uses con reclamos, garantías, pagos, cancelaciones,
        descuentos ni clientes molestos: eso es escalar_a_asesor.

        categoria: producto | entrega | servicio | contacto | otro. motivo: una línea concreta.
        detalle: todo lo que el asesor necesita para resolverlo sin releer el chat.
        """
        if not _solicitudes:
            return "No disponible en este bot: usa escalar_a_asesor."
        try:
            res = odoo.execute_kw(
                "discuss.channel", "jwb_registrar_solicitud", [[ch_id], categoria, motivo, detalle])
        except Exception as e:
            logger.warning("registrar_solicitud_asesor canal=%s: %s", ch_id, e)
            res = None
        if not res or not res.get("ok"):
            return "❌ No se pudo registrar la tarea: usa escalar_a_asesor con el mismo motivo."
        if res.get("no_manejamos"):
            return _respuesta_no_manejamos(res)
        return (
            ("✅ Tarea registrada para el asesor." if res.get("creada") else
             "ℹ️ Esa misma tarea ya estaba registrada y sigue pendiente.")
            + " El cliente todavía NO sabe nada: díselo tú en tu respuesta (que un asesor lo revisa y le "
              "escribe por este mismo chat, sin prometer hora ni confirmar que se puede) y sigue "
              "atendiéndolo. No llames escalar_a_asesor por esto."
        )

    @tool
    def facturar_a_otra_empresa(empresa: str, para: str = "actual") -> str:
        """El cliente quiere el pedido o la factura a nombre de OTRA empresa (miembro o principal de la suya),
        o volver a la propia. empresa: el nombre o NIT que dijo el cliente. para: 'actual' = el pedido que
        tiene abierto o acaba de confirmar (por defecto); 'nuevo' = un pedido que aún no empieza.

        Pasa la cotización abierta sin cambiar precios. Úsala ANTES de confirmar. Si ya está confirmada o
        facturada, o la empresa no está relacionada, deja la tarea al asesor: sigue lo que diga la respuesta.
        NO uses completar_datos_facturacion para esto.
        """
        if not ch_id:
            return "Sin canal activo, no se puede cambiar la empresa."
        try:
            res = odoo.execute_kw("discuss.channel", "jwb_facturar_a_empresa", [[ch_id], empresa, para])
        except Exception as e:
            logger.warning("facturar_a_otra_empresa canal=%s: %s", ch_id, e)
            return ("❌ No se pudo cambiar la empresa. NO confirmes el pedido y usa escalar_a_asesor con el motivo "
                    "'Facturar a otra empresa'.")
        if "empresa_id" in res:
            _empresa_uso["id"] = int(res.get("empresa_id") or 0)
        if res.get("ok"):
            _empresa_uso["elegir"] = False
        return (res.get("mensaje") or "") + "\nEl cliente todavía NO sabe nada: cuéntaselo tú en tu respuesta."

    @tool
    def limpiar_carrito() -> str:
        """Limpiar el carrito de estado (producto y cotización pendiente).
        Usar cuando el cliente empieza una consulta completamente nueva o cancela el pedido actual."""
        if ch_id:
            try:
                carriots = odoo.search_read(
                    "jpc.whatsapp.bot.carrito",
                    [["channel_id", "=", ch_id], ["state", "in", ["open", "quoted"]]],
                    ["id"], limit=5,
                )
                for c in carriots:
                    odoo.execute_kw(
                        "jpc.whatsapp.bot.carrito", "write",
                        [[c["id"]], {"state": "cancelled"}],
                    )
            except Exception as e:
                logger.warning("limpiar_carrito: %s", e)
        return "🗑️ Carrito limpiado. Puedes empezar una nueva consulta."

    # ── CARRITO ───────────────────────────────────────────────────────────

    @tool
    def ver_carrito() -> str:
        """Ver el estado actual del carrito de compras: productos buscados, precios mostrados y líneas cotizadas.
        Llama esta herramienta cuando necesites saber qué productos ya están en el carrito antes de actuar."""
        if not ch_id:
            return "No hay canal activo."
        try:
            carriots = odoo.search_read(
                "jpc.whatsapp.bot.carrito",
                [["channel_id", "=", ch_id], ["state", "in", ["open", "quoted"]]],
                ["id", "name", "sale_order_id", "line_ids"], limit=1,
            )
            if not carriots:
                return "No hay carrito activo. El cliente no ha buscado productos aún."
            c = carriots[0]
            if not c.get("line_ids"):
                return f"Carrito {c['name']} vacío."
            lines = odoo.read(
                "jpc.whatsapp.bot.carrito.linea", c["line_ids"],
                ["product_id", "product_name", "search_term", "qty_solicitada",
                 "tarjeta_mostrada", "precio_mostrado", "precio_unit", "precio_total",
                 "seleccionado_cotizar", "sale_order_line_id"],
            )
            sale_ref = c.get("sale_order_id")
            result = [f"🛒 Carrito: {c['name']}"]
            if sale_ref:
                oid = sale_ref[0] if isinstance(sale_ref, list) else sale_ref
                result.append(f"Cotización: order_id={oid}")
            result.append("")
            for line in lines:
                pid = line["product_id"][0] if isinstance(line["product_id"], list) else line.get("product_id")
                pname = line.get("product_name") or (
                    line["product_id"][1] if isinstance(line["product_id"], list) else "")
                qty = line.get("qty_solicitada", 0)
                tarjeta = "✅" if line.get("tarjeta_mostrada") else "⬜"
                precio_ok = line.get("precio_mostrado", False)
                total = line.get("precio_total", 0)
                precio_str = f"✅ ${total:,.0f}" if precio_ok else "⚠️PENDIENTE"
                cotizado = "✅" if line.get("sale_order_line_id") else "⬜"
                result.append(
                    f"  • ID:{pid} {pname} | qty={qty:.0f}"
                    f" | tarjeta:{tarjeta} | precio:{precio_str} | cotizado:{cotizado}"
                )
            needs = [l for l in lines if not l.get("precio_mostrado") and not l.get("sale_order_line_id")]
            if needs:
                result.append(f"\n⚠️ Pendiente mostrar precio: {', '.join(l.get('product_name','') for l in needs)}")
            return "\n".join(result)
        except Exception as e:
            return f"Error leyendo carrito: {str(e)[:200]}"

    @tool
    def seleccionar_linea_carrito(product_id: int) -> str:
        """Marcar UN producto del carrito para cotizar (deselecciona los demás).
        USAR cuando el cliente elige uno de varios mostrados. Para cotizar TODOS,
        usa directamente crear_cotizacion_desde_carrito sin llamar esta.
        """
        carrito_id = _get_carrito_id()
        if not carrito_id:
            return "No hay carrito activo."
        try:
            lines = odoo.search_read(
                "jpc.whatsapp.bot.carrito.linea",
                [["carrito_id", "=", carrito_id]],
                ["id", "product_id", "product_name"],
            )
            selected_name = None
            for line in lines:
                pid = line["product_id"][0] if isinstance(line["product_id"], list) else line.get("product_id")
                is_sel = (pid == product_id)
                odoo.execute_kw(
                    "jpc.whatsapp.bot.carrito.linea", "write",
                    [[line["id"]], {"seleccionado_cotizar": is_sel}],
                )
                if is_sel:
                    selected_name = line.get("product_name", f"ID:{product_id}")
            if selected_name:
                return f"✅ Seleccionado para cotizar: {selected_name}"
            return f"⚠️ Producto {product_id} no encontrado en el carrito."
        except Exception as e:
            logger.warning("seleccionar_linea_carrito product=%s: %s", product_id, e)
            return f"Error: {e}"

    @tool
    def crear_cotizacion_desde_carrito(partner_id: int) -> str:
        """Crear una cotización con TODOS los productos del carrito que tienen precio mostrado y están seleccionados.
        Usar cuando el cliente confirma que quiere cotizar todos los ítems del carrito.
        Más eficiente que llamar crear_cotizacion + agregar_linea_cotizacion línea por línea."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        if not ch_id:
            return "No hay canal activo."
        try:
            carriots = odoo.search_read(
                "jpc.whatsapp.bot.carrito",
                [["channel_id", "=", ch_id], ["state", "in", ["open", "quoted"]]],
                ["id", "name", "sale_order_id", "line_ids"], limit=1,
            )
            if not carriots:
                return "No hay carrito activo. Busca los productos primero."
            c = carriots[0]
            if not c.get("line_ids"):
                return "El carrito está vacío."
            lines = odoo.read(
                "jpc.whatsapp.bot.carrito.linea", c["line_ids"],
                ["id", "product_id", "product_name", "qty_solicitada",
                 "precio_mostrado", "seleccionado_cotizar", "sale_order_line_id"],
            )
            to_quote = [
                l for l in lines
                if l.get("seleccionado_cotizar") and not l.get("sale_order_line_id")
            ]
            if not to_quote:
                return "Todos los productos ya están cotizados o ninguno está seleccionado."

            # Obtener o crear la cotización
            sale_ref = c.get("sale_order_id")
            order_id = (sale_ref[0] if isinstance(sale_ref, list) else sale_ref) if sale_ref else None
            if not order_id:
                if _empresa_uso["elegir"]:
                    return _FALTA_EMPRESA
                _eff_partner = _cliente_del_pedido(partner_id)
                order_id = odoo.create("sale.order", {
                    "partner_id": _eff_partner,
                    "state": "draft",
                    "payment_method_id": 215,
                    **({"pricelist_id": _bot_pricelist_id} if _bot_pricelist_id else {}),
                    # Igual que crear_cotizacion: el almacén es config del bot.
                    **({"warehouse_id": _warehouse_id} if _warehouse_id else {}),
                })
            orders = odoo.read("sale.order", [order_id], ["name", "amount_total"])
            order_name = orders[0]["name"] if orders else str(order_id)

            added = []
            agotados = []
            for line in to_quote:
                pid = line["product_id"][0] if isinstance(line["product_id"], list) else line["product_id"]
                pname = line.get("product_name", "")
                qty = line.get("qty_solicitada") or 1.0
                _stock_error = _verificar_stock_o_sugerir(pid, qty)
                if _stock_error:
                    agotados.append(_stock_error)
                    continue
                sol_id = odoo.create("sale.order.line", {
                    "order_id": order_id,
                    "product_id": pid,
                    "product_uom_qty": qty,
                })
                sol_data = odoo.read("sale.order.line", [sol_id], ["price_total"])
                price_total = sol_data[0]["price_total"] if sol_data else 0
                odoo.execute_kw(
                    "jpc.whatsapp.bot.carrito.linea", "write",
                    [[line["id"]], {"sale_order_line_id": sol_id, "qty_solicitada": qty}],
                )
                added.append(f"  • {pname} × {qty:.0f} = {_fmt_currency(price_total)}")

            if not added:
                return "\n\n".join(agotados) if agotados else "No se pudo agregar ningún producto."

            odoo.execute_kw(
                "jpc.whatsapp.bot.carrito", "write",
                [[c["id"]], {"sale_order_id": order_id, "state": "quoted"}],
            )
            order_upd = odoo.read("sale.order", [order_id], ["name", "amount_total"])
            total = order_upd[0]["amount_total"] if order_upd else 0
            result = [f"✅ {order_name} (ID:{order_id})"]
            result.extend(added)
            result.append(f"Total: {_fmt_currency(total)} (IVA incluido)")
            if agotados:
                result.append("")
                result.extend(agotados)
            return "\n".join(result)
        except Exception as e:
            logger.exception("crear_cotizacion_desde_carrito: error")
            return f"❌ Error: {str(e)[:200]}"

    # ── GENÉRICOS ─────────────────────────────────────────────────────────

    @tool
    def search_contacts(name: str = "", email: str = "", limit: int = 10) -> str:
        """Buscar contactos en Odoo por nombre o email."""
        domain = []
        if name: domain.append(("name","ilike",name))
        if email: domain.append(("email","ilike",email))
        partners = odoo.search_read("res.partner", domain,
                                    ["name","email","phone","id"], limit)
        if _MODO_CLIENTE and partners:  # seguridad: igual que buscar_cliente
            _ok = set(_ids_del_cliente("res.partner", [p["id"] for p in partners]))
            partners = [p for p in partners if p["id"] in _ok]
        if not partners:
            return "No se encontraron contactos."
        return "\n".join(
            f"ID:{p['id']} | {p.get('name')} | {p.get('email')} | {p.get('phone')}"
            for p in partners)

    @tool
    def search_odoo_model(model: str, domain_json: str = "[]",
                          fields_json: str = "[]", limit: int = 20) -> str:
        """Buscar registros en cualquier modelo de Odoo (herramienta genérica).
        domain_json: '[["field","op","val"]]'. fields_json: '["field1","field2"]'."""
        domain = json.loads(domain_json)
        fields = json.loads(fields_json)
        records = odoo.search_read(model, domain, fields or None, limit)
        if not records:
            return "No se encontraron registros."
        return json.dumps(records, ensure_ascii=False, default=str)


    @tool
    def buscar_producto_ficha(query: str) -> str:
        """Busca un producto sin enviar tarjeta. Usa cuando el cliente ya dio la cantidad.
        Reutiliza _buscar_producto_core para tokenizar igual que buscar_producto_cotizacion."""
        if not query.strip():
            return "Por favor proporciona un término de búsqueda."
        if _aclarar_230(query):
            return _aclarar_230(query)

        # Reutilizar la misma lógica de búsqueda tokenizada
        prods, ids, ref, busqueda_tipo = _buscar_producto_core(query)
        if not prods and busqueda_tipo.startswith('repuesto_no_encontrado'):
            return _msg_repuesto_no_encontrado(busqueda_tipo, query, _instruccion_producto_no_disponible)

        template_ids = []
        if prods:
            tmpl_ids_set = set()
            for p in prods:
                tmpl_raw = p.get("product_tmpl_id")
                tid = tmpl_raw[0] if isinstance(tmpl_raw, (list, tuple)) else tmpl_raw
                if tid:
                    tmpl_ids_set.add(int(tid))
            template_ids = list(tmpl_ids_set)

        if not template_ids:
            return (
                f"No se encontró el producto '{query}' en nuestra base de datos.\n"
                + _instruccion_producto_no_disponible(
                    'no_existe', query,
                    default_mensaje=(
                        "No encuentro esta referencia en nuestro catálogo actualmente, "
                        "pero no te preocupes 😊 Voy a transferir tu conversación a uno de "
                        "nuestros asesores para que consulte la disponibilidad con "
                        "nuestros proveedores locales y pueda prepararte una cotización "
                        "ajustada a lo que necesitas."
                    ),
                    default_escalar=True,
                    motivo_escalar=f"Producto no encontrado en catálogo: {query}",
                )
            )

        # 3. Obtener datos de los productos encontrados
        try:
            templates = odoo.search_read(
                'product.template',
                [['id', 'in', template_ids]],
                ['id', 'name', 'default_code'],
                limit=3
            )
        except Exception as e:
            return f"Error consultando productos: {e}"

        result_parts = []
        for tmpl in templates:
            tmpl_id = tmpl['id']
            lines = []
            lines.append(f"Producto: {tmpl['name']}")
            # Obtener product.product ID (necesario para agregar_linea_cotizacion)
            try:
                prods_pp = odoo.search_read(
                    'product.product',
                    [['product_tmpl_id', '=', tmpl_id], ['active', '=', True]],
                    ['id'], limit=1,
                )
                if prods_pp:
                    lines.append(f"PRODUCT_ID:{prods_pp[0]['id']}")
            except Exception as _e:
                logger.warning("buscar_producto_ficha product.product: %s", _e)
            if tmpl.get('default_code'):
                lines.append(f"Referencia: {tmpl['default_code']}")
            # No exponer precio base — el precio real viene de obtener_precio(product_id, partner_id)

            # Obtener atributos relevantes
            try:
                attr_lines = odoo.search_read(
                    'product.template.attribute.line',
                    [['product_tmpl_id', '=', tmpl_id]],
                    ['attribute_id', 'product_template_value_ids'],
                    limit=30
                )
                attrs = {}
                for al in attr_lines:
                    attr_name = al['attribute_id'][1] if isinstance(al['attribute_id'], list) else str(al['attribute_id'])
                    val_ids = al.get('product_template_value_ids') or []
                    if val_ids:
                        vals = odoo.search_read(
                            'product.template.attribute.value',
                            [['id', 'in', val_ids]],
                            ['name'], limit=20
                        )
                        attrs[attr_name] = ', '.join(v['name'] for v in vals)

                for key in ['Modelo', 'Rendimiento', 'Color', 'Chip', 'Impresoras Compatibles',
                            'Tipo Impresión', 'Fabricante', 'Marca Compatible']:
                    if key in attrs:
                        lines.append(f"{key}: {attrs[key]}")
            except Exception as e:
                logger.warning("buscar_producto_ficha attrs: %s", e)

            result_parts.append("\n".join(lines))

        return "\n\n---\n\n".join(result_parts)

    @tool
    def web_search(query: str, max_results: int = 5) -> str:
        """Busca información técnica en internet. Retorna datos CON advertencia de verificación y URL fuente."""
        import requests as _req
        import re
        WARN = 'ADVERTENCIA: datos de internet no verificados. Confirmar con fuente oficial antes de informar al cliente.\n'
        try:
            resp = _req.get(
                'https://api.duckduckgo.com/',
                params={'q': query, 'format': 'json', 'no_redirect': '1', 'no_html': '1', 'skip_disambig': '1'},
                timeout=10, headers={'User-Agent': 'Mozilla/5.0'}
            )
            data = resp.json()
            results = []
            abstract_url = data.get('AbstractURL', '')
            if data.get('AbstractText'):
                src = f' (fuente: {abstract_url})' if abstract_url else ''
                results.append(f'Resumen: {data["AbstractText"]}{src}')
            for topic in (data.get('RelatedTopics') or [])[:max_results]:
                if isinstance(topic, dict) and topic.get('Text'):
                    url = topic.get('FirstURL', '')
                    results.append(f'- {topic["Text"]}' + (f' [{url}]' if url else ''))
            if results:
                return WARN + '\n'.join(results)
            html_resp = _req.get(
                'https://html.duckduckgo.com/html/', params={'q': query},
                headers={'User-Agent': 'Mozilla/5.0 (compatible; JPC-Agent/1.0)'}, timeout=15
            )
            snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', html_resp.text, re.DOTALL)
            clean = [re.sub(r'<[^>]+>', '', s).strip() for s in snippets[:max_results] if s.strip()]
            if clean:
                return WARN + '\n'.join(f'- {t}' for t in clean if t)
            return 'No se encontraron resultados en internet.'
        except Exception as e:
            return f'Error en búsqueda web: {e}'


    @tool
    def consultar_estado_pedido_cliente(partner_id: int) -> str:
        """Consulta el estado completo del último pedido activo del cliente: si está
        facturado, alistado, en ruta (con franja horaria aproximada, nunca hora exacta)
        o entregado (con hora real si es mensajero propio). Si fue por transportadora
        externa da el nombre, la guía y el link de rastreo. Usar cuando el cliente
        pregunte por su pedido, domicilio, entrega o envío sin dar un número de orden
        puntual — si ya tienes un order_id específico usa estado_entrega(order_id)."""
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        try:
            orders = odoo.search_read(
                "sale.order",
                [("partner_id", "child_of", _commercial_id(partner_id) or partner_id), ("state", "in", ["sale", "done"])],
                ["name", "state", "invoice_status", "date_order", "picking_ids"],
                limit=1,
                order="date_order desc",
            )
            if not orders:
                return "No encontré pedidos activos para este cliente."

            order = orders[0]
            name = order["name"]
            # Facturación: nivel simple (invoiced vs pendiente), igual convención
            # que jpc_custom. El detalle de envío/entrega viene del helper
            # compartido con estado_entrega — ahí vive la regla de nunca
            # prometer hora exacta, y la distinción correcta despachado-vs-
            # entregado (x_estado_logistico, no solo picking state=='done'). Ver
            # project_entregas_ruta_rastreo.md — "marcamos como entregado" en
            # cuanto se le entrega a la transportadora fue el bug de fondo que
            # esta reescritura corrige (reemplaza el parche puntual del caso
            # LUIS del 2026-08-12, que usaba delivery_status=='full').
            invoice_status = order.get("invoice_status") or ""
            factura_line = "Facturado ✅" if invoice_status == "invoiced" else "Pendiente de facturar"

            lines = [f"Pedido: {name} — {factura_line}"]
            lines.extend(_texto_pickings(order.get("picking_ids", [])))
            return "\n".join(lines)

        except Exception as e:
            logger.error("consultar_estado_pedido_cliente: %s", e)
            return "No pude consultar el estado del pedido en este momento. Comunícate con tu asesor."


    @tool
    def calcular_envio_orden(order_id: int) -> str:
        """Calcular el costo de envio para una orden SIN aplicarlo todavia.
        Usar para mostrar al cliente el precio del envio antes de que confirme.
        Si el cliente confirma el envio, despues llama agregar_envio_orden(order_id).
        Si el cliente prefiere recoger en tienda, NO llames agregar_envio_orden."""
        if _MODO_CLIENTE:  # seguridad: solo pedidos del cliente del chat
            order_id, _ = _resolver_order_id_cliente(order_id, estados=_TODOS_LOS_ESTADOS)
            if not order_id:
                return _NO_ES_DEL_CLIENTE
        try:
            orders = odoo.read("sale.order", [order_id], ["name", "state", "carrier_id"])
            if not orders:
                return f"Orden {order_id} no encontrada."
            order = orders[0]
            # Ignorar carrier por defecto (Recoleccion en tienda id=2) asignado automaticamente por Odoo
            # Solo saltar si hay un carrier de ENVIO real ya confirmado (no pickup)
            existing_carrier = order.get("carrier_id")
            existing_carrier_id = existing_carrier[0] if isinstance(existing_carrier, list) else existing_carrier
            if existing_carrier_id and existing_carrier_id not in (1, 2):  # 1=Envio estandar, 2=Recoleccion tienda
                carrier_name = existing_carrier[1] if isinstance(existing_carrier, list) else str(existing_carrier)
                return f"La orden {order['name']} ya tiene envio asignado: *{carrier_name}*. No se necesita calcular de nuevo."

            wizard_id = odoo.execute_kw(
                "choose.delivery.carrier", "create",
                [{"order_id": order_id}],
            )
            if not wizard_id:
                return "No pude calcular el envio. Consulta con un asesor."

            wizard_data = odoo.read(
                "choose.delivery.carrier",
                [wizard_id],
                ["carrier_id", "delivery_price"],
            )
            if not wizard_data:
                return "No pude leer el costo de envio."

            w = wizard_data[0]
            carrier_name = w["carrier_id"][1] if isinstance(w.get("carrier_id"), list) else "Envio"
            price = float(w.get("delivery_price") or 0)

            try:
                odoo.execute_kw("choose.delivery.carrier", "unlink", [[wizard_id]])
            except Exception:
                pass

            logger.info("calcular_envio_orden: order_id=%s carrier=%s price=%.0f", order_id, carrier_name, price)
            return f"El envio con *{carrier_name}* tiene un costo de *{_fmt_currency(price)}*."

        except Exception as e:
            logger.error("calcular_envio_orden: order_id=%s error=%s", order_id, e)
            return f"No pude calcular el envio: {str(e)[:100]}. Consulta con un asesor."

    @tool
    def agregar_envio_orden(order_id: int) -> str:
        """Agrega el método de envío a la orden (Odoo elige el carrier según la dirección
        y calcula el costo por peso). Llamar antes de enviar la cotización si el cliente
        pidió domicilio; NO llamar si el envío ya está (verificar con obtener_cotizacion).
        """
        order_id, _rec = _resolver_order_id_cliente(order_id, estados=("draft", "sent"))
        if not order_id:
            return (
                "❌ Cotización no encontrada o no pertenece al cliente actual — "                "NO se agregó envío. Verifica el ORDER_ID (usa el numérico de "                "crear_cotizacion/agregar_linea_cotizacion, no los dígitos del nombre)."
            )
        try:
            # Verificar que la orden existe y no tiene envio ya agregado
            orders = odoo.read(
                "sale.order", [order_id],
                ["name", "state", "carrier_id", "amount_total", "jwb_flete_modo_code"],
            )
            if not orders:
                return f"Orden {order_id} no encontrada."
            order = orders[0]
            # Si un turno anterior marcó la orden como 'sin_envio' (el cliente
            # dijo que recogía, ver quitar_envio_orden) y AHORA el cliente pide
            # domicilio de verdad, esa marca debe soltarse — si no, set_delivery_line
            # la respeta y deja una nota sin costo en vez de cobrar el flete real.
            if order.get("jwb_flete_modo_code") in ("sin_envio", "contra_entrega"):
                odoo.execute_kw("sale.order", "write", [[order_id], {"jwb_flete_modo": False}])
                logger.info(
                    "agregar_envio_orden: orden=%s tenía jwb_flete_modo=%s de un turno "
                    "anterior — se libera para recalcular como domicilio real.",
                    order_id, order["jwb_flete_modo_code"],
                )
            if order.get("carrier_id"):
                carrier_name = order["carrier_id"][1] if isinstance(order["carrier_id"], list) else str(order["carrier_id"])
                # Si ya tiene envio real (no recogida en tienda), no modificar
                is_pickup = any(kw in carrier_name.lower() for kw in ['pick up', 'pickup', 'recog', 'store', 'tienda'])
                if not is_pickup:
                    # ...pero solo si además YA COBRÓ el flete. Desde 2026-08-27
                    # las órdenes heredan el método de envío del contacto, así que
                    # tener transportista ya no implica que el envío esté
                    # resuelto: puede venir de la ficha del cliente y no haberse
                    # calculado nunca. Salir aquí sin línea de envío dejaría el
                    # pedido con transportista y sin cobrar el flete — el fallo
                    # de COSMOVISION (2026-08-14).
                    _lineas_envio = odoo.search_read(
                        "sale.order.line",
                        [["order_id", "=", order_id], ["is_delivery", "=", True]],
                        ["id"], 1,
                    )
                    if _lineas_envio:
                        return (f"La orden {order['name']} ya tiene envio asignado: "
                                f"{carrier_name}. No se modifico.")
                    logger.info(
                        "agregar_envio_orden: orden=%s trae transportista '%s' "
                        "heredado del contacto pero SIN linea de envio — se calcula.",
                        order_id, carrier_name,
                    )
                    # Se libera para que el wizard recalcule precio por peso y
                    # destino; el wizard vuelve a proponer el mismo carrier,
                    # porque sale de la misma preferencia del contacto.
                    odoo.execute_kw("sale.order", "write", [[order_id], {"carrier_id": False}])
                # Es Pick up in store: eliminar linea y reemplazar con envio a domicilio
                delivery_lines = odoo.search_read(
                    "sale.order.line",
                    [["order_id", "=", order_id], ["is_delivery", "=", True]],
                    ["id"]
                )
                if delivery_lines:
                    odoo.execute_kw("sale.order.line", "unlink", [[l["id"] for l in delivery_lines]])
                odoo.execute_kw("sale.order", "write", [[order_id], {"carrier_id": False}])

            # ¿Hay una dirección de entrega REAL? Sin calle, Odoo no puede
            # calcular ningún carrier y el wizard falla con "carrier_id nulo".
            # Eso NO es un problema técnico que deba escalar: es que al cliente
            # todavía no le hemos pedido la dirección.
            #
            # Caso real 2026-08-27, Emily (BSUID CO.1466700915216544): contacto
            # nuevo sin dirección, pidió domicilio y la conversación se escaló;
            # una asesora tuvo que preguntarle la dirección a mano y rehacer el
            # pedido. 5 escalaciones así en agosto.
            _envio = odoo.search_read(
                "sale.order", [["id", "=", order_id]],
                ["partner_shipping_id"], 1,
            )
            _dir_id = None
            if _envio and _envio[0].get("partner_shipping_id"):
                _psid = _envio[0]["partner_shipping_id"]
                _dir_id = _psid[0] if isinstance(_psid, list) else _psid
            _dir = odoo.read("res.partner", [_dir_id], ["street", "city"]) if _dir_id else None
            if not _dir or not (_dir[0].get("street") or "").strip():
                logger.info(
                    "agregar_envio_orden: orden=%s sin dirección de entrega — "
                    "se pide al cliente en vez de escalar.", order_id,
                )
                return (
                    "AÚN NO SE PUEDE CALCULAR EL ENVÍO: este cliente no tiene "
                    "dirección de entrega registrada.\n"
                    "NO escales por esto. Pídele la dirección completa en tu "
                    "respuesta — calle, número, barrio y ciudad — y cuando la dé, "
                    "llama `completar_datos_facturacion` con esos datos y vuelve a "
                    "llamar `agregar_envio_orden`.\n"
                    "Ejemplo: '¡Listo! Para enviártelo necesito la dirección "
                    "completa: calle, número, barrio y ciudad 📍'"
                )

            # Crear wizard de envio - Odoo calcula carriers disponibles y precio segun peso/destino
            wizard_id = odoo.execute_kw(
                "choose.delivery.carrier", "create",
                [{"order_id": order_id}],
            )
            if not wizard_id:
                return "No se pudo inicializar el wizard de envio."

            # Leer carrier seleccionado por defecto y precio calculado
            wizard_data = odoo.read(
                "choose.delivery.carrier",
                [wizard_id],
                ["carrier_id", "delivery_price"],
            )
            if not wizard_data:
                return "No se pudo leer el wizard de envio."

            w = wizard_data[0]
            if not w.get("carrier_id"):
                # Hay dirección pero Odoo no encuentra transportista que la
                # cubra (ciudad fuera de las reglas de reparto, o dirección
                # incompleta). Tampoco se escala a la primera: casi siempre es
                # que falta precisar la ciudad o el barrio.
                logger.warning(
                    "agregar_envio_orden: orden=%s con dirección pero sin carrier "
                    "disponible — se pide precisar en vez de escalar.", order_id,
                )
                return (
                    "NO HAY TRANSPORTISTA DISPONIBLE para esa dirección.\n"
                    "NO escales todavía. Confírmale al cliente la ciudad y el "
                    "barrio exactos (puede que la dirección esté incompleta o "
                    "fuera de nuestra zona de reparto) y vuelve a intentarlo con "
                    "`completar_datos_facturacion` + `agregar_envio_orden`. "
                    "Si al segundo intento sigue sin haber transportista, ahí sí "
                    "escala con `escalar_a_asesor`."
                )
            carrier_name = w["carrier_id"][1] if isinstance(w.get("carrier_id"), list) else "Envio"
            price = float(w.get("delivery_price") or 0)

            # Confirmar: agrega linea de envio a la orden
            odoo.execute_kw(
                "choose.delivery.carrier", "button_confirm",
                [[wizard_id]],
            )

            logger.info("agregar_envio_orden: order_id=%s carrier=%s price=%.0f", order_id, carrier_name, price)
            return f"Envio agregado a la orden: *{carrier_name}* — ${price:,.0f} COP"

        except Exception as e:
            logger.error("agregar_envio_orden: order_id=%s error=%s", order_id, e)
            # Un fallo con "carrier" casi siempre es dirección faltante o
            # incompleta, no una avería del sistema. Decirle al agente que
            # escale ante cualquier excepción mandaba a un humano lo que el
            # propio cliente puede resolver en un mensaje (caso Emily,
            # 2026-08-27). Solo se escala lo que de verdad no tiene arreglo
            # conversacional.
            if 'carrier' in str(e).lower():
                return (
                    "No se pudo calcular el envío — lo más probable es que falte "
                    "la dirección o esté incompleta.\n"
                    "NO escales: pídele al cliente la dirección completa (calle, "
                    "número, barrio y ciudad), guárdala con "
                    "`completar_datos_facturacion` y vuelve a intentar "
                    "`agregar_envio_orden`."
                )
            return f"No pude agregar el envio automaticamente: {str(e)}. Solicita a tu asesor que lo gestione."

    @tool
    def quitar_envio_orden(order_id: int) -> str:
        """Marcar la orden como RECOGIDA EN TIENDA — llamar SIEMPRE que el cliente
        confirme que va a recoger, aunque tú no hayas llamado agregar_envio_orden
        en esta conversación. Es idempotente y segura de llamar de más: si la
        orden no tenía envío, igual queda marcada para que no se le agregue
        flete al confirmar.

        Por qué es obligatoria y no opcional: la orden puede traer un
        transportista REAL heredado del perfil del cliente (compras anteriores
        con domicilio) desde el momento en que se creó la cotización, sin que tú
        hayas hecho nada. Si el cliente dice que recoge y tú simplemente NO
        llamas agregar_envio_orden, esa herencia sigue ahí. Peor aún: al
        confirmar, una red de seguridad de Odoo (pensada para el caso contrario
        — un pedido que se confirma SIN que nadie haya resuelto el envío) vuelve
        a calcular el flete del cliente y se lo cobra igual, sin mirar la
        conversación. Caso real VICTOR ALFONSO PEÑA (573006600037, pedido
        S59662, 2026-09-21): dijo "Yo los recojo" de forma explícita, el agente
        no llamó esta tool (creyó que no aplicaba porque nunca había llamado
        agregar_envio_orden), y al confirmar se le cobraron $19.200 de flete que
        nunca aceptó — la factura ya quedó emitida así. Esta tool ahora deja la
        orden marcada como 'sin_envio' además de quitar cualquier línea/carrier
        existente, así que esa red de seguridad ya no la toca.
        """
        order_id, _rec = _resolver_order_id_cliente(order_id, estados=("draft", "sent"))
        if not order_id:
            return (
                "❌ Cotización no encontrada o no pertenece al cliente actual — "
                "NO se marcó como recogida. Verifica el ORDER_ID (usa el numérico de "
                "crear_cotizacion/agregar_linea_cotizacion, no los dígitos del nombre)."
            )
        try:
            orders = odoo.read(
                "sale.order", [order_id],
                ["name", "carrier_id", "jwb_flete_modo_code"],
            )
            if not orders:
                return f"Orden {order_id} no encontrada."
            order = orders[0]
            carrier = order.get("carrier_id")
            carrier_name = (carrier[1] if isinstance(carrier, list) else str(carrier)) if carrier else None

            # No tocar nada si YA está correctamente en recogida — la orden
            # puede haber heredado "Recolección en tienda" del propio
            # histórico del contacto al crearse (jwb_sale_order.create), sin
            # que esta tool tenga nada que corregir. "Quitar" un envío que
            # nunca estuvo mal es trabajo de más y ruido innecesario en el
            # historial de la orden.
            in_store_ids = odoo.search_read(
                "delivery.carrier", [["delivery_type", "=", "in_store"]], ["id"], limit=1)
            in_store_id = in_store_ids[0]["id"] if in_store_ids else None
            carrier_id_actual = carrier[0] if isinstance(carrier, list) else carrier
            if (order.get("jwb_flete_modo_code") == "sin_envio"
                    and in_store_id and carrier_id_actual == in_store_id):
                return (f"✅ Orden {order['name']} ya estaba en RECOGIDA EN TIENDA "
                        "— no había nada que quitar. Confírmale al cliente y sigue el flujo."
                        + AVISO_RESPONDER)

            delivery_lines = odoo.search_read(
                "sale.order.line",
                [["order_id", "=", order_id], ["is_delivery", "=", True]],
                ["id"],
            )
            if delivery_lines:
                odoo.execute_kw("sale.order.line", "unlink", [[l["id"] for l in delivery_lines]])
            modos = odoo.search_read(
                "jpc.whatsapp.bot.flete.modo", [["code", "=", "sin_envio"]], ["id"], limit=1)
            if modos:
                # jwb_flete_modo se fija ANTES de set_delivery_line: ese método
                # (jwb_sale_order.py) solo RE-RESUELVE el modo si el campo viene
                # vacío ("if not modo: modo = resolver(...)") — con esto ya
                # puesto, entra directo a la rama sin_precio_orders y respeta
                # 'sin_envio' en vez de recalcularlo desde el contacto/bot.
                odoo.execute_kw("sale.order", "write", [[order_id], {"jwb_flete_modo": modos[0]["id"]}])
            else:
                odoo.execute_kw("sale.order", "write", [[order_id], {"carrier_id": False}])
            # Poner el Método de Envío en "Recolección en tienda" AHORA — no
            # dejarlo en blanco esperando que la red de seguridad de
            # action_confirm lo resuelva al confirmar. Esa red de seguridad
            # RE-CALCULA el modo desde el contacto/bot (jwb_resolver_flete_modo
            # no mira order.jwb_flete_modo) y puede no encontrar transportista
            # sugerido y dejar el pedido sin Método de Envío. Caso real
            # INNOVACION & SISTEMAS IT S.A.S (573245780633, pedido S60722,
            # 2026-09-29): jwb_flete_modo quedó en 'sin_envio' correctamente,
            # pero carrier_id nunca se llenó — el pedido se confirmó sin
            # Método de Envío. jwb_aplicar_envio_orden ya sabe validar el
            # carrier contra la dirección y llamar set_delivery_line con un
            # recordset real (algo que esta tool, por XML-RPC, no puede hacer
            # directo) — estaba huérfana (CLAUDE.md), ahora tiene un uso real.
            if in_store_id:
                try:
                    odoo.execute_kw(
                        "jpc.whatsapp.bot.config", "jwb_aplicar_envio_orden",
                        [[], order_id, in_store_id],
                    )
                except Exception as e:
                    logger.warning(
                        "quitar_envio_orden: order_id=%s no se pudo fijar el "
                        "Método de Envío a recolección: %s", order_id, e)

            logger.info(
                "quitar_envio_orden: order_id=%s carrier_removido=%s jwb_flete_modo=sin_envio",
                order_id, carrier_name,
            )
            aviso = (
                " AHORA RESPÓNDELE AL CLIENTE EN ESTE MISMO MENSAJE: confirma que "
                "quedó para recoger en tienda y sigue el flujo (pregúntale cómo prefiere "
                "pagar si aún no lo sabes, o continúa con lo que sigue). NUNCA dejes esta "
                "tool como tu única acción del turno — a diferencia de escalar_a_asesor o "
                "enviar_tarjeta_producto, esta tool NO le dice nada al cliente por su cuenta; "
                "si no escribes tú, el cliente se queda sin respuesta y esto escala solo."
            )
            if carrier_name:
                return (f"✅ Orden {order['name']} marcada como RECOGIDA EN TIENDA "
                        f"(tenía envío con: {carrier_name}, ya quitado). Ya no se cobra domicilio."
                        + aviso)
            return (f"✅ Orden {order['name']} marcada como RECOGIDA EN TIENDA. "
                    "No tenía envío asignado, pero queda protegida para que no se le agregue al confirmar."
                    + aviso)
        except Exception as e:
            logger.error("quitar_envio_orden: order_id=%s error=%s", order_id, e)
            return f"No pude marcar la recogida automáticamente: {str(e)}. Solicita a tu asesor que lo gestione."

    @tool
    def verificar_historial_envio(partner_id: int) -> str:
        """Verifica el método de entrega preferido del cliente (carrier configurado en el
        partner, o inferido de su historial de pedidos). USAR antes de crear cotización
        cuando confirma compra; si retorna carrier, usa agregar_envio_orden.
        """
        partner_id = _cliente_del_chat(partner_id)  # seguridad: el cliente es el del chat
        if _MODO_CLIENTE and not partner_id:
            return _SIN_CLIENTE
        if not partner_id:
            return "No hay cliente activo para revisar."
        try:
            # Prioridad: metodo de entrega configurado en el partner
            partner_data = odoo.read(
                "res.partner", [partner_id],
                ["name", "property_delivery_carrier_id"],
            )
            if partner_data:
                carrier = partner_data[0].get("property_delivery_carrier_id")
                if carrier:
                    carrier_name = carrier[1] if isinstance(carrier, list) else str(carrier)
                    msg_carrier = (
                        "El cliente tiene metodo de entrega configurado: *" + carrier_name + "*.\n"
                        "Accion: despues de crear la cotizacion, llama agregar_envio_orden(order_id) automaticamente.\n"
                        "NO preguntes al cliente -- ya esta configurado en su cuenta."
                    )
                    return msg_carrier
        except Exception as e:
            logger.warning("verificar_historial_envio: error leyendo carrier: %s", e)

        # Fallback: revisar historial de pedidos si no tiene carrier configurado
        if not partner_id:
            return "No hay cliente activo para revisar historial."
        try:
            orders = odoo.search_read(
                "sale.order",
                [["partner_id", "child_of", _commercial_id(partner_id) or partner_id], ["state", "in", ["sale", "done"]]],
                ["id", "name", "date_order", "amount_total"],
                limit=10,
            )
            # Ordenar por fecha descendente y tomar los 3 más recientes
            orders = sorted(orders, key=lambda o: str(o.get("date_order") or ""), reverse=True)[:3]
            if not orders:
                return (
                    "El cliente no tiene pedidos anteriores confirmados.\n"
                    "Recomendacion: pregunta si desea envio a domicilio o recoge en tienda."
                )

            pedidos_con_envio = []
            pedidos_sin_envio = []

            for order in orders:
                delivery_lines = odoo.search_read(
                    "sale.order.line",
                    [
                        ["order_id", "=", order["id"]],
                        ["product_id.categ_id.name", "=", "Deliveries"],
                    ],
                    ["product_id", "price_total"],
                    limit=3,
                )
                fecha = str(order.get("date_order", ""))[:10]
                total = order.get("amount_total", 0)
                nombre = order.get("name", str(order["id"]))
                if delivery_lines:
                    envio_total = sum(float(l.get("price_total") or 0) for l in delivery_lines)
                    tipo_envio = delivery_lines[0].get("product_id")
                    tipo_str = tipo_envio[1] if isinstance(tipo_envio, list) else "Envio"
                    pedidos_con_envio.append(f"  - {nombre} ({fecha}) | Pedido: {_fmt_currency(total)} | Envio: {_fmt_currency(envio_total)} ({tipo_str})")
                else:
                    pedidos_sin_envio.append(f"  - {nombre} ({fecha}) | Pedido: {_fmt_currency(total)} | Sin envio")

            total_revisados = len(orders)
            tiene_historial_envio = len(pedidos_con_envio) > 0
            mayoria_con_envio = len(pedidos_con_envio) >= len(pedidos_sin_envio)

            lines = [f"Historial de envio ({total_revisados} pedido(s) revisado(s)):"]
            if pedidos_con_envio:
                lines.append("Con envio:")
                lines.extend(pedidos_con_envio)
            if pedidos_sin_envio:
                lines.append("Sin envio:")
                lines.extend(pedidos_sin_envio)

            if tiene_historial_envio and mayoria_con_envio:
                lines.append(
                    "\nRecomendacion: el cliente normalmente recibe con envio. "
                    "Pregunta: *\u00bfDesea que incluyamos el servicio de envio a domicilio?* "
                    "Si responde Si, agregar linea de envio antes de confirmar."
                )
            elif tiene_historial_envio:
                lines.append(
                    "\nRecomendacion: el cliente ha tenido envio en algunos pedidos. "
                    "Pregunta: *\u00bfDesea envio a domicilio o recoge en tienda?*"
                )
            else:
                lines.append(
                    "\nRecomendacion: el cliente normalmente recoge en tienda. "
                    "Pregunta: *\u00bfDesea recibir a domicilio o recoge en tienda?*"
                )

            return "\n".join(lines)
        except Exception as e:
            logger.exception("verificar_historial_envio: error")
            return f"No se pudo revisar el historial de envio: {str(e)[:100]}"


    @tool
    def buscar_referencias_mensaje(mensaje: str) -> str:
        """Busca referencias de productos mencionadas en el mensaje del cliente.

        Herramienta PRINCIPAL para INTENCIÓN DE COMPRA ("necesito", "cotízame", "quiero",
        "factúrame"): extrae todas las referencias y cantidades, maneja la degradación
        exacto → similar → dígitos, y registra lo encontrado en el carrito.
        Para consulta de precio/información usa buscar_producto (envía tarjetas).

        Retorna PRODUCT_ID, nombre, cantidad y nivel de confianza por cada referencia:
        ✅ = coincidencia exacta (usa ese producto directamente, NO le preguntes al
        cliente si quiere esa variante u otra similar — la referencia que mandó ya
        identifica cuál es sin ambigüedad, p.ej. "CF280X" es el 80X, no el 80A).
        ⚠️ similar / ⚠️ aprox. = SÍ hay ambigüedad real, ahí confirma con el cliente.
        """
        import re as _re

        if not mensaje or not mensaje.strip():
            return "Indica la referencia del producto que necesitas (ej: 85A, 664, CE285A)."
        if _bot_restringido and _catalogo_simple():
            return _referencias_catalogo(mensaje)
        # Ambiguo: se pregunta antes de buscar, para no dejar en el carrito el que no es. Si pidió algo
        # más, eso se busca igual y el aviso va primero.
        _aviso_230 = _aclarar_230(mensaje)
        if _aviso_230:
            _resto = _RE_230.sub(' ', mensaje)
            if not _re.search(r'[A-Za-z]{1,6}\d{2,}|\d{2,}[A-Za-z]|\d{3,}', _resto):
                return _aviso_230
            return _aviso_230 + "\n\nLo demás que pidió:\n" + buscar_referencias_mensaje.invoke({"mensaje": _resto})

        # Papel, etiquetas o cinta: las medidas («110mm x 300m») no son referencias de cartucho.
        if _es_otro_producto(mensaje, {}):
            _sin_medidas = _re.sub(
                r'\b\d+(?:[.,]\d+)?\s?(?:mm|cm|mts?|m|grs?|g|hojas|rollos)\b|\b\d+\s?x\s?\d+\b', ' ', mensaje,
                flags=_re.IGNORECASE)
            if not _re.search(r'[A-Za-z]{1,6}-?\d{2,}|\d{2,}[A-Za-z]|\d{3,}', _sin_medidas):
                return buscar_producto_ficha.invoke({"query": mensaje})

        # Limpiar modificadores genericos del mensaje
        # NOTA: 'tambor' y 'drum' NO van aqui \u2014 son tipos de repuesto, no ruido.
        # Colores (salvo 'negro', que ya estaba) agregados 2026-10-01 — mismo
        # motivo que en _buscar_producto_core: un color sin limpiar combinado
        # con el codigo (ej. 'magenta CE413A') puede tumbar el match por
        # atributo/SKU en Fase 3 aunque el codigo solo si matchee.
        _MOD = _re.compile(
            r'\b(toner|t[o\u00f3]ner|cartucho|tinta|ink|cartridge|'
            r'necesito|quiero|cotizame|facturame|pide|dame|busco|'
            r'sin|con|chip|negro|negra|black|cian|cyan|azul|magenta|'
            r'amarillo|amarilla|yellow|rojo|red|verde|green|gris|gray|grey|'
            r'tricolor|color|original|compatible|megatoner|nuevo|nueva|'
            r'para|de|del|la|el|los|las|y|o|a|en|un|una|por|favor)\b',
            _re.IGNORECASE,
        )
        # «CRG-137» / «CRG 137» → «CRG137» (ver _RE_PREFIJO_CARTUCHO): sin esto la referencia era solo «137».
        mensaje_n = _RE_PREFIJO_CARTUCHO.sub(lambda m: m.group(1) or m.group(2), mensaje)
        # «2 M-MLTD111S»: la «M-» de los códigos de la casa separaba la cantidad de su referencia.
        mensaje_n = _re.sub(r'(?<![A-Za-z0-9-])M-(?=[A-Za-z]{1,6}\d{2,})', '', mensaje_n, flags=_re.IGNORECASE)
        mensaje_n = _numeros_en_palabras(mensaje_n)
        msg_clean = _MOD.sub(' ', mensaje_n)
        msg_clean = _re.sub(r' {2,}', ' ', msg_clean).strip()

        # Token = referencia si mezcla letra+digito (cualquier cantidad de
        # digitos: nunca se confunde con cantidad porque QTY_PAT exige digitos
        # puros sin letra pegada) o si es puro digito con 3+.
        # Ejemplo: 85A, 664, CE285A, 255X, 1020nw, U4, M6  ->  referencias
        # Ejemplo: 2, 4, 10  ->  cantidades (1-2 digitos solos, sin letra)
        REF_PAT = _re.compile(
            r'\b('
            r'[A-Za-z]{1,6}\d{1,}[A-Za-z0-9]{0,8}'
            r'|\d{1,}[A-Za-z][A-Za-z0-9]{0,8}'
            r'|\d{3,}'
            r')\b'
        )
        # Cantidad: un número suelto de 1-2 dígitos («85A 3») o «xN» («85A x3», «85A x 10»). Antes «x2»/«x3»
        # no contaba como cantidad Y además REF_PAT lo tomaba por una referencia (letra+dígito): devolvía
        # `[PRODUCTO_NO_ENCONTRADO: X3]` con la instrucción de pasar el chat a un asesor, y el mensaje
        # contaba como dos referencias. «Nx» ('83X', '05X', '10X'…) NO se toca: son referencias reales.
        QTY_PAT = _re.compile(r'(?<![A-Za-z0-9])(?:[xX]\s?(\d{1,3})|(\d{1,2}))(?![A-Za-z0-9])')
        _RE_X_CANTIDAD = _re.compile(r'[xX]\d{1,3}')
        # Cantidad ANTES de la referencia («2 de 664», «necesito 3 664», «3 unidades de la 664»): hasta hoy
        # solo se leía la que iba después y quedaba en 1. Se aplica sobre el tramo ORIGINAL que precede a la
        # referencia (con sus «de», «unidades»...). Con una referencia anterior en el mensaje se exige un
        # conector («3 de 85A»): «664 2 85A» sigue siendo «2» de la 664, como siempre.
        _RE_CANT_ANTES = _re.compile(
            r'(?<![A-Za-z0-9+#.,/\-])(?P<n>\d{1,2}|uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce)\s+'
            r'(?P<conector>(?:unidades?|unds?\.?|und\.?|piezas?|botellas?|frascos?|cajas?)\s+(?:de\s+)?|de\s+)?'
            r'(?:(?:la|el|los|las)\s+)?(?:(?:referencia|ref\.?|modelo)\s+)?'
            r'(?:(?:tintas?|cartuchos?|toners?|t[oó]ners?|botellas?)\s+)?(?:(?:la|el|los|las)\s+)?$',
            _re.IGNORECASE,
        )


        # Cantidad en palabras («dos 664», «una caja de 105x») y cajas: una caja = las unidades que el
        # producto trae por caja (Compras › Cajas › «Cantidad B», `jpc.box.model.qty_b`).
        _NUM_PALABRAS = {
            'un': 1, 'uno': 1, 'una': 1, 'dos': 2, 'tres': 3, 'cuatro': 4, 'cinco': 5, 'seis': 6,
            'siete': 7, 'ocho': 8, 'nueve': 9, 'diez': 10, 'once': 11, 'doce': 12,
        }

        def _n_de(txt):
            t = txt.lower()
            return int(t) if t.isdigit() else _NUM_PALABRAS[t]

        _RE_CAJA_DESPUES = _re.compile(r'\s*cajas?\b', _re.IGNORECASE)
        _cajas_por_ref = {}   # ref (mayúsculas) -> cantidad de CAJAS pedidas

        # Referencia "corta" (ej. U4, M6, con <2 digitos): solo se busca en
        # terminos EXACTOS (=ilike sobre el string completo, sin riesgo de
        # falso positivo). Nunca cae a "similar" (ilike parcial), donde 1
        # solo digito genera demasiados falsos positivos.
        def _ref_es_corta(r):
            return len(_re.findall(r'\d', r)) < 2

        ref_matches = []
        for _m in REF_PAT.finditer(msg_clean):
            # «x2» tras una referencia es SU cantidad, no otra referencia. Solo si ya hay una antes:
            # existe un término real «X10», así que un «x10» a secas sigue siendo una referencia.
            if ref_matches and _RE_X_CANTIDAD.fullmatch(_m.group(1)):
                continue
            ref_matches.append(_m)
        if not ref_matches:
            return (
                "No detecte referencias de productos (minimo 3 digitos). "
                "Indica la referencia exacta (ej: 85A, 664, CE285A)."
            )

        # Asociar cantidad a cada referencia: buscar qty entre esta ref y la siguiente.
        # Ademas clasificar cada referencia como repuesto o consumible segun el
        # texto previo en el MENSAJE ORIGINAL (alli sobreviven 'toner', 'cilindro'...).
        # El tipo de repuesto es pegajoso ("almohadilla L3210 y L220" → ambas)
        # hasta que aparezca una palabra de consumible (toner/cartucho/tinta).
        pairs = []
        _cands_qty = []   # por referencia: números sueltos del tramo que la sigue
        _pre_qty = []     # por referencia: cantidad escrita ANTES de ella (o None)
        _pre_caja = []    # por referencia: esa cantidad estaba en CAJAS
        msg_low = mensaje_n.lower()
        search_pos = 0
        prev_end_orig = 0
        sticky_tipo = None
        for i, m in enumerate(ref_matches):
            ref = m.group(1).upper()
            seg_end = ref_matches[i + 1].start() if i + 1 < len(ref_matches) else len(msg_clean)
            segment = msg_clean[m.end():seg_end]
            _cands_qty.append(list(QTY_PAT.finditer(segment)))
            qty_m = QTY_PAT.search(segment)
            qty = int(qty_m.group(1) or qty_m.group(2)) if qty_m else 1
            pos = msg_low.find(ref.lower(), search_pos)
            if pos >= 0:
                antes = mensaje_n[prev_end_orig:pos]
                search_pos = pos + len(ref)
                prev_end_orig = pos + len(ref)
            else:
                antes = ''
            _mq = _RE_CANT_ANTES.search(antes) if antes else None
            # Un número precedido por OTRO número es parte de una dirección o un teléfono, no una cantidad
            # («CR 25 4 165»): hallado al comparar con mensajes reales de clientes.
            if _mq and _re.search(r'\d\s*$', antes[:_mq.start('n')]):
                _mq = None
            _pre_qty.append(_n_de(_mq.group('n')) if _mq and (i == 0 or _mq.group('conector')) else None)
            _pre_caja.append(bool(_mq and (i == 0 or _mq.group('conector'))
                                  and _re.search(r'cajas?', _mq.group('conector') or '', _re.IGNORECASE)))
            tipo_seg = _detectar_repuesto(antes)
            if tipo_seg:
                sticky_tipo = tipo_seg
            elif _CARTUCHO_RE.search(antes):
                sticky_tipo = None
            pairs.append((ref, qty, sticky_tipo))

        # Cantidad definitiva: la escrita antes de la referencia manda; si no, la primera tras ella. El
        # último número del tramo de una referencia es de la SIGUIENTE si esta la reclamó como suya
        # («664 y 3 de 85A»: el 3 es de la 85A, no de la 664).
        for _i, (_ref, _q, _tp) in enumerate(pairs):
            _c = _cands_qty[_i]
            if _i + 1 < len(pairs) and _pre_qty[_i + 1] is not None and _c:
                _c = _c[:-1]
            if _pre_qty[_i] is not None:
                _q = _pre_qty[_i]
                if _pre_caja[_i]:
                    _cajas_por_ref[_ref] = _q
            elif _c:
                _q = int(_c[0].group(1) or _c[0].group(2))
                # «85A 2 cajas»
                _seg_fin = ref_matches[_i + 1].start() if _i + 1 < len(ref_matches) else len(msg_clean)
                if _RE_CAJA_DESPUES.match(msg_clean[ref_matches[_i].end() + _c[0].end():_seg_fin]):
                    _cajas_por_ref[_ref] = _q
            else:
                _q = 1
            pairs[_i] = (_ref, _q, _tp)

        def _estrechar_variantes(variantes, texto):
            """Con una sola referencia en el mensaje, deja solo la variante del color/línea pedidos.

            Sin esto se elegía la MÁS VENDIDA entre todas las que coinciden con la referencia: «664 cian
            megatoner x2» dejaba en el carrito la tinta Magenta Original. Con varias referencias en el
            mensaje no se aplica (no se sabe a cuál pertenece cada color).
            """
            try:
                tids = sorted({
                    (v["product_tmpl_id"][0] if isinstance(v["product_tmpl_id"], list) else v["product_tmpl_id"])
                    for v in variantes})
                tmpls = odoo.search_read(
                    "product.template", [("id", "in", tids)],
                    ["id", "jpc_pos_name", "name", "jpc_marca", "categ_id"], limit=30,
                )
                info = {
                    t["id"]: {
                        "name": " ".join(x for x in (t.get("jpc_pos_name"), t.get("name")) if x),
                        "jpc_marca": t.get("jpc_marca") or "",
                        "categ_name": (t["categ_id"][1] if isinstance(t.get("categ_id"), (list, tuple))
                                       and len(t["categ_id"]) > 1 else ""),
                    }
                    for t in tmpls
                }
            except Exception as _e:
                logger.warning("buscar_referencias_mensaje: intención del cliente no aplicada: %s", _e)
                return variantes
            anotadas = []
            for v in variantes:
                tid = v["product_tmpl_id"][0] if isinstance(v["product_tmpl_id"], list) else v["product_tmpl_id"]
                anotadas.append((v, dict(info.get(tid, {}))))
            elegidas = _estrechar_por_intencion([d for _, d in anotadas], texto)
            vivos = {id(d) for d in elegidas}
            return [v for v, d in anotadas if id(d) in vivos] or variantes

        # Puntaje de ventas globales para ordenar cuando hay multiples resultados
        def _get_scores(product_ids):
            if not product_ids:
                return {}
            try:
                lines = odoo.search_read(
                    "sale.order.line",
                    [["product_id", "in", product_ids]],
                    ["product_id"], limit=2000,
                )
                scores = {}
                for ln in lines:
                    pid = ln["product_id"][0] if isinstance(ln["product_id"], list) else ln["product_id"]
                    scores[pid] = scores.get(pid, 0) + 1
                return scores
            except Exception:
                return {}

        results = []
        not_found_refs = []
        repuestos_nf = []  # [(ref, busqueda_tipo empaquetado)] repuestos sin match

        for ref, qty, tipo_rep in pairs:
            confidence = None
            tmpl_ids = []

            # Fase 0: la referencia es de un REPUESTO — nunca resolver como cartucho
            if tipo_rep:
                tmpl_ids, rep_parciales = _buscar_repuesto_directo(tipo_rep, ref)
                if tmpl_ids:
                    confidence = "exacta"
                else:
                    bt = 'repuesto_no_encontrado:%s' % tipo_rep
                    if rep_parciales:
                        bt += ':' + ' | '.join(rep_parciales)
                    repuestos_nf.append((ref, bt))
                    continue

            # Orden de búsqueda configurable por bot («Dónde busca productos el bot»). Sin lista el
            # orden es el de siempre: exacto → similar (+ solo dígitos). Las fases conservan su lógica.
            # «impresora» no aplica aquí: un modelo de impresora se resuelve con buscar_producto.
            for _paso, _fuente in _pasos_busqueda():
                if tmpl_ids:
                    break
                if _paso == 'exacto':
                    # Fase 1: exacto en jpc_search_exact_ids
                    if not tmpl_ids:
                        term_recs = odoo.search_read(
                            "jpc.product.search.term",
                            [("name", "=ilike", ref)],
                            ["id"], limit=10,
                        )
                        if term_recs:
                            term_ids = [t["id"] for t in term_recs]
                            tmpl_recs = odoo.search_read(
                                "product.template",
                                [("jpc_search_exact_ids", "in", term_ids), ("active", "=", True), ("is_published", "=", True)],
                                ["id"], limit=5,
                            )
                            tmpl_ids = [r["id"] for r in tmpl_recs]
                    if not tmpl_ids:
                        tmpl_ids = _por_codigo_normalizado(ref, solo_exactos=True)[0]
                    if tmpl_ids:
                        confidence = "exacta"

                elif _paso == 'similar':
                    # Fase 2: similar en jpc_search_similar_ids (nunca para refs cortas)
                    if not tmpl_ids and not _ref_es_corta(ref):
                        sim_recs = odoo.search_read(
                            "product.template",
                            [("jpc_search_similar_ids.name", "ilike", ref), ("active", "=", True), ("is_published", "=", True)],
                            ["id"], limit=5,
                        )
                        tmpl_ids = [r["id"] for r in sim_recs]
                        if tmpl_ids:
                            confidence = "similar"

                    # El mismo código escrito de otra forma, antes de quedarse solo con los dígitos:
                    # «MLTD111S» terminaba en el 150X (por la HP M111) y entraba al carrito.
                    if not tmpl_ids:
                        tmpl_ids, _tipo_norm = _por_codigo_normalizado(ref)
                        if tmpl_ids:
                            confidence = _tipo_norm

                    # Fase 3: solo digitos
                    if not tmpl_ids:
                        digits = _re.sub(r"[^0-9]", "", ref)
                        if len(digits) >= 3:
                            # Buscar con limite de numero completo (boundary)
                            boundary = _re.compile(r"(?<!\d)" + _re.escape(digits) + r"(?!\d)", _re.IGNORECASE)
                            term_recs3 = odoo.search_read(
                                "jpc.product.search.term",
                                [("name", "ilike", digits), ("search_type", "=", "similar")],
                                ["id", "name"], limit=100,
                            )
                            matching_ids = [r["id"] for r in term_recs3 if boundary.search(r["name"])]
                            if matching_ids:
                                tmpl_recs3 = odoo.search_read(
                                    "product.template",
                                    [("jpc_search_similar_ids", "in", matching_ids), ("active", "=", True), ("is_published", "=", True)],
                                    ["id"], limit=5,
                                )
                                tmpl_ids = [r["id"] for r in tmpl_recs3]
                                if tmpl_ids:
                                    confidence = "numero"

                elif _paso == 'codigo':
                    # Código interno (default_code): identifica UN producto.
                    tmpl_ids = _buscar_por_codigo(ref, (_fuente or {}).get('coincidencia') or 'exacta')
                    if tmpl_ids:
                        confidence = "exacta"
                elif _paso in ('nombre', 'atributo', 'sku'):
                    _modo_f = (_fuente or {}).get('coincidencia') or ('inicio' if _paso == 'nombre' else 'contiene')
                    if _paso == 'nombre':
                        tmpl_ids = _buscar_por_nombre(ref, _modo_f)
                    else:
                        _aid = _ATTR_SKU_OEM if _paso == 'sku' else (_fuente or {}).get('atributo_id')
                        tmpl_ids = _buscar_por_atributo_valor(_aid, ref, _modo_f)
                    if tmpl_ids:
                        confidence = "exacta" if _modo_f == 'exacta' and _paso != 'nombre' else "similar"

            if not tmpl_ids:
                tmpl_ids, _tipo_norm = _por_codigo_normalizado(ref)
                if tmpl_ids:
                    confidence = _tipo_norm

            # Registrar el término como «no encontrado» SOLO si ninguna fuente lo resolvió (antes se
            # registraba antes de buscar por similitud y la lista se llenaba de productos que sí existen).
            if not tmpl_ids and not _ref_es_corta(ref) and ch_id and _bot_id:
                try:
                    odoo.execute_kw(
                        "jpc.whatsapp.bot.config", "enviar_aviso_busqueda_similar",
                        [[_bot_id], ch_id, ref],
                    )
                except Exception as _e:
                    logger.warning("buscar_referencias_mensaje aviso: %s", _e)

            # No encontrado
            if not tmpl_ids:
                not_found_refs.append(ref)
                continue

            # Resolver product.product desde templates
            _dom_prods = [("product_tmpl_id", "in", tmpl_ids), ("active", "=", True), ("is_published", "=", True)]
            if _bot_restringido:
                # Candado del catálogo (sitio o categorías): aquí solo llegan bots con catálogo de
                # cartuchos (los de catálogo simple salieron antes por `_referencias_catalogo`).
                _dom_prods += _dom_catalogo("product_tmpl_id.")
            prods = odoo.search_read(
                "product.product",
                _dom_prods,
                ["id", "default_code", "qty_available", "product_tmpl_id"],
                limit=10,
                context=_wh_ctx if _warehouse_id else None,
            )
            _agotado = False
            if _warehouse_id:
                _en_stock = [p for p in prods if (p.get("qty_available") or 0) > 0]
                if _en_stock:
                    prods = _en_stock
                elif prods:
                    # Existe y está publicado, pero sin stock en el almacén del bot: es AGOTADO, no
                    # «no encontrado». Antes se descartaba y la herramienta mandaba a escalar como si
                    # el producto no existiera (caso Majo Taborda, 2026-11-22: HP 667 Negro, stock 0).
                    _agotado = True

            if not prods:
                not_found_refs.append(ref)
                continue

            if len(pairs) == 1 and len(prods) > 1:
                prods = _estrechar_variantes(prods, mensaje)

            # Ordenar por ventas globales
            prod_ids = [p["id"] for p in prods]
            scores = _get_scores(prod_ids)
            prods.sort(key=lambda p: scores.get(p["id"], 0), reverse=True)
            best = prods[0]

            # Nombre del template
            tmpl_raw = best.get("product_tmpl_id")
            tmpl_id = tmpl_raw[0] if isinstance(tmpl_raw, list) else tmpl_raw
            tmpls = odoo.search_read(
                "product.template", [("id", "=", tmpl_id)],
                ["id", "jpc_pos_name", "name"], limit=1,
            )
            display_name = (
                (tmpls[0].get("jpc_pos_name") or tmpls[0].get("name"))
                if tmpls else best.get("default_code", str(best["id"]))
            )

            # «N cajas» → unidades. Sin caja definida (o con Cantidad B = 1, el valor por defecto = nadie lo
            # cargó) NO se inventa la conversión: se avisa para preguntarle al cliente cuántas unidades.
            _sin_caja = False
            _n_cajas = _cajas_por_ref.get(ref)
            if _n_cajas:
                _u = 0
                try:
                    _bx = odoo.search_read(
                        "product.product", [("id", "=", best["id"])],
                        ["box_ids_variant"], limit=1)
                    _ids = (_bx[0].get("box_ids_variant") if _bx else None) or []
                    if not _ids:
                        _ids = (odoo.search_read(
                            "product.template", [("id", "=", tmpl_id)], ["box_ids"], limit=1
                        ) or [{}])[0].get("box_ids") or []
                    _cj = odoo.search_read("jpc.box.model", [("id", "in", _ids)], ["qty_b"], limit=5) if _ids else []
                    _u = int(round(_cj[0].get("qty_b") or 0)) if _cj else 0   # primera caja, como la hoja de precios
                except Exception as _e:
                    logger.warning("buscar_referencias_mensaje: cajas no leídas: %s", _e)
                if _u > 1:
                    qty = _n_cajas * _u
                else:
                    _sin_caja = True
                    qty = _n_cajas

            # Registrar en carrito (un producto agotado NO se registra: no se cotiza)
            if ch_id and not _agotado:
                _upsert_carrito_linea(
                    product_id=best["id"],
                    product_name=display_name,
                    search_term=ref,
                    tarjeta_mostrada=False,
                    precio_mostrado=False,
                )

            # Crear sugerencia de aprendizaje si no fue exacto
            if confidence in ("similar", "numero") and ch_id:
                try:
                    # args=[] (no []]): registrar_sugerencia es @api.model, no
                    # espera una lista de ids posicional — pasar [[]] hacía
                    # que Odoo bindeara ese [] como primer argumento
                    # posicional (term), chocando con el mismo "term" que
                    # además se manda como kwarg más abajo → TypeError "got
                    # multiple values for argument 'term'" en el 100% de los
                    # intentos desde que existe esta llamada (228 fallos en
                    # los últimos 30 días, jpc.search.term.suggestion nunca
                    # tuvo ni un solo registro real). Encontrado 2026-08-15.
                    odoo.execute_kw(
                        "jpc.search.term.suggestion", "registrar_sugerencia",
                        [], {
                            "term": ref,
                            "product_id": best["id"],
                            "channel_id": ch_id,
                            "confidence": confidence,
                        },
                    )
                except Exception as _e:
                    logger.warning("buscar_referencias_mensaje sugerencia: %s", _e)

            results.append({
                "ref": ref,
                "qty": qty,
                "product_id": best["id"],
                "product_name": display_name,
                "confidence": confidence,
                "qty_available": best.get("qty_available", 0),
                "agotado": _agotado,
                "cajas": _n_cajas or 0,
                "sin_caja": _sin_caja,
            })

        # Notificar al asesor los no encontrados (incluye repuestos sin match)
        _notif_refs = not_found_refs + [
            "%s (%s)" % (r, _NOMBRES_REPUESTO.get(bt.split(':')[1] if ':' in bt else 'repuesto', 'repuesto'))
            for r, bt in repuestos_nf
        ]
        if _notif_refs and ch_id and _bot_id:
            try:
                odoo.execute_kw(
                    "jpc.whatsapp.bot.config", "notificar_producto_no_encontrado",
                    [[_bot_id], ch_id, _notif_refs],
                )
            except Exception as _e:
                logger.warning("buscar_referencias_mensaje not_found: %s", _e)

        # Deduplicar: si 49A y 53A resuelven al mismo product_id, conservar solo el primero
        seen_pids = set()
        deduped = []
        for r in results:
            if r["product_id"] not in seen_pids:
                seen_pids.add(r["product_id"])
                deduped.append(r)
        results = deduped

        # Construir respuesta
        lines = []
        conf_icon = {"exacta": "✅", "similar": "⚠️ similar", "numero": "⚠️ aprox."}
        hay_agotados = False
        for r in results:
            icon = conf_icon.get(r["confidence"], "")
            if r.get("agotado"):
                icon = "❌ AGOTADO (no cotizar)"
                hay_agotados = True
            stock = f"Stock:{r['qty_available']:.0f}" if r.get("qty_available") is not None else ""
            lines.append(
                f"PRODUCT_ID:{r['product_id']} | {r['product_name']} "
                f"| Qty:{r['qty']} | {icon} | {stock}"
            )
            if r.get("cajas") and not r.get("sin_caja"):
                lines.append(
                    f"  ↳ {r['cajas']} caja(s) = {r['qty']} unidades (según la caja del producto). Para el PRECIO usa "
                    f"obtener_precio(product_id, partner_id, qty={r['qty']}) con ESA cantidad: la tarifa por caja puede "
                    "ser menor que la unitaria; NO multipliques el precio unitario.")
            elif r.get("sin_caja"):
                lines.append(
                    f"  ↳ El cliente pidió {r['cajas']} caja(s) pero este producto NO tiene cantidad por caja "
                    "definida: NO inventes el número. Pregúntale cuántas unidades quiere (Qty es provisional)."
                )
        if hay_agotados:
            _mensaje_agotado, _escalar_agotado = _obtener_respuesta_producto(
                'agotado_busqueda', mensaje,
                default_mensaje="Ese producto está agotado en este momento 😕 En cuanto tengamos disponibilidad te aviso.",
                default_escalar=False,
            )
            lines.append(
                f"Para los productos ❌ AGOTADO, dile al cliente algo como: '{_mensaje_agotado}'. "
                "No des precio ni lo cotices."
                + (" Luego usa escalar_a_asesor con motivo 'Producto agotado'." if _escalar_agotado
                   else " NO escales solo por esto.")
            )
        for ref in not_found_refs:
            lines.append(
                f"[PRODUCTO_NO_ENCONTRADO: {ref}]\n"
                + _instruccion_producto_no_disponible(
                    'no_existe', ref,
                    default_mensaje=(
                        "No encuentro esta referencia en nuestro catálogo actualmente, "
                        "pero no te preocupes 😊 Voy a transferir tu conversación a uno de "
                        "nuestros asesores para que consulte la disponibilidad con "
                        "nuestros proveedores locales y pueda prepararte una cotización "
                        "ajustada a lo que necesitas."
                    ),
                    default_escalar=True,
                    motivo_escalar=f"Producto no encontrado en catálogo: {ref}",
                )
            )
        for ref, bt in repuestos_nf:
            lines.append(_msg_repuesto_no_encontrado(bt, ref, _instruccion_producto_no_disponible))

        if not lines:
            return "No se encontraron productos para las referencias indicadas."

        return "\n".join(lines)

    return [
        obtener_cliente_whatsapp, buscar_cliente, registrar_cliente, obtener_perfil_cliente,
        consultar_datos_facturacion, completar_datos_facturacion, seleccionar_direccion_envio,
        obtener_precio, buscar_producto, buscar_producto_cotizacion,
        crear_cotizacion, agregar_linea_cotizacion, quitar_linea_cotizacion, obtener_cotizacion, registrar_espera_respuesta,
        confirmar_orden, enviar_cotizacion_whatsapp,
        listar_facturas, obtener_factura, enviar_factura_whatsapp, enviar_factura_pdf_whatsapp,
        enviar_factura_completa_correo, estado_de_cuenta,
        generar_link_cotizacion, generar_link_pago, enviar_link_pago_whatsapp, confirmar_cotizacion_y_link_pago,
        listar_pedidos_cliente, estado_entrega, consultar_pedidos_cliente,
        listar_tickets_cliente, crear_ticket_garantia, obtener_ticket, actualizar_ticket,
        verificar_garantia, registrar_solucion,
        registrar_pago, listar_pagos, enviar_estado_cuenta_whatsapp, crear_acuerdo_pago,
        escalar_a_asesor, registrar_solicitud_asesor, facturar_a_otra_empresa, limpiar_carrito, ver_carrito,
        seleccionar_linea_carrito, crear_cotizacion_desde_carrito,
        search_contacts, search_odoo_model, buscar_producto_ficha, web_search,
        consultar_faq, enviar_documento_faq,
        consultar_estado_pedido_cliente,
        enviar_firma_entrega,
        calcular_envio_orden,
        agregar_envio_orden,
        quitar_envio_orden,
        verificar_historial_envio,
        buscar_referencias_mensaje,
        *create_caja_tools(),
    ]


# El total del link no trae el descuento por PSE: cambia al elegir PSE en la página de pago. Sin
# esta nota MIA escalaba cada «no veo el descuento» (12 casos, nov-dic 2026).
AVISO_DESCUENTO_PSE = (
    "\n\n(Para ti, no lo copies: si el cliente pregunta por el descuento de PSE o dice que no lo ve, NO "
    "escales ni cambies la cotización; consulta consultar_faq('descuento pse') y explícale lo que diga.)"
)


def get_odoo_tools():
    return create_odoo_tools()
