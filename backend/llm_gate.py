"""进程内 Pi 执行槽：车道内 FIFO，快车道优先，不中断已启动的进程。"""
from collections import deque
from contextlib import contextmanager
import logging
import os
from threading import Condition
from time import monotonic_ns

from .analysis_errors import AnalysisError, log_phase, host_error_info


_FAST_OPERATIONS = {"select", "follow_up", "rewrite_letter_selection"}
_TIMEOUT = "当前并发分析请求较多，等待模型执行槽位超时，请稍后重试。"
logger = logging.getLogger(__name__)


def operation_lane(operation):
    return "fast" if operation in _FAST_OPERATIONS else "slow"


def _limit(name, default, minimum, maximum):
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if not minimum <= value <= maximum:
        raise AnalysisError(f"{name}必须是{minimum}至{maximum}之间的整数")
    return value


class _Gate:
    def __init__(self):
        self.condition = Condition()
        self.total, self.reserve, self.slow_limit = 6, 2, 4
        self.active = {"fast": 0, "slow": 0}
        self.queues = {"fast": deque(), "slow": deque()}

    def configure(self, budget_ms):
        total = _limit("RISK_LLM_MAX_CONCURRENCY", 6, 1, 64)
        reserve = _limit("RISK_LLM_FAST_RESERVE", min(2, total - 1), 0, total - 1)
        slow = min(total - reserve, _limit("RISK_LLM_SLOW_MAX_CONCURRENCY", total, 1, total))
        timeout = _limit("RISK_LLM_QUEUE_TIMEOUT_MS", budget_ms, 1, 600000)
        if (total, reserve, slow) != (self.total, self.reserve, self.slow_limit):
            self.total, self.reserve, self.slow_limit = total, reserve, slow
            self.condition.notify_all()
        return min(budget_ms, timeout)

    @contextmanager
    def slot(self, operation, budget_ms, *, on_timing=None, run_id=None, include_admission=False):
        started = monotonic_ns()
        lane = operation_lane(operation)
        ticket = object()
        admitted = False
        log_phase(logger, run_id, "queue", operation, lane, "queued", 0)
        with self.condition:
            deadline = started + self.configure(budget_ms) * 1_000_000
            queue = self.queues[lane]
            queue.append(ticket)
            try:
                while True:
                    now = monotonic_ns()
                    if now >= deadline:
                        break
                    if (queue[0] is ticket and sum(self.active.values()) < self.total
                            and (lane == "fast" or (not self.queues["fast"] and self.active[lane] < self.slow_limit))):
                        self.active[lane] += 1
                        admitted = True
                        break
                    self.condition.wait((deadline - now) / 1_000_000_000)
            finally:
                queue.remove(ticket)
                self.condition.notify_all()
        try:
            queue_ms = (now - started) // 1_000_000
            remaining = max(0, budget_ms - queue_ms)
            if on_timing is not None:
                timing = dict(queue_ms=queue_ms, lane=lane, budget_ms=budget_ms, remaining_ms=remaining)
                if include_admission:
                    timing["admitted"] = admitted
                on_timing(timing)
            if not admitted:
                log_phase(logger, run_id, "queue", operation, lane, "timeout", queue_ms, "QUEUE_TIMEOUT")
                raise AnalysisError(_TIMEOUT, error_info=host_error_info("QUEUE_TIMEOUT", _TIMEOUT, "queue"))
            log_phase(logger, run_id, "queue", operation, lane, "admitted", queue_ms)
            yield remaining
        finally:
            if admitted:
                with self.condition:
                    self.active[lane] -= 1
                    self.condition.notify_all()


_gate = _Gate()
llm_slot = _gate.slot


def get_llm_gate_stats() -> dict:
    """返回最近一次生效的配置与当前计数，不读取或更改请求队列。"""
    with _gate.condition:
        return dict(total_slots=_gate.total, fast_reserve=_gate.reserve, slow_limit=_gate.slow_limit,
                    active_fast=_gate.active["fast"], active_slow=_gate.active["slow"],
                    queued_fast=len(_gate.queues["fast"]), queued_slow=len(_gate.queues["slow"]))


def reset_llm_gate():
    """仅在空闲时恢复初始配置，避免测试清理切断已有请求。"""
    with _gate.condition:
        if any(_gate.active.values()) or any(_gate.queues.values()):
            raise RuntimeError("仅能重置空闲闸门")
        _gate.total, _gate.reserve, _gate.slow_limit = 6, 2, 4
