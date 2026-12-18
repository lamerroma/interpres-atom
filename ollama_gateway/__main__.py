"""Run the gateway: ``python -m ollama_gateway``.

Listens on ``GATEWAY_HOST``:``GATEWAY_PORT`` (default 127.0.0.1:11435).
Set ``GATEWAY_HOST`` to the internal interface address that trusted lab
services use; never 0.0.0.0 on a host reachable by users.  Optional TLS:
``GATEWAY_TLS_CERT`` and ``GATEWAY_TLS_KEY`` (PEM files).
"""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from ollama_gateway.app import create_app
from ollama_gateway.config import ConfigError, from_env


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("GATEWAY_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr)
    # httpx logs every upstream URL at INFO; keep only warnings
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        settings = from_env()
    except ConfigError as e:
        print(f"ollama-gateway: configuration error: {e}", file=sys.stderr)
        return 2
    cert, key = os.environ.get("GATEWAY_TLS_CERT"), os.environ.get("GATEWAY_TLS_KEY")
    if bool(cert) != bool(key):
        print("ollama-gateway: set both GATEWAY_TLS_CERT and GATEWAY_TLS_KEY", file=sys.stderr)
        return 2
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("GATEWAY_HOST", "127.0.0.1"),
        port=int(os.environ.get("GATEWAY_PORT", "11435")),
        access_log=False,          # paths only, but keep logs minimal
        server_header=False,
        proxy_headers=False,
        # bound open connections: request bodies are additionally bounded
        # by GATEWAY_MAX_INFLIGHT_BYTES / _REQUESTS; extra room for status
        limit_concurrency=settings.max_inflight_requests + 32,
        ssl_certfile=cert or None,
        ssl_keyfile=key or None,
        log_level=os.environ.get("GATEWAY_LOG_LEVEL", "info").lower(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
