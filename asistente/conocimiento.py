"""
Lo que el asistente SABE del negocio (datos fijos), en un solo lugar.

Salen de los otros servicios; si cambian allá, se actualizan aquí:
  LIMITES      <- recomendar/reglas.py   (lo que cada medio puede llevar)
  CAPACIDAD    <- flota/app.py           (cuánto cabe en total, sumando sus pedidos)
  ZONAS        <- validacion de pedidos  (zona_destino)
Lo que CAMBIA (estado de un pedido, clima) NO vive aquí: se pregunta en vivo a pedidos y a clima.
"""

MEDIOS = {
    "bicicleta": "bicicleta", "bici": "bicicleta", "bicis": "bicicleta", "bicicletas": "bicicleta",
    "moto": "moto", "motos": "moto", "motocicleta": "moto",
    "camioneta": "camioneta", "camionetas": "camioneta", "camion": "camioneta",
    "dron": "dron", "drones": "dron",
}

# Lo que UN paquete puede pesar/medir/viajar en cada medio (reglas del negocio).
LIMITES = {
    "bicicleta": {"peso_kg": 8, "volumen_l": 40, "distancia_km": 7},
    "moto": {"peso_kg": 25, "volumen_l": 90, "distancia_km": 40},
    "camioneta": {"peso_kg": 1000, "volumen_l": 3000, "distancia_km": 1000},
    "dron": {"peso_kg": 2.5, "volumen_l": 12, "distancia_km": 15},
}
# Cuánto cabe en total en un vehículo (sumando sus pedidos) y cuántos hay en la flota.
CAPACIDAD = {
    "bicicleta": {"kg": 8, "litros": 40, "pedidos": 3, "vehiculos": 5},
    "moto": {"kg": 25, "litros": 90, "pedidos": 5, "vehiculos": 8},
    "camioneta": {"kg": 1000, "litros": 3000, "pedidos": 20, "vehiculos": 4},
    "dron": {"kg": 2.5, "litros": 12, "pedidos": 1, "vehiculos": 2},
}
RESTRICCIONES = [
    "Lo refrigerado solo va en camioneta.",
    "El dron no vuela de noche (21:00 a 6:00), ni con lluvia o viento fuerte, ni al centro.",
    "La bicicleta no entra a zona rural.",
]
ZONAS = {
    "centro": "el centro histórico de Morelia",
    "residencial": "las colonias de la ciudad",
    "periferia": "las orillas de Morelia y localidades pegadas (Tarímbaro, Charo, el aeropuerto)",
    "rural": "rancherías y comunidades alrededor de Morelia",
}
ALMACEN = "almacén del TecNM campus Morelia"
PRIORIDADES = {"normal": "normal", "mismo_dia": "mismo día", "mismo dia": "mismo día", "express": "express"}
ESTADOS = {
    "registrado": "registrado (todavía no sale del almacén)",
    "en_camino": "en camino",
    "entregado": "entregado",
    "cancelado": "cancelado",
}
