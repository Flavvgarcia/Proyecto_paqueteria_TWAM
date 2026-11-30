# Configuración de gunicorn para RUTAS (ver la explicación en pedidos/gunicorn.conf.py).

bind = "0.0.0.0:8003"
workers = 2
# Hilos: rutas pasa casi todo su tiempo ESPERANDO a ORS. Con 1 petición por worker, 2 llamadas
# lentas a ORS bloqueaban todo (hasta la salud). Con 8 hilos, cada worker atiende 8 a la vez.
threads = 8
timeout = 30     # ORS tiene 4 s de límite (y /recorrido lo llama dos veces); sobra
# preload_app: el grafo de calles (decenas de miles de nodos) se carga UNA vez en el proceso
# principal y los workers lo comparten, en vez de cargar una copia cada uno.
preload_app = True
