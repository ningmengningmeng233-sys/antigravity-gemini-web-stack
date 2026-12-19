# syntax=docker/dockerfile:1.7

# ─── Stage 1: Static Go Gateway Build ────────────────────────────────────────
FROM --platform=$BUILDPLATFORM golang:1.26-alpine AS builder

WORKDIR /src
COPY gateway/go.mod gateway/go.sum ./
RUN go mod download

COPY gateway/ ./
ARG TARGETARCH
RUN CGO_ENABLED=0 GOOS=linux GOARCH=${TARGETARCH:-amd64} go build \
    -trimpath \
    -ldflags="-s -w" \
    -o /out/gemini-web2api-go .

# ─── Stage 2: Minimal Python Runtime + Non-Root ──────────────────────────────
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEBQUOTA_APP_DIR=/app \
    WEBQUOTA_DATA_DIR=/data \
    WEBQUOTA_ROOT=/data \
    GATEWAY_ONLY=0 \
    GATEWAY_HOST= \
    GATEWAY_PORT=8083 \
    RELAY_HOST=0.0.0.0 \
    RELAY_PORT=8084

RUN groupadd -r -g 10001 webquota \
    && useradd -r -u 10001 -g webquota -d /app -s /usr/sbin/nologin webquota \
    && mkdir -p /app /data \
    && chown -R 10001:10001 /app /data

WORKDIR /app

COPY --from=builder --chown=10001:10001 /out/gemini-web2api-go /app/gemini-web2api-go
COPY --chown=10001:10001 tools/ /app/tools/
COPY --chown=10001:10001 scripts/docker-entrypoint.py /app/scripts/docker-entrypoint.py
COPY --chown=10001:10001 config.example.json stack-config.example.json /app/

RUN chmod 0755 /app/gemini-web2api-go /app/scripts/docker-entrypoint.py

USER 10001:10001

VOLUME ["/data"]
EXPOSE 8083 8084

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python3", "-c", "import json, os, pathlib, sys, urllib.request; op = urllib.request.build_opener(urllib.request.ProxyHandler({})); gw_only = os.environ.get('GATEWAY_ONLY', '').strip().lower() in ('1', 'true', 'yes', 'on'); port = (os.environ.get('GATEWAY_PORT') or os.environ.get('PORT') or '8083') if gw_only else (os.environ.get('RELAY_PORT') or '8084'); root = pathlib.Path(os.environ.get('WEBQUOTA_DATA_DIR') or os.environ.get('WEBQUOTA_ROOT') or '/data'); kf = root / 'api-key.txt'; key = (os.environ.get('API_KEY') or (kf.read_text(encoding='utf-8').strip() if kf.is_file() else '')).strip() if gw_only else ''; url = f'http://127.0.0.1:{port}/v1/models' if gw_only else f'http://127.0.0.1:{port}/_relay/health?deep=1'; req = urllib.request.Request(url, headers={'Authorization': f'Bearer {key}'} if key else {}); r = op.open(req, timeout=3); data = json.loads(r.read().decode('utf-8', 'ignore')) if not gw_only else {}; sys.exit(0 if r.status == 200 and (gw_only or data.get('ok', True)) else 1)"]

ENTRYPOINT ["python3", "/app/scripts/docker-entrypoint.py"]
