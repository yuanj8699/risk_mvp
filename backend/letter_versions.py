"""函件版本的字级差异、选区定位和留存事件，历史正文始终由 LetterHistory 提供。"""
from difflib import SequenceMatcher

from .models import LetterRevisionEvent


SOURCE_LABELS = {"ai_draft": "AI 初稿", "manual_edit": "人工修订",
                 "ai_rewrite": "AI 局部改写", "restore": "版本恢复"}


def diff_summary(ops: list[dict]) -> dict:
    added = sum(len(op["text"]) for op in ops if op["type"] == "insert")
    deleted = sum(len(op["text"]) for op in ops if op["type"] == "delete")
    return {"added_chars": added, "deleted_chars": deleted, "changed": bool(added or deleted)}


def compute_text_diff(before: str, after: str) -> dict:
    """替换展开成先删后增；每个操作保留原始空白和换行。"""
    ops = []
    for tag, a, b, c, d in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            ops.append({"type": "equal", "text": before[a:b]})
        if tag in {"delete", "replace"}:
            ops.append({"type": "delete", "text": before[a:b]})
        if tag in {"insert", "replace"}:
            ops.append({"type": "insert", "text": after[c:d]})
    return {"ops": ops, "summary": diff_summary(ops)}


def selected_segment_start(content: str, selected_text: str, occurrence_index: int) -> int:
    """按匹配起点从零计数；相同或重叠的选区也能精确定位。"""
    if not selected_text.strip():
        raise ValueError("选中的原文不能为空")
    if occurrence_index < 0:
        raise ValueError("选区出现序号不能小于零")
    index = -1
    for _ in range(occurrence_index + 1):
        index = content.find(selected_text, index + 1)
        if index < 0:
            raise ValueError("当前正文中找不到指定序号的原文片段，请重新选择")
    return index


def replace_selected_segment(content: str, selected_text: str, replacement: str, occurrence_index: int = 0) -> str:
    start = selected_segment_start(content, selected_text, occurrence_index)
    return content[:start] + replacement + content[start + len(selected_text):]


def version_event(letter_id: str, revision: int, source: str, before: str, after: str) -> LetterRevisionEvent:
    return LetterRevisionEvent(letter_id=letter_id, from_revision=revision - 1 if revision > 1 else None,
                               to_revision=revision, source_type=source,
                               diff_ops=compute_text_diff(before, after)["ops"])


def rewrite_evidence(case) -> list[dict]:
    """仅发送本行社已归档的有效数值，包含补查结果，按证据 ID 去重。"""
    fields = ("evidence_id", "indicator_name", "data_date", "value", "value_display", "unit")
    records = {}
    for row in (*case.evidence, *case.analysis.get("queried_evidence", [])):
        if (row.get("org_id") != case.org_id or row.get("quality_status") != "valid"
                or not row.get("usable", True) or row.get("result_type") == "simulated"
                or row.get("value") is None or not row.get("evidence_id")
                or not row.get("data_date") or row["data_date"] > case.data_date.isoformat()):
            continue
        record = {key: row[key] for key in fields if key in row}
        if row.get("rank") is not None and row.get("population") is not None:
            record.update(rank=row["rank"], population=row["population"], rank_scope=row.get("rank_scope"))
        records[row["evidence_id"]] = record
    return list(records.values())
