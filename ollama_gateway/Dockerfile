# Ollama Gateway — independent container.  Build from the repository root:
#   docker build -f ollama_gateway/Dockerfile -t interpres/ollama-gateway:0.1.0 .
# Runs as non-root, read-only root FS (see deploy/ollama-gateway/compose.yaml).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GATEWAY_HOST=0.0.0.0 \
    GATEWAY_PORT=11435

WORKDIR /app
COPY ollama_gateway/requirements.txt /app/ollama_gateway/requirements.txt
RUN pip install -r /app/ollama_gateway/requirements.txt \
 && useradd --system --uid 10435 --no-create-home --shell /usr/sbin/nologin gateway
COPY ollama_gateway/*.py /app/ollama_gateway/

USER gateway
EXPOSE 11435
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('GATEWAY_PORT','11435')+'/gateway/health',timeout=3)"]
ENTRYPOINT ["python", "-m", "ollama_gateway"]
