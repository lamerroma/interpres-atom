"""Unit tests for the DocuTranslate adapter against a mock /service API.

The fake mirrors DocuTranslate 1.7.11 behaviour (docutranslate/app.py and
server/core.py): 8-char task ids, JSON/Base64 upload, status with
``status``/``progress_percent``/``download_ready``/``downloads``, Base64
content, cancel -> 400 when not running, release -> 404 when unknown.
"""

import base64
import io
import json
import unittest
import uuid
import zipfile

import requests
from lxml import etree
from urllib3.exceptions import NewConnectionError, ProtocolError

from adapters import (
    EngineNotConfigured,
    EngineRejected,
    EngineTimeout,
    EngineUnavailable,
    InputTooLarge,
    JobNotFound,
    JobState,
    ResultNotReady,
    TooManyJobs,
    UnsupportedInput,
)
from adapters.docutranslate import (
    DocuTranslateAdapter,
    DocuTranslateConfig,
    MSG_RESULT_TOO_LARGE,
    safe_output_name,
)

MAIN = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml",
        "pptx": "ppt/presentation.xml"}


WORD = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:body></w:document>")


def ooxml(fmt="docx", text="synthetic", parts=None):
    """Minimal OOXML-shaped ZIP (structure only, enough for the adapter)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in parts if parts is not None else ["[Content_Types].xml", MAIN[fmt]]:
            zf.writestr(name, WORD.format(text) if name == MAIN["docx"] else f"<x>{text}</x>")
    return buf.getvalue()


def translated(data):
    """What the engine makes of an uploaded copy."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item).replace(b"source", b"translated"))
    return buf.getvalue()


def text_of(data):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return "".join(etree.fromstring(zf.read(MAIN["docx"])).itertext())


DOCX = ooxml("docx", "source")
BASE = "http://dt.test:8010"



GOOD_STATS = {
    "glossary": None,
    "translation": {"input_tokens": 10, "output_tokens": 10, "request_count": 1,
                    "unresolved_errors": 0, "unresolved_error_rate": 0.0},
    "total": {"input_tokens": 10, "output_tokens": 10, "request_count": 1,
              "unresolved_errors": 0, "unresolved_error_rate": 0.0},
}

class FakeResponse:
    """Streamed response: ``payload`` is JSON-encoded unless it is bytes."""

    def __init__(self, status_code=200, payload=None, headers=None, chunked=False):
        self.status_code = status_code
        if isinstance(payload, Exception):
            self._body = b"<html>not json</html>"
        elif isinstance(payload, (bytes, bytearray)):
            self._body = bytes(payload)
        else:
            self._body = json.dumps(payload).encode()
        self.headers = dict(headers or {})
        if not chunked and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(self._body))
        self.closed = False
        self.bytes_read = 0

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            self.bytes_read += min(chunk_size, len(self._body) - i)
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


def connect_refused():
    return requests.exceptions.ConnectionError(
        NewConnectionError(None, "Failed to establish a new connection"))


def connection_reset():
    return requests.exceptions.ConnectionError(
        ProtocolError("Connection aborted.", ConnectionResetError()))


class FakeDocuTranslate:
    """In-memory stand-in for requests.Session talking to DocuTranslate."""

    def __init__(self):
        self.tasks = {}
        self.calls = []
        self.uploads = []
        # endpoint name -> list of exceptions or FakeResponse to emit first
        self.faults = {}
        self.result_bytes = None         # None: the uploaded copy, translated
        self.responses = []
        self.slow_cancel = False

    def fail(self, endpoint, *items):
        self.faults.setdefault(endpoint, []).extend(items)

    def request(self, method, url, timeout=None, allow_redirects=True,
                stream=False, **kwargs):
        assert url.startswith(BASE + "/service/"), url
        assert isinstance(timeout, tuple) and len(timeout) == 2
        assert allow_redirects is False, "redirects must never be followed"
        assert stream is True, "bodies must be read as a capped stream"
        parts = url[len(BASE) + len("/service/"):].split("/")
        endpoint = parts[0]
        self.calls.append((method, endpoint))
        queue = self.faults.get(endpoint)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            self.responses.append(item)
            return item
        handler = getattr(self, f"_{method.lower()}_{endpoint}")
        resp = handler(parts[1:], **kwargs)
        self.responses.append(resp)
        return resp

    # --- endpoints -------------------------------------------------------
    def _post_translate(self, rest, json=None):
        assert rest == [], "adapter must use the JSON endpoint"
        assert set(json) == {"file_name", "file_content", "payload"}
        content = base64.b64decode(json["file_content"], validate=True)
        payload = json["payload"]
        self.uploads.append({"name": json["file_name"], "payload": payload,
                             "size": len(content)})
        task_id = uuid.uuid4().hex[:8]
        self.tasks[task_id] = {
            "is_processing": True, "cancelled": False, "error_flag": False,
            "download_ready": False, "progress_percent": 0,
            "fmt": payload["workflow_type"], "content": content,
        }
        return FakeResponse(200, {"task_started": True, "task_id": task_id,
                                  "message": "started"})

    def _status_of(self, t):
        if t["is_processing"]:
            return "running"
        if t["cancelled"]:
            return "cancelled"
        if t["error_flag"]:
            return "error"
        return "completed" if t["download_ready"] else "idle"

    def _get_status(self, rest):
        t = self.tasks.get(rest[0])
        if t is None:
            return FakeResponse(404, {"detail": "not found"})
        downloads = ({t["fmt"]: f"/service/download/{rest[0]}/{t['fmt']}",
                      "html": "x"} if t["download_ready"] else {})
        body = {
            "task_id": rest[0], "is_processing": t["is_processing"],
            "status": self._status_of(t),
            "status_message": "正在处理 'secret-name.docx'...",
            "error_flag": t["error_flag"], "cancelled": t["cancelled"],
            "download_ready": t["download_ready"],
            "progress_percent": t["progress_percent"],
            "original_filename": "document.docx", "downloads": downloads,
            # same shape as DocuTranslate 1.7.6 / 1.7.11 (set with download_ready)
            "statistics": t.get("statistics", GOOD_STATS) if t["download_ready"] else None,
        }
        if getattr(self, "v176", False):
            body.pop("status")          # DocuTranslate 1.7.6 has no "status" field
        return FakeResponse(200, body)

    def _get_content(self, rest):
        t = self.tasks.get(rest[0])
        if t is None or not t["download_ready"] or rest[1] != t["fmt"]:
            return FakeResponse(404, {"detail": "missing"})
        return FakeResponse(200, {
            "file_type": rest[1], "filename": "document.docx",
            "content": base64.b64encode(
                self.result_bytes or translated(t["content"])).decode(),
        })

    def _post_cancel(self, rest):
        t = self.tasks.get(rest[0])
        if t is None:
            return FakeResponse(404, {"detail": "not found"})
        if not t["is_processing"]:
            return FakeResponse(400, {"detail": "not running"})
        if self.slow_cancel:  # asyncio task.cancel() sent, worker still busy
            t["cancel_requested"] = True
            return FakeResponse(200, {"cancelled": True})
        t.update(is_processing=False, cancelled=True)
        return FakeResponse(200, {"cancelled": True})

    def _post_release(self, rest):
        if self.tasks.pop(rest[0], None) is None:
            return FakeResponse(404, {"released": False})
        return FakeResponse(200, {"released": True})

    def _get_meta(self, rest):
        return FakeResponse(200, {"version": "1.7.11"})

    # --- test helpers ----------------------------------------------------
    def only_task(self):
        assert len(self.tasks) == 1
        return next(iter(self.tasks.values()))

    def progress(self, pct):
        self.only_task()["progress_percent"] = pct

    def finish(self, ok=True):
        t = self.only_task()
        t["is_processing"] = False
        if ok:
            t.update(download_ready=True, progress_percent=100)
        else:
            t["error_flag"] = True


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class AdapterTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = FakeDocuTranslate()
        self.clock = Clock()
        self.sleeps = []
        self.cfg = DocuTranslateConfig(
            base_url=BASE, llm_base_url="http://llm.test/v1", model="test-model",
            retries=2, retry_backoff=0.1, max_active_jobs=2, job_timeout=600,
            result_ttl=900, max_upload_bytes=10_000,
        )
        self.adapter = DocuTranslateAdapter(
            self.cfg, session=self.engine, clock=self.clock,
            sleep=self.sleeps.append)


class LifecycleTests(AdapterTestCase):
    def test_full_cycle_start_status_result_release(self):
        job = self.adapter.start(DOCX, "Звіт реактора.docx")
        self.assertNotIn(job, self.engine.tasks, "engine id must not leak")
        self.assertGreaterEqual(len(job), 20)

        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.RUNNING)
        self.assertEqual(st.progress, 0)
        self.assertFalse(st.result_ready)

        self.engine.progress(45)
        self.assertEqual(self.adapter.status(job).progress, 45)

        self.engine.finish()
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.SUCCEEDED)
        self.assertEqual(st.progress, 100)
        self.assertTrue(st.result_ready)

        res = self.adapter.result(job)
        self.assertEqual(text_of(res.data), "translated")
        self.assertEqual(res.filename, "Звіт реактора_uk.docx")
        self.assertTrue(res.mime.endswith("wordprocessingml.document"))

        self.adapter.release(job)
        self.assertEqual(self.engine.tasks, {})
        with self.assertRaises(JobNotFound):
            self.adapter.status(job)
        self.adapter.release(job)  # idempotent

    def test_payload_uses_server_config_only(self):
        self.adapter.start(DOCX, "a.docx", {"to_lang": "Ukrainian",
                                             "glossary": {"reactor": "реактор"}})
        up = self.engine.uploads[0]
        self.assertEqual(up["name"], "document.docx", "original name not sent")
        p = up["payload"]
        self.assertEqual(p["workflow_type"], "docx")
        self.assertEqual(p["base_url"], "http://llm.test/v1")
        self.assertEqual(p["model_id"], "test-model")
        self.assertEqual(p["concurrent"], 1)
        self.assertEqual(p["insert_mode"], "replace")
        self.assertFalse(p["system_proxy_enable"])
        self.assertFalse(p["glossary_generate_enable"])
        self.assertEqual(p["glossary_dict"], {"reactor": "реактор"})

    def test_caller_cannot_override_engine_settings(self):
        for key in ("base_url", "model", "model_id", "concurrent", "api_key"):
            with self.assertRaises(ValueError):
                self.adapter.start(DOCX, "a.docx", {key: "x"})
        self.assertEqual(self.engine.uploads, [])

    def test_progress_never_100_before_result_ready(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.progress(100)  # still processing
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.RUNNING)
        self.assertEqual(st.progress, 99)
        with self.assertRaises(ResultNotReady):
            self.adapter.result(job)

    def test_status_does_not_leak_engine_messages(self):
        job = self.adapter.start(DOCX, "secret-name.docx")
        self.engine.finish(ok=False)
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)
        blob = json.dumps(st.to_dict(), ensure_ascii=False)
        self.assertNotIn("secret-name", blob)
        self.assertNotIn("正在", blob)
        self.assertIsNone(st.stage)

    def test_engine_error_then_release(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish(ok=False)
        self.assertEqual(self.adapter.status(job).state, JobState.FAILED)
        with self.assertRaises(ResultNotReady):
            self.adapter.result(job)
        self.adapter.release(job)
        self.assertEqual(self.engine.tasks, {})

    def test_completed_without_requested_format_fails(self):
        job = self.adapter.start(DOCX, "a.docx")
        t = self.engine.only_task()
        t.update(is_processing=False, download_ready=True, fmt="html")
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)

    def test_legacy_status_without_status_field(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        orig = self.engine._get_status

        def legacy(rest):
            body = json.loads(orig(rest)._body)
            body.pop("status")
            return FakeResponse(200, body)
        self.engine._get_status = legacy
        self.assertEqual(self.adapter.status(job).state, JobState.SUCCEEDED)

    def test_engine_lost_task(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.tasks.clear()  # engine restarted
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertIn("втрачено", st.error)
        self.adapter.release(job)  # 404 from engine is fine
        with self.assertRaises(JobNotFound):
            self.adapter.status(job)


class CancelTests(AdapterTestCase):
    def test_cancel_running_job(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.adapter.cancel(job)
        self.assertTrue(self.engine.only_task()["cancelled"])
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.CANCELLED)
        self.adapter.cancel(job)  # idempotent
        self.assertEqual(self.engine.calls.count(("POST", "cancel")), 1)
        with self.assertRaises(ResultNotReady):
            self.adapter.result(job)
        self.adapter.release(job)
        self.assertEqual(self.engine.tasks, {})

    def test_cancel_unknown_job_is_noop(self):
        self.adapter.cancel("nope")
        self.adapter.release("nope")
        self.assertEqual(self.engine.calls, [])

    def test_cancel_when_engine_already_finished(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()  # finished but adapter has not polled yet
        self.adapter.cancel(job)  # engine answers 400
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)

    def test_cancel_not_confirmed_stays_pending_until_engine_answers(self):
        """Review P1-1: no CANCELLED before the engine confirmed it."""
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.progress(40)
        self.adapter.status(job)
        # Engine unreachable (3 attempts) during cancel() ...
        self.engine.fail("cancel", *[connect_refused()] * 3)
        self.adapter.cancel(job)
        st = self.adapter.status.__self__._jobs[job].snapshot()
        self.assertEqual(st.state, JobState.RUNNING)
        self.assertEqual(st.stage, "cancelling")
        self.assertFalse(st.result_ready)
        self.assertEqual(self.adapter.active_jobs(), 1, "slot stays busy")
        self.assertTrue(self.engine.only_task()["is_processing"])
        # ... and answering 503 on the next poll: still pending.
        self.engine.fail("cancel", *[FakeResponse(503, {})] * 3)
        st = self.adapter.status(job)
        self.assertEqual((st.state, st.stage), (JobState.RUNNING, "cancelling"))
        # Engine finished meanwhile: result must not be served after cancel.
        self.engine.finish()
        with self.assertRaises(ResultNotReady):
            self.adapter.result(job)
        # Engine back: next status confirms the cancel.
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.CANCELLED)
        self.assertIsNone(st.stage)
        self.assertEqual(self.adapter.active_jobs(), 0)

    def test_cancel_accepted_but_worker_still_running(self):
        """HTTP 200 on cancel is not enough: wait until the engine stops."""
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.slow_cancel = True
        self.adapter.cancel(job)
        st = self.adapter.status(job)
        self.assertEqual((st.state, st.stage), (JobState.RUNNING, "cancelling"))
        self.assertEqual(self.adapter.active_jobs(), 1)
        self.engine.only_task().update(is_processing=False, cancelled=True)
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)

    def test_pending_cancel_retried_by_sweep(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("cancel", *[requests.exceptions.ReadTimeout()] * 3)
        self.adapter.cancel(job)
        self.assertTrue(self.engine.only_task()["is_processing"])
        self.adapter.sweep()
        self.assertTrue(self.engine.only_task()["cancelled"])
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)

    def test_cancel_500_is_not_confirmation(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("cancel", FakeResponse(500, {}))
        self.adapter.cancel(job)
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)
        self.assertEqual(self.engine.calls.count(("POST", "cancel")), 2)

    def test_timeout_cancel_not_confirmed_stays_pending(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.clock.t += 601
        self.engine.fail("cancel", *[connect_refused()] * 3)
        st = self.adapter.status(job)
        self.assertEqual((st.state, st.stage), (JobState.RUNNING, "cancelling"))
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertIn("час", st.error)
        self.assertTrue(self.engine.only_task()["cancelled"])

    def test_job_timeout_cancels_engine_task(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.clock.t += 601
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertIn("час", st.error)
        self.assertTrue(self.engine.only_task()["cancelled"])


class ValidationTests(AdapterTestCase):
    def test_rejects_unsupported_extension(self):
        for name in ("a.pdf", "a.xlsx", "a", "a.docx.exe"):
            with self.assertRaises(UnsupportedInput):
                self.adapter.start(DOCX, name)
        self.assertEqual(self.engine.uploads, [])

    def test_xlsx_allowed_when_configured(self):
        self.cfg.formats = ("docx", "xlsx")
        with self.assertRaises(UnsupportedInput):  # docx package named .xlsx
            self.adapter.start(DOCX, "a.xlsx")
        self.adapter.start(ooxml("xlsx"), "a.XLSX")
        self.assertEqual(self.engine.uploads[0]["payload"]["workflow_type"], "xlsx")

    def test_rejects_non_zip_content(self):
        with self.assertRaises(UnsupportedInput):
            self.adapter.start(b"%PDF-1.7 not a docx", "a.docx")
        with self.assertRaises(UnsupportedInput):
            self.adapter.start(b"", "a.docx")

    def test_rejects_too_large(self):
        with self.assertRaises(InputTooLarge):
            self.adapter.start(DOCX + b"x" * 10_000, "a.docx")

    def test_max_active_jobs(self):
        a = self.adapter.start(DOCX, "a.docx")
        self.adapter.start(DOCX, "b.docx")
        with self.assertRaises(TooManyJobs):
            self.adapter.start(DOCX, "c.docx")
        self.adapter.cancel(a)
        self.adapter.start(DOCX, "c.docx")

    def test_engine_429_maps_to_too_many_jobs(self):
        self.engine.fail("translate", FakeResponse(429, {"task_started": False}))
        with self.assertRaises(TooManyJobs):
            self.adapter.start(DOCX, "a.docx")
        self.assertEqual(self.adapter.active_jobs(), 0, "slot must be freed")

    def test_engine_422_and_bad_body(self):
        self.engine.fail("translate", FakeResponse(422, {"detail": "bad"}))
        with self.assertRaises(EngineRejected):
            self.adapter.start(DOCX, "a.docx")
        self.engine.fail("translate", FakeResponse(200, ValueError("not json")))
        with self.assertRaises(EngineRejected):
            self.adapter.start(DOCX, "a.docx")
        self.engine.fail("translate", FakeResponse(200, {"task_started": False}))
        with self.assertRaises(EngineRejected):
            self.adapter.start(DOCX, "a.docx")
        self.assertEqual(self.adapter.active_jobs(), 0)

    def test_corrupt_result_rejected(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.engine.fail("content", FakeResponse(200, {"content": "!!!notb64"}))
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)
        self.engine.result_bytes = b"<html>not a docx</html>"
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)

    def test_config_validation(self):
        gw = {"llm_base_url": "http://gw.test/v1"}
        for bad in ({"base_url": "ftp://x"}, {"formats": ["pdf"]}, {"unknown_key": 1}):
            with self.assertRaises(ValueError):
                DocuTranslateConfig.from_mapping({**gw, **bad})
        cfg = DocuTranslateConfig.from_mapping({**gw, "formats": [".DOCX"], "concurrent": 2})
        self.assertEqual(cfg.formats, ("docx",))
        self.assertNotIn("llm_api_key='", repr(DocuTranslateConfig(llm_api_key="s3cret")))

    def test_llm_address_has_no_default(self):
        """A default (Ollama on localhost) would be a way around the gateway."""
        with self.assertRaises(ValueError):
            DocuTranslateConfig.from_mapping({"base_url": BASE})

    def test_nothing_is_sent_if_the_llm_address_is_not_approved(self):
        answers = [False, True]
        adapter = DocuTranslateAdapter(self.cfg, session=self.engine,
                                       llm_check=lambda: answers.pop(0))
        with self.assertRaises(EngineNotConfigured):
            adapter.start(DOCX, "a.docx")
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(adapter.active_jobs(), 0)
        adapter.start(DOCX, "a.docx")                 # asked again for every job
        self.assertEqual(answers, [])


class RetryTests(AdapterTestCase):
    def test_start_retries_only_when_connection_not_established(self):
        self.engine.fail("translate", connect_refused())
        job = self.adapter.start(DOCX, "a.docx")
        self.assertEqual(len(self.engine.uploads), 1)
        self.assertEqual(self.adapter.status(job).state, JobState.RUNNING)
        self.assertEqual(self.sleeps, [0.1])

    def test_start_not_retried_after_request_was_sent(self):
        self.engine.fail("translate", connection_reset())
        with self.assertRaises(EngineUnavailable):
            self.adapter.start(DOCX, "a.docx")
        self.engine.fail("translate", requests.exceptions.ReadTimeout())
        with self.assertRaises(EngineTimeout):
            self.adapter.start(DOCX, "a.docx")
        self.assertEqual(self.engine.calls.count(("POST", "translate")), 2)
        self.assertEqual(self.adapter.active_jobs(), 0)

    def test_start_gives_up_after_retries(self):
        self.engine.fail("translate", *[connect_refused()] * 3)
        with self.assertRaises(EngineUnavailable):
            self.adapter.start(DOCX, "a.docx")
        self.assertEqual(self.engine.calls.count(("POST", "translate")), 3)
        self.assertEqual(self.sleeps, [0.1, 0.2])

    def test_status_retries_transient_errors(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("status", connection_reset(), FakeResponse(503, None))
        self.assertEqual(self.adapter.status(job).state, JobState.RUNNING)
        self.assertEqual(self.engine.calls.count(("GET", "status")), 3)

    def test_status_engine_down_raises_safe_error(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("status", *[requests.exceptions.ReadTimeout()] * 3)
        with self.assertRaises(EngineTimeout) as cm:
            self.adapter.status(job)
        self.assertNotIn("dt.test", cm.exception.message)
        # job is still tracked and recovers on next poll
        self.assertEqual(self.adapter.status(job).state, JobState.RUNNING)

    def test_release_failure_retried_by_sweep(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.assertTrue(self.adapter.status(job).result_ready)
        self.engine.fail("release", *[connect_refused()] * 3)
        self.adapter.release(job)
        self.assertEqual(len(self.engine.tasks), 1)
        st = self.adapter.status(job)
        self.assertEqual(st.stage, "releasing")
        self.assertFalse(st.result_ready)
        with self.assertRaises(JobNotFound):
            self.adapter.result(job)
        self.engine.fail("release", FakeResponse(500, {}))
        self.assertEqual(self.adapter.sweep(), 0, "500 is not a confirmed release")
        self.assertEqual(self.adapter.sweep(), 1)
        self.assertEqual(self.engine.tasks, {})
        with self.assertRaises(JobNotFound):
            self.adapter.status(job)

    def test_release_of_running_job_with_engine_down_keeps_slot(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("release", *[connect_refused()] * 3)
        self.adapter.release(job)
        self.assertEqual(self.adapter.active_jobs(), 1)
        self.assertTrue(self.engine.only_task()["is_processing"])
        self.adapter.sweep()
        self.assertEqual(self.engine.tasks, {})
        self.assertEqual(self.adapter.active_jobs(), 0)

    def test_ttl_never_releases_active_job(self):
        """Review P2-4: TTL counts from finish, active jobs use job_timeout."""
        self.cfg.job_timeout = 3600
        job = self.adapter.start(DOCX, "a.docx")
        self.clock.t += 1800  # well past result_ttl (900), within job_timeout
        self.assertEqual(self.adapter.sweep(), 0)
        self.assertEqual(self.adapter.status(job).state, JobState.RUNNING)
        self.assertFalse(self.engine.only_task()["cancelled"])

    def test_sweep_releases_finished_jobs_after_result_ttl(self):
        old = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.adapter.status(old)  # finished at t=1000
        self.clock.t += 500
        new = self.adapter.start(DOCX, "b.docx")
        self.clock.t += 401  # old finished 901 s ago, new started 401 s ago
        self.assertEqual(self.adapter.sweep(), 1)
        with self.assertRaises(JobNotFound):
            self.adapter.status(old)
        self.assertEqual(self.adapter.status(new).state, JobState.RUNNING)

    def test_sweep_times_out_active_job_then_ttl_releases_it(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.clock.t += 601
        self.assertEqual(self.adapter.sweep(), 0)
        st = self.adapter.status(job)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertTrue(self.engine.only_task()["cancelled"])
        self.clock.t += 901
        self.assertEqual(self.adapter.sweep(), 1)
        self.assertEqual(self.engine.tasks, {})

    def test_release_all(self):
        self.adapter.start(DOCX, "a.docx")
        self.adapter.start(DOCX, "b.docx")
        self.adapter.release_all()
        self.assertEqual(self.engine.tasks, {})
        self.assertEqual(self.adapter.active_jobs(), 0)


class ResponseLimitTests(AdapterTestCase):
    """Review P1-2: response size is capped while streaming."""

    def _finished_job(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.assertTrue(self.adapter.status(job).result_ready)
        return job

    def test_oversized_result_rejected_by_content_length(self):
        self.cfg.max_result_bytes = 1000
        job = self._finished_job()
        big = FakeResponse(200, b"{" + b" " * 200_000 + b"}")
        self.engine.fail("content", big)
        with self.assertRaises(EngineRejected) as cm:
            self.adapter.result(job)
        self.assertIn("розмір", cm.exception.message)
        self.assertEqual(big.bytes_read, 0, "must not read the body at all")
        self.assertTrue(big.closed)

    def test_oversized_chunked_result_stops_reading_early(self):
        self.cfg.max_result_bytes = 1000
        job = self._finished_job()
        big = FakeResponse(200, b"{" + b" " * 5_000_000 + b"}", chunked=True)
        self.assertNotIn("Content-Length", big.headers)
        self.engine.fail("content", big)
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)
        self.assertLess(big.bytes_read, 200_000)
        self.assertTrue(big.closed)

    def test_oversized_control_response_rejected(self):
        job = self.adapter.start(DOCX, "a.docx")
        big = FakeResponse(200, b"{" + b" " * 3_000_000 + b"}", chunked=True)
        self.engine.fail("status", big)
        with self.assertRaises(EngineRejected):
            self.adapter.status(job)
        self.assertLess(big.bytes_read, 1_200_000)
        self.assertTrue(big.closed)

    def test_decoded_result_over_limit_rejected(self):
        job = self._finished_job()
        self.cfg.max_result_bytes = 100
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)

    def test_all_responses_closed(self):
        job = self._finished_job()
        self.adapter.result(job)
        self.adapter.release(job)
        self.assertTrue(self.engine.responses)
        self.assertTrue(all(r.closed for r in self.engine.responses))

    def test_result_must_be_valid_ooxml(self):
        job = self._finished_job()
        cases = {
            "pk magic only": b"PK\x03\x04" + b"\x00" * 64,
            "zip without main part": ooxml(parts=["[Content_Types].xml", "x.xml"]),
            "zip without content types": ooxml(parts=["word/document.xml"]),
            "xlsx instead of docx": ooxml("xlsx"),
            "zip slip": ooxml(parts=["[Content_Types].xml", "word/document.xml",
                                     "../evil.xml"]),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.engine.result_bytes = data
                with self.assertRaises(EngineRejected):
                    self.adapter.result(job)

    def test_zip_bomb_declared_size_rejected(self):
        self.cfg.max_unpacked_bytes = 10_000
        bomb = ooxml(text="0" * 50_000)
        with self.assertRaises(UnsupportedInput):
            self.adapter.start(bomb, "a.docx")
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.engine.result_bytes = bomb
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)

    def test_result_that_needs_much_more_ram_than_the_original(self):
        """RAM was reserved for a document like the original."""
        job = self._finished_job()
        dense = ooxml("docx", "<y/>" * 300_000)
        self.assertLess(len(dense), 100_000)
        self.engine.result_bytes = dense
        self.cfg.max_result_bytes = len(dense)
        with self.assertRaises(EngineRejected) as cm:
            self.adapter.result(job)
        self.assertEqual(cm.exception.message, MSG_RESULT_TOO_LARGE)

    def test_input_must_be_valid_ooxml(self):
        for data in (b"PK\x03\x04" + b"\x00" * 64, ooxml(parts=["word/document.xml"])):
            with self.assertRaises(UnsupportedInput):
                self.adapter.start(data, "a.docx")
        self.assertEqual(self.engine.uploads, [])


class RedirectTests(AdapterTestCase):
    """Review P1-3: redirects are never followed."""

    def test_redirect_on_start_is_refused_and_not_retried(self):
        for code in (301, 302, 307, 308):
            with self.subTest(code):
                self.engine.fail("translate", FakeResponse(
                    code, {}, headers={"Location": "http://evil.example/steal"}))
                with self.assertRaises(EngineRejected):
                    self.adapter.start(DOCX, "a.docx")
        self.assertEqual(self.engine.calls.count(("POST", "translate")), 4)
        self.assertEqual(self.engine.uploads, [])
        self.assertEqual(self.adapter.active_jobs(), 0)

    def test_redirect_on_content_is_refused(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.finish()
        self.adapter.status(job)
        self.engine.fail("content", FakeResponse(
            307, {}, headers={"Location": "http://evil.example/"}))
        with self.assertRaises(EngineRejected):
            self.adapter.result(job)

    def test_real_session_does_not_follow_redirects(self):
        """End to end with requests + a local server answering 307/308."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        hits = {"target": 0}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _redirect(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path.startswith("/target"):
                    hits["target"] += 1
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                code = 307 if "translate" in self.path else 308
                self.send_response(code)
                self.send_header("Location", f"http://127.0.0.1:{port}/target")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _redirect

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            cfg = DocuTranslateConfig(base_url=f"http://127.0.0.1:{port}",
                                      llm_base_url="http://gw.test/v1",
                                      llm_api_key="s3cret", retries=0)
            adapter = DocuTranslateAdapter(cfg)
            with self.assertRaises(EngineRejected):
                adapter.start(DOCX, "a.docx")
            self.assertFalse(adapter.health().ok)
            self.assertEqual(hits["target"], 0, "body/key must not reach the redirect target")
        finally:
            srv.shutdown()
            srv.server_close()


class HealthTests(AdapterTestCase):
    def test_health_ok(self):
        h = self.adapter.health()
        self.assertTrue(h.ok)
        self.assertEqual(h.version, "1.7.11")
        self.assertEqual(h.details["formats"], ["docx"])

    def test_health_down_has_no_secrets(self):
        self.cfg.llm_api_key = "s3cret"
        self.engine.fail("meta", *[connect_refused()] * 3)
        h = self.adapter.health()
        self.assertFalse(h.ok)
        self.assertNotIn("s3cret", repr(h))
        self.assertNotIn("dt.test", repr(h))


class SafeNameTests(unittest.TestCase):
    def test_safe_output_name(self):
        self.assertEqual(safe_output_name("../../etc/passwd.docx", "docx", "_uk"),
                         "passwd_uk.docx")
        self.assertEqual(safe_output_name("C:\\x\\Специфікація 1.docx", "docx", "_uk"),
                         "Специфікація 1_uk.docx")
        self.assertEqual(safe_output_name('a<>"|?*.docx', "docx", ""), "a.docx")
        self.assertEqual(safe_output_name("", "docx", "_uk"), "document_uk.docx")
        self.assertLessEqual(len(safe_output_name("x" * 500 + ".docx", "docx", "_uk")), 110)


if __name__ == "__main__":
    unittest.main()


class CompletionVerificationTests(AdapterTestCase):
    """A "completed" task is a full translation only with clean statistics
    (DocuTranslate keeps the source text for failed model calls)."""

    def finish_with(self, stats):
        job = self.adapter.start(DOCX, "a.docx")
        t = self.engine.only_task()
        if stats != "absent":
            t["statistics"] = stats
        else:
            t["statistics"] = None
        self.engine.finish()
        return job, self.adapter.status(job)

    def assert_failed(self, stats):
        job, st = self.finish_with(stats)
        self.assertEqual(st.state, JobState.FAILED, stats)
        self.assertFalse(st.result_ready)
        self.assertNotEqual(st.progress, 100)
        with self.assertRaises(ResultNotReady):
            self.adapter.result(job)
        self.adapter.release(job)

    def test_clean_statistics_succeed(self):
        job, st = self.finish_with(GOOD_STATS)
        self.assertEqual(st.state, JobState.SUCCEEDED)
        self.assertEqual(text_of(self.adapter.result(job).data), "translated")

    def test_no_text_document_succeeds(self):
        empty = {"glossary": None,
                 "translation": {"request_count": 0, "unresolved_errors": 0,
                                 "unresolved_error_rate": 0.0}}
        self.assertEqual(self.finish_with(empty)[1].state, JobState.SUCCEEDED)

    def test_unresolved_errors_fail(self):
        bad = {"translation": {"request_count": 3, "unresolved_errors": 1,
                               "unresolved_error_rate": 0.33}}
        job, st = self.finish_with(bad)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertIn("не переклала", st.error)

    def test_missing_or_malformed_statistics_fail(self):
        good = GOOD_STATS["translation"]
        for stats in ("absent", {}, [], "ok", {"translation": None},
                      {"translation": "x"},
                      {"translation": {**good, "unresolved_errors": None}},
                      {"translation": {**good, "unresolved_errors": "0"}},
                      {"translation": {**good, "unresolved_errors": False}},
                      {"translation": {**good, "unresolved_errors": -1}},
                      {"translation": {k: v for k, v in good.items() if k != "request_count"}},
                      {"translation": {**good, "unresolved_error_rate": "0"}},
                      {"translation": {**good, "unresolved_error_rate": float("nan")}},
                      {"translation": {**good, "unresolved_error_rate": 0.5}},
                      {"translation": good, "glossary": "x"},
                      {"translation": good, "glossary": {**good, "unresolved_errors": 2}},
                      {"translation": good, "total": {**good, "unresolved_errors": 1}}):
            with self.subTest(stats=stats):
                self.assert_failed(stats)

    def test_docutranslate_176_shape(self):
        """1.7.6 sends no "status"; the same statistics rule applies."""
        self.engine.v176 = True
        job, st = self.finish_with(GOOD_STATS)
        self.assertEqual(st.state, JobState.SUCCEEDED)
        self.adapter.release(job)
        self.assert_failed({"translation": {"request_count": 1, "unresolved_errors": 1,
                                            "unresolved_error_rate": 1.0}})
        self.assert_failed("absent")
