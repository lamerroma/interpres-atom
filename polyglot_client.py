"""Client of the internal Polyglot service (``polyglot_service/``).

Experimental second engine for text, shown on ``/polyglot``.  The translation
is returned exactly as Polyglot made it: no number restoring, emphasis fixes
or other post-processing of Interpres-Atom, so that the engines can be
compared.  Only the warnings are translated for the user, and one is added
when paragraphs are missing.

Transport is ``http.client``: no proxy from the environment, no redirects.
The service sends an event at least once a second, so the caller gets control
back often enough to notice a stop, and closing the generator closes the
connection, which cancels the job in the service and at the gateway.
"""

from __future__ import annotations

import http.client
import json
import re
from typing import Iterator, Optional
from urllib.parse import urlsplit

import error_codes

SILENCE_TIMEOUT = 20.0          # the service pings every second
_MAX_LINE = 8 << 20

MAX_TERMS = 200                 # as in polyglot_service/server.mjs
MAX_TERM_LEN = 200


class PolyglotError(Exception):
    """``code`` is one of ``error_codes.MESSAGES``."""

    def __init__(self, code):
        self.code = error_codes.safe_code(code)
        super().__init__(self.code)


class PolyglotCancelled(Exception):
    """The job was cancelled at the gateway or in the service."""


class PolyglotService:
    def __init__(self, url: str, timeout: float = 5.0):
        parts = urlsplit((url or "").strip().rstrip("/"))
        if parts.scheme != "http" or not parts.hostname or parts.username is not None \
                or parts.query or parts.fragment:
            raise ValueError("the Polyglot service URL must look like http://host:port")
        self.host, self.port, self.prefix = parts.hostname, parts.port or 80, parts.path
        self.timeout = timeout
        self._languages: Optional[frozenset] = None

    def _get(self, path: str) -> dict:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request("GET", self.prefix + path)
            resp = conn.getresponse()
            data = json.loads(resp.read(1 << 20))
            if resp.status != 200 or not isinstance(data, dict):
                raise PolyglotError("polyglot_unavailable")
            return data
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise PolyglotError("polyglot_unavailable") from e
        finally:
            conn.close()

    def version(self) -> str:
        return str(self._get("/health").get("version") or "")

    def languages(self) -> frozenset:
        """Language codes Polyglot supports (fixed for a running service)."""
        if self._languages is None:
            self._languages = frozenset(
                item["code"] for item in self._get("/v1/languages").get("languages", [])
                if isinstance(item, dict) and isinstance(item.get("code"), str))
        return self._languages

    def translate(self, job: dict, headers: dict) -> Iterator[dict]:
        """Events of one job; ends after ``result``.

        ``headers`` is the per-job credential for the gateway.  Raises
        :class:`PolyglotError` or :class:`PolyglotCancelled`."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        resp = None
        try:
            try:
                conn.connect()
                conn.sock.settimeout(SILENCE_TIMEOUT)
                conn.request("POST", self.prefix + "/v1/translate",
                             body=json.dumps(job, ensure_ascii=False).encode("utf-8"),
                             headers={**headers, "Content-Type": "application/json"})
                resp = conn.getresponse()
                if resp.status != 200:
                    raise PolyglotError(_code(resp.readline(4096)) or "polyglot_unavailable")
            except (OSError, http.client.HTTPException) as e:
                raise PolyglotError("polyglot_unavailable") from e
            while True:
                try:
                    line = resp.readline(_MAX_LINE)
                    event = json.loads(line) if line.endswith(b"\n") else None
                except (OSError, http.client.HTTPException, ValueError) as e:
                    raise PolyglotError("polyglot_unavailable") from e
                if not isinstance(event, dict):         # ended without a result
                    raise PolyglotError("polyglot_unavailable")
                if event.get("type") == "error":
                    if event.get("code") == "cancelled":
                        raise PolyglotCancelled()
                    raise PolyglotError(event.get("code"))
                yield event
                if event.get("type") == "result":
                    return
        finally:
            if resp is not None:
                resp.close()
            conn.close()


def _code(line: bytes) -> Optional[str]:
    try:
        code = json.loads(line).get("code")
    except (ValueError, AttributeError):
        return None
    return code if error_codes.is_known(code) else None


def merge_glossary(own: list, found: list) -> list[dict]:
    """The user's own terms first; they override Interpres-Atom's entries."""
    merged: dict[str, dict] = {}
    for source, target in own + found:
        merged.setdefault(source.strip().lower(),
                          {"source": source.strip(), "target": target.strip()})
    return list(merged.values())[:MAX_TERMS]


_WARNINGS = (
    (r"hit the num_predict cap", "Модель обрізала відповідь: для частини тексту залишено ОРИГІНАЛ."),
    (r"returned empty output", "Модель повернула порожню відповідь: для частини тексту залишено ОРИГІНАЛ."),
    (r"identical to source", "Переклад частини тексту збігається з оригіналом."),
    (r"may be truncated: output is (\d+)%", "Можливо, частину тексту втрачено: довжина перекладу {0}% від оригіналу."),
    (r"hallucinated text: output is (\d+)%", "Можливо, модель додала зайвий текст: довжина перекладу {0}% від оригіналу."),
    (r"replacement/control characters", "У перекладі є пошкоджені символи."),
    (r"model commentary", "Можливо, переклад містить коментар моделі."),
)


def warnings_uk(warnings) -> list[str]:
    """Polyglot's validation messages in Ukrainian, without repeats."""
    out = []
    for warning in warnings or ():
        for pattern, text in _WARNINGS:
            m = re.search(pattern, str(warning))
            if m:
                out.append(text.format(*m.groups()))
                break
        else:
            out.append("Перевірка Polyglot повідомила про можливу помилку перекладу.")
    return list(dict.fromkeys(out))


def _paragraphs(text: str) -> int:
    return sum(1 for p in re.split(r"\n\s*\n", text) if p.strip())


def paragraph_warning(source: str, translation: str) -> Optional[str]:
    """Polyglot sends several paragraphs in one call and does not notice when
    the model stops after the first one or joins them."""
    before, after = _paragraphs(source), _paragraphs(translation)
    if after < before:
        return (f"Абзаців у перекладі менше, ніж в оригіналі ({after} замість {before}): "
                "перевірте, чи текст не втрачено.")
    return None
