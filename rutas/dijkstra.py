"""
Dijkstra sobre el grafo de calles de Morelia (OpenStreetMap), escrito a mano.

El grafo:  nodo = un punto de una calle (cruce o curva)   arista = tramo de calle entre dos nodos.
Peso de cada arista = SEGUNDOS que tarda el vehículo en recorrerla (metros / velocidad del tipo
de calle). Así "el camino más corto" es el más RÁPIDO, no solo el de menos metros.

Dijkstra, en palabras:
  1. El origen cuesta 0; todos los demás, infinito.
  2. Sacar de la cola de prioridad el nodo PENDIENTE más barato (heapq: siempre da el menor).
  3. Ese costo ya es definitivo (nadie puede llegar más barato: los pesos no son negativos).
  4. Para cada vecino: si llegar por aquí es más barato que lo que tenía, actualizarlo
     ("relajar" la arista), recordar de dónde vino y meterlo a la cola.
  5. Repetir hasta sacar el destino. El camino se reconstruye siguiendo "de dónde vino".
Costo: O((V + E) log V) con la cola de prioridad.
"""
import gzip
import heapq
import json
import math
from pathlib import Path

# Velocidad (km/h) por tipo de calle y perfil. None = ese vehículo no puede entrar ahí.
_AUTO = {"motorway": 80, "motorway_link": 45, "trunk": 60, "trunk_link": 40, "primary": 45,
         "primary_link": 35, "secondary": 40, "secondary_link": 30, "tertiary": 35,
         "tertiary_link": 30, "unclassified": 30, "residential": 25, "living_street": 10,
         "service": 15, "cycleway": None}
VELOCIDADES = {
    "auto": _AUTO,                                                     # moto (como ORS: perfil de auto)
    "carga": {t: (v * 0.85 if v else None) for t, v in _AUTO.items()},  # camioneta: un poco más lenta
    "bici": {t: (None if t.startswith("motorway") else 16 if t == "cycleway" else 15) for t in _AUTO},
}
PERFIL_DE_MEDIO = {"moto": "auto", "camioneta": "carga", "bicicleta": "bici"}
CELDA = 0.005   # tamaño de la cuadrícula para encontrar el nodo más cercano (~550 m)


def metros(a_lat, a_lng, b_lat, b_lng):
    lat1, lat2 = math.radians(a_lat), math.radians(b_lat)
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(math.radians(b_lng - a_lng) / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(h))


class Grafo:
    def __init__(self, datos):
        self.nodos = datos["nodos"]                    # [[lat, lng], ...]
        self.tipos = datos["tipos"]                    # nombre de cada tipo de calle
        self.fuente = datos.get("fuente", "")
        self.descargado = datos.get("descargado")
        # Lista de adyacencia: vecinos[i] = [(j, metros, tipo), ...]  (a dónde se puede ir desde i)
        self.vecinos = [[] for _ in self.nodos]
        for a, b, m, tipo, un_sentido in datos["aristas"]:
            self.vecinos[a].append((b, m, tipo))
            if not un_sentido:                         # doble sentido: también de b a a
                self.vecinos[b].append((a, m, tipo))
        self.aristas = len(datos["aristas"])
        # Cuadrícula: celda -> nodos que caen en ella (para no revisar los 80 mil nodos).
        self.celdas = {}
        for i, (lat, lng) in enumerate(self.nodos):
            if self.vecinos[i]:
                self.celdas.setdefault((int(lat // CELDA), int(lng // CELDA)), []).append(i)

    @classmethod
    def cargar(cls, ruta):
        """El grafo del archivo, o None si todavía no se ha descargado."""
        ruta = Path(ruta)
        if not ruta.exists():
            return None
        with gzip.open(ruta, "rt", encoding="utf-8") as f:
            return cls(json.load(f))

    def cercano(self, lat, lng):
        """El nodo de calle más cercano a un punto (y a cuántos metros está)."""
        ci, cj = int(lat // CELDA), int(lng // CELDA)
        for radio in range(0, 6):                      # celdas vecinas, en anillos cada vez más grandes
            candidatos = [n for di in range(-radio, radio + 1) for dj in range(-radio, radio + 1)
                          if max(abs(di), abs(dj)) == radio for n in self.celdas.get((ci + di, cj + dj), [])]
            if candidatos:
                mejor = min(candidatos, key=lambda n: metros(lat, lng, *self.nodos[n]))
                return mejor, metros(lat, lng, *self.nodos[mejor])
        return None, None

    def _dijkstra(self, s, objetivos, perfil):
        """Dijkstra desde el nodo s hasta que los `objetivos` tengan su costo definitivo.
        Regresa (segundos, metros, previo, explorados) por nodo."""
        velocidad = VELOCIDADES[perfil]
        # Velocidad (m/s) por tipo de calle; None = prohibido para este perfil.
        ms = [None if velocidad[nombre] is None else velocidad[nombre] / 3.6 for nombre in self.tipos]
        costo = [math.inf] * len(self.nodos)           # 1. todos en infinito...
        largo = [0.0] * len(self.nodos)                #    (metros del camino más rápido)
        previo = [-1] * len(self.nodos)
        costo[s] = 0.0                                 #    ...menos el origen
        pendientes = set(objetivos)
        cola, explorados = [(0.0, s)], 0
        while cola and pendientes:
            c, u = heapq.heappop(cola)                 # 2. el pendiente más barato
            if c > costo[u]:
                continue                               #    (entrada vieja: ya se encontró algo mejor)
            explorados += 1
            pendientes.discard(u)                      # 3. su costo ya es definitivo
            for v, m, tipo in self.vecinos[u]:
                if ms[tipo] is None:
                    continue                           # calle prohibida para este vehículo
                nuevo = c + m / ms[tipo]               # 4. relajar la arista
                if nuevo < costo[v]:
                    costo[v], largo[v], previo[v] = nuevo, largo[u] + m, u
                    heapq.heappush(cola, (nuevo, v))
        return costo, largo, previo, explorados

    def camino(self, origen, destino, perfil="auto"):
        """Camino más rápido entre dos puntos {"lat", "lng"}. Regresa un dict o None si no hay."""
        s, m_s = self.cercano(origen["lat"], origen["lng"])
        t, m_t = self.cercano(destino["lat"], destino["lng"])
        if s is None or t is None:
            return None
        costo, largo, previo, explorados = self._dijkstra(s, [t], perfil)
        if costo[t] == math.inf:
            return None                                # no hay camino (p. ej. calles desconectadas)
        camino, n = [], t
        while n != -1:                                 # 5. reconstruir: del destino hacia atrás
            camino.append(n)
            n = previo[n]
        camino.reverse()
        # Del punto exacto a la calle más cercana (y al final), a velocidad de calle residencial.
        extra = m_s + m_t
        trazo = ([[origen["lat"], origen["lng"]]] + [self.nodos[i] for i in camino]
                 + [[destino["lat"], destino["lng"]]])
        return {"km": (largo[t] + extra) / 1000, "minutos": (costo[t] + extra / (15 / 3.6)) / 60,
                "trazo": trazo, "nodos_explorados": explorados, "nodos_en_el_camino": len(camino)}

    def matriz(self, puntos, perfil="auto"):
        """km y minutos entre todos los puntos: UN Dijkstra por punto (de uno a muchos),
        en vez de uno por cada par. Regresa (km[i][j], minutos[i][j]); None si no hay camino."""
        pegados = [self.cercano(p["lat"], p["lng"]) for p in puntos]
        if any(n is None for n, _ in pegados):
            return None
        km, minutos = [], []
        for i, (s, m_s) in enumerate(pegados):
            costo, largo, _, _ = self._dijkstra(s, [n for n, _ in pegados], perfil)
            fila_km, fila_min = [], []
            for j, (t, m_t) in enumerate(pegados):
                if i == j:
                    fila_km.append(0.0)
                    fila_min.append(0.0)
                elif costo[t] == math.inf:
                    fila_km.append(None)
                    fila_min.append(None)
                else:
                    fila_km.append((largo[t] + m_s + m_t) / 1000)
                    fila_min.append((costo[t] + (m_s + m_t) / (15 / 3.6)) / 60)
            km.append(fila_km)
            minutos.append(fila_min)
        return km, minutos
