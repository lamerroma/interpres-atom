"""Allowlisted error codes and safe messages.

Exceptions raised while reading or translating a document may carry
fragments of the document (a parser quoting a broken XML node, a key from
the model's JSON, a file name).  None of that may reach the stats database,
the server log or the response.  Errors are therefore reduced to a fixed
code; the user sees a fixed Ukrainian message for that code, the stats
database stores only the code, and logs store the code, the exception type
name and the code locations (file:line function) of the traceback, never
the exception text.
"""

from __future__ import annotations

import os
import traceback

MESSAGES: dict[str, str] = {
    "text_too_long": "Текст занадто довгий",
    "file_too_large": "Файл занадто великий",
    "pdf_too_many_pages": "PDF має забагато сторінок",
    "empty_file": "Файл порожній",
    "no_text": "У файлі не знайдено тексту для перекладу",
    "file_unreadable": "Не вдалося відкрити файл: він пошкоджений або має інший формат",
    "missing_dependency": "На сервері не встановлено потрібний модуль. Зверніться до адміністратора.",
    "missing_font": "На сервері немає шрифту з кирилицею для PDF. Зверніться до адміністратора.",
    "llm_timeout": "Сервер перекладу не встиг відповісти. Спробуйте пізніше.",
    "llm_http_error": "Сервер перекладу повернув помилку. Спробуйте пізніше.",
    "llm_empty": "Сервер перекладу повернув порожню відповідь. Спробуйте ще раз.",
    "llm_invalid_json": "Модель не повернула коректний результат. Спробуйте ще раз.",
    "llm_unreachable": "Немає з'єднання з сервером перекладу. Спробуйте пізніше.",
    "llm_interrupted": "Переклад перервано. Спробуйте ще раз.",
    "translation_failed": "Переклад не виконано. Спробуйте ще раз.",
    "result_quota": "Сервер переповнений результатами. Завантажте або закрийте попередні переклади й спробуйте пізніше.",
    "internal_error": "Помилка сервера. Спробуйте ще раз або зверніться до адміністратора.",
}

_FALLBACK = "internal_error"


def is_known(code) -> bool:
    return isinstance(code, str) and code in MESSAGES


def safe_code(code) -> str:
    """Return ``code`` if it is allowlisted, otherwise ``internal_error``."""
    return code if is_known(code) else _FALLBACK


def message(code) -> str:
    return MESSAGES[safe_code(code)]


def code_for_exception(exc: BaseException) -> str:
    """Map an exception to an allowlisted code (never its text)."""
    code = getattr(exc, "code", None)
    if is_known(code):
        return code
    try:
        import requests
        if isinstance(exc, requests.exceptions.Timeout):
            return "llm_timeout"
        if isinstance(exc, requests.exceptions.RequestException):
            return "llm_unreachable"
    except ImportError:  # pragma: no cover
        pass
    if isinstance(exc, ImportError):
        return "missing_dependency"
    return _FALLBACK


def describe(exc: BaseException) -> str:
    """Log-safe description: type name and code locations only."""
    frames = traceback.extract_tb(exc.__traceback__)[-6:]
    where = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
                        for f in reversed(frames))
    return f"{type(exc).__name__}" + (f" at {where}" if where else "")
