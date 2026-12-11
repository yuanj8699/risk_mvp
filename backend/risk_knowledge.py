"""从业务知识卡和硬规则配置构造检索索引及可执行的扫描目录。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Iterable


def _read(filename: str) -> tuple[dict, str]:
    raw = Path(__file__).with_name(filename).read_bytes()
    return json.loads(raw), "v1+" + hashlib.sha256(raw).hexdigest()[:8]


_KB, _KB_VERSION = _read("indicator_knowledge_v1.json")
_CONFIG, _RULES_VERSION = _read("risk_hard_rules.json")
DIMENSIONS = _CONFIG["dimensions"]
GLOBAL_RULES: list[str] = _KB["global_rules"]
INDICATOR_KB: list[dict] = _KB["indicators"]
_BY_NAME = {card["name"]: card for card in INDICATOR_KB}
_BY_MODULE = {dim["module"]: ident for ident, dim in DIMENSIONS.items() if dim.get("module")}
INDICATORS: dict[str, dict] = {}


def get_knowledge_versions() -> dict[str, str]:
    """返回本进程已加载知识卡和规则的原始文件指纹。"""
    return {"kb_version": _KB_VERSION, "rules_version": _RULES_VERSION}


def synthesis_card(name: str) -> dict | None:
    """归并只需解释、计算与口径字段，按知识卡正式名称投影。"""
    card = _BY_NAME.get(name)
    if card is None:
        return None
    fields = ("name", "risk_and_transmission", "scope_boundaries", "calculation", "bank_calculation", "core_standards")
    return {key: card[key] for key in fields if key in card}


def get_global_rules() -> list:
    """返回与所有指标共同适用的分析纪律。"""
    return GLOBAL_RULES


def get_letter_regulatory_floors() -> list[dict]:
    return _CONFIG["letter_regulatory_floors"]


def get_letter_caution_guards() -> list[dict]:
    return _CONFIG["letter_caution_guards"]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _result(cards: list, limit: int) -> dict:
    hits = cards[:max(0, limit)]
    return {"global_rules": get_global_rules(), "count": len(hits), "indicators": hits}


def lookup_indicator_kb(query: str = "", module: str | None = None,
                        indicator_ids: Iterable[str] | None = None, names: Iterable[str] | None = None,
                        limit: int = 8) -> dict:
    """先查精确索引；自由文本未精确命中时才检索知识卡正文。"""
    query = query.strip().casefold()
    requested = [*(indicator_ids or ()), *(names or ())]
    labels = [*requested, query]
    hits = {}
    for label in labels:
        key = label.casefold()
        for index in (_TEXT_NAMES, _PEERS):
            for name in index.get(key, ()):
                card = _BY_NAME[name]
                if not module or card["module"] == module:
                    hits[name] = card
    if hits or requested:
        return _result(list(hits.values()), limit)
    candidates = [card for card in INDICATOR_KB if not module or card["module"] == module]
    if not query:
        return _result(candidates, limit)
    matches = []
    for card in candidates:
        if any(query in label.casefold() for label in _SEARCH_LABELS[card["name"]]):
            matches.append((0, card))
        elif any(query in word.casefold() for field in ("risk_aspect", "definition", "related_indicators", "bank_calculation")
                 for word in _strings(card.get(field))):
            matches.append((1, card))
    return _result([card for _, card in sorted(matches, key=lambda pair: pair[0])], limit)


def extract_kb_for_text(text: str, limit: int = 6) -> dict:
    """同一处文字匹配最长的指标名；同业参照仅供显式查询。"""
    lengths: dict[str, int] = {}
    for match in _TEXT_PATTERN.finditer(text.casefold()):
        for name in _TEXT_NAMES[match.group()]:
            lengths[name] = max(lengths.get(name, 0), len(match.group()))
    ordered = sorted(lengths, key=lengths.get, reverse=True)
    return _result([_BY_NAME[name] for name in ordered], limit)


def load_quickbi_bindings(path: str | Path | None = None) -> dict[str, dict]:
    """按内网字典名和同义词精确绑定。缺源、组合项和歧义项不能参与自动取数。"""
    path = path or os.environ.get("RISK_QUICKBI_DICT_FILE")
    if not path:
        raise ValueError("请配置 RISK_QUICKBI_DICT_FILE 指向指标字典.json")
    document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    entries = document.get("entries", document.get("metrics", document)) if isinstance(document, dict) else document
    if isinstance(entries, list):
        if not all(isinstance(row, dict) for row in entries):
            raise ValueError("指标字典包含无效条目")
        rows = [(row.get("name") or row.get("indicatorName") or row.get("indicator_name") or row.get("metric_name"), row)
                for row in entries]
    elif isinstance(entries, dict):
        rows = entries.items()
    else:
        raise ValueError("指标字典须包含指标映射或列表，可放在 entries 或 metrics 字段中")

    # 同一旧来源简称可能对应余额、增量等不同口径；内置明确绑定优先。
    preferred = {item["quickbi_name"]: ident for ident, item in INDICATORS.items() if item.get("quickbi_name")}
    names: dict[str, set[str]] = {}
    for ident, item in INDICATORS.items():
        for name in [ident, item["name"], *item["aliases"]]:
            if name and name != "【待核】":
                names.setdefault(name, set()).add(ident)
    result = {}
    for key, row in rows:
        if not isinstance(key, str) or not key.strip() or not isinstance(row, dict):
            raise ValueError("指标字典缺少有效指标名或字段")
        source = row.get("source") or {}
        cube = row.get("cubeId") or (source.get("cubeId") if isinstance(source, dict) else None)
        status = str(row.get("status") or "").strip().lower()
        kind = str(row.get("kind") or "").strip().lower()
        if not cube or kind in {"composite", "组合", "组合指标"} or status in {
            "missing", "missing_source", "no_source", "unavailable", "disabled", "pending",
            "composite", "无源", "缺源", "待确认", "未接入", "停用", "组合指标",
        }:
            continue
        synonyms = row.get("synonyms") or []
        if not isinstance(synonyms, list) or not all(isinstance(s, str) for s in synonyms):
            raise ValueError(f"指标「{key}」的 synonyms 须为名称列表")
        source_name = row.get("indicatorName") or key
        if not isinstance(cube, str) or not isinstance(source_name, str):
            raise ValueError(f"指标「{key}」的 cubeId 和 indicatorName 须为字符串")
        labels = [key, source_name, *synonyms]
        explicit = row.get("indicator_id")
        if explicit is not None:
            matches = {explicit} if isinstance(explicit, str) and explicit in INDICATORS else set()
        else:
            matches = {preferred[label] for label in labels if label in preferred}
            if not matches:
                matches = set().union(*(names.get(label, set()) for label in labels))
        if len(matches) == 1:
            ident = matches.pop()
            if INDICATORS[ident]["source_status"] != "available":
                continue
            if ident in result:
                raise ValueError(f"指标字典重复绑定 {ident}，请核对同义词与来源")
            result[ident] = {**row, "name": key, "cubeId": cube, "indicatorName": source_name}
    return result


def get_risk_dimensions(available_indicator_ids: Iterable[str] | None = None) -> list[dict]:
    """返回风险面摘要；传入库中指标 ID 后统计当前库实际可用绑定。"""
    available = set(available_indicator_ids) if available_indicator_ids is not None else {
        ident for ident, item in INDICATORS.items() if item["source_status"] == "available" and not item.get("optional_demo_indicator")
    }
    result = []
    for ident, meta in DIMENSIONS.items():
        items = [item for item in INDICATORS.values() if ident in item["dimensions"]]
        bound = [item for item in items if item["indicator_id"] in available]
        missing = [item for item in items if not item.get("optional_demo_indicator") and
                   item["indicator_id"] not in available]
        executable = any(item["dimension_roles"][ident] == "direct_judge" for item in bound)
        result.append({"id": ident, "dimension_id": ident, **meta, "local_indicator_count": len(bound),
                       "missing_source_count": len(missing), "executable": executable,
                       "status_message": "" if executable else "待内网取数接入"})
    return result


def get_card_by_name(name: str) -> dict | None:
    return _BY_NAME.get(name)


def get_knowledge_pack(dimension_ids: Iterable[str] | None = None) -> dict:
    """扫描按维度取指标、原文知识卡和适用于所有模块的通则。"""
    selected = set(DIMENSIONS if dimension_ids is None else dimension_ids)
    items = [item for item in INDICATORS.values() if selected.intersection(item["dimensions"])]
    names = {item["kb_name"] for item in items}
    return {
        "dimensions": [{"id": key, **dim} for key, dim in DIMENSIONS.items() if key in selected],
        "global_rules": get_global_rules(),
        "indicators": items,
        "kb_cards": [card for card in INDICATOR_KB if card["name"] in names],
        "instructions": "按行社和风险方面归并初筛线索，依据通则和知识卡解释本行社实测变化，引用对应观测。"
    }

# 正式数据源 ID 和测试库编号共享同一张知识卡。
for binding in _CONFIG["indicator_bindings"]:
    demo = binding.get("optional_demo_indicator", False)
    ident = binding["indicator_id"]
    name = binding["kb_name"]
    card = _BY_NAME.get(name) if demo else _BY_NAME[name]
    dims = binding["dimensions"]
    aliases = list(card.get("aliases", [])) if card else []
    aliases.extend(value for value in (name, binding.get("quickbi_name")) if value and value not in aliases)
    if binding.get("number"):
        aliases.append(f"TEST_METRIC_{binding['number']:03d}")
    rules = list(_CONFIG["screening_rules"].get(ident, []))
    if binding.get("number", 0) > 12 and binding["ranking"] and ident != "TEST_METRIC_055":
        cutoff = _CONFIG["rank_tail_threshold"]
        rules.append({"type": "rank", "op": ">=", "value": cutoff,
                      "label": f"内置参考筛查口径：全辖82家排名靠后（排名≥{cutoff}）"})
    INDICATORS[ident] = {
        **(card or {}), **binding, "name": name, "aliases": aliases,
        "role": binding["dimension_roles"][dims[0]], "aspect": (card or {}).get("risk_aspect") or name,
        "unit_definition": (card or {}).get("unit"), "source_status": "available",
        "optional_demo_indicator": demo, "reference_rules": rules,
    }


_BOUND_NAMES = {item["kb_name"] for item in INDICATORS.values()}
for card in INDICATOR_KB:
    if card["name"] in _BOUND_NAMES:
        continue
    ident = f"MISSING_SOURCE_{card['name']}"
    dims = [_BY_MODULE[card["module"]]] if card["module"] in _BY_MODULE else list(DIMENSIONS)
    INDICATORS[ident] = {
        **card, "indicator_id": ident, "kb_name": card["name"], "aliases": card.get("aliases", []),
        "role": "context", "dimension_roles": {dim: "context" for dim in dims}, "dimensions": dims,
        "aspect": card.get("risk_aspect") or card["name"], "source_status": "missing_source",
        "reference_rules": [],
    }


# 同业参照与指标本身各自索引，避免正文提到同业名称时误注入另一张卡。
_TEXT_NAMES: dict[str, list[str]] = {}
_PEERS: dict[str, list[str]] = {}
_SEARCH_LABELS = {card["name"]: [card["name"], *card.get("aliases", [])] for card in INDICATOR_KB}
for card in INDICATOR_KB:
    name = card["name"]
    _TEXT_NAMES[name.casefold()] = [name]
    for peer in card.get("peer_bank_indicators", []):
        _PEERS.setdefault(peer.casefold(), []).append(name)
for ident, spec in INDICATORS.items():
    name = spec["name"]
    if name not in _BY_NAME:
        continue
    _SEARCH_LABELS[name] = list(dict.fromkeys([name, *spec["aliases"]]))
    for label in [ident, *_SEARCH_LABELS[name]]:
        key = label.casefold()
        names = _TEXT_NAMES.setdefault(key, [])
        if name not in names:
            names.append(name)
_TEXT_PATTERN = re.compile("|".join(re.escape(key) for key in sorted(_TEXT_NAMES, key=len, reverse=True)))
