"""Unit tests of text_adapter (Issue #6).  Synthetic data, no network."""

import json
import logging
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

import requests

from text_adapter import (
    Cancelled,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    InputTooLarge,
    TextTranslator,
    TranslationFailed,
    TranslatorSettings,
)
from text_adapter import checks, prompts, segments
from text_adapter.ollama import ChatReply, OllamaChatClient, native_host


# ── fakes ────────────────────────────────────────────────────────────────────
def batch_of(prompt):
    start = prompt.rfind("\n\n{")
    return json.loads(prompt[start + 2:]) if start != -1 else None


def single_of(prompt):
    return prompt.rsplit("\n\n", 1)[1]


class FakeClient:
    """Stands in for OllamaChatClient; ``answer(prompt)`` gives the reply text."""

    def __init__(self, answer=None, done_reason="stop"):
        self.prompts = []
        self.answer = answer or self.default
        self.done_reason = done_reason

    @staticmethod
    def default(prompt):
        b = batch_of(prompt)
        if b is not None:
            return json.dumps({k: f"UK<{v}>" for k, v in b.items()}, ensure_ascii=False)
        return f"UK<{single_of(prompt)}>"

    def chat(self, prompt, cancel, on_token=None):
        if cancel.is_set():
            raise Cancelled()
        self.prompts.append(prompt)
        out = self.answer(prompt)
        if isinstance(out, Exception):
            raise out
        if isinstance(out, ChatReply):
            return out
        if on_token:
            for i in range(0, len(out), 3):
                on_token(out[i:i + 3])
        return ChatReply(out, self.done_reason, 1, 1)

    def health(self):
        return {"ok": True}


def make(answer=None, **settings):
    client = FakeClient(answer)
    tr = TextTranslator(client, TranslatorSettings(**settings),
                        postprocess=lambda src, out, tgt: out)
    return tr, client


def run(tr, text, cancel=None):
    return list(tr.translate(text, "auto", "Ukrainian", cancel or threading.Event()))


def result(events):
    return [e for e in events if e.type == "result"][-1]


# ── segments ─────────────────────────────────────────────────────────────────
class SegmentTests(unittest.TestCase):
    def test_layout_round_trip_is_exact(self):
        text = "  Title\n\n\nPara one.\n\tcell A\t12.5\tTH-01\n  - item\n\n"
        items = segments.split(text)
        self.assertEqual(segments.join(items, {}), text)
        self.assertEqual([i.text for i in items if i.translate],
                         ["Title", "Para one.", "cell A", "- item"])

    def test_soft_wraps_are_joined_but_lists_and_sentences_are_not(self):
        text = "The reactor coolant\nsystem removes heat.\nNext sentence.\n- item\n- second"
        items = segments.split(text)
        self.assertEqual([i.text for i in items if i.translate],
                         ["The reactor coolant system removes heat.", "Next sentence.",
                          "- item", "- second"])
        self.assertEqual([i.text for i in segments.split(text, soft_wraps=False) if i.translate][:2],
                         ["The reactor coolant", "system removes heat."])

    def test_numbers_dates_and_lone_codes_are_not_sent(self):
        for s in ("12.5", "14.03.2025", "TH-01", "1RL21AA001", "—", "±0.5 %", "DN300"):
            self.assertFalse(segments.needs_translation(s), s)
        for s in ("Pump", "Насос", "TH-01 valve", "a"):
            self.assertTrue(segments.needs_translation(s), s)

    def test_long_segment_is_split_at_sentences_within_limit(self):
        sentence = "The containment withstands the design basis accident. "
        text = (sentence * 60).strip()
        items = segments.split(text, max_segment=400)
        self.assertEqual(segments.join(items, {}), text)
        self.assertTrue(all(len(i.text) <= 400 for i in items))
        self.assertGreater(sum(i.translate for i in items), 5)

    def test_very_long_word_run_without_sentences_is_split(self):
        text = " ".join(["word"] * 1000)
        items = segments.split(text, max_segment=300)
        self.assertEqual(segments.join(items, {}), text)
        self.assertTrue(all(len(i.text) <= 300 for i in items))

    def test_batches_respect_chars_and_items(self):
        items = [segments.Item("x" * 400, True), segments.Item("\n", False)] * 6
        self.assertEqual([len(b) for b in segments.batches(items, 1000)], [2, 2, 2])
        small = [segments.Item("a", True)] * 7
        self.assertEqual([len(b) for b in segments.batches(small, 1000, max_items=3)], [3, 3, 1])

    def test_crlf_is_handled_by_engine(self):
        tr, _ = make()
        out = result(run(tr, "One.\r\n\r\nTwo.")).text
        self.assertEqual(out, "UK<One.>\n\nUK<Two.>")


# ── checks ───────────────────────────────────────────────────────────────────
class CheckTests(unittest.TestCase):
    SRC = ("Pipe DN 300 and PN 16, bolt M20, tag 1RL21AA001 per IEC 61508 and "
           "ДБН В.2.6-98:2009; 100 % at 17.6 MPa, 1 250 m³")

    def test_detects_rewritten_codes_and_dropped_numbers(self):
        out = ("Труба діаметром 300 мм і тиском 16 бар, болт М20, 1RL21AA001 згідно "
               "IEC 61508 та DBN V.2.6-98:2009; при 17,6 МПа, 1250 м³")
        self.assertEqual(checks.missing_tokens(self.SRC, out), ["DN 300", "PN 16", "100"])

    def test_complete_translation_has_nothing_missing(self):
        out = ("Труба DN 300 і PN 16, болт M20, позиція 1RL21AA001 згідно з IEC 61508 і "
               "ДБН В.2.6-98:2009; 100 % при 17.6 МПа, 1 250 м³")
        self.assertEqual(checks.missing_tokens(self.SRC, out), [])

    def test_clean_reply_removes_chatter_seen_in_benchmark(self):
        self.assertEqual(checks.clean_reply(
            "Close the valve.",
            "Here's the translation, incorporating the provided terminology:\n\n**Закрийте арматуру.**"),
            "Закрийте арматуру.")
        self.assertEqual(checks.clean_reply("Pump.", "Ось переклад: Насос."), "Насос.")
        self.assertEqual(checks.clean_reply("**Bold** title", "**Жирний** заголовок"),
                         "**Жирний** заголовок")
        self.assertEqual(checks.clean_reply('"Quoted"', '"Цитата"'), '"Цитата"')

    def test_parse_json_reply_variants(self):
        self.assertEqual(checks.parse_json_reply('```json\n{"1": "a"}\n```'), {"1": "a"})
        self.assertEqual(checks.parse_json_reply('Sure: {"1": "a", "2": "b"}'), {"1": "a", "2": "b"})
        self.assertEqual(checks.parse_json_reply('[{"id": 1, "t": "a"}]'), {"1": "a"})
        self.assertIsNone(checks.parse_json_reply("not json"))

    def test_prompts_are_the_benchmarked_ones(self):
        self.assertEqual(prompts.single("Hi", "Ukrainian"), "Translate to Ukrainian:\n\nHi")
        p = prompts.batch({"1": "a"}, "Ukrainian", "HINT\n\n", "Be formal.")
        self.assertTrue(p.startswith("HINT\n\nBe formal.\nTranslate each JSON value into Ukrainian."))
        self.assertTrue(p.endswith('\n\n{"1": "a"}'))


# ── Ollama client ────────────────────────────────────────────────────────────
class FakeResp:
    def __init__(self, status=200, lines=(), raise_after=None):
        self.status_code = status
        self._lines = list(lines)
        self.closed = False
        self.raise_after = raise_after

    def iter_lines(self):
        for n, line in enumerate(self._lines):
            if self.raise_after is not None and n == self.raise_after:
                raise requests.exceptions.ReadTimeout()
            yield line

    def close(self):
        self.closed = True


def ndjson(*tokens, done_reason="stop"):
    lines = [json.dumps({"message": {"content": t}, "done": False}).encode() for t in tokens]
    lines.append(json.dumps({"done": True, "done_reason": done_reason,
                             "prompt_eval_count": 7, "eval_count": 3}).encode())
    return lines


class OllamaClientTests(unittest.TestCase):
    def client(self, resp=None, exc=None, **kw):
        http = Mock()
        if exc:
            http.post.side_effect = exc
        else:
            http.post.return_value = resp
        return OllamaChatClient("http://ollama:11434/v1", "translategemma:12b",
                                session=http, **kw), http

    def test_streams_and_collects(self):
        resp = FakeResp(lines=ndjson("При", "віт"))
        c, http = self.client(resp)
        tokens = []
        reply = c.chat("p", threading.Event(), on_token=tokens.append)
        self.assertEqual((reply.text, reply.prompt_tokens, reply.output_tokens), ("Привіт", 7, 3))
        self.assertEqual(tokens, ["При", "віт"])
        self.assertTrue(resp.closed)
        url = http.post.call_args.args[0]
        body = http.post.call_args.kwargs["json"]
        self.assertEqual(url, "http://ollama:11434/api/chat")
        self.assertTrue(body["stream"])
        self.assertEqual(body["options"], {"temperature": 0.1, "num_predict": 4096})

    def test_native_host(self):
        self.assertEqual(native_host("http://h:11434/v1/"), "http://h:11434")
        self.assertEqual(native_host("http://h:11434"), "http://h:11434")

    def test_cancel_mid_stream_closes_connection(self):
        cancel = threading.Event()
        resp = FakeResp(lines=ndjson("a", "b", "c"))
        c, _ = self.client(resp)
        with self.assertRaises(Cancelled):
            c.chat("p", cancel, on_token=lambda t: cancel.set())
        self.assertTrue(resp.closed)

    def test_errors_are_mapped_to_safe_errors(self):
        cases = [
            (dict(exc=requests.exceptions.ConnectionError("refused http://secret:1")), EngineUnavailable),
            (dict(exc=requests.exceptions.ConnectTimeout()), EngineUnavailable),
            (dict(exc=requests.exceptions.ReadTimeout()), EngineTimeout),
            (dict(resp=FakeResp(404)), EngineRejected),
            (dict(resp=FakeResp(500)), EngineUnavailable),
            (dict(resp=FakeResp(400)), EngineRejected),
            (dict(resp=FakeResp(lines=ndjson("a")[:-1])), TranslationFailed),
            (dict(resp=FakeResp(lines=ndjson("a", "b"), raise_after=1)), EngineTimeout),
            (dict(resp=FakeResp(lines=[b'{"error":"boom"}'])), EngineRejected),
        ]
        for kw, err in cases:
            c, _ = self.client(**kw)
            with self.assertRaises(err) as ctx:
                c.chat("p", threading.Event())
            self.assertNotIn("secret", ctx.exception.message)
            self.assertNotIn("ollama", ctx.exception.message.lower())

    def test_total_deadline(self):
        t = [0.0]

        def clock():
            t[0] += 100
            return t[0]

        c, _ = self.client(FakeResp(lines=ndjson("a", "b", "c")), read_timeout=60, clock=clock)
        with self.assertRaises(EngineTimeout):
            c.chat("p", threading.Event())

    def test_truncated_reply_is_flagged(self):
        c, _ = self.client(FakeResp(lines=ndjson("a", done_reason="length")))
        self.assertTrue(c.chat("p", threading.Event()).truncated)

    def test_health(self):
        http = Mock()
        http.get.return_value = Mock(status_code=200, json=lambda: {"models": [
            {"name": "translategemma:12b"}, {"name": "rinex20/translategemma3:12b"}]})
        for model, ok in (("translategemma:12b", True), ("rinex20/translategemma3:12b", True),
                          ("other:1b", False)):
            info = OllamaChatClient("http://h:11434", model, session=http).health()
            self.assertEqual(info["ok"], ok, model)
            self.assertNotIn("h:11434", json.dumps(info))
        http.get.side_effect = requests.exceptions.ConnectionError()
        self.assertEqual(OllamaChatClient("http://h", "m", session=http).health()["error"], "unreachable")


# ── engine ───────────────────────────────────────────────────────────────────
class EngineTests(unittest.TestCase):
    def test_multi_paragraph_text_is_one_json_batch_with_exact_layout(self):
        tr, client = make()
        text = "Title\n\nFirst para.\nSecond line.\n\n\n\tA\t12.5\tTH-01"
        out = result(run(tr, text)).text
        self.assertEqual(len(client.prompts), 1)
        self.assertEqual(out, "UK<Title>\n\nUK<First para.>\nUK<Second line.>\n\n\n\tUK<A>\t12.5\tTH-01")

    def test_model_that_merges_lines_cannot_break_layout(self):
        # rinex20 build stops at "\n\n"; translategemma merges lines. Each line
        # is its own JSON value, so a newline inside a value is all it can do.
        def answer(prompt):
            b = batch_of(prompt)
            return json.dumps({k: f"UK {v}\n\n" for k, v in b.items()}, ensure_ascii=False)

        tr, _ = make(answer)
        self.assertEqual(result(run(tr, "One.\n\nTwo.")).text, "UK One.\n\nUK Two.")

    def test_single_segment_streams_partials(self):
        tr, client = make(partial_interval=0)
        events = run(tr, "Close the valve slowly.")
        partials = [e.text for e in events if e.type == "partial"]
        self.assertGreater(len(partials), 2)
        self.assertEqual(result(events).text, "UK<Close the valve slowly.>")
        self.assertTrue(client.prompts[0].endswith("Translate to Ukrainian:\n\nClose the valve slowly."))

    def test_progress_counts_requests(self):
        tr, _ = make(batch_chars=20)
        events = run(tr, "Alpha beta gamma.\n\nDelta epsilon zeta.\n\nEta theta.")
        progress = [(e.done, e.total) for e in events if e.type == "progress"]
        self.assertEqual(progress, [(0, 3), (1, 3), (2, 3), (3, 3)])

    def test_invalid_json_splits_batch_down_to_single_segments(self):
        def answer(prompt):
            if batch_of(prompt) is not None:
                return "I cannot output JSON"
            return f"UK<{single_of(prompt)}>"

        tr, client = make(answer)
        out = result(run(tr, "A one.\nB two.\nC three.")).text
        self.assertEqual(out, "UK<A one.>\nUK<B two.>\nUK<C three.>")

    def test_missing_key_is_retried_then_split(self):
        def answer(prompt):
            b = batch_of(prompt)
            if b is not None:
                return json.dumps({k: f"UK<{v}>" for k, v in list(b.items())[:-1]})
            return f"UK<{single_of(prompt)}>"

        tr, client = make(answer, retries=2)
        self.assertEqual(result(run(tr, "A one.\nB two.")).text, "UK<A one.>\nUK<B two.>")
        self.assertEqual(len(client.prompts), 4)  # 2 batch attempts + 2 singles

    def test_truncated_batch_is_split_without_retry(self):
        def answer(prompt):
            b = batch_of(prompt)
            if b is not None and len(b) > 1:
                return ChatReply('{"1": "UK', "length")
            return FakeClient.default(prompt)

        tr, client = make(answer)
        self.assertEqual(result(run(tr, "A one.\nB two.")).text, 'UK<A one.>\nUK<B two.>')
        self.assertEqual(len(client.prompts), 3)

    def test_rewritten_identifier_is_repaired_with_keep_list(self):
        def answer(prompt):
            text = single_of(prompt)
            if prompt.startswith("Copy these codes"):
                return "Труба DN 300 на відмітці +12.500"
            return "Труба діаметром 300 мм на відмітці +12.500"

        tr, client = make(answer)
        events = run(tr, "Pipe DN 300 at elevation +12.500")
        self.assertEqual(result(events).text, "Труба DN 300 на відмітці +12.500")
        self.assertEqual(result(events).warnings, [])
        self.assertIn("DN 300", client.prompts[1].split("\n\n")[0])

    def test_unrepairable_identifier_gives_warning_and_keeps_translation(self):
        tr, client = make(lambda p: "Труба діаметром 300 мм")
        r = result(run(tr, "Pipe DN 300"))
        self.assertEqual(r.text, "Труба діаметром 300 мм")
        self.assertEqual(len(r.warnings), 1)
        self.assertIn("DN 300", r.warnings[0])

    def test_unicode_and_json_special_characters_round_trip(self):
        text = 'Quote " back\\slash {braces} <tag> & emoji 🔧\n\nСимволи: ±0,5 °C, µSv/h, №5, “лапки”'
        tr, _ = make()
        out = result(run(tr, text)).text
        self.assertEqual(out, 'UK<Quote " back\\slash {braces} <tag> & emoji 🔧>\n\n'
                              'UK<Символи: ±0,5 °C, µSv/h, №5, “лапки”>')

    def test_text_without_letters_makes_no_requests(self):
        tr, client = make()
        self.assertEqual(result(run(tr, "12.5\t14.03.2025\n\nTH-01")).text, "12.5\t14.03.2025\n\nTH-01")
        self.assertEqual(client.prompts, [])

    def test_too_long_input(self):
        tr, client = make(max_chars=10)
        with self.assertRaises(InputTooLarge):
            run(tr, "x" * 11)
        self.assertEqual(client.prompts, [])

    def test_engine_unavailable_is_retried_then_raised(self):
        tr, client = make(lambda p: EngineUnavailable(), retries=3)
        with self.assertRaises(EngineUnavailable):
            run(tr, "Hello.")
        self.assertEqual(len(client.prompts), 3)

    def test_rejected_model_is_not_retried(self):
        tr, client = make(lambda p: EngineRejected(), retries=3)
        with self.assertRaises(EngineRejected):
            run(tr, "Hello.\n\nWorld.")
        self.assertEqual(len(client.prompts), 1)

    def test_streamed_failure_is_not_retried_silently(self):
        calls = []

        def answer(prompt):
            calls.append(1)
            return EngineTimeout()

        class Streaming(FakeClient):
            def chat(self, prompt, cancel, on_token=None):
                self.prompts.append(prompt)
                on_token("часть")
                raise EngineTimeout()

        tr = TextTranslator(Streaming(), TranslatorSettings(retries=3),
                            postprocess=lambda s, o, t: o)
        with self.assertRaises(EngineTimeout):
            run(tr, "Hello.")
        self.assertEqual(len(tr.client.prompts), 1)

    def test_cancel_stops_before_next_request(self):
        cancel = threading.Event()

        def answer(prompt):
            cancel.set()
            return FakeClient.default(prompt)

        tr, client = make(answer, batch_chars=10)
        with self.assertRaises(Cancelled):
            run(tr, "Alpha beta.\n\nGamma delta.\n\nEpsilon.", cancel)
        self.assertEqual(len(client.prompts), 1)

    def test_closing_generator_stops_worker(self):
        started = threading.Event()
        seen_stop = threading.Event()

        class Slow(FakeClient):
            def chat(self, prompt, cancel, on_token=None):
                started.set()
                for _ in range(100):
                    if cancel.is_set():
                        seen_stop.set()
                        raise Cancelled()
                    time.sleep(0.02)
                return ChatReply("x", "stop")

        tr = TextTranslator(Slow(), postprocess=lambda s, o, t: o)
        gen = tr.translate("Hello.", "auto", "Ukrainian", threading.Event())
        next(gen)  # progress 0
        self.assertTrue(started.wait(2))
        gen.close()
        self.assertTrue(seen_stop.wait(2))

    def test_every_request_holds_a_scheduler_slot(self):
        held = []
        depth = [0]

        @contextmanager
        def slot():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

        def answer(prompt):
            held.append(depth[0])
            return FakeClient.default(prompt)

        client = FakeClient(answer)
        tr = TextTranslator(client, TranslatorSettings(batch_chars=10), slot=slot,
                            postprocess=lambda s, o, t: o)
        run(tr, "Alpha beta.\n\nGamma delta.")
        self.assertEqual(held, [1, 1])

    def test_slot_cancelled_while_waiting(self):
        @contextmanager
        def slot():
            raise Cancelled()
            yield  # pragma: no cover

        tr = TextTranslator(FakeClient(), slot=slot, postprocess=lambda s, o, t: o)
        with self.assertRaises(Cancelled):
            run(tr, "Hello.")

    def test_glossary_hint_and_postprocess_are_applied(self):
        calls = []

        def hint(text, src, tgt):
            calls.append((src, tgt))
            return "Use this terminology in the Ukrainian translation:\n- coolant = теплоносій\n\n"

        client = FakeClient(lambda p: "Теплоносій 17,6 МПа")
        tr = TextTranslator(client, glossary_hint=hint)  # real postprocess
        out = result(list(tr.translate("Coolant 17.6 MPa", "English", "Ukrainian"))).text
        self.assertEqual(out, "Теплоносій 17.6 МПа")  # number spelled as in source
        self.assertEqual(calls, [("English", "Ukrainian")])
        self.assertTrue(client.prompts[0].startswith("Use this terminology"))

    def test_chatty_model_output_is_cleaned(self):
        tr, _ = make(lambda p: "Here's the translation:\n\n**Закрийте арматуру.**")
        self.assertEqual(result(run(tr, "Close the valve.")).text, "Закрийте арматуру.")

    def test_no_text_in_logs(self):
        secret = "Confidential reactor text 4711"
        with self.assertLogs("translator.text_adapter", level=logging.INFO) as logs:
            logging.getLogger("translator.text_adapter").info("marker")
            tr, _ = make(lambda p: "not json" if batch_of(p) else EngineUnavailable(), retries=1)
            with self.assertRaises(EngineUnavailable):
                run(tr, secret + "\n\nSecond line")
        self.assertNotIn("Confidential", "\n".join(logs.output))
        self.assertNotIn("4711", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
