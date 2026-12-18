"""Unit tests for the DocuTranslate adapter against a mock /service API.

The fake mirrors DocuTranslate 1.7.11 behaviour (docutranslate/app.py and
server/core.py): 8-char task ids, JSON/Base64 upload, status with
``status``/``progress_percent``/``download_ready``/``downloads``, Base64
content, cancel -> 400 when not running, release -> 404 when unknown.
"""

import base64
import json
import unittest
import uuid

import requests
from urllib3.exceptions import NewConnectionError, ProtocolError

from adapters import (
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
    safe_output_name,
)

DOCX = b"PK\x03\x04" + b"synthetic-docx" * 10
RESULT = b"PK\x03\x04" + b"translated-docx" * 10
BASE = "http://dt.test:8010"


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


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
        self.result_bytes = RESULT

    def fail(self, endpoint, *items):
        self.faults.setdefault(endpoint, []).extend(items)

    def request(self, method, url, timeout=None, **kwargs):
        assert url.startswith(BASE + "/service/"), url
        assert isinstance(timeout, tuple) and len(timeout) == 2
        parts = url[len(BASE) + len("/service/"):].split("/")
        endpoint = parts[0]
        self.calls.append((method, endpoint))
        queue = self.faults.get(endpoint)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        handler = getattr(self, f"_{method.lower()}_{endpoint}")
        return handler(parts[1:], **kwargs)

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
            "fmt": payload["workflow_type"],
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
        return FakeResponse(200, {
            "task_id": rest[0], "is_processing": t["is_processing"],
            "status": self._status_of(t),
            "status_message": "正在处理 'secret-name.docx'...",
            "error_flag": t["error_flag"], "cancelled": t["cancelled"],
            "download_ready": t["download_ready"],
            "progress_percent": t["progress_percent"],
            "original_filename": "document.docx", "downloads": downloads,
        })

    def _get_content(self, rest):
        t = self.tasks.get(rest[0])
        if t is None or not t["download_ready"] or rest[1] != t["fmt"]:
            return FakeResponse(404, {"detail": "missing"})
        return FakeResponse(200, {
            "file_type": rest[1], "filename": "document.docx",
            "content": base64.b64encode(self.result_bytes).decode(),
        })

    def _post_cancel(self, rest):
        t = self.tasks.get(rest[0])
        if t is None:
            return FakeResponse(404, {"detail": "not found"})
        if not t["is_processing"]:
            return FakeResponse(400, {"detail": "not running"})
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
            job_ttl=900, max_upload_bytes=10_000,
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
        self.assertEqual(res.data, RESULT)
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
            r = orig(rest)
            r._payload.pop("status")
            return r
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

    def test_cancel_with_engine_down_still_cancels_locally(self):
        job = self.adapter.start(DOCX, "a.docx")
        self.engine.fail("cancel", connect_refused(), connect_refused(),
                         connect_refused())
        self.adapter.cancel(job)
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)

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
        self.adapter.start(DOCX, "a.XLSX")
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
        with self.assertRaises(ValueError):
            DocuTranslateConfig.from_mapping({"base_url": "ftp://x"})
        with self.assertRaises(ValueError):
            DocuTranslateConfig.from_mapping({"formats": ["pdf"]})
        with self.assertRaises(ValueError):
            DocuTranslateConfig.from_mapping({"unknown_key": 1})
        cfg = DocuTranslateConfig.from_mapping({"formats": [".DOCX"], "concurrent": 2})
        self.assertEqual(cfg.formats, ("docx",))
        self.assertNotIn("llm_api_key='", repr(DocuTranslateConfig(llm_api_key="s3cret")))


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
        self.engine.fail("release", *[connect_refused()] * 3)
        self.adapter.release(job)
        self.assertEqual(len(self.engine.tasks), 1)
        self.assertEqual(self.adapter.status(job).state, JobState.CANCELLED)
        self.assertEqual(self.adapter.sweep(), 1)
        self.assertEqual(self.engine.tasks, {})

    def test_sweep_releases_expired_jobs(self):
        old = self.adapter.start(DOCX, "a.docx")
        self.clock.t += 500
        new = self.adapter.start(DOCX, "b.docx")
        self.clock.t += 401
        self.assertEqual(self.adapter.sweep(), 1)
        with self.assertRaises(JobNotFound):
            self.adapter.status(old)
        self.assertEqual(self.adapter.status(new).state, JobState.RUNNING)

    def test_release_all(self):
        self.adapter.start(DOCX, "a.docx")
        self.adapter.start(DOCX, "b.docx")
        self.adapter.release_all()
        self.assertEqual(self.engine.tasks, {})
        self.assertEqual(self.adapter.active_jobs(), 0)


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
