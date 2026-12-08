import assert from "node:assert/strict";
import test from "node:test";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import { runRequest, validateRequest } from "../dist/runtime.js";

const request = {
  operation: "rewrite_letter_selection", budget_ms: 5000, org_name: "甲农商银行",
  selected_text: "总体来看，贷款不良率为2.30%，建议进一步加强核查。",
  instruction: "更精炼", surrounding_context: "一、资产质量\n总体来看，贷款不良率为2.30%，建议进一步加强核查。",
  evidence: [{ indicator_name: "贷款不良率", value_display: "2.30%", data_date: "2026-09-30" }],
  knowledge: { global_rules: ["比率保留两位小数。"], count: 1, indicators: [{ name: "五级不良贷款率" }] },
};

test("demo 改写按指令仅修改选段，保留数值，离线返回确定性结果", async () => {
  const result = await runRequest(request, { env: {} });
  assert.equal(result.rewritten_text, "贷款不良率为2.30%，建议加强核查。");
  assert.equal(result.runtime.llm_connected, false);
  assert.equal(result.runtime.tool_calls, 0);
  const stronger = await runRequest({ ...request, instruction: "督促语气更有力" }, { env: {} });
  assert.equal(stronger.rewritten_text, "贷款不良率为2.30%，应当加强核查。");
});

test("局部改写的输入按 Unicode 字符校验", () => {
  assert.equal(validateRequest({ ...request, selected_text: "𠀀".repeat(4000) }).selected_text.length, 8000);
  for (const invalid of [{ selected_text: "𠀀".repeat(4001) }, { instruction: " " }, { instruction: "改".repeat(501) },
    { selected_text: "" }, { surrounding_context: "字".repeat(30001) }, { evidence: [null] }, { budget_ms: 0 }]) {
    assert.throws(() => validateRequest({ ...request, ...invalid }), { code: "INVALID_INPUT" });
  }
});

test("模型替身仅接收本次选段与证据，只采纳完整纯文本", async () => {
  let reply = "贷款不良率为2.30%。";
  const streamFn = (model, context) => {
    const payload = JSON.parse(context.messages.at(-1).content);
    assert.deepEqual(payload.evidence, request.evidence);
    assert.deepEqual(payload.knowledge, request.knowledge);
    assert.equal(payload.selected_text, request.selected_text);
    assert.equal(payload.surrounding_context, request.surrounding_context);
    assert.equal(payload.instruction, request.instruction);
    const stream = createAssistantMessageEventStream();
    const message = { role: "assistant", api: model.api, provider: model.provider, model: model.id,
      content: [{ type: "thinking", thinking: "内部推理" }, { type: "text", text: reply }],
      stopReason: "stop", timestamp: Date.now(),
      usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } } };
    stream.push({ type: "done", reason: "stop", message });
    return stream;
  };
  const result = await runRequest(request, { env: {}, streamFn });
  assert.equal(result.rewritten_text, reply);
  reply = "```text\n贷款不良率为2.30%。\n```";
  await assert.rejects(runRequest(request, { env: {}, streamFn }), { code: "INVALID_OUTPUT" });
});
