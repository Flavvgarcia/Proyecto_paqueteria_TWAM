"""
Usuarios, roles y sesiones (inicio de sesión). Vive en PEDIDOS porque es quien ya decide
quién puede cambiar estados; usa la MISMA base (db-pedidos), con dos tablas nuevas:

  usuarios   id, nombre, email (único), teléfono, password_hash, rol, vehiculo, activo
  sesiones   token_hash, usuario_id, creada_en, expira_en

Roles:
  admin       ve y cambia todo; da de alta repartidores y otros admins
  repartidor  ve SOLO la ruta de su vehículo y marca sus entregas (en camino / entregado)
  cliente     se registra solo; ve sus pedidos y puede cancelar los que aún no salen

Cómo funciona una sesión:
  1. POST /auth/login {email, password} -> {"token": "...", "usuario": {...}}
  2. El cliente manda el token en cada petición:  Authorization: Bearer <token>
  3. GET /auth/yo dice quién es (la app lo usa al abrir para saber si la sesión sigue viva)
  4. POST /auth/logout borra la sesión. También caduca sola (SESION_HORAS, 12 h por defecto).

Seguridad:
  - Contraseñas: hash scrypt (werkzeug, ya viene con Flask). Nunca se guardan ni se regresan.
  - Token: 32 bytes aleatorios (secrets). En la base se guarda solo su SHA-256: si alguien
    lee la tabla, no puede usar los tokens.
  - Login con error genérico ("correo o contraseña incorrectos") y el mismo trabajo exista
    o no el correo: no deja averiguar qué correos están registrados.
  - Compatibilidad: la clave de operador del .env (OPERADOR_CLAVE) sigue valiendo como admin,
    para que la página del gateway (index.html, repartidor.html) siga funcionando igual.
"""
import hashlib
import hmac
import os
import re
import secrets

import psycopg
import requests
from flask import Blueprint, has_request_context, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

import id_peticion

auth = Blueprint("auth", __name__)

ROLES = ("admin", "repartidor", "cliente")
OPERADOR_CLAVE = os.environ.get("OPERADOR_CLAVE", "")
SESION_HORAS = int(os.environ.get("SESION_HORAS", "12"))
FLOTA_URL = os.environ.get("FLOTA_URL", "http://localhost:8005")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TELEFONO = re.compile(r"^\d{10}$")
MIN_PASSWORD = 8
# Hash de una contraseña que nadie tiene: si el correo no existe, se revisa contra este,
# así el login tarda lo mismo exista o no el correo.
HASH_FALSO = generate_password_hash(secrets.token_hex(16))
# El que entra con la clave de operador (sin cuenta): cuenta como admin.
OPERADOR = {"id": None, "nombre": "Operador (clave)", "email": None, "rol": "admin",
            "vehiculo": None, "por_clave": True}

# Las funciones de app.py que se necesitan aquí se inyectan con configurar() para no
# importar app.py (evita una importación circular).
_conectar = None


def configurar(conectar):
    global _conectar
    _conectar = conectar


def crear_tablas(conn):
    """Se llama desde crear_tabla() de app.py, en la misma transacción."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id             SERIAL PRIMARY KEY,
            nombre         VARCHAR(120) NOT NULL,
            email          VARCHAR(160) NOT NULL UNIQUE,
            telefono       VARCHAR(20),
            password_hash  TEXT NOT NULL,
            rol            VARCHAR(20) NOT NULL CHECK (rol IN ('admin', 'repartidor', 'cliente')),
            vehiculo       VARCHAR(20),
            activo         BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
            -- un repartidor SIEMPRE tiene vehículo; los demás no
            CHECK ((rol = 'repartidor') = (vehiculo IS NOT NULL))
        )
    """)
    # Un vehículo, un repartidor activo (dos personas no manejan la misma bici a la vez).
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS usuarios_vehiculo_activo
                    ON usuarios (vehiculo) WHERE activo AND vehiculo IS NOT NULL""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sesiones (
            token_hash  CHAR(64) PRIMARY KEY,
            usuario_id  INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            creada_en   TIMESTAMPTZ NOT NULL DEFAULT now(),
            expira_en   TIMESTAMPTZ NOT NULL
        )
    """)
    conn.execute("DELETE FROM sesiones WHERE expira_en < now()")   # limpieza al arrancar
    # Primer admin, desde el .env (ADMIN_EMAIL / ADMIN_PASSWORD), solo si todavía no hay ninguno.
    email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if email and password:
        hay = conn.execute("SELECT 1 FROM usuarios WHERE rol = 'admin' LIMIT 1").fetchone()
        if not hay and len(password) >= MIN_PASSWORD:
            conn.execute("INSERT INTO usuarios (nombre, email, password_hash, rol) VALUES (%s, %s, %s, 'admin') "
                         "ON CONFLICT (email) DO NOTHING",
                         (os.environ.get("ADMIN_NOMBRE", "Administrador"), email, generate_password_hash(password)))


# ---------------------------------------------------------------------------------------------
# Quién hace la petición
# ---------------------------------------------------------------------------------------------
def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def publico(fila):
    """Lo que se puede mostrar de un usuario (nunca el hash de la contraseña)."""
    return {k: fila.get(k) for k in ("id", "nombre", "email", "telefono", "rol", "vehiculo", "activo", "creado_en")
            if k in fila}


def quien():
    """-> (usuario, None) si la petición trae credencial válida; (None, None) si no trae;
    (None, respuesta_401) si trae una que no sirve (token vencido o inventado)."""
    encabezado = request.headers.get("Authorization", "")
    if not encabezado.startswith("Bearer "):
        return None, None
    token = encabezado[len("Bearer "):].strip()
    if OPERADOR_CLAVE and hmac.compare_digest(token.encode(), OPERADOR_CLAVE.encode()):
        return dict(OPERADOR), None
    try:
        with _conectar() as conn:
            fila = conn.execute(
                "SELECT u.id, u.nombre, u.email, u.telefono, u.rol, u.vehiculo, u.activo, s.expira_en "
                "FROM sesiones s JOIN usuarios u ON u.id = s.usuario_id "
                "WHERE s.token_hash = %s AND s.expira_en > now() AND u.activo", (hash_token(token),)).fetchone()
    except psycopg.Error:
        return None, (jsonify({"servicio": "pedidos", "error": "la base de datos no está disponible"}), 503)
    if fila is None:
        r = jsonify({"servicio": "pedidos", "error": "la sesión no es válida o ya expiró: inicia sesión otra vez"})
        r.headers["WWW-Authenticate"] = "Bearer"
        return None, (r, 401)
    return publico(fila), None


def requerir(*roles):
    """-> (usuario, None) si hay sesión con uno de esos roles; si no, (None, respuesta de error).
      401 = sin sesión o sesión inválida      403 = con sesión, pero su rol no puede hacer esto"""
    usuario, error = quien()
    if error:
        return None, error
    if usuario is None:
        r = jsonify({"servicio": "pedidos", "error": "inicia sesión para hacer esto"})
        r.headers["WWW-Authenticate"] = "Bearer"
        return None, (r, 401)
    if roles and usuario["rol"] not in roles:
        return None, (jsonify({"servicio": "pedidos",
                               "error": f"tu cuenta ({usuario['rol']}) no puede hacer esto"}), 403)
    return usuario, None


def nueva_sesion(conn, usuario_id):
    token = secrets.token_urlsafe(32)
    fila = conn.execute(
        "INSERT INTO sesiones (token_hash, usuario_id, expira_en) VALUES (%s, %s, now() + make_interval(hours => %s)) "
        "RETURNING to_char(expira_en AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS') AS expira",
        (hash_token(token), usuario_id, SESION_HORAS)).fetchone()
    return token, fila["expira"]


def error(mensaje, codigo, **extra):
    return jsonify({"servicio": "pedidos", "error": mensaje, **extra}), codigo


def sin_base():
    return error("la base de datos no está disponible", 503)


# ---------------------------------------------------------------------------------------------
# Validación de los datos de una cuenta (registro y alta por el admin)
# ---------------------------------------------------------------------------------------------
def validar_cuenta(datos, parcial=False):
    """-> (limpio, errores). parcial=True: solo valida los campos que vienen (para PATCH)."""
    errores, limpio = {}, {}
    if not isinstance(datos, dict):
        return {}, {"cuerpo": "manda un objeto JSON"}
    if "nombre" in datos or not parcial:
        nombre = str(datos.get("nombre") or "").strip()
        if not 2 <= len(nombre) <= 120:
            errores["nombre"] = "escribe tu nombre (2 a 120 caracteres)"
        limpio["nombre"] = nombre
    if "email" in datos or not parcial:
        email = str(datos.get("email") or "").strip().lower()
        if not EMAIL.match(email) or len(email) > 160:
            errores["email"] = "escribe un correo válido"
        limpio["email"] = email
    if "password" in datos or not parcial:
        password = datos.get("password")
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            errores["password"] = f"la contraseña debe tener al menos {MIN_PASSWORD} caracteres"
        elif len(password) > 200:
            errores["password"] = "la contraseña es demasiado larga"
        else:
            limpio["password"] = password
    if datos.get("telefono") not in (None, ""):
        telefono = re.sub(r"[\s-]", "", str(datos["telefono"]))
        if not TELEFONO.match(telefono):
            errores["telefono"] = "el teléfono debe tener 10 dígitos"
        limpio["telefono"] = telefono
    return limpio, errores


def vehiculo_existe(clave):
    """Pregunta a flota si el vehículo existe. -> (True/False, None) o (None, mensaje si flota no responde)."""
    try:
        # Fuera de una petición web (script crear_usuario.py) no hay ID de petición que reenviar.
        cabeceras = id_peticion.cabeceras() if has_request_context() else {}
        r = requests.get(f"{FLOTA_URL}/vehiculos/{clave}/ruta", timeout=8, headers=cabeceras)
    except requests.RequestException:
        return None, "flota no responde: no se puede comprobar el vehículo"
    if r.status_code == 404:
        return False, None
    return (True, None) if r.status_code == 200 else (None, f"flota respondió {r.status_code}")


# ---------------------------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------------------------
@auth.post("/auth/login")
def login():
    datos = request.get_json(silent=True) or {}
    email = str(datos.get("email") or "").strip().lower()
    password = datos.get("password") if isinstance(datos.get("password"), str) else ""
    if not email or not password:
        return error("escribe tu correo y tu contraseña", 400)
    try:
        with _conectar() as conn:
            fila = conn.execute("SELECT * FROM usuarios WHERE email = %s", (email,)).fetchone()
            # Siempre se revisa un hash (el real o uno falso): tarda lo mismo exista o no el correo.
            correcta = check_password_hash(fila["password_hash"] if fila else HASH_FALSO, password)
            if not fila or not correcta:
                id_peticion.log("login fallido")
                return error("correo o contraseña incorrectos", 401)
            if not fila["activo"]:
                return error("tu cuenta está desactivada: habla con el administrador", 403)
            token, expira = nueva_sesion(conn, fila["id"])
    except psycopg.Error:
        return sin_base()
    id_peticion.log(f"inició sesión el usuario {fila['id']} ({fila['rol']})")
    return jsonify({"servicio": "pedidos", "token": token, "expira": expira, "usuario": publico(fila)})


@auth.post("/auth/registro")
def registro():
    """Cualquiera puede crear una cuenta, pero SIEMPRE de cliente. Inicia sesión de una vez."""
    limpio, errores = validar_cuenta(request.get_json(silent=True))
    if errores:
        return error("hay datos inválidos", 400, errores=errores)
    try:
        with _conectar() as conn:
            fila = conn.execute(
                "INSERT INTO usuarios (nombre, email, telefono, password_hash, rol) VALUES (%s, %s, %s, %s, 'cliente') "
                "ON CONFLICT (email) DO NOTHING RETURNING *",
                (limpio["nombre"], limpio["email"], limpio.get("telefono"),
                 generate_password_hash(limpio["password"]))).fetchone()
            if fila is None:
                return error("ya hay una cuenta con ese correo", 409, errores={"email": "ese correo ya está registrado"})
            token, expira = nueva_sesion(conn, fila["id"])
    except psycopg.Error:
        return sin_base()
    id_peticion.log(f"nueva cuenta de cliente: usuario {fila['id']}")
    return jsonify({"servicio": "pedidos", "token": token, "expira": expira, "usuario": publico(fila)}), 201


@auth.get("/auth/yo")
def yo():
    usuario, err = requerir()
    return err or jsonify({"servicio": "pedidos", "usuario": usuario})


@auth.post("/auth/logout")
def logout():
    encabezado = request.headers.get("Authorization", "")
    if encabezado.startswith("Bearer "):
        try:
            with _conectar() as conn:
                conn.execute("DELETE FROM sesiones WHERE token_hash = %s",
                             (hash_token(encabezado[len("Bearer "):].strip()),))
        except psycopg.Error:
            return sin_base()
    return jsonify({"servicio": "pedidos", "sesion": "cerrada"})   # idempotente: siempre "cerrada"


@auth.get("/usuarios")
def listar_usuarios():
    _, err = requerir("admin")
    if err:
        return err
    try:
        with _conectar() as conn:
            filas = conn.execute(
                "SELECT id, nombre, email, telefono, rol, vehiculo, activo, "
                "to_char(creado_en AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD HH24:MI:SS') AS creado_en "
                "FROM usuarios ORDER BY rol, nombre").fetchall()
    except psycopg.Error:
        return sin_base()
    return jsonify({"servicio": "pedidos", "usuarios": filas})


@auth.post("/usuarios")
def crear_usuario():
    """El admin da de alta cuentas de cualquier rol. Un repartidor necesita un vehículo que exista."""
    admin, err = requerir("admin")
    if err:
        return err
    datos = request.get_json(silent=True) or {}
    limpio, errores = validar_cuenta(datos)
    rol = datos.get("rol")
    if rol not in ROLES:
        errores["rol"] = f"rol debe ser uno de: {', '.join(ROLES)}"
    vehiculo = str(datos.get("vehiculo") or "").strip().upper() or None
    if rol == "repartidor" and not vehiculo:
        errores["vehiculo"] = "un repartidor necesita su vehículo (p. ej. BICI-01)"
    if rol != "repartidor":
        vehiculo = None
    if errores:
        return error("hay datos inválidos", 400, errores=errores)
    if vehiculo:
        existe, problema = vehiculo_existe(vehiculo)
        if problema:
            return error(problema, 503)
        if not existe:
            return error(f"no existe el vehículo {vehiculo}", 400, errores={"vehiculo": "ese vehículo no existe en la flota"})
    try:
        with _conectar() as conn:
            fila = conn.execute(
                "INSERT INTO usuarios (nombre, email, telefono, password_hash, rol, vehiculo) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
                (limpio["nombre"], limpio["email"], limpio.get("telefono"),
                 generate_password_hash(limpio["password"]), rol, vehiculo)).fetchone()
    except psycopg.errors.UniqueViolation as e:
        campo = "vehiculo" if "vehiculo" in str(e) else "email"
        mensaje = (f"{vehiculo} ya tiene un repartidor activo" if campo == "vehiculo"
                   else "ya hay una cuenta con ese correo")
        return error(mensaje, 409, errores={campo: mensaje})
    except psycopg.Error:
        return sin_base()
    id_peticion.log(f"el admin {admin['id']} dio de alta al usuario {fila['id']} ({rol})")
    return jsonify({"servicio": "pedidos", "usuario": publico(fila)}), 201


@auth.patch("/usuarios/<int:usuario_id>")
def editar_usuario(usuario_id):
    """El admin cambia nombre, teléfono, contraseña, vehículo o si la cuenta está activa.
    Desactivar una cuenta cierra todas sus sesiones."""
    admin, err = requerir("admin")
    if err:
        return err
    datos = request.get_json(silent=True) or {}
    limpio, errores = validar_cuenta({k: v for k, v in datos.items() if k in ("nombre", "telefono", "password")},
                                     parcial=True)
    if "activo" in datos and not isinstance(datos["activo"], bool):
        errores["activo"] = "activo debe ser true o false"
    if "activo" in datos and datos["activo"] is False and admin.get("id") == usuario_id:
        errores["activo"] = "no puedes desactivar tu propia cuenta"
    vehiculo = str(datos.get("vehiculo") or "").strip().upper() if "vehiculo" in datos else None
    if errores:
        return error("hay datos inválidos", 400, errores=errores)
    try:
        with _conectar() as conn:
            actual = conn.execute("SELECT * FROM usuarios WHERE id = %s", (usuario_id,)).fetchone()
            if actual is None:
                return error(f"no existe el usuario {usuario_id}", 404)
            if vehiculo is not None and actual["rol"] != "repartidor":
                return error("solo los repartidores tienen vehículo", 400, errores={"vehiculo": "este usuario no es repartidor"})
            if vehiculo:
                existe, problema = vehiculo_existe(vehiculo)
                if problema:
                    return error(problema, 503)
                if not existe:
                    return error(f"no existe el vehículo {vehiculo}", 400, errores={"vehiculo": "ese vehículo no existe"})
            cambios = {}
            if "nombre" in limpio:
                cambios["nombre"] = limpio["nombre"]
            if "telefono" in limpio:
                cambios["telefono"] = limpio["telefono"]
            if "password" in limpio:
                cambios["password_hash"] = generate_password_hash(limpio["password"])
            if vehiculo:
                cambios["vehiculo"] = vehiculo
            if "activo" in datos:
                cambios["activo"] = datos["activo"]
            if not cambios:
                return error("no hay nada que cambiar", 400)
            asignaciones = ", ".join(f"{k} = %s" for k in cambios)
            fila = conn.execute(f"UPDATE usuarios SET {asignaciones} WHERE id = %s RETURNING *",
                                (*cambios.values(), usuario_id)).fetchone()
            if cambios.get("activo") is False or "password_hash" in cambios:
                conn.execute("DELETE FROM sesiones WHERE usuario_id = %s", (usuario_id,))
    except psycopg.errors.UniqueViolation:
        return error(f"{vehiculo} ya tiene un repartidor activo", 409, errores={"vehiculo": "ese vehículo ya está asignado"})
    except psycopg.Error:
        return sin_base()
    id_peticion.log(f"el admin {admin['id']} editó al usuario {usuario_id}: {', '.join(cambios)}")
    return jsonify({"servicio": "pedidos", "usuario": publico(fila)})
