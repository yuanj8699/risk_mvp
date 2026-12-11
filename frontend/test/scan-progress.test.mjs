import assert from 'node:assert/strict';
import test from 'node:test';
import { createScanSubmission, pollScan } from '../src/scan-progress.ts';

test('未确认的提交重用请求号，成功后重试创建新请求', async () => {
  const submit = createScanSubmission();
  const bodies = [];
  const send = async body => {
    bodies.push(body);
    if (bodies.length === 1) throw new Error('连接中断');
    return { id: 'scan', status: 'running' };
  };
  await assert.rejects(submit({ snapshot_id: 'a' }, send));
  assert.equal((await submit({ snapshot_id: 'a' }, send)).status, 'running');
  await submit({ snapshot_id: 'a', retry: true }, send);
  assert.equal(bodies[0].client_request_id, bodies[1].client_request_id);
  assert.notEqual(bodies[1].client_request_id, bodies[2].client_request_id);
  assert.ok(bodies.every(body => body.async_mode === true));
});

test('运行中仅读取状态，终态获取一次详情后停止', async () => {
  const paths = [], states = [];
  const read = async path => {
    paths.push(path);
    if (path.endsWith('/status')) return { status: paths.length === 1 ? 'running' : 'completed' };
    return { id: 'a', status: 'completed' };
  };
  const detail = await new Promise(resolve => pollScan('a', read, value => states.push(value.status), resolve, assert.fail, 1));
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(detail.id, 'a');
  assert.deepEqual(states, ['running', 'completed']);
  assert.deepEqual(paths, ['/api/risk-scans/a/status', '/api/risk-scans/a/status', '/api/risk-scans/a']);
});

test('切换任务后，已发出的详情响应不会覆盖新任务', async () => {
  let deliver, detailStarted;
  const started = new Promise(resolve => { detailStarted = resolve; });
  const finish = [];
  const read = async path => {
    if (path.endsWith('/status')) return { status: 'completed' };
    detailStarted();
    return new Promise(resolve => { deliver = resolve; });
  };
  const cancel = pollScan('old', read, () => {}, value => finish.push(value), assert.fail, 1);
  await started;
  cancel();
  deliver({ id: 'old' });
  await new Promise(resolve => setTimeout(resolve, 5));
  assert.deepEqual(finish, []);
});