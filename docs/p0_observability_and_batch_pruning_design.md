# 全辖风险扫描详设（精简定稿版）· P0-1 故障可观测性与 P0-2 按批归并

**版本：v2（精简实施版）｜日期：2026-12-11｜状态：已评审裁剪，直接实施**

> 本稿在初版详设基础上砍掉了 7 处过度防御（二次短事务回写 `pending_commit_ack`、`report_generation` 世代号协议、stderr 二级日志解析协议、外置 `synthesis-prompt.v1.json` 双端哈希握手、30+ 嵌套统计字段、`128 KiB` 分区重映射与 AST 级异常遍历器），保留全部高价值可观测性、故障定位与按批裁卡降本能力。

---

## 1. 目标与边界

- **P0-1 目标**：用一个 `run_id` 拆清全辖 82 家扫描的 5 段耗时与 2 个业务里程碑；根治 `[object Object]`；同波多批失败时收齐全部批次诊断并在截断前完成整单统计；关键后端日志统一携带 `run_id + phase`。
- **P0-2 目标**：归并阶段在真正切批处按本批 `signals + evidence` 涉及的指标精准裁剪知识卡；在静态前缀中加入紧凑“允许/禁止”正反例减少定量打回重投；记录 `kb_version` / `rules_version` / `prompt_version` 三个轻量指纹。
- **硬边界（Non-Goals）**：
  - 不切 PostgreSQL / 不引 Alembic / 不改表结构（复用 `AnalysisRun.selection` JSON）；
  - 保持整单严格失败语义，绝不把超时批静默降级为“未命中”；
  - 不改现有 HTTP URL、状态码与既有响应字段类型，完全向后兼容旧记录与旧包络；
  - 不改动 `backend/quickbi_adapter.py`、`backend/quickbi_client.py` 及内网独有适配边界；不改 `.env`、不执行 `git commit`。

---

## 2. P0-1 详设：故障可观测性与五段计时

### 2.1 五段计时与双里程碑

主扫描五段全部使用 Python `monotonic_ns()` 同一时钟顺序切分，无二次短事务、无 `pending_commit_ack`：

1. `fetch`：进入 `create_scan` → `fetcher.fetch(...)` 返回；
2. `validate`：`fetch` 返回 → 进入 `llm_slot` 前（含口径校验、初筛、知识包构造）；
3. `queue`：`backend/llm_gate.py::_Gate.slot` 入队 → 拿到执行槽（或排队超时）；
4. `synthesize`：拿到执行槽 → `PiAnalysisProvider.synthesize_risks` 返回（或抛错）；
5. `archive`：归并返回 → 主扫描结果与 `RiskCase` 入库提交完成。

双里程碑时间戳（UTC ISO 8601）：
- `scan_visible_at`：主扫描归档提交完成前落盘，标记主结果对外可见；
- `reports_finished_at`：`_mark_report` 在 `_lock_scan` 锁内检测所有自动报告进入终态（`completed + failed == total` 且 `total > 0`）时写入；补跑重新入队时置回 `null`（是否全成功或含失败直接由现有 `auto_reports.status` 表达，不额外引入 `report_generation` 或双终态字段）。

在 `AnalysisRun.selection["observability"]` 落库（读取旧记录时缺失即返回 `None`，不回填）：

```json
{
  "started_at": "2026-12-11T01:00:00Z",
  "scan_visible_at": "2026-12-11T01:01:40Z",
  "reports_finished_at": null,
  "scan_wall_ms": 100000,
  "stages": {
    "fetch":      { "status": "ok", "ms": 12000 },
    "validate":   { "status": "ok", "ms": 2000 },
    "queue":      { "status": "ok", "ms": 6000, "lane": "slow", "budget_ms": 360000, "remaining_ms": 354000 },
    "synthesize": { "status": "ok", "ms": 76000 },
    "archive":    { "status": "ok", "ms": 4000 }
  },
  "versions": {
    "kb_version": "v1+a1b2c3d4",
    "rules_version": "v1+e5f60718",
    "prompt_version": "v2+9a8b7c6d"
  }
}
```

- `llm_gate.py::_Gate.slot` 增加可选关键字回调 `on_timing=None`（在释放锁后调用，回调不做 I/O），将 `queue_ms`、`lane`、`budget_ms`、`remaining_ms` 回传给调用方；保持原 `with llm_slot(op, budget_ms) as remaining_ms:` 签名 100% 兼容。
- 失败路径同样将已观测的 `stages`、`scan_wall_ms`、`versions`、`error_info` 写入 `selection`，保证 502 后通过 `GET /api/risk-scans/{run_id}` 立即能看到停在哪一段、哪一批。

### 2.2 根治 `[object Object]` 与精简 `error_info`

标准脱敏错误对象统一为 6 个扁平字段（无值则 `null` / `[]`）：

```json
{
  "code": "PROVIDER_ERROR",
  "message": "模型服务请求失败（HTTP 503，归并批 b003）",
  "phase": "synthesize",
  "batch_id": "b003",
  "http_status": 503,
  "org_ids": ["O011", "O012"]
}
```

- **`agent/src/model-tap.ts::safeError`**：
  - `Error` 实例提取 `code`、`status`/`statusCode`、`message`；
  - 非 `Error` 对象优先提取 `message` / `detail` / `error` 字符串属性，否则 `try { JSON.stringify(obj) } catch { ... }`（带简单环保护），绝不让 `String(obj)` 产出 `[object Object]`；
  - 统一经过现有 `sanitize(..., secrets)` 脱敏并截断至 512 字符以内。
- **跨进程透传**：
  - `agent/src/runtime.ts` / `agent/src/runner.ts` 在失败响应 `{ error: error_info, diagnostics }` 中携带这 6 个脱敏字段；
  - `backend/analysis_errors.py::AnalysisError` 增加可选 `error_info: dict | None = None`（`str(exc)` 保持原行为）；
  - `backend/analysis.py` 解码 Node 错误包时保留 `error_info`，并在宿主侧补全 `phase`（队列超时标记 `phase="queue"`、`code="QUEUE_TIMEOUT"`；宿主杀进程标记 `phase="synthesize"`、`code="PROCESS_TIMEOUT"`）；
  - `backend/risk_scans.py` 失败时将 `error_info` 落入 `selection["error_info"]`，HTTP 502 保持 `{ run_id, message }` 兼容。

### 2.3 同波保全与截断前整单统计

1. **批标识与波次收齐**（`agent/src/risk-synthesis.ts`）：
   - 切批时按序分配 `batch_id`（`b001` 起）与 `wave_index`（`1` 起）；
   - `Promise.allSettled` 后遍历**整波所有 settled 结果**，同时收集成功批与失败批的 `batch_summary` 与原始统计样本，**不再遇首个 rejected 就直接丢弃同波后续批的诊断**；
   - 若本波存在失败批，记录完本波全部摘要后不再启动下一波，未派发批次标 `status: "not_started"`，选首个失败批作为主错误抛出（严格失败，不返回部分 `issues`）。
2. **截断前采集统计**（`agent/src/runtime.ts` + `agent/src/risk-synthesis.ts`）：
   - `runAgent` 在调用 `boundedDiagnostics` 截断单批 `trace` **之前**，从完整事件计算本批原始指标（首请求 `payload_bytes`、逻辑请求数、提交尝试数、是否首投通过、语义重投数、拒绝码、token 计数、批次耗时）；
   - `synthesizeRisks` 在整单成功/失败统一终结时汇总 `batch_summaries` 和 `summary_stats`，再对含两者的 `diagnostics` 调用 `boundedDiagnostics`（确保总 JSON ≤ 1 MiB、`trace` ≤ 1000 条，优先保留 `summary_stats` 和 `batch_summaries`、按需裁剪 `trace`）。

精简 `batch_summaries` 元素（10 字段）：
`{ batch_id, wave_index, org_ids, status, duration_ms, requests, submit_attempts, first_submit_ok, error_code, error_message }`
（`status ∈ {"ok", "failed", "timeout", "not_started"}`）。

精简 `summary_stats`：
```json
{
  "batches": { "planned": 17, "started": 12, "ok": 10, "failed": 2, "timeout": 1, "not_started": 5 },
  "first_submit_passed": 9,
  "first_submit_total": 12,
  "semantic_retries": 2,
  "requests": 14,
  "tool_calls": 13,
  "error_codes": { "TIMEOUT": 1, "PROVIDER_ERROR": 1 },
  "rejection_codes": { "NUMERIC_FACT": 2 },
  "first_payload_bytes": { "min": 8200, "median": 11400, "max": 16800 },
  "batch_duration_ms": { "p50": 6200, "p95": 14500, "max": 18200 },
  "tokens": { "input": 42000, "output": 6800, "total": 48800, "cache_read": null },
  "trace_events_seen": 58,
  "trace_events_kept": 58
}
```
（`tokens` 中供应商未返回的字段为 `null`，不假填 `0`。）

### 2.4 结构化后端日志与只读排障出口

- 仅在 Python 侧关键节点（`create_scan` 各阶段、`_Gate.slot` 入队/准入/超时、`PiAnalysisProvider._run_request` 启动/退出/超杀、`_report_worker` 起止）输出单行结构化日志（`logger.info/warning` 带统一字段 `run_id`、`phase`、`operation`、`lane`、`status`、`duration_ms`、`error_code`），**不新增 stderr 二级日志协议**。
- 只读出口复用 `GET /api/risk-scans/{run_id}`：在详情返回中附带 `observability`、`error_info`、`summary_stats`、`batch_summaries`（列表接口省略 `batch_summaries` 保持轻量；旧记录无新字段时自然返回 `None`）。

---

## 3. P0-2 详设：按批裁剪知识卡、正反例防重投与版本指纹

### 3.1 按批裁剪（向后兼容双字段）

- **Python 侧**（`backend/risk_scans.py`）：新增 `synthesis_knowledge_bundle(selected, mapping, candidates, topic="")`，返回：
  ```json
  {
    "global_rules": ["...5条全局口径规则..."],
    "focus_note": "",
    "cards_by_indicator": {
      "npl_ratio": {
        "name": "不良贷款率",
        "risk_and_transmission": "...",
        "scope_boundaries": "...",
        "calculation": "...",
        "bank_calculation": "...",
        "core_standards": "..."
      }
    }
  }
  ```
  `PiAnalysisProvider.synthesize_risks` 保留原 4 个位置参数，末尾增加可选关键字参数 `knowledge_bundle=None`（同时仍传 `knowledge_prompt` 保证 100% 向后兼容旧测试与旧 Node）。
- **Node 侧**（`agent/src/contracts.ts` + `agent/src/risk-synthesis.ts`）：
  - `SynthesizeRequest` 增加可选 `knowledge_bundle`；
  - `synthesizeBatch` 当 `request.knowledge_bundle` 存在时，提取本批 `candidates` 中所有 `signals` 和 `evidence` 的 `indicator_id`（若 `signal` 缺 `indicator_id` 则按同机构 `evidence_id` 反查），从 `cards_by_indicator` 查出对应卡片并按 `card.name` 去重（无卡的指标静默跳过）；
  - **Prefix Caching 友好分段**：
    - `systemPrompt`（静态前缀，所有批完全一致）：系统角色与硬纪律 + 5 条 `global_rules` + 固定正反例；
    - `requestContext`（动态尾段）：`dimension_ids`、`validation_summary`、`focus_note`、本批裁剪后的 `knowledge_cards`、`candidates`。
  - 当 `knowledge_bundle` 缺席时，自动回退使用原 `request.knowledge_prompt`。

### 3.2 固定 Few-Shot 正反例（防定量打回重投）

在 `synthesizeBatch` 静态 `systemPrompt` 中加入紧凑 4 组对照例（不提供真实 `evidence_id` 防止模型抄错，同时保留 `findNumericFact` 和 `validateSubmission` 全部硬校验不放松）：

- `title`：禁止「余额增加150万元」 → 允许「余额变化需关注」
- `cause_analysis`：禁止「不良率上升0.05个百分点，逾期占比三成」 → 允许「不良变化可能与逾期迁徙有关，需核对分类明细」
- `check_suggestion`：禁止「请核对排名第77位及新增12户」 → 允许「请核对同口径排序和新增客户清单」
- `summary`：禁止「增幅2.7%，位列前10名」 → 允许「本期变化需结合历史观测和同口径机构进一步核实」

### 3.3 轻量版本指纹（无外置文件、无双端握手）

- `kb_version`：`f"v1+{sha256(indicator_knowledge_v1.json 原始字节)[:8]}"`（`backend/risk_knowledge.py` 启动时算一次）；
- `rules_version`：`f"v1+{sha256(risk_hard_rules.json 原始字节)[:8]}"`（`backend/risk_knowledge.py` 启动时算一次）；
- `prompt_version`：`agent/src/risk-synthesis.ts` 对静态 `systemPrompt` 前缀计算 `v2+${sha256(prefix).slice(0, 8)}` 随结果与诊断返回，Python 合并写入 `selection.observability.versions`（未到达 Node 即失败时 `prompt_version` 为 `null`）。

---

## 4. 改动文件清单与回归验收

| 文件 | 改动摘要 |
| --- | --- |
| `backend/risk_knowledge.py` | 导出 `get_knowledge_versions()`（`kb_version` / `rules_version`）与单卡精简投影 helper |
| `backend/llm_gate.py` | `_Gate.slot` 新增可选 `on_timing` 回调；队列超时附 `code="QUEUE_TIMEOUT"` |
| `backend/analysis_errors.py` | `AnalysisError` 新增可选 `error_info: dict \| None = None` |
| `backend/analysis.py` | 透传可选 `on_timing` / `knowledge_bundle`；解码并校验 `error_info`、`summary_stats`、`batch_summaries`、`prompt_version`；输出结构化进程日志 |
| `backend/risk_scans.py` | 接入五段计时、双里程碑、`observability`/`error_info` 落库与详情透出、`synthesis_knowledge_bundle` 构造、结构化阶段日志 |
| `agent/src/contracts.ts` | 扩展可选 `knowledge_bundle`、`error_info`、`batch_summaries`、`summary_stats`、`prompt_version` |
| `agent/src/model-tap.ts` | 加固 `safeError` 彻底杜绝 `[object Object]`；保留原生 token `usage` 可用性 |
| `agent/src/runtime.ts` / `agent/src/runner.ts` | `runAgent` 截断前采集批原始统计；`runner.ts` 输出规范 6 字段 `error_info`；保留 `boundedDiagnostics` 优先保全摘要 |
| `agent/src/risk-synthesis.ts` | 批 ID/波次号、整波 `allSettled` 诊断全收齐、截断前整单统计汇总、按批裁卡、Few-Shot 正反例、`prompt_version`（重建 `agent/dist/`） |

### 验收标准
1. **Agent**：`npm run build` 成功，`npm test` 全部通过（新增：`safeError` 非 Error/嵌套/循环对象 0 `[object Object]`、同波多批成败全收齐且不丢诊断、截断后 `summary_stats` 准确对账、按批裁卡剔除无关指标且静态前缀一致、`prompt_version` 回传）。
2. **Frontend**：`npm test` 全部通过（确保现有字段与 API 契约零破坏）。
3. **Python 后端**：`.venv\Scripts\python.exe -m pytest --basetemp=...` 全部通过（新增：五段耗时 + `scan_visible_at` / `reports_finished_at` 里程碑验证、队列超时/归并失败携带 `error_info` + `observability`、旧记录向后兼容读取、`kb_version`/`rules_version`/`prompt_version` 落库、`synthesis_knowledge_bundle` 裁剪精确性）。
