"""The whole Interpres-Atom 2.0 stack as separate processes on 127.0.0.1.

fake Ollama (in this process) <- Ollama Gateway <- DocuTranslate and
Interpres-Atom, started with their own commands and only their environment
settings, as on a server.  Used by ``test_full_stack.py`` and
``tools/ram_load_check.py``.  Tokens are random and live in memory and in the
test's directory only.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx

from tests.gateway.servers import free_port
from tests.integration.fake_ollama import FakeOllama

ROOT = Path(__file__).resolve().parents[2]
MODEL = "rinex20/translategemma3:12b"


def docutranslate_bin() -> str | None:
    return os.environ.get("INTERPRES_IT_DOCUTRANSLATE_BIN") or shutil.which("docutranslate")


class Stack:
    def __init__(self, folder: Path, *, docutranslate: str | None = None,
                 config: dict | None = None, env: dict | None = None):
        self.folder = Path(folder)
        self.docutranslate = docutranslate
        self.config = {"model": MODEL, "llm_timeout": 60, **(config or {})}
        self.env = env or {}
        self.ollama = FakeOllama()
        self.gateway_url, self.web_url, self.dt_url = (
            f"http://127.0.0.1:{free_port()}" for _ in range(3))
        self.monitor_token, self.admin_password = secrets.token_hex(16), secrets.token_hex(16)
        self._tokens = [secrets.token_hex(16) for _ in range(2)]
        self.processes: dict[str, subprocess.Popen] = {}

    def _spawn(self, name: str, command: list, env: dict, ready: str) -> None:
        clean = {k: v for k, v in os.environ.items()
                 if "proxy" not in k.lower() and not k.startswith(("INTERPRES_", "GATEWAY_"))}
        log = open(self.folder / f"{name}.log", "wb")
        self.processes[name] = proc = subprocess.Popen(
            command, cwd=ROOT, stdout=log, stderr=log,
            env={**clean, "NO_PROXY": "*", "PYTHONUNBUFFERED": "1", **env})
        log.close()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                if httpx.get(ready, timeout=2, trust_env=False).status_code < 500:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
        raise RuntimeError(f"{name} did not start: {self.log(name)[-2000:]}")

    def log(self, name: str) -> str:
        return (self.folder / f"{name}.log").read_text("utf-8", "replace")

    def start(self) -> "Stack":
        try:
            self.ollama.start()
            self.start_gateway()
            ia, dt = self._tokens
            env = {"INTERPRES_HOST": "127.0.0.1", "INTERPRES_PORT": self.web_url.rsplit(":")[-1],
                   "INTERPRES_GATEWAY_URL": self.gateway_url, "INTERPRES_GATEWAY_TOKEN": ia,
                   "INTERPRES_ADMIN_PASSWORD": self.admin_password,
                   "INTERPRES_CONFIG_FILE": str(self.folder / "config.json"),
                   "INTERPRES_STATS_DB": str(self.folder / "stats.db")}
            (self.folder / "config.json").write_text(json.dumps(self.config), "utf-8")
            if self.docutranslate:
                tmp = self.folder / "docutranslate"
                tmp.mkdir()
                self._spawn("docutranslate", [self.docutranslate, "-i", "-p",
                                              self.dt_url.rsplit(":")[-1]],
                            {"TMPDIR": str(tmp)}, self.dt_url + "/service/meta")
                env.update({"INTERPRES_DOC_ENGINE": "docutranslate",
                            "INTERPRES_DOCUTRANSLATE_URL": self.dt_url,
                            "INTERPRES_DOCUTRANSLATE_LLM_URL": self.gateway_url + "/v1",
                            "INTERPRES_DOCUTRANSLATE_FORMATS": "docx,xlsx,pptx",
                            "INTERPRES_GATEWAY_DOC_TOKEN": dt})
            self._spawn("interpres", [sys.executable, "translate_server.py"],
                        {**env, **self.env}, self.web_url + "/limits")
        except BaseException:
            self.stop()
            raise
        return self

    def start_gateway(self) -> None:
        ia, dt = self._tokens
        clients = [{"name": "interpres", "token": ia, "kinds": ["text", "file"]},
                   {"name": "docutranslate", "token": dt, "kinds": ["file"]}]
        path = self.folder / "clients.json"
        path.write_text(json.dumps(clients), "utf-8")
        path.chmod(0o600)
        self._spawn("gateway", [sys.executable, "-m", "ollama_gateway"], {
            "GATEWAY_HOST": "127.0.0.1", "GATEWAY_PORT": self.gateway_url.rsplit(":")[-1],
            "GATEWAY_OLLAMA_URL": self.ollama.url, "GATEWAY_CLIENTS_FILE": str(path),
            "GATEWAY_MONITOR_TOKEN": self.monitor_token, "GATEWAY_GPU_METRICS": "off",
            "GATEWAY_STATUS_CACHE": "0", "GATEWAY_ABORT_GRACE": "0.1"},
            self.gateway_url + "/gateway/health")

    def stop_gateway(self) -> None:
        self._stop("gateway")

    def _stop(self, name: str) -> None:
        proc = self.processes.pop(name, None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)

    def stop(self) -> None:
        for name in list(self.processes)[::-1]:
            self._stop(name)
        self.ollama.stop()
