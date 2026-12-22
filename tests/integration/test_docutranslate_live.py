"""Integration tests: DocuTranslate adapter against a running DocuTranslate.

Skipped unless INTERPRES_IT_DOCUTRANSLATE_URL is set. Uses only synthetic
documents. Do not point it at production services.

Environment:
  INTERPRES_IT_DOCUTRANSLATE_URL   e.g. http://127.0.0.1:8010   (required)
  INTERPRES_IT_LLM_URL             OpenAI-compatible URL DocuTranslate calls,
                                   e.g. http://<ollama>:11434/v1
  INTERPRES_IT_MODEL               model id (default translategemma:12b)
  INTERPRES_IT_TIMEOUT             seconds per document (default 900)
  INTERPRES_IT_LONG_PARAGRAPHS     size of the long DOCX (default 80)
  INTERPRES_IT_FORMATS             e.g. "docx,xlsx,pptx" (default docx)
  INTERPRES_IT_FAKE_LLM=1          LLM is tests/integration/fake_llm_server.py:
                                   also check exact segment round trip.

Run:
  INTERPRES_IT_DOCUTRANSLATE_URL=http://127.0.0.1:8010 \\
  INTERPRES_IT_LLM_URL=http://<ollama>:11434/v1 \\
  python -m pytest -v tests/integration/test_docutranslate_live.py
"""

import os
import time
import unittest
from pathlib import Path

import requests

from adapters import EngineRejected, JobState, UnsupportedInput
from adapters.docutranslate import DocuTranslateAdapter, DocuTranslateConfig
from text_adapter.checks import compare
from tests.integration.office_checks import check_docx, check_pptx, check_xlsx
from tests.integration.synthetic_office import rich_pptx, rich_xlsx
from tests.integration.synthetic_docs import NUMBERS, long_docx, short_docx, structure

URL = os.environ.get("INTERPRES_IT_DOCUTRANSLATE_URL", "").rstrip("/")
LLM_URL = os.environ.get("INTERPRES_IT_LLM_URL", "http://127.0.0.1:11434/v1")
MODEL = os.environ.get("INTERPRES_IT_MODEL", "translategemma:12b")
TIMEOUT = float(os.environ.get("INTERPRES_IT_TIMEOUT", "900"))
LONG_PARAGRAPHS = int(os.environ.get("INTERPRES_IT_LONG_PARAGRAPHS", "80"))
FORMATS = tuple(f.strip() for f in os.environ.get("INTERPRES_IT_FORMATS", "docx").split(",")
                if f.strip())
FAKE_LLM = os.environ.get("INTERPRES_IT_FAKE_LLM") == "1"
CORPUS = Path(__file__).resolve().parent.parent / "corpus"

REQUIRED_PATHS = {
    "/service/translate": "post",
    "/service/status/{task_id}": "get",
    "/service/content/{task_id}/{file_type}": "get",
    "/service/cancel/{task_id}": "post",
    "/service/release/{task_id}": "post",
    "/service/meta": "get",
}


@unittest.skipUnless(URL, "set INTERPRES_IT_DOCUTRANSLATE_URL to run integration tests")
class DocuTranslateLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = DocuTranslateConfig(
            base_url=URL, llm_base_url=LLM_URL, model=MODEL, formats=FORMATS,
            job_timeout=TIMEOUT, request_timeout=120, max_active_jobs=2,
        )
        cls.adapter = DocuTranslateAdapter(cls.cfg)
        cls.raw = requests.Session()
        cls.raw.trust_env = False

    def tearDown(self):
        self.adapter.release_all()

    # helpers ------------------------------------------------------------
    def _engine_task_ids(self):
        with self.adapter._lock:
            return {j.job_id: j.task_id for j in self.adapter._jobs.values()}

    def _assert_engine_released(self, task_id):
        r = self.raw.get(f"{URL}/service/status/{task_id}", timeout=10)
        self.assertEqual(r.status_code, 404, "engine still holds the task after release")

    def _wait(self, job, until=lambda s: s.state.terminal, timeout=TIMEOUT):
        deadline = time.monotonic() + timeout + 30
        last = None
        while time.monotonic() < deadline:
            st = self.adapter.status(job)
            if last is not None and st.progress is not None and last.progress is not None:
                self.assertGreaterEqual(st.progress, 0)
                self.assertLessEqual(st.progress, 100)
            if st.progress == 100:
                self.assertTrue(st.result_ready)
            if until(st):
                return st
            last = st
            time.sleep(1.0)
        self.fail("job did not reach the expected state in time")

    def _roundtrip(self, data, name):
        job = self.adapter.start(data, name)
        task_id = self._engine_task_ids()[job]
        self.assertNotEqual(job, task_id)
        t0 = time.monotonic()
        st = self._wait(job)
        self.assertEqual(st.state, JobState.SUCCEEDED, st.error)
        res = self.adapter.result(job)
        print(f"\n{name}: {len(data)} B -> {len(res.data)} B in {time.monotonic() - t0:.1f}s")
        self.adapter.release(job)
        self._assert_engine_released(task_id)
        return res

    def _check_docx(self, src, out):
        a, b = structure(src), structure(out)
        self.assertEqual(a["tables"], b["tables"])
        self.assertEqual(a["cells"], b["cells"])
        self.assertEqual(a["paragraphs"], b["paragraphs"])
        if FAKE_LLM:
            self.assertIn("[UK]", b["text"])
            self.assertEqual([n for n in NUMBERS if n in a["text"] and n not in b["text"]], [])
            check_docx(src, out)
            return
        # values, not spellings: "12,5 МПа" is "12.5 MPa"
        issues = compare(a["text"], b["text"], "English", "Ukrainian")
        if issues.count:
            print("numbers changed by the model (quality check, not a contract failure): "
                  f"missing {issues.missing}, added {issues.extra}, units {issues.units}")

    # tests --------------------------------------------------------------
    def test_openapi_has_required_endpoints(self):
        spec = self.raw.get(f"{URL}/openapi.json", timeout=10).json()
        paths = spec.get("paths", {})
        for path, method in REQUIRED_PATHS.items():
            self.assertIn(path, paths, f"missing endpoint {path}")
            self.assertIn(method, paths[path], f"{path} has no {method.upper()}")
        body = paths["/service/translate"]["post"]["requestBody"]["content"]
        self.assertIn("application/json", body)
        ref = body["application/json"]["schema"].get("$ref", "")
        schema = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]] if ref else \
            body["application/json"]["schema"]
        self.assertTrue({"file_name", "file_content", "payload"}
                        <= set(schema.get("properties", {})))
        params = paths["/service/content/{task_id}/{file_type}"]["get"]["parameters"]
        ft = next(p for p in params if p["name"] == "file_type")["schema"]
        enum = ft.get("enum") or []
        if not enum and "$ref" in ft:
            enum = spec["components"]["schemas"][ft["$ref"].rsplit("/", 1)[-1]].get("enum", [])
        for fmt in FORMATS:
            self.assertIn(fmt, enum)

    def test_health(self):
        h = self.adapter.health()
        self.assertTrue(h.ok, h.error)
        print(f"\nDocuTranslate version: {h.version}")

    def test_short_docx_cycle(self):
        src = short_docx()
        self._check_docx(src, self._roundtrip(src, "short.docx").data)

    def test_corpus_docx_cycle(self):
        src = (CORPUS / "spec_reactor.docx").read_bytes()
        self._check_docx(src, self._roundtrip(src, "spec_reactor.docx").data)

    def test_long_docx_cycle(self):
        src = long_docx(LONG_PARAGRAPHS)
        self._check_docx(src, self._roundtrip(src, "long.docx").data)

    def test_cancel_running_job_and_release(self):
        job = self.adapter.start(long_docx(LONG_PARAGRAPHS), "long.docx")
        task_id = self._engine_task_ids()[job]
        self._wait(job, until=lambda s: s.state == JobState.RUNNING, timeout=60)
        self.adapter.cancel(job)
        st = self._wait(job, timeout=60)
        self.assertEqual(st.state, JobState.CANCELLED)
        engine = self.raw.get(f"{URL}/service/status/{task_id}", timeout=10).json()
        self.assertFalse(engine["is_processing"], "engine still translating after cancel")
        self.adapter.release(job)
        self._assert_engine_released(task_id)

    def test_corrupt_docx_rejected_before_upload(self):
        with self.assertRaises(UnsupportedInput):
            self.adapter.start(b"PK\x03\x04" + b"\x00" * 512, "broken.docx")

    def test_engine_failure_on_broken_document_body(self):
        # Valid OOXML package structure, but the main part is not WordprocessingML.
        import io, zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", "not xml at all")
        bad = buf.getvalue()
        try:
            job = self.adapter.start(bad, "broken.docx")
        except (EngineRejected, UnsupportedInput):
            return  # rejected before or at upload: also acceptable
        task_id = self._engine_task_ids()[job]
        st = self._wait(job, timeout=120)
        self.assertEqual(st.state, JobState.FAILED)
        self.assertNotIn("broken", st.error or "")
        self.adapter.release(job)
        self._assert_engine_released(task_id)

    # Acceptance of XLSX/PPTX: structure and formatting must match exactly
    # whatever the model writes; its number mistakes are printed as warnings.
    def _office_cycle(self, src, name, check):
        res = self._roundtrip(src, name)
        check(src, res.data)
        for text in res.warnings:
            print(f"{name}: {text}")

    @unittest.skipUnless("xlsx" in FORMATS, "xlsx not enabled in INTERPRES_IT_FORMATS")
    def test_xlsx_cycle(self):
        self._office_cycle((CORPUS / "bill_of_quantities.xlsx").read_bytes(), "boq.xlsx",
                           check_xlsx)
        self._office_cycle(rich_xlsx(), "rich.xlsx", check_xlsx)

    @unittest.skipUnless("pptx" in FORMATS, "pptx not enabled in INTERPRES_IT_FORMATS")
    def test_pptx_cycle(self):
        self._office_cycle((CORPUS / "construction_progress.pptx").read_bytes(),
                           "progress.pptx", check_pptx)
        self._office_cycle(rich_pptx(), "rich.pptx", check_pptx)


if __name__ == "__main__":
    unittest.main()
