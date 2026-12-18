"""Ollama availability, loaded models and GPU/VRAM figures for /status.

* Ollama: ``/api/version`` (reachability, latency) and ``/api/ps`` (loaded
  models with their VRAM use) — local requests to the configured Ollama only.
* GPU: ``nvidia-smi`` when the gateway runs on the GPU host (or the
  container has the NVIDIA runtime); otherwise VRAM is taken from
  ``/api/ps``.  No other tools, no network.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from typing import Optional

import httpx

NVIDIA_QUERY = ("index,name,utilization.gpu,memory.used,memory.total,"
                "temperature.gpu,power.draw")


def _num(value: str) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_nvidia_smi(text: str) -> list[dict]:
    gpus = []
    for line in (text or "").splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 7:
            continue
        gpus.append({
            "index": int(_num(cols[0]) or 0),
            "name": cols[1],
            "utilization_percent": _num(cols[2]),
            "memory_used_mib": _num(cols[3]),
            "memory_total_mib": _num(cols[4]),
            "temperature_c": _num(cols[5]),
            "power_w": _num(cols[6]),
        })
    return gpus


async def nvidia_smi(timeout: float = 3.0, binary: str = "nvidia-smi") -> Optional[list[dict]]:
    path = shutil.which(binary)
    if not path:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            path, f"--query-gpu={NVIDIA_QUERY}", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0:
        return None
    return parse_nvidia_smi(out.decode("utf-8", "replace"))


async def ollama_probe(client: httpx.AsyncClient, timeout: float = 3.0) -> dict:
    started = time.monotonic()
    info = {"reachable": False, "version": None, "latency_ms": None, "error": None}
    try:
        resp = await client.get("/api/version", timeout=timeout)
        info["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        if resp.status_code == 200:
            info["reachable"] = True
            try:
                info["version"] = resp.json().get("version")
            except ValueError:
                pass
        else:
            info["error"] = f"HTTP {resp.status_code}"
    except httpx.TimeoutException:
        info["error"] = "timeout"
    except httpx.HTTPError:
        info["error"] = "unreachable"
    return info


async def loaded_models(client: httpx.AsyncClient, timeout: float = 3.0) -> Optional[list[dict]]:
    try:
        resp = await client.get("/api/ps", timeout=timeout)
        if resp.status_code != 200:
            return None
        models = resp.json().get("models") or []
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    out = []
    for m in models:
        if not isinstance(m, dict):
            continue
        details = m.get("details") or {}
        out.append({
            "name": m.get("name") or m.get("model"),
            "size_bytes": m.get("size"),
            "size_vram_bytes": m.get("size_vram"),
            "expires_at": m.get("expires_at"),
            "parameter_size": details.get("parameter_size"),
            "quantization": details.get("quantization_level"),
            "context_length": m.get("context_length"),
        })
    return out


def gpu_from_models(models: Optional[list[dict]]) -> Optional[dict]:
    if models is None:
        return None
    return {"vram_used_by_models_bytes": sum(int(m.get("size_vram_bytes") or 0)
                                             for m in models)}
