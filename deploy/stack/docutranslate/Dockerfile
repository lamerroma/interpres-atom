# DocuTranslate as an internal, RAM-only engine for Interpres-Atom (#4, #5).
# Build from the repository root:
#   docker build -f deploy/stack/docutranslate/Dockerfile -t interpres/docutranslate:1.7.11 .
# Only TMPDIR is written (export files per job, deleted on release); in
# compose.yaml it is a tmpfs, the root FS is read-only and the container has
# no route outside the internal network (DocuTranslate HEADs a public CDN
# after every job; without a route it falls back to local assets).
FROM python:3.13-slim

ARG DOCUTRANSLATE_VERSION=1.7.11
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TMPDIR=/tmp \
    HOME=/tmp \
    DOCUTRANSLATE_TEMP_CLEANUP_AGE_HOURS=0.1

RUN pip install "docutranslate==${DOCUTRANSLATE_VERSION}" \
 && useradd --system --uid 10810 --no-create-home --shell /usr/sbin/nologin docutranslate

USER docutranslate
EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8010/service/meta',timeout=3)"]
ENTRYPOINT ["docutranslate", "-i", "-p", "8010"]
