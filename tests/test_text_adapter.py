"""Unit tests of text_adapter (Issue #6).  Synthetic data, no network."""

import json
import logging
import os
import re
import socket
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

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
from tests.integration.fake_ollama import FakeOllama


# ── fakes ────────────────────────────────────────────────────────────────────
def batch_of(prompt):
    start = prompt.rfind("\n\n{")
    return json.loads(prompt[start + 2:]) if start != -1 else None


def single_of(prompt):
    """The segment of a plain prompt or of a second attempt (JSON)."""
    b = batch_of(prompt)
    return b["1"] if b else prompt.rsplit("\n\n", 1)[1]


def as_asked(prompt, text):
    """``text`` as JSON if the prompt asks for JSON."""
    return json.dumps({"1": text}, ensure_ascii=False) if batch_of(prompt) else text


KEEP = "The translation must contain these parts"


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

    def test_compare_counts_repeated_values(self):
        i = checks.compare("Valves 5 and 5 open, TH-01 and TH-01.", "Клапани 5 відкриті, TH-01.")
        self.assertEqual(i.missing, ["TH-01", "5"])
        self.assertEqual(i.extra, [])

    def test_compare_reports_added_numbers(self):
        # benchmark u05: "в приміщенні 2,3 мЗв/год" became "room 2" + "3"
        i = checks.compare("Dose 2,3 mSv/h in the room", "Доза 2,3 мЗв/год у приміщенні 2")
        self.assertEqual((i.missing, i.extra), ([], ["2"]))
        i = checks.compare("Dose 2,3 mSv/h", "Dose in room 2, 3 mSv/h")
        self.assertEqual((i.missing, sorted(i.extra)), (["2,3"], ["2", "3"]))

    def test_compare_flags_permuted_values(self):
        i = checks.compare("Set A to 5 and B to 10.", "Встановіть A на 10, а B на 5.")
        self.assertTrue(i.reordered)
        self.assertEqual(i.count, 0)
        self.assertFalse(checks.compare("Set A to 5 and B to 10.", "A на 5, B на 10.").reordered)

    def test_compare_equivalent_spellings_are_not_issues(self):
        for out in ("Тиск 17,6 МПа, 1250 м³, болт М20, DN300",
                    "Тиск 17.6 МПа, 1 250 м³, болт M20, DN 300"):
            self.assertFalse(checks.compare("Pressure 17.6 MPa, 1 250 m³, bolt M20, DN 300", out), out)

    def test_rewritten_identifier_is_reported_once(self):
        i = checks.compare("Pipe DN 300", "Труба діаметром 300 мм")
        self.assertEqual((i.missing, i.extra), (["DN 300"], []))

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


# ── Ollama client (real sockets on 127.0.0.1) ───────────────────────────────
class RawServer:
    """One-shot TCP server: ``handler(conn)`` answers each connection."""

    def __init__(self, handler):
        self.handler = handler
        self.hits = 0
        self.closed_by_client = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            read_request(conn)
            self.handler(conn, self)
        except OSError:
            pass
        finally:
            conn.close()

    def wait_client_close(self, conn, timeout=5.0):
        conn.settimeout(timeout)
        try:
            while conn.recv(1024):
                pass
            self.closed_by_client.set()
        except OSError:
            self.closed_by_client.set()

    def stop(self):
        self.sock.close()


def read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    m = re.search(rb"content-length:\s*(\d+)", head, re.I)
    need = int(m.group(1)) if m else 0
    while len(body) < need:
        body += conn.recv(4096)
    return head


def ndjson(*tokens, done_reason="stop"):
    lines = [json.dumps({"message": {"content": t}, "done": False}).encode() for t in tokens]
    lines.append(json.dumps({"done": True, "done_reason": done_reason,
                             "prompt_eval_count": 7, "eval_count": 3}).encode())
    return lines


def stream_head(conn, status="200 OK"):
    conn.sendall(f"HTTP/1.1 {status}\r\nContent-Type: application/x-ndjson\r\n"
                 "Transfer-Encoding: chunked\r\n\r\n".encode())


def send_chunk(conn, data: bytes):
    conn.sendall(f"{len(data):X}\r\n".encode() + data + b"\r\n")


def send_lines(lines, end=True):
    def handler(conn, srv):
        stream_head(conn)
        for line in lines:
            send_chunk(conn, line + b"\n")
        if end:
            conn.sendall(b"0\r\n\r\n")
    return handler


def status_only(status, headers=""):
    def handler(conn, srv):
        conn.sendall(f"HTTP/1.1 {status}\r\n{headers}Content-Length: 0\r\n\r\n".encode())
    return handler


class OllamaClientTests(unittest.TestCase):
    def serve(self, handler):
        srv = RawServer(handler)
        self.addCleanup(srv.stop)
        return srv

    def client(self, srv, **kw):
        return OllamaChatClient(srv.url + "/v1", "translategemma:12b", **kw)

    def test_streams_and_collects(self):
        seen = {}

        def handler(conn, srv):
            send_lines(ndjson("При", "віт"))(conn, srv)

        srv = self.serve(handler)
        tokens = []
        reply = self.client(srv).chat("p", threading.Event(), on_token=tokens.append)
        self.assertEqual((reply.text, reply.prompt_tokens, reply.output_tokens), ("Привіт", 7, 3))
        self.assertEqual(tokens, ["При", "віт"])

    def test_request_body(self):
        ollama = FakeOllama().start()
        self.addCleanup(ollama.stop)
        c = OllamaChatClient(ollama.url + "/v1", "rinex20/translategemma3:12b")
        reply = c.chat("Translate to Ukrainian:\n\nPump", threading.Event())
        self.assertEqual(reply.text, "UK<Pump>")
        self.assertEqual(ollama.prompts, ["Translate to Ukrainian:\n\nPump"])

    def test_native_host(self):
        self.assertEqual(native_host("http://h:11434/v1/"), "http://h:11434")
        self.assertEqual(native_host("http://h:11434"), "http://h:11434")
        with self.assertRaises(ValueError):
            OllamaChatClient("file:///etc/passwd", "m")

    def test_proxy_environment_is_ignored(self):
        proxy = self.serve(status_only("502 Bad Gateway"))
        ollama = FakeOllama().start()
        self.addCleanup(ollama.stop)
        env = {k: proxy.url for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY",
                                       "https_proxy", "ALL_PROXY", "all_proxy")}
        env.update({"NO_PROXY": "", "no_proxy": ""})
        with patch.dict(os.environ, env):
            c = OllamaChatClient(ollama.url, "translategemma:12b")
            self.assertEqual(c.chat("Translate to X:\n\nA", threading.Event()).text, "UK<A>")
            self.assertTrue(c.health()["ok"])
        self.assertEqual(proxy.hits, 0)

    def test_redirects_are_not_followed(self):
        target = self.serve(send_lines(ndjson("leak")))
        for status in ("301 Moved Permanently", "302 Found", "307 Temporary Redirect",
                       "308 Permanent Redirect"):
            srv = self.serve(status_only(status, f"Location: {target.url}/api/chat\r\n"))
            with self.assertRaises(EngineRejected):
                self.client(srv).chat("secret", threading.Event())
            self.assertEqual(self.client(srv).health()["ok"], False)
        self.assertEqual(target.hits, 0)

    def test_errors_are_mapped_to_safe_errors(self):
        cases = [
            (status_only("404 Not Found"), EngineRejected),
            (status_only("500 Internal Server Error"), EngineUnavailable),
            (status_only("400 Bad Request"), EngineRejected),
            (send_lines(ndjson("a")[:-1]), TranslationFailed),          # no "done"
            (send_lines([b'{"error":"boom"}']), EngineRejected),
            (lambda conn, srv: conn.sendall(b"garbage\r\n\r\n"), EngineUnavailable),
        ]
        for handler, err in cases:
            srv = self.serve(handler)
            with self.assertRaises(err) as ctx:
                self.client(srv).chat("p", threading.Event())
            self.assertNotIn("127.0.0.1", ctx.exception.message)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with self.assertRaises(EngineUnavailable) as ctx:
            OllamaChatClient(f"http://127.0.0.1:{port}", "m").chat("p", threading.Event())
        self.assertNotIn(str(port), ctx.exception.message)

    def _stalled(self, before_stall):
        """A server that sends ``before_stall`` and then nothing; records when
        the client closes the connection."""
        def handler(conn, srv):
            before_stall(conn)
            srv.wait_client_close(conn, timeout=10)
        return self.serve(handler)

    def _cancel_after(self, srv, delay=0.3):
        cancel = threading.Event()
        threading.Timer(delay, cancel.set).start()
        t0 = time.monotonic()
        with self.assertRaises(Cancelled):
            self.client(srv, read_timeout=60).chat("p", cancel)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2, "cancel waited for the read timeout")
        self.assertTrue(srv.closed_by_client.wait(2), "connection left open")

    def test_cancel_while_waiting_for_headers(self):
        self._cancel_after(self._stalled(lambda conn: None))

    def test_cancel_before_first_token(self):
        self._cancel_after(self._stalled(stream_head))

    def test_cancel_inside_unfinished_line(self):
        def partial(conn):
            stream_head(conn)
            send_chunk(conn, b'{"message": {"content": "ha')   # no newline, then silence
        self._cancel_after(self._stalled(partial))

    def test_cancel_after_headers_when_response_closes_connection(self):
        # HTTP/1.0 and "Connection: close": http.client detaches conn.sock and
        # the response reads from the socket alone; cancel must still work.
        for head in (b"HTTP/1.0 200 OK\r\nContent-Type: application/x-ndjson\r\n\r\n",
                     b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                     b"Content-Type: application/x-ndjson\r\n\r\n"):
            with self.subTest(head=head[:20]):
                def stalled(conn, head=head):
                    conn.sendall(head + b'{"message": {"content": "a"}}\n')
                self._cancel_after(self._stalled(stalled))

    def test_deadline_after_headers_when_response_closes_connection(self):
        def stalled(conn):
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
        srv = self._stalled(stalled)
        t0 = time.monotonic()
        with self.assertRaises(EngineTimeout):
            self.client(srv, read_timeout=60, total_timeout=0.5).chat("p", threading.Event())
        self.assertLess(time.monotonic() - t0, 2)
        self.assertTrue(srv.closed_by_client.wait(2))

    def _hanging_connect(self):
        """A listener whose backlog is full: new connects hang in SYN_SENT."""
        lst = socket.socket()
        lst.bind(("127.0.0.1", 0))
        lst.listen(0)
        port = lst.getsockname()[1]
        fill = []
        for _ in range(6):
            c = socket.socket()
            c.setblocking(False)
            c.connect_ex(("127.0.0.1", port))
            fill.append(c)
        time.sleep(0.2)
        self.addCleanup(lambda: [x.close() for x in fill + [lst]])
        return f"http://127.0.0.1:{port}"

    def test_cancel_during_connect(self):
        url = self._hanging_connect()
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        t0 = time.monotonic()
        with self.assertRaises(Cancelled):
            OllamaChatClient(url, "m", connect_timeout=30).chat("p", cancel)
        self.assertLess(time.monotonic() - t0, 2)

    def test_deadline_and_connect_timeout_during_connect(self):
        url = self._hanging_connect()
        t0 = time.monotonic()
        with self.assertRaises(EngineTimeout):
            OllamaChatClient(url, "m", connect_timeout=30, read_timeout=60,
                             total_timeout=0.5).chat("p", threading.Event())
        self.assertLess(time.monotonic() - t0, 2)
        t0 = time.monotonic()
        with self.assertRaises((EngineTimeout, EngineUnavailable)):
            OllamaChatClient(url, "m", connect_timeout=0.4).chat("p", threading.Event())
        self.assertLess(time.monotonic() - t0, 2)

    def test_no_worker_threads_left(self):
        before = {t for t in threading.enumerate() if t.name == "ollama-watch"}
        self.test_cancel_after_headers_when_response_closes_connection()
        self.test_cancel_during_connect()
        self.test_streams_and_collects()
        time.sleep(0.2)
        left = {t for t in threading.enumerate() if t.name == "ollama-watch"} - before
        self.assertEqual(left, set())

    def test_cancel_mid_stream_from_token_callback(self):
        cancel = threading.Event()
        srv = self.serve(send_lines(ndjson("a", "b", "c")))
        with self.assertRaises(Cancelled):
            self.client(srv).chat("p", cancel, on_token=lambda t: cancel.set())

    def test_absolute_deadline_on_trickle(self):
        def trickle(conn, srv):
            stream_head(conn)
            try:
                for _ in range(200):          # one token every 0.05 s, forever
                    send_chunk(conn, json.dumps({"message": {"content": "x"}}).encode() + b"\n")
                    time.sleep(0.05)
            except OSError:
                srv.closed_by_client.set()

        srv = self.serve(trickle)
        t0 = time.monotonic()
        with self.assertRaises(EngineTimeout):
            self.client(srv, read_timeout=5, total_timeout=0.6).chat("p", threading.Event())
        self.assertLess(time.monotonic() - t0, 2)
        self.assertTrue(srv.closed_by_client.wait(3))

    def test_read_timeout_when_peer_stalls(self):
        srv = self._stalled(stream_head)
        t0 = time.monotonic()
        with self.assertRaises(EngineTimeout):
            self.client(srv, read_timeout=0.3, total_timeout=30).chat("p", threading.Event())
        self.assertLess(time.monotonic() - t0, 2)

    def test_truncated_reply_is_flagged(self):
        srv = self.serve(send_lines(ndjson("a", done_reason="length")))
        self.assertTrue(self.client(srv).chat("p", threading.Event()).truncated)

    def test_health(self):
        ollama = FakeOllama().start()
        self.addCleanup(ollama.stop)
        for model, ok in (("translategemma:12b", True), ("rinex20/translategemma3:12b", True),
                          ("other:1b", False)):
            info = OllamaChatClient(ollama.url, model).health()
            self.assertEqual(info["ok"], ok, model)
            self.assertNotIn("127.0.0.1", json.dumps(info))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertEqual(OllamaChatClient(f"http://127.0.0.1:{port}", "m").health()["error"],
                         "unreachable")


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

    def test_explicit_source_language_is_in_prompts(self):
        hints = []

        def hint(text, src, tgt):
            hints.append(src)
            return ""

        client = FakeClient()
        tr = TextTranslator(client, glossary_hint=hint, postprocess=lambda s, o, t: o)
        list(tr.translate("One.\n\nTwo.", "English", "Ukrainian"))
        list(tr.translate("Three.", "English", "Ukrainian"))
        self.assertIn("Translate each JSON value from English into Ukrainian.", client.prompts[0])
        self.assertTrue(client.prompts[1].endswith("Translate from English to Ukrainian:\n\nThree."))
        self.assertEqual(hints, ["English", "English"])

    def test_auto_keeps_benchmarked_prompts(self):
        tr, client = make()
        run(tr, "One.\n\nTwo.")
        run(tr, "Three.")
        self.assertIn("Translate each JSON value into Ukrainian.", client.prompts[0])
        self.assertTrue(client.prompts[1].endswith("Translate to Ukrainian:\n\nThree."))

    def test_added_and_reordered_numbers_give_warnings(self):
        def answer(prompt):
            text = single_of(prompt)
            return as_asked(prompt, {"Set A to 5 and B to 10.": "A на 10, B на 5.",
                                     "Dose 2,3 in room": "Доза 2,3 у приміщенні 2"}[text])

        tr, client = make(answer)
        w = result(run(tr, "Set A to 5 and B to 10.")).warnings
        self.assertEqual(w, ["Перевірте порядок чисел (фрагментів: 1)."])
        w = result(run(tr, "Dose 2,3 in room")).warnings
        self.assertEqual(w, ["Перевірте: у перекладі є числа, яких немає в оригіналі: 2."])
        self.assertTrue(any(p.startswith(KEEP) for p in client.prompts))

    def test_lost_repeated_number_is_repaired_or_warned(self):
        tr, _ = make(lambda p: "Клапани 5 відкриті.")
        w = result(run(tr, "Valves 5 and 5 open.")).warnings
        self.assertEqual(w, ["Перевірте: у перекладі бракує позначень або чисел оригіналу: 5."])

    def test_rewritten_identifier_is_repaired_with_keep_list(self):
        def answer(prompt):
            if prompt.startswith(KEEP):
                return as_asked(prompt, "Труба DN 300 на відмітці +12.500")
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
