FROM ghcr.io/linguaspark/server:main AS linguaspark

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LINGUASPARK_BIN=/usr/local/bin/linguaspark-server \
    LINGUASPARK_MODELS_DIR=/app/models

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* \
    && useradd -u 10001 -m hubuser

WORKDIR /app
COPY --from=linguaspark /app/linguaspark-server /usr/local/bin/linguaspark-server
RUN chmod 0755 /usr/local/bin/linguaspark-server && mkdir -p /app/models && chown 10001:10001 /app/models

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=10001:10001 app /app/app
COPY --chown=10001:10001 static /app/static
RUN find /app -name '._*' -delete

USER 10001
EXPOSE 9189
CMD ["python", "-m", "app.serve"]
