"""
Servicio FLOTA: el inventario de vehículos y QUÉ PEDIDOS lleva cada uno (sus paradas).
Tiene su PROPIA base (db-flota): ningún otro servicio la toca; le piden cosas por HTTP.

Un vehículo lleva VARIOS pedidos mientras le quepan (kg, litros, número de pedidos).
Un pedido nuevo se SUMA a un vehículo que todavía no sale si desviarse por él cuesta
poco (inserción más barata, ≤ DESVIO_MAX_KM); si no, aparta uno libre.

Estados de un vehículo:
    disponible ──1er pedido──► apartado ──despacho──► en_ruta
        ▲            (se le suman más)                    │
        └──────────── entrega/cancelación de su ÚLTIMA parada ┘
    (+ mantenimiento: fuera de servicio)

GET    /salud
GET    /vehiculos                 -> inventario: cada vehículo con sus paradas y ocupación
GET    /vehiculos/<clave>/ruta    -> vista del repartidor: dónde está el vehículo y sus paradas en orden
GET    /asignaciones/<folio>      -> vehículo y número de parada de un pedido
POST   /asignaciones              -> {"folio", "medios": [...], "kg", "litros", "destino": {lat, lng}, "solo": false}
                                     (o {"folio", "vehiculo": "MOTO-03", "parada": {...}, "estado"}: compensación)
PATCH  /asignaciones/<folio>      -> {"estado": "en_ruta"}: despacha el VEHÍCULO de ese pedido (con todos sus pedidos)
                                     {"estado": "apartado"}: deshace el despacho (compensación)
DELETE /asignaciones/<folio>      -> quita la parada; si era la última, el vehículo queda libre
       ?motivo=entregado          -> además, el vehículo queda "parado" ahí: su siguiente tramo sale de ese punto

Posición del vehículo (pos_lat, pos_lng): NULL = está en el almacén. Al entregar una parada
pasa a ser ese destino; al quedar libre regresa al almacén.
"""
import math
import os
import re

import psycopg
import requests
from flask import Flask, jsonify, request
from psycopg.rows import dict_row

import id_peticion

app = Flask(__name__)
app.json.ensure_ascii = False
id_peticion.instalar(app, "flota")

CONEXION = {
    "host": os.environ.get("POSTGRES_HOST", "localhost"),
    "dbname": os.environ.get("POSTGRES_DB", "flota"),
    "user": os.environ.get("POSTGRES_USER", "flota"),
    "password": os.environ.get("POSTGRES_PASSWORD", ""),
}
RUTAS_URL = os.environ.get("RUTAS_URL", "http://localhost:8003")
ALMACEN = {
    "lat": float(os.environ.get("ALMACEN_LAT") or "19.7229386"),
    "lng": float(os.environ.get("ALMACEN_LNG") or "-101.1858201"),
}
DESVIO_MAX_KM = float(os.environ.get("DESVIO_MAX_KM") or 3)
FACTOR_CALLES = 1.3   # por calle se recorre ~30 % más que en línea recta (como en rutas)

# Flota inicial: solo se carga si la tabla está vacía (la primera vez).
FLOTA_INICIAL = {"bicicleta": ("BICI", 5), "moto": ("MOTO", 8),
                 "camioneta": ("CAM", 4), "dron": ("DRON", 2)}
# Lo que cabe en cada vehículo, sumando todos sus pedidos: (kg, litros, pedidos).
# Los kg y litros son los mismos límites de recomendar/reglas.py.
CAPACIDAD = {"bicicleta": (8, 40, 3), "moto": (25, 90, 5),
             "camioneta": (1000, 3000, 20), "dron": (2.5, 12, 1)}
ESTADOS = ["disponible", "apartado", "en_ruta", "mantenimiento"]
FOLIO_VALIDO = re.compile(r"^[A-Z0-9]{4,12}$")

PARADA = """p.folio, p.orden, p.kg, p.litros, p.lat, p.lng, p.solo, p.km_acumulado, p.min_acumulado"""


def conectar():
    return psycopg.connect(**CONEXION, row_factory=dict_row, connect_timeout=3)


def crear_tablas():
    """Crea las tablas, migra las asignaciones viejas y carga la flota inicial si está vacía."""
    with conectar() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vehiculos (
                id      SERIAL PRIMARY KEY,
                clave   VARCHAR(20) UNIQUE NOT NULL,
                tipo    VARCHAR(20) NOT NULL,
                estado  VARCHAR(20) NOT NULL DEFAULT 'disponible',
                folio   VARCHAR(12),            -- versión anterior (1 pedido por vehículo); ya no se usa
                desde   TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Una fila por pedido que lleva un vehículo. UNIQUE(folio): un pedido, un vehículo.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS paradas (
                id            SERIAL PRIMARY KEY,
                vehiculo_id   INT NOT NULL REFERENCES vehiculos(id),
                folio         VARCHAR(12) UNIQUE NOT NULL,
                orden         INT NOT NULL DEFAULT 1,
                kg            REAL NOT NULL DEFAULT 0,
                litros        REAL NOT NULL DEFAULT 0,
                lat           DOUBLE PRECISION,
                lng           DOUBLE PRECISION,
                solo          BOOLEAN NOT NULL DEFAULT FALSE,   -- express: nadie se le suma
                km_acumulado  REAL,
                min_acumulado INT,
                desde         TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Dónde está el vehículo (última entrega). NULL = en el almacén.
        conn.execute("ALTER TABLE vehiculos ADD COLUMN IF NOT EXISTS pos_lat DOUBLE PRECISION")
        conn.execute("ALTER TABLE vehiculos ADD COLUMN IF NOT EXISTS pos_lng DOUBLE PRECISION")
        # Migración: cada asignación de la versión anterior pasa a ser una parada "1 de 1".
        # No se sabe su destino, así que va como "solo" (no se le suman otros).
        migradas = conn.execute("""
            INSERT INTO paradas (vehiculo_id, folio, orden, solo)
            SELECT id, folio, 1, TRUE FROM vehiculos WHERE folio IS NOT NULL
            ON CONFLICT (folio) DO NOTHING
        """).rowcount
        conn.execute("UPDATE vehiculos SET folio = NULL WHERE folio IS NOT NULL")
        if migradas:
            print(f"Migradas {migradas} asignaciones a la tabla paradas", flush=True)
        if conn.execute("SELECT count(*) AS n FROM vehiculos").fetchone()["n"] == 0:
            for tipo, (prefijo, cuantos) in FLOTA_INICIAL.items():
                for i in range(1, cuantos + 1):
                    conn.execute("INSERT INTO vehiculos (clave, tipo) VALUES (%s, %s)",
                                 (f"{prefijo}-{i:02d}", tipo))
            print("Flota inicial cargada:", {t: c for t, (_, c) in FLOTA_INICIAL.items()}, flush=True)


def error(mensaje, codigo, **extra):
    return jsonify({"servicio": "flota", "error": mensaje, **extra}), codigo


def sin_base():
    return error("la base de datos de la flota no está disponible", 503)


# ---------------------------------------------------------------------------
# Inserción más barata: ¿cuántos km extra cuesta meter una parada en la ruta de un vehículo?
# Se estima con línea recta × 1.3 (rápido, sin llamar a nadie); el orden fino lo da rutas.
# ---------------------------------------------------------------------------
def km_entre(a, b):
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(math.radians(b["lng"] - a["lng"]) / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h)) * FACTOR_CALLES


def insercion_mas_barata(paradas, nueva):
    """paradas: en su orden actual. Regresa (km_extra, posición) del mejor hueco.
    Meter la parada N entre A y B cuesta  d(A,N) + d(N,B) − d(A,B)  (lo que se agrega)."""
    puntos = [ALMACEN] + paradas
    mejor = None
    for i, anterior in enumerate(puntos):
        siguiente = puntos[i + 1] if i + 1 < len(puntos) else None
        extra = km_entre(anterior, nueva)
        if siguiente:
            extra += km_entre(nueva, siguiente) - km_entre(anterior, siguiente)
        if mejor is None or extra < mejor[0]:
            mejor = (extra, i)          # i = cuántas paradas quedan antes de la nueva
    return mejor


def cabe(tipo, ocupado, kg, litros):
    cap_kg, cap_l, cap_n = CAPACIDAD[tipo]
    return (ocupado["kg"] + kg <= cap_kg and ocupado["litros"] + litros <= cap_l
            and ocupado["n"] + 1 <= cap_n)


def reordenar(vehiculo_id, motor="ors"):
    """Le pide a rutas el mejor orden de TODAS las paradas del vehículo y su hora estimada.
    Si rutas no responde, se queda el orden de la inserción (sin hora estimada)."""
    with conectar() as conn:
        v = conn.execute("SELECT tipo, estado FROM vehiculos WHERE id = %s", (vehiculo_id,)).fetchone()
        ps = conn.execute("SELECT folio, lat, lng FROM paradas WHERE vehiculo_id = %s ORDER BY orden",
                          (vehiculo_id,)).fetchall()
    if not v or v["estado"] != "apartado" or not ps or any(p["lat"] is None for p in ps):
        return None
    try:
        r = requests.post(f"{RUTAS_URL}/recorrido", timeout=10, headers=id_peticion.cabeceras(),
                          json={"medio": v["tipo"], "motor": motor,
                                "paradas": [{"id": p["folio"], "lat": p["lat"], "lng": p["lng"]} for p in ps]})
        datos = r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        datos = {}
    if len(datos.get("paradas", [])) != len(ps):
        return "rutas no disponible: se queda el orden de la inserción"
    with conectar() as conn:
        for p in datos["paradas"]:
            conn.execute("UPDATE paradas SET orden = %s, km_acumulado = %s, min_acumulado = %s "
                         "WHERE folio = %s AND vehiculo_id = %s",
                         (p["orden"], p["km_acumulado"], p["min_acumulado"], p["id"], vehiculo_id))
    return f"rutas reordenó {len(ps)} parada(s): {datos.get('km')} km ({datos.get('fuente')})"


def parada_de(conn, folio):
    """La parada de un pedido, con su vehículo y cuántas paradas lleva ese vehículo."""
    return conn.execute(
        "SELECT " + PARADA + ", v.id AS vehiculo_id, v.clave, v.tipo, v.estado, v.pos_lat, v.pos_lng, "
        "(SELECT count(*) FROM paradas q WHERE q.vehiculo_id = v.id) AS total "
        "FROM paradas p JOIN vehiculos v ON v.id = p.vehiculo_id WHERE p.folio = %s", (folio,)).fetchone()


def respuesta_parada(p, **extra):
    return {"servicio": "flota",
            "vehiculo": {"clave": p["clave"], "tipo": p["tipo"], "estado": p["estado"]},
            "medio": p["tipo"],
            "parada": {"orden": p["orden"], "total": p["total"],
                       "km_acumulado": p["km_acumulado"], "min_acumulado": p["min_acumulado"]},
            **extra}


@app.get("/salud")
def salud():
    try:
        with conectar() as conn:
            n = conn.execute("SELECT count(*) AS n FROM vehiculos").fetchone()["n"]
        base = "ok"
    except psycopg.Error:
        n, base = None, "no responde"
    return jsonify({"servicio": "flota", "estado": "ok", "base_de_datos": base, "vehiculos": n,
                    "desvio_max_km": DESVIO_MAX_KM})


@app.get("/vehiculos")
def vehiculos():
    try:
        with conectar() as conn:
            filas = conn.execute("""
                SELECT v.clave, v.tipo, v.estado,
                       to_char(v.desde AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS') AS desde,
                       COALESCE(json_agg(json_build_object(
                           'folio', p.folio, 'orden', p.orden, 'kg', p.kg, 'litros', p.litros,
                           'solo', p.solo, 'min_acumulado', p.min_acumulado) ORDER BY p.orden)
                         FILTER (WHERE p.id IS NOT NULL), '[]'::json) AS paradas
                FROM vehiculos v LEFT JOIN paradas p ON p.vehiculo_id = v.id
                GROUP BY v.id ORDER BY v.tipo, v.clave
            """).fetchall()
    except psycopg.Error:
        return sin_base()
    resumen = {}
    for v in filas:
        cap_kg, cap_l, cap_n = CAPACIDAD[v["tipo"]]
        v["ocupacion"] = {"pedidos": len(v["paradas"]), "max_pedidos": cap_n,
                          "kg": round(sum(p["kg"] for p in v["paradas"]), 2), "max_kg": cap_kg,
                          "litros": round(sum(p["litros"] for p in v["paradas"]), 2), "max_litros": cap_l}
        cuenta = resumen.setdefault(v["tipo"], {e: 0 for e in ESTADOS} | {"total": 0, "pedidos": 0})
        cuenta[v["estado"]] += 1
        cuenta["total"] += 1
        cuenta["pedidos"] += len(v["paradas"])
    return jsonify({"servicio": "flota", "resumen": resumen, "vehiculos": filas,
                    "capacidad": {t: dict(zip(("kg", "litros", "pedidos"), c)) for t, c in CAPACIDAD.items()}})


@app.get("/vehiculos/<clave>/ruta")
def ruta_del_vehiculo(clave):
    """Lo que ve el repartidor: dónde está su vehículo y qué paradas le faltan, en orden."""
    clave = clave.strip().upper()
    try:
        with conectar() as conn:
            v = conn.execute("SELECT id, clave, tipo, estado, pos_lat, pos_lng, "
                             "to_char(desde AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS') AS desde "
                             "FROM vehiculos WHERE clave = %s", (clave,)).fetchone()
            if v is None:
                return error(f"no existe el vehículo {clave}", 404)
            # segundos: antigüedad de la parada (pedidos la usa para no limpiar una recién creada).
            paradas = conn.execute("SELECT " + PARADA + ", extract(epoch FROM now() - p.desde)::int AS segundos "
                                   "FROM paradas p WHERE p.vehiculo_id = %s ORDER BY p.orden",
                                   (v["id"],)).fetchall()
    except psycopg.Error:
        return sin_base()
    en_almacen = v["pos_lat"] is None
    posicion = ALMACEN if en_almacen else {"lat": v["pos_lat"], "lng": v["pos_lng"]}
    cap_kg, cap_l, cap_n = CAPACIDAD[v["tipo"]]
    return jsonify({
        "servicio": "flota",
        "vehiculo": {"clave": v["clave"], "tipo": v["tipo"], "estado": v["estado"], "desde": v["desde"]},
        "posicion": {**posicion, "en_almacen": en_almacen},
        "almacen": ALMACEN,
        "paradas": paradas,
        "ocupacion": {"pedidos": len(paradas), "max_pedidos": cap_n,
                      "kg": round(sum(p["kg"] for p in paradas), 2), "max_kg": cap_kg,
                      "litros": round(sum(p["litros"] for p in paradas), 2), "max_litros": cap_l},
    })


@app.get("/asignaciones/<folio>")
def ver_asignacion(folio):
    try:
        with conectar() as conn:
            p = parada_de(conn, folio.upper())
    except psycopg.Error:
        return sin_base()
    if p is None:
        return error(f"el pedido {folio} no tiene vehículo", 404)
    return jsonify(respuesta_parada(p))


def leer_carga(datos):
    """kg, litros y destino del pedido (validados). Lanza ValueError si algo no sirve."""
    kg, litros = float(datos.get("kg") or 0), float(datos.get("litros") or 0)
    if kg < 0 or litros < 0 or not (math.isfinite(kg) and math.isfinite(litros)):
        raise ValueError("kg y litros deben ser números positivos")
    destino = datos.get("destino")
    if destino is not None:
        destino = {"lat": float(destino["lat"]), "lng": float(destino["lng"])}
    return kg, litros, destino


def compensar_alta(conn, folio, datos):
    """Saga: vuelve a poner una parada que se quitó (porque el pedido no pudo cambiar de estado)."""
    p, estado = datos.get("parada") or {}, datos.get("estado", "apartado")
    if estado not in ("apartado", "en_ruta"):
        return error("estado inválido", 400)
    v = conn.execute("SELECT id, clave, tipo, estado FROM vehiculos WHERE clave = %s FOR UPDATE",
                     (datos["vehiculo"],)).fetchone()
    if v is None:
        return error(f"no existe el vehículo {datos['vehiculo']}", 404)
    if v["estado"] not in ("disponible", estado):
        return error(f"{v['clave']} está {v['estado']}: no se puede regresar la parada", 409)
    conn.execute("UPDATE paradas SET orden = orden + 1 WHERE vehiculo_id = %s AND orden >= %s",
                 (v["id"], p.get("orden", 1)))
    conn.execute("INSERT INTO paradas (vehiculo_id, folio, orden, kg, litros, lat, lng, solo, "
                 "km_acumulado, min_acumulado) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                 (v["id"], folio, p.get("orden", 1), p.get("kg", 0), p.get("litros", 0), p.get("lat"),
                  p.get("lng"), p.get("solo", False), p.get("km_acumulado"), p.get("min_acumulado")))
    conn.execute("UPDATE vehiculos SET estado = %s, desde = now() WHERE id = %s AND estado = 'disponible'",
                 (estado, v["id"]))
    if "posicion" in datos:   # la entrega se deshizo: el vehículo vuelve a donde estaba antes
        pos = datos["posicion"] or {}
        conn.execute("UPDATE vehiculos SET pos_lat = %s, pos_lng = %s WHERE id = %s",
                     (pos.get("lat"), pos.get("lng"), v["id"]))
    id_peticion.log(f"folio={folio} regresa a {v['clave']} (compensación)")
    return jsonify(respuesta_parada(parada_de(conn, folio))), 201


@app.post("/asignaciones")
def asignar():
    datos = request.get_json(silent=True) or {}
    folio = str(datos.get("folio", "")).upper()
    if not FOLIO_VALIDO.match(folio):
        return error("folio inválido", 400)
    try:
        kg, litros, destino = leer_carga(datos)
    except (TypeError, ValueError, KeyError):
        return error("kg, litros o destino inválidos", 400)
    solo = bool(datos.get("solo")) or destino is None   # sin destino no se puede agrupar
    vehiculo_id = None
    try:
        with conectar() as conn:
            # Idempotente: si el pedido ya tiene vehículo (p. ej. un reintento), se regresa ese.
            ya = parada_de(conn, folio)
            if ya:
                return jsonify(respuesta_parada(ya, repetido=True))
            if datos.get("vehiculo"):
                return compensar_alta(conn, folio, datos)

            medios = datos.get("medios")
            if not isinstance(medios, list) or not medios or not all(m in CAPACIDAD for m in medios):
                return error("medios debe ser una lista de: " + ", ".join(CAPACIDAD), 400)
            for medio in medios:
                # 1) ¿Algún vehículo apartado (que aún no sale) con espacio y poco desvío?
                if not solo:
                    # FOR UPDATE: mientras se decide, nadie más le suma pedidos a estos vehículos
                    # (si no, dos pedidos simultáneos podrían pasarse juntos de la capacidad).
                    candidatos = conn.execute(
                        "SELECT id, clave FROM vehiculos WHERE tipo = %s AND estado = 'apartado' "
                        "ORDER BY id FOR UPDATE", (medio,)).fetchall()
                    mejor = None
                    for v in candidatos:
                        ps = conn.execute("SELECT kg, litros, lat, lng, solo FROM paradas "
                                          "WHERE vehiculo_id = %s ORDER BY orden", (v["id"],)).fetchall()
                        if any(p["solo"] or p["lat"] is None for p in ps):
                            continue                      # lleva un express (o una parada sin destino)
                        ocupado = {"kg": sum(p["kg"] for p in ps), "litros": sum(p["litros"] for p in ps),
                                   "n": len(ps)}
                        if not cabe(medio, ocupado, kg, litros):
                            continue
                        extra, pos = insercion_mas_barata(ps, destino)
                        if extra <= DESVIO_MAX_KM and (mejor is None or extra < mejor[0]):
                            mejor = (extra, pos, v)
                    if mejor:
                        extra, pos, v = mejor
                        conn.execute("UPDATE paradas SET orden = orden + 1 WHERE vehiculo_id = %s AND orden > %s",
                                     (v["id"], pos))
                        conn.execute("INSERT INTO paradas (vehiculo_id, folio, orden, kg, litros, lat, lng, solo) "
                                     "VALUES (%s, %s, %s, %s, %s, %s, %s, FALSE)",
                                     (v["id"], folio, pos + 1, kg, litros, destino["lat"], destino["lng"]))
                        vehiculo_id, info = v["id"], {"se_sumo": True, "desvio_km": round(extra, 2)}
                        id_peticion.log(f"folio={folio} se suma a {v['clave']} (desvío {extra:.2f} km)")
                        break

                # 2) Si no, un vehículo libre. SKIP LOCKED: si otro pedido está apartando uno en este
                #    instante, se salta ese y toma el siguiente (nunca dos pedidos el mismo vehículo libre).
                if kg > CAPACIDAD[medio][0] or litros > CAPACIDAD[medio][1]:
                    continue
                v = conn.execute("""
                    UPDATE vehiculos SET estado = 'apartado', desde = now()
                    WHERE id = (SELECT id FROM vehiculos WHERE tipo = %s AND estado = 'disponible'
                                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING id, clave""", (medio,)).fetchone()
                if v:
                    conn.execute("INSERT INTO paradas (vehiculo_id, folio, orden, kg, litros, lat, lng, solo) "
                                 "VALUES (%s, %s, 1, %s, %s, %s, %s, %s)",
                                 (v["id"], folio, kg, litros, destino and destino["lat"],
                                  destino and destino["lng"], solo))
                    vehiculo_id, info = v["id"], {"se_sumo": False}
                    id_peticion.log(f"folio={folio} apartó {v['clave']}" + (" (va solo)" if solo else "")
                                    + (f" (no había {medios[0]})" if medio != medios[0] else ""))
                    break
    except psycopg.errors.UniqueViolation:
        # Dos peticiones del mismo pedido al mismo tiempo: la otra ganó. Se regresa la suya.
        with conectar() as conn:
            return jsonify(respuesta_parada(parada_de(conn, folio), repetido=True))
    except psycopg.Error:
        return sin_base()

    if vehiculo_id is None:
        id_peticion.log(f"folio={folio} sin vehículos con espacio de: {', '.join(medios)}")
        return error("no hay vehículos disponibles de: " + ", ".join(medios), 409, medios=medios)

    # Ya guardado: ahora se reordenan TODAS las paradas del vehículo (fuera de la transacción:
    # no se tiene bloqueada la base mientras se espera a rutas).
    nota = reordenar(vehiculo_id, datos.get("motor") if datos.get("motor") in ("ors", "dijkstra") else "ors")
    with conectar() as conn:
        p = parada_de(conn, folio)
    return jsonify(respuesta_parada(p, cambio_de_medio=p["tipo"] != medios[0], orden_ruta=nota, **info)), 201


@app.patch("/asignaciones/<folio>")
def despachar(folio):
    """Despacho del VEHÍCULO de este pedido (apartado -> en_ruta) o su compensación."""
    folio = folio.upper()
    nuevo = (request.get_json(silent=True) or {}).get("estado")
    antes = {"en_ruta": "apartado", "apartado": "en_ruta"}.get(nuevo)
    if antes is None:
        return error("estado debe ser en_ruta o apartado", 400)
    try:
        with conectar() as conn:
            p = parada_de(conn, folio)
            if p is None:
                return error(f"el pedido {folio} no tiene vehículo", 404)
            v = conn.execute("UPDATE vehiculos SET estado = %s, desde = now() WHERE id = %s AND estado = %s "
                             "RETURNING clave", (nuevo, p["vehiculo_id"], antes)).fetchone()
            if v is None:   # no cambió: ¿cómo está AHORA? (otra petición pudo cambiarlo hace un instante)
                p["estado"] = conn.execute("SELECT estado FROM vehiculos WHERE id = %s",
                                           (p["vehiculo_id"],)).fetchone()["estado"]
            folios = [r["folio"] for r in conn.execute(
                "SELECT folio FROM paradas WHERE vehiculo_id = %s ORDER BY orden", (p["vehiculo_id"],))]
    except psycopg.Error:
        return sin_base()
    if v is None:
        if p["estado"] == nuevo:      # ya estaba así: reintento u otra petición; no es error
            return jsonify({"servicio": "flota", "vehiculo": p["clave"], "estado": nuevo,
                            "folios": folios, "repetido": True})
        return error(f"{p['clave']} está {p['estado']}, no {antes}", 409)
    id_peticion.log(f"{p['clave']} -> {nuevo} con {len(folios)} pedido(s): {', '.join(folios)}")
    return jsonify({"servicio": "flota", "vehiculo": p["clave"], "estado": nuevo, "folios": folios})


@app.delete("/asignaciones/<folio>")
def liberar(folio):
    """Quita la parada del pedido (entregado o cancelado). Si era la última, el vehículo
    queda libre. Regresa la parada quitada, para poder regresarla si hace falta (saga).
    Con ?motivo=entregado (y el vehículo en ruta) el vehículo queda en ese destino."""
    folio = folio.upper()
    entregado = request.args.get("motivo") == "entregado"
    try:
        with conectar() as conn:
            p = parada_de(conn, folio)
            if p is None:
                return jsonify({"servicio": "flota", "liberado": None})   # idempotente
            conn.execute("SELECT id FROM vehiculos WHERE id = %s FOR UPDATE", (p["vehiculo_id"],))
            conn.execute("DELETE FROM paradas WHERE folio = %s", (folio,))
            antes = None if p["pos_lat"] is None else {"lat": p["pos_lat"], "lng": p["pos_lng"]}
            if entregado and p["estado"] == "en_ruta" and p["lat"] is not None:
                # El repartidor está ahora en ese destino: de ahí sale a la siguiente parada.
                conn.execute("UPDATE vehiculos SET pos_lat = %s, pos_lng = %s WHERE id = %s",
                             (p["lat"], p["lng"], p["vehiculo_id"]))
            # Renumerar las que quedan: 1, 2, 3...
            conn.execute("""UPDATE paradas q SET orden = n.nuevo FROM (
                                SELECT id, row_number() OVER (ORDER BY orden) AS nuevo
                                FROM paradas WHERE vehiculo_id = %s) n
                            WHERE q.id = n.id""", (p["vehiculo_id"],))
            quedan = conn.execute("SELECT count(*) AS n FROM paradas WHERE vehiculo_id = %s",
                                  (p["vehiculo_id"],)).fetchone()["n"]
            if quedan == 0:
                # Libre: regresa al almacén (posición NULL) para su siguiente viaje.
                conn.execute("UPDATE vehiculos SET estado = 'disponible', desde = now(), "
                             "pos_lat = NULL, pos_lng = NULL WHERE id = %s", (p["vehiculo_id"],))
    except psycopg.Error:
        return sin_base()
    id_peticion.log(f"folio={folio} sale de {p['clave']}" + (" (queda libre)" if quedan == 0 else f" (quedan {quedan})"))
    if quedan and p["estado"] == "apartado":
        reordenar(p["vehiculo_id"])     # aún no sale: se recalcula el orden sin esa parada
    parada = {k: p[k] for k in ("orden", "kg", "litros", "lat", "lng", "solo", "km_acumulado", "min_acumulado")}
    return jsonify({"servicio": "flota", "liberado": p["clave"], "estado_vehiculo": p["estado"],
                    "vehiculo_libre": quedan == 0, "parada": parada,
                    "posicion_anterior": antes})   # para deshacerlo (saga): dónde estaba antes


if __name__ == "__main__":
    crear_tablas()
    app.run(host="0.0.0.0", port=8005)
