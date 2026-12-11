"""
Servicio PEDIDOS: crea el pedido. NO carga el modelo: le pregunta a recomendar por HTTP.
Los pedidos se guardan en PostgreSQL (su propia base, solo de este servicio).

GET  /salud    -> quién es, a qué URL llama y si la base responde
POST /pedidos  -> (con encabezado opcional Idempotency-Key) mide la distancia real (rutas), pide el medio (recomendar) y el plan (rutas),
                  inventa un folio y lo guarda
GET  /pedidos  -> lista los pedidos guardados (los más recientes primero)
GET  /pedidos/<folio> -> seguimiento de un pedido
PATCH /pedidos/<folio> -> cambia el estado: {"estado": "en_camino"} (solo pasos permitidos)
                          con sesión (Authorization: Bearer <token>): admin cualquiera; repartidor
                          los de SU vehículo (en camino / entregado); cliente cancela los suyos que no han salido
Cada pedido aparta un vehículo en el servicio FLOTA (saga: si algo falla después, se libera).
GET  /operador -> comprueba que la credencial sea de admin (clave de operador o sesión de admin)
GET  /repartidor/<vehiculo> -> (admin, o el repartidor de ese vehículo) paradas en orden + el tramo que sigue
GET  /mis-pedidos -> (con sesión) los pedidos que creó esa cuenta
GET  /peticiones/<X-Request-ID> -> (admin) el pedido que creó esa petición, con su traza
GET  /sistema    -> (admin) salud de los 7 servicios y cuánto tarda cada uno
POST /pedidos/<folio>/asignar -> (admin) buscarle vehículo ya a un pedido de la cola de espera
Usuarios y sesiones (auth.py): POST /auth/login, POST /auth/registro, GET /auth/yo, POST /auth/logout,
                               GET/POST /usuarios, PATCH /usuarios/<id> (solo admin)
GET  /metricas?dias=14 -> números del dashboard: pedidos por día, estado, medio, motor, clima, ingresos, flota
"""
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import requests
from flask import Flask, g, jsonify, request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

import auth
import id_peticion
import tarifa
from validacion import validar

app = Flask(__name__)
app.json.ensure_ascii = False  # acentos legibles en curl
id_peticion.instalar(app, "pedidos")
app.register_blueprint(auth.auth)   # /auth/... y /usuarios (ver auth.py)

# Dentro de Compose: http://recomendar:8002 (el nombre del servicio es el host).
RECOMENDAR_URL = os.environ.get("RECOMENDAR_URL", "http://localhost:8002")
RUTAS_URL = os.environ.get("RUTAS_URL", "http://localhost:8003")
CLIMA_URL = os.environ.get("CLIMA_URL", "http://localhost:8004")
FLOTA_URL = os.environ.get("FLOTA_URL", "http://localhost:8005")
ASISTENTE_URL = os.environ.get("ASISTENTE_URL", "http://localhost:8006")
# Quién marca "en camino": el repartidor, cuando de verdad sale. Con ADMIN_DESPACHA=1 el admin
# también puede (útil para demos en clase sin un repartidor con sesión abierta).
ADMIN_DESPACHA = os.environ.get("ADMIN_DESPACHA", "").strip().lower() in ("1", "true", "si", "sí")
# La cola de espera: pedidos registrados SIN vehículo, primero los más urgentes y luego los
# más antiguos. No es una tabla aparte: son filas de pedidos que cumplen esa condición.
EN_COLA = "estado = 'registrado' AND vehiculo IS NULL"
ORDEN_COLA = """CASE paquete->>'prioridad' WHEN 'express' THEN 0 WHEN 'mismo_dia' THEN 1 ELSE 2 END,
                creado_en"""
# Si no se puede saber el clima, se asume lluvia: es lo prudente (así el dron no vuela
# con un clima que nadie revisó). Queda marcado como "supuesto" en el pedido.
CLIMA_SI_FALLA = "lluvia"
MEDIO_POR_DEFECTO = "camioneta"

# Idempotency-Key: la manda el cliente (un UUID por cada intento de crear un pedido).
# Si la misma clave llega dos veces (doble clic, reintento por red lenta), NO se crea
# otro pedido: se regresa el primero.
CLAVE_VALIDA = re.compile(r"^[A-Za-z0-9-]{8,64}$")

# Datos de conexión a la base. En Compose, POSTGRES_HOST vale "db-pedidos".
# La contraseña NO tiene valor por defecto en el código: viene del .env (vía Compose).
# Van como parámetros separados (no en un solo texto) para que una contraseña con
# espacios o comillas no rompa la conexión.
CONEXION = {
    "host": os.environ.get("POSTGRES_HOST", "localhost"),
    "dbname": os.environ.get("POSTGRES_DB", "pedidos"),
    "user": os.environ.get("POSTGRES_USER", "pedidos"),
    "password": os.environ.get("POSTGRES_PASSWORD", ""),
}


# Columnas que se devuelven al cliente. La fecha sale en hora de México y en texto legible.
# Ciclo de vida del pedido: desde cada estado, a cuáles se puede pasar.
#   registrado -> en_camino -> entregado
#        └────────────┴──────> cancelado
TRANSICIONES = {
    "registrado": ["en_camino", "cancelado"],
    "en_camino": ["entregado", "cancelado"],
    "entregado": [],   # estados finales: ya no cambian
    "cancelado": [],
}

# Un evento del historial: {"estado": ..., "fecha": "2026-11-22 20:30:00", "por": "Ana (repartidor)"}
# (hora de México). "por" = quién hizo el cambio (null en los eventos viejos y si no hubo sesión).
EVENTO = """jsonb_build_object('estado', %s::text, 'fecha',
    to_char(now() AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS'), 'por', %s::text)"""


def firma(usuario):
    """Cómo aparece en el historial quién hizo un cambio."""
    return f"{usuario['nombre']} ({usuario['rol']})" if usuario else None

# La distancia vive dentro del paquete (JSONB): "->" la saca tal cual (número o null).
COLUMNAS = """folio, medio, motivo, modelo, plan_b, estado, plan, historial, tarifa, vehiculo,
    paquete->'distancia_km' AS distancia_km, paquete->>'distancia_fuente' AS distancia_fuente,
    paquete->>'clima' AS clima, paquete->'clima_info' AS clima_info,
    COALESCE(paquete->>'motor', 'ors') AS motor,
    paquete->'traza' AS traza, paquete->'decision' AS decision, paquete->'peticion' AS peticion,
    -- Los datos del paquete tal como se validaron (peso, medidas, frágil, refrigerado, valor, zona,
    -- tráfico, hora de salida, destino...). Sin la traza ni la decisión, que ya van arriba.
    paquete - 'traza' - 'decision' - 'peticion' - 'clima_info' AS paquete,
    to_char(creado_en AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS') AS creado_en"""


def conectar():
    """Abre una conexión nueva. Devuelve las filas como diccionarios."""
    return psycopg.connect(**CONEXION, row_factory=dict_row, connect_timeout=3)


auth.configurar(conectar)


def crear_tabla():
    """Crea la tabla la primera vez. Si ya existe, no hace nada."""
    with conectar() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pedidos (
                id         SERIAL PRIMARY KEY,
                folio      VARCHAR(12) UNIQUE NOT NULL,
                medio      VARCHAR(20) NOT NULL,
                motivo     TEXT NOT NULL,
                modelo     VARCHAR(20) NOT NULL,
                plan_b     BOOLEAN NOT NULL DEFAULT FALSE,
                estado     VARCHAR(20) NOT NULL DEFAULT 'registrado',
                paquete    JSONB NOT NULL,
                creado_en  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # La tabla ya existía antes del plan: se le agrega la columna si le falta.
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS plan JSONB")
        # Idempotencia: la clave que mandó el cliente y la "huella" del paquete que mandó con ella.
        # UNIQUE: la base garantiza que una clave no pueda guardarse dos veces, aunque
        # dos peticiones iguales lleguen al mismo tiempo.
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS clave_idempotencia VARCHAR(64) UNIQUE")
        # Tarifa cotizada (con desglose). Se guarda tal cual: si cambian los precios,
        # los pedidos viejos conservan lo que se les cotizó.
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS tarifa JSONB")
        # Clave del vehículo de la flota (p. ej. MOTO-03). Se conserva aunque se libere:
        # queda como registro de quién hizo la entrega.
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS vehiculo VARCHAR(20)")
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS huella CHAR(64)")
        # Historial de estados. A los pedidos viejos se les pone su registro con la fecha original.
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS historial JSONB NOT NULL DEFAULT '[]'")
        # Quién creó el pedido (la cuenta con sesión al crearlo; NULL si se creó sin sesión).
        conn.execute("ALTER TABLE pedidos ADD COLUMN IF NOT EXISTS usuario_id INTEGER")
        conn.execute("""
            UPDATE pedidos SET historial = jsonb_build_array(jsonb_build_object(
                'estado', 'registrado',
                'fecha', to_char(creado_en AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS')))
            WHERE historial = '[]'
        """)
        auth.crear_tablas(conn)   # usuarios y sesiones (y el primer admin, si viene en el .env)


def guardar(pedido, paquete, clave=None, huella=None, usuario=None):
    """Inserta el pedido y lo devuelve tal como quedó en la base.
    Si la clave de idempotencia ya existe, la base lanza UniqueViolation."""
    with conectar() as conn:
        return conn.execute(
            """
            INSERT INTO pedidos (folio, medio, motivo, modelo, plan_b, paquete, plan, historial,
                                 clave_idempotencia, huella, tarifa, vehiculo, usuario_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, jsonb_build_array(""" + EVENTO + """), %s, %s, %s, %s, %s)
            RETURNING """ + COLUMNAS,
            (pedido["folio"], pedido["medio"], pedido["motivo"], pedido["modelo"],
             pedido["plan_b"], Jsonb(paquete), Jsonb(pedido["plan"]) if pedido["plan"] else None,
             "registrado", firma(usuario), clave, huella, Jsonb(pedido["tarifa"]) if pedido["tarifa"] else None,
             pedido["vehiculo"], usuario.get("id") if usuario else None),
        ).fetchone()


def buscar_por_clave(clave):
    """El pedido que ya se creó con esta clave (con su huella), o None."""
    with conectar() as conn:
        return conn.execute(
            "SELECT " + COLUMNAS + ", huella FROM pedidos WHERE clave_idempotencia = %s", (clave,)
        ).fetchone()


def huella_de(cuerpo):
    """Resumen (SHA-256) del paquete tal como llegó. Mismo paquete -> misma huella."""
    texto = json.dumps(cuerpo, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def responder_repetido(previo, huella, recorrido):
    """La clave ya se había usado: se regresa el pedido original (o 422 si el paquete es otro)."""
    huella_original = previo.pop("huella")
    if huella_original != huella:
        recorrido.append("la clave ya se usó con OTRO paquete: no se crea nada")
        id_peticion.log(f"clave repetida con otro paquete (folio original {previo['folio']})")
        return jsonify({"servicio": "pedidos",
                        "error": "esta Idempotency-Key ya se usó con un paquete distinto",
                        "folio": previo["folio"], "recorrido": recorrido}), 422
    recorrido.append(f"pedido repetido: ya existía el folio {previo['folio']}; no se creó otro")
    id_peticion.log(f"folio={previo['folio']} repetido (misma Idempotency-Key)")
    return jsonify({**con_siguientes(previo), "servicio": "pedidos", "repetido": True,
                    "recorrido": recorrido}), 200


# Hora del centro de México: UTC-6 fijo (México quitó el horario de verano en 2022).
# Así no depende de que la imagen traiga la base de zonas horarias.
MEXICO = timezone(timedelta(hours=-6))
SERVICIOS = ("gateway", "pedidos", "recomendar", "rutas", "clima", "flota")


class Recorrido(list):
    """La lista de pasos de siempre (frases), pero cada paso recuerda a qué hora pasó.
    Sigue siendo una lista de textos para la respuesta; .traza() da la versión detallada
    que se guarda con el pedido y que el front muestra en "Cómo se calculó"."""

    def __init__(self, pasos=()):
        super().__init__()
        self.inicio = time.perf_counter()
        self.tiempos = []
        for paso in pasos:
            self.append(paso)

    def append(self, texto):
        super().append(texto)
        self.tiempos.append((time.perf_counter(), datetime.now(MEXICO)))

    def traza(self):
        pasos = []
        for texto, (marca, hora) in zip(self, self.tiempos):
            primera = texto.split(" ", 1)[0].lower()
            pasos.append({"texto": texto,
                          "servicio": primera if primera in SERVICIOS else "pedidos",
                          "ms": round((marca - self.inicio) * 1000),
                          "hora": hora.strftime("%H:%M:%S")})
        return pasos


def con_siguientes(pedido):
    """Agrega a qué estados se puede pasar desde el actual (el front arma los botones con esto)."""
    return {**pedido, "siguientes": TRANSICIONES.get(pedido["estado"], [])}


class DestinoInvalido(Exception):
    """rutas dijo que el destino no sirve (400): es un error del cliente, no se crea folio."""


def leer_json(r):
    """El cuerpo de la respuesta como dict. Si el otro servicio tronó y mandó HTML, {}."""
    try:
        cuerpo = r.json()
    except ValueError:
        return {}
    return cuerpo if isinstance(cuerpo, dict) else {}


def medir_distancia(destino, motor="ors"):
    """Le pide a rutas los km por calle hasta el destino. Regresa (km, fuente, nota).
    Si rutas no responde, km = None. Si el destino es inválido, lanza DestinoInvalido."""
    try:
        r = requests.post(f"{RUTAS_URL}/distancia", json={"destino": destino, "motor": motor}, timeout=8,
                          headers=id_peticion.cabeceras())
    except requests.RequestException as e:
        return None, None, f"rutas NO respondió al medir la distancia ({type(e).__name__})"
    if r.status_code == 400:
        raise DestinoInvalido(leer_json(r).get("error"))
    if r.status_code != 200:
        return None, None, f"rutas respondió {r.status_code} al medir la distancia"
    d = leer_json(r)
    if "km" not in d:
        return None, None, "rutas respondió algo inesperado al medir la distancia"
    return d["km"], d["fuente"], (f"rutas midió {d['km']} km por calle ({d['fuente']})"
                                  + (f": {d['aviso']}" if d.get("aviso") else ""))


# ---------------------------------------------------------------------------
# Flota. Cada llamada que "toma" algo tiene su contraria para deshacerla (saga):
#   apartar  <-> liberar          salida (en_ruta) <-> regreso (apartado)
# ---------------------------------------------------------------------------
def llamar_flota(metodo, ruta, cuerpo=None):
    """Regresa (código HTTP, datos). Código None = flota no respondió."""
    try:
        # 12 s: flota puede estar esperando a rutas (hasta 10 s) para ordenar las paradas.
        r = requests.request(metodo, f"{FLOTA_URL}{ruta}", json=cuerpo, timeout=12,
                             headers=id_peticion.cabeceras())
    except requests.RequestException as e:
        return None, {"error": f"flota NO respondió ({type(e).__name__})"}
    return r.status_code, leer_json(r)


def carga_de(paquete):
    """Lo que flota necesita para acomodar el pedido en un vehículo: cuánto pesa y ocupa,
    a dónde va (para agruparlo con otros de la zona) y si va solo (express)."""
    return {"kg": paquete.get("peso_kg", 0), "litros": paquete.get("volumen_l", 0),
            "destino": paquete.get("destino"), "solo": paquete.get("prioridad") == "express",
            "motor": paquete.get("motor", "ors")}   # con qué ordena flota las paradas


def apartar_vehiculo(folio, medios, paquete):
    """Pide a flota un lugar en un vehículo, probando los medios en orden: se suma a uno que
    ya va hacia esa zona o aparta uno libre. Regresa (vehiculo, medio, nota, nuevo, parada).
    nuevo=False si el pedido YA tenía vehículo (otra petición lo apartó): esta no lo deshace."""
    carga = carga_de(paquete)
    codigo, d = llamar_flota("POST", "/asignaciones", {"folio": folio, "medios": medios, **carga})
    if codigo in (200, 201) and d.get("vehiculo"):
        v, p = d["vehiculo"], d.get("parada") or {}
        if d.get("se_sumo"):
            nota = (f"flota sumó el pedido a {v['clave']}, que ya iba a esa zona "
                    f"(parada {p.get('orden')} de {p.get('total')}, desvío {d.get('desvio_km')} km)")
        else:
            nota = f"flota apartó {v['clave']}" + (" (express: va solo)" if carga["solo"] else "")
        return v, d["medio"], nota, not d.get("repetido"), p
    if codigo == 409:
        return None, None, f"flota: no hay vehículos con espacio ({', '.join(medios)})", False, None
    return None, None, f"flota no disponible ({d.get('error') or codigo})", False, None


def paso_de_traza(texto, servicio):
    """Un paso más para la traza del pedido (lo que se ve en "Cómo se calculó")."""
    return {"texto": texto, "servicio": servicio, "ms": None,
            "hora": datetime.now(MEXICO).strftime("%H:%M:%S")}


def asignar_desde_cola(folio, medio, paquete, motivo):
    """Intenta conseguirle vehículo a UN pedido de la cola, con su MISMO medio (la tarifa se
    calculó con ese medio; cambiarlo aquí la dejaría mal). Regresa (clave, nota) o (None, nota)."""
    v, _, nota, es_nuevo, _ = apartar_vehiculo(folio, [medio], paquete)
    if not v:
        return None, nota
    paso = paso_de_traza(f"flota asignó {v['clave']} al pedido que esperaba en la cola ({motivo})", "flota")
    try:
        with conectar() as conn:
            fila = conn.execute(
                "UPDATE pedidos SET vehiculo = %s, "
                "paquete = jsonb_set(paquete, '{traza}', COALESCE(paquete->'traza', '[]'::jsonb) || %s) "
                "WHERE folio = %s AND " + EN_COLA + " RETURNING folio",
                (v["clave"], Jsonb([paso]), folio)).fetchone()
    except psycopg.Error:
        fila = None
    if fila is None:
        # Mientras tanto lo cancelaron o ya tenía vehículo (o la base falló): se devuelve el lugar.
        if es_nuevo:
            llamar_flota("DELETE", f"/asignaciones/{folio}")
        return None, "el pedido ya no estaba en la cola"
    id_peticion.log(f"folio={folio} sale de la cola: {v['clave']} ({motivo})")
    return v["clave"], nota


def repartir_cola(motivo, limite=25):
    """Se llama cuando se libera espacio en algún vehículo (entrega o cancelación): recorre la
    cola en orden y le busca vehículo a cada pedido. Si un medio ya no tiene lugar, los demás
    pedidos de ese medio ni se intentan. Regresa [{"folio", "vehiculo"}] de los que salieron."""
    try:
        with conectar() as conn:
            cola = conn.execute("SELECT folio, medio, paquete FROM pedidos WHERE " + EN_COLA +
                                " ORDER BY " + ORDEN_COLA + " LIMIT %s", (limite,)).fetchall()
    except psycopg.Error:
        return []
    asignados, sin_lugar = [], set()
    for p in cola:
        if p["medio"] in sin_lugar:
            continue
        clave, nota = asignar_desde_cola(p["folio"], p["medio"], p["paquete"] or {}, motivo)
        if clave:
            asignados.append({"folio": p["folio"], "vehiculo": clave})
        elif "no hay vehículos" in nota:
            sin_lugar.add(p["medio"])
        elif "no disponible" in nota:
            break   # flota no responde: no tiene caso seguir intentando
    return asignados


def lugar_en_cola(folio, medio):
    """{"posicion": 2, "de": 5, "medio": "camioneta"} si el pedido espera vehículo; si no, None.
    La posición cuenta solo los pedidos que esperan el MISMO medio (son los que compiten)."""
    try:
        with conectar() as conn:
            fila = conn.execute(
                "SELECT posicion, total FROM (SELECT folio, row_number() OVER (ORDER BY " + ORDEN_COLA +
                ") AS posicion, count(*) OVER () AS total FROM pedidos WHERE " + EN_COLA +
                " AND medio = %s) c WHERE folio = %s", (medio, folio)).fetchone()
    except psycopg.Error:
        return None
    return None if fila is None else {"posicion": fila["posicion"], "de": fila["total"], "medio": medio}


def consultar_clima(destino, hora):
    """Le pregunta al servicio clima por el pronóstico a la hora de salida.
    Regresa (clima, info, nota). Si falla, clima = None."""
    params = {"hora": hora}
    if destino:
        params.update(lat=destino["lat"], lng=destino["lng"])
    try:
        r = requests.get(f"{CLIMA_URL}/clima", params=params, timeout=8,
                         headers=id_peticion.cabeceras())
    except requests.RequestException as e:
        return None, None, f"clima NO respondió ({type(e).__name__})"
    d = leer_json(r)
    if r.status_code != 200 or "clima" not in d:
        return None, None, f"clima respondió {r.status_code}: {d.get('error')}"
    info = {"fuente": d.get("fuente"), "hora": d.get("hora"), "detalle": d.get("detalle")}
    return d["clima"], info, f"clima pronosticó {d['clima']} para {d.get('hora')} ({d.get('fuente')})"


def pedir_plan(medio, destino, motor="ors"):
    """Le pide a rutas el plan de entrega. Regresa (plan, nota). Si falla, plan = None."""
    if not destino:
        return None, "sin destino: no se calculó el plan"
    try:
        r = requests.post(f"{RUTAS_URL}/plan", json={"medio": medio, "destino": destino, "motor": motor},
                          timeout=8,
                          headers=id_peticion.cabeceras())
    except requests.RequestException as e:
        return None, f"rutas NO respondió ({type(e).__name__}): pedido sin plan"
    if r.status_code != 200:
        return None, f"rutas respondió {r.status_code}: {leer_json(r).get('error')}"
    plan = leer_json(r)
    # origen, destino y trazo: para dibujar el mapa de la ruta en la página.
    datos = {c: plan.get(c) for c in ("km", "minutos", "indicacion", "fuente", "aviso",
                                      "origen", "destino", "trazo")}
    return datos, f"rutas calculó el plan: {datos['minutos']} min ({datos['fuente']})"


def consultar_recomendar(paquete, modelo, recorrido):
    """Pide el medio a recomendar. Regresa (pedido, codigo, error_http).
    Si recomendar no responde: plan B. Si rechaza el paquete: error_http (sin folio)."""
    recorrido.append(f"pedidos llamó a recomendar ({modelo})")
    try:
        r = requests.post(f"{RECOMENDAR_URL}/sugerir", json=paquete, timeout=5,
                          headers=id_peticion.cabeceras())
    except requests.RequestException as e:
        falla = f"NO respondió ({type(e).__name__})"
    else:
        sugerencia = leer_json(r)
        # Si respondió pero tronó por dentro (500 o sin "medio"), es como si no respondiera.
        roto = r.status_code >= 500 or (r.status_code == 200 and "medio" not in sugerencia)
        falla = f"falló por dentro (HTTP {r.status_code})" if roto else None
    if falla:
        recorrido.append(f"recomendar {falla} → plan B")
        pedido = {"folio": nuevo_folio(), "medio": MEDIO_POR_DEFECTO, "modelo": modelo,
                  "motivo": "recomendar no estuvo disponible; se asignó el medio por defecto",
                  "plan_b": True,
                  "decision": {"modelo": modelo, "plan_b": True, "razon": f"recomendar {falla}"}}
        return pedido, 503, None

    if r.status_code != 200:
        recorrido.append(f"recomendar respondió {r.status_code}: {sugerencia.get('error')}")
        error = jsonify({"servicio": "pedidos", "error": "recomendar rechazó el paquete",
                         "detalle": sugerencia, "recorrido": recorrido}), r.status_code
        return None, None, error

    recorrido.append(f"recomendar sugirió {sugerencia['medio']}")
    pedido = {"folio": nuevo_folio(), "medio": sugerencia["medio"],
              "motivo": sugerencia.get("motivo") or "sin motivo",
              "modelo": sugerencia.get("modelo", modelo), "plan_b": False,
              "preferido_por_modelo": sugerencia.get("preferido_por_modelo"),
              "corregido_por_reglas": sugerencia.get("corregido_por_reglas"),
              # medios que cumplen las reglas, por si no hay vehículos del primero
              "alternativas": sugerencia.get("alternativas") or [sugerencia["medio"]],
              # Para la tarjeta "Medio" del front: qué tan seguro estaba el modelo de cada medio.
              "decision": {"modelo": sugerencia.get("modelo", modelo),
                           "ranking": sugerencia.get("ranking") or [],
                           "preferido_por_modelo": sugerencia.get("preferido_por_modelo"),
                           "corregido_por_reglas": bool(sugerencia.get("corregido_por_reglas")),
                           "alternativas": sugerencia.get("alternativas") or [sugerencia["medio"]]}}
    return pedido, 201, None


def nuevo_folio():
    return uuid.uuid4().hex[:8].upper()


@app.get("/salud")
def salud():
    try:
        with conectar() as conn:
            conn.execute("SELECT 1")
        base = "ok"
    except psycopg.Error:
        base = "no responde"
    return jsonify({"servicio": "pedidos", "estado": "ok", "base_de_datos": base,
                    "recomendar_url": RECOMENDAR_URL})


@app.get("/pedidos")
def listar():
    try:
        with conectar() as conn:
            filas = conn.execute(
                "SELECT " + COLUMNAS + " FROM pedidos ORDER BY pedidos.creado_en DESC LIMIT 50"
            ).fetchall()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    # En la lista no hace falta el trazo del mapa (50 pedidos × cientos de puntos): se quita.
    # Completo sigue en GET /pedidos/<folio>.
    for fila in filas:
        if fila["plan"]:
            fila["plan"].pop("trazo", None)
    return jsonify(filas)


@app.get("/pedidos/<folio>")
def seguimiento(folio):
    folio = folio.strip().upper()  # "a1b2c3d4" y "A1B2C3D4" son el mismo folio
    try:
        with conectar() as conn:
            pedido = conn.execute(
                "SELECT " + COLUMNAS + " FROM pedidos WHERE folio = %s", (folio,)
            ).fetchone()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    if pedido is None:
        return jsonify({"servicio": "pedidos", "error": f"no existe el folio {folio}"}), 404
    # Si todavía no se entrega, flota dice en qué parada va (cambia cuando se suman pedidos).
    # Si flota no responde, el seguimiento sale igual, sin ese dato.
    if pedido["estado"] == "registrado" and not pedido["vehiculo"]:
        pedido["en_espera"] = lugar_en_cola(folio, pedido["medio"])
    if pedido["vehiculo"] and pedido["estado"] in ("registrado", "en_camino"):
        codigo, d = llamar_flota("GET", f"/asignaciones/{folio}")
        if codigo == 200 and d.get("parada"):
            pedido["parada"] = {**d["parada"], "estado_vehiculo": d["vehiculo"]["estado"]}
    return jsonify(con_siguientes(pedido))


@app.get("/metricas")
def metricas():
    """Números del dashboard (GET /metricas?dias=14): todo sale de NUESTRA base en una sola
    conexión, más el resumen de la flota. Lectura pública, como la lista de pedidos."""
    try:
        dias = int(request.args.get("dias", 14))
    except ValueError:
        dias = 14
    dias = max(1, min(dias, 90))
    # Pedidos del periodo: desde las 00:00 (hora de México) de hace `dias - 1` días.
    desde = """creado_en >= ((now() AT TIME ZONE 'America/Mexico_City')::date - %s + 1)
                             AT TIME ZONE 'America/Mexico_City'"""
    # Solo si de verdad es un número: hay pedidos viejos (de antes de la validación) con basura.
    numero_de = lambda campo: f"(CASE WHEN jsonb_typeof({campo}) = 'number' THEN ({campo})::text::numeric END)"
    total, km = numero_de("tarifa->'total'"), numero_de("paquete->'distancia_km'")
    contar = lambda expresion: (
        "SELECT " + expresion + " AS clave, count(*) AS n FROM pedidos WHERE " + desde +
        " GROUP BY 1 ORDER BY n DESC")
    try:
        with conectar() as conn:
            resumen = conn.execute(f"""
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE plan_b) AS plan_b,
                       count(*) FILTER (WHERE estado = 'entregado') AS entregados,
                       count(*) FILTER (WHERE estado <> 'cancelado') AS no_cancelados,
                       COALESCE(sum({total}) FILTER (WHERE estado <> 'cancelado'), 0) AS ingresos,
                       avg({total}) FILTER (WHERE estado <> 'cancelado') AS ticket,
                       avg({km}) AS km_promedio,
                       -- minutos de "registrado" a "entregado" (las fechas del historial están en hora de México)
                       avg(extract(epoch FROM (
                           (SELECT (e->>'fecha')::timestamp FROM jsonb_array_elements(historial) e
                             WHERE e->>'estado' = 'entregado' LIMIT 1)
                           - (creado_en AT TIME ZONE 'America/Mexico_City'))) / 60)
                         FILTER (WHERE estado = 'entregado') AS minutos_entrega
                FROM pedidos WHERE {desde}""", (dias,)).fetchone()
            por_dia = conn.execute("""
                SELECT to_char(d, 'YYYY-MM-DD') AS dia,
                       count(p.folio) AS pedidos,
                       count(p.folio) FILTER (WHERE p.estado = 'entregado') AS entregados
                FROM generate_series((now() AT TIME ZONE 'America/Mexico_City')::date - %s + 1,
                                     (now() AT TIME ZONE 'America/Mexico_City')::date, '1 day') d
                LEFT JOIN pedidos p ON (p.creado_en AT TIME ZONE 'America/Mexico_City')::date = d
                GROUP BY d ORDER BY d""", (dias,)).fetchall()
            grupos = {
                "estado": conn.execute(contar("estado"), (dias,)).fetchall(),
                "medio": conn.execute(contar("medio"), (dias,)).fetchall(),
                "prioridad": conn.execute(contar("paquete->>'prioridad'"), (dias,)).fetchall(),
                # Con qué se calculó la ruta DE VERDAD (no lo que se pidió): plan->>'fuente'.
                "ruta": conn.execute(contar("COALESCE(plan->>'fuente', 'sin_plan')"), (dias,)).fetchall(),
                "motor_elegido": conn.execute(contar("COALESCE(paquete->>'motor', 'ors')"), (dias,)).fetchall(),
                "clima": conn.execute(contar("paquete->>'clima'"), (dias,)).fetchall(),
                "clima_fuente": conn.execute(contar("COALESCE(paquete->'clima_info'->>'fuente', 'manual')"),
                                             (dias,)).fetchall(),
            }
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503

    # Flota: cómo están los vehículos AHORA (no depende del periodo). Si no responde, sin esa parte.
    codigo, d = llamar_flota("GET", "/vehiculos")
    flota = None
    if codigo == 200:
        en_uso = [v for v in d.get("vehiculos", []) if v["paradas"]]
        flota = {"por_tipo": d.get("resumen", {}),
                 "pedidos_por_vehiculo": round(sum(len(v["paradas"]) for v in en_uso) / len(en_uso), 2)
                 if en_uso else None}

    numero = lambda x, n=1: None if x is None else round(float(x), n)
    return jsonify({
        "servicio": "pedidos", "dias": dias, "desde": por_dia[0]["dia"] if por_dia else None,
        "resumen": {
            "total": resumen["total"], "entregados": resumen["entregados"], "plan_b": resumen["plan_b"],
            "ingresos_mxn": numero(resumen["ingresos"], 2), "ticket_promedio_mxn": numero(resumen["ticket"], 2),
            "km_promedio": numero(resumen["km_promedio"]),
            "minutos_entrega_promedio": numero(resumen["minutos_entrega"]),
        },
        "por_dia": por_dia,
        **{k: {f["clave"] or "sin_dato": f["n"] for f in filas} for k, filas in grupos.items()},
        "flota": flota,
    })


@app.get("/operador")
def operador():
    """La página la usa para saber si la clave que escribió el operador es buena.
    También vale una sesión de admin."""
    usuario, error = auth.requerir("admin")
    return error or jsonify({"servicio": "pedidos", "operador": True, "usuario": usuario})


@app.get("/mis-pedidos")
def mis_pedidos():
    """Los pedidos que creó la cuenta con sesión (para la vista del cliente)."""
    usuario, error = auth.requerir()
    if error:
        return error
    if not usuario.get("id"):   # la clave de operador no es una cuenta: no tiene pedidos propios
        return jsonify([])
    try:
        with conectar() as conn:
            filas = conn.execute("SELECT " + COLUMNAS + " FROM pedidos WHERE usuario_id = %s "
                                 "ORDER BY pedidos.creado_en DESC LIMIT 100", (usuario["id"],)).fetchall()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    for fila in filas:
        if fila["plan"]:
            fila["plan"].pop("trazo", None)
    return jsonify([con_siguientes(f) for f in filas])


@app.get("/repartidor/<clave>")
def repartidor(clave):
    """Vista del repartidor (SOLO con clave de operador): las paradas de SU vehículo en orden,
    con los datos de cada pedido, y el tramo que sigue (de donde está a la próxima parada).
    ?motor=dijkstra (por defecto) u ors: con qué se calcula ese tramo."""
    usuario, error = auth.requerir("admin", "repartidor")
    if error:
        return error
    clave = clave.strip().upper()
    if usuario["rol"] == "repartidor" and usuario["vehiculo"] != clave:
        return jsonify({"servicio": "pedidos", "error": f"solo puedes ver la ruta de tu vehículo ({usuario['vehiculo']})"}), 403
    motor = request.args.get("motor", "dijkstra")
    if motor not in ("ors", "dijkstra"):
        return jsonify({"servicio": "pedidos", "error": "motor debe ser ors o dijkstra"}), 400

    # 1) Flota: dónde está el vehículo y qué paradas le quedan (ya ordenadas).
    codigo, ruta = llamar_flota("GET", f"/vehiculos/{clave}/ruta")
    if codigo == 404:
        return jsonify({"servicio": "pedidos", "error": f"no existe el vehículo {clave}"}), 404
    if codigo != 200:
        return jsonify({"servicio": "pedidos", "error": f"flota no disponible ({ruta.get('error') or codigo})"}), 503

    # 2) Pedidos: lo que el repartidor necesita saber de cada paquete (de NUESTRA base).
    def leer_pedidos():
        folios = [p["folio"] for p in ruta["paradas"]]
        with conectar() as conn:
            return {f["folio"]: f for f in conn.execute(
                "SELECT folio, estado, paquete, tarifa FROM pedidos WHERE folio = ANY(%s)", (folios,))}
    try:
        filas = leer_pedidos()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503

    # 2b) Limpieza: paradas que flota tiene, pero que para NOSOTROS ya no van en el vehículo
    #     (pedido entregado/cancelado, o que ya no existe en nuestra base). Pasa si las dos
    #     bases se desincronizan (p. ej. se borró una y la otra no). Se le pide a flota que las quite.
    #     Un pedido que no existe y es de hace menos de 2 min NO se toca: puede que se esté
    #     creando en este momento (flota aparta el lugar ANTES de que el pedido se guarde).
    sobran = [p["folio"] for p in ruta["paradas"]
              if (filas.get(p["folio"]) or {}).get("estado") in ("entregado", "cancelado")
              or (p["folio"] not in filas and (p.get("segundos") or 0) > 120)]
    limpiadas = []
    for folio in sobran:
        codigo, _ = llamar_flota("DELETE", f"/asignaciones/{folio}?motivo=limpieza")
        if codigo == 200:
            limpiadas.append(folio)
    if limpiadas:
        id_peticion.log(f"{clave}: quité de la cola {len(limpiadas)} parada(s) que ya no van: {', '.join(limpiadas)}")
        codigo, ruta = llamar_flota("GET", f"/vehiculos/{clave}/ruta")   # cómo quedó el vehículo
        if codigo != 200:
            return jsonify({"servicio": "pedidos", "error": "flota no disponible"}), 503
        try:
            filas = leer_pedidos()
        except psycopg.Error:
            return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    paradas = []
    for p in ruta["paradas"]:
        fila = filas.get(p["folio"]) or {}
        paquete = fila.get("paquete") or {}
        paradas.append({
            **p,
            "estado": fila.get("estado"),
            "prioridad": paquete.get("prioridad"),
            "zona": paquete.get("zona_destino"),
            "fragil": bool(paquete.get("fragil")),
            "refrigerado": bool(paquete.get("refrigerado")),
            "peso_kg": paquete.get("peso_kg"),
            "total_mxn": (fila.get("tarifa") or {}).get("total"),
        })

    # 3) Rutas: el tramo de AHORA (de donde está el vehículo a la siguiente parada).
    #    Solo ese: los demás se calculan cuando toque (el repartidor puede ir más rápido o lento).
    tramo, nota = None, None
    siguiente = next((p for p in paradas if p["lat"] is not None), None)
    if siguiente:
        origen = {"lat": ruta["posicion"]["lat"], "lng": ruta["posicion"]["lng"]}
        try:
            r = requests.post(f"{RUTAS_URL}/plan", timeout=8, headers=id_peticion.cabeceras(),
                              json={"medio": ruta["vehiculo"]["tipo"], "origen": origen,
                                    "destino": {"lat": siguiente["lat"], "lng": siguiente["lng"]},
                                    "motor": motor})
            if r.status_code == 200:
                d = leer_json(r)
                tramo = {"hacia": siguiente["folio"],
                         **{c: d.get(c) for c in ("km", "minutos", "fuente", "aviso", "indicacion", "trazo")}}
            else:
                nota = f"rutas respondió {r.status_code}: sin trazo del tramo"
        except requests.RequestException as e:
            nota = f"rutas NO respondió ({type(e).__name__}): sin trazo del tramo"
    return jsonify({"servicio": "pedidos", "vehiculo": ruta["vehiculo"], "posicion": ruta["posicion"],
                    "almacen": ruta["almacen"], "ocupacion": ruta["ocupacion"], "motor": motor,
                    "paradas": paradas, "tramo": tramo, "nota": nota, "limpiadas": limpiadas})


@app.patch("/pedidos/<folio>")
def cambiar_estado(folio):
    usuario, error = auth.requerir("admin", "repartidor", "cliente")
    if error:
        return error
    folio = folio.strip().upper()
    datos = request.get_json(silent=True)
    nuevo = datos.get("estado") if isinstance(datos, dict) else None
    if nuevo not in TRANSICIONES:
        return jsonify({"servicio": "pedidos", "error": f"estado desconocido: {nuevo}",
                        "estados": list(TRANSICIONES)}), 400
    try:
        with conectar() as conn:
            fila = conn.execute("SELECT estado, medio, vehiculo, paquete, usuario_id FROM pedidos WHERE folio = %s",
                                (folio,)).fetchone()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    if fila is None:
        return jsonify({"servicio": "pedidos", "error": f"no existe el folio {folio}"}), 404
    actual = fila["estado"]
    # Quién puede hacer qué (además de que el paso sea válido):
    if usuario["rol"] == "repartidor" and (fila["vehiculo"] != usuario["vehiculo"]
                                           or nuevo not in ("en_camino", "entregado")):
        return jsonify({"servicio": "pedidos",
                        "error": "un repartidor solo marca en camino o entregado los pedidos de su vehículo"}), 403
    if (nuevo == "en_camino" and usuario["rol"] == "admin" and not usuario.get("por_clave")
            and not ADMIN_DESPACHA):
        # "En camino" significa que el vehículo SALIÓ: eso lo sabe el repartidor, no el admin.
        # (La clave de operador sí puede: la usan las páginas del gateway para simular al repartidor.)
        return jsonify({"servicio": "pedidos",
                        "error": "solo el repartidor del vehículo marca «en camino» cuando sale a ruta"}), 403
    if usuario["rol"] == "cliente" and (fila["usuario_id"] != usuario["id"] or nuevo != "cancelado"
                                        or actual != "registrado"):
        return jsonify({"servicio": "pedidos",
                        "error": "solo puedes cancelar tus propios pedidos, y antes de que salgan"}), 403
    if nuevo not in TRANSICIONES.get(actual, []):
        # 409 Conflict: la petición es válida, pero choca con el estado actual del pedido.
        return jsonify({"servicio": "pedidos", "estado": actual,
                        "error": f"no se puede pasar de {actual} a {nuevo}",
                        "siguientes": TRANSICIONES.get(actual, [])}), 409

    # 1) Primero la flota (si falla, el pedido NO cambia: o cambian los dos o ninguno).
    #    Se guarda cómo deshacer cada paso por si después falla la base (saga).
    vehiculo, deshacer, folios = fila["vehiculo"], [], [folio]
    if nuevo == "en_camino":
        # Sin vehículo no hay nada que despachar: el pedido espera en la cola hasta que se
        # libere uno (repartir_cola) o el admin lo asigne a mano (POST /pedidos/<folio>/asignar).
        if not vehiculo:
            return jsonify({"servicio": "pedidos",
                            "error": "el pedido todavía no tiene vehículo: está en la cola de espera",
                            "en_espera": lugar_en_cola(folio, fila["medio"])}), 409
        codigo, d = llamar_flota("PATCH", f"/asignaciones/{folio}", {"estado": "en_ruta"})
        if codigo != 200:
            for paso in reversed(deshacer):
                llamar_flota(*paso)
            return jsonify({"servicio": "pedidos",
                            "error": f"la flota no pudo dar salida a {vehiculo}: {d.get('error')}"}), 503
        # Sale el VEHÍCULO completo: todos los pedidos que lleva pasan a "en camino".
        folios = d.get("folios") or [folio]
        if not d.get("repetido"):  # si ya estaba en ruta, lo hizo otra petición: no se toca
            deshacer.append(("PATCH", f"/asignaciones/{folio}", {"estado": "apartado"}))
    elif vehiculo:  # entregado o cancelado: el vehículo queda libre para otro pedido
        # motivo=entregado: flota deja al vehículo en ese destino (de ahí sale a la siguiente parada).
        codigo, d = llamar_flota("DELETE", f"/asignaciones/{folio}?motivo={nuevo}")
        if codigo != 200:
            return jsonify({"servicio": "pedidos",
                            "error": f"no se pudo liberar {vehiculo}: {d.get('error')}. Intenta de nuevo"}), 503
        if d.get("liberado"):
            # Para deshacerlo: regresar ESTA parada, tal como estaba, a ese mismo vehículo
            # (y el vehículo a donde estaba antes de la entrega).
            deshacer.append(("POST", "/asignaciones",
                             {"folio": folio, "vehiculo": vehiculo, "estado": d.get("estado_vehiculo"),
                              "parada": d.get("parada"), "posicion": d.get("posicion_anterior")}))

    # 2) Luego la base. "AND estado = actual": si alguien lo cambió justo antes, no se pisa.
    try:
        with conectar() as conn:
            pedido = conn.execute(
                "UPDATE pedidos SET estado = %s, vehiculo = %s, historial = historial || jsonb_build_array("
                + EVENTO + ") WHERE folio = %s AND estado = %s RETURNING " + COLUMNAS,
                (nuevo, vehiculo, nuevo, firma(usuario), folio, actual),
            ).fetchone()
            # Los demás pedidos del vehículo que salió (en la MISMA transacción: o todos o ninguno).
            otros = [] if not pedido else [r["folio"] for r in conn.execute(
                "UPDATE pedidos SET estado = %s, historial = historial || jsonb_build_array(" + EVENTO + ") "
                "WHERE folio = ANY(%s) AND folio <> %s AND estado = 'registrado' RETURNING folio",
                (nuevo, nuevo, firma(usuario), folios, folio))]
        error = None if pedido else (
            jsonify({"servicio": "pedidos", "error": "el pedido cambió mientras tanto; vuelve a consultarlo"}), 409)
    except psycopg.Error:
        error = jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    if error:
        # Compensación: lo que se hizo en la flota se deshace, en orden inverso.
        for paso in reversed(deshacer):
            llamar_flota(*paso)
        id_peticion.log(f"folio={folio}: no se guardó {nuevo}; flota compensada ({len(deshacer)} paso(s))")
        return error
    id_peticion.log(f"folio={folio} cambió de {actual} a {nuevo} por {firma(usuario)}"
                    + (f" ({vehiculo})" if vehiculo else "")
                    + (f"; salieron con él: {', '.join(otros)}" if otros else ""))
    respuesta = con_siguientes(pedido)
    if otros:
        respuesta["salieron_con"] = otros
    if nuevo in ("entregado", "cancelado") and vehiculo:
        # Se liberó espacio en un vehículo: los pedidos que esperaban pueden salir de la cola.
        asignados = repartir_cola(f"se liberó espacio al {'entregar' if nuevo == 'entregado' else 'cancelar'} {folio}")
        if asignados:
            respuesta["asignados_de_la_cola"] = asignados
    return jsonify(respuesta)


@app.post("/pedidos/<folio>/asignar")
def asignar_a_mano(folio):
    """El admin le busca vehículo YA a un pedido de la cola (por si se liberó uno por fuera
    del flujo normal, o para reintentar después de que flota estuvo caída)."""
    usuario, error = auth.requerir("admin")
    if error:
        return error
    folio = folio.strip().upper()
    try:
        with conectar() as conn:
            fila = conn.execute("SELECT estado, medio, vehiculo, paquete FROM pedidos WHERE folio = %s",
                                (folio,)).fetchone()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    if fila is None:
        return jsonify({"servicio": "pedidos", "error": f"no existe el folio {folio}"}), 404
    if fila["estado"] != "registrado" or fila["vehiculo"]:
        return jsonify({"servicio": "pedidos", "error": "el pedido no está esperando vehículo",
                        "vehiculo": fila["vehiculo"], "estado": fila["estado"]}), 409
    clave, nota = asignar_desde_cola(folio, fila["medio"], fila["paquete"] or {},
                                     f"asignado a mano por {firma(usuario)}")
    if not clave:
        return jsonify({"servicio": "pedidos", "error": nota,
                        "en_espera": lugar_en_cola(folio, fila["medio"])}), \
            (409 if "no hay vehículos" in nota or "ya no estaba" in nota else 503)
    with conectar() as conn:
        pedido = conn.execute("SELECT " + COLUMNAS + " FROM pedidos WHERE folio = %s", (folio,)).fetchone()
    return jsonify(con_siguientes(pedido))


def tomar_pulso(nombre, url):
    """Llama a GET /salud de un servicio y mide cuánto tardó. Nunca lanza: si no responde,
    lo dice en el resultado (para eso es el panel)."""
    inicio = time.perf_counter()
    try:
        r = requests.get(f"{url}/salud", timeout=3)
        ms = round((time.perf_counter() - inicio) * 1000)
        cuerpo = leer_json(r)
        estado = "ok" if r.status_code == 200 and cuerpo.get("estado", "ok") == "ok" else "con problemas"
        return {"servicio": nombre, "estado": estado, "http": r.status_code, "ms": ms, "detalle": cuerpo}
    except requests.RequestException as e:
        ms = round((time.perf_counter() - inicio) * 1000)
        return {"servicio": nombre, "estado": "no responde", "http": None, "ms": ms,
                "detalle": {"error": type(e).__name__}}


@app.get("/sistema")
def sistema():
    """Salud de todos los servicios en una sola respuesta (solo admin), para el panel Sistema
    del front. Se consultan en paralelo: tarda lo que tarde el más lento (máximo 3 s)."""
    _, error = auth.requerir("admin")
    if error:
        return error
    destinos = {"recomendar": RECOMENDAR_URL, "rutas": RUTAS_URL, "clima": CLIMA_URL,
                "flota": FLOTA_URL, "asistente": ASISTENTE_URL}
    with ThreadPoolExecutor(max_workers=len(destinos)) as grupo:
        otros = list(grupo.map(lambda par: tomar_pulso(*par), destinos.items()))
    # pedidos se revisa a sí mismo (su base) y el gateway está vivo: por él llegó esta petición.
    inicio = time.perf_counter()
    try:
        with conectar() as conn:
            conn.execute("SELECT 1")
        base = "ok"
    except psycopg.Error:
        base = "no responde"
    propio = {"servicio": "pedidos", "estado": "ok" if base == "ok" else "con problemas", "http": 200,
              "ms": round((time.perf_counter() - inicio) * 1000), "detalle": {"base_de_datos": base}}
    gateway = {"servicio": "gateway", "estado": "ok", "http": 200, "ms": 0,
               "detalle": {"nota": "esta petición pasó por él"}}
    return jsonify({"servicio": "pedidos", "hora": datetime.now(MEXICO).strftime("%Y-%m-%d %H:%M:%S"),
                    "servicios": [gateway, propio] + otros})


@app.get("/peticiones/<id_buscado>")
def buscar_peticion(id_buscado):
    """El pedido que creó la petición con ese X-Request-ID (solo admin): para rastrear un
    pedido desde el ID que sale en los logs o en un mensaje de error."""
    _, error = auth.requerir("admin")
    if error:
        return error
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", id_buscado):
        return jsonify({"servicio": "pedidos", "error": "X-Request-ID inválido"}), 400
    try:
        with conectar() as conn:
            fila = conn.execute("SELECT " + COLUMNAS + " FROM pedidos WHERE paquete->'peticion'->>'id' = %s",
                                (id_buscado,)).fetchone()
    except psycopg.Error:
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503
    if fila is None:
        return jsonify({"servicio": "pedidos",
                        "error": "ningún pedido se creó con ese X-Request-ID"}), 404
    return jsonify(con_siguientes(fila))


@app.post("/pedidos")
def crear():
    cuerpo = request.get_json(silent=True)
    if not isinstance(cuerpo, dict):
        return jsonify({"servicio": "pedidos", "error": "el cuerpo debe ser JSON"}), 400

    recorrido = Recorrido(["gateway recibió la petición", "pedidos recibió el paquete"])
    # Sesión OPCIONAL: sin sesión se puede crear igual (la página del gateway); con sesión, el
    # pedido queda a nombre de esa cuenta. Un token vencido sí se avisa (401) para no perder el dueño.
    usuario, error_sesion = auth.quien()
    if error_sesion:
        return error_sesion

    # 0) Validar campo por campo. Con un dato mal no se llama a nadie ni se crea folio.
    paquete, errores = validar(cuerpo)
    if errores:
        recorrido.append(f"pedidos rechazó el paquete: {len(errores)} campo(s) con error")
        return jsonify({"servicio": "pedidos", "error": "hay datos inválidos",
                        "errores": errores, "recorrido": recorrido}), 400
    recorrido.append("pedidos validó el paquete")

    # 0.5) Idempotencia: si esta clave ya creó un pedido, se regresa ese y no se llama a nadie.
    clave = request.headers.get("Idempotency-Key")
    huella = None
    if clave is not None:
        if not CLAVE_VALIDA.match(clave):
            return jsonify({"servicio": "pedidos",
                            "error": "Idempotency-Key inválida (8 a 64 letras, números o guiones)"}), 400
        huella = huella_de(cuerpo)
        try:
            previo = buscar_por_clave(clave)
        except psycopg.Error:
            return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible",
                            "recorrido": recorrido}), 503
        if previo:
            return responder_repetido(previo, huella, recorrido)
    modelo = paquete.get("modelo") or "arbol"

    # 0.8) Clima: si viene "auto" (o no viene), se consulta el pronóstico a la hora de salida.
    paquete.pop("clima_info", None)  # el origen del clima lo decide pedidos, no el cliente
    for campo in ("traza", "decision", "peticion"):   # esto lo escribe pedidos, nunca el cliente
        paquete.pop(campo, None)
    if paquete["clima"] == "auto":
        clima, info, nota = consultar_clima(paquete.get("destino"), paquete["hora_salida"])
        recorrido.append(nota)
        if clima is None:
            clima = CLIMA_SI_FALLA
            info = {"fuente": "supuesto", "aviso": nota}
            recorrido.append(f"no se pudo saber el clima: se asume {CLIMA_SI_FALLA} (prudente)")
        paquete["clima"], paquete["clima_info"] = clima, info
    else:
        paquete["clima_info"] = {"fuente": "manual"}
        recorrido.append(f"se usa el clima escrito a mano ({paquete['clima']})")

    # 1) Distancia real: la mide rutas con el destino. El modelo decide con ella.
    paquete.pop("distancia_fuente", None)  # la fuente la decide pedidos, no el cliente
    destino = paquete.get("destino")
    if destino:
        try:
            km, fuente, nota = medir_distancia(destino, paquete["motor"])
        except DestinoInvalido as e:
            recorrido.append(f"rutas rechazó el destino: {e}")
            return jsonify({"servicio": "pedidos", "error": f"destino inválido: {e}",
                            "recorrido": recorrido}), 400
        recorrido.append(nota)
        if km is not None:
            paquete["distancia_km"], paquete["distancia_fuente"] = km, fuente
    if "distancia_km" in paquete and "distancia_fuente" not in paquete:
        # Sin destino (o rutas caído): se usa la distancia que mandó el cliente.
        paquete["distancia_fuente"] = "manual"
        recorrido.append("se usa la distancia escrita a mano")

    # 2) Medio: lo decide recomendar (con la distancia real).
    if "distancia_km" not in paquete:
        # Sin distancia no se le puede preguntar al modelo: plan B directo.
        pedido = {"folio": nuevo_folio(), "medio": MEDIO_POR_DEFECTO, "modelo": modelo,
                  "motivo": "no se pudo medir la distancia; se asignó el medio por defecto",
                  "plan_b": True, "alternativas": [MEDIO_POR_DEFECTO],
                  "decision": {"modelo": modelo, "plan_b": True,
                               "razon": "no se pudo medir la distancia"}}
        recorrido.append("sin distancia no se consulta al modelo → plan B")
        codigo = 503
    else:
        pedido, codigo, error = consultar_recomendar(paquete, modelo, recorrido)
        if error:
            return error

    # 2.5) Vehículo: se aparta en flota. Si no hay del medio elegido, flota prueba con las
    #      alternativas (los medios que también cumplen las reglas, en orden del modelo).
    #      Sin vehículo (no hay libres o flota caída) el pedido se crea igual: se le
    #      asigna uno al despacharlo.
    alternativas = pedido.get("alternativas") or [pedido["medio"]]
    medios = [pedido["medio"]] + [m for m in alternativas if m != pedido["medio"]]
    vehiculo, medio_asignado, nota, _, parada = apartar_vehiculo(pedido["folio"], medios, paquete)
    pedido["vehiculo"] = vehiculo["clave"] if vehiculo else None
    if vehiculo and medio_asignado != pedido["medio"]:
        nota += f": no había {pedido['medio']} libre, se cambió a {medio_asignado}"
        pedido["motivo"] += f"; no había {pedido['medio']} disponible: se asignó {medio_asignado}"
        pedido["medio"] = medio_asignado
    elif not vehiculo:
        nota += ": el pedido queda en la cola de espera (se le asigna vehículo en cuanto se libere uno)"
    recorrido.append(nota)

    # 3) Plan de entrega con rutas. Si falla, el pedido se crea igual, sin plan.
    pedido["plan"], nota = pedir_plan(pedido["medio"], paquete.get("destino"), paquete["motor"])
    recorrido.append(nota)

    # 3.5) Tarifa: con los km del plan (los del medio elegido); si no hay plan, con la distancia.
    km = pedido["plan"]["km"] if pedido["plan"] else paquete.get("distancia_km")
    pedido["tarifa"] = tarifa.calcular(pedido["medio"], km, paquete)
    if pedido["tarifa"]:
        recorrido.append(f"pedidos calculó la tarifa: ${pedido['tarifa']['total']} MXN"
                         + (" (plan B, " + pedido["medio"] + ")" if pedido["plan_b"] else ""))
    else:
        recorrido.append("sin distancia: no se calculó la tarifa")

    # 4) Guardar en la base. Si la base no responde, error claro (no se inventa un folio).
    def compensar():
        """Saga: el pedido NO se guardó, así que su vehículo no debe quedarse apartado."""
        if not pedido["vehiculo"]:
            return
        codigo, _ = llamar_flota("DELETE", f"/asignaciones/{pedido['folio']}")
        if codigo == 200:
            recorrido.append(f"compensación: se liberó {pedido['vehiculo']} (el pedido no se guardó)")
        else:
            recorrido.append(f"compensación FALLÓ: {pedido['vehiculo']} quedó apartado sin pedido")
            id_peticion.log(f"INCONSISTENCIA: {pedido['vehiculo']} apartado para {pedido['folio']}, que no existe")

    # Lo que el front muestra en "Cómo se calculó": cada paso con su hora, la decisión del
    # modelo y con qué IDs se puede rastrear la petición (X-Request-ID en los logs).
    paquete["traza"] = recorrido.traza() + [{
        "texto": "pedidos guardó el pedido en la base", "servicio": "pedidos",
        "ms": round((time.perf_counter() - recorrido.inicio) * 1000),
        "hora": datetime.now(MEXICO).strftime("%H:%M:%S")}]
    paquete["decision"] = pedido.get("decision")
    paquete["peticion"] = {"id": g.get("id_peticion"), "idempotency_key": clave}
    try:
        guardado = guardar(pedido, paquete, clave, huella, usuario)
    except psycopg.errors.UniqueViolation:
        # Dos peticiones con la misma clave llegaron al mismo tiempo y la otra guardó primero:
        # la base no dejó duplicar. Se regresa el pedido que sí se guardó.
        compensar()   # este intento apartó su propio vehículo: se devuelve
        previo = buscar_por_clave(clave) if clave else None
        if previo is None:
            raise
        return responder_repetido(previo, huella, recorrido)
    except psycopg.Error:
        compensar()
        recorrido.append("la base de datos NO respondió: el pedido no se guardó")
        return jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible",
                        "recorrido": recorrido}), 503
    recorrido.append("pedidos guardó el pedido en la base")
    id_peticion.log(f"folio={guardado['folio']} creado: {guardado['medio']}"
                    + (" (plan B)" if pedido["plan_b"] else "")
                    + (f", ${pedido['tarifa']['total']}" if pedido["tarifa"] else ""))

    respuesta = {**con_siguientes(guardado), "servicio": "pedidos", "recorrido": recorrido}
    if parada:
        respuesta["parada"] = parada
    if not pedido["plan_b"]:
        respuesta["preferido_por_modelo"] = pedido["preferido_por_modelo"]
        respuesta["corregido_por_reglas"] = pedido["corregido_por_reglas"]
    return jsonify(respuesta), codigo


# En Docker arranca gunicorn (ver gunicorn.conf.py, que también llama a crear_tabla).
# "python app.py" queda para probar en tu compu sin Docker.
if __name__ == "__main__":
    crear_tabla()
    app.run(host="0.0.0.0", port=8001)
