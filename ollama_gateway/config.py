"""Gateway settings, read only from environment variables (or a JSON file
named by ``GATEWAY_CLIENTS_FILE`` for client tokens, e.g. a Docker secret).

Nothing here is ever written to disk or logged; tokens are kept out of
``repr``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

from ollama_gateway.policy import KIND_FILE, KIND_TEXT, KINDS

TAG_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Client:
    """A module allowed to use the gateway (Interpres-Atom, DocuTranslate…)."""
    name: str
    token: str = field(repr=False)
    # kinds this module may claim; the first one is the default.  A module
    # cannot claim a kind it was not configured for (e.g. DocuTranslate can
    # not jump the queue by calling its chunks "text").
    kinds: tuple[str, ...] = (KIND_TEXT,)

    @property
    def default_kind(self) -> str:
        return self.kinds[0]


@dataclass
class Settings:
    ollama_url: str = "http://127.0.0.1:11434"
    slots: int = 1
    max_waiting: int = 200
    max_waiting_per_owner: int = 20
    queue_timeout: float = 900.0
    connect_timeout: float = 10.0
    read_timeout: float = 300.0
    request_timeout: float = 1800.0
    # after an aborted generation the slot is held this long before the next
    # call starts, so Ollama has time to stop the cancelled inference
    abort_grace: float = 1.0
    # how long a cancelled job tag stays refused (late retries of its chunks)
    cancelled_job_ttl: float = 600.0
    max_body_bytes: int = 2 * 1024 * 1024
    # total RAM for request bodies held by the gateway (inbound + queued +
    # active); keep well below the process memory limit (Compose: 256 MiB)
    max_inflight_bytes: int = 64 * 1024 * 1024
    # requests holding a body at once (inbound + queued + active + grace)
    max_inflight_requests: int = 256
    # time allowed to receive one request body
    body_timeout: float = 30.0
    allowed_models: tuple[str, ...] = ()
    clients: tuple[Client, ...] = ()
    monitor_token: Optional[str] = field(default=None, repr=False)
    admin_token: Optional[str] = field(default=None, repr=False)
    allow_anonymous: bool = False
    gpu_metrics: str = "auto"          # auto | nvidia-smi | off
    status_cache_seconds: float = 2.0

    def validate(self) -> "Settings":
        if not re.match(r"^https?://[^/\s]+", self.ollama_url or ""):
            raise ConfigError("GATEWAY_OLLAMA_URL must be an http(s) URL")
        self.ollama_url = self.ollama_url.rstrip("/")
        if self.ollama_url.endswith("/v1"):
            self.ollama_url = self.ollama_url[:-3]
        if self.slots < 1:
            raise ConfigError("GATEWAY_SLOTS must be >= 1")
        if self.max_waiting < 1 or self.max_waiting_per_owner < 1:
            raise ConfigError("queue limits must be >= 1")
        if self.max_body_bytes < 1 or self.max_inflight_bytes < self.max_body_bytes:
            raise ConfigError("GATEWAY_MAX_INFLIGHT_BYTES must be >= GATEWAY_MAX_BODY_BYTES >= 1")
        if self.max_inflight_requests < self.slots:
            raise ConfigError("GATEWAY_MAX_INFLIGHT_REQUESTS must be >= GATEWAY_SLOTS")
        if self.body_timeout <= 0:
            raise ConfigError("GATEWAY_BODY_TIMEOUT must be > 0")
        if self.abort_grace < 0 or self.cancelled_job_ttl < 0:
            raise ConfigError("abort_grace and cancelled_job_ttl must be >= 0")
        for name in ("queue_timeout", "connect_timeout", "read_timeout",
                     "request_timeout"):
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} must be > 0")
        if self.gpu_metrics not in ("auto", "nvidia-smi", "off"):
            raise ConfigError("GATEWAY_GPU_METRICS must be auto, nvidia-smi or off")
        if not self.clients and not self.allow_anonymous:
            raise ConfigError(
                "No clients configured: set GATEWAY_CLIENTS or GATEWAY_CLIENTS_FILE "
                "(or GATEWAY_ALLOW_ANONYMOUS=1 for a local test only)")
        names, tokens = set(), set()
        for c in self.clients:
            if not TAG_RE.match(c.name):
                raise ConfigError("client names may use only A-Z a-z 0-9 _ . -")
            if len(c.token) < 16 or ":" in c.token or any(ch.isspace() for ch in c.token):
                raise ConfigError(f"token of client {c.name!r} must be >= 16 chars "
                                  "without ':' or spaces")
            if not c.kinds or any(k not in KINDS for k in c.kinds):
                raise ConfigError(f"client {c.name!r}: kinds must be text and/or file")
            if c.name in names or c.token in tokens:
                raise ConfigError("client names and tokens must be unique")
            names.add(c.name)
            tokens.add(c.token)
        for t in (self.monitor_token, self.admin_token):
            if t is not None and len(t) < 16:
                raise ConfigError("monitor/admin tokens must be >= 16 chars")
        return self


def _parse_clients(spec: str) -> list[Client]:
    """``name=token[:kind[|kind]],name2=token2[:kind]``."""
    out = []
    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ConfigError("GATEWAY_CLIENTS items look like name=token[:kind]")
        name, rest = item.split("=", 1)
        token, _, kind = rest.partition(":")
        kinds = tuple(k.strip() for k in (kind or KIND_TEXT).split("|") if k.strip())
        out.append(Client(name.strip(), token.strip(), kinds))
    return out


def _clients_from_file(path: str) -> list[Client]:
    """JSON: ``[{"name": "...", "token": "...", "kinds": ["file"]}]``."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read GATEWAY_CLIENTS_FILE: {type(e).__name__}") from None
    if not isinstance(data, list):
        raise ConfigError("GATEWAY_CLIENTS_FILE must hold a JSON list")
    out = []
    for d in data:
        if not isinstance(d, dict):
            continue
        kinds = d.get("kinds") or [d.get("kind") or KIND_TEXT]
        if isinstance(kinds, str):
            kinds = kinds.split("|")
        out.append(Client(str(d.get("name", "")), str(d.get("token", "")),
                          tuple(str(k) for k in kinds)))
    return out


def _num(env, name, default, cast=float):
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None


def _secret(env, name) -> Optional[str]:
    value = env.get(name)
    if not value:
        path = env.get(name + "_FILE")
        if path:
            try:
                with open(path, encoding="utf-8") as fh:
                    value = fh.read().strip()
            except OSError:
                raise ConfigError(f"cannot read {name}_FILE") from None
    return value or None


def from_env(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if env is None else env
    clients = _parse_clients(env.get("GATEWAY_CLIENTS", ""))
    if env.get("GATEWAY_CLIENTS_FILE"):
        clients += _clients_from_file(env["GATEWAY_CLIENTS_FILE"])
    models = tuple(m.strip() for m in env.get("GATEWAY_ALLOWED_MODELS", "").split(",")
                   if m.strip())
    return Settings(
        ollama_url=env.get("GATEWAY_OLLAMA_URL", Settings.ollama_url),
        slots=_num(env, "GATEWAY_SLOTS", 1, int),
        max_waiting=_num(env, "GATEWAY_MAX_WAITING", 200, int),
        max_waiting_per_owner=_num(env, "GATEWAY_MAX_WAITING_PER_OWNER", 20, int),
        queue_timeout=_num(env, "GATEWAY_QUEUE_TIMEOUT", 900.0),
        connect_timeout=_num(env, "GATEWAY_CONNECT_TIMEOUT", 10.0),
        read_timeout=_num(env, "GATEWAY_READ_TIMEOUT", 300.0),
        request_timeout=_num(env, "GATEWAY_REQUEST_TIMEOUT", 1800.0),
        abort_grace=_num(env, "GATEWAY_ABORT_GRACE", 1.0),
        cancelled_job_ttl=_num(env, "GATEWAY_CANCELLED_JOB_TTL", 600.0),
        max_body_bytes=_num(env, "GATEWAY_MAX_BODY_BYTES", 2 * 1024 * 1024, int),
        max_inflight_bytes=_num(env, "GATEWAY_MAX_INFLIGHT_BYTES", 64 * 1024 * 1024, int),
        max_inflight_requests=_num(env, "GATEWAY_MAX_INFLIGHT_REQUESTS", 256, int),
        body_timeout=_num(env, "GATEWAY_BODY_TIMEOUT", 30.0),
        allowed_models=models,
        clients=tuple(clients),
        monitor_token=_secret(env, "GATEWAY_MONITOR_TOKEN"),
        admin_token=_secret(env, "GATEWAY_ADMIN_TOKEN"),
        allow_anonymous=env.get("GATEWAY_ALLOW_ANONYMOUS", "") == "1",
        gpu_metrics=env.get("GATEWAY_GPU_METRICS", "auto"),
        status_cache_seconds=_num(env, "GATEWAY_STATUS_CACHE", 2.0),
    ).validate()


__all__ = ["Client", "ConfigError", "Settings", "from_env", "TAG_RE",
           "KIND_TEXT", "KIND_FILE"]
