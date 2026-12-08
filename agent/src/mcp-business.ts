/** 任务MCP客户端：绑定业务范围、筛选工具、转换错误并管理stdio子进程；执行仅限隔离任务目录。 */
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { ErrorCode, McpError, type Tool } from "@modelcontextprotocol/sdk/types.js";
import type { AgentTool, AgentToolResult } from "@earendil-works/pi-agent-core";
import type { TSchema } from "@earendil-works/pi-ai";
import type { TaskContext } from "./contracts.js";

export const KNOWLEDGE_TOOL = "lookup_indicator_knowledge" as const;
export const BUSINESS_TOOLS = ["search_indicators", "query_metrics", "check_risks", "get_letter_template", KNOWLEDGE_TOOL] as const;
export const LETTER_TOOLS = ["check_risk_rules", "fetch_org_metrics", "run_verified_operator", KNOWLEDGE_TOOL] as const;
export const EXPLORATION_TOOLS = ["search_indicators", "check_risks", "get_letter_template", "write_task_file", "read_task_file", "list_task_files", "execute_python", KNOWLEDGE_TOOL] as const;
export const PLAN_HOST_TOOL = "register_query_plan" as const;
/** 扩展工具名供宿主识别；每个任务仍通过自己的白名单授予调用权限。 */
export const PLUGIN_TOOLS: readonly string[] = [];
export const MCP_TOOL_NAMES = [...new Set([...BUSINESS_TOOLS, ...EXPLORATION_TOOLS, ...LETTER_TOOLS, PLAN_HOST_TOOL, ...PLUGIN_TOOLS])];
export type BusinessToolName = typeof MCP_TOOL_NAMES[number];

export class BusinessToolError extends Error {
  constructor(public code: string, message: string, public recoverable = false) { super(message); }
}

/** 连接时核对所有授权工具；调用方指定可见名称时，按其顺序返回服务端的原始定义。 */
export function selectToolDefinitions(listed: readonly Tool[], allowed: readonly string[], visible?: readonly string[]): Tool[] {
  const authorized = listed.filter(tool => allowed.includes(tool.name));
  if (allowed.some(name => !authorized.some(tool => tool.name === name))) {
    throw new BusinessToolError("SOURCE_ERROR", "MCP业务工具不完整，请检查后端服务版本");
  }
  if (!visible) return authorized;
  return visible.map(name => {
    const definition = authorized.find(tool => tool.name === name);
    if (!definition) throw new BusinessToolError("TOOL_NOT_ALLOWED", "宿主未授权该工具");
    return definition;
  });
}

/** 只传递业务子进程需要的环境变量，绑定宿主提供的任务及行社范围。 */
export function mcpChildEnv(env: NodeJS.ProcessEnv, context: Pick<TaskContext, "run_id">, orgId?: string): Record<string, string> {
  const child: Record<string, string> = { PYTHONUTF8: "1", PYTHONUNBUFFERED: "1", RISK_TASK_RUN_ID: context.run_id };
  if (orgId) child.RISK_TASK_ORG_ID = orgId;
  for (const key of ["RISK_DATABASE_URL", "RISK_SANDBOX_IMAGE", "RISK_TASK_WORKSPACE_DIR", "DOCKER_HOST", "DOCKER_CONTEXT"]) {
    const value = env[key];
    if (value) child[key] = value;
  }
  for (const [key, value] of Object.entries(env)) {
    if (value !== undefined && (key === "RISK_CODEMODE" || key.startsWith("RISK_QUERY_") || key.startsWith("RISK_EXPORT_"))) {
      child[key] = value;
    }
  }
  return child;
}

/** 证据分析绑定单行社，代码探索绑定整批范围；模型始终没有宿主shell/任意文件能力。 */
export class BusinessMcpClient {
  private readonly client = new Client({ name: "risk-pi-agent", version: "0.2.0" });
  private readonly transport: StdioClientTransport;
  private closing?: Promise<void>;
  private definitions: Tool[] = [];

  constructor(env: NodeJS.ProcessEnv, context: Pick<TaskContext, 'run_id'>, orgId: string | undefined, private readonly deadline: number,
    private readonly allowedTools: readonly BusinessToolName[] = BUSINESS_TOOLS) {
    if (!env.RISK_PYTHON_EXECUTABLE || !env.RISK_PROJECT_ROOT) {
      throw new BusinessToolError("CONFIG_ERROR", "MCP需要RISK_PYTHON_EXECUTABLE和RISK_PROJECT_ROOT");
    }
    this.transport = new StdioClientTransport({
      command: env.RISK_PYTHON_EXECUTABLE,
      args: ["-m", "backend.mcp_server"], cwd: env.RISK_PROJECT_ROOT,
      env: mcpChildEnv(env, context, orgId),
      stderr: "ignore",
    });
  }

  private options(signal?: AbortSignal) {
    if (signal?.aborted || Date.now() >= this.deadline) throw new BusinessToolError("TIMEOUT", "MCP任务已取消或超时");
    return { signal, timeout: Math.max(1, this.deadline - Date.now()) };
  }

  async connect(signal?: AbortSignal): Promise<void> {
    try {
      await this.client.connect(this.transport, this.options(signal));
      const listed = await this.client.listTools({}, this.options(signal));
      this.definitions = selectToolDefinitions(listed.tools, this.allowedTools);
    } catch (error) {
      await this.close();
      if (error instanceof BusinessToolError) throw error;
      throw new BusinessToolError(signal?.aborted || Date.now() >= this.deadline ? "TIMEOUT" : "SOURCE_ERROR", "MCP业务服务连接失败或超时");
    }
  }

  /** schema/说明直接来自MCP服务，客户端只筛选白名单并绑定Pi执行入口。 */
  definitionsFor(names: readonly BusinessToolName[]): Tool[] {
    return selectToolDefinitions(this.definitions, this.definitions.map(tool => tool.name), names);
  }

  tools(execute: (name: BusinessToolName, args: Record<string, unknown>) => Promise<AgentToolResult>, visible = this.allowedTools): AgentTool[] {
    return this.definitionsFor(visible.filter(name => name !== PLAN_HOST_TOOL)).map(tool => ({
      name: tool.name, label: tool.title ?? tool.name, description: tool.description ?? tool.name,
      // Pi支持标准JSON Schema，MCP SDK已校验inputSchema的对象结构。
      parameters: tool.inputSchema as TSchema,
      execute: async (_, args) => execute(tool.name as BusinessToolName, args as Record<string, unknown>),
    }));
  }

  async call(name: BusinessToolName, args: Record<string, unknown>, signal?: AbortSignal): Promise<Record<string, unknown>> {
    if (!this.allowedTools.includes(name)) throw new BusinessToolError("TOOL_NOT_ALLOWED", "宿主未授权该工具");
    try {
      const result = await this.client.callTool({ name, arguments: args }, undefined, this.options(signal));
      const content = Array.isArray(result.content) ? result.content : [];
      const text = content.filter(block => block.type === "text").map(block => block.text).join("\n");
      let data: unknown = result.structuredContent;
      if (!data) {
        try { data = JSON.parse(text); }
        catch {
          if (result.isError && /\d+ validation errors? for|input validation error|validation failed|invalid arguments/i.test(text)) {
            throw new BusinessToolError("INVALID_ARGUMENT", "MCP参数校验失败，请按工具schema修正输入", true);
          }
          throw new BusinessToolError("SOURCE_ERROR", "MCP业务服务未返回有效JSON结果");
        }
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) throw new BusinessToolError("SOURCE_ERROR", "MCP业务结果格式错误");
      const body = data as Record<string, unknown>;
      // 核验层的 blocked 是完整业务结果；其中的口径错误及建议须原样交给模型。
      if (result.isError || (body.error && !(name === "run_verified_operator" && body.status === "blocked"))) {
        const failure = body.error as { code?: string; message?: string } | undefined;
        const code = failure?.code ?? "SOURCE_ERROR";
        const recoverable = ["INVALID_ARGUMENT", "UNKNOWN_INDICATOR", "SCOPE_VIOLATION", "VALIDATION_ERROR",
          "FILE_NOT_FOUND", "PATH_VIOLATION", "OUTPUT_LIMIT", "WORKSPACE_BUSY"].includes(code);
        // WorkspaceError已由后端整理为安全说明；环境不可用仍终止任务，不能冒充数据查询失败。
        const safeMessage = recoverable || ["SANDBOX_UNAVAILABLE", "SANDBOX_ACTIVE", "QUERY_BUDGET_EXCEEDED", "RATE_LIMITED", "QUERY_CONCURRENCY", "GLOBAL_CONCURRENCY", "EXPORT_BUDGET_EXCEEDED", "QUERY_TIMEOUT", "CANCELLED", "CONFIG_ERROR"].includes(code);
        const message = safeMessage ? (failure?.message ?? "任务工具不可用，请检查运行条件或参数") : "MCP数据源不可用或查询失败";
        throw new BusinessToolError(code, message, recoverable);
      }
      return body;
    } catch (error) {
      if (error instanceof BusinessToolError) throw error;
      if (error instanceof McpError && error.code === ErrorCode.InvalidParams) {
        throw new BusinessToolError("INVALID_ARGUMENT", "MCP参数校验失败，请按工具schema修正输入", true);
      }
      throw new BusinessToolError(signal?.aborted || Date.now() >= this.deadline ? "TIMEOUT" : "SOURCE_ERROR", "MCP查询失败或超时，未使用不完整结果");
    }
  }

  /** SDK先关闭stdin，再按时限终止子进程；重复close复用同一次清理。 */
  close(): Promise<void> {
    return this.closing ??= this.client.close();
  }
}
