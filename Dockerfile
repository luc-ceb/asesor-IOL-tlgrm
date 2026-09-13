FROM python:3.12-slim

# Zona horaria: alertas.py decide si hay rueda segun hora local de mercado.
ENV TZ=America/Argentina/Cordoba \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# Usuario sin privilegios. El uid se usa abajo para los permisos del volumen.
RUN useradd -m -u 10001 app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY iol_oauth.py iol_client.py iol_langchain.py agente.py alertas.py ./

# Punto de montaje del volumen persistente. NO se copia creds.json a la imagen:
# el refresh token rota en cada renovacion, y un redeploy con el archivo
# horneado restauraria un token ya invalidado del lado de IOL.
ENV IOL_TOKEN_FILE=/data/creds.json
RUN mkdir -p /data && chown -R app:app /data /app

USER app

# Cambiar a ["python","alertas.py"] para el job de alertas.
CMD ["python", "agente.py"]
