"""Text translation engine: segmentation, batching, Ollama calls, checks.

Usage::

    translator = TextTranslator(OllamaChatClient(url, model), settings,
                                glossary_hint=..., slot=...)
    for event in translator.translate(text, "auto", "Ukrainian", cancel):
        ...  # TextEvent("progress" | "partial" | "result")

The work runs in a worker thread so that streamed model output can be
passed on while the call is still running.  Closing the generator (for
example when the browser disconnects) or setting ``cancel`` stops the
worker and closes the connection to Ollama, which stops generation.

Each request to Ollama is made inside ``slot()``: the local LLM scheduler
of the server, or nothing in gateway mode, where every call waits in the
shared queue of the Ollama Gateway instead (never in both).  ``heartbeat``
is called by the consumer when no event came for a while; it may return a
``queue`` event (position at the gateway) to pass on to the user.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable, ContextManager, Iterator, Optional

from text_adapter import checks, literals, locales, numfmt, prompts, quantities, segments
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
from text_adapter.ollama import OllamaChatClient

log = logging.getLogger("translator.text_adapter")


@dataclass
class TranslatorSettings:
    max_chars: int = 30000        # longest accepted input
    batch_chars: int = 3000       # characters of source per JSON request
    batch_items: int = 40         # segments per JSON request
    max_segment: int = 1500       # longer segments are split at sentence ends
    retries: int = 2              # attempts per request
    custom_prompt: str = ""       # admin's extra instruction (JSON requests)
    soft_wraps: bool = True       # join lines broken mid-sentence
    repair_identifiers: bool = True
    # "source": numbers as written in the source; "target": quantities in the
    # format of the target language (numfmt)
    number_format: str = numfmt.SOURCE
    partial_interval: float = 0.25  # seconds between streamed updates
    heartbeat_interval: float = 2.0  # seconds without events before heartbeat()


@dataclass
class TextEvent:
    type: str                      # "progress" | "partial" | "result" | "queue"
    text: Optional[str] = None
    ahead: Optional[int] = None    # "queue": calls ahead at the gateway
    done: Optional[int] = None
    total: Optional[int] = None
    warnings: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)


class _Stop:
    """Cancel flag: the caller's event or the generator being closed."""

    def __init__(self, outer):
        self.outer = outer
        self.inner = threading.Event()

    def is_set(self) -> bool:
        return self.inner.is_set() or bool(self.outer is not None and self.outer.is_set())


class _BatchInvalid(Exception):
    """The model answer for a JSON batch could not be used."""


_DONE = object()


class TextTranslator:
    def __init__(self, client: OllamaChatClient,
                 settings: Optional[TranslatorSettings] = None, *,
                 glossary_hint: Optional[Callable[[str, str, str], str]] = None,
                 abbreviations: Optional[Callable[[str, str, str], list]] = None,
                 slot: Optional[Callable[[], ContextManager]] = None,
                 postprocess: Optional[Callable[[str, str, str], str]] = None,
                 heartbeat: Optional[Callable[[], Optional[TextEvent]]] = None,
                 trace: Optional[Callable[[str, str, str], None]] = None):
        self.client = client
        self.settings = settings or TranslatorSettings()
        self._hint = glossary_hint or (lambda text, src, tgt: "")
        # technical abbreviations of a text that must stay in the translation
        self._abbreviations = abbreviations or (lambda text, src, tgt: [])
        self._slot = slot or nullcontext
        # benchmark only: trace(stage, source, text) sees every version of a
        # segment; the server never sets it
        self._trace = trace or (lambda stage, src, text: None)
        self._heartbeat = heartbeat
        if postprocess is None:
            import postprocess as _pp
            postprocess = lambda src, out, tgt: _pp.postprocess(src, out, tgt)  # noqa: E731
        self._post = postprocess

    def health(self) -> dict:
        return self.client.health()

    # ── public API ──────────────────────────────────────────────────────────
    def translate(self, text: str, lang_from: str, lang_to: str,
                  cancel: Optional[threading.Event] = None) -> Iterator[TextEvent]:
        if len(text) > self.settings.max_chars:
            raise InputTooLarge(f"Текст занадто довгий: {len(text)} символів "
                                f"(максимум {self.settings.max_chars})")
        stop = _Stop(cancel)
        events: queue.Queue = queue.Queue()
        worker = threading.Thread(
            target=self._worker, name="text-adapter",
            args=(text, lang_from or "auto", lang_to or "Ukrainian", stop, events),
            daemon=True,
        )
        worker.start()
        quiet_since = time.monotonic()
        try:
            while True:
                try:
                    item = events.get(timeout=0.5)
                except queue.Empty:
                    if stop.is_set() and not worker.is_alive():
                        raise Cancelled()
                    if (self._heartbeat is not None and not stop.is_set()
                            and time.monotonic() - quiet_since
                            >= self.settings.heartbeat_interval):
                        quiet_since = time.monotonic()
                        beat = self._heartbeat()
                        if beat is not None:
                            yield beat
                    continue
                quiet_since = time.monotonic()
                if item is _DONE:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            stop.inner.set()
            worker.join(timeout=2)

    # ── worker ──────────────────────────────────────────────────────────────
    def _worker(self, text, lang_from, lang_to, stop, events):
        try:
            self._run(text, lang_from, lang_to, stop, events.put)
            events.put(_DONE)
        except BaseException as e:  # passed to the consumer thread
            events.put(e)

    def _run(self, text, lang_from, lang_to, stop, emit):
        s = self.settings
        source = text.replace("\r\n", "\n").replace("\r", "\n")
        items = segments.split(source, s.max_segment, s.soft_wraps)
        locale = source_locale(source, lang_from)
        groups = segments.batches(items, s.batch_chars, s.batch_items)
        stats = {"requests": 0, "tokens_in": 0, "tokens_out": 0, "segments": 0}
        translated: dict[int, str] = {}
        emit(TextEvent("progress", done=0, total=len(groups)))

        for n, group in enumerate(groups):
            if stop.is_set():
                raise Cancelled()
            ctx = _Ctx(self, items, translated, lang_from, lang_to, stop, emit, stats, locale)
            translated.update(ctx.group(group))
            stats["segments"] += len(group)
            emit(TextEvent("progress", done=n + 1, total=len(groups)))
            emit(TextEvent("partial", text=segments.prefix(items, translated)))

        done = [(items[i].text, translated[i]) for g in groups for i in g]
        warnings = number_warnings([checks.compare(a, b, locale, lang_to) for a, b in done])
        warnings += meaning_warnings(done, self._abbreviations, lang_from, locale, lang_to)
        result = segments.join(items, translated)
        emit(TextEvent("result", text=result, warnings=warnings, stats=stats))


def source_locale(text: str, lang_from: str) -> str:
    """Whose number rules the source follows: the language the user chose or,
    with "auto", the detected one.  "auto" again if that is not clear or the
    numbers of the text contradict it ("1,234" beside "12,5" in English)."""
    if not locales.is_auto(lang_from):
        return lang_from
    found = locales.detect(text)
    return found if found and quantities.comma_style(text, found) else "auto"


def meaning_warnings(pairs: list, abbreviations: Callable, lang_from: str, locale: str,
                     lang_to: str) -> list[str]:
    """Warnings about abbreviations, negations and JSON of translated segments."""
    out = []
    lost = [t for a, b in pairs
            for t in checks.lost_abbreviations(abbreviations(a, lang_from, lang_to), b)]
    if lost:
        out.append("У перекладі немає абревіатур оригіналу: " + _shown(lost) + ".")
    denied = sum(checks.lost_negation(a, b, locale, lang_to) for a, b in pairs)
    if denied:
        out.append("Перевірте заперечення: в оригіналі воно є, у перекладі не знайдено "
                   f"(фрагментів: {denied}).")
    if any(literals.lost(a, b) for a, b in pairs):
        out.append("Перевірте JSON у тексті: переклад змінив його.")
    return out


def number_warnings(found: list) -> list[str]:
    """User-facing warnings about codes and numbers; empty if all match.

    The checks are heuristic: no warning does not prove the translation of
    technical data is exact (docs/v2/adapters/TEXT.md)."""
    missing = [t for f in found for t in f.missing]
    extra = [t for f in found for t in f.extra]
    reordered = sum(1 for f in found if f.reordered)
    out = []
    if missing:
        out.append("Перевірте: у перекладі бракує позначень або чисел оригіналу: "
                   + _shown(missing) + ".")
    if extra:
        out.append("Перевірте: у перекладі є числа, яких немає в оригіналі: "
                   + _shown(extra) + ".")
    units = [t for f in found for t in f.units]
    if units:
        out.append("Перевірте одиниці вимірювання: " + _shown(units) + ".")
    ambiguous = [f"{a} → {b}" for f in found for a, b in f.ambiguous]
    if ambiguous:
        out.append("Кому в числі можна прочитати двояко (тисячі або дріб), перевірте значення: "
                   + _shown(ambiguous) + ".")
    notation = [str(n) for f in found for n in f.notation]
    if notation:
        out.append("Числа записано як в оригіналі, але кома в них за правилами мови перекладу "
                   "має інше значення: " + _shown(notation) + ".")
    if reordered:
        out.append(f"Перевірте порядок чисел (фрагментів: {reordered}).")
    return out


def _shown(tokens: list, limit: int = 8) -> str:
    counts: dict[str, int] = {}
    for t in tokens:
        counts[t] = counts.get(t, 0) + 1
    items = [f"{t} ×{n}" if n > 1 else t for t, n in counts.items()]
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" та ще {more}" if more > 0 else "")


class _Ctx:
    """State of one translation job inside the worker thread."""

    def __init__(self, tr: TextTranslator, items, translated, lang_from, lang_to,
                 stop, emit, stats, locale):
        self.tr = tr
        self.s = tr.settings
        self.items = items
        self.translated = translated
        self.lang_from = lang_from
        self.lang_to = lang_to
        self.stop = stop
        self.emit = emit
        self.stats = stats
        self.locale = locale        # whose number rules the source follows

    # one group of segments → {index: translation}
    def group(self, idx: list[int]) -> dict[int, str]:
        if len(idx) == 1:
            out = {idx[0]: self.single(idx[0], stream=True)}
        else:
            try:
                out = self.batch(idx)
            except _BatchInvalid:
                if self.stop.is_set():
                    raise Cancelled()
                half = len(idx) // 2
                log.info("JSON batch of %d segments unusable; splitting", len(idx))
                out = self.group(idx[:half])
                out.update(self.group(idx[half:]))
                return out
        if self.s.repair_identifiers:
            for i in list(out):
                out[i] = self.repair(i, out[i])
        return out

    def call(self, prompt: str, on_token=None, streamed=lambda: False):
        """One Ollama request inside the scheduler slot, with retries on
        transport errors.  Returns the ChatReply."""
        last: Optional[TextAdapterError] = None
        for attempt in range(max(1, self.s.retries)):
            if self.stop.is_set():
                raise Cancelled()
            try:
                with self.tr._slot():
                    if self.stop.is_set():
                        raise Cancelled()
                    reply = self.tr.client.chat(prompt, self.stop, on_token=on_token)
                self.stats["requests"] += 1
                self.stats["tokens_in"] += reply.prompt_tokens
                self.stats["tokens_out"] += reply.output_tokens
                return reply
            except (EngineRejected, EngineBusy):
                raise
            except (EngineUnavailable, EngineTimeout, TranslationFailed) as e:
                last = e
                log.warning("Ollama request failed (%s), attempt %d/%d",
                            e.code, attempt + 1, self.s.retries)
                if streamed():
                    raise  # part of the answer was already shown: do not repeat
        raise last or TranslationFailed()

    def batch(self, idx: list[int]) -> dict[int, str]:
        keys = {str(n + 1): i for n, i in enumerate(idx)}
        payload = {k: self.items[i].text for k, i in keys.items()}
        hint = self.tr._hint("\n".join(payload.values()), self.lang_from, self.lang_to)
        prompt = prompts.batch(payload, self.lang_to, hint, self.s.custom_prompt,
                               lang_from=self.lang_from)
        for attempt in range(max(1, self.s.retries)):
            reply = self.call(prompt)
            if reply.truncated:
                raise _BatchInvalid()  # too long for num_predict: split it
            parsed = checks.parse_json_reply(reply.text)
            if parsed is not None and all(parsed.get(k, "").strip() for k in keys):
                return {i: self.accept(i, parsed[k]) for k, i in keys.items()}
            log.warning("JSON batch answer invalid, attempt %d", attempt + 1)
        raise _BatchInvalid()

    def single(self, i: int, stream: bool = False) -> str:
        src = self.items[i].text
        prompt = prompts.single(src, self.lang_to,
                                self.tr._hint(src, self.lang_from, self.lang_to),
                                lang_from=self.lang_from)
        on_token = None
        buf: list[str] = []
        if stream:
            last = [0.0]

            def on_token(tok):
                buf.append(tok)
                now = time.monotonic()
                if now - last[0] >= self.s.partial_interval:
                    last[0] = now
                    self.emit(TextEvent("partial", text=segments.prefix(
                        self.items, self.translated, (i, "".join(buf)))))
        for attempt in range(max(1, self.s.retries)):
            reply = self.call(prompt, on_token, streamed=lambda: bool(buf))
            text = reply.text.strip()
            if text and not reply.truncated:
                return self.accept(i, text)
            if buf:
                break
        raise TranslationFailed()

    def again(self, i: int, keep: Optional[list] = None) -> Optional[str]:
        """Another attempt for one segment as a JSON object; None if the
        answer is not one clean line."""
        src = self.items[i].text
        reply = self.call(prompts.retry(src, self.lang_to,
                                        self.tr._hint(src, self.lang_from, self.lang_to),
                                        keep, lang_from=self.lang_from))
        parsed = None if reply.truncated else checks.parse_json_reply(reply.text)
        text = (parsed or {}).get("1", "")
        self.tr._trace("retry_raw", src, text)
        out = self.finish(src, text)
        if not checks.acceptable(src, out):
            return None
        self.tr._trace("retry_post", src, out)
        return out

    def accept(self, i: int, raw: str) -> str:
        """The first answer for a segment, cleaned.  An answer with foreign
        lines (options, comments, a copied list) is asked for once more."""
        src = self.items[i].text
        self.tr._trace("raw", src, raw)
        out = self.finish(src, raw)
        if not checks.acceptable(src, out):
            log.info("Model answer has foreign lines or lacks text; asking again")
            try:
                fixed = self.again(i)
            except TranslationFailed:
                fixed = None
            if fixed is None and not out.strip():
                raise TranslationFailed()
            # the layout is the source's: never a line break inside a segment
            out = fixed if fixed is not None else " ".join(out.split())
        self.tr._trace("post", src, out)
        return out

    def problems(self, src: str, out: str) -> tuple[int, list]:
        """How many facts are lost or changed, and what a retry must keep."""
        issues = checks.compare(src, out, self.locale, self.lang_to)
        lost = checks.lost_abbreviations(
            self.tr._abbreviations(src, self.lang_from, self.lang_to), out)
        json_lost = literals.lost(src, out)
        count = (issues.changes + len(lost) + len(json_lost)
                 + checks.lost_negation(src, out, self.locale, self.lang_to))
        return count, list(dict.fromkeys(issues.missing + lost + json_lost))

    def repair(self, i: int, out: str) -> str:
        """Translate again, naming the codes and numbers to keep, when the
        translation lost, changed or added some.  The new translation is used
        only if it is one clean line and has fewer such problems."""
        src = self.items[i].text
        count, keep = self.problems(src, out)
        if not count:
            return out
        try:
            fixed = self.again(i, keep or checks.protected_tokens(src))
        except TranslationFailed:
            return out
        if fixed is not None and self.problems(src, fixed)[0] < count:
            return fixed
        return out

    def finish(self, src: str, out: str) -> str:
        """Clean-up without the model: chatter, foreign lines, numbers, JSON."""
        text = checks.strip_echo(src, checks.clean_reply(src, out))
        text = numfmt.as_source(src, self.tr._post(src, text, self.lang_to),
                                self.locale, self.lang_to)
        if self.s.number_format == numfmt.TARGET:
            text = numfmt.localize(src, text, self.locale, self.lang_to)
        return literals.restore_inline(src, text)
