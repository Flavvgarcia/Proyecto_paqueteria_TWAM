# Configuración de gunicorn para ASISTENTE (ver la explicación en pedidos/gunicorn.conf.py).

bind = "0.0.0.0:8006"
workers = 2
# Hilos: mientras un hilo espera a pedidos o a clima (red), otro contesta otra pregunta.
threads = 4
timeout = 30
# preload_app: el modelo (asistente.joblib) se carga UNA vez en el proceso principal y luego
# se comparte con los workers.
preload_app = True
