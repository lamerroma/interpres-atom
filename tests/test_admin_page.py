import re
import asyncio
import io
import json
import os
import tempfile
import time
import unittest
import subprocess
from unittest.mock import Mock, patch

from fastapi import Request, UploadFile
from pydantic import ValidationError

import translate_server as server


def valid_config(**overrides):
    values = {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "test-model",
        "max_tokens": 2048,
        "llm_timeout": 180,
        "chunk_size": 3000,
        "max_pdf_pages": 10,
        "max_chars": 30000,
        "max_upload_mb": 50,
        "temperature": 0.7,
        "retry": 2,
        "insert_mode": "replace",
        "separator": "\n",
        "custom_prompt": "",
    }
    values.update(overrides)
    return values


def static(name):
    with open(os.path.join(server.STATIC_DIR, name), encoding="utf-8") as fh:
        return fh.read()


class AdminPageTests(unittest.TestCase):
    def test_translation_defaults_use_primary_model_settings(self):
        self.assertEqual(server.DEFAULTS["model"], "rinex20/translategemma3:12b")
        self.assertEqual(server.DEFAULTS["max_tokens"], 4096)
        self.assertEqual(server.DEFAULTS["temperature"], 0.1)
        self.assertEqual(server.DEFAULTS["max_upload_mb"], 50)

    def test_valid_config_is_accepted(self):
        config = server.ConfigUpdate(**valid_config())
        self.assertEqual(config.chunk_size, 3000)

    def test_invalid_numeric_config_is_rejected(self):
        for field, value in (
            ("chunk_size", 0),
            ("retry", None),
            ("temperature", 3),
            ("max_pdf_pages", 0),
            ("max_upload_mb", 0),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValidationError):
                    server.ConfigUpdate(**valid_config(**{field: value}))

    def test_invalid_insert_mode_is_rejected(self):
        with self.assertRaises(ValidationError):
            server.ConfigUpdate(**valid_config(insert_mode="invalid"))

    def test_admin_dom_references_existing_ids(self):
        page, script = static("admin.html"), static("admin.js")
        ids = re.findall(r'id="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(set(re.findall(r"\$\('([^']+)'\)", script)) - set(ids))

    def test_answers_are_never_read_as_html(self):
        # the page builds elements and sets text; a term, an IP or an error
        # code with markup in it stays text (also tests/ui/admin_ui_check.cjs)
        self.assertNotRegex(static("admin.js") + static("common.js"),
                            r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")

    def test_settings_form_matches_the_api(self):
        page = static("admin.html")
        form = page[page.index('id="settings-form"'):page.index("</form>")]
        fields = dict(re.findall(r'<(?:input|select|textarea) name="(\w+)"([^>]*)>', form))
        self.assertEqual(set(fields), set(server.ConfigUpdate.model_fields))
        limits = server.ConfigUpdate.model_json_schema()["properties"]
        for name, attributes in fields.items():
            if 'type="number"' in attributes:
                self.assertIn("required", attributes)
                self.assertIn(f'min="{limits[name]["minimum"]:.0f}"', attributes, name)
                self.assertIn(f'max="{limits[name]["maximum"]:.0f}"', attributes, name)

    def test_upload_reader_stops_at_configured_limit(self):
        accepted = UploadFile(file=io.BytesIO(b"1234"), filename="small.txt")
        rejected = UploadFile(file=io.BytesIO(b"12345"), filename="large.txt")

        self.assertEqual(
            asyncio.run(server._read_upload_limited(accepted, 4)),
            b"1234",
        )
        self.assertIsNone(
            asyncio.run(server._read_upload_limited(rejected, 4)),
        )

    @patch.object(server.req_lib, "get")
    def test_admin_status_reports_ollama_and_model(self, get):
        response = Mock(status_code=200)
        response.json.return_value = {
            "models": [{"name": server.CFG.get("model", "")}]
        }
        get.return_value = response

        payload = json.loads(server.admin_status().body)

        self.assertTrue(payload["ollama_ok"])
        self.assertTrue(payload["model_available"])
        self.assertEqual(payload["version"], server.APP_VERSION)
        self.assertIn("online_clients", payload)
        self.assertIn("gpu", payload)
        self.assertIn("active_jobs", payload)
        self.assertIn("queued_jobs", payload)
        self.assertFalse(payload["gateway"]["used"])
        self.assertFalse(payload["polyglot"]["used"])
        self.assertFalse(payload["docutranslate"]["used"])
        self.assertEqual(payload["builtin_formats"], ["docx", "xlsx", "pptx", "pdf", "txt"])

    @patch.object(server.req_lib, "get", side_effect=OSError("offline"))
    def test_admin_status_reports_offline_ollama(self, _get):
        payload = json.loads(server.admin_status().body)

        self.assertFalse(payload["ollama_ok"])
        self.assertFalse(payload["model_available"])
        self.assertIn("offline", payload["ollama_error"])

    def test_status_names_the_service_that_fails(self):
        link = Mock()
        engine = Mock()
        engine.health.return_value = Mock(ok=False, version=None)
        engine.cfg.formats = ("docx",)
        engine.cfg.max_active_jobs = 4
        polyglot = Mock()
        polyglot.version.side_effect = server.polyglot_client.PolyglotError("polyglot_unavailable")
        with patch.object(server, "_GATEWAY_CONFIGURED", True), patch.object(server, "_GATEWAY", link), \
                patch.object(server, "_DOC_ADAPTER", engine), patch.object(server, "_POLYGLOT", polyglot), \
                patch.dict(os.environ, {"INTERPRES_POLYGLOT": "1"}):
            for problem in ("unreachable", "identity"):
                link.problem.return_value = problem
                payload = json.loads(server.admin_status().body)
                self.assertEqual(payload["gateway"]["problem"], problem)
                self.assertFalse(payload["ollama_ok"])
            link.status.assert_not_called()
            link.problem.return_value = None
            link.status.return_value = None
            payload = json.loads(server.admin_status().body)
        self.assertEqual(payload["gateway"]["problem"], "refused")
        self.assertEqual(payload["docutranslate"], {"used": True, "ok": False, "version": None,
                                                    "formats": ["docx"], "refused_formats": []})
        self.assertEqual((payload["polyglot"]["used"], payload["polyglot"]["ok"]), (True, False))
        self.assertEqual(payload["builtin_formats"], ["xlsx", "pptx", "pdf", "txt"])
        with patch.object(server, "_GATEWAY_CONFIGURED", True), patch.object(server, "_GATEWAY", None):
            self.assertEqual(server._gateway_status()["problem"], "settings")

    def test_a_raised_file_limit_needs_no_restart(self):
        # the engine keeps its settings from the start: it must not hold the
        # admin's limit of that moment
        env = {"INTERPRES_DOC_ENGINE": "docutranslate", "INTERPRES_GATEWAY_DOC_TOKEN": "",
               "INTERPRES_GATEWAY_DOC_TOKEN_FILE": ""}
        link = Mock(base_url="http://127.0.0.1:1", queue_timeout=1)
        with patch.object(server, "_GATEWAY", link), patch.dict(os.environ, env), \
                patch.dict(server.CFG, {"max_upload_mb": 1}):
            adapter = server._load_doc_engine()[0]
        self.assertEqual(adapter.cfg.max_upload_bytes, server.INPUT_MAX_MB * 1024 * 1024)

    def test_stats_for_the_page(self):
        row = server._stat_for_page({"timestamp": "2026-12-25T10:00:00", "error": "model_not_found",
                                     "filename": None, "status": "error"})
        self.assertNotIn("filename", row)
        self.assertRegex(row["time"], r"^2026-12-25T10:00:00[+-]\d\d:\d\d$")
        self.assertEqual(row["error_text"], server.error_codes.message("model_not_found"))
        row = server._stat_for_page({"timestamp": "?", "error": None})
        self.assertEqual((row["time"], row["error_text"]), (None, None))

    def test_online_count_removes_stale_sessions(self):
        now = time.time()
        with server._sessions_lock:
            original = dict(server._sessions)
            server._sessions.clear()
            server._sessions.update({
                "current": (now, "192.0.2.10"),
                "stale": (now - 100, "192.0.2.20"),
            })
        try:
            self.assertEqual(server._online_session_count(now), 1)
            with server._sessions_lock:
                self.assertNotIn("stale", server._sessions)
        finally:
            with server._sessions_lock:
                server._sessions.clear()
                server._sessions.update(original)

    def test_online_clients_are_grouped_by_ip(self):
        now = time.time()
        with server._sessions_lock:
            original = dict(server._sessions)
            server._sessions.clear()
            server._sessions.update({
                "tab-1": (now - 2, "192.0.2.10"),
                "tab-2": (now - 4, "192.0.2.10"),
                "tab-3": (now - 1, "198.51.100.5"),
            })
        try:
            count, clients = server._online_sessions_snapshot(now)
            self.assertEqual(count, 3)
            self.assertEqual(clients, [
                {"ip": "192.0.2.10", "sessions": 2, "last_seen_seconds": 2},
                {"ip": "198.51.100.5", "sessions": 1, "last_seen_seconds": 1},
            ])
        finally:
            with server._sessions_lock:
                server._sessions.clear()
                server._sessions.update(original)

    def test_heartbeat_records_client_ip_and_rejects_invalid_sid(self):
        request = Request({
            "type": "http",
            "client": ("203.0.113.7", 4321),
            "headers": [],
        })
        with server._sessions_lock:
            original = dict(server._sessions)
            server._sessions.clear()
        try:
            response = server.heartbeat({"sid": "test-session"}, request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                server._online_sessions_snapshot()[1][0]["ip"],
                "203.0.113.7",
            )
            invalid = server.heartbeat({"sid": []}, request)
            self.assertEqual(invalid.status_code, 400)
        finally:
            with server._sessions_lock:
                server._sessions.clear()
                server._sessions.update(original)

    @patch.object(server.subprocess, "run")
    def test_gpu_status_parses_nvidia_smi_output(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="0, NVIDIA RTX 4090, 72, 10240, 24564, 61, 318.5\n",
            stderr="",
        )

        status = server._gpu_status()

        self.assertTrue(status["available"])
        self.assertEqual(status["gpus"][0]["utilization_percent"], 72.0)
        self.assertEqual(status["gpus"][0]["memory_used_mib"], 10240.0)

    @patch.object(server.subprocess, "run", side_effect=FileNotFoundError())
    def test_gpu_status_is_optional(self, _run):
        self.assertFalse(server._gpu_status()["available"])

    def test_gpu_history_is_stored_in_stats_database(self):
        status = {
            "available": True,
            "gpus": [{
                "index": 0,
                "name": "Test GPU",
                "utilization_percent": 42.0,
                "memory_used_mib": 4096.0,
                "memory_total_mib": 8192.0,
                "temperature_c": 55.0,
                "power_w": 120.0,
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "stats.db")
            with patch.object(server, "STATS_DB", database):
                server.init_stats_db()
                server._store_gpu_metrics(status)
                history = server.get_gpu_history(1)

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["utilization_percent"], 42.0)
        self.assertEqual(history[0]["name"], "Test GPU")


class LocalAssetsTests(unittest.TestCase):
    def test_admin_page_loads_only_this_server(self):
        page = server.admin()
        body = page.body.decode()
        self.assertIn("connect-src 'self'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(re.findall(r'(?:src|href)=["\'](https?:[^"\']+)', body), [])
        # the policy forbids inline code: there must be none
        self.assertNotRegex(body, r"<script(?![^>]*src=)|\son\w+=|<style|\sstyle=")


if __name__ == "__main__":
    unittest.main()
