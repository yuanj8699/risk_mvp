"""用真实线程占用和等待槽位；不连接外部模型。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from fastapi import HTTPException

from backend.analysis import AnalysisError, PiAnalysisProvider
from backend.llm_gate import get_llm_gate_stats, llm_slot, reset_llm_gate


@pytest.fixture(autouse=True)
def clean_gate(monkeypatch):
    for suffix in ("MAX_CONCURRENCY", "FAST_RESERVE", "SLOW_MAX_CONCURRENCY", "QUEUE_TIMEOUT_MS"):
        monkeypatch.delenv(f"RISK_LLM_{suffix}", raising=False)
    reset_llm_gate()
    yield
    reset_llm_gate()


def await_count(field, count):
    deadline = monotonic() + 3
    while get_llm_gate_stats()[field] != count:
        assert monotonic() < deadline, get_llm_gate_stats()
        sleep(0.001)


def run_slot(operation, budget=5000, **kwargs):
    with llm_slot(operation, budget, **kwargs) as remaining:
        return remaining


def test_reserved_capacity(monkeypatch):
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "3")
    with ThreadPoolExecutor(2) as pool:
        with llm_slot("draft_risk_letter", 5000):
            slow = pool.submit(run_slot, "unknown")
            await_count("queued_slow", 1)
            with llm_slot("select", 5000):
                for operation in ("follow_up", "rewrite_letter_selection"):
                    assert pool.submit(run_slot, operation).result(timeout=2) > 0
                assert not slow.done()
        assert slow.result() > 0


def test_priority_and_fifo(monkeypatch):
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    order = []

    def record(operation):
        with llm_slot(operation, 5000):
            order.append(operation)

    with ThreadPoolExecutor(4) as pool:
        with llm_slot("explore", 5000):
            futures = []
            for operation, lane, count in [("explain_batch", "slow", 1), ("explore", "slow", 2),
                                           ("select", "fast", 1), ("follow_up", "fast", 2)]:
                futures.append(pool.submit(record, operation))
                await_count(f"queued_{lane}", count)
        for future in futures:
            future.result()
    assert order == ["select", "follow_up", "explain_batch", "explore"]


@pytest.mark.parametrize("queue_timeout,budget", [("40", 5000), (None, 40), ("5000", 40)])
def test_timeout_removes_waiter(monkeypatch, queue_timeout, budget):
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    if queue_timeout:
        monkeypatch.setenv("RISK_LLM_QUEUE_TIMEOUT_MS", queue_timeout)
    with ThreadPoolExecutor(1) as pool, llm_slot("explore", 5000):
        observed = []
        with pytest.raises(AnalysisError, match="当前并发分析请求较多，等待模型执行槽位超时，请稍后重试。") as failure:
            pool.submit(run_slot, "follow_up", budget, on_timing=observed.append).result(timeout=2)
        assert failure.value.error_info == dict(code="QUEUE_TIMEOUT", phase="queue", batch_id=None,
            message=str(failure.value), http_status=None, org_ids=[])
        timing, = observed
        assert timing["queue_ms"] >= 40
        assert timing == dict(queue_ms=timing["queue_ms"], lane="fast", budget_ms=budget,
                              remaining_ms=max(0, budget - timing["queue_ms"]))
        assert get_llm_gate_stats()["queued_fast"] == 0
        assert get_llm_gate_stats()["active_slow"] == 1
    assert run_slot("select") > 0


def test_dynamic_increase_wakes_waiter(monkeypatch):
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("RISK_LLM_FAST_RESERVE", "0")
    with ThreadPoolExecutor(1) as pool, llm_slot("explore", 5000):
        waiting = pool.submit(run_slot, "synthesize_risks")
        await_count("queued_slow", 1)
        monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "4")
        monkeypatch.setenv("RISK_LLM_SLOW_MAX_CONCURRENCY", "2")
        with llm_slot("select", 5000):
            assert waiting.result(timeout=2) > 0
            assert get_llm_gate_stats() == dict(total_slots=4, fast_reserve=0, slow_limit=2, active_fast=1,
                                                active_slow=1, queued_fast=0, queued_slow=0)


def test_provider_charges_queue_time_and_releases_on_failure(monkeypatch):
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    provider = PiAnalysisProvider()
    observed = []
    timings = []

    def fail(payload, budget):
        observed.append(budget)
        raise AnalysisError("执行失败")

    monkeypatch.setattr(provider, "_run_request", fail)
    with ThreadPoolExecutor(1) as pool:
        with llm_slot("select", 5000):
            future = pool.submit(provider._request, {"operation": "follow_up"}, 5000, on_timing=timings.append)
            await_count("queued_fast", 1)
            sleep(0.025)
            assert not observed
        with pytest.raises(AnalysisError, match="执行失败"):
            future.result()
    assert 0 < observed[0] <= 4980
    assert timings == [dict(queue_ms=5000 - observed[0], lane="fast", budget_ms=5000, remaining_ms=observed[0])]
    assert run_slot("explore") > 0


@pytest.mark.parametrize("suffix,value", [("MAX_CONCURRENCY", "65"), ("MAX_CONCURRENCY", "0"),
    ("FAST_RESERVE", "6"), ("FAST_RESERVE", "-1"), ("SLOW_MAX_CONCURRENCY", "1.5"),
    ("SLOW_MAX_CONCURRENCY", "7"), ("QUEUE_TIMEOUT_MS", "abc"), ("QUEUE_TIMEOUT_MS", "600001")])
def test_bad_limits(monkeypatch, suffix, value):
    name = f"RISK_LLM_{suffix}"
    monkeypatch.setenv(name, value)
    with pytest.raises(AnalysisError, match=name):
        run_slot("explore")


def test_report_workers(api, monkeypatch):
    from backend.risk_scans import _report_worker_limit

    monkeypatch.delenv("RISK_REPORT_WORKERS", raising=False)
    assert [_report_worker_limit(db) for db in ("sqlite", "postgresql")] == [2, 4]
    for value in (1, 7, 16):
        monkeypatch.setenv("RISK_REPORT_WORKERS", str(value))
        assert _report_worker_limit("sqlite") == value
    for invalid in ("0", "17", "abc", "1.5", ""):
        monkeypatch.setenv("RISK_REPORT_WORKERS", invalid)
        with pytest.raises(HTTPException) as caught:
            _report_worker_limit("sqlite")
        assert (caught.value.status_code, caught.value.detail) == (422, "RISK_REPORT_WORKERS 必须为 1 至 16 之间的整数")
