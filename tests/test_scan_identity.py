"""使用合成身份和隔离归档，覆盖取数工厂、扫描复用与公开请求的身份边界。"""

from test_api_workflow import good
from test_auto_reports import report_batch
from test_quickbi_adapter import quickbi


def test_quickbi_factory_keeps_each_scan_identity(api, quickbi):
    from backend.data_fetcher import get_data_fetcher

    first = get_data_fetcher(identity={"user_id": "test-a"})
    second = get_data_fetcher(identity={"user_id": "test-b"})
    anonymous = get_data_fetcher()
    assert first.identity == {"user_id": "test-a"}
    assert second.identity == {"user_id": "test-b"}
    assert anonymous.identity is None


def test_local_scan_reuses_only_matching_identity(api, report_batch, monkeypatch):
    from backend import risk_scans
    from backend.data_fetcher import get_data_fetcher
    from backend.models import AnalysisRun

    sessions, _ = report_batch
    received = []

    def factory(*, identity=None):
        received.append(identity)
        return get_data_fetcher(identity=identity)

    monkeypatch.setattr(risk_scans, "get_data_fetcher", factory)
    body = {"snapshot_id": "batch", "auto_generate_reports": False}
    data = risk_scans.ScanInput(**body)
    public = good(api.post("/api/risk-scans", json=body))
    assert public["status"] == "completed"
    assert risk_scans.create_scan(data, identity={})["id"] == public["id"]

    first = {"user_id": "test-a", "org_id": "0"}
    second = {"user_id": "test-b", "org_id": "0"}
    scan_a = risk_scans.create_scan(data, identity=first)
    assert received[-1] == first
    scan_b = risk_scans.create_scan(data, identity=second)
    assert received[-1] == second
    assert len({public["id"], scan_a["id"], scan_b["id"]}) == 3
    reordered = {"org_id": "0", "user_id": "test-a"}
    assert risk_scans.create_scan(data, identity=reordered)["id"] == scan_a["id"]

    with sessions() as db:
        assert "identity" not in db.get(AnalysisRun, public["id"]).selection
        for scan, expected in ((scan_a, first), (scan_b, second)):
            assert db.get(AnalysisRun, scan["id"]).selection["identity"] == expected
            archived = good(api.get(f"/api/risk-scans/{scan['id']}"))
            assert "identity" not in archived["selection"]

    rejected = api.post("/api/risk-scans", json={**body, "identity": first})
    assert rejected.status_code == 422
