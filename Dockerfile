FROM node:26-slim AS frontend

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/tsconfig.json frontend/vite.config.ts frontend/index.html ./
COPY frontend/src ./src
RUN npm run build

FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AXIOM_HOST=0.0.0.0 \
    AXIOM_PORT=8000 \
    AXIOM_LOG_LEVEL=info

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 axiom \
    && useradd --system --uid 10001 --gid axiom --home /app --shell /usr/sbin/nologin axiom

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY config ./config
COPY src ./src
COPY --from=frontend /build/frontend/dist ./frontend/dist

RUN mkdir -p /app/var \
    && chown -R axiom:axiom /app

USER axiom

VOLUME ["/app/var"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["uvicorn", "axiom_perp.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
