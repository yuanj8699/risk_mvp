import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import { runRequest, toolStream } from "../dist/runtime.js";

const candidate = id => ({ org_id: id, org_name: `${id}行社`, signals: [
  { evidence_id: `${id}-signal`, dimension_id: "credit_risk", aspect: "不良变化", reason: "达到参考筛查条件" },
  { evidence_id: `${id}-other`, dimension_id: "credit_risk", aspect: "不良变化", reason: "关联信号" },
], evidence: [
  { evidence_id: `${id}-signal`, org_id: id, quality_status: "valid", value: 2 },
  { evidence_id: `${id}-other`, org_id: id, quality_status: "valid", value: 3 },
  { evidence_id: `${id}-context`, org_id: id, quality_status: "valid", value: 4, role: "context", indicator_name: "各项贷款" },
] });
const request = { operation: "synthesize_risks", budget_ms: 30000, knowledge_prompt: "参考口径", dimension_ids: ["credit_risk"],
  validation_summary: {}, candidates: [candidate("a"), candidate("b"), candidate("c")] };

function submissionFor(c) {
  return { issues: [{ org_id: c.org_id, dimension_id: "credit_risk", aspect: "不良变化", severity: "关注",
    title: "不良变化", cause_analysis: "待核实", check_suggestion: "核对明细", evidence_ids: [c.signals[0].evidence_id] }],
    summary: "需核对明细" };
}

test("静态前缀、四组定性示例及指纹跨批复用，裁卡仅取本批信号和观测", async () => {
  const candidates = [candidate("a"), candidate("b")];
  candidates[0].signals[0].indicator_id = "signal";
  candidates[0].evidence[1].indicator_id = "fallback";
  candidates[0].evidence[2].indicator_id = "alias";
  candidates[1].evidence[2].indicator_id = "context";
  const card = name => ({ name, risk_and_transmission: "传导", scope_boundaries: "范围", calculation: "计算",
    bank_calculation: "本行口径", core_standards: "标准" });
  const knowledge_bundle = { global_rules: ["全局口径"], focus_note: "本次关注点", cards_by_indicator: {
    signal: card("信号卡"), fallback: card("反查卡"), alias: card("信号卡"), context: card("关联卡"), unused: card("未用卡"),
  } };
  const prefixes = [], contexts = [];
  const streamFn = (model, context) => {
    prefixes.push(context.messages.find(m => m.role === "system").content);
    const tail = JSON.parse(context.messages.at(-1).content);
    contexts.push(tail);
    return toolStream(model, "submit_risk_synthesis", submissionFor(tail.candidates[0]));
  };
  const env = { RISK_SYNTH_BATCH_SIZE: "1" };
  const result = await runRequest({ ...request, candidates, knowledge_bundle }, { env, streamFn });
  assert.equal(prefixes[0], prefixes[1]);
  assert.match(prefixes[0], /全局口径/);
  assert.doesNotMatch(prefixes[0], /本次关注点|参考口径|信号卡|反查卡|关联卡/);
  for (const field of ["title", "cause_analysis", "check_suggestion", "summary"])
    assert.match(prefixes[0], new RegExp(field + " 禁止「.+?」，允许「.+?」"));
  assert.equal(result.prompt_version, "v2+" + createHash("sha256").update(prefixes[0]).digest("hex").slice(0, 8));
  assert.deepEqual(contexts.map(ctx => ctx.knowledge_cards.map(c => c.name)), [["信号卡", "反查卡"], ["关联卡"]]);
  assert.ok(contexts.every(ctx => ctx.focus_note === knowledge_bundle.focus_note));
  await runRequest({ ...request, candidates: [candidates[0]] }, { env, streamFn });
  assert.match(prefixes.at(-1), /参考口径/);
});

test("同波全部成功和失败批均可诊断，首个失败终止后续波次", async () => {
  const candidates = ["a", "b", "c", "d"].map(candidate);
  const env = { RISK_SYNTH_BATCH_SIZE: "1", RISK_SYNTH_CONCURRENCY: "3" };
  const dispatched = [];
  const streamFn = (model, context) => {
    const [org] = JSON.parse(context.messages.at(-1).content).candidates;
    dispatched.push(org.org_id);
    if (org.org_id !== "b") throw { message: "服务不可用", status: 503 };
    return toolStream(model, "submit_risk_synthesis", submissionFor(org));
  };
  await assert.rejects(runRequest({ ...request, candidates }, { env, streamFn }), err => {
    const { summary_stats: stats, batch_summaries: batches, prompt_version, trace } = err.diagnostics;
    assert.equal(err.code, "PROVIDER_ERROR");
    assert.deepEqual([err.error_info.batch_id, err.error_info.org_ids, err.error_info.phase, err.error_info.http_status],
      ["b001", ["a"], "synthesize", 503]);
    assert.deepEqual(batches.map(b => [b.batch_id, b.wave_index, b.status, b.requests]), [
      ["b001", 1, "failed", 1], ["b002", 1, "ok", 1], ["b003", 1, "failed", 1], ["b004", 2, "not_started", 0],
    ]);
    assert.deepEqual(stats.batches, { planned: 4, started: 3, ok: 1, failed: 2, timeout: 0, not_started: 1 });
    assert.deepEqual(stats.error_codes, { PROVIDER_ERROR: 2 });
    assert.equal(stats.requests, 3);
    assert.equal(stats.first_submit_passed, 1);
    assert.equal(stats.trace_events_kept, trace.length);
    assert.match(prompt_version, /^v2\+[0-9a-f]{8}$/);
    return true;
  });
  assert.deepEqual(dispatched, ["a", "b", "c"]);
});

test("单批轨迹超限时，整单仍按截断前的真实请求、重投和拒绝码统计", async () => {
  const candidates = [candidate("a"), candidate("b")];
  const attempts = {};
  const streamFn = async (model, context, options) => {
    const [org] = JSON.parse(context.messages.at(-1).content).candidates;
    const id = org.org_id;
    attempts[id] = (attempts[id] ?? 0) + 1;
    await options.onPayload({ org: id }, model);
    const submission = submissionFor(org);
    if (id === "a") {
      const text = "待核查".repeat(300);
      submission.issues = Array(85).fill({ ...submission.issues[0], title: text, cause_analysis: text, check_suggestion: text });
      if (attempts[id] === 1) submission.summary = "增加12户";
    }
    return toolStream(model, "submit_risk_synthesis", submission);
  };
  const { trace, runtime, summary_stats: stats, batch_summaries, prompt_version } = await runRequest(
    { ...request, candidates }, { env: { RISK_SYNTH_BATCH_SIZE: "1" }, streamFn });
  assert.equal(runtime.trace_truncated, true);
  assert.equal(stats.trace_events_seen, 6);
  assert.equal(stats.trace_events_kept, trace.length);
  assert.ok(trace.length < stats.trace_events_seen);
  assert.ok(Buffer.byteLength(JSON.stringify({ trace, runtime, summary_stats: stats, batch_summaries, prompt_version })) <= 1024 * 1024);
  assert.deepEqual([stats.requests, stats.tool_calls, stats.first_submit_total, stats.first_submit_passed, stats.semantic_retries],
    [3, 3, 2, 1, 1]);
  assert.deepEqual(stats.rejection_codes, { NUMERIC_FACT: 1 });
  assert.deepEqual(stats.tokens, { input: null, output: null, total: null, cache_read: null });
  const bytes = Buffer.byteLength(JSON.stringify({ org: "a" }));
  assert.deepEqual(stats.first_payload_bytes, { min: bytes, median: bytes, max: bytes });
  assert.deepEqual(batch_summaries.map(b => [b.submit_attempts, b.first_submit_ok]), [[2, false], [1, true]]);
});

test("超时批使整单失败，保留同波成功批，后续批未派发", async () => {
  const env = { RISK_SYNTH_BATCH_SIZE: "1", RISK_SYNTH_CONCURRENCY: "2", RISK_PI_TIMEOUT_MS: "100" };
  const streamFn = (model, context) => {
    const [org] = JSON.parse(context.messages.at(-1).content).candidates;
    if (org.org_id === "a") return createAssistantMessageEventStream();
    return toolStream(model, "submit_risk_synthesis", submissionFor(org));
  };
  await assert.rejects(runRequest(request, { env, streamFn }), err => {
    assert.deepEqual([err.code, err.error_info.batch_id], ["TIMEOUT", "b001"]);
    assert.deepEqual(err.diagnostics.batch_summaries.map(batch => batch.status), ["timeout", "ok", "not_started"]);
    assert.deepEqual(err.diagnostics.summary_stats.batches, { planned: 3, started: 2, ok: 1, failed: 1, timeout: 1, not_started: 1 });
    return true;
  });
});

test("模型配置失败仍能追溯归并前缀", async () => {
  const demo = await runRequest(request, { env: {} });
  await assert.rejects(runRequest(request, { env: { RISK_PI_MODE: "model" } }), err => {
    assert.deepEqual([err.code, err.error_info.phase, err.diagnostics.prompt_version],
      ["CONFIG_ERROR", "synthesize", demo.prompt_version]);
    return true;
  });
});

test("多批次归并保留同一风险方面的信号及关联指标", async () => {
  const candidates = Array.from({ length: 82 }, (_, index) => candidate(index === 0 ? "a" : "org-" + index));
  const result = await runRequest({ ...request, candidates }, { env: {} });
  assert.equal(result.mode, "pi-demo");
  assert.deepEqual(result.issues.map(issue => issue.org_id), candidates.map(item => item.org_id));
  assert.deepEqual(result.issues[0].evidence_ids, ["a-signal", "a-other", "a-context"]);
  assert.equal(result.runtime.requests, 17);
  assert.equal(result.trace.filter(t => t.tool === "submit_risk_synthesis").length, 17);
});

test("演示按风险方面给出不同的待核原因和检查方向", async () => {
  const credit = candidate("a"), treasury = candidate("b");
  credit.signals.forEach(s => { s.aspect = "逾期贷款增加"; });
  treasury.signals.forEach(s => { s.aspect = "债券投资规模及市场风险"; });
  const result = await runRequest({ ...request, candidates: [credit, treasury] }, { env: {} });
  assert.match(result.issues[0].check_suggestion, /逾期/);
  assert.match(result.issues[1].check_suggestion, /债券/);
  assert.notEqual(result.issues[0].cause_analysis, result.issues[1].cause_analysis);
});

test("模型不能引用另一行社的真实证据", async () => {
  const streamFn = model => toolStream(model, "submit_risk_synthesis", { summary: "风险需核查", issues: [{
    org_id: "a", dimension_id: "credit_risk", aspect: "不良变化", title: "不良变化", severity: "关注",
    cause_analysis: "有待核实", check_suggestion: "核对明细", evidence_ids: ["a-signal", "b-signal"],
  }] });
  await assert.rejects(runRequest({ ...request, candidates: request.candidates.slice(0, 2) }, { env: {}, streamFn }), { code: "RECOVERY_EXHAUSTED" });
});

test("不能将缺失或跨机构观测作为触发信号", async () => {
  const bad = candidate("a");
  bad.evidence[0].value = null;
  await assert.rejects(runRequest({ ...request, candidates: [bad] }, { env: {} }), { code: "INVALID_INPUT" });
});

test("归并接收多层 JSON 字符串，仍要求每个证据 ID 属于当前机构", async () => {
  const batch = { ...request, candidates: [candidate("a"), candidate("b")] };
  const { issues } = await runRequest(batch, { env: {} });
  let feedback;
  const streamFn = (model, context) => {
    const error = context.messages.find(message => message.role === "toolResult" && message.isError);
    if (error) feedback = error.content[0].text;
    const encoded = issues.map(issue => JSON.stringify({ ...issue,
      evidence_ids: JSON.stringify(!error && issue.org_id === "a" ? ["a-signal", "b-other"] : issue.evidence_ids),
    }));
    return toolStream(model, "submit_risk_synthesis", { issues: JSON.stringify(encoded), summary: "请核查明细" });
  };
  const result = await runRequest(batch, { env: {}, streamFn });
  assert.match(feedback, /同机构的有效证据/);
  assert.deepEqual(result.issues, issues);
  assert.equal(result.runtime.requests, 2);
});

test("归并忽略封闭对象多余属性，缺少必填字段及编造数值均返回纠错信息", async () => {
  const batch = { ...request, candidates: [candidate("a")] };
  const { issues } = await runRequest(batch, { env: {} });
  const feedback = [];
  const streamFn = (model, context) => {
    const latest = context.messages.filter(message => message.role === "toolResult").at(-1);
    if (latest?.isError) feedback.push(latest.content[0].text);
    const args = { issues: issues.map(issue => ({ ...issue, extra: null })), comment: "附加备注" };
    if (feedback.length) args.summary = feedback.length === 1 ? "涉及12户" : "请核查明细";
    return toolStream(model, "submit_risk_synthesis", args);
  };
  const result = await runRequest(batch, { env: {}, streamFn });
  assert.equal(feedback.length, 2);
  assert.match(feedback[0], /summary/);
  assert.match(feedback[1], /综述包含定量表述“12户”/);
  assert.deepEqual(result.issues, issues);
});

test("归并工具仅接受有证据引用的定量事实，允许日期、机构数量和指标名称", async () => {
  const one = { ...request, candidates: [candidate("a")] };
  const { issues } = await runRequest(one, { env: {} });
  const valid = "截至2026年9月末（2026-09-30），两家机构的五级不良和一级资本需核查，请按万元口径核对";
  for (const fact of ["1.5%", "120万元", "第78名", "0.05个百分点", "百分之二", "排名第54", "前10名", "倒数第5", "-0.3个百分点", "+2.7％", "+3", "-2", "13.8", "三个百分点", "三成", "三倍", "12笔", "30户", "余额120万"]) {
    let attempts = 0;
    const streamFn = model => toolStream(model, "submit_risk_synthesis", {
      issues: issues.map(issue => ({ ...issue, cause_analysis: attempts === 0 && fact === "+3" ? fact : valid })),
      summary: attempts++ || fact === "+3" ? valid : "需核实" + fact,
    });
    const result = await runRequest(one, { env: {}, streamFn });
    assert.equal(attempts, 2, fact);
    assert.ok(result.executive_summary.includes(valid));
  }
});

test("定性原因、银行业务用语和年月可直接提交", async () => {
  const one = { ...request, candidates: [candidate("a")] };
  const { issues: [baseIssue] } = await runRequest(one, { env: {} });
  const issue = {
    ...baseIssue,
    title: "城乡二元结构与一元化管理",
    cause_analysis: "暂不认定单一成因。待统一成本口径后，逐一分析单一成本与三元结构。",
    check_suggestion: "落实一户一策、一企一策、一笔一策，逐户核查一户多贷，逐笔复核一笔多押及单一户涉及的多笔贷款。",
  };
  const summary = "请对照2026-09 业务数据、2026-9月报及2026-09-30明细。";
  const streamFn = model => toolStream(model, "submit_risk_synthesis", { issues: [issue], summary });
  const result = await runRequest(one, { env: {}, streamFn });
  assert.deepEqual(result.issues, [issue]);
  assert.ok(result.executive_summary.includes(summary));
  assert.equal(result.runtime.requests, 1);
});

test("定量内容被拦截，模型收到命中原文及对应事项或综述位置", async () => {
  const batch = { ...request, candidates: [candidate("a"), candidate("b")] };
  const { issues } = await runRequest(batch, { env: {} });
  const valid = { issues, summary: "需继续核查" };
  const cases = [
    ["title", "不良率2.30%", "2.30%"],
    ["cause_analysis", "暂不认定单一成因，但逾期占比三成", "三成"],
    ["cause_analysis", "近三成交易仍待复核", "三成"],
    ["check_suggestion", "请核对排名第77位的依据", "排名第77位"],
    ["title", "涉及三万元", "三万元"],
    ["title", "余额150万元", "150万元"],
    ["title", "核对一百零五元的差额", "一百零五元"],
    ["cause_analysis", "差额500元", "500元"],
    ["check_suggestion", "落实一户一策，另核对12户", "12户"],
    ["cause_analysis", "涉及三户", "三户"],
    ["cause_analysis", "十一户一策落实情况待核", "十一户"],
    ["summary", "2026-09 业务数据变动为-0.5", "-0.5"],
  ];
  for (const [field, text, matched] of cases) {
    const invalid = field === "summary"
      ? { ...valid, summary: text }
      : { ...valid, issues: issues.map(issue => issue.org_id === "b" ? { ...issue, [field]: text } : issue) };
    let feedback;
    const streamFn = (model, context) => {
      const error = context.messages.find(message => message.role === "toolResult" && message.isError);
      if (error) feedback = error.content.filter(block => block.type === "text").map(block => block.text).join("");
      return toolStream(model, "submit_risk_synthesis", error ? valid : invalid);
    };
    const result = await runRequest(batch, { env: {}, streamFn });
    const location = field === "summary" ? "综述" : `事项（b / ${field}）`;
    assert.ok(feedback?.includes(location), `${text} 定位有误：${feedback}`);
    assert.ok(feedback.includes(`“${matched}”`), `${text} 命中片段有误：${feedback}`);
    assert.deepEqual(result.issues, valid.issues);
    assert.ok(result.executive_summary.includes(valid.summary));
  }
});

for (const [name, env, expectedPeak, expectedSizes] of [
  ["默认配置", {}, 6, [5, 5, 5, 5, 5, 5, 1]],
  ["自定义配置", { RISK_SYNTH_CONCURRENCY: "2", RISK_SYNTH_BATCH_SIZE: "3" }, 2, [3, 3, 3, 1]],
]) test(`归并并发、分批及输出预算：${name}`, async () => {
  const candidates = Array.from({ length: expectedSizes.reduce((sum, size) => sum + size) }, (_, i) => candidate("org-" + i));
  let active = 0, peak = 0;
  const sizes = [], budgets = [];
  const streamFn = async (model, context, options) => {
    const batch = JSON.parse(context.messages.at(-1).content).candidates;
    sizes.push(batch.length);
    budgets.push([options.maxTokens, model.maxTokens]);
    peak = Math.max(peak, ++active);
    await new Promise(resolve => setImmediate(resolve));
    active--;
    return toolStream(model, "submit_risk_synthesis", {
      summary: "需关注不良变化",
      issues: batch.map(c => ({ org_id: c.org_id, dimension_id: "credit_risk", aspect: "不良变化",
        title: "不良变化", severity: "关注", cause_analysis: "待核实", check_suggestion: "核对明细",
        evidence_ids: [c.signals[0].evidence_id] })),
    });
  };
  await runRequest({ ...request, candidates }, { env, streamFn });
  assert.deepEqual(sizes, expectedSizes);
  assert.equal(peak, expectedPeak);
  for (const [actual, limit] of budgets) assert.equal(actual, Math.min(10000, limit));
});

test("归并拒绝非法并发和批大小", async () => {
  for (const [name, max] of [["RISK_SYNTH_CONCURRENCY", 12], ["RISK_SYNTH_BATCH_SIZE", 20]]) {
    for (const value of ["0", "abc", "99", "1.5", ""]) {
      await assert.rejects(runRequest(request, { env: { [name]: value } }),
        { code: "CONFIG_ERROR", message: `${name}须为1至${max}之间的整数` });
    }
  }
});

test("归并单次默认预算、显式覆盖和整批截止时间", async t => {
  const nativeTimer = globalThis.setTimeout;
  const delays = [];
  t.mock.method(Date, "now", () => 1700000000000);
  t.mock.method(globalThis, "setTimeout", (fn, delay, ...args) => {
    delays.push(delay);
    return nativeTimer(fn, delay, ...args);
  });
  for (const [env, budget, expected] of [
    [{}, 360000, 120000],
    [{ RISK_PI_TIMEOUT_MS: "95000" }, 360000, 95000],
    [{ RISK_PI_TIMEOUT_MS: "95000" }, 1000, 1000],
  ]) {
    delays.length = 0;
    await runRequest({ ...request, budget_ms: budget }, { env });
    assert.ok(delays.includes(expected), JSON.stringify(delays));
  }
});

test("思考模型归并请求获得一万输出 token", async () => {
  const one = { ...request, candidates: [candidate("a")] };
  const { issues } = await runRequest(one, { env: {} });
  const env = { RISK_PI_MODE: "model", RISK_PI_PROVIDER: "deepseek", RISK_PI_MODEL: "deepseek-flash",
    RISK_PI_API_KEY: "offline-test", RISK_PI_THINKING_LEVEL: "high" };
  let observed;
  const streamFn = (model, _context, options) => {
    observed = [model.reasoning, options.maxTokens];
    return toolStream(model, "submit_risk_synthesis", { issues, summary: "需核实" });
  };
  await runRequest(one, { env, streamFn });
  assert.deepEqual(observed, [true, 10000]);
});
