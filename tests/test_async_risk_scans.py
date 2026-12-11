"""异步扫描通过 HTTP 提交和轮询，使用临时 SQLite 归档和离线模型替身。"""
import asyncio
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock

import httpx
import pytest

from test_api_workflow import good
from test_auto_reports import report_batch


SCANS = "/api/risk-scans"
BODY = {"snapshot_id": "batch", "async_mode": True, "auto_generate_reports": False}
STATUS_FIELDS = {
    "id", "status", "snapshot_id", "current_stage", "stages", "scan_visible_at",
    "reports_finished_at", "auto_reports", "error", "error_info",
}


@pytest.fixture(autouse=True)
def scan_db(report_batch):
    from backend.risk_scans import shutdown_auto_reports

    yield report_batch[0]
    # 即使断言失败，也在临时数据库释放前等待后台写入结束。
    shutdown_auto_reports()


@pytest.fixture
def held_model(scan_db, monkeypatch):
    from backend.analysis import provider

    release = Event()
    offline_model = provider._run_request

    def synthesize(*args, **kwargs):
        assert release.wait(30), "模型替身未收到放行信号"
        return offline_model(*args, **kwargs)

    model = Mock(side_effect=synthesize)
    monkeypatch.setattr(provider, "_run_request", model)
    yield model, release
    release.set()


def accepted(response):
    assert response.status_code == 202, response.text
    scan = good(response)
    assert scan["status"] == "running" and scan["snapshot_id"] == "batch"
    return scan["id"]


def wait_status(api, run_id, status, stage=None):
    deadline = monotonic() + 15
    while True:
        result = good(api.get(f"{SCANS}/{run_id}/status"))
        assert set(result) == STATUS_FIELDS
        assert result["id"] == run_id and result["snapshot_id"] == "batch"
        if result["status"] == status and (stage is None or result["current_stage"] == stage):
            return result
        assert result["status"] == "running" and monotonic() < deadline, result
        sleep(0.02)


def test_concurrent_submissions_publish_progress_and_archive_once(api, held_model, monkeypatch):
    from backend.app import app
    from backend.llm_gate import llm_slot
    from backend.risk_scans import shutdown_auto_reports

    model, release = held_model
    body = {**BODY, "client_request_id": "concurrent-1"}
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("RISK_LLM_FAST_RESERVE", "0")
    monkeypatch.setenv("RISK_LLM_SLOW_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("RISK_LLM_QUEUE_TIMEOUT_MS", "30000")

    async def submit_ten():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await asyncio.gather(*(client.post(SCANS, json=body) for _ in range(10)))

    with llm_slot("select", 30000):
        ids = [accepted(response) for response in asyncio.run(submit_ten())]
        run_id = ids[0]
        assert ids == [run_id] * 10
        queued = wait_status(api, run_id, "running", "queue")
        assert set(queued["stages"]) == {"fetch", "validate"}
        assert queued["scan_visible_at"] is None and model.call_count == 0

    working = wait_status(api, run_id, "running", "synthesize")
    assert set(working["stages"]) == {"fetch", "validate", "queue"}
    assert working["scan_visible_at"] is None
    detail = good(api.get(f"{SCANS}/{run_id}"))
    assert detail["observability"]["current_stage"] == "synthesize"
    release.set()

    done = wait_status(api, run_id, "completed")
    assert done["current_stage"] is None and done["scan_visible_at"]
    assert done["error"] is None and done["error_info"] is None
    assert set(done["stages"]) == {"fetch", "validate", "queue", "synthesize", "archive"}
    for stage in done["stages"].values():
        assert stage["status"] == "ok" and isinstance(stage["ms"], int) and stage["ms"] >= 0
    detail = good(api.get(f"{SCANS}/{run_id}"))
    assert done["auto_reports"] == detail["auto_reports"]
    for field in ("current_stage", "stages", "scan_visible_at", "reports_finished_at"):
        assert done[field] == detail["observability"][field]
    rows = detail["society_results"]
    assert len(rows) == len({row["case_id"] for row in rows}) == 82
    assert {row["org_id"] for row in rows} == {str(i) for i in range(82)}
    shutdown_auto_reports()
    assert model.call_count == 1


def test_request_id_normalizes_equivalent_inputs_and_rejects_conflicts(api):
    body = {**BODY, "client_request_id": "A_z.9:-" + "x" * 73,
            "dimension_ids": ["credit_risk", "capital_and_buffer"], "focus_note": "  关注  拨备 "}
    run_id = accepted(api.post(SCANS, json=body))
    wait_status(api, run_id, "completed")
    equivalent = {**body, "dimension_ids": list(reversed(body["dimension_ids"])), "focus_note": "关注 拨备"}
    replay = good(api.post(SCANS, json=equivalent))
    assert (replay["id"], replay["status"]) == (run_id, "completed")
    for change in ({"auto_generate_reports": True}, {"focus_note": "流动性"}, {"dimension_ids": ["credit_risk"]}):
        assert api.post(SCANS, json={**equivalent, **change}).status_code == 409
    assert [scan["id"] for scan in good(api.get(SCANS))] == [run_id]


def test_request_id_is_optional_and_validated(api):
    for invalid in ("", "a b", "a/b", "x" * 81):
        response = api.post(SCANS, json={**BODY, "client_request_id": invalid})
        assert response.status_code == 422, invalid
        assert any(error["loc"][-1] == "client_request_id" for error in response.json()["detail"])
    run_id = accepted(api.post(SCANS, json=BODY))
    wait_status(api, run_id, "completed")
    assert good(api.post(SCANS, json={**BODY, "client_request_id": None}))["id"] == run_id


def test_failed_async_scan_retries_with_original_key(api, monkeypatch):
    from backend.analysis import AnalysisError, provider

    body = {**BODY, "client_request_id": "retry-1"}
    message = "测试模型暂时不可用"
    info = {"code": "PROVIDER_ERROR", "message": message, "phase": "synthesize",
            "batch_id": None, "org_ids": [], "http_status": 503}
    with monkeypatch.context() as patch:
        model = Mock(side_effect=AnalysisError(message, error_info=info))
        patch.setattr(provider, "_run_request", model)
        run_id = accepted(api.post(SCANS, json=body))
        failed = wait_status(api, run_id, "failed")
        assert (failed["error"], failed["error_info"]) == (message, info)
        assert failed["stages"]["synthesize"]["status"] == "failed" and failed["scan_visible_at"] is None
        replay = good(api.post(SCANS, json=body))
        assert (replay["id"], replay["status"], model.call_count) == (run_id, "failed", 1)
    assert accepted(api.post(SCANS, json={**body, "retry": True})) == run_id
    done = wait_status(api, run_id, "completed")
    assert done["error"] is None and done["error_info"] is None
    assert done["scan_visible_at"] and done["stages"]["synthesize"]["status"] == "ok"


def test_lifespan_recovers_only_orphaned_risk_scans(api, scan_db, held_model):
    from backend.app import app
    from backend.models import AnalysisRun

    _, release = held_model
    live = accepted(api.post(SCANS, json=BODY))
    wait_status(api, live, "running", "synthesize")
    stages = {"fetch": {"status": "ok", "ms": 5}}
    other_selection = {"kind": "monitoring"}
    with scan_db.begin() as db:
        for run_id, selection in [
            ("orphan", {"kind": "risk_scan", "observability": {"current_stage": "validate", "stages": stages}}),
            ("other", other_selection),
        ]:
            db.add(AnalysisRun(id=run_id, run_key=run_id, snapshot_id="batch", status="running", selection=selection))

    async def restart():
        async with app.router.lifespan_context(app):
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    live_status = good(await client.get(f"{SCANS}/{live}/status"))
                    assert (live_status["status"], live_status["current_stage"]) == ("running", "synthesize")
                    orphan = good(await client.get(f"{SCANS}/orphan/status"))
                    assert orphan["status"] == "failed" and orphan["error_info"]["code"] == "INTERRUPTED"
                    assert orphan["error_info"]["phase"] == "validate" and orphan["stages"] == stages
                    assert orphan["error"] and orphan["error_info"]["message"] == orphan["error"]
            finally:
                release.set()

    asyncio.run(restart())
    with scan_db() as db:
        other = db.get(AnalysisRun, "other")
        assert (other.status, other.selection) == ("running", other_selection)
    wait_status(api, live, "completed")
