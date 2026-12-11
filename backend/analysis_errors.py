"""模型调度与执行共用的异常；诊断随错误传给 API 层。"""
import logging
import os
import re
from typing import Any


class AnalysisError(RuntimeError):
    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None,
                 error_info: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.error_info = error_info


def safe_message(message: str) -> str:
    """宿主异常可能携带连接凭据，仅对外输出脱敏文本。"""
    for name in ("RISK_PI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "QB_ACCESS_ID",
                 "QB_ACCESS_SECRET", "QB_COOKIE", "QB_CSRF_TOKEN", "QB_ACCESS_TICKET"):
        secret = os.getenv(name)
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)\b(Bearer\s+)[\w./+=-]+", r"\1[REDACTED]", message)
    message = re.sub(r"\bsk-[\w-]+", "[REDACTED]", message)
    return re.sub(r"""(?i)((?:api[_-]?key|password|secret|token)\s*["']?\s*[:=]\s*["']?)[^\s"'&,;]+""",
                  r"\1[REDACTED]", message)


def log_phase(logger, run_id, phase, operation, lane, status, duration_ms=None, error_code=None):
    """日志处理器可直接消费具名字段；普通文本处理器也可按 run_id 检索。"""
    fields = dict(run_id=run_id, phase=phase, operation=operation, lane=lane, status=status,
                  duration_ms=duration_ms, error_code=error_code)
    level = logging.WARNING if status in {"failed", "timeout"} else logging.INFO
    logger.log(level, "run_id=%(run_id)s phase=%(phase)s operation=%(operation)s lane=%(lane)s "
               "status=%(status)s duration_ms=%(duration_ms)s error_code=%(error_code)s",
               fields, extra=fields)


def host_error_info(code: str, message: str, phase: str) -> dict:
    return dict(code=code, message=safe_message(message)[:512], phase=phase, batch_id=None,
                http_status=None, org_ids=[])
