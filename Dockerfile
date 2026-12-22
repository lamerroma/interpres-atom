# Interpres-Atom web server (text adapter + document translation).
# Build from the repository root:
#   docker build -t interpres/interpres-atom:2.0.0-beta.1 .
# Runs as non-root with a read-only root FS; the only writable paths are the
# data volume (/data: stats.db, config, glossary, announcement) and a small
# tmpfs /tmp (see deploy/stack/compose.yaml).  Documents are processed in RAM.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    INTERPRES_HOST=0.0.0.0 \
    INTERPRES_PORT=7862 \
    INTERPRES_STATS_DB=/data/stats.db \
    INTERPRES_CONFIG_FILE=/data/translator_config.json

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt \
 && useradd --system --uid 10862 --no-create-home --shell /usr/sbin/nologin interpres \
 && mkdir -p /data && chown interpres:interpres /data && chmod 700 /data

# Application code: owned by root, read-only for the service user.
COPY *.py /app/
COPY text_adapter/*.py /app/text_adapter/
COPY adapters/*.py /app/adapters/
COPY ollama_gateway/__init__.py ollama_gateway/budget.py ollama_gateway/client.py ollama_gateway/policy.py /app/ollama_gateway/
COPY glossaries/ /app/glossaries/
COPY static/ /app/static/
COPY translator_config.example.json LICENSE NOTICE /app/

USER interpres
VOLUME ["/data"]
EXPOSE 7862
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('INTERPRES_PORT','7862')+'/limits',timeout=3)"]
ENTRYPOINT ["python", "translate_server.py"]
