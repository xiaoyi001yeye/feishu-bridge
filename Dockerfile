FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LISTEN_HOST=127.0.0.1 \
    LISTEN_PORT=8080 \
    DEDUPE_DB_PATH=/var/lib/feishu-bridge/state.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bridge ./bridge

RUN useradd --system --uid 10001 --create-home bridge \
    && mkdir -p /var/lib/feishu-bridge \
    && chown -R bridge:bridge /var/lib/feishu-bridge
USER bridge

VOLUME ["/var/lib/feishu-bridge"]
# The internal API only; the long connection dials out, no inbound port needed.
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python3 -c "import json,os,sys,urllib.request as u;d=json.load(u.urlopen(os.environ.get('BRIDGE_HEALTH_URL','http://127.0.0.1:8080/healthz'),timeout=2));lc=d.get('long_connection');sys.exit(0 if d.get('ok') and (not isinstance(lc,dict) or lc.get('healthy')) else 1)"

ENTRYPOINT ["python3", "-m", "bridge"]
