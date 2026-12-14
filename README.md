# Plataforma de entregas — microservicios

Backend de una plataforma de paquetería en Morelia. Recibe un paquete y hace lo siguiente:

- Mide la distancia real hasta el destino.
- Consulta el clima a la hora de salida.
- Recomienda el medio de transporte con un modelo de aprendizaje automático (árbol, random forest o red neuronal) y aplica las reglas del negocio.
- **Acomoda el pedido en un vehículo de la flota**, junto con otros que van a la misma zona.
- Calcula la ruta, la tarifa y el orden de entrega, y guarda el pedido con su folio para darle seguimiento.
- Tiene un **asistente** (chat) entrenado con un corpus de preguntas, que contesta con datos reales del pedido.

Las rutas se calculan con **OpenRouteService** o con **nuestro propio Dijkstra**, que corre sobre el
mapa de calles de Morelia (OpenStreetMap). La página tiene un interruptor para elegir cuál usar.

Corre como **nueve contenedores** con Docker Compose:

```
                                      ┌──► recomendar :8002  (modelos + reglas)
                                      ├──► rutas :8003       (ORS + Dijkstra propio + 2-opt)
navegador ──► gateway :8080 ─┬──► pedidos :8001
               (nginx)       │        ├──► clima :8004       (Open-Meteo)
                             │        ├──► flota :8005 ──► rutas  (orden de paradas)
                             │        │      └──► db-flota        (PostgreSQL 16)
                             │        └──► db-pedidos             (PostgreSQL 16)
                             └──► asistente :8006 ──► pedidos, clima  (chat con el corpus)
```

El cliente solo conoce el **puerto 8080**. Los demás servicios viven en la red interna de
Compose y no se publican hacia afuera.

## Contenido

- [Servicios](#servicios)
- [Qué pasa al crear un pedido](#qué-pasa-al-crear-un-pedido)
- [Requisitos y configuración](#requisitos)
- [Cómo correrlo](#cómo-correrlo)
- [La página y la vista del repartidor](#la-página)
- [Flota: varios pedidos por vehículo](#flota-varios-pedidos-por-vehículo)
- [Rutas: ORS, Dijkstra propio y 2-opt](#rutas-ors-dijkstra-propio-y-2-opt)
- [Clima, tarifa e idempotencia](#clima)
- [Asistente (chat con el corpus)](#asistente-chat-con-el-corpus)
- [Rutas del gateway](#rutas-del-gateway)
- [Fallos parciales](#fallos-parciales)
- [Patrones de diseño](#patrones-de-diseño)
- [Problemas comunes](#problemas-comunes)

## Servicios

| Servicio | Qué hace | Tecnología |
|---|---|---|
| `gateway` | Sirve las páginas (`/` y `/repartidor.html`), reparte la API, CORS, límites de peticiones e ID de petición | nginx 1.27 |
| `pedidos` | Valida el paquete y coordina a todos los servicios. También guarda el pedido, la tarifa, los estados y la vista del repartidor | Flask + gunicorn + psycopg |
| `recomendar` | Carga los modelos `.joblib`, calcula probabilidades, aplica `reglas.py` y da alternativas | Flask + gunicorn + scikit-learn 1.9.0 |
| `rutas` | Distancia por calle, plan de entrega, tramos con Dijkstra y orden de varias paradas | Flask + gunicorn + ORS + Dijkstra propio |
| `clima` | Clima pronosticado a la hora de salida (despejado / lluvia / viento fuerte) | Flask + gunicorn + Open-Meteo |
| `flota` | Inventario de vehículos: qué pedidos lleva cada uno, en qué orden y dónde va | Flask + gunicorn + psycopg |
| `asistente` | Chat: entiende la pregunta con un clasificador entrenado con el corpus y contesta con datos de `pedidos` y `clima` | Flask + gunicorn + scikit-learn 1.9.0 |
| `db-pedidos` | Base de datos **solo** de `pedidos` | PostgreSQL 16 |
| `db-flota` | Base de datos **solo** de `flota` | PostgreSQL 16 |

## Qué pasa al crear un pedido

```
0.   pedidos valida el paquete campo por campo  ── con errores: 400, no se llama a nadie
0.5  ¿ya se usó esta Idempotency-Key?           ── sí: se regresa el pedido original
0.8  clima: pronóstico a la hora de salida      ── si no responde: se asume lluvia (lo prudente)
1.   rutas mide la distancia real (km en auto)  ── el modelo decide con ella
2.   recomendar sugiere el medio                ── si no responde: plan B (camioneta)
2.5  flota acomoda el pedido en un vehículo     ── se suma a uno que va a esa zona o aparta uno libre
3.   rutas calcula el plan para ese medio       ── si no responde: pedido sin plan
3.5  pedidos calcula la tarifa                  ── con los km del plan
4.   pedidos guarda el pedido en PostgreSQL     ── estado "registrado"
```

Cada respuesta incluye un `recorrido` con los pasos que se siguieron y en cuál falló algo.
Si el paso 4 falla, se le devuelve el vehículo a flota (saga, ver [Flota](#flota-varios-pedidos-por-vehículo)).

## Requisitos

- Docker Desktop abierto, con el motor corriendo (`docker version` debe mostrar la sección **Server**).
- (Opcional) Una clave gratuita de [OpenRouteService](https://openrouteservice.org). Si no la pones,
  `rutas` usa nuestro Dijkstra, y si tampoco puede, estima la distancia (línea recta × 1.3).
  Siempre dice cuál usó en el campo `"fuente"`.

## Configuración (`.env`)

Copia la plantilla y llena tus valores. **El `.env` no se sube a Git** (está en `.gitignore`).

```powershell
Copy-Item .env.example .env
```

| Variable | Obligatoria | Para qué |
|---|---|---|
| `POSTGRES_PASSWORD` | **Sí** | Contraseña de las dos bases (pedidos y flota). Sin ella, Compose no arranca |
| `POSTGRES_DB`, `POSTGRES_USER` | No (`pedidos`) | Nombre de la base de pedidos y de su usuario |
| `OPERADOR_CLAVE` | No | Clave maestra (cuenta como admin). La usan `index.html` y `repartidor.html`. Vacía = desactivada |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | No | Primer administrador: se crea al arrancar si todavía no hay ninguno (contraseña de 8+ caracteres) |
| `ADMIN_NOMBRE` | No (`Administrador`) | Nombre de ese administrador |
| `SESION_HORAS` | No (`12`) | Cuánto dura una sesión antes de pedir login otra vez |
| `ADMIN_DESPACHA` | No (`0`) | Con `1`, el admin también puede marcar «en camino» (para demos sin repartidor) |
| `ORS_API_KEY` | No | Clave de OpenRouteService |
| `ALMACEN_LAT`, `ALMACEN_LNG` | No | Punto de salida. Por defecto, el TecNM Morelia (19.7229386, -101.1858201) |
| `DESVIO_MAX_KM` | No (`3`) | Cuántos km extra se acepta desviar un vehículo para sumarle un pedido |

## Cómo correrlo

Desde la raíz del repositorio:

```powershell
docker compose up --build -d
```

Luego abre **http://localhost:8080**, llena el formulario y crea un pedido.

> Al arrancar, `recomendar` tarda unos 20–30 s en cargar y "calentar" los modelos (el bosque pesa 51 MB).
> Si su pastilla sale en rojo justo después de arrancar, espera un momento y dale a **Revisar**.

Para apagarlo: `docker compose down`. Los pedidos y la flota se conservan en los volúmenes
`datos-pedidos` y `datos-flota`. Con `docker compose down -v` **sí** se borran. Si vas a borrarlos,
borra los dos juntos para que no queden desincronizados.

### Repartido en 4 máquinas

`docker-compose.distribuido.yml` reparte los servicios en 4 computadoras de la **misma red**.
Cada una corre el mismo archivo con **su perfil** y solo levanta lo suyo; nadie tiene que borrar nada.

| Máquina | Servicios | Puertos que abre | Comando |
|---|---|---|---|
| 1 | gateway, pedidos, db-pedidos | 8080, 8001 | `docker compose -f docker-compose.distribuido.yml --profile maquina1 up -d --build` |
| 2 | flota, db-flota | 8005 | `... --profile maquina2 up -d --build` |
| 3 | rutas, clima | 8003, 8004 | `... --profile maquina3 up -d --build` |
| 4 | recomendar, asistente | 8002, 8006 | `... --profile maquina4 up -d --build` |

1. **Las 4 conectadas a la misma red.** Cada quien saca su IP con `ipconfig` ("Dirección IPv4").
2. **El mismo `.env` en las 4**, con `IP_MAQUINA1` … `IP_MAQUINA4` (ver `.env.example`). Si falta una,
   Compose no arranca y dice cuál. `POSTGRES_PASSWORD` la usan la 1 y la 2; `ORS_API_KEY`, la 3.
   El mapa de calles para Dijkstra (`rutas/grafo/morelia.json.gz`) va en la **máquina 3**.
3. **Abrir en el firewall** los puertos de esa máquina (PowerShell **como administrador**), por ejemplo en la 3:
   ```powershell
   New-NetFirewallRule -DisplayName "Llevo 8003-8004" -Direction Inbound -Protocol TCP -LocalPort 8003,8004 -Action Allow
   ```
4. **Levantar en orden:** 3 y 4 primero, luego la 2 y al final la 1 (la 1 llama a todas).
5. **Probar desde la máquina 1:** `curl.exe http://localhost:8080/salud/rutas` (y `/salud/flota`, etc.),
   o el panel **Sistema** del front, que muestra si cada servicio responde y cuánto tarda.
6. **El front** se conecta a la máquina 1: `URL_BACKEND=http://<IP_MAQUINA1>:8080`.

Cómo funciona: los servicios ya se buscan por variables (`RUTAS_URL`, `FLOTA_URL`...), así que solo
cambian a `http://<IP>:<puerto>`. El gateway usa el mismo `gateway/nginx.conf`; al arrancar, un `sed`
cambia los destinos de los servicios de otras máquinas por su IP. Cada base vive con su servicio y no se abre a la red.

- Si no se ven entre sí, revisa el firewall. Muchas redes escolares **aíslan** a los equipos entre sí:
  en ese caso conéctense todos al hotspot de un celular.
- Con los puertos abiertos, cualquiera en esa red puede llamar a un servicio directamente, sin pasar por
  el gateway ni sus límites. Es aceptable para una demo en una red de confianza.

### Mapa de calles (para Dijkstra)

El mapa ya viene en el repositorio: `rutas/grafo/morelia.json.gz` (~1.7 MB). Son las calles de Morelia
descargadas una sola vez de OpenStreetMap. Para volver a descargarlo, por ejemplo para actualizar las calles:

```powershell
docker compose run --rm -v "${PWD}/rutas/grafo:/app/grafo" rutas python grafo/descargar_grafo.py
docker compose up -d --build rutas
```

`GET /salud/rutas` muestra cuántos nodos y tramos tiene el mapa cargado, o `"no descargado"` si no hay mapa.
Datos del mapa: © colaboradores de OpenStreetMap, licencia [ODbL](https://www.openstreetmap.org/copyright).

## La página

**http://localhost:8080** tiene:

- **Formulario del paquete**, con el interruptor **ORS / Dijkstra propio** para elegir con qué se calculan
  la distancia, el plan y el orden de paradas. La página recuerda la elección.
- **Resultado:** el medio, el vehículo, la tarifa con su desglose, el mapa de la ruta y una etiqueta
  **"creado con ORS"** o **"creado con Dijkstra"**, según lo que de verdad se usó.
- **Seguimiento por folio:** estado, historial, distancia, en qué parada va y el mapa.
- **Modo operador** ("Soy operador"): con la clave de operador aparecen los botones para cambiar el estado.
- **Pedidos recientes** y **flota**: qué lleva cada vehículo y cuánto espacio le queda.
- **Asistente** (botón "💬 Asistente", abajo a la derecha): el chat. Si acabas de crear o buscar un pedido,
  ya sabe de qué folio le hablas.

### Dashboard de métricas

**http://localhost:8080/metricas.html**, o el botón "Métricas" del encabezado. Con un filtro de periodo (hoy, 7, 14, 30 o 90 días) muestra:

- **Pedidos del periodo** y cuántos se entregaron.
- **Indicadores:** ingresos estimados, ticket promedio, tiempo promedio de registrado a entregado,
  distancia promedio, % de plan B y cuántos pedidos lleva en promedio cada vehículo en uso (consolidación).
- **Pedidos por día** (columnas) y el **estado** de los pedidos (barra segmentada).
- **Flota ahora:** vehículos ocupados de cada tipo, en ruta, cargando y libres.
- **Medio asignado**, **con qué se calculó la ruta** (lo que de verdad se usó: ORS, Dijkstra, estimado…),
  **clima** (y de dónde salió) y **prioridad**.

Cada gráfica tiene "Ver tabla" con los mismos números. La página se actualiza sola cada minuto.
Los datos salen de `GET /metricas?dias=14`: consultas agregadas a la base de pedidos más el resumen de flota.

### Vista del repartidor

**http://localhost:8080/repartidor.html**, o el botón "Soy repartidor →" del encabezado. Está pensada para el celular:

1. El repartidor entra con la clave de operador y elige su vehículo (p. ej. `BICI-01`).
2. Ve sus pedidos **en el orden de entrega** y la siguiente parada en grande: km, minutos y si es frágil, refrigerado o urgente.
3. El **mapa** dibuja por calle el tramo de donde está a la siguiente parada (con Dijkstra o ORS, según
   su interruptor). Las paradas que siguen salen numeradas.
4. **"Salir a ruta"** despacha el vehículo con todos sus pedidos. Después, **"Entregado ✓"** (se toca dos
   veces para no equivocarse) marca la parada y el siguiente tramo sale **desde ahí**, no desde el almacén.
5. Con la última entrega, el vehículo queda libre y regresa al almacén.

La vista se actualiza sola cada 30 s. También se limpia sola: si flota tiene una parada cuyo pedido ya está
entregado, cancelado o ya no existe, la quita de la cola.

## Estados del pedido

```
registrado ──► en_camino ──► entregado
     │              │
     └──────────────┴──► cancelado
```

- Cambiar estados pide sesión (`Authorization: Bearer <token>`); sin ella o con un token vencido responde 401.
  Qué puede cada rol (si no, 403):

  | Rol | Puede |
  |---|---|
  | admin | `entregado` y `cancelado`. **No** marca `en_camino` (salvo con `ADMIN_DESPACHA=1`) |
  | `OPERADOR_CLAVE` | cualquier cambio válido (la usan las páginas del gateway para simular al repartidor) |
  | repartidor | `en_camino` y `entregado`, solo en pedidos de **su** vehículo |
  | cliente | `cancelado`, solo en **sus** pedidos y mientras sigan `registrado` |

  El seguimiento (`GET`) es público.
- Cada evento del historial guarda **quién** lo hizo: `"por": "María (repartidor)"`.
- Cualquier otro cambio responde **409 Conflict** (por ejemplo, de `entregado` a `registrado`).
- Pasar un pedido a `en_camino` **despacha su vehículo completo**: todos los pedidos que lleva pasan a `en_camino`.
- Cada cambio se guarda en `historial` con su fecha (hora de México).
- `GET` y `PATCH` regresan `siguientes`: a qué estados se puede pasar. La página arma los botones con eso.

## Cola de espera

Si al crear un pedido no hay ningún vehículo con espacio, el pedido **se crea igual** y queda
**en la cola de espera**: `registrado` sin vehículo. No hay una tabla aparte; la cola son esos pedidos,
en este orden: primero `express`, luego `mismo_dia`, luego `normal`, y dentro de cada uno el más antiguo.

- **Sale solo:** cada vez que una entrega o una cancelación libera espacio en un vehículo, `pedidos`
  recorre la cola y le busca vehículo a cada pedido (con su **mismo medio**: la tarifa y la ruta se
  calcularon con él). La respuesta del `PATCH` dice quiénes salieron (`asignados_de_la_cola`) y la traza
  de cada uno lo registra.
- **A mano:** `POST /pedidos/<folio>/asignar` (admin) lo intenta en ese momento.
- **Seguimiento:** `GET /pedidos/<folio>` trae `en_espera: {"posicion": 2, "de": 5, "medio": "camioneta"}`
  (la posición entre los que esperan ese medio).
- Un pedido sin vehículo **no se puede despachar** (409): primero necesita vehículo.

## Flota: varios pedidos por vehículo

`flota` tiene su propia base (`db-flota`) con los vehículos y sus **paradas**: una por pedido, con su orden.
La flota inicial se carga la primera vez:

| Tipo | Vehículos | Cabe en total (suma de sus pedidos) |
|---|---|---|
| bicicleta | `BICI-01` … `BICI-05` | 8 kg · 40 L · 3 pedidos |
| moto | `MOTO-01` … `MOTO-08` | 25 kg · 90 L · 5 pedidos |
| camioneta | `CAM-01` … `CAM-04` | 1000 kg · 3000 L · 20 pedidos |
| dron | `DRON-01`, `DRON-02` | 2.5 kg · 12 L · 1 pedido |

**Cómo se acomoda un pedido nuevo:**

1. Primero busca un vehículo del medio recomendado que **todavía no haya salido**, al que le quepa
   y al que le cueste poco desviarse. Para medir el desvío usa la **inserción más barata**: meter la
   parada N entre A y B cuesta `d(A,N) + d(N,B) − d(A,B)`, y se acepta si es ≤ `DESVIO_MAX_KM`.
2. Si no hay, aparta uno libre.
3. Si no hay vehículos de ese medio, prueba con las alternativas que dio el modelo, que también cumplen las reglas.
4. Un pedido **express** va solo: no se le suman otros.
5. Con cada pedido nuevo, `rutas` **reordena todas las paradas** del vehículo (ver 2-opt).

```
Estados del vehículo:
    disponible ──1er pedido──► apartado ──despacho──► en_ruta
        ▲            (se le suman más)                   │
        └──────── entrega/cancelación de su ÚLTIMA parada ┘
```

La concurrencia la controla la base: `FOR UPDATE` al sumar a un vehículo y `SKIP LOCKED` al apartar
uno libre. Así dos pedidos al mismo tiempo nunca pasan la capacidad ni se quedan con el mismo vehículo.

**Saga orquestada:** `pedidos` coordina a `flota` y cada paso tiene su contrario para deshacerlo:

| Paso en flota | Si después falla la base de pedidos, se deshace con |
|---|---|
| apartar lugar (`POST /asignaciones`) | liberar (`DELETE`) |
| despachar (`PATCH` → `en_ruta`) | regresar (`PATCH` → `apartado`) |
| entregar/cancelar (`DELETE`) | volver a poner la parada, y el vehículo donde estaba (`POST` de compensación) |

Solo se deshace lo que hizo **esa** petición. Si otra petición ya había despachado el vehículo, no se toca.

## Rutas: ORS, Dijkstra propio y 2-opt

### Dos motores

| Motor | Qué es | Cuándo se usa |
|---|---|---|
| **ORS** (OpenRouteService) | API externa con el mapa del mundo. Por defecto | Interruptor en "ORS" |
| **Dijkstra propio** (`rutas/dijkstra.py`) | Nuestro algoritmo sobre el mapa de calles de Morelia | Interruptor en "Dijkstra", y como plan B si ORS falla |

Cadena de respaldo según el motor elegido:

```
motor = ors       ORS ──falla──► Dijkstra ──sin mapa──► línea recta × 1.3 (estimado)
motor = dijkstra  Dijkstra ──sin mapa──► ORS ──falla──► línea recta × 1.3 (estimado)
```

**Nuestro Dijkstra:**

- El mapa es un grafo: los **nodos** son cruces y puntos de calle, y las **aristas** son tramos de calle.
- El peso de cada arista son los **segundos** que tarda el vehículo (metros ÷ velocidad del tipo de calle),
  así que la ruta más corta es la más **rápida**.
- Respeta las calles de un solo sentido y las glorietas.
- Usa una cola de prioridad (`heapq`): O((V + E) log V).
- Para varias paradas hace un Dijkstra **de uno a muchos** por punto, en lugar de uno por cada par.
- Se comprobó contra `networkx`: 200 de 200 rutas iguales.

| Perfil | Medio | Velocidades (km/h) |
|---|---|---|
| auto | moto | avenida 45, calle residencial 25, periférico 80 |
| carga | camioneta | 85 % de las de auto |
| bici | bicicleta | 15 en cualquier calle (16 en ciclovía), sin autopistas |

El dron no usa calles: va en línea recta (Haversine) a 70 km/h.

### Orden de varias paradas (agente viajero)

`POST /recorrido` ordena las paradas de un vehículo (`rutas/recorrido.py`). Hay dos pasos:

1. **Vecino más cercano:** desde el almacén, ir siempre a la parada pendiente más cercana.
2. **2-opt:** invertir cada tramo de la ruta si eso la acorta. Así se deshacen los cruces.

Trabaja sobre una matriz de tiempos que calcula ORS (`/v2/matrix`) o nuestro Dijkstra. Comparado con fuerza
bruta, da el orden óptimo en 151 de 200 casos, con ~1 % de diferencia promedio, y tarda milisegundos.

### Planes por medio

| Medio | ORS | Dijkstra |
|---|---|---|
| moto | `driving-car` (ORS no tiene perfil de motocicleta) | perfil `auto` |
| camioneta | `driving-hgv` (vehículo de carga) | perfil `carga` |
| bicicleta | `cycling-regular` | perfil `bici` |
| dron | línea recta a 70 km/h | línea recta a 70 km/h |

ORS se consulta en `https://api.heigit.org/openrouteservice`; el host anterior responde 410.
Las respuestas se guardan 10 minutos en caché.

## Clima

`clima` consulta el pronóstico por hora de [Open-Meteo](https://open-meteo.com) (gratis, sin clave) para la
**hora de salida** del pedido. Si esa hora ya pasó hoy, usa la de mañana. Lo traduce a las categorías del modelo:

| Categoría | Cuándo |
|---|---|
| `lluvia` | ≥ 0.2 mm en esa hora, o un código de lluvia/nieve/tormenta |
| `viento_fuerte` | viento ≥ 35 km/h o ráfagas ≥ 50 km/h |
| `despejado` | todo lo demás |

Guarda el pronóstico 1 hora en caché, así que hace a lo mucho ~24 consultas al día aunque haya cientos de
pedidos. En el formulario, `clima: "auto"` lo consulta; también se puede elegir a mano.

## Tarifa

```
total = (banderazo + km × precio_km + extras) × prioridad  +  seguro
```

| Medio | Banderazo | Por km |
|---|---|---|
| bicicleta | $35 | $6 |
| moto | $45 | $8 |
| dron | $80 | $12 |
| camioneta | $90 | $12 |

- **Extras:** frágil +$25, refrigerado +$60 y +$2 por kg arriba de 5 kg.
- **Prioridad:** normal ×1.0, mismo día ×1.3, express ×1.8. Express es el más rápido (va solo, sin
  esperar a que se sumen otros pedidos al vehículo) y por eso el más caro.
- **Seguro:** 0.5 % del valor declarado. No se multiplica por la prioridad.
- **Mínimo:** $50.

Se guarda con su desglose: si cambian los precios, los pedidos viejos conservan lo que se les cotizó.

## Traza de cada pedido ("cómo se calculó")

Al crear un pedido, `pedidos` guarda junto con él (dentro de `paquete`) tres cosas que regresa
`GET /pedidos/<folio>`, para que el front muestre cómo se decidió todo:

- **`traza`**: cada paso que se hizo, en orden, con el servicio que lo hizo, los milisegundos desde
  que llegó la petición y la hora (centro de México):
  ```json
  {"texto": "rutas calculó el plan: 13 min (openrouteservice)", "servicio": "rutas", "ms": 115, "hora": "14:52:03"}
  ```
  Es la misma lista `recorrido` que regresa el `POST`, pero guardada y con tiempos.
- **`decision`**: lo que contestó recomendar: modelo, `ranking` (confianza de cada medio),
  `preferido_por_modelo`, `corregido_por_reglas` y `alternativas`. En plan B: `{"plan_b": true, "razon": ...}`.
- **`peticion`**: el `X-Request-ID` y la `Idempotency-Key` con que se creó. Con el ID se busca el pedido
  (`GET /peticiones/<id>`) o se siguen sus logs (`docker compose logs | Select-String "<id>"`).

Además, `GET /pedidos` y `GET /pedidos/<folio>` regresan **`paquete`**: los datos tal como se validaron
(peso, medidas, volumen, frágil, refrigerado, valor declarado, prioridad, zona, tráfico, hora de salida y destino).

El cliente no puede mandar estos campos: si vienen en el cuerpo, se ignoran. Los pedidos creados
antes de este cambio no los tienen (llegan como `null`).

## Usuarios y sesiones

Viven en la base de pedidos (`pedidos/auth.py`), en dos tablas que se crean solas al arrancar:

- **`usuarios`**: nombre, correo (único, sin importar mayúsculas), teléfono, rol (`admin`, `repartidor`,
  `cliente`), vehículo (obligatorio para repartidor, y un vehículo solo puede tener un repartidor activo)
  y la contraseña **cifrada** con scrypt (`werkzeug.security`). La contraseña nunca se guarda ni se regresa.
- **`sesiones`**: al iniciar sesión se genera un token aleatorio (`secrets.token_urlsafe(32)`).
  Al cliente se le da el token; en la base solo queda su **SHA-256** y la fecha en que vence
  (`SESION_HORAS`). Si alguien lee la base, no puede usar esos hashes para entrar.

Cómo se protege el login:

- El error es el mismo si el correo no existe o si la contraseña está mal ("Correo o contraseña
  incorrectos"), y cuando el correo no existe se compara contra un hash falso para que tarde lo mismo.
  Así no se puede averiguar qué correos están registrados.
- El gateway limita `/auth/login` y `/auth/registro` a 10 por minuto por IP (ráfaga de 5).
- Desactivar a un usuario o cambiarle la contraseña cierra todas sus sesiones.

Cómo se crean las cuentas:

- **Clientes:** solos, con `POST /auth/registro` (siempre crea `cliente`, aunque manden otro rol).
- **Primer admin:** pon `ADMIN_EMAIL` y `ADMIN_PASSWORD` en el `.env` y levanta `pedidos`, o desde la terminal:
  ```powershell
  docker compose exec pedidos python crear_usuario.py --rol admin --nombre "Seth" --email tu@correo.mx
  ```
  Pide la contraseña sin mostrarla. Si el correo ya existe, le **restablece** la contraseña (sirve
  para "olvidé mi contraseña").
- **Repartidores y otros admins:** el admin con `POST /usuarios` (o el mismo `crear_usuario.py --rol repartidor --vehiculo MOTO-01`).

## Idempotencia, ID de petición y seguridad

- **Idempotency-Key:** la página manda un UUID por cada intento de crear un pedido. Si la misma clave
  llega dos veces (doble clic, reintento por red lenta), **no se crea otro pedido**: se regresa el primero.
  Si llega con un paquete diferente, responde 422. Lo garantiza un `UNIQUE` en la base y una huella SHA-256 del paquete.
- **X-Request-ID:** el gateway le pone un ID a cada petición y todos los servicios lo escriben en sus logs.
  Así se sigue una petición por todos los servicios:
  ```powershell
  docker compose logs | Select-String "ID_QUE_SALE_EN_LA_PAGINA"
  ```
- **Clave de operador y tokens:** se comparan con `hmac.compare_digest` / por hash, que tarda lo mismo acierte o falle.
- **Límites del gateway** (por IP):

  | Qué | Límite |
  |---|---|
  | cambiar estado (`PATCH`) | 30/min |
  | comprobar la clave (`/operador`) | 10/min |
  | login y registro (`/auth/login`, `/auth/registro`) | 10/min (ráfaga de 5) |
  | vista del repartidor | 60/min |

  Al pasarse responde 429.
- **CORS:** acepta fronts en `localhost` / `127.0.0.1` en cualquier puerto (p. ej. un Vite en `:5173`).
  Para otro origen, agrégalo al `map $http_origin` de `gateway/nginx.conf`.
- `/flota` desde afuera es **solo lectura**: apartar y liberar vehículos solo lo hace `pedidos` por la red interna.

## Asistente (chat con el corpus)

Servicio `asistente` (puerto 8006, `POST /asistente`). Contesta en **tres pasos**:

```
"¿y cuándo llega?"  +  folio de la plática (5328A0F1)
      │
1. ENTENDER   clasificador (entrenado con el corpus) ──► intención "cuando_llega", confianza 98 %
2. BUSCAR     GET pedidos/pedidos/5328A0F1           ──► estado, vehículo, parada, minutos del plan
3. RESPONDER  plantilla de "cuando_llega" + esos datos ──► "Tu pedido 5328A0F1 todavía no sale del almacén..."
```

**El modelo solo decide QUÉ se pregunta; la respuesta sale de datos reales.** Así nunca inventa un estado,
un precio o un vehículo: sin folio lo pide, con un folio que no existe lo dice, y si pedidos o clima no
responden también lo dice. Es solo de consulta: no cancela, no crea ni cambia pedidos.

### El corpus (`asistente/corpus/`)

| Archivo | Qué es |
|---|---|
| `intenciones.csv` | 413 frases de ejemplo escritas a mano, cada una con su intención (28–46 por intención): con y sin folio, con y sin acentos, con errores de dedo |
| `prueba.csv` | 40 frases **nuevas**, escritas de otra forma, que el modelo nunca ve al entrenar: miden qué tanto entiende de verdad |

13 intenciones: `saludo`, `despedida`, `rastrear`, `cuando_llega`, `por_que_medio`, `costo`, `medios_y_limites`,
`clima`, `cancelar`, `crear_pedido`, `cobertura`, `queja_o_humano` y `fuera_de_dominio` (recetas, futbol, tareas...).

### El clasificador (`asistente/clasificador.py`)

```
texto ──► normalizar ──► TF-IDF de palabras (1 y 2 palabras)        ─┐
                     └─► TF-IDF de letras (pedazos de 2 a 5 letras) ─┴─► regresión logística ─► intención + probabilidad
   + regla del dominio: ni una palabra de paquetería Y el modelo dudando (< 50 %) ─► fuera_de_dominio
```

- **Normalizar** (`texto.py`): minúsculas, sin acentos ni signos, y el folio se vuelve la palabra `folio`
  y los números la palabra `num`. Así aprende "aquí hay un folio", no folios concretos.
- **TF-IDF** convierte cada frase en números: pesa más una palabra que sale en pocas intenciones ("llover")
  que una que sale en todas ("pedido"). Los pedazos de letras aguantan errores de dedo ("rastrar" ≈ "rastrear").
- **Regresión logística** da una probabilidad por intención: esa es la **confianza**. Debajo de 30 %
  el asistente dice "no estoy seguro de haberte entendido" y sugiere opciones, en vez de adivinar.
- **Regla del dominio:** "fuera del tema" es todo lo que no es paquetería, y eso no se aprende con 46 ejemplos.
  La regla lo resuelve al revés: revisa si hay alguna palabra del vocabulario del negocio (276 raíces que salen del corpus).

### Entrenamiento (`asistente/entrenar.py`)

Se corre **solo al construir la imagen** (`RUN python entrenar.py` en el Dockerfile): el modelo siempre
corresponde al corpus del repo y no se sube el `.joblib`. Las métricas salen en la salida del build:

| Medida | Resultado |
|---|---|
| Frases nuevas (`prueba.csv`) | **97.5 %** (39 de 40) |
| Validación cruzada, 5 pliegues (modelo + regla) | 77.7 % |
| Comparación, mismos rasgos: solo el modelo / Naive Bayes / SVM lineal | 77.2 % / 77.5 % / 78.0 % |

La validación cruzada sale más baja porque cada pliegue le quita al corpus un 20 % de frases que son
justamente las más raras. Se eligió la regresión logística porque, a diferencia del SVM, da probabilidades (la confianza).

Para mejorar el asistente se agregan frases a `intenciones.csv` y se reconstruye:

```powershell
docker compose build asistente      # muestra la exactitud, la matriz de confusión y en qué se equivocó
docker compose up -d asistente
```

### Ejemplos

```powershell
curl.exe -s -X POST http://localhost:8080/asistente -H "Content-Type: application/json" -d '{"mensaje":"cuánto cuesta mandar 3 kg a 5 km"}'
curl.exe -s -X POST http://localhost:8080/asistente -H "Content-Type: application/json" -d '{"mensaje":"y cuándo llega?","folio":"TU_FOLIO"}'
```

La respuesta trae `intencion`, `confianza`, las 3 `alternativas` más probables, `respuesta` (el texto),
`datos` (lo que consultó), `sugerencias` y el `folio` con el que contestó.

## Cómo probarlo

> En Windows (PowerShell) usa `curl.exe` y comillas simples en el JSON, **sin** `\"`.

Crear un pedido con el paquete de ejemplo:

```powershell
curl.exe -s -X POST http://localhost:8080/pedidos -H "Content-Type: application/json" -d "@paquete.json"
```

Aunque `paquete.json` trae `"distancia_km": 12.64`, también trae `destino`, así que pedidos la reemplaza
por la distancia real que mide `rutas`.

Seguimiento y cambio de estado (cambia `FOLIO` y `TU_CLAVE`):

```powershell
curl.exe -s http://localhost:8080/pedidos/FOLIO
curl.exe -s -X PATCH http://localhost:8080/pedidos/FOLIO -H "Content-Type: application/json" -H "Authorization: Bearer TU_CLAVE" -d '{"estado":"en_camino"}'
```

Validación (responde 400 con todos los errores juntos):

```powershell
curl.exe -s -X POST http://localhost:8080/pedidos -H "Content-Type: application/json" -d '{"peso_kg":-1,"hora_salida":30,"clima":"nieve"}'
```

Dijkstra contra ORS en el mismo tramo, y la ruta de un vehículo:

```powershell
curl.exe -s "http://localhost:8080/comparar?dlat=19.7024&dlng=-101.1923&medio=moto"
curl.exe -s http://localhost:8080/repartidor/BICI-01 -H "Authorization: Bearer TU_CLAVE"
```

## Rutas del gateway

| Método y ruta | Destino | Respuesta |
|---|---|---|
| `GET /` | gateway | Página principal |
| `GET /repartidor.html` | gateway | Vista del repartidor |
| `GET /metricas.html` | gateway | Dashboard de métricas |
| `POST /pedidos` | pedidos | Pedido creado (201), plan B (503) o datos inválidos (400). Acepta `Idempotency-Key` |
| `GET /pedidos` | pedidos | Últimos 50 pedidos |
| `GET /pedidos/<folio>` | pedidos | Seguimiento: estado, historial, distancia, plan, vehículo y parada (404 si no existe) |
| `PATCH /pedidos/<folio>` | pedidos | Cambia el estado (`{"estado": "en_camino"}`). **Sesión**, según el rol |
| `GET /mis-pedidos` | pedidos | Los pedidos que creó la cuenta con sesión |
| `GET /peticiones/<X-Request-ID>` | pedidos | El pedido que creó esa petición, con su traza. **Admin** |
| `POST /pedidos/<folio>/asignar` | pedidos | Buscarle vehículo ya a un pedido de la cola. **Admin** |
| `GET /sistema` | pedidos | Salud de los 7 servicios y cuánto tardó cada uno en contestar. **Admin** |
| `POST /auth/login` | pedidos | `{"email","password"}` → `{"token","usuario"}` (401 si no coinciden) |
| `POST /auth/registro` | pedidos | Crea un **cliente** y regresa su token (201; 409 si el correo ya existe) |
| `GET /auth/yo` · `POST /auth/logout` | pedidos | Quién tiene la sesión · cerrarla |
| `GET/POST /usuarios`, `PATCH /usuarios/<id>` | pedidos | Listar, crear y editar usuarios. **Admin** |
| `GET /operador` | pedidos | Comprueba la clave de operador o la sesión de admin |
| `GET /repartidor/<vehículo>?motor=dijkstra` | pedidos | Paradas del vehículo en orden y el tramo actual. **Admin o el repartidor de ese vehículo** |
| `GET /metricas?dias=14` | pedidos | Números del dashboard: por día, estado, medio, motor, clima, ingresos, flota |
| `GET /flota` | flota → `/vehiculos` | Inventario: cada vehículo con sus paradas y ocupación (solo lectura) |
| `GET /clima?hora=15` | clima | Clima a esa hora en el almacén (o en `&lat=..&lng=..`) |
| `POST /plan` | rutas | Plan directo: `{"medio":"moto","destino":{...},"motor":"dijkstra"}` |
| `POST /recorrido` | rutas | Orden de varias paradas: `{"medio":"moto","paradas":[{"id":"A","lat":..,"lng":..}]}` |
| `POST /tramo` | rutas | Un tramo solo con nuestro Dijkstra |
| `GET /comparar?dlat=..&dlng=..&medio=..` | rutas | El mismo tramo con Dijkstra y con ORS |
| `POST /sugerir` | recomendar | Sugerencia directa del modelo (para depurar) |
| `POST /asistente` | asistente | Chat: `{"mensaje": "...", "folio": "opcional"}` (30 por minuto por IP) |
| `GET /salud/<servicio>` | cada servicio | `pedidos`, `recomendar`, `rutas`, `clima`, `flota`, `asistente` |

### Cuerpo de `POST /pedidos`

Ver `paquete.json`. Campos:

| Campo | Regla |
|---|---|
| `peso_kg` | Número mayor que 0, máximo 1000 |
| `largo_cm`, `ancho_cm`, `alto_cm` | Número mayor que 0, máximo 500 |
| `volumen_l` | Opcional (se calcula con las medidas). Máximo 3000 |
| `valor_declarado_mxn` | Número mayor o igual que 0 |
| `hora_salida` | Entero de 0 a 23 |
| `fragil`, `refrigerado` | 0 o 1 |
| `prioridad` | `normal`, `express`, `mismo_dia` |
| `zona_destino` | `centro`, `residencial`, `periferia`, `rural` |
| `clima` | Opcional: `auto` (por defecto, lo consulta `clima`), `despejado`, `lluvia`, `viento_fuerte` |
| `trafico` | `bajo`, `medio`, `alto` |
| `destino` | `{"lat": .., "lng": ..}`. Con él se mide la distancia, se calcula el plan y se agrupa en la flota |
| `distancia_km` | Solo se usa si no hay destino (o si `rutas` no responde). Obligatoria si no hay destino |
| `modelo` | Opcional: `arbol` (por defecto), `bosque`, `red` |
| `motor` | Opcional: `ors` (por defecto) o `dijkstra` |

Los máximos salen de la camioneta (`recomendar/reglas.py`): si ni ella puede llevarlo, ningún medio puede.

## Fallos parciales

Ningún servicio caído tumba a `pedidos`:

| Qué se apaga | Qué pasa |
|---|---|
| `recomendar` | 503 con `plan_b: true` y el medio por defecto (camioneta) |
| `rutas` | Usa la distancia escrita a mano si viene; si no, plan B. El pedido queda sin plan |
| ORS (sin clave, sin cuota o caído) | Nuestro Dijkstra; si no hay mapa, estimado (línea recta × 1.3) |
| `clima` | Se asume lluvia y queda marcado como "supuesto" (así el dron no vuela con un clima que nadie revisó) |
| `flota` | El pedido se crea sin vehículo; se le busca uno al despacharlo |
| `db-pedidos` | 503 claro; no se inventa un folio que no se guardó, y se le devuelve el lugar a flota |
| `asistente` | Solo se apaga el chat; el resto de la página sigue igual. Si a él se le cae pedidos o clima, lo dice en la respuesta |

Apágalos con `docker compose stop <servicio>` y vuelve a encenderlos con `docker compose start <servicio>`.

Los tiempos de espera están escalonados para que un servicio lento no tumbe al que lo llama:

| Llamada | Espera máxima |
|---|---|
| rutas → ORS | 4 s |
| pedidos → rutas | 8 s |
| flota → rutas | 10 s |
| pedidos → flota | 12 s |

## Modelos

Van en `recomendar/modelo/`:

| Modelo | Archivo | En el repositorio |
|---|---|---|
| Árbol de decisión | `modelo_medios.joblib` (~14 KB) | Sí |
| Red neuronal (MLP) | `modelo_red.joblib` (~140 KB) | Sí |
| Random forest | `modelo_bosque.joblib` (~51 MB) | **No** (demasiado pesado para GitHub) |

Si falta el bosque, `recomendar` responde con un error claro al elegirlo y `pedidos` usa el plan B;
los demás modelos siguen funcionando. Para usarlo, copia `modelo_bosque.joblib` a `recomendar/modelo/`
y reconstruye con `docker compose up --build -d`.

Además del medio, `recomendar` regresa las **alternativas**: los otros medios que cumplen las reglas, en el
orden de probabilidad del modelo. `flota` las usa si no hay vehículos del medio recomendado. Los modelos
se entrenaron con **scikit-learn 1.9.0**, y `recomendar/requirements.txt` fija esa versión.

## Patrones de diseño

| Patrón | Dónde |
|---|---|
| API Gateway | `gateway/nginx.conf`: una sola puerta de entrada |
| Database per service | `db-pedidos` solo la usa `pedidos`; `db-flota` solo la usa `flota` |
| Saga orquestada | `pedidos` coordina a `flota`; cada paso tiene su compensación |
| Fallo parcial / plan B | Si un servicio falla, el pedido se crea igual o falla con un error claro |
| Idempotencia | `Idempotency-Key` + `UNIQUE` en la base |
| Correlation ID | `X-Request-ID` en todos los logs (`id_peticion.py`) |
| Strategy | `rutas`: `EntregaPorCalle` y `EntregaDron` planean con la misma interfaz |
| Adapter | `rutas.ClienteORS`: traduce la respuesta de ORS (metros, segundos, polyline) a km, minutos y trazo. `asistente.resumen_pedido`: del JSON completo de pedidos a lo que el chat necesita |
| Strategy (asistente) | Una función de respuesta por intención (`RESPUESTAS`): la intención elige la estrategia |
| Fábrica simple | `rutas.MEDIOS`: del nombre del medio a la estrategia que lo planea |
| Caché | `rutas` (ORS, 10 min) y `clima` (pronóstico, 1 h) |

## Estructura

```
docker-compose.yml          los nueve servicios
.env.example                plantilla de variables (el .env real no se sube)
paquete.json                paquete de ejemplo para pruebas
gateway/
  nginx.conf                rutas, CORS, límites, ID de petición, DNS dinámico
  html/index.html           página principal: crear pedido, seguimiento, operador, flota
  html/repartidor.html      vista del repartidor
  html/metricas.html        dashboard de métricas
pedidos/
  app.py                    API de pedidos (orquesta a los demás)
  auth.py                   usuarios, roles y sesiones (/auth, /usuarios)
  crear_usuario.py          crea un usuario o le restablece la contraseña desde la terminal
  validacion.py             reglas de cada campo
  tarifa.py                 fórmula y precios
recomendar/
  app.py, reglas.py         modelos + reglas del negocio
  modelo/                   archivos .joblib
rutas/
  app.py                    ORS, plan, distancia, tramo, comparar
  dijkstra.py               nuestro Dijkstra (grafo, nodo más cercano, matriz)
  recorrido.py              vecino más cercano + 2-opt
  grafo/descargar_grafo.py  descarga las calles de OpenStreetMap
  grafo/morelia.json.gz     el mapa de calles ya descargado
clima/
  app.py                    Open-Meteo → despejado / lluvia / viento_fuerte
flota/
  app.py                    vehículos, paradas, inserción más barata, despacho
asistente/
  corpus/intenciones.csv    el corpus: frases de ejemplo con su intención
  corpus/prueba.csv         frases nuevas para medirlo
  texto.py                  normalizar, sacar folio, hora y medidas del mensaje
  clasificador.py           TF-IDF + regresión logística + regla del dominio
  entrenar.py               entrena, compara modelos e imprime métricas (corre en el build)
  conocimiento.py           datos fijos del negocio (límites, capacidad, zonas)
  app.py                    POST /asistente: entender, buscar, responder
actividades/                informes individuales
```

Cada servicio tiene su `Dockerfile`, `requirements.txt`, `gunicorn.conf.py` e `id_peticion.py`.
En Docker corren con **gunicorn**. `python app.py` sigue funcionando para probarlos sin Docker.

## Problemas comunes

| Síntoma | Causa y solución |
|---|---|
| `falta POSTGRES_PASSWORD en el archivo .env` | No existe el `.env` o no tiene la contraseña. Ver [Configuración](#configuración-env) |
| `password authentication failed` | El volumen se creó con otra contraseña (Postgres solo la lee la primera vez). Cámbiala dentro de la base: `docker compose exec db-pedidos psql -U pedidos -d pedidos -c "ALTER USER pedidos PASSWORD 'tu_clave';"` (igual con `db-flota` y el usuario `flota`) |
| La pastilla de `recomendar` en rojo al arrancar | Está cargando los modelos: espera 20–30 s y dale a **Revisar** |
| Un servicio en rojo después de cambiar su código | Reconstrúyelo: `docker compose up -d --build <servicio>`. Si cambiaste `requirements.txt`, el `--build` es obligatorio |
| Las etiquetas dicen "creado con ORS (no había mapa para Dijkstra)" | Falta `rutas/grafo/morelia.json.gz`. Ver [Mapa de calles](#mapa-de-calles-para-dijkstra) |
| ORS responde 410 "Deprecated" | El `ORS_URL` apunta al host viejo. Bórralo del `.env` para usar el de por defecto |
| Muchos pedidos en plan B | Revisa `docker compose logs rutas`: ahí sale cuánto tarda ORS en cada llamada |
| El repartidor ve pedidos que ya se entregaron | Las bases se desincronizaron (p. ej. se borró una y la otra no). La vista los quita sola al abrirla |
| `"el cuerpo debe ser JSON"` desde PowerShell | Las comillas: usa `'{"campo":1}'` (sin `\"`) o un archivo con `-d "@archivo.json"` |
| Error de CORS desde otro front | Su origen no está en la lista del gateway; agrégalo al `map $http_origin` |
| La página no muestra los cambios | Recarga sin caché: **Ctrl+F5** |

## Versión anterior (monolito Django)

La versión con el monolito Django (panel web, PostgreSQL, réplicas con balanceador) junto con
los primeros microservicios está en:

- la rama **`entrega-monolito-microservicios`**
- el tag **`entrega-completa`**

## Limitaciones conocidas

- No hay HTTPS ni usuarios: crear pedidos y ver el seguimiento es público, y los cambios de estado usan una
  sola clave de operador compartida (también para los repartidores).
- La clave gratuita de ORS tiene cuota diaria. Al agotarse, se usa nuestro Dijkstra.
- Dos pedidos simultáneos a la misma zona pueden quedar en vehículos distintos (cada uno aparta el suyo);
  los siguientes ya se suman.
- En la vista del repartidor solo el tramo actual va por calle; los siguientes se dibujan como líneas punteadas.
- Las claves de idempotencia no caducan.
- El mapa de calles es una foto del día en que se descargó; las calles nuevas no aparecen hasta volver a descargarlo.
- `zona_destino` y `trafico` se capturan a mano.
- El modelo se entrenó con datos sintéticos; sus decisiones son tan buenas como ese dataset.
- El asistente reconoce intenciones, no conversa libremente: una pregunta muy distinta a las del corpus
  puede caer en la intención equivocada. Sus datos fijos (`conocimiento.py`, `tarifa.py`) son copias:
  si cambian los límites o los precios, hay que actualizarlos también ahí.

## Mejoras futuras

- Usuarios por repartidor (en lugar de la clave compartida) y HTTPS.
- Dataset con días festivos y coordenadas en lugar de zona; reentrenar los modelos.
