"""从报告正式接口覆盖版本留存、选区反馈、旧归档与并发版本冲突。"""
from datetime import date

import pytest
from sqlalchemy import delete, select


@pytest.fixture
def draft(api):
    from backend.models import AnalysisRun, RiskCase, SessionLocal, uid

    with SessionLocal.begin() as db:
        run = AnalysisRun(run_key=uid(), snapshot_id="demo-2026-10-28", status="completed")
        db.add(run)
        db.flush()
        case = RiskCase(run_id=run.id, org_id="LS082", org_name="测试行社", region_name="测试区域",
                        data_date=date(2026, 10, 28), headline="版本测试", evidence=[], analysis={})
        db.add(case)
        db.flush()
        case_id = case.id
    response = api.post(f"/api/cases/{case_id}/draft")
    response.raise_for_status()
    return response.json()


def test_versions_diff_restore_and_legacy_feedback(api, draft):
    from backend.models import LetterRevisionEvent, SessionLocal

    base = f"/api/letters/{draft['id']}"
    original = draft["content"]
    first = api.get(base + "/versions").json()["versions"][0]
    assert (first["source_type"], first["source_label"]) == ("ai_draft", "AI 初稿")
    assert first["event_id"] and first["content"] == original
    added = "\n请逐项复核。"
    edited = api.patch(base, json={"content": original + added, "expected_revision": 1})
    edited.raise_for_status()
    assert edited.json()["revision"] == 2
    changes = api.get(base + "/diff", params={"from_rev": 1, "to_rev": 2}).json()
    assert changes["ops"] == [{"type": "equal", "text": original}, {"type": "insert", "text": added}]
    assert changes["summary"] == {"added_chars": len(added), "deleted_chars": 0, "changed": True}
    assert api.get(base + "/diff?from_rev=1&to_rev=999").status_code == 404

    with SessionLocal.begin() as db:
        ev = db.scalar(select(LetterRevisionEvent).where(LetterRevisionEvent.letter_id == draft["id"],
                                                          LetterRevisionEvent.to_revision == 2))
        assert ev.source_type == "manual_edit" and ev.diff_ops == changes["ops"]
        db.execute(delete(LetterRevisionEvent).where(LetterRevisionEvent.letter_id == draft["id"]))
    versions = api.get(base + "/versions").json()["versions"]
    assert [(v["revision"], v["source_type"], v["event_id"]) for v in versions] == [
        (2, "manual_edit", None), (1, "ai_draft", None)]
    assert versions[0]["diff_summary"] == changes["summary"]
    tag = api.post(base + "/feedback", json={"revision": 2, "rating": "bad", "note": "需注明对象"}).json()
    assert tag["letter"]["revision"] == 2
    assert tag["event"]["diff_ops"] == changes["ops"] and tag["event"]["rating"] == "bad"
    restore = {"target_revision": 1, "expected_revision": 2}
    assert api.post(base + "/restore", json={**restore, "expected_revision": 1}).status_code == 409
    assert api.post(base + "/restore", json={**restore, "target_revision": 99}).status_code == 404
    api.post(base + "/approve", json={"expected_revision": 2}).raise_for_status()
    restored = api.post(base + "/restore", json=restore).json()
    assert (restored["content"], restored["revision"], restored["status"]) == (original, 3, "draft")
    values = api.get(base + "/versions").json()
    assert [row["revision"] for row in values["versions"]] == [3, 2, 1]
    assert values["versions"][0]["source_label"] == "版本恢复"
    assert values["versions"][0]["diff_summary"]["deleted_chars"] == len(added)
    assert values["versions"][1]["rating"] == "bad" and values["versions"][1]["feedback_note"] == "需注明对象"
    assert values["feedback_events"][0]["event_id"] == tag["event"]["event_id"]


def test_ai_selection_feedback_offline(api, draft):
    from backend.models import AuditLog, SessionLocal

    base = f"/api/letters/{draft['id']}"
    selected = "请进一步做好指标核查工作。"
    content = f"第一项：{selected}\n第二项：{selected}"
    api.patch(base, json={"expected_revision": 1, "content": content}).raise_for_status()
    request = {"expected_revision": 2, "selected_text": selected, "instruction": "更精炼", "occurrence_index": 1}
    for overrides, status in [({"expected_revision": 1}, 409), ({"occurrence_index": 2}, 422),
                              ({"selected_text": "不在原文"}, 422), ({"instruction": " "}, 422),
                              ({"selected_text": ""}, 422)]:
        assert api.post(base + "/ai-rewrite", json={**request, **overrides}).status_code == status

    def propose():
        result = api.post(base + "/ai-rewrite", json=request)
        result.raise_for_status()
        value = result.json()
        assert value["occurrence_index"] == 1 and value["summary"]["changed"]
        assert "".join(op["text"] for op in value["diff_ops"] if op["type"] != "delete") == value["rewritten_text"]
        return value

    rejected = propose()
    answer = api.post(base + "/feedback", json={"event_id": rejected["event_id"], "rating": "bad", "note": "保留原文"}).json()
    assert answer["letter"]["content"] == content and answer["letter"]["revision"] == 2
    assert answer["event"]["to_revision"] is None and answer["event"]["feedback_note"] == "保留原文"
    chosen = propose()
    apply = {"event_id": chosen["event_id"], "expected_revision": 2, "rating": "good", "apply": True,
             "occurrence_index": 1, "note": "采用精简表述"}
    assert api.post(base + "/feedback", json={**apply, "expected_revision": 1}).status_code == 409
    assert api.post(base + "/feedback", json={**apply, "occurrence_index": 5}).status_code == 409
    accepted = api.post(base + "/feedback", json=apply).json()
    assert accepted["letter"]["content"] == f"第一项：{selected}\n第二项：{chosen['rewritten_text']}"
    assert (accepted["letter"]["revision"], accepted["event"]["to_revision"]) == (3, 3)
    assert accepted["event"]["final_text"] == chosen["rewritten_text"]
    assert api.post(base + "/feedback", json=apply).status_code == 409
    archive = api.get(base + "/versions").json()
    assert [ev["rating"] for ev in archive["feedback_events"]] == ["good", "bad"]
    assert archive["versions"][0]["source_label"] == "AI 局部改写"
    assert archive["feedback_events"][0]["diff_ops"] == chosen["diff_ops"]
    with SessionLocal() as db:
        actions = db.scalars(select(AuditLog.action).where(AuditLog.entity_id == draft["id"])).all()
        assert actions.count("letter_ai_rewrite_accepted") == 1
        assert actions.count("letter_feedback_recorded") == 1


def test_rewrite_uses_valid_scoped_archive_and_returns_agent_error(api, draft, monkeypatch):
    from backend import analysis
    from backend.models import RiskCase, SessionLocal

    fact = {"org_id": "LS082", "quality_status": "valid", "value": "0", "unit": "万元", "data_date": "2026-10-28",
            "indicator_name": "余额", "value_display": "0万元", "evidence_id": "trigger"}
    with SessionLocal.begin() as db:
        case = db.get(RiskCase, draft["case_id"])
        case.evidence = [fact, {**fact, "evidence_id": "other", "org_id": "LS081"},
                         {**fact, "evidence_id": "invalid", "usable": False}]
        case.analysis = {"queried_evidence": [{**fact, "evidence_id": "query"}, {**fact, "evidence_id": "sim",
                                                                                "result_type": "simulated"}]}

    def fail(**kwargs):
        assert {row["evidence_id"] for row in kwargs["evidence"]} == {"trigger", "query"}
        assert len(kwargs["knowledge"]["global_rules"]) == 5
        assert "拨备覆盖率" in {card["name"] for card in kwargs["knowledge"]["indicators"]}
        raise analysis.AnalysisError("模型暂时不可用")

    monkeypatch.setattr(analysis, "rewrite_letter_selection", fail)
    base = f"/api/letters/{draft['id']}"
    result = api.post(base + "/ai-rewrite", json={"selected_text": draft["content"][:3], "instruction": "结合拨备覆盖率精炼",
                                                 "expected_revision": 1})
    assert result.status_code == 502 and result.json()["detail"] == "模型暂时不可用"
    assert api.get(base + "/versions").json()["feedback_events"] == []
