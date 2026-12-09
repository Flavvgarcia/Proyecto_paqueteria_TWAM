FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# El modelo se entrena AQUÍ, al construir la imagen (tarda ~2 s): así siempre corresponde al
# corpus que está en el repo y a la versión de scikit-learn de requirements.txt.
# Las métricas del entrenamiento salen en la salida de "docker compose build asistente".
RUN python entrenar.py
EXPOSE 8006
# gunicorn: servidor de producción (varios procesos). Su configuración está en gunicorn.conf.py
CMD ["gunicorn", "app:app"]
