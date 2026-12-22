"""Link between the text adapter and the Ollama Gateway (Issues #6, #8).

In gateway mode the text adapter does not hold a slot of the local
``LLMScheduler``: every model call waits in the one shared queue of the
gateway, which grants the GPU per call.  This module only builds the
credentials and talks to the gateway's job API:

* ``credentials(session, job)`` -> ``Authorization: Bearer
  <token>:<owner>:<job>:text``; the owner tag is an HMAC of the user's
  session id with a per-process random salt, so neither the session id nor
  anything about the user leaves Interpres-Atom;
* ``cancel(job)`` -> ``DELETE /gateway/v1/jobs/{job}``: stops the job's
  queued and running calls and makes the gateway refuse late retries (409);
* ``job_state(job)`` -> ``GET /gateway/v1/jobs/{job}`` for the queue
  position shown to the user.

The token is read by the caller from the environment or a secret file; it
is never written to disk, logged or shown (``repr`` hides it).  Transport is
``http.client`` like ``text_adapter.ollama``: no proxy from the environment,
no redirects, one short-lived connection per call.
"""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import secrets
from typing import Optional
from urllib.parse import quote, urlsplit

from ollama_gateway.client import (
    IDENTITY_PATH, gateway_api_key, gateway_headers, identity_answer, identity_request,
    job_tag, owner_tag,
)

log = logging.getLogger("translator.text_adapter")

KIND_TEXT = "text"
_MAX_BODY = 64 * 1024


def openai_base(url: str) -> str:
    """``http://host:port/prefix/v1`` -> ``http://host:port/prefix``."""
    parts = urlsplit((url or "").strip().rstrip("/"))
    if parts.scheme not in ("http", "https") or not parts.hostname \
            or parts.username is not None or parts.query or parts.fragment \
            or not parts.path.endswith("/v1") or parts.port == 0:
        raise ValueError("the LLM URL must look like http://host:port/v1")
    return f"{parts.scheme}://{parts.netloc}{parts.path[:-3]}"


class GatewayLink:
    def __init__(self, base_url: str, token: str, *, salt: Optional[str] = None,
                 timeout: float = 5.0, queue_timeout: float = 900.0):
        url = urlsplit((base_url or "").strip().rstrip("/"))
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("gateway URL must be an http(s) URL")
        token = (token or "").strip()
        if len(token) < 16 or ":" in token or any(c.isspace() for c in token):
            raise ValueError("gateway token must be >= 16 characters without ':' or spaces")
        self.base_url = f"{url.scheme}://{url.netloc}{url.path}"
        self._token = token
        # per-process salt: owner tags are stable while the process lives,
        # cannot be linked to session cookies and change after a restart
        self._salt = salt or secrets.token_hex(16)
        self.timeout = float(timeout)
        self.queue_timeout = float(queue_timeout)

    def __repr__(self) -> str:
        return f"GatewayLink({self.base_url!r})"

    # ── credentials ─────────────────────────────────────────────────────────
    def owner(self, session_id: Optional[str]) -> Optional[str]:
        return owner_tag(session_id, self._salt) if session_id else None

    def credentials(self, session_id: Optional[str], job: str,
                    kind: str = KIND_TEXT) -> dict:
        return gateway_headers(self._token, self.owner(session_id), job, kind)

    def api_key(self, session_id: Optional[str], job: str, kind: str) -> str:
        """The same credential as an OpenAI ``api_key`` (for DocuTranslate)."""
        return gateway_api_key(self._token, self.owner(session_id), job, kind)

    # ── job API ─────────────────────────────────────────────────────────────
    def cancel(self, job: str) -> Optional[int]:
        """Cancel the job's queued and running calls; ``None`` on failure."""
        data = self._call("DELETE", job)
        if isinstance(data, dict) and isinstance(data.get("cancelled"), int):
            return data["cancelled"]
        return None

    def job_state(self, job: str) -> Optional[dict]:
        """``{"state", "ahead"}`` of the job at the gateway, or ``None``."""
        data = self._call("GET", job)
        if not isinstance(data, dict) or not isinstance(data.get("state"), str):
            return None
        ahead = data.get("ahead")
        return {"state": data["state"],
                "ahead": ahead if isinstance(ahead, int) else None}

    # ── identity ────────────────────────────────────────────────────────────
    def leads_here(self, llm_url: str) -> bool:
        """True if ``llm_url`` (OpenAI-style, ending in ``/v1``) is an address
        of this same gateway process.

        The plain address of this link needs no request.  Any other address
        must prove it: both addresses are asked for the gateway instance.  The
        token is not sent, so asking Ollama or a stranger by mistake reveals
        nothing.  Fails closed: no answer or a wrong one is False."""
        try:
            base = openai_base(llm_url)
        except ValueError:
            return False
        if base == self.base_url:
            return True
        there = self._instance(base)
        return there is not None and there == self._instance(self.base_url)

    def _instance(self, base: str) -> Optional[str]:
        nonce = secrets.token_hex(16)
        data = self._request("GET", base, IDENTITY_PATH,
                             identity_request(self._token, nonce), "identity check")
        if not isinstance(data, dict):
            return None
        instance, proof = data.get("instance"), data.get("proof")
        if not isinstance(instance, str) or not isinstance(proof, str):
            return None
        want = identity_answer(self._token, nonce, instance)
        return instance if hmac.compare_digest(want.encode(), proof.encode()) else None

    def _call(self, method: str, job: str):
        return self._request(method, self.base_url,
                             f"/gateway/v1/jobs/{quote(job_tag(job), safe='')}",
                             gateway_headers(self._token), "job API")

    def _request(self, method: str, base: str, path: str, headers: dict, what: str):
        url = urlsplit(base)
        cls = (http.client.HTTPSConnection if url.scheme == "https"
               else http.client.HTTPConnection)
        conn = cls(url.hostname, url.port, timeout=self.timeout)
        try:
            conn.request(method, url.path + path, headers={**headers, "Connection": "close"})
            resp = conn.getresponse()
            body = resp.read(_MAX_BODY + 1)
            if resp.status != 200 or len(body) > _MAX_BODY:
                log.warning("Gateway %s %s answered HTTP %s", what, method, resp.status)
                return None
            return json.loads(body)
        except (OSError, http.client.HTTPException, ValueError) as e:
            log.warning("Gateway %s %s failed: %s", what, method, type(e).__name__)
            return None
        finally:
            conn.close()
