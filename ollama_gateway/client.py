"""Helpers for backend modules that call Ollama through the gateway.

No network code: modules keep their own HTTP clients and only build the
credential.  Example for an OpenAI-compatible engine (DocuTranslate)::

    api_key = gateway_api_key(token, owner_tag(session_id, salt), job_id, "file")

and for native Ollama calls (Interpres-Atom)::

    headers = gateway_headers(token, owner_tag(session_id, salt), job_id, "text")
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Optional

_SAFE = re.compile(r"[^A-Za-z0-9_.\-]")


def owner_tag(session_id: str, salt: str) -> str:
    """Opaque, stable per-session owner tag (no user data leaves the module)."""
    digest = hmac.new(salt.encode(), session_id.encode(), hashlib.sha256).hexdigest()
    return "o" + digest[:31]


def job_tag(job_id: str) -> str:
    """Make an internal job id safe for the gateway (``[A-Za-z0-9_.-]{1,64}``)."""
    tag = _SAFE.sub("_", str(job_id))[:64]
    return tag or "job"


def gateway_api_key(token: str, owner: Optional[str] = None,
                    job: Optional[str] = None, kind: Optional[str] = None) -> str:
    parts = [token, owner or "", job_tag(job) if job else "", kind or ""]
    return ":".join(parts).rstrip(":")


# ── identity check ──────────────────────────────────────────────────────────
# Lets a module that already holds a gateway token find out whether some other
# address (the one DocuTranslate is told to use) leads to the same gateway
# process.  The token itself is never sent to that address: both sides only
# show an HMAC over a one-time nonce.
NONCE_HEADER = "X-Interpres-Nonce"
PROOF_HEADER = "X-Interpres-Proof"
IDENTITY_PATH = "/gateway/v1/identity"


def _proof(token: str, *parts: str) -> str:
    text = "|".join(("interpres-gateway-identity", *parts))
    return hmac.new(token.encode(), text.encode(), hashlib.sha256).hexdigest()


def identity_request(token: str, nonce: str) -> dict:
    return {NONCE_HEADER: nonce, PROOF_HEADER: _proof(token, "ask", nonce)}


def identity_answer(token: str, nonce: str, instance: str) -> str:
    return _proof(token, "answer", nonce, instance)


def gateway_headers(token: str, owner: Optional[str] = None,
                    job: Optional[str] = None, kind: Optional[str] = None) -> dict:
    return {"Authorization": "Bearer " + gateway_api_key(token, owner, job, kind)}
