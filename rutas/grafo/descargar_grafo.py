"""
Descarga UNA vez las calles de Morelia de OpenStreetMap y las guarda como grafo:
    nodos   = cruces y puntos de las calles (lat, lng)
    aristas = tramos de calle entre dos nodos (metros, tipo de calle, si es de un sentido)

Se corre dentro del contenedor de rutas (ya tiene Python, requests e internet):

    docker compose run --rm -v "${PWD}/rutas/grafo:/app/grafo" rutas python grafo/descargar_grafo.py

Deja rutas/grafo/morelia.json.gz (unos pocos MB). Luego:  docker compose up -d --build rutas
Datos: © colaboradores de OpenStreetMap (licencia ODbL).
"""
import gzip
import json
import math
import sys
import time
from pathlib import Path

import requests

# Rectángulo que cubre Morelia, el TecNM y el aeropuerto: (sur, oeste, norte, este)
ZONA = (19.60, -101.33, 19.87, -100.98)
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter"]
# Tipos de calle que sirven para repartir (sin caminos privados, veredas ni brechas).
TIPOS = ["motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
         "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified",
         "residential", "living_street", "service", "cycleway"]
SALIDA = Path(__file__).resolve().parent / "morelia.json.gz"


def metros(a, b):
    """Distancia en metros entre dos (lat, lng) (fórmula de Haversine)."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(h))


def descargar():
    consulta = f"""
        [out:json][timeout:180];
        way["highway"~"^({'|'.join(TIPOS)})$"]
           ["access"!~"^(private|no)$"]["service"!~"^(parking_aisle|driveway)$"]
           ({ZONA[0]},{ZONA[1]},{ZONA[2]},{ZONA[3]});
        (._;>;);
        out body;"""
    for url in OVERPASS:
        print(f"Descargando calles de {url} (puede tardar 1-2 min)...", flush=True)
        try:
            r = requests.post(url, data={"data": consulta}, timeout=240,
                              headers={"User-Agent": "plataforma-entregas-tecnm/1.0 (proyecto escolar)"})
            if r.status_code == 200:
                return r.json()
            print(f"  respondió {r.status_code}; pruebo otro servidor", flush=True)
        except requests.RequestException as e:
            print(f"  no respondió ({type(e).__name__}); pruebo otro servidor", flush=True)
        time.sleep(3)
    sys.exit("No se pudo descargar de ningún servidor de Overpass. Intenta en unos minutos.")


def construir(datos):
    """Convierte la respuesta de OpenStreetMap en listas compactas de nodos y aristas."""
    coords = {e["id"]: (e["lat"], e["lon"]) for e in datos["elements"] if e["type"] == "node"}
    indice, nodos, aristas = {}, [], []

    def idx(osm_id):
        if osm_id not in indice:
            indice[osm_id] = len(nodos)
            lat, lng = coords[osm_id]
            nodos.append([round(lat, 6), round(lng, 6)])
        return indice[osm_id]

    for e in datos["elements"]:
        if e["type"] != "way" or e.get("tags", {}).get("highway") not in TIPOS:
            continue
        tags = e["tags"]
        tipo = TIPOS.index(tags["highway"])
        # Un sentido: oneway=yes (o -1 = al revés). Las glorietas también son de un sentido.
        sentido = tags.get("oneway", "")
        un_sentido = sentido in ("yes", "true", "1", "-1") or tags.get("junction") == "roundabout"
        ids = [n for n in e["nodes"] if n in coords]
        if sentido == "-1":
            ids.reverse()
        for a, b in zip(ids, ids[1:]):
            m = metros(coords[a], coords[b])
            # [desde, hasta, metros, tipo de calle, 1 si solo se puede ir de "desde" a "hasta"]
            aristas.append([idx(a), idx(b), round(m, 1), tipo, 1 if un_sentido else 0])
    return {"fuente": "© colaboradores de OpenStreetMap (ODbL)", "zona": ZONA, "tipos": TIPOS,
            "descargado": time.strftime("%Y-%m-%d"), "nodos": nodos, "aristas": aristas}


if __name__ == "__main__":
    grafo = construir(descargar())
    with gzip.open(SALIDA, "wt", encoding="utf-8") as f:
        json.dump(grafo, f, separators=(",", ":"))
    print(f"Listo: {len(grafo['nodos']):,} nodos y {len(grafo['aristas']):,} tramos de calle "
          f"-> {SALIDA.name} ({SALIDA.stat().st_size / 1e6:.1f} MB)")
