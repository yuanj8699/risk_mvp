"""核对业务知识、扫描规则与两个目录间的绑定。"""
import json

from backend import risk_knowledge as kb


def test_lookup_and_extraction_preserve_card_and_scope():
    card = kb.get_card_by_name("五级不良贷款率")
    for arguments in ({"query": "不良贷款率"}, {"indicator_ids": ["TEST_METRIC_027"]},
                      {"names": [card["name"]]}, {"query": "npl_ratio"}):
        assert kb.lookup_indicator_kb(**arguments)["indicators"][0] == card
    result = kb.extract_kb_for_text("请解释 TEST_METRIC_027", limit=1)
    assert result["indicators"] == [card]
    assert len(result["global_rules"]) == 5
    assert kb.lookup_indicator_kb("npl_ratio", module="流动性风险管理")["count"] == 0
    assert kb.get_card_by_name("净利差") in kb.lookup_indicator_kb("付息负债成本率")["indicators"]


def test_catalog_and_screening_bindings():
    pack = kb.get_knowledge_pack()
    assert len(pack["dimensions"]) == 6
    assert len(pack["kb_cards"]) == 174
    available = [row for row in pack["indicators"] if row["source_status"] == "available"]
    assert len(available) == 65
    assert sum(row["optional_demo_indicator"] for row in available) == 3
    components = {row["indicator_id"]: (row["numerator_id"], row["denominator_id"])
                  for row in available if "numerator_id" in row}
    assert components == {
        "npl_ratio": ("TEST_METRIC_023", "TEST_METRIC_004"),
        "TEST_METRIC_035": ("TEST_METRIC_032", "TEST_METRIC_004"),
        "overdue_ratio": ("TEST_METRIC_037", "TEST_METRIC_004"),
        "TEST_METRIC_051": ("TEST_METRIC_048", "TEST_METRIC_004"),
        "TEST_METRIC_055": ("TEST_METRIC_053", "TEST_METRIC_048"),
        "TEST_METRIC_073": ("TEST_METRIC_070", "TEST_METRIC_001"),
    }
    assert ("rank", 72) in {(r["type"], r["value"]) for r in kb.INDICATORS["npl_ratio"]["reference_rules"]}
    assert not any(r["type"] == "rank" for r in kb.INDICATORS["TEST_METRIC_055"]["reference_rules"])
    missing = [row for row in pack["indicators"] if row["source_status"] == "missing_source"]
    assert missing and all(not row["reference_rules"] for row in missing)


def test_cards_preserve_source_and_longer_mentions():
    from pathlib import Path

    source = json.loads(Path(kb.__file__).with_name("indicator_knowledge_v1.json").read_text(encoding="utf-8-sig"))
    assert kb.INDICATOR_KB == source["indicators"]
    assert kb.GLOBAL_RULES == source["global_rules"]
    calculated = [card for card in kb.INDICATOR_KB if card["availability"] == "本行可算"]
    assert len(calculated) == 23
    for card in calculated:
        assert card["bank_calculation"].strip()
        assert kb.lookup_indicator_kb(card["name"])["indicators"][0] == card
    name = "五级不良贷款率比年初增长点"
    assert kb.extract_kb_for_text(name)["indicators"] == [kb.get_card_by_name(name)]
    assert kb.get_card_by_name("净利差") not in kb.extract_kb_for_text("付息负债成本率")["indicators"]


def test_quickbi_list_entries_accept_indicator_name_fields(tmp_path):
    entries = [{"name": "五级不良贷款率", "cubeId": "cube-a"},
               {"indicatorName": "逾期贷款率", "cubeId": "cube-b"},
               {"indicator_name": "资本充足率", "cubeId": "cube-c"},
               {"metric_name": "拨备覆盖率", "cubeId": "cube-d"}]
    path = tmp_path / "dictionary.json"
    path.write_text(json.dumps({"entries": entries, "metrics": []}), encoding="utf-8")
    bindings = kb.load_quickbi_bindings(path)
    assert {key: (row["indicatorName"], row["cubeId"]) for key, row in bindings.items()} == {
        "npl_ratio": ("五级不良贷款率", "cube-a"), "overdue_ratio": ("逾期贷款率", "cube-b"),
        "TEST_METRIC_013": ("资本充足率", "cube-c"), "TEST_METRIC_097": ("拨备覆盖率", "cube-d"),
    }


def test_quickbi_mapping_entries_prefer_operating_dictionary(tmp_path):
    entries = {"五级不良贷款率": {"indicatorName": "源指标名称", "source": {"cubeId": "cube-a"}},
               "逾期贷款率": {"status": "disabled", "cubeId": "cube-b"}}
    path = tmp_path / "dictionary.json"
    path.write_text(json.dumps({"entries": entries, "metrics": {"资本充足率": {"cubeId": "old"}}}), encoding="utf-8")
    bindings = kb.load_quickbi_bindings(path)
    assert set(bindings) == {"npl_ratio"}
    assert bindings["npl_ratio"] == {**entries["五级不良贷款率"], "name": "五级不良贷款率", "cubeId": "cube-a"}


def test_read_only_mcp_lookup():
    import asyncio
    from fastmcp import Client
    from backend.mcp_server import mcp

    async def query():
        async with Client(mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert tools["lookup_indicator_knowledge"].annotations.read_only_hint
            result = await client.call_tool("lookup_indicator_knowledge", {"query": "npl_ratio"})
            assert result.data["indicators"] == [kb.get_card_by_name("五级不良贷款率")]
            assert result.data["global_rules"] == kb.GLOBAL_RULES

    asyncio.run(query())
