FROM python:3.12-slim
WORKDIR /app
COPY . /app
ENV PYTHONUNBUFFERED=1 KT_DB=/data/kenya_tally.db KT_PHOTO_DIR=/data/uploads
VOLUME /data
EXPOSE 8080
# Binds to all interfaces inside the container only; Caddy (see docker-compose.yml) is the one public door and adds HTTPS.
CMD ["python", "manage.py", "--config", "config.lmm.json", "serve", "--host", "0.0.0.0", "--port", "8080"]
