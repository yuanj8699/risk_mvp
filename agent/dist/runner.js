/** Python调用入口：stdin读取单个JSON请求，stdout返回单个结果；负责取消与错误脱敏。 */
import { RiskAgentError, runRequest } from "./runtime.js";
import { safeError } from "./model-tap.js";
// 每个进程处理一个请求；stdout只写JSON协议，不混入日志、密钥或模型原始响应。
const abort = new AbortController();
const cancel = () => abort.abort();
process.once("SIGTERM", cancel);
process.once("SIGINT", cancel);
// 父进程意外退出时结束查询；硬终止Node的场景由MCP的stdin EOF关闭后端。
const parentPid = process.ppid;
const parentWatch = setInterval(() => {
    try {
        process.kill(parentPid, 0);
    }
    catch {
        cancel();
    }
}, 1000).unref();
try {
    const chunks = [];
    let bytes = 0;
    for await (const chunk of process.stdin) {
        bytes += chunk.length;
        // 全辖归档含多期证据，允许宿主一次传入完整证据；模型仍只能逐页检索。
        if (bytes > 128 * 1024 * 1024) {
            throw new RiskAgentError("INVALID_INPUT", "Agent请求超过128MB");
        }
        chunks.push(chunk);
    }
    let request;
    try {
        request = JSON.parse(Buffer.concat(chunks).toString("utf8").replace(/^\uFEFF/, ""));
    }
    catch {
        throw new RiskAgentError("INVALID_INPUT", "Agent输入不是有效JSON");
    }
    process.stdout.write(JSON.stringify(await runRequest(request, { signal: abort.signal })) + "\n");
}
catch (error) {
    const safe = error instanceof RiskAgentError
        ? error
        : new RiskAgentError("RUNTIME_ERROR", "Pi运行时执行失败；请检查已安装依赖与本地配置");
    const info = safe.error_info;
    const cleaned = safeError(info, [process.env.RISK_PI_API_KEY ?? ""]);
    const response = { error: { ...info, code: cleaned.code, message: cleaned.message }, diagnostics: safe.diagnostics ?? { trace: [] } };
    process.stdout.write(JSON.stringify(response) + "\n");
    process.exitCode = 1;
}
finally {
    clearInterval(parentWatch);
    process.removeListener("SIGTERM", cancel);
    process.removeListener("SIGINT", cancel);
}
