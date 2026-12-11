import type { RiskScan, ScanStatus } from './scan-types';
/** 保存未确认提交的请求标识，同一表单在网络中断后可以安全重发。 */
export function createScanSubmission() {
  let pending: { key: string; id: string } | undefined;
  return async function submit<T>(body: object, send: (body: object) => Promise<T>) {
    const key = JSON.stringify(body);
    if (key !== pending?.key) pending = { key, id: Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('') };
    const result = await send({ ...body, async_mode: true, client_request_id: pending!.id });
    pending = undefined;
    return result;
  };
}

/** 顺序读取状态，切换任务时取消，终态交给详情页接管。 */
export function pollScan(id: string, read: <T>(path: string, options: RequestInit) => Promise<T>,
  progress: (value: ScanStatus) => void, finished: (value: RiskScan) => void,
  onError: (error: unknown) => void, delay = 2000) {
  const path = '/api/risk-scans/' + encodeURIComponent(id);
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  async function tick() {
    try {
      const options = { signal: controller.signal };
      const status = await read<ScanStatus>(path + '/status', options);
      if (controller.signal.aborted) return;
      progress(status);
      if (status.status !== 'running') {
        const detail = await read<RiskScan>(path, options);
        if (!controller.signal.aborted) finished(detail);
        return;
      }
    } catch (err) {
      if (!controller.signal.aborted) onError(err);
    }
    if (!controller.signal.aborted) timer = setTimeout(tick, delay);
  }
  void tick();
  return () => { controller.abort(); clearTimeout(timer); };
}
