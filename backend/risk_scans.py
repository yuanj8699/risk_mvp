"""全辖风险扫描：冻结机构和期次，规则初筛后交 Pi 归并并归档原始证据。"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
import socket
from threading import Condition, Lock
from time import monotonic_ns
from weakref import WeakKeyDictionary, ref

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.dialects import postgresql, sqlite

from .analysis import AnalysisError, provider, result_diagnostics
from .analysis_errors import host_error_info, log_phase, safe_message
from . import verification_layer
from .data_fetcher import data_fetcher_name, get_data_fetcher
from .metric_validator import validate_fetched_metrics
from .letter_versions import version_event
from .query_budget import _owner_is_dead
from .run_cleanup import cleanup_failed_runs, delete_analysis_run
from .models import (AnalysisRun, Indicator, Letter, LetterHistory, Organization, RiskCase,
                     SessionLocal, Snapshot, lock_analysis_run, uid)
from .risk_knowledge import (DIMENSIONS, INDICATORS, get_global_rules, get_knowledge_pack, get_knowledge_versions,
                             get_risk_dimensions, load_quickbi_bindings, synthesis_card)
from .risk_letter import evaluate_letter_rules
from .services import ServiceError, freeze_context

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["全辖风险扫描"])


class ScanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot_id: str
    dimension_ids: list[str] | None = None
    focus_note: str = Field(default="", max_length=500)
    client_request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,80}$")
    async_mode: bool = False
    retry: bool = False
    auto_generate_reports: bool = True


class AutoReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retry_failed_only: bool = True


def _auto_report_limit():
    try:
        limit = int(os.getenv("RISK_AUTO_REPORT_MAX", "8"))
    except ValueError:
        limit = -1
    if limit < 0:
        raise HTTPException(422, "RISK_AUTO_REPORT_MAX 必须为非负整数")
    return limit


def _report_worker_limit(dialect: str) -> int:
    raw = os.getenv("RISK_REPORT_WORKERS")
    if raw is None:
        return 2 if dialect == "sqlite" else 4
    try:
        workers = int(raw)
    except ValueError:
        workers = 0
    if not 1 <= workers <= 16:
        raise HTTPException(422, "RISK_REPORT_WORKERS 必须为 1 至 16 之间的整数")
    return workers


def select_auto_report_targets(cases):
    """用报告生成口径统计有效线索；先选底线集中者，再依次降低入选门槛。"""
    limit = _auto_report_limit()
    if not limit:
        return []
    ranked = []
    for case in cases:
        rules = evaluate_letter_rules(case)
        ranked.append(dict(org_id=case.org_id, org_name=case.org_name,
                           p0_count=len(rules["mandatory_p0_clues"]), signal_count=len(rules["scan_signals"])))
    ranked.sort(key=lambda row: (-row["p0_count"], -row["signal_count"], row["org_id"]))
    heavy = [row for row in ranked if row["p0_count"] >= 3]
    if heavy:
        return heavy[:limit]
    floors = [row for row in ranked if row["p0_count"]]
    if floors:
        return floors[:min(5, limit)]
    return [row for row in ranked if row["signal_count"]][:min(3, limit)]


def _store_progress(run, rule, items, started_at=None):
    now = datetime.now(timezone.utc).isoformat()
    completed = sum(i["status"] == "completed" for i in items)
    failed = sum(i["status"] == "failed" for i in items)
    if not items:
        status = "idle"
    elif completed + failed < len(items):
        status = "running"
    else:
        status = "partial" if failed else "completed"
    progress = dict(rule=rule, items=items, total=len(items), completed=completed, failed=failed, status=status,
                    started_at=started_at or (now if items else None), updated_at=now)
    result = run.selection["risk_scan_result"]
    selection = {**run.selection, "risk_scan_result": {**result, "auto_reports": progress}}
    obs = selection.get("observability")
    if obs and items:
        finished = None if status == "running" else (obs["reports_finished_at"] or now)
        selection["observability"] = {**obs, "reports_finished_at": finished}
    if status != "running":
        selection.pop("auto_report_owner", None)
    run.selection = selection
    return progress


def _plan_reports(db, run, targets, *, enabled, retry_failed_only=True):
    """合并实际报告版本，既有定稿不进入重生成队列；失败的重生成仍可补跑。"""
    limit = _auto_report_limit() if enabled else 0
    rule = "未启用自动生成" if not limit else "未命中底线或有效扫描信号"
    if targets:
        if targets[0]["p0_count"] >= 3:
            rule = f"重点高风险行社（≥3项P0底线，上限{limit}家）"
        elif targets[0]["p0_count"]:
            rule = f"重点高风险行社（≥1项P0底线，上限{min(5, limit)}家）"
        else:
            rule = f"重点高风险行社（有效扫描信号，上限{min(3, limit)}家）"
    previous = run.selection["risk_scan_result"].get("auto_reports", {})
    unfinished = {i["org_id"] for i in previous.get("items", []) if i["status"] != "completed"}
    letters = {org: (version, status) for org, version, status in db.execute(
        select(RiskCase.org_id, Letter.revision, Letter.status).join(Letter, Letter.case_id == RiskCase.id)
        .where(RiskCase.run_id == run.id))}
    items, jobs = [], []
    for target in targets:
        org = target["org_id"]
        revision, state = letters.get(org, (None, None))
        regenerate = state == "draft" and (org in unfinished or not retry_failed_only)
        queued = revision is None or regenerate
        items.append(dict(org_id=org, org_name=target["org_name"], p0_count=target["p0_count"],
                          status="queued" if queued else "completed", error=None, revision=revision))
        if queued:
            jobs.append((org, regenerate))
    progress = _store_progress(run, rule, items, None if jobs else previous.get("started_at"))
    if jobs:
        run.selection = {**run.selection, "auto_report_owner": _report_owner(db.get_bind())}
    return progress, jobs


def _lock_scan(db, run_id):
    """在新的短事务内锁住扫描结果，防止多个行社更新同一 JSON 时丢失进度。"""
    run = lock_analysis_run(db, run_id)
    if not run or run.selection.get("kind") != "risk_scan":
        raise HTTPException(404, "风险扫描任务不存在")
    return run


def _mark_report(run, org_id, status, revision=None, error=None):
    progress = run.selection["risk_scan_result"]["auto_reports"]
    items = [{**item, "status": status, "revision": revision, "error": error} if item["org_id"] == org_id
             else item for item in progress["items"]]
    _store_progress(run, progress["rule"], items, progress["started_at"])


_claims_changed = Condition()
_claims = {}
_pool_lock = Lock()
_report_pools = {}
# 每个应用引擎仅保留当前连接池的令牌；dispose 或进程重启后可识别中断的旧批次。
_owner_pools = WeakKeyDictionary()


def _report_owner(bind):
    with _pool_lock:
        entry = _owner_pools.get(bind)
        if entry is None or entry[0]() is not bind.pool:
            entry = ref(bind.pool), uid()
            _owner_pools[bind] = entry
        return {"host": socket.gethostname(), "pid": os.getpid(), "token": entry[1]}


def _batch_is_live(run, progress):
    if progress.get("status") != "running":
        return False
    owner = run.selection.get("auto_report_owner")
    if not owner or owner["host"] != socket.gethostname():
        return True
    if owner["pid"] != os.getpid():
        return not _owner_is_dead(owner["pid"])
    with _pool_lock:
        return any(token == owner["token"] and pool() is bind.pool for bind, (pool, token) in _owner_pools.items())


@contextmanager
def _report_claim(run_id, org_id, *, automatic):
    key = run_id, org_id
    with _claims_changed:
        if not automatic and key in _claims:
            message = "正在自动生成该行社风险报告，请稍候" if _claims[key] else "正在生成该行社风险报告，请稍候"
            raise HTTPException(409, message)
        _claims_changed.wait_for(lambda: key not in _claims)
        _claims[key] = automatic
    try:
        yield
    finally:
        with _claims_changed:
            del _claims[key]
            _claims_changed.notify_all()


class _ReportStorageClosed(Exception):
    """原连接池已释放，后台任务不能重新打开测试库或旧配置的归档。"""


def _report_worker(sessions, bind, pool, run_id, org_id, regenerate):
    """隔离每家行社的失败；库被拆除或任务消失时结束线程内的工作。"""
    def worker_session():
        if bind.pool is not pool:
            raise _ReportStorageClosed()
        return sessions()

    started = monotonic_ns()
    status, error_code = "ok", None
    log_phase(logger, run_id, "report", "auto_report", "slow", "started")
    try:
        with _report_claim(run_id, org_id, automatic=True):
            with worker_session() as db, db.begin():
                _mark_report(_lock_scan(db, run_id), org_id, "running")
            _generate_report(worker_session, run_id, org_id, regenerate, automatic=True)
    except _ReportStorageClosed:
        status = "closed"
        return
    except Exception as exc:
        status, error_code = "failed", type(exc).__name__
        if isinstance(exc, HTTPException) and exc.status_code == 404:
            return
        message = safe_message(str(exc.detail) if isinstance(exc, HTTPException) else str(exc))
        try:
            with worker_session() as db, db.begin():
                _mark_report(_lock_scan(db, run_id), org_id, "failed", error=message)
        except (_ReportStorageClosed, HTTPException, SQLAlchemyError):
            logger.debug("无法写回已失效的扫描任务 %s/%s", run_id, org_id)
    finally:
        log_phase(logger, run_id, "report", "auto_report", "slow", status, (monotonic_ns() - started) // 1_000_000, error_code)


def _enqueue_reports(sessions, bind, pool, run_id, jobs, workers):
    if not jobs:
        return
    with _pool_lock:
        key = (bind.dialect.name, workers)
        if key not in _report_pools:
            _report_pools[key] = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="risk-report")
        for org, regenerate in jobs:
            _report_pools[key].submit(_report_worker, sessions, bind, pool, run_id, org, regenerate)


_scan_pools = {}
_active_scans = {}
_scan_lock = Lock()


def shutdown_auto_reports():
    """应用关闭时等待已提交的行社写回，随后释放数据库和线程池。"""
    with _scan_lock:
        scans = list(_scan_pools.values())
        _scan_pools.clear()
    for pool in scans:
        pool.shutdown(wait=True)
    with _pool_lock:
        pools = list(_report_pools.values())
        _report_pools.clear()
    for pool in pools:
        pool.shutdown(wait=True)


def _public(run, *, detail=True):
    selection = {key: value for key, value in run.selection.items()
                 if key not in {"archive_metadata", "auto_report_owner", "request_digest", "scan_owner", "identity", "summary_stats", "batch_summaries"}}
    diagnostics = selection.get("diagnostics") or {}
    if not detail and "batch_summaries" in diagnostics:
        selection["diagnostics"] = {k: v for k, v in diagnostics.items() if k != "batch_summaries"}
    return {"id": run.id, "status": run.status, "snapshot_id": run.snapshot_id,
            "created_at": run.created_at.isoformat(), "summary": run.summary,
            "selection": selection, "observability": selection.get("observability"),
            "error_info": selection.get("error_info"),
            "summary_stats": run.selection.get("summary_stats", diagnostics.get("summary_stats")),
            **({"batch_summaries": run.selection.get("batch_summaries", diagnostics.get("batch_summaries"))} if detail else {}),
            "letter_failures": {}, **(run.selection.get("risk_scan_result") or {})}


def _run(db, run_id):
    run = db.get(AnalysisRun, run_id)
    if not run or run.selection.get("kind") != "risk_scan":
        raise HTTPException(404, "风险扫描任务不存在")
    return run


def fetched_from_scan_archive(db, run):
    """还原本次扫描的取数包；用快照身份划分当期与历史，不能用历史填补当期缺数。"""
    result = run.selection["risk_scan_result"]
    validation = result["validation_summary"]
    context = run.selection["task_context"]
    metadata = run.selection.get("archive_metadata", {})
    catalog = {item["indicator_id"]: item for item in metadata.get("indicators", [])}
    organizations, latest, history = [], [], []
    cases = db.scalars(select(RiskCase).where(RiskCase.run_id == run.id).order_by(RiskCase.org_id))
    for case in cases:
        organizations.append({"org_id": case.org_id, "org_name": case.org_name, "region_name": case.region_name})
        for row in case.evidence:
            if row["org_id"] != case.org_id:
                raise ServiceError("SOURCE_ERROR", "归档观测所属行社与风险事项不一致")
            key = row["indicator_id"]
            if key not in catalog:
                # 早期扫描未单存来源目录，从已归档的指标和知识映射恢复。
                definition = result.get("knowledge_mapping", {}).get(key, {})
                catalog[key] = {"indicator_id": key, "indicator_name": row["indicator_name"],
                                "unit": row["unit"], "frequency": row.get("frequency") or definition.get("frequency")}
            if row["snapshot_id"] == run.snapshot_id:
                latest.append(row)
            if row["data_date"] <= context["as_of"]:
                history.append(row)
    if {o["org_id"] for o in organizations} != set(context["org_scope"]):
        raise ServiceError("SOURCE_ERROR", "扫描归档行社与冻结的可见范围不一致")

    # 旧归档中，全辖源表合计及其期次仍可由原扫描的体检结果复用。
    totals = metadata.get("source_totals")
    if totals is None:
        totals = {}
        for detail in validation["accounting_details"]:
            key = detail["indicator_id"]
            if key not in catalog:
                definition = result.get("knowledge_mapping", {}).get(key, {})
                catalog[key] = {"indicator_id": key, "indicator_name": detail["indicator_name"],
                                "unit": detail.get("unit") or definition.get("unit"),
                                "frequency": definition.get("frequency")}
            if "source_province_total" in detail:
                totals[key] = {"province": {"value": detail["source_province_total"], "usable": True,
                               "unit": detail["unit"], "data_date": detail["source_total_date"]}, "regions": {}}
            for region, value in detail.get("source_region_totals", {}).items():
                totals.setdefault(key, {"province": None, "regions": {}})["regions"][region] = {
                    "value": value, "usable": True, "unit": detail["unit"], "data_date": context["as_of"]}
    return {"snapshot_id": run.snapshot_id, "as_of": context["as_of"], "source": context["source"],
            "organizations": organizations, "indicators": list(catalog.values()), "latest": latest, "history": history,
            "missing": validation["missing_observations"], "missing_source": validation["missing_source"],
            "source_totals": totals, "visibility": validation["visibility"]}


LETTER_ALLOWED_OPERATORS = frozenset({"consecutive_trend", "benchmark_deviation"})


def run_letter_verified_operator(db, run, case, operator, params, focus_current_org=True):
    """按完整归档核验多期趋势或全辖对标，默认只展示本行社明细。"""
    from .risk_letter import add_verified_formal_displays

    if case.run_id != run.id:
        raise ServiceError("SCOPE_VIOLATION", "风险事项不属于本次扫描")
    if operator not in LETTER_ALLOWED_OPERATORS:
        raise ServiceError("INVALID_ARGUMENT", "单家行社正式风险报告仅开放 consecutive_trend（多期趋势）与 benchmark_deviation（全辖对标）两类核验算子；全辖宏观或筛查类算子不用于单家公文。")
    if params.get("org_ids") is not None:
        raise ServiceError("INVALID_ARGUMENT", "报告核验固定使用扫描全体行社，请移除 org_ids，通过 focus_current_org 聚焦结果")
    fetched = fetched_from_scan_archive(db, run)
    result = verification_layer.run_verified_operator(
        fetched, INDICATORS, operator, params, validation=run.selection["risk_scan_result"]["validation_summary"])
    add_verified_formal_displays(result, fetched["indicators"])
    if not focus_current_org:
        return result
    own = {row["evidence_id"] for row in case.evidence}
    result["evidence_ids"] = [ref for ref in result["evidence_ids"] if ref in own]
    result["rows"] = [row for row in result["rows"] if row["org_id"] == case.org_id]
    return result


@router.get("/risk-dimensions")
def dimensions():
    with SessionLocal() as db:
        return scan_dimensions(db.scalars(select(Indicator.id)))


@router.delete("/risk-scans/{run_id}")
def delete_scan(run_id: str):
    with SessionLocal.begin() as db:
        return delete_analysis_run(db, run_id, expected_kind="risk_scan")


@router.post("/risk-scans/cleanup-failed")
def cleanup_failed():
    return cleanup_failed_runs(SessionLocal)


def scan_dimensions(local_ids):
    if data_fetcher_name() != "quickbi":
        return get_risk_dimensions(local_ids)
    try:
        return get_risk_dimensions(load_quickbi_bindings())
    except (ValueError, OSError) as exc:
        raise HTTPException(422, f"QuickBI 指标字典配置无效：{exc}") from exc


def _insert_archive_rows(db, model, rows):
    """同日并行任务可以共享本地目录与日期外键，不能覆盖已有归档。"""
    insert = sqlite.insert if db.get_bind().dialect.name == "sqlite" else postgresql.insert
    db.execute(insert(model).values(rows).on_conflict_do_nothing(index_elements=[model.id]))


def _quickbi_snapshot(db, requested):
    snapshot = db.get(Snapshot, requested)
    if snapshot and snapshot.status == "ready":
        day = snapshot.data_date
    else:
        try:
            day = date.fromisoformat(requested)
        except ValueError:
            raise HTTPException(422, "请选择有效的 QuickBI 业务日期") from None
    ident = f"quickbi:{day.isoformat()}"
    _insert_archive_rows(db, Snapshot, [dict(id=ident, data_date=day, name=f"QuickBI {day}",
                                             source="quickbi", is_demo=False, status="ready")])
    return db.get(Snapshot, ident)


def _archive_visible_orgs(db, directory, organizations):
    """给本次可见行社及其上级登记归档外键，保持内网实际机构号。"""
    members = {o["org_id"] for o in organizations}
    regions = {directory[org]["parent_id"] for org in members}
    for level, ids in ((1, {"999999"}), (2, regions), (3, members)):
        if ids:
            rows = [dict(id=code, code=code, name=directory[code]["org_name"], level=level,
                         parent_id=directory[code]["parent_id"],
                         region_id=directory[code]["parent_id"] if level == 3 else None) for code in sorted(ids)]
            _insert_archive_rows(db, Organization, rows)


def _matches(row, rule):
    if not row.get("usable") or row.get("value") is None:
        return False
    kind, op = rule.get("type"), rule.get("op")
    if kind == "rank":
        return (row.get("population") == 82 and row.get("rank_scope") == "province_societies"
                and row.get("rank") is not None and row["rank"] >= rule["value"])
    value = Decimal(str(row["value"]))
    target = Decimal(str(rule.get("value", 0)))
    return {">": lambda: value > target, "<": lambda: value < target,
            ">=": lambda: value >= target, "!=": lambda: value != target}.get(op, lambda: False)()


def screen(fetched, definitions, dimension_ids, validation):
    """只对可用的当期真实值执行参考条件，按行社和风险方面组织信号。"""
    by_org = defaultdict(list)
    latest = defaultdict(dict)
    bad = {(r["org_id"], r["indicator_id"]) for r in validation["unit_mismatches"]}
    for row in fetched["latest"]:
        if (row["org_id"], row["indicator_id"]) in bad:
            row = {**row, "usable": False, "issue": "业务定义与来源单位不一致"}
        by_org[row["org_id"]].append(row)
        latest[row["org_id"]][row["indicator_id"]] = row
    history = defaultdict(list)
    current_ids = {row["evidence_id"] for row in fetched["latest"]}
    for row in fetched["history"]:
        if row["evidence_id"] not in current_ids:
            history[row["org_id"]].append(row)
    candidates = []
    for org in fetched["organizations"]:
        org_id = org["org_id"]
        signals = []
        for row in by_org[org_id]:
            definition = definitions.get(row["indicator_id"], {})
            for dimension in set(definition.get("dimensions", [])) & set(dimension_ids):
                role = definition.get("dimension_roles", {}).get(dimension, definition.get("role"))
                if role != "direct_judge":
                    continue
                for rule in definition.get("reference_rules", []):
                    if _matches(row, rule):
                        signals.append({"evidence_id": row["evidence_id"], "indicator_id": row["indicator_id"],
                                        "dimension_id": dimension, "aspect": definition.get("aspect", "风险变化"),
                                        "role": role, "reason": rule["label"]})
        # 两个现成增量都为正才提示双升，分别保留原始证据。
        a, b = latest[org_id].get("TEST_METRIC_024"), latest[org_id].get("TEST_METRIC_028")
        if "credit_risk" in dimension_ids and a and b and all(r.get("usable") and r.get("value") is not None and Decimal(r["value"]) > 0 for r in (a, b)):
            for row in (a, b):
                signals.append({"evidence_id": row["evidence_id"], "indicator_id": row["indicator_id"],
                                "dimension_id": "credit_risk", "aspect": definitions[row["indicator_id"]]["aspect"],
                                "role": "direct_judge", "reason": "不良余额和不良率增量均为正（内置参考筛查口径）"})
        if signals:
            # 候选包携带触发指标和关联背景的代表期次；完整观测另存档。
            recent = defaultdict(list)
            for row in history[org_id]:
                if row.get("usable") and (org_id, row["indicator_id"]) not in bad:
                    recent[row["indicator_id"]].append(row)
            triggered = {s["evidence_id"] for s in signals}
            trigger_metrics = {s["indicator_id"] for s in signals}
            current = [r for r in by_org[org_id] if r.get("usable")]
            evidence = [r for r in current if r["evidence_id"] in triggered]
            related = [r for r in current if r["evidence_id"] not in triggered and
                       any(definitions.get(r["indicator_id"], {}).get("dimension_roles", {}).get(d) in
                           {"explain_change", "context", "impact"} for d in dimension_ids)]
            evidence += [{**r, "role": "context"} for r in related[:10]]
            for metric in trigger_metrics:
                evidence += sorted(recent[metric], key=lambda x: x["data_date"], reverse=True)[:2]
            evidence = list({r["evidence_id"]: r for r in evidence}.values())
            candidates.append({**org, "signals": signals, "evidence": evidence})
    return candidates, by_org, history


def synthesis_knowledge_bundle(selected, mapping, candidates, topic=""):
    """构造候选指标到知识卡的索引；Node 在实际切批时按本批证据选卡。"""
    involved = {row.get("indicator_id") for candidate in candidates
                for row in (*candidate["signals"], *candidate["evidence"])}
    cards = {}
    for key, item in mapping.items():
        if key in involved and item["source_status"] == "available" and set(selected).intersection(item["dimensions"]):
            card = synthesis_card(item["kb_name"])
            if card:
                cards[key] = card
    return {"global_rules": get_global_rules(), "focus_note": topic, "cards_by_indicator": cards}


def synthesis_knowledge_prompt(selected, mapping, candidates, topic=""):
    """归并只传本次可执行的指标配置，以及命中或参与核心直判的知识卡。"""
    pack = get_knowledge_pack(selected)
    bound = [item for item in mapping.values() if item["source_status"] == "available"]
    triggered = {signal.get("indicator_id") for candidate in candidates for signal in candidate["signals"]}
    card_names = {item["kb_name"] for item in bound if item["indicator_id"] in triggered or (
        item["reference_rules"] and any(item["dimension_roles"].get(dim) == "direct_judge" for dim in selected))}
    config_fields = ("indicator_id", "name", "metric_kind", "aspect", "reference_rules")
    card_fields = ("name", "aliases", "availability", "calculation", "bank_calculation", "risk_and_transmission",
                   "core_standards", "scope_boundaries")
    payload = {"dimensions": pack["dimensions"], "global_rules": pack["global_rules"],
               "instructions": pack["instructions"],
               "indicators": [{**{key: item[key] for key in config_fields},
                               "dimension_roles": {dim: role for dim, role in item["dimension_roles"].items()
                                                   if dim in selected}} for item in bound],
               "kb_cards": [{key: card[key] for key in card_fields if key in card}
                            for card in pack["kb_cards"] if card["name"] in card_names]}
    if topic:
        payload["focus_note"] = topic
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@router.post("/risk-scans", name="create_scan")
def create_scan_http(data: ScanInput, response: Response):
    result = create_scan(data)
    if data.async_mode and result["status"] == "running":
        response.status_code = 202
    return result


def _check_request(run, digest):
    if digest and run.selection.get("request_digest") != digest:
        raise HTTPException(409, "重复提交键与原扫描参数不一致，请使用新的提交键")



def create_scan(data: ScanInput, identity: dict | None = None):
    """内部调用可传入可信身份；本地扫描只在相同身份下复用。"""
    started = monotonic_ns()
    topic = " ".join(data.focus_note.split())
    digest = None
    with SessionLocal() as db:
        run = None
        if data.client_request_id is not None:
            key = hashlib.sha256(json.dumps(["risk_scan_request", identity or {}, data.client_request_id],
                                            sort_keys=True).encode()).hexdigest()
            dimensions = sorted(data.dimension_ids) if data.dimension_ids is not None else None
            digest = hashlib.sha256(json.dumps([data.snapshot_id, dimensions, topic, data.auto_generate_reports],
                                               ensure_ascii=False).encode()).hexdigest()
            run = db.scalar(select(AnalysisRun).where(AnalysisRun.run_key == key))
            if run:
                _check_request(run, digest)
                if run.status != "failed" or not data.retry:
                    return _public(run)
        observability = {"started_at": datetime.now(timezone.utc).isoformat(), "scan_visible_at": None,
                         "reports_finished_at": None, "current_stage": "fetch", "stages": {},
                         "versions": {**get_knowledge_versions(), "prompt_version": None}}
        if data.auto_generate_reports:
            _auto_report_limit()
        external = data_fetcher_name() == "quickbi"
        try:
            fetcher = get_data_fetcher(identity=identity) if identity else get_data_fetcher()
        except (ValueError, OSError) as exc:
            raise HTTPException(422, f"取数器配置错误：{safe_message(str(exc))}") from exc
        workers = _report_worker_limit(db.get_bind().dialect.name) if data.auto_generate_reports else None
        snapshot = _quickbi_snapshot(db, data.snapshot_id) if external else db.get(Snapshot, data.snapshot_id)
        if not snapshot or snapshot.status != "ready":
            raise HTTPException(422, "请选择可用快照")
        scope = ([org["org_id"] for org in fetcher.organizations] if external else
                 sorted(db.scalars(select(Organization.id).where(Organization.level == 3))))
        if not external and len(scope) != 82:
            raise HTTPException(422, "风险扫描要求机构目录包含全部82家三级行社")
        available = set(fetcher.bindings) if external else set(db.scalars(select(Indicator.id)))
        hints = get_risk_dimensions(available)
        selected = data.dimension_ids if data.dimension_ids is not None else [d["id"] for d in hints if d["executable"]]
        if not selected or len(selected) != len(set(selected)) or any(key not in DIMENSIONS for key in selected):
            raise HTTPException(422, "请选择有效且不重复的风险面")
        selected = sorted(selected)
        identity_fields = {"identity": identity} if identity else {}
        if digest is None:
            if external:
                # 无提交键时，QuickBI 同一业务日期允许重新取证。
                key = uid()
            else:
                key = hashlib.sha256(json.dumps({"kind": "risk_scan_v1", "snapshot": snapshot.id, "dimensions": selected,
                                                 "topic": topic, "scope": scope, "agent": provider.cache_identity,
                                                 "knowledge": get_knowledge_pack(selected), **identity_fields},
                                                sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            run = db.scalar(select(AnalysisRun).where(AnalysisRun.run_key == key))
            if run and (run.status != "failed" or not data.retry):
                return _public(run)
        if run:
            claim = db.execute(update(AnalysisRun).where(AnalysisRun.id == run.id, AnalysisRun.status == "failed").values(status="running"))
            if claim.rowcount != 1:
                db.rollback()
                db.refresh(run)
                return _public(run)
            context = run.selection["task_context"]
            selection = dict(run.selection)
            for field in ("error_type", "error_info", "diagnostics"):
                selection.pop(field, None)
            run.selection = {**selection, "error": None, "attempt": selection.get("attempt", 1) + 1}
        else:
            run_id = uid()
            context = freeze_context(db, run_id, snapshot, topic, [], scope)
            if external:
                context["history_dates"] = [day.isoformat() for day in db.scalars(select(Snapshot.data_date)
                    .where(Snapshot.id.in_(context["history_snapshot_ids"])).distinct().order_by(Snapshot.data_date))]
                # 只有源表返回的机构才是本次已确认的权限范围。
                context["org_scope"] = []
            run = AnalysisRun(id=run_id, run_key=key, snapshot_id=snapshot.id, status="running", summary={},
                              rule_snapshot=[], selection={"kind": "risk_scan", "task_context": context,
                              "dimension_ids": selected, "focus_note": topic, "attempt": 1, "mode": provider.mode,
                              **identity_fields})
            db.add(run)
        run.selection = {**run.selection, "observability": observability,
                         "request_digest": digest, "scan_owner": {"host": socket.gethostname(), "pid": os.getpid()}}
        run_id = run.id
        with _scan_lock:
            _active_scans[run_id] = started
        try:
            db.commit()
        except SQLAlchemyError as exc:
            _release_scan(run_id, started)
            if not isinstance(exc, IntegrityError):
                raise
            db.rollback()
            winner = db.scalar(select(AnalysisRun).where(AnalysisRun.run_key == key))
            if winner:
                _check_request(winner, digest)
                return _public(winner)
            raise
        dialect = db.get_bind().dialect.name
        args = (run_id, started, snapshot, data, observability, external, fetcher, workers,
                scope, available, hints, selected, topic, context)
        accepted = deepcopy(_public(run)) if data.async_mode else None
    if data.async_mode:
        with _scan_lock:
            if dialect not in _scan_pools:
                _scan_pools[dialect] = ThreadPoolExecutor(max_workers=2 if dialect == "sqlite" else 4,
                                                          thread_name_prefix="risk-scan")
            _scan_pools[dialect].submit(_run_claimed_scan, *args)
            return accepted
    return _run_claimed_scan(*args)


def _release_scan(run_id, started):
    with _scan_lock:
        if _active_scans.get(run_id) == started:
            del _active_scans[run_id]


def _run_claimed_scan(run_id, started, *args):
    try:
        return _execute_scan(run_id, started, *args)
    finally:
        _release_scan(run_id, started)


def _execute_scan(run_id, started, snapshot, data, observability, external, fetcher, workers,
                  scope, available, hints, selected, topic, context):
    """执行已认领的扫描，阶段完成后以短事务发布进度。"""
    demo = snapshot.is_demo
    diagnostics = None
    stages = observability["stages"]
    phase = "fetch"
    boundary_ms = 0

    def elapsed_ms():
        return (monotonic_ns() - started) // 1_000_000

    def publish_stage():
        observability["current_stage"] = phase
        with SessionLocal() as db:
            run = _run(db, run_id)
            run.selection = {**run.selection, "observability": observability}
            db.commit()

    def end_stage(next_phase):
        nonlocal phase, boundary_ms
        end = elapsed_ms()
        stages[phase] = {"status": "ok", "ms": end - boundary_ms}
        log_phase(logger, run_id, phase, "create_scan", None, "ok", end - boundary_ms)
        phase, boundary_ms = next_phase, end
        publish_stage()

    def on_timing(timing):
        # 闸门在释放锁后回传实测等待；入队前的准备时间归入 validate。
        nonlocal phase, boundary_ms
        end = elapsed_ms()
        stages["validate"]["ms"] += end - boundary_ms - timing["queue_ms"]
        stages["queue"] = {"status": "ok", "ms": timing["queue_ms"],
                           **{key: timing[key] for key in ("lane", "budget_ms", "remaining_ms")}}
        if timing.get("admitted") is False:
            return
        phase, boundary_ms = "synthesize", end
        publish_stage()

    try:
        mapping = {k: v for k, v in INDICATORS.items() if set(v.get("dimensions", [])) & set(selected)
                   and (not v.get("optional_demo_indicator") or k in available)}
        fetched = fetcher.fetch({**context, "org_scope": scope}, mapping.keys())
        end_stage("validate")
        if external:
            context = {**context, "org_scope": [org["org_id"] for org in fetched["organizations"]]}
        mapping = {key: {**item, "source_status": "available" if key in available else "missing_source"}
                   for key, item in mapping.items()}
        validation = validate_fetched_metrics(fetched, mapping)
        candidates, by_org, history = screen(fetched, mapping, selected, validation)
        prompt = synthesis_knowledge_prompt(selected, mapping, candidates, topic)
        bundle = synthesis_knowledge_bundle(selected, mapping, candidates, topic)
        model_validation = {key: validation[key] for key in ("total_org_count", "covered_org_count",
                            "available_indicator_count", "missing_source", "missing_count", "stale_count",
                            "unit_mismatch_count", "reminders")}
        if external:
            model_validation["visibility"] = fetched["visibility"]
        end_stage("queue")
        synthesis = provider.synthesize_risks(prompt, selected, model_validation, candidates,
                                              knowledge_bundle=bundle, on_timing=on_timing, run_id=run_id)
        end_stage("archive")
        diagnostics = result_diagnostics(synthesis)
        if diagnostics:
            observability["versions"]["prompt_version"] = diagnostics.get("prompt_version")
        issues = defaultdict(list)
        for issue in synthesis["issues"]:
            issues[issue["org_id"]].append(issue)
        candidate_by_org = {c["org_id"]: c for c in candidates}
        with SessionLocal() as db:
            run = _run(db, run_id)
            if external:
                _archive_visible_orgs(db, fetcher.org_directory, fetched["organizations"])
            results, cases = [], []
            direct_ids = {key for key, definition in mapping.items() if any(
                definition.get("dimension_roles", {}).get(d) == "direct_judge" for d in selected)}
            present_ids = {item["indicator_id"] for item in fetched["indicators"]}
            direct_present = direct_ids & present_ids
            for org in fetched["organizations"]:
                org_id = org["org_id"]
                org_issues = issues[org_id]
                candidate = candidate_by_org.get(org_id)
                usable_direct = {r["indicator_id"] for r in by_org[org_id] if r.get("usable") and r["indicator_id"] in direct_present}
                incomplete = bool(direct_present - usable_direct) or not direct_present or bool(direct_ids - present_ids)
                status = "risk" if org_issues else ("insufficient" if incomplete else "no_signal")
                evidence = by_org[org_id] + history[org_id]
                case = RiskCase(run_id=run_id, org_id=org_id, org_name=org["org_name"], region_name=org["region_name"],
                                data_date=snapshot.data_date, risk_types=sorted({i["dimension_id"] for i in org_issues}),
                                status="open" if org_issues else status,
                                headline=("；".join(i["title"] for i in org_issues) if org_issues else
                                          "数据不足或待内网取数接入" if incomplete else "本次未命中参考筛查条件"),
                                evidence=evidence, analysis={"issues": org_issues, "snapshot_id": run.snapshot_id,
                                "signals": candidate["signals"] if candidate else [],
                                "checks": [i["check_suggestion"] for i in org_issues]})
                db.add(case)
                db.flush()
                cases.append(case)
                case_id = case.id
                results.append({**org, "case_id": case_id, "status": status,
                                "data_incomplete": incomplete,
                                "issues": org_issues, "signals": candidate["signals"] if candidate else []})
            result = {"knowledge_mapping": mapping, "risk_dimensions": hints, "validation_summary": validation,
                      "executive_summary": synthesis["executive_summary"], "society_results": results,
                      "trace": synthesis.get("trace", []), "runtime": synthesis.get("runtime", {}),
                      "mode": synthesis.get("mode"), "is_demo": demo}
            run.selection = {**run.selection, "task_context": context, "risk_scan_result": result,
                             "archive_metadata": {"indicators": fetched["indicators"],
                                                  "source_totals": fetched["source_totals"]}}
            run.summary = {"case_count": sum(bool(r["issues"]) for r in results), "org_count": len(results),
                           "triggered": sum(len(r["signals"]) for r in results)}
            run.status = "completed"
            targets = select_auto_report_targets(cases) if data.auto_generate_reports else []
            _, jobs = _plan_reports(db, run, targets, enabled=data.auto_generate_reports)
            bind = db.get_bind()
            pool = bind.pool
            db.flush()
            # 可见里程碑随主事务一起落盘；提交返回后的真实归档耗时写入日志。
            end = elapsed_ms()
            stages["archive"] = {"status": "ok", "ms": end - boundary_ms}
            observability.update(current_stage=None, scan_visible_at=datetime.now(timezone.utc).isoformat(), scan_wall_ms=end)
            run.selection = {**run.selection, "observability": observability,
                             **{key: diagnostics[key] for key in ("summary_stats", "batch_summaries")
                                if diagnostics and key in diagnostics}}
            db.commit()
            log_phase(logger, run_id, "archive", "create_scan", None, "ok", elapsed_ms() - boundary_ms)
            response = _public(run)
    except Exception as exc:
        if isinstance(exc, AnalysisError):
            diagnostics = exc.diagnostics or diagnostics
        message = safe_message(str(exc))
        info = (getattr(exc, "error_info", None) or host_error_info(type(exc).__name__, message, phase))
        error_phase = info.get("phase") or phase
        info = {**info, "phase": error_phase}
        end = elapsed_ms()
        if error_phase == "queue" and "queue" in stages:
            stages["queue"]["status"] = "timeout" if info["code"] == "QUEUE_TIMEOUT" else "failed"
        else:
            stages[phase] = {"status": "timeout" if info["code"] in ("TIMEOUT", "PROCESS_TIMEOUT", "QUEUE_TIMEOUT")
                             else "failed", "ms": end - boundary_ms}
        observability.update(scan_visible_at=None, scan_wall_ms=end)
        if diagnostics:
            observability["versions"]["prompt_version"] = diagnostics.get("prompt_version")
        log_phase(logger, run_id, error_phase, "create_scan", stages.get("queue", {}).get("lane"),
                  "failed", stages.get(error_phase, {}).get("ms"), info.get("code"))
        with SessionLocal() as db:
            run = _run(db, run_id)
            run.status = "failed"
            run.selection = {**run.selection, "error": message, "error_type": type(exc).__name__,
                             "diagnostics": diagnostics, "error_info": info, "observability": observability}
            db.commit()
        raise HTTPException(502, {"run_id": run_id, "message": message}) from exc
    if workers is not None:
        _enqueue_reports(SessionLocal, bind, pool, run_id, jobs, workers)
    return response


@router.get("/risk-scans")
def list_scans():
    with SessionLocal() as db:
        return [_public(r, detail=False) for r in db.scalars(select(AnalysisRun).where(
            AnalysisRun.selection["kind"].as_string() == "risk_scan").order_by(AnalysisRun.created_at.desc()).limit(100))]


def recover_interrupted_scans():
    """启动时收尾上次中断的扫描，并保留同机仍活跃的执行。"""
    message = "服务重启导致扫描中断，请点击重试"
    with SessionLocal() as db:
        runs = db.scalars(select(AnalysisRun).where(AnalysisRun.status == "running",
                          AnalysisRun.selection["kind"].as_string() == "risk_scan").with_for_update())
        for run in runs:
            owner = run.selection.get("scan_owner") or {}
            with _scan_lock:
                if run.id in _active_scans:
                    continue
            if owner and (owner["host"] != socket.gethostname() or
                          (owner["pid"] != os.getpid() and not _owner_is_dead(owner["pid"]))):
                continue
            phase = (run.selection.get("observability") or {}).get("current_stage")
            selection = {**run.selection, "error": message, "error_info": {
                "code": "INTERRUPTED", "message": message, "phase": phase, "batch_id": None,
                "http_status": None, "org_ids": []}}
            db.execute(update(AnalysisRun).where(AnalysisRun.id == run.id, AnalysisRun.status == "running")
                       .values(status="failed", selection=selection))
        db.commit()


@router.get("/risk-scans/{run_id}/status")
def get_scan_status(run_id: str):
    # 轮询只读进度投影，避免装载完整机构证据和模型诊断。
    selection = AnalysisRun.selection
    obs = selection["observability"]
    with SessionLocal() as db:
        row = db.execute(select(
            AnalysisRun.id, AnalysisRun.status, AnalysisRun.snapshot_id,
            obs["current_stage"].as_string().label("current_stage"), obs["stages"].label("stages"),
            obs["scan_visible_at"].as_string().label("scan_visible_at"),
            obs["reports_finished_at"].as_string().label("reports_finished_at"),
            selection["risk_scan_result"]["auto_reports"].label("auto_reports"),
            selection["error"].as_string().label("error"), selection["error_info"].label("error_info"),
        ).where(AnalysisRun.id == run_id, selection["kind"].as_string() == "risk_scan")).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "风险扫描任务不存在")
        return {**row, "stages": row["stages"] or {}}


@router.get("/risk-scans/{run_id}")
def get_scan(run_id: str):
    with SessionLocal() as db:
        return _public(_run(db, run_id))


@router.post("/risk-scans/{run_id}/societies/{org_id}/draft")
def draft_scan(run_id: str, org_id: str, regenerate: bool = False):
    with _report_claim(run_id, org_id, automatic=False):
        return _generate_report(SessionLocal, run_id, org_id, regenerate)


@router.post("/risk-scans/{run_id}/auto-reports")
def start_auto_reports(run_id: str, data: AutoReportInput | None = None):
    sessions = SessionLocal
    with sessions() as db:
        run = _run(db, run_id)
        if run.status != "completed":
            raise HTTPException(409, "扫描尚未完成")
        current = run.selection["risk_scan_result"].get("auto_reports", {})
        if _batch_is_live(run, current):
            return current
        targets = select_auto_report_targets(db.scalars(select(RiskCase).where(RiskCase.run_id == run_id)))
    with sessions.begin() as db:
        run = _lock_scan(db, run_id)
        current = run.selection["risk_scan_result"].get("auto_reports", {})
        if _batch_is_live(run, current):
            return current
        workers = _report_worker_limit(db.get_bind().dialect.name)
        progress, jobs = _plan_reports(db, run, targets, enabled=True,
                                       retry_failed_only=data.retry_failed_only if data else True)
        bind = db.get_bind()
        pool = bind.pool
    _enqueue_reports(sessions, bind, pool, run_id, jobs, workers)
    return progress


def _generate_report(sessions, run_id, org_id, regenerate, *, automatic=False):
    from .risk_letter import compose_risk_letter_with_trace
    from .app import hash_json, letter_dict
    with sessions() as db:
        run = _run(db, run_id)
        if run.status != "completed":
            raise HTTPException(409, "扫描尚未完成")
        progress = run.selection["risk_scan_result"].get("auto_reports", {})
        if (not automatic and _batch_is_live(run, progress)
                and any(i["org_id"] == org_id and i["status"] in {"queued", "running"} for i in progress["items"])):
            raise HTTPException(409, "正在自动生成该行社风险报告，请稍候")
        case = db.scalar(select(RiskCase).where(RiskCase.run_id == run_id, RiskCase.org_id == org_id))
        if not case:
            raise HTTPException(404, "该行社没有生成风险事项")
        letter = db.scalar(select(Letter).where(Letter.case_id == case.id))
        existing = {**letter_dict(letter), "diagnostics": case.analysis.get("letter_diagnostics")} if letter else None
        if existing and not regenerate and not automatic:
            return existing
        if letter and regenerate and letter.status != "draft":
            raise HTTPException(409, "仅可重新生成草稿状态的报告")
        # 模型通过 MCP 独立取证；复制旧归档的快照身份后释放读连接。
        db.expunge(case)
        case.analysis = {"snapshot_id": run.snapshot_id, **case.analysis}
    if existing and not regenerate:
        with sessions() as db, db.begin():
            _mark_report(_lock_scan(db, run_id), org_id, "completed", existing["revision"])
        return existing
    clues = evaluate_letter_rules(case)
    if not (clues["mandatory_p0_clues"] or clues["scan_signals"]):
        raise HTTPException(409, "该行社本次没有触发报告生成的底线或有效扫描信号")
    try:
        content, diagnostics = compose_risk_letter_with_trace(case)
    except AnalysisError as exc:
        message = safe_message(str(exc))
        logger.warning("风险报告生成失败 run_id=%s org_id=%s org_name=%s regenerate=%s error=%s",
                       run_id, org_id, case.org_name, regenerate, message)
        failure_record = {**(getattr(exc, "diagnostics", None) or {}), "org_id": org_id, "org_name": case.org_name,
                          "error": message, "regenerate": bool(regenerate), "updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            with sessions() as db, db.begin():
                run = _lock_scan(db, run_id)
                stored_case = db.get(RiskCase, case.id)
                stored_case.analysis = {**stored_case.analysis, "letter_failure": failure_record}
                result = run.selection["risk_scan_result"]
                failures = {**result.get("letter_failures", {}), org_id: failure_record}
                run.selection = {**run.selection, "risk_scan_result": {**result, "letter_failures": failures}}
        except Exception as storage_error:
            # 诊断写入是独立事务，失败时仍需向调用方返回原报告生成错误。
            logger.warning("风险报告失败记录写入失败 run_id=%s org_id=%s error_type=%s",
                           run_id, org_id, type(storage_error).__name__)
        raise HTTPException(502, message) from exc
    evidence_hash = hash_json({"triggered": case.evidence, "queried": []})
    with sessions() as db, db.begin():
        run = _lock_scan(db, run_id)
        stored_case = db.get(RiskCase, case.id)
        letter = db.scalar(select(Letter).where(Letter.case_id == case.id).with_for_update())
        if existing:
            if not letter or letter.status != "draft" or letter.revision != existing["revision"]:
                raise HTTPException(409, "报告状态或版本已变化，请刷新后重试")
            letter.content, letter.evidence_hash = content, evidence_hash
            letter.revision += 1
        elif letter:
            if regenerate:
                raise HTTPException(409, "草稿版本冲突，请刷新后重试")
            if automatic:
                _mark_report(run, org_id, "completed", letter.revision)
            return {**letter_dict(letter), "diagnostics": stored_case.analysis.get("letter_diagnostics")}
        else:
            letter = Letter(case_id=case.id, content=content, evidence_hash=evidence_hash, revision=1, status="draft")
            db.add(letter)
        db.flush()
        db.add(LetterHistory(letter_id=letter.id, revision=letter.revision, content=content, evidence_hash=evidence_hash))
        db.add(version_event(letter.id, letter.revision, "ai_draft", existing["content"] if existing else "", content))
        stored_case.status = "draft"
        record = {**diagnostics, "revision": letter.revision, "org_id": org_id,
                  "org_name": case.org_name, "updated_at": datetime.now(timezone.utc).isoformat()}
        analysis = {**stored_case.analysis, "letter_diagnostics": record}
        analysis.pop("letter_failure", None)
        stored_case.analysis = analysis
        result = run.selection["risk_scan_result"]
        drafts = {**result.get("letter_drafts", {}), org_id: record}
        failures = dict(result.get("letter_failures", {}))
        failures.pop(org_id, None)
        run.selection = {**run.selection, "risk_scan_result": {**result, "letter_drafts": drafts, "letter_failures": failures}}
        if automatic:
            _mark_report(run, org_id, "completed", letter.revision)
        return {**letter_dict(letter), "diagnostics": record}
