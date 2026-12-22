"""Text translation adapter for Interpres-Atom 2.0 (Issue #6).

Independent of the web server: it gets the Ollama address, model, limits,
glossary hints and the LLM scheduler slot from its caller.  Nothing is
written to disk and no text is logged.  See docs/v2/adapters/TEXT.md.
"""

from text_adapter.engine import TextEvent, TextTranslator, TranslatorSettings
from text_adapter.errors import (
    Cancelled,
    EngineBusy,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    InputTooLarge,
    TextAdapterError,
    TranslationFailed,
)
from text_adapter.gateway import GatewayLink, openai_base
from text_adapter.ollama import OllamaChatClient

__all__ = [
    "Cancelled",
    "EngineBusy",
    "EngineRejected",
    "EngineTimeout",
    "EngineUnavailable",
    "GatewayLink",
    "InputTooLarge",
    "OllamaChatClient",
    "TextAdapterError",
    "TextEvent",
    "TextTranslator",
    "TranslationFailed",
    "TranslatorSettings",
    "openai_base",
]
