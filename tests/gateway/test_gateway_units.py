"""Unit tests: fairness policy, async scheduler, config, metrics parsing."""

from __future__ import annotations

import asyncio

import pytest

from ollama_gateway import metrics
from ollama_gateway.config import ConfigError, from_env
from ollama_gateway.scheduler import (FairScheduler, JobCancelled, QueueFull,
                                      QueueTimeout, TicketCancelled)


def run(coro):
    return asyncio.run(coro)


async def _serve_order(sched, specs):
    """Hold the slot with a blocker, queue ``specs``, return grant order."""
    blocker = sched.submit("m", "blocker", None, "file")
    await sched.wait(blocker, 1)
    tickets = [(name, sched.submit(client, owner, None, kind))
               for name, client, owner, kind in specs]
    order = []
    sched.release(blocker)
    for _ in tickets:
        name, t = next((n, t) for n, t in tickets if t.state == "active")
        order.append(name)
        sched.release(t)
    return order


def test_text_and_files_alternate_and_owners_rotate():
    async def go():
        s = FairScheduler(1)
        return await _serve_order(s, [
            ("a1", "dt", "alice", "file"), ("a2", "dt", "alice", "file"),
            ("a3", "dt", "alice", "file"), ("c1", "pdf", "carol", "file"),
            ("b1", "ia", "bob", "text"), ("b2", "ia", "bob", "text"),
        ])
    order = run(go())
    # blocker was a file -> text first; then alternate; carol before alice's 2nd
    assert order[0] == "b1"
    assert order.index("c1") < order.index("a2")
    assert order.index("b2") < order.index("a3")


def test_same_owner_tag_in_two_modules_is_two_owners():
    async def go():
        s = FairScheduler(1)
        return await _serve_order(s, [
            ("x1", "dt", "same", "file"), ("x2", "dt", "same", "file"),
            ("y1", "pdf", "same", "file"),
        ])
    assert run(go()) == ["x1", "y1", "x2"]


def test_limits_timeout_cancel_and_idempotent_release():
    async def go():
        s = FairScheduler(1, max_waiting=3, max_waiting_per_owner=2)
        hold = s.submit("m", "h", None, "text")
        await s.wait(hold, 1)
        w1 = s.submit("m", "o", "J", "text")
        s.submit("m", "o", None, "text")
        with pytest.raises(QueueFull) as e:
            s.submit("m", "o", None, "text")
        assert e.value.scope == "owner"
        s.submit("m", "p", None, "text")
        with pytest.raises(QueueFull):
            s.submit("m", "q", None, "text")
        # timeout removes the waiter
        with pytest.raises(QueueTimeout):
            await s.wait(s._waiting[-1], 0.01)
        assert s.snapshot()["waiting"] == 2
        # cancel a waiting job: waiter wakes with TicketCancelled
        task = asyncio.ensure_future(s.wait(w1, 5))
        await asyncio.sleep(0)
        assert s.cancel_job("m", "J") == 1
        with pytest.raises(TicketCancelled):
            await task
        with pytest.raises(JobCancelled):
            s.submit("m", "o", "J", "text")      # late retry
        assert s.job_state("m", "J")["state"] == "cancelled"
        assert s.job_state("other", "J")["state"] == "idle"
        s.release(hold)
        s.release(hold)                          # idempotent
        assert s.snapshot()["active"] == 1       # next waiter got the slot
        assert s.counters["queue_timeouts"] == 1
    run(go())


def test_task_cancellation_while_waiting_frees_place():
    async def go():
        s = FairScheduler(1)
        hold = s.submit("m", "h", None, "text")
        await s.wait(hold, 1)
        w = s.submit("m", "o", None, "text")
        task = asyncio.ensure_future(s.wait(w, 5))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert s.snapshot()["waiting"] == 0
        s.release(hold)
        assert s.snapshot()["active"] == 0
    run(go())


def test_set_slots_dispatches():
    async def go():
        s = FairScheduler(1)
        ts = [s.submit("m", f"o{i}", None, "text") for i in range(3)]
        assert s.snapshot()["active"] == 1
        s.set_slots(3)
        assert s.snapshot()["active"] == 3
        for t in ts:
            s.release(t)
    run(go())


def test_config_parsing_and_validation(tmp_path):
    s = from_env({"GATEWAY_CLIENTS": "ia=aaaaaaaaaaaaaaaaaaaa:text|file,dt=bbbbbbbbbbbbbbbbbbbb:file",
                  "GATEWAY_OLLAMA_URL": "http://10.0.0.1:11434/v1/",
                  "GATEWAY_SLOTS": "2"})
    assert s.ollama_url == "http://10.0.0.1:11434"
    assert s.clients[0].kinds == ("text", "file") and s.clients[1].default_kind == "file"
    assert "aaaa" not in repr(s)                         # tokens never in repr
    f = tmp_path / "clients.json"
    f.write_text('[{"name": "pdf", "token": "cccccccccccccccccccc", "kinds": ["file"]}]')
    assert from_env({"GATEWAY_CLIENTS_FILE": str(f)}).clients[0].name == "pdf"
    for bad in ({}, {"GATEWAY_CLIENTS": "x=short"},
                {"GATEWAY_CLIENTS": "x=aaaaaaaaaaaaaaaaaaaa:gpu"},
                {"GATEWAY_CLIENTS": "x=aaaaaaaaaaaaaaaaaaaa,y=aaaaaaaaaaaaaaaaaaaa"},
                {"GATEWAY_CLIENTS": "x=aaaaaaaaaaaaaaaaaaaa", "GATEWAY_SLOTS": "0"},
                {"GATEWAY_CLIENTS": "x=aaaaaaaaaaaaaaaaaaaa", "GATEWAY_OLLAMA_URL": "file:///x"}):
        with pytest.raises(ConfigError):
            from_env(bad)
    assert from_env({"GATEWAY_ALLOW_ANONYMOUS": "1"}).allow_anonymous


def test_nvidia_smi_parsing():
    out = "0, NVIDIA GeForce RTX 3060, 97, 9120, 12288, 64, 151.20\n"
    gpu = metrics.parse_nvidia_smi(out)[0]
    assert gpu["name"] == "NVIDIA GeForce RTX 3060"
    assert gpu["memory_total_mib"] == 12288 and gpu["utilization_percent"] == 97
    assert metrics.parse_nvidia_smi("garbage") == []
    assert run(metrics.nvidia_smi(binary="definitely-not-installed")) is None


def test_client_helpers():
    from ollama_gateway.client import gateway_api_key, gateway_headers, job_tag, owner_tag
    o = owner_tag("session-secret-id", "salt")
    assert o == owner_tag("session-secret-id", "salt") != owner_tag("other", "salt")
    assert "session" not in o and len(o) == 32
    assert job_tag("a/b c") == "a_b_c"
    assert gateway_api_key("t" * 20) == "t" * 20
    assert gateway_api_key("t" * 20, o, "j1", "file") == f"{'t' * 20}:{o}:j1:file"
    assert gateway_headers("t" * 20, job="j")["Authorization"] == f"Bearer {'t' * 20}::j"


def test_grace_state_is_not_shortened():
    async def go():
        s = FairScheduler(1)
        t = s.submit("m", "o", "J", "file")
        await s.wait(t, 1)
        w = s.submit("m", "p", None, "text")
        s.release_after_grace(t, 0.1)
        assert t.state == "grace"
        s.release(t)                              # disconnect / finally again
        assert s.cancel_job("m", "J") == 0        # repeated cancel
        assert w.state == "waiting" and s.snapshot()["in_grace"] == 1
        assert s.job_state("m", "J")["state"] == "cancelled"
        await asyncio.sleep(0.15)
        assert t.state == "done" and w.state == "active"
        s.release(w)
    run(go())


def test_owner_memory_and_tombstones_are_bounded():
    async def go():
        s = FairScheduler(1, owner_ttl=0.0, max_cancelled_jobs=5, cancelled_job_ttl=0.05)
        for i in range(600):
            t = s.submit("m", f"owner{i}", None, "text")
            s.release(t)
        assert s.tracked()["owners"] < 300
        for i in range(20):
            s.cancel_job("m", f"j{i}")
        assert s.tracked()["cancelled_jobs"] <= 5
        await asyncio.sleep(0.06)
        s.cancel_job("m", "late")
        assert s.tracked()["cancelled_jobs"] == 1
        # an expired tombstone no longer blocks the job tag
        s.release(s.submit("m", "o", "j19", "text"))
    run(go())


def test_waiting_time_of_a_job():
    """Only the time with calls in the queue and none running counts."""
    async def go():
        s = FairScheduler(slots=1, owner_ttl=0.05)
        waited = lambda job: s.job_state("m", job)["waited_ms"]
        other = s.submit("m", "a", "A", "file")
        first = s.submit("m", "b", "B", "text")
        await asyncio.sleep(0.1)
        assert waited("A") == 0 and 90 <= waited("B") < 200
        s.release(other)                          # B works now
        got = waited("B")
        second = s.submit("m", "b", "B", "text")  # its own second call is no wait
        await asyncio.sleep(0.1)
        assert waited("B") == got
        s.release(first)
        s.release(second)
        await asyncio.sleep(0.06)
        assert waited("B") == got and s.job_state("other", "B")["waited_ms"] == 0
        for i in range(64):                       # finished jobs are forgotten
            s.release(s.submit("m", "c", "C", "text"))
        assert s.tracked()["waits"] == 1
    run(go())


def test_memory_budget_lease():
    from ollama_gateway.budget import BudgetExceeded, MemoryBudget
    b = MemoryBudget(max_bytes=100, max_requests=2)
    a = b.acquire()
    a.grow(60)
    c = b.acquire()
    with pytest.raises(BudgetExceeded):
        c.grow(50)
    with pytest.raises(BudgetExceeded):
        b.acquire()                               # request count
    a.release()
    a.release()                                   # idempotent
    c.grow(50)
    c.release()
    assert b.snapshot()["bytes"] == 0 and b.snapshot()["requests"] == 0
