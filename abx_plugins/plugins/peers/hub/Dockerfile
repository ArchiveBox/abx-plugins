FROM ghcr.io/astral-sh/uv:0.11.29 AS uv
FROM python:3.13-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_CACHE_DIR=/tmp/uv PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml .
RUN uv sync --no-dev
COPY peers.py publish.py transport.py ./hub/
CMD ["uv","run","--no-sync","gunicorn","--no-control-socket","--bind=0.0.0.0:8080","--threads=4","hub.peers:application"]
