"""Errors of the text adapter.

Codes and HTTP statuses follow the adapter contract of docs/v2/ARCHITECTURE.md
(adapters/base.py in PR #11).  ``message`` is safe to show to the user: it
never contains the text being translated, the Ollama address or credentials.
"""

from __future__ import annotations

from typing import Optional


class TextAdapterError(Exception):
    code = "engine_error"
    default_message = "Помилка сервісу перекладу тексту."
    http_status = 502

    def __init__(self, message: Optional[str] = None):
        self.message = message or self.default_message
        super().__init__(self.message)


class EngineUnavailable(TextAdapterError):
    code = "engine_unavailable"
    default_message = "Сервер мовної моделі недоступний. Спробуйте пізніше."
    http_status = 503


class EngineTimeout(TextAdapterError):
    code = "engine_timeout"
    default_message = "Сервер мовної моделі не відповів вчасно. Спробуйте пізніше."
    http_status = 504


class EngineRejected(TextAdapterError):
    code = "engine_rejected"
    default_message = "Сервер мовної моделі відхилив запит."
    http_status = 502


class TranslationFailed(TextAdapterError):
    code = "translation_failed"
    default_message = "Модель не повернула коректний переклад. Спробуйте ще раз."
    http_status = 502


class EngineBusy(TextAdapterError):
    """The shared queue is full or the wait in it timed out (gateway 429/503).

    Not retried at once: a retry would only join the same full queue."""
    code = "engine_busy"
    default_message = "Черга перекладу зараз переповнена. Спробуйте за кілька хвилин."
    http_status = 503


class InputTooLarge(TextAdapterError):
    code = "input_too_large"
    default_message = "Текст занадто довгий."
    http_status = 413


class Cancelled(Exception):
    """The caller's cancel event was set; not an error for the user."""
