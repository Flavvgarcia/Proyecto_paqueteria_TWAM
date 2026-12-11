"""
Da de alta una cuenta desde la terminal (sin pasar por la app). Útil para el primer admin
o para crear repartidores antes de tener la pantalla de usuarios.

    docker compose exec pedidos python crear_usuario.py
    docker compose exec pedidos python crear_usuario.py --rol repartidor --vehiculo BICI-01

Pregunta lo que falte. La contraseña se escribe sin que se vea (getpass) y nunca se imprime.
Si el correo ya existe, le cambia la contraseña (sirve para "olvidé mi contraseña").
"""
import argparse
import getpass
import sys

from werkzeug.security import generate_password_hash

import auth
from app import conectar, crear_tabla


def preguntar(texto, actual=None):
    return actual if actual else input(texto).strip()


def main():
    p = argparse.ArgumentParser(description="Crear (o restablecer) una cuenta de usuario")
    p.add_argument("--nombre")
    p.add_argument("--email")
    p.add_argument("--rol", choices=auth.ROLES)
    p.add_argument("--vehiculo", help="solo para repartidor, p. ej. BICI-01")
    a = p.parse_args()

    crear_tabla()   # por si es la primera vez y la tabla no existe
    email = preguntar("Correo: ", a.email).lower()
    with conectar() as conn:
        existente = conn.execute("SELECT id, rol FROM usuarios WHERE email = %s", (email,)).fetchone()
    password = getpass.getpass("Contraseña (mín. 8): ")
    if len(password) < auth.MIN_PASSWORD:
        sys.exit("La contraseña debe tener al menos 8 caracteres.")
    if getpass.getpass("Repite la contraseña: ") != password:
        sys.exit("Las contraseñas no coinciden.")

    with conectar() as conn:
        if existente:
            conn.execute("UPDATE usuarios SET password_hash = %s, activo = TRUE WHERE id = %s",
                         (generate_password_hash(password), existente["id"]))
            conn.execute("DELETE FROM sesiones WHERE usuario_id = %s", (existente["id"],))
            print(f"Listo: se cambió la contraseña de {email} ({existente['rol']}).")
            return
        nombre = preguntar("Nombre: ", a.nombre)
        rol = preguntar("Rol (admin / repartidor / cliente): ", a.rol)
        if rol not in auth.ROLES:
            sys.exit(f"Rol inválido: {rol}")
        vehiculo = None
        if rol == "repartidor":
            vehiculo = preguntar("Vehículo (p. ej. BICI-01): ", a.vehiculo).upper()
            existe, problema = auth.vehiculo_existe(vehiculo)
            if problema:
                sys.exit(problema)
            if not existe:
                sys.exit(f"No existe el vehículo {vehiculo} en la flota.")
        conn.execute("INSERT INTO usuarios (nombre, email, password_hash, rol, vehiculo) VALUES (%s, %s, %s, %s, %s)",
                     (nombre, email, generate_password_hash(password), rol, vehiculo))
    print(f"Listo: cuenta creada para {email} ({rol}{', ' + vehiculo if vehiculo else ''}).")


if __name__ == "__main__":
    main()
