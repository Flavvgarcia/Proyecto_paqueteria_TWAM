"""
Limpieza del texto: la usan IGUAL el entrenamiento (entrenar.py) y el servicio (app.py).
Si el modelo se entrena con texto limpiado de una forma y luego recibe texto limpiado de
otra, se equivoca: por eso vive en un solo lugar.

Qué hace normalizar("¿Dónde está mi pedido 5328A0F1? Pesa 3.5 kg"):
  1. minúsculas                       -> "¿dónde está mi pedido 5328a0f1? pesa 3.5 kg"
  2. folio -> la palabra "folio"      -> "¿dónde está mi pedido folio? pesa 3.5 kg"
  3. números -> la palabra "num"      -> "¿dónde está mi pedido folio? pesa num kg"
  4. sin acentos ni signos            -> "donde esta mi pedido folio pesa num kg"
Así el modelo aprende "aquí hay un folio" o "aquí hay un número", no folios ni números concretos
(nunca vio el folio 5328A0F1, pero sí cientos de frases con "folio").
"""
import re
import unicodedata

# Los folios de pedidos son 8 caracteres hexadecimales (uuid4().hex[:8].upper()), p. ej. 5328A0F1.
# Debe tener al menos un dígito: así "acabados" o "cafecafe" (puras letras a-f) no cuentan como folio.
FOLIO = re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8}\b")
NUMERO = re.compile(r"\d+(?:[.,]\d+)?")


def quitar_acentos(texto):
    """'está' -> 'esta', 'día' -> 'dia' (la ñ también se vuelve n: 'año' -> 'ano')."""
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def normalizar(texto):
    texto = texto.lower()
    texto = FOLIO.sub(" folio ", texto)
    texto = NUMERO.sub(" num ", texto)
    texto = quitar_acentos(texto)
    texto = re.sub(r"[^a-z ]+", " ", texto)       # fuera signos: ¿?¡!.,;:()
    return re.sub(r"\s+", " ", texto).strip()


def extraer_folio(texto):
    """El primer folio que aparezca en el mensaje, en mayúsculas, o None."""
    m = FOLIO.search(texto or "")
    return m.group(0).upper() if m else None


def extraer_hora(texto):
    """'a las 5 de la tarde' -> 17, 'a las 9' -> 9, 'mañana a las 15' -> 15. None si no hay hora."""
    t = quitar_acentos((texto or "").lower())
    m = re.search(r"\b(?:a las|a la|las|la)\s+(\d{1,2})(?::\d{2})?\s*(am|pm|de la manana|de la tarde|de la noche)?", t)
    if not m:
        m = re.search(r"\b(\d{1,2})\s*(am|pm|hrs|horas|h)\b", t)
    if not m:
        return None
    hora, sufijo = int(m.group(1)), (m.group(2) or "")
    if sufijo in ("pm", "de la tarde", "de la noche") and hora < 12:
        hora += 12
    if sufijo in ("am", "de la manana") and hora == 12:
        hora = 0
    return hora if 0 <= hora <= 23 else None


def extraer_medida(texto, unidades):
    """El número que va antes de alguna de las unidades: extraer_medida('pesa 3.5 kg', ['kg']) -> 3.5"""
    t = (texto or "").lower()
    patron = r"(\d+(?:[.,]\d+)?)\s*(?:" + "|".join(unidades) + r")\b"
    m = re.search(patron, t)
    return float(m.group(1).replace(",", ".")) if m else None
