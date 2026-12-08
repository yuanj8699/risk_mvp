import test from "node:test";
import assert from "node:assert/strict";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import {
  BusinessMcpClient, PLAN_HOST_TOOL, mcpChildEnv, selectToolDefinitions,
} from "../dist/mcp-business.js";

const listed = ["read_sample", PLAN_HOST_TOOL, "unrelated", "describe_sample"].map(name => ({
  name, description: name, inputSchema: { type: "object" },
}));
const allowed = ["describe_sample", "read_sample", PLAN_HOST_TOOL];

test("扩展工具沿用授权检查并保留服务端定义及请求顺序", () => {
  assert.deepEqual(selectToolDefinitions(listed, allowed), [listed[0], listed[1], listed[3]]);
  assert.deepEqual(selectToolDefinitions(listed, allowed, ["describe_sample", "read_sample"]), [listed[3], listed[0]]);
  assert.deepEqual(selectToolDefinitions(listed, allowed, []), []);
  assert.throws(() => selectToolDefinitions(listed, [...allowed, "missing"]), { code: "SOURCE_ERROR" });
  assert.throws(() => selectToolDefinitions(listed, allowed, ["unrelated"]), { code: "TOOL_NOT_ALLOWED" });
});

test("宿主可以读取登记工具定义，模型仅看到授权的业务工具", async t => {
  t.mock.method(Client.prototype, "connect", async () => {});
  t.mock.method(Client.prototype, "listTools", async () => ({ tools: listed }));
  const client = new BusinessMcpClient({ RISK_PYTHON_EXECUTABLE: "python", RISK_PROJECT_ROOT: "." },
    { run_id: "test-run" }, undefined, Date.now() + 10000, allowed);
  assert.deepEqual(client.definitionsFor([]), []);
  assert.throws(() => client.definitionsFor(["read_sample"]), { code: "TOOL_NOT_ALLOWED" });
  await client.connect();
  assert.deepEqual(client.definitionsFor([PLAN_HOST_TOOL]), [listed[1]]);
  assert.deepEqual(client.tools(() => {}).map(tool => tool.name), ["describe_sample", "read_sample"]);
});

test("子进程仅继承允许的配置，任务和机构由宿主绑定", () => {
  const forwarded = {
    RISK_DATABASE_URL: "sqlite://", RISK_SANDBOX_IMAGE: "sample-image", RISK_TASK_WORKSPACE_DIR: "workspace",
    DOCKER_HOST: "sample-host", DOCKER_CONTEXT: "sample-context", RISK_CODEMODE: "1",
    RISK_QUERY_LIMIT: "", RISK_EXPORT_LIMIT: "3",
  };
  const env = { ...forwarded, RISK_TASK_RUN_ID: "ambient-run", RISK_TASK_ORG_ID: "ambient-org",
    RISK_MODEL_API_KEY: "sample", PATH: "sample-path", PYTHONUTF8: "0", RISK_EXPORT_UNSET: undefined };
  const context = { run_id: "selected-run" };
  const expected = { ...forwarded, PYTHONUTF8: "1", PYTHONUNBUFFERED: "1", RISK_TASK_RUN_ID: context.run_id };
  assert.deepEqual(mcpChildEnv(env, context), expected);
  assert.deepEqual(mcpChildEnv(env, context, "selected-org"), { ...expected, RISK_TASK_ORG_ID: "selected-org" });
});
