"""
Servicio ASISTENTE: un chat que entiende preguntas sobre los envíos y las contesta con datos REALES.

POST /asistente  {"mensaje": "¿dónde está mi pedido 5328A0F1?", "folio": "opcional: el último folio de la plática"}
GET  /salud      -> si el modelo está cargado, sus intenciones y qué tan bien le fue al entrenarse

Cómo contesta (3 pasos):
  1. ENTENDER: el clasificador (entrenado con corpus/intenciones.csv) dice QUÉ se pregunta:
     una de 13 intenciones, con su confianza. Si la confianza es baja, dice que no entendió.
  2. BUSCAR: según la intención, consulta lo que haga falta EN VIVO:
       pedidos  GET /pedidos/<folio>   (estado, vehículo, parada, tarifa, por qué ese medio)
       clima    GET /clima?hora=15     (pronóstico)
     o usa lo que ya sabe del negocio (conocimiento.py, tarifa.py).
  3. RESPONDER: arma el texto con esos datos. El modelo NUNCA inventa un estado, un precio o un
     vehículo: si no tiene el dato (sin folio, folio inexistente, servicio caído), lo dice.

El asistente es SOLO de consulta: no cancela, no crea ni cambia pedidos (eso es del operador o
del formulario). Tampoco toca la base de pedidos: pregunta por HTTP, como cualquier cliente.
"""
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import joblib
import requests
from flask import Flask, jsonify, request

import conocimiento as K
import id_peticion
import tarifa
from texto import extraer_folio, extraer_hora, extraer_medida, normalizar, quitar_acentos

app = Flask(__name__)
app.json.ensure_ascii = False
id_peticion.instalar(app, "asistente")

PEDIDOS_URL = os.environ.get("PEDIDOS_URL", "http://localhost:8001")
CLIMA_URL = os.environ.get("CLIMA_URL", "http://localhost:8004")
MODELO_RUTA = Path(__file__).resolve().parent / "modelo" / "asistente.joblib"
MAX_CARACTERES = 300
MEXICO = ZoneInfo("America/Mexico_City")


# ---------------------------------------------------------------------------------------------
# El modelo: se carga UNA vez al arrancar (gunicorn preload_app). Si no existe, el servicio
# arranca igual y /salud lo dice (se genera con: python entrenar.py).
# ---------------------------------------------------------------------------------------------
def cargar_modelo():
    if not MODELO_RUTA.exists():
        return None
    return joblib.load(MODELO_RUTA)


PAQUETE = cargar_modelo()


def clasificar(mensaje):
    """-> (intención, confianza, [las 3 más probables], ¿decidió la regla del dominio?)"""
    modelo = PAQUETE["modelo"]
    probabilidades = modelo.predict_proba([mensaje])[0]
    orden = probabilidades.argsort()[::-1]
    top = [{"intencion": str(modelo.classes_[i]), "confianza": round(float(probabilidades[i]), 3)} for i in orden[:3]]
    regla = top[0]["intencion"] == "fuera_de_dominio" and top[0]["confianza"] == 1.0 and not modelo.es_del_negocio(mensaje)
    return top[0]["intencion"], top[0]["confianza"], top, regla


# ---------------------------------------------------------------------------------------------
# Consultas en vivo a otros servicios (con tiempo límite: si no responden, se dice y ya).
# ---------------------------------------------------------------------------------------------
def pedir_pedido(folio):
    """-> ("ok", pedido) | ("no_existe", None) | ("sin_servicio", None)"""
    try:
        r = requests.get(f"{PEDIDOS_URL}/pedidos/{folio}", timeout=6, headers=id_peticion.cabeceras())
    except requests.RequestException:
        return "sin_servicio", None
    if r.status_code == 404:
        return "no_existe", None
    if r.status_code != 200:
        return "sin_servicio", None
    return "ok", r.json()


def pedir_clima(hora):
    try:
        r = requests.get(f"{CLIMA_URL}/clima", params={"hora": hora}, timeout=6, headers=id_peticion.cabeceras())
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def resumen_pedido(p):
    """ADAPTER: de la respuesta completa de pedidos (historial, plan con su trazo, tarifa con su
    desglose...) a solo lo que el asistente necesita para platicar. Si pedidos cambia su JSON,
    solo se toca esta función."""
    plan, parada, tarifa_ = p.get("plan") or {}, p.get("parada") or {}, p.get("tarifa") or {}
    historial = p.get("historial") or []
    return {
        "folio": p["folio"],
        "estado": p["estado"],
        "estado_texto": K.ESTADOS.get(p["estado"], p["estado"]),
        "medio": p.get("medio"),
        "vehiculo": p.get("vehiculo"),
        "parada": parada.get("orden"),
        "paradas_total": parada.get("total"),
        "vehiculo_en_ruta": parada.get("estado_vehiculo") == "en_ruta",
        "minutos": parada.get("min_acumulado") or plan.get("minutos"),
        "km": parada.get("km_acumulado") or plan.get("km") or p.get("distancia_km"),
        "total_mxn": tarifa_.get("total"),
        "tarifa": tarifa_,
        "motivo": p.get("motivo"),
        "modelo": p.get("modelo"),
        "plan_b": p.get("plan_b"),
        "creado": p.get("creado_en"),
        "ultima_fecha": historial[-1]["fecha"] if historial else p.get("creado_en"),
        "se_puede_cancelar": "cancelado" in (p.get("siguientes") or []),
    }


# ---------------------------------------------------------------------------------------------
# Una función por intención (STRATEGY: la intención elige la estrategia de respuesta).
# Cada una recibe la consulta y regresa {"texto", "datos"?, "sugerencias"?}.
# ---------------------------------------------------------------------------------------------
SUGERENCIAS = ["¿Dónde está mi pedido?", "¿Cuánto cuesta un envío?", "¿Va a llover a las 5?",
               "¿Cuánto peso lleva la bici?"]
PIDE_FOLIO = ("Para eso necesito el folio de tu pedido: son 8 caracteres, como 5328A0F1. "
              "Te lo da la página al crear el pedido.")


class Consulta:
    def __init__(self, mensaje, folio_contexto):
        self.mensaje = mensaje
        self.limpio = normalizar(mensaje)
        self.sin_acentos = quitar_acentos(mensaje.lower())
        self.folio_del_mensaje = extraer_folio(mensaje)
        self.folio = self.folio_del_mensaje or folio_contexto
        self._pedido = None

    def pedido(self):
        """Busca el pedido del folio (una sola vez por mensaje)."""
        if self._pedido is None:
            self._pedido = pedir_pedido(self.folio) if self.folio else ("sin_folio", None)
        return self._pedido

    def menciona(self, *palabras):
        return any(p in self.sin_acentos for p in palabras)


def sin_pedido(estado, folio):
    """Qué decir cuando no se pudo leer el pedido. Nunca se inventa."""
    if estado == "sin_folio":
        return {"texto": PIDE_FOLIO}
    if estado == "no_existe":
        return {"texto": f"No encontré ningún pedido con el folio {folio}. Revisa que esté bien escrito (8 caracteres)."}
    return {"texto": "Ahorita no puedo consultar los pedidos (el servicio no responde). Intenta en un momento."}


def r_saludo(c):
    return {"texto": "¡Hola! Soy el asistente de la plataforma de entregas. Te puedo ayudar a:\n"
                     "• rastrear tu pedido y decirte cuándo llega (con tu folio)\n"
                     "• explicarte por qué se eligió ese vehículo\n"
                     "• cotizar un envío y explicarte la tarifa\n"
                     "• decirte qué lleva cada vehículo, el clima y hasta dónde llegamos",
            "sugerencias": SUGERENCIAS}


def r_despedida(c):
    return {"texto": "¡Con gusto! Si necesitas algo más, aquí estoy."}


def r_rastrear(c):
    estado, p = c.pedido()
    if not p:
        return sin_pedido(estado, c.folio)
    d = resumen_pedido(p)
    texto = f"Tu pedido {d['folio']} está {d['estado_texto']}"
    if d["estado"] == "entregado":
        texto += f": se entregó el {d['ultima_fecha']}."
    elif d["estado"] == "cancelado":
        texto += f" desde el {d['ultima_fecha']}."
    elif d["vehiculo"]:
        texto += f". Va en {d['vehiculo']} ({d['medio']})"
        if d["parada"]:
            texto += f" y es la parada {d['parada']} de {d['paradas_total']} del recorrido"
        texto += "." if d["estado"] == "en_camino" or d["vehiculo_en_ruta"] else ". El vehículo todavía no sale."
    else:
        texto += f". Se enviará en {d['medio']}; el vehículo se le asigna al despacharlo."
    return {"texto": texto, "datos": d, "sugerencias": ["¿Cuándo llega?", "¿Por qué va en ese vehículo?"]}


def r_cuando_llega(c):
    if not c.folio:
        return {"texto": "Depende del vehículo y la distancia. Más o menos: la bici va a ~15 km/h, la moto entre "
                         "25 y 45 km/h según la calle, la camioneta un poco más lenta que la moto y el dron a 70 km/h "
                         "en línea recta. Un envío dentro de Morelia suele tardar de 10 a 30 minutos desde que sale. "
                         "Si me das tu folio, te digo el de tu pedido.",
                "sugerencias": ["Mi folio es 5328A0F1"]}
    estado, p = c.pedido()
    if not p:
        return sin_pedido(estado, c.folio)
    d = resumen_pedido(p)
    if d["estado"] == "entregado":
        return {"texto": f"Tu pedido {d['folio']} ya se entregó el {d['ultima_fecha']}.", "datos": d}
    if d["estado"] == "cancelado":
        return {"texto": f"Tu pedido {d['folio']} está cancelado, así que no se va a entregar.", "datos": d}
    if not d["minutos"]:
        return {"texto": f"Tu pedido {d['folio']} está {d['estado_texto']}, pero todavía no tengo el tiempo "
                         "estimado del recorrido.", "datos": d}
    km = f" ({d['km']:.1f} km desde el almacén)" if isinstance(d["km"], (int, float)) else ""
    if d["estado"] == "en_camino" or d["vehiculo_en_ruta"]:
        texto = (f"Tu pedido {d['folio']} ya va en camino en {d['vehiculo'] or d['medio']}. Según el plan, tu entrega "
                 f"queda a unos {round(d['minutos'])} min de la salida{km}")
        texto += f"; eres la parada {d['parada']} de {d['paradas_total']}." if d["parada"] else "."
    else:
        texto = (f"Tu pedido {d['folio']} todavía no sale del almacén. Cuando salga, llegará en unos "
                 f"{round(d['minutos'])} min{km}.")
        if d["parada"]:
            texto += (f" Eres la parada {d['parada']} de {d['paradas_total']}; si se suman pedidos antes de "
                      "salir, el orden puede cambiar.")
    return {"texto": texto, "datos": d}


def r_por_que_medio(c):
    explicacion = ("Así se decide: un modelo de aprendizaje automático (árbol de decisión, bosque aleatorio o red "
                   "neuronal, entrenado con miles de envíos) propone el medio con una probabilidad. Después, las "
                   "reglas del negocio descartan lo imposible (peso, volumen, distancia, refrigerado, clima y hora "
                   "para el dron, zona rural para la bici) y se queda el más probable que sí cumple.")
    if not c.folio:
        return {"texto": explicacion, "sugerencias": ["¿Qué lleva cada vehículo?"]}
    estado, p = c.pedido()
    if not p:
        return sin_pedido(estado, c.folio)
    d = resumen_pedido(p)
    if d["plan_b"]:
        texto = (f"Tu pedido {d['folio']} va en {d['medio']} por plan B: el servicio que recomienda el medio no "
                 f"respondió en ese momento y se usó el medio por defecto. ({d['motivo']})")
    else:
        texto = f"Tu pedido {d['folio']} va en {d['medio']}. Lo que dijo el sistema: «{d['motivo']}»."
        if "descart" in (d["motivo"] or ""):
            texto += " Es decir, el modelo prefería otro medio, pero las reglas del negocio no lo permitían."
        limite = K.LIMITES.get(d["medio"])
        if limite:
            texto += (f" La {d['medio']} puede llevar hasta {limite['peso_kg']} kg, {limite['volumen_l']} L "
                      f"y {limite['distancia_km']} km." if d["medio"] in ("bicicleta", "moto", "camioneta")
                      else f" El dron lleva hasta {limite['peso_kg']} kg y {limite['distancia_km']} km.")
    return {"texto": texto + "\n\n" + explicacion, "datos": d}


def detectar_medio(c):
    for palabra in c.limpio.split():
        if palabra in K.MEDIOS:
            return K.MEDIOS[palabra]
    return None


def detectar_prioridad(c):
    if c.menciona("express", "urgente"):
        return "express"
    if c.menciona("mismo dia", "hoy mismo"):
        return "mismo_dia"
    return "normal"


def r_costo(c):
    # a) De un pedido concreto: el desglose que se le cobró.
    habla_de_su_pedido = c.folio_del_mensaje or (c.folio and c.menciona("pague", "cobraron", "cobro", "mi pedido", "mi envio"))
    if habla_de_su_pedido:
        estado, p = c.pedido()
        if not p:
            return sin_pedido(estado, c.folio)
        d = resumen_pedido(p)
        t = d["tarifa"]
        if not t:
            return {"texto": f"El pedido {d['folio']} no tiene tarifa guardada (es de antes de que existiera).", "datos": d}
        lineas = [f"• {x['concepto']}: ${x['monto']}" for x in t.get("conceptos", [])]
        texto = (f"Tu pedido {d['folio']} costó ${t['total']} MXN:\n" + "\n".join(lineas) +
                 f"\n• Prioridad {K.PRIORIDADES.get(t.get('prioridad'), t.get('prioridad'))}: × {t.get('multiplicador')}"
                 f"\n• Seguro (0.5 % del valor declarado): ${t.get('seguro')}")
        if t.get("minimo_aplicado"):
            texto += f"\nSe aplicó el cobro mínimo de ${tarifa.MINIMO}."
        return {"texto": texto, "datos": d}

    # b) Cotización: si el mensaje trae los km, se estima con la MISMA fórmula que usa pedidos.
    km = extraer_medida(c.mensaje, ["km", "kilometros", "kilómetros", "kms"])
    kg = extraer_medida(c.mensaje, ["kg", "kilos", "kilo", "kgs"]) or 1.0
    if km:
        paquete = {"peso_kg": kg, "fragil": c.menciona("fragil"), "refrigerado": c.menciona("refrigerad"),
                   "prioridad": detectar_prioridad(c), "valor_declarado_mxn": 0}
        medio = detectar_medio(c)
        medios = [medio] if medio else list(tarifa.PRECIOS)
        filas = []
        for m in medios:
            limite = K.LIMITES[m]
            if kg > limite["peso_kg"]:
                filas.append(f"• {m}: no puede (lleva máximo {limite['peso_kg']:g} kg)")
                continue
            if km > limite["distancia_km"]:
                filas.append(f"• {m}: no puede (llega máximo a {limite['distancia_km']:g} km)")
                continue
            if paquete["refrigerado"] and m != "camioneta":
                filas.append(f"• {m}: no puede (lo refrigerado solo va en camioneta)")
                continue
            filas.append(f"• {m}: ${tarifa.calcular(m, km, paquete)['total']} MXN")
        return {"texto": (f"Estimado para {km:g} km, {kg:g} kg, prioridad {K.PRIORIDADES[paquete['prioridad']]}"
                          + (", frágil" if paquete["fragil"] else "") + (", refrigerado" if paquete["refrigerado"] else "")
                          + ":\n" + "\n".join(filas) +
                          "\nSin seguro (es el 0.5 % del valor que declares). El precio final lo calcula la "
                          "plataforma al crear el pedido, con la distancia real por calle."),
                "datos": {"km": km, "kg": kg, "prioridad": paquete["prioridad"]}}

    # c) Cómo se calcula, en general.
    tabla = "\n".join(f"• {m}: ${b} de banderazo + ${k} por km" for m, (b, k) in tarifa.PRECIOS.items())
    return {"texto": ("La tarifa es: (banderazo + km × precio por km + extras) × prioridad + seguro.\n" + tabla +
                      f"\nExtras: frágil +${tarifa.EXTRA_FRAGIL}, refrigerado +${tarifa.EXTRA_REFRIGERADO}, "
                      f"+${tarifa.POR_KG_EXTRA} por kg arriba de {tarifa.PESO_INCLUIDO_KG} kg.\n"
                      f"Prioridad: normal × 1.0, mismo día × 1.3, express × 1.8 (el más rápido: va solo).\n"
                      f"Seguro: 0.5 % del valor declarado. Cobro mínimo: ${tarifa.MINIMO}."),
            "sugerencias": ["¿Cuánto cuesta mandar 3 kg a 5 km?", "¿Cuánto pagué por mi pedido?"]}


def r_medios_y_limites(c):
    medio = detectar_medio(c)
    kg = extraer_medida(c.mensaje, ["kg", "kilos", "kilo", "kgs"])
    if medio:
        lim, cap = K.LIMITES[medio], K.CAPACIDAD[medio]
        texto = (f"La {medio}" if medio in ("bicicleta", "moto", "camioneta") else "El dron") + \
                (f" lleva paquetes de hasta {lim['peso_kg']} kg y {lim['volumen_l']} L, a máximo {lim['distancia_km']} km. "
                 f"Junta hasta {cap['pedidos']} pedido(s) por viaje ({cap['kg']} kg en total) y tenemos {cap['vehiculos']}.")
        if kg is not None:
            texto = (f"{'Sí' if kg <= lim['peso_kg'] else 'No'}: {kg:g} kg "
                     f"{'cabe' if kg <= lim['peso_kg'] else 'pasa el límite'} de {lim['peso_kg']} kg. ") + texto
        extras = [r for r in K.RESTRICCIONES if medio in quitar_acentos(r.lower()) or
                  (medio == "camioneta" and "refrigerado" in r)]
        return {"texto": texto + ("\n" + " ".join(extras) if extras else ""), "datos": {"medio": medio, **lim}}
    filas = [f"• {m}: hasta {l['peso_kg']} kg, {l['volumen_l']} L y {l['distancia_km']} km por paquete; "
             f"{K.CAPACIDAD[m]['vehiculos']} vehículos" for m, l in K.LIMITES.items()]
    return {"texto": "Tenemos 4 tipos de vehículo:\n" + "\n".join(filas) + "\n" + "\n".join(K.RESTRICCIONES),
            "sugerencias": ["¿El dron puede llevar 3 kg?"]}


def r_clima(c):
    hora = extraer_hora(c.mensaje)
    if hora is None:
        hora = datetime.now(MEXICO).hour
    d = pedir_clima(hora)
    if not d:
        return {"texto": "Ahorita no puedo consultar el clima (el servicio no responde). Al crear un pedido, si no "
                         "se sabe el clima, la plataforma asume lluvia para no arriesgar al dron."}
    nombres = {"despejado": "despejado", "lluvia": "lluvia", "viento_fuerte": "viento fuerte"}
    det = d.get("detalle") or {}
    texto = f"Para las {hora}:00 se pronostica {nombres.get(d['clima'], d['clima'])}"
    if det:
        texto += f" (lluvia {det.get('lluvia_mm', 0)} mm, viento {det.get('viento_kmh', 0)} km/h)"
    texto += (". Con ese clima el dron sí puede volar (si no es de noche ni va al centro)." if d["clima"] == "despejado"
              else ". Con ese clima el dron NO vuela; la bici, la moto y la camioneta salen normal.")
    texto += " Dato de Open-Meteo." if d.get("fuente") == "open-meteo" else ""
    return {"texto": texto, "datos": {"hora": hora, "clima": d["clima"], "detalle": det}}


def r_cancelar(c):
    base = ("Yo solo consulto: no puedo cancelar ni cambiar pedidos. Lo hace un operador desde la página (modo operador). "
            "El destino no se puede cambiar: se cancela y se crea un pedido nuevo.")
    if not c.folio:
        return {"texto": base + " Si me das tu folio, te digo si todavía se puede cancelar."}
    estado, p = c.pedido()
    if not p:
        return sin_pedido(estado, c.folio)
    d = resumen_pedido(p)
    if d["se_puede_cancelar"]:
        return {"texto": f"Tu pedido {d['folio']} está {d['estado_texto']}, así que todavía se puede cancelar. " + base, "datos": d}
    return {"texto": f"Tu pedido {d['folio']} ya está {d['estado_texto']}: ya no se puede cancelar.", "datos": d}


def r_crear_pedido(c):
    return {"texto": "Para mandar algo, llena el formulario de esta página: peso y medidas, valor declarado, si es "
                     "frágil o refrigerado, prioridad (normal, mismo día o express), zona, hora de salida y el destino "
                     "en el mapa. Al darle «Crear pedido» te doy el folio, el vehículo, la tarifa y la ruta.",
            "sugerencias": ["¿Cuánto cuesta un envío?", "¿Qué lleva cada vehículo?"]}


def r_cobertura(c):
    zonas = "\n".join(f"• {z}: {desc}" for z, desc in K.ZONAS.items())
    return {"texto": f"Todos los envíos salen del {K.ALMACEN} y repartimos en Morelia y sus alrededores:\n{zonas}\n"
                     "No hacemos envíos a otras ciudades ni estados.",
            "sugerencias": ["¿La bici llega a zona rural?"]}


def r_queja_o_humano(c):
    texto = ("Lamento el problema. Yo no puedo levantar reportes ni hacer reembolsos; eso lo atiende un operador "
             "de la plataforma. Ten a la mano tu folio para que lo revise más rápido.")
    if c.folio:
        estado, p = c.pedido()
        if p:
            d = resumen_pedido(p)
            return {"texto": texto + f" Por lo pronto, tu pedido {d['folio']} aparece como {d['estado_texto']} "
                                     f"(última actualización: {d['ultima_fecha']}).", "datos": d}
    return {"texto": texto}


def r_fuera_de_dominio(c):
    return {"texto": "Solo puedo ayudarte con los envíos de la plataforma: rastrear pedidos, tiempos, costos, "
                     "vehículos, clima para la entrega y cobertura.",
            "sugerencias": SUGERENCIAS}


def r_no_entendi(c, top):
    temas = {"rastrear": "¿Dónde está mi pedido?", "cuando_llega": "¿Cuándo llega mi pedido?",
             "por_que_medio": "¿Por qué va en ese vehículo?", "costo": "¿Cuánto cuesta un envío?",
             "medios_y_limites": "¿Qué lleva cada vehículo?", "clima": "¿Va a llover?",
             "cancelar": "¿Puedo cancelar mi pedido?", "crear_pedido": "¿Cómo mando un paquete?",
             "cobertura": "¿Hasta dónde llegan?", "queja_o_humano": "Quiero hablar con un operador"}
    opciones = [temas[t["intencion"]] for t in top if t["intencion"] in temas][:2]
    return {"texto": "No estoy seguro de haberte entendido. ¿Te refieres a algo como esto?",
            "sugerencias": opciones or SUGERENCIAS}


RESPUESTAS = {
    "saludo": r_saludo, "despedida": r_despedida, "rastrear": r_rastrear, "cuando_llega": r_cuando_llega,
    "por_que_medio": r_por_que_medio, "costo": r_costo, "medios_y_limites": r_medios_y_limites,
    "clima": r_clima, "cancelar": r_cancelar, "crear_pedido": r_crear_pedido, "cobertura": r_cobertura,
    "queja_o_humano": r_queja_o_humano, "fuera_de_dominio": r_fuera_de_dominio,
}


# ---------------------------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------------------------
@app.get("/salud")
def salud():
    if PAQUETE is None:
        return jsonify({"servicio": "asistente", "estado": "sin modelo",
                        "error": "falta modelo/asistente.joblib: corre python entrenar.py"}), 503
    return jsonify({"servicio": "asistente", "estado": "ok", "intenciones": PAQUETE["intenciones"],
                    "ejemplos_de_entrenamiento": PAQUETE["ejemplos"],
                    "exactitud_validacion_cruzada": PAQUETE["exactitud_cv"],
                    "exactitud_frases_nuevas": PAQUETE["exactitud_prueba"],
                    "umbral_confianza": PAQUETE["umbral"], "entrenado": PAQUETE["entrenado"],
                    "pedidos_url": PEDIDOS_URL, "clima_url": CLIMA_URL})


@app.post("/asistente")
def asistente():
    datos = request.get_json(silent=True)
    if not isinstance(datos, dict) or not isinstance(datos.get("mensaje"), str):
        return jsonify({"servicio": "asistente", "error": 'manda {"mensaje": "tu pregunta"}'}), 400
    mensaje = datos["mensaje"].strip()
    if not mensaje:
        return jsonify({"servicio": "asistente", "error": "el mensaje está vacío"}), 400
    if len(mensaje) > MAX_CARACTERES:
        return jsonify({"servicio": "asistente", "error": f"máximo {MAX_CARACTERES} caracteres"}), 400
    if PAQUETE is None:
        return jsonify({"servicio": "asistente", "error": "el asistente no tiene modelo entrenado"}), 503
    contexto = datos.get("folio") if isinstance(datos.get("folio"), str) else None
    folio_contexto = extraer_folio(contexto) if contexto else None

    # 1) ENTENDER
    intencion, confianza, top, por_regla = clasificar(mensaje)
    consulta = Consulta(mensaje, folio_contexto)
    # 2 y 3) BUSCAR y RESPONDER
    if confianza < PAQUETE["umbral"]:
        respuesta, usada = r_no_entendi(consulta, top), "no_entendi"
    else:
        respuesta, usada = RESPUESTAS[intencion](consulta), intencion
    id_peticion.log(f"intención {usada} ({confianza:.0%}{', por regla' if por_regla else ''})"
                    f"{' folio ' + consulta.folio if consulta.folio else ''}")
    return jsonify({
        "servicio": "asistente",
        "intencion": usada,
        "confianza": confianza,
        "alternativas": top,
        "por_regla_de_dominio": por_regla,
        "respuesta": respuesta["texto"],
        "datos": respuesta.get("datos"),
        "sugerencias": respuesta.get("sugerencias", []),
        # El folio con el que se contestó: la página lo recuerda para la siguiente pregunta.
        "folio": consulta.folio if consulta._pedido and consulta._pedido[0] == "ok" else folio_contexto,
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8006, debug=True)
