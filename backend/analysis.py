"""Python 与 Pi Agent 的 JSON 边界。

只传递固定的指标目录和事件证据；规则、数据库写入、审批和下发仍由 Python 负责。
复用入口为 provider.select() 和 provider.explain_batch()，两者失败均抛出 AnalysisError。
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
import shutil
import re
import subprocess
import sys
import signal
import time
from typing import Any, NotRequired, TypedDict, cast

from .analysis_errors import AnalysisError, host_error_info, log_phase, safe_message
from .llm_gate import llm_slot, operation_lane


JsonObject = dict[str, Any]
ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agent"
RUNNER_PATH = AGENT_DIR / "dist" / "runner.js"
PROCESS_CLEANUP_SECONDS = 10
DIAGNOSTIC_MAX_EVENTS = 1000
DIAGNOSTIC_MAX_BYTES = 1024 * 1024
logger = logging.getLogger(__name__)
DIAGNOSTIC_FIELDS = ("runtime", "truncated", "summary_stats", "batch_summaries", "prompt_version")


def task_budget_ms(setting: str = "RISK_PI_BATCH_TIMEOUT_MS", default: str = "360000") -> int:
    """Python与TS使用同一整批期限；额外10秒仅留给MCP退出清理。"""
    try:
        budget = int(os.getenv(setting, default))
    except ValueError as exc:
        raise AnalysisError(f"{setting}必须是整数") from exc
    if not 1 <= budget <= 600000:
        raise AnalysisError(f"{setting}必须在1至600000之间")
    return budget


class IndicatorDefinition(TypedDict):
    """稳定指标 ID 与展示口径；可直接使用指标目录 API 的结果。"""

    id: str
    name: str
    unit: NotRequired[str]
    frequency: NotRequired[str]
    description: NotRequired[str]


class IndicatorSelection(TypedDict):
    """辅助指标选择结果；indicator_ids 同时包含全部必查指标。"""

    mode: str
    topic: str
    indicator_ids: list[str]
    reasons: list[str]
    limitations: list[str]
    runtime: JsonObject
    trace: list[JsonObject]


class AnalysisCase(TypedDict):
    """一条待分析事件；证据沿用规则检测生成的完整字段，不重新计算数值。"""

    case_key: str
    evidence: list[JsonObject]


class CaseAnalysis(TypedDict):
    """按事件保存的事实、待核查解释、建议及执行轨迹。"""

    mode: str
    facts: list[str]
    hypotheses: list[str]
    checks: list[str]
    limitations: list[str]
    evidence_references: JsonObject
    runtime: JsonObject
    trace: list[JsonObject]


def _validate_diagnostics(value: Any) -> JsonObject:
    """只验证跨进程诊断的结构与持久化上限；脱敏和有标记的截断由Node完成。"""
    if not isinstance(value, dict) or not isinstance(value.get("trace"), list):
        raise AnalysisError("Pi Agent诊断格式错误：trace必须为数组。")
    if len(value["trace"]) > DIAGNOSTIC_MAX_EVENTS or any(not isinstance(item, dict) for item in value["trace"]):
        raise AnalysisError("Pi Agent诊断格式错误：trace必须为不超过1000条的对象数组。")
    if "runtime" in value and not isinstance(value["runtime"], dict):
        raise AnalysisError("Pi Agent诊断格式错误：runtime必须为对象。")
    if "truncated" in value and not isinstance(value["truncated"], bool):
        raise AnalysisError("Pi Agent诊断格式错误：truncated必须为布尔值。")
    if "summary_stats" in value and not isinstance(value["summary_stats"], dict):
        raise AnalysisError("Pi Agent诊断格式错误：summary_stats必须为对象。")
    if "batch_summaries" in value and (not isinstance(value["batch_summaries"], list) or any(
            not isinstance(item, dict) or not isinstance(item.get("batch_id"), str)
            or item.get("status") not in ("ok", "failed", "timeout", "not_started")
            for item in value["batch_summaries"])):
        raise AnalysisError("Pi Agent诊断格式错误：batch_summaries须为有效批次摘要数组。")
    if "prompt_version" in value and (not isinstance(value["prompt_version"], str)
                                       or not re.fullmatch(r"v2\+[0-9a-f]{8}", value["prompt_version"])):
        raise AnalysisError("Pi Agent诊断格式错误：prompt_version指纹无效。")
    try:
        size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise AnalysisError("Pi Agent诊断格式错误：内容不是有效JSON。") from exc
    if size > DIAGNOSTIC_MAX_BYTES:
        raise AnalysisError("Pi Agent诊断超过1MiB上限，Node未按协议截断。")
    return value


def result_diagnostics(result: JsonObject) -> JsonObject | None:
    """提取已完成Agent调用的轨迹，使后续业务校验失败仍可复核模型与工具调用。"""
    if not any(key in result for key in ("trace", *DIAGNOSTIC_FIELDS)):
        return None
    diagnostics = {"trace": result.get("trace", [])}
    for key in DIAGNOSTIC_FIELDS:
        if key in result:
            diagnostics[key] = result[key]
    return _validate_diagnostics(diagnostics)


def _node_error_info(error: Any, phase: str) -> JsonObject:
    """兼容旧版字符串及二字段错误；新包络仅接收协议内的六个扁平字段。"""
    if isinstance(error, str):
        return host_error_info("AGENT_ERROR", error, phase)
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        raise AnalysisError("Pi Agent错误格式错误：缺少错误消息。")
    info = host_error_info("AGENT_ERROR", error["message"], phase)
    for key in ("code", "phase", "batch_id"):
        if error.get(key) is not None:
            if not isinstance(error[key], str):
                raise AnalysisError(f"Pi Agent错误格式错误：{key}必须为字符串。")
            info[key] = safe_message(error[key])
    status, orgs = error.get("http_status"), error.get("org_ids", [])
    if status is not None and (type(status) is not int or not 100 <= status <= 599):
        raise AnalysisError("Pi Agent错误格式错误：http_status无效。")
    if not isinstance(orgs, list) or any(not isinstance(org, str) for org in orgs):
        raise AnalysisError("Pi Agent错误格式错误：org_ids必须为字符串数组。")
    return {**info, "http_status": status, "org_ids": [safe_message(org) for org in orgs]}


def _letter_diagnostics(diagnostics: JsonObject | None) -> JsonObject | None:
    """报告生成成功和打回均沿用 Pi 已脱敏的轨迹，并统一展示模式与截断标记。"""
    if diagnostics is None:
        return None
    result = dict(diagnostics)
    runtime = result.get("runtime", {})
    if runtime.get("mode") in {"model", "demo"}:
        result.setdefault("mode", "pi-" + runtime["mode"])
    if runtime.get("trace_truncated"):
        result["truncated"] = True
    return result


class ProcessCleanupError(AnalysisError):
    """未确认后代进程停止；上层不得据此清除活动容器标志。"""


def _run_id(payload):
    return payload.get("run_id") or payload.get("brief", {}).get("run_id") or payload.get("context", {}).get("run_id")


@contextmanager
def _owned_node_tree(process: subprocess.Popen):
    """发送任务前建立进程树所有权；Node先退出时也回收其MCP后代，避免marker迟到写入。"""
    job = kernel = None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", IoCounters),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        job = kernel.CreateJobObjectW(None, None)
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        attached = job and kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) and kernel.AssignProcessToJobObject(job, process._handle)
        if not attached:
            if job:
                kernel.CloseHandle(job)
            process.kill()
            process.wait()
            raise AnalysisError("无法建立可回收的Node进程树，未发送分析任务。")

    stopped = False

    def stop():
        nonlocal stopped
        if stopped:
            return
        stopped = True
        if os.name == "nt":
            try:
                if not kernel.TerminateJobObject(job, 1):
                    raise ProcessCleanupError("无法终止Node任务进程树，请检查宿主进程。")
                deadline = time.monotonic() + 3
                while True:
                    accounting = Accounting()
                    if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                        raise ProcessCleanupError("无法确认Node任务进程树已回收。")
                    if accounting.active == 0:
                        break
                    if time.monotonic() >= deadline:
                        raise ProcessCleanupError("Node任务进程树回收超时。")
                    time.sleep(0.02)
            finally:
                kernel.CloseHandle(job)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            except OSError as exc:
                raise ProcessCleanupError("无法终止Node任务进程组。") from exc
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired as exc:
                raise ProcessCleanupError("Node任务主进程尚未退出。") from exc
            deadline = time.monotonic() + 3
            while True:
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    break
                if time.monotonic() >= deadline:
                    raise ProcessCleanupError("Node任务进程组尚未确认退出。")
                time.sleep(0.02)

    try:
        yield stop
    finally:
        stop()


class PiAnalysisProvider:
    """通过短生命周期 Node 进程调用 Pi，实例自身不保存会话或业务状态。"""

    version = "pi-1.4.0-risk-mcp-trace-3"

    @property
    def mode(self) -> str:
        """返回展示模式；非法配置由 Node 统一拒绝，不自动降级。"""
        return "pi-" + os.getenv("RISK_PI_MODE", "demo")

    @property
    def cache_identity(self) -> dict[str, str]:
        """参与运行去重，使模式、模型或端点变化后重新分析；不包含 API 密钥。"""
        return {
            "mode": self.mode,
            "version": self.version,
            "provider": os.getenv("RISK_PI_PROVIDER", ""),
            "model": os.getenv("RISK_PI_MODEL", ""),
            "thinking_level": os.getenv("RISK_PI_THINKING_LEVEL", "auto"),
            "base_url": os.getenv("RISK_PI_BASE_URL", ""),
            "codemode": os.getenv("RISK_CODEMODE", "0"),
        }

    def _request(self, payload: JsonObject, budget_ms: int | None = None, *, on_timing=None) -> JsonObject:
        budget_ms = task_budget_ms() if budget_ms is None else budget_ms
        with llm_slot(payload.get("operation"), budget_ms, run_id=_run_id(payload), on_timing=on_timing,
                      include_admission=payload.get("operation") == "synthesize_risks") as remaining_ms:
            return self._run_request(payload, remaining_ms)

    def _run_request(self, payload: JsonObject, budget_ms: int) -> JsonObject:
        """记录进程调用起止；日志只携带定位字段，stderr 始终留在进程边界内。"""
        op = payload.get("operation")
        run_id, lane = _run_id(payload), operation_lane(op)
        phase = "synthesize" if op == "synthesize_risks" else op
        started = time.monotonic_ns()
        log_phase(logger, run_id, phase, op, lane, "started", 0)
        try:
            result = self._exchange(payload, budget_ms, phase)
        except AnalysisError as exc:
            if exc.error_info is None:
                exc.error_info = host_error_info("AGENT_ERROR", str(exc), phase)
            code = exc.error_info["code"]
            log_phase(logger, run_id, phase, op, lane, "timeout" if code == "PROCESS_TIMEOUT" else "failed",
                      (time.monotonic_ns() - started) // 1_000_000, code)
            raise
        log_phase(logger, run_id, phase, op, lane, "exited", (time.monotonic_ns() - started) // 1_000_000)
        return result

    def _exchange(self, payload: JsonObject, budget_ms: int, phase: str) -> JsonObject:
        """一次进程交换一个 JSON 请求/结果；失败保留根因并向上抛出。"""
        node = shutil.which("node")
        if not node or not RUNNER_PATH.is_file():
            raise AnalysisError(
                "Pi Agent 未安装：需要 Node.js 22.19+，"
                "请在 agent 目录执行 npm ci --ignore-scripts 和 npm run build。"
            )
        payload = {**payload, "budget_ms": budget_ms}
        env = {**os.environ, "RISK_PYTHON_EXECUTABLE": sys.executable,
               "RISK_PROJECT_ROOT": str(ROOT), "RISK_PI_BATCH_TIMEOUT_MS": str(budget_ms)}
        if payload.get("operation") == "draft_risk_letter" and "RISK_DATABASE_URL" not in env:
            # QuickBI 的本地归档与合成库使用不同默认地址；只传归档库连接给只读 MCP。
            from .models import DATABASE_URL
            env["RISK_DATABASE_URL"] = DATABASE_URL
        # Pi 只接收已取回的业务证据；内网签名和会话凭据留在取数进程。
        for key in ("QB_ACCESS_ID", "QB_ACCESS_SECRET", "QB_COOKIE", "QB_CSRF_TOKEN", "QB_ACCESS_TICKET"):
            env.pop(key, None)
        try:
            with subprocess.Popen(
                [node, str(RUNNER_PATH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", cwd=AGENT_DIR, env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            ) as process:
                def stop_standard_tree():
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                # 只有explore可启动代码容器；原指标选择/事件分析保持原有进程契约。
                ownership = _owned_node_tree(process) if payload.get("operation") == "explore" else nullcontext(stop_standard_tree)
                with ownership as stop_tree:
                    try:
                        stdout, stderr = process.communicate(json.dumps(payload, ensure_ascii=False),
                                                             timeout=budget_ms / 1000 + PROCESS_CLEANUP_SECONDS)
                    except subprocess.TimeoutExpired as exc:
                        stop_tree()
                        process.communicate()
                        message = "Pi任务预算及退出余量已耗尽，本次进程树已终止；可显式重试失败任务。"
                        raise AnalysisError(message, error_info=host_error_info("PROCESS_TIMEOUT", message, phase)) from exc
                    returncode = process.returncode
        except OSError as exc:
            raise AnalysisError(f"Pi Agent 进程无法启动：{exc.strerror}") from exc

        # stdout 只接受协议结果。stderr 可能含供应商响应，不直接回显给页面。
        try:
            response = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise AnalysisError(
                f"Pi Agent 未返回有效结果（退出码 {returncode}），请检查 agent 依赖及配置。"
            ) from exc
        if returncode or not isinstance(response, dict) or "error" in response:
            error = response.get("error", "执行失败") if isinstance(response, dict) else "返回格式错误"
            info = _node_error_info(error, phase)
            message = "Pi Agent：" + info["message"]
            diagnostics = None
            if isinstance(response, dict) and "diagnostics" in response:
                try:
                    diagnostics = _validate_diagnostics(response["diagnostics"])
                except AnalysisError as exc:
                    raise AnalysisError(f"{message}；{exc}", error_info=info) from exc
            raise AnalysisError(message, diagnostics=diagnostics, error_info=info)
        result_diagnostics(response)
        return response

    def select(
        self,
        topic: str,
        indicators: list[IndicatorDefinition],
        mandatory_ids: list[str],
    ) -> IndicatorSelection:
        """按主题选择目录内指标，保留 mandatory_ids；不改变已启用的监测规则。"""
        selection = self._request({
            "operation": "select",
            "topic": topic,
            "indicators": indicators,
            "mandatory_ids": mandatory_ids,
        })
        allowed = {item["id"] for item in indicators}
        selected = selection.get("indicator_ids")
        if not isinstance(selected, list) or any(not isinstance(item, str) for item in selected):
            raise AnalysisError("Pi Agent 指标选择结果格式错误。", diagnostics=result_diagnostics(selection))
        if not set(selected) <= allowed or not set(mandatory_ids) <= set(selected):
            raise AnalysisError("Pi Agent 返回未知指标或遗漏必查指标，已拒绝本次结果。", diagnostics=result_diagnostics(selection))
        return cast(IndicatorSelection, selection)

    def explain_batch(self, cases: list[AnalysisCase], context: JsonObject) -> dict[str, CaseAnalysis]:
        """批量分析固定证据，按 case_key 返回结果；空批次不启动 Node 进程。"""
        if not cases:
            return {}
        response = self._request({"operation": "explain_batch", "cases": cases, "context": context})
        analyses = response.get("analyses")
        if not isinstance(analyses, dict) or set(analyses) != {case["case_key"] for case in cases}:
            raise AnalysisError("Pi Agent 分析结果未覆盖本批次全部风险事项。")
        for analysis in analyses.values():
            if not isinstance(analysis, dict) or any(
                not isinstance(analysis.get(field), list)
                or any(not isinstance(item, str) for item in analysis[field])
                for field in ("facts", "hypotheses", "checks", "limitations")
            ):
                raise AnalysisError("Pi Agent 分析结果格式错误。")
            result_diagnostics(analysis)
        return cast(dict[str, CaseAnalysis], analyses)

    def follow_up(self, question: str, history: list[JsonObject], context: JsonObject,
                  evidence: list[JsonObject], smartq: JsonObject | None = None) -> JsonObject:
        """接收一次只读补查提议或最终回答。引用必须来自宿主本轮送入的证据。"""
        payload = {"operation": "follow_up", "question": question, "history": history,
                   "context": context, "evidence": evidence}
        if smartq is not None:
            payload["smartq"] = smartq
        result = self._request(payload)
        diagnostics = result_diagnostics(result)
        if not diagnostics or diagnostics.get("runtime", {}).get("mode") not in {"model", "demo"}:
            raise AnalysisError("Pi 追问缺少运行模式。", diagnostics=diagnostics)
        if "smartq_lookup" in result:
            lookup = result["smartq_lookup"]
            limits = {"rewritten_question": 300, "reason": 500, "metric_hint": 300,
                      "target_org": 300, "target_date": 64}
            types = ("single", "total", "diff", "ratio", "rank", "extremum",
                     "detail", "count", "yoy", "mom", "check", "filter", "other")
            if (not smartq or not smartq.get("enabled") or smartq.get("attempted")
                    or not isinstance(lookup, dict) or lookup.get("query_type") not in types
                    or any(not isinstance(lookup.get(key), str) or not lookup[key].strip()
                           or len(lookup[key]) > limit for key, limit in limits.items())):
                raise AnalysisError("Pi 返回了无效的小 Q 补查请求。", diagnostics=diagnostics)
            return {"smartq_lookup": {key: lookup[key].strip() for key in (*limits, "query_type")},
                    "diagnostics": diagnostics}
        answer, ids = result.get("answer"), result.get("evidence_ids")
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 4000:
            raise AnalysisError("Pi 追问未返回有效答复。", diagnostics=diagnostics)
        by_id = {item["id"]: item for item in evidence}
        if isinstance(ids, list) and len(ids) <= 16:
            from .risk_knowledge import lookup_indicator_kb
            for key in ids:
                if (not isinstance(key, str) or not key.startswith("kb:")
                        or not isinstance(result.get("read_knowledge_ids"), list)
                        or key not in result["read_knowledge_ids"]):
                    continue
                name = key[3:]
                cards = lookup_indicator_kb(names=[name], limit=1)["indicators"]
                if cards and cards[0]["name"] == name:
                    by_id[key] = {"id": key, "label": "指标知识库 · " + name, "source": "indicator_knowledge_v1",
                                  "text": json.dumps(cards[0], ensure_ascii=False)}
        if (not isinstance(ids, list) or len(ids) > 16
                or any(not isinstance(key, str) or key not in by_id for key in ids)
                or len(set(ids)) != len(ids)):
            raise AnalysisError("Pi 答复的证据引用无效。", diagnostics=diagnostics)
        return {"answer": answer.strip(), "evidence": [by_id[key] for key in ids], "diagnostics": diagnostics}

    def draft_risk_letter(self, brief: JsonObject) -> JsonObject:
        """使用单次独立 Pi 会话编写报告，不接受未通过宿主复核的工具结果。"""
        from .risk_letter import validate_letter
        try:
            setting = 'RISK_PI_LETTER_TIMEOUT_MS' if 'RISK_PI_LETTER_TIMEOUT_MS' in os.environ else 'RISK_PI_BATCH_TIMEOUT_MS'
            result = self._request({'operation': 'draft_risk_letter', 'brief': brief}, task_budget_ms(setting, '120000'))
        except AnalysisError as exc:
            exc.diagnostics = _letter_diagnostics(exc.diagnostics)
            for event in reversed((exc.diagnostics or {}).get('trace', [])):
                if event.get('tool') == 'submit_risk_letter' and event.get('error'):
                    reason = event['error'].get('message', '')
                    raise AnalysisError(f'{exc}；最近一次提交错误：{reason}', diagnostics=exc.diagnostics) from exc
            raise
        letter = result.get('letter')
        diagnostics = _letter_diagnostics(result_diagnostics(result))
        read_ids = result.get('read_evidence_ids')
        if not isinstance(read_ids, list) or any(not isinstance(ref, str) for ref in read_ids):
            raise AnalysisError('Pi 生成报告时缺少有效的本轮实查证据清单。', diagnostics=diagnostics)
        try:
            validate_letter(brief, letter, read_ids)
        except AnalysisError as exc:
            raise AnalysisError(str(exc), diagnostics=diagnostics) from exc
        mode = (diagnostics or {}).get('runtime', {}).get('mode')
        if mode not in {'model', 'demo'}:
            raise AnalysisError('Pi 生成报告时缺少运行模式。', diagnostics=diagnostics)
        return {'letter': letter, 'diagnostics': diagnostics,
                'read_evidence_ids': read_ids}

    def synthesize_risks(self, knowledge_prompt: str, dimension_ids: list[str],
                         validation_summary: JsonObject, candidates: list[JsonObject], *,
                         knowledge_bundle: JsonObject | None = None, on_timing=None, run_id=None) -> JsonObject:
        """归并结果只能引用该行社本次有效观测；宿主再次核对跨进程结果。"""
        payload = {"operation": "synthesize_risks", "knowledge_prompt": knowledge_prompt,
                   "dimension_ids": dimension_ids, "validation_summary": validation_summary, "candidates": candidates}
        if knowledge_bundle is not None:
            payload["knowledge_bundle"] = knowledge_bundle
        if run_id is not None:
            payload["run_id"] = run_id
        result = self._request(payload, on_timing=on_timing)
        diagnostics = result_diagnostics(result)
        allowed = {c["org_id"]: {e["evidence_id"] for e in c["evidence"]
                                  if e.get("usable", True) and e.get("quality_status") == "valid" and e.get("value") is not None}
                   for c in candidates}
        issues = result.get("issues")
        if not isinstance(issues, list) or not isinstance(result.get("executive_summary"), str):
            raise AnalysisError("Pi 风险归并结果格式错误。", diagnostics=diagnostics)
        for issue in issues:
            if not isinstance(issue, dict) or issue.get("org_id") not in allowed or issue.get("dimension_id") not in dimension_ids:
                raise AnalysisError("Pi 风险归并返回未知机构或风险面。", diagnostics=diagnostics)
            ids = issue.get("evidence_ids")
            if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in allowed[issue["org_id"]] for i in ids):
                raise AnalysisError("Pi 风险归并引用了无效或跨机构证据。", diagnostics=diagnostics)
            if any(not isinstance(issue.get(k), str) or not issue[k].strip() for k in
                   ("aspect", "title", "severity", "cause_analysis", "check_suggestion")):
                raise AnalysisError("Pi 风险归并事项字段不完整。", diagnostics=diagnostics)
        return result

    def explore(self, context: JsonObject) -> JsonObject:
        """整个任务范围的一次代码探索；只返回摘要、引用与执行产物身份。"""
        try:
            budget = int(os.getenv("RISK_CODE_BUDGET_MS", "300000"))
        except ValueError as exc:
            raise AnalysisError("RISK_CODE_BUDGET_MS必须是整数") from exc
        if not 1 <= budget <= 600000:
            raise AnalysisError("RISK_CODE_BUDGET_MS必须在1至600000之间")
        reaped = True
        diagnostics = None
        failure = None
        try:
            result = self._request({"operation": "explore", "context": context}, budget_ms=budget)
            diagnostics = result_diagnostics(result)
            return result
        except ProcessCleanupError:
            reaped = False
            raise
        except AnalysisError as exc:
            diagnostics = exc.diagnostics
            failure = exc
            raise
        finally:
            # _request先回收Node/MCP，再由仍存活的API宿主清理daemon托管的本任务容器。
            from .code_runner import cleanup_task_container
            if reaped:
                cleanup = cleanup_task_container(context["run_id"])
                from .query_budget import reclaim_dead_owners
                reclaim_dead_owners(context["run_id"])
                if not cleanup["removed"]:
                    message = "隔离执行未确认安全结束：" + cleanup["message"]
                    if failure is not None:
                        message = f"{failure}；{message}"
                    raise AnalysisError(message, diagnostics=diagnostics) from failure


provider = PiAnalysisProvider()


def rewrite_letter_selection(*, org_name: str, selected_text: str, instruction: str,
                             surrounding_context: str, evidence: list[JsonObject], knowledge: JsonObject | None = None) -> str:
    """仅向 Pi 提交本行社留存的有效观测和选段上下文，返回可直接替换的正文。"""
    setting = "RISK_PI_LETTER_TIMEOUT_MS" if "RISK_PI_LETTER_TIMEOUT_MS" in os.environ else "RISK_PI_BATCH_TIMEOUT_MS"
    try:
        result = provider._request({
            "operation": "rewrite_letter_selection", "org_name": org_name,
            "selected_text": selected_text, "instruction": instruction,
            "surrounding_context": surrounding_context, "evidence": evidence,
            **({"knowledge": knowledge} if knowledge is not None else {}),
        }, task_budget_ms(setting, "120000"))
    except AnalysisError as exc:
        exc.diagnostics = _letter_diagnostics(exc.diagnostics)
        raise
    diagnostics = _letter_diagnostics(result_diagnostics(result))
    text = result.get("rewritten_text")
    if not isinstance(text, str) or not text.strip() or (diagnostics or {}).get("mode") not in {"pi-demo", "pi-model"}:
        raise AnalysisError("Pi 未返回有效的局部改写正文或运行模式。", diagnostics=diagnostics)
    return text.strip()
