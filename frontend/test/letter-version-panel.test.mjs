import assert from 'node:assert/strict';
import { setImmediate as flush } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';

// 挂载工作台正式报告组件。DOM 使用真实 Range，HTTP 使用固定版本及改写回包。
const dir = fileURLToPath(new URL('../', import.meta.url));
const bundle = await build({
  absWorkingDir: dir, bundle: true, write: false, platform: 'browser', format: 'iife',
  resolveExtensions: ['.ts', '.mjs', '.js'], loader: { '.css': 'empty' },
  alias: { vue: 'vue/dist/vue.esm-bundler.js' },
  define: { 'process.env.NODE_ENV': '"production"', __VUE_OPTIONS_API__: 'true', __VUE_PROD_DEVTOOLS__: 'false', __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: 'false' },
  stdin: { resolveDir: dir, contents: `
    import { createApp } from 'vue';
    import { SocietyPanel } from './src/detail-panel';
    window.mountReport = () => createApp(SocietyPanel, {
      report: true, runId: 'run', society: { org_id: 'bank', case_id: 'case', org_name: '测试行', issues: [] }
    }).mount('#app');` },
});
const original = '风险提示函\r\n  请逐项核实。\r\n\r\n| 指标 | 要求 |\r\n| --- | --- |\r\n| 指标甲 | 请逐项核实。 |';
const letter = { id: 'one', content: original, revision: 1, status: 'draft' };
const path = '/api/letters/one';
const counts = { added_chars: 2, deleted_chars: 1, changed: true };
const version = (revision, source_label, rating = null) => ({
  revision, source_label, rating, created_at: '2026-11-20T08:00:00Z', diff_summary: counts,
});
const initialArchive = { letter, versions: [version(1, 'AI 初稿')], feedback_events: [] };

async function mount(t) {
  const dom = new JSDOM('<div id="app"></div>', { url: 'http://workbench.local', runScripts: 'outside-only' });
  t.after(() => dom.window.close());
  const { window } = dom, doc = window.document;
  const requests = [];
  const routes = new Map([
    ['/api/cases/case', () => ({ letter, letter_eligible: true, evidence: [] })],
    [path + '/versions', () => initialArchive],
  ]);
  Object.assign(window, { Headers, Response, matchMedia: () => ({ matches: false, addListener() {}, removeListener() {} }) });
  window.fetch = async (url, options = {}) => {
    const body = options.body && JSON.parse(options.body);
    requests.push({ url, body, method: options.method || 'GET' });
    const handler = routes.get(url);
    return handler ? Response.json(await handler(body)) : Response.json({ detail: '未配置的测试路径 ' + url }, { status: 404 });
  };
  window.eval(bundle.outputFiles[0].text);
  window.mountReport();
  await flush();
  const button = (label, root = doc) => {
    const el = [...root.querySelectorAll('button')].find(b => b.textContent.trim() === label);
    assert.ok(el, '找不到按钮 ' + label);
    return el;
  };
  const click = async (label, root) => {
    const el = button(label, root);
    assert.equal(el.disabled, false, label);
    el.click();
    await flush();
  };
  return { window, doc, routes, requests, click };
}

test('报告操作栏、导出菜单、版本比较与恢复确认', async t => {
  const { doc, window, routes, requests, click } = await mount(t);
  assert.deepEqual([...doc.querySelectorAll('.rd-actions button')].map(b => b.textContent.trim()),
    ['导出 ▾', '编辑修订', '重新生成', '查看版本差异', '刷新报告']);
  assert.match(doc.querySelector('.rd-versions').textContent, /当前仅 v1 初稿/);
  await click('导出 ▾');
  assert.equal(doc.querySelector('.rd-export-menu a').getAttribute('href'), path + '/download.docx');
  assert.equal(doc.querySelector('.rd-export-menu button').textContent, '导出 Markdown (.md)');
  doc.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' }));
  await flush();
  assert.equal(doc.querySelector('.rd-export-menu'), null);
  await click('导出 ▾');
  doc.body.click();
  await flush();
  assert.equal(doc.querySelector('.rd-export-menu'), null);

  const second = { ...letter, revision: 2, content: '人工修订正文' };
  const versions = [version(2, '人工修订'), version(1, 'AI 初稿')];
  routes.set('/api/cases/case', () => ({ letter: second, letter_eligible: true, evidence: [] }));
  routes.set(path + '/versions', () => ({ versions, feedback_events: [] }));
  routes.set(path + '/diff?from_rev=1&to_rev=2', () => ({
    ops: [{ type: 'delete', text: '删' }, { type: 'insert', text: '新增' }], summary: counts,
  }));
  await click('刷新报告');
  assert.deepEqual([...doc.querySelectorAll('.rd-compare-controls select')].map(s => s.value), ['1', '2']);
  assert.equal(doc.querySelector('.rd-diff-text del').textContent, '删');
  assert.equal(doc.querySelector('.rd-diff-text ins').textContent, '新增');
  const oldRow = doc.querySelectorAll('.rd-history li')[1];
  routes.set(path + '/feedback', () => {
    versions[1].rating = 'good';
    return { letter: second, event: { rating: 'good' } };
  });
  await click('👍 好', oldRow);
  assert.deepEqual(requests.find(r => r.url.endsWith('/feedback')).body, { revision: 1, rating: 'good' });
  assert.match(oldRow.querySelector('.rd-history-meta').textContent, /👍 好/);
  window.confirm = () => false;
  await click('恢复此版', oldRow);
  assert.ok(!requests.some(r => r.url.endsWith('/restore')));
  window.confirm = () => true;
  routes.set(path + '/restore', () => {
    versions.unshift(version(3, '版本恢复'));
    return { ...letter, revision: 3 };
  });
  routes.set(path + '/diff?from_rev=2&to_rev=3', () => ({
    ops: [{ type: 'delete', text: second.content }, { type: 'insert', text: original }], summary: counts,
  }));
  await click('恢复此版', oldRow);
  assert.deepEqual(requests.find(r => r.url.endsWith('/restore')).body, { expected_revision: 2, target_revision: 1 });
  assert.match(doc.querySelector('.rd-version').textContent, /v3/);
  assert.equal(doc.querySelector('.rd-document h2').textContent, '风险提示函');
});

test('编辑中的选区先保存人工修订，再基于新版本发起改写', async t => {
  const { doc, window, routes, requests, click } = await mount(t);
  await click('编辑修订');
  const editor = doc.querySelector('.rd-editor');
  const content = '  新增核查要求\n新增核查要求  ';
  editor.value = content;
  editor.dispatchEvent(new window.Event('input'));
  editor.focus();
  const start = content.lastIndexOf('新增核查');
  editor.setSelectionRange(start, start + 4);
  editor.dispatchEvent(new window.Event('select'));
  await flush();
  window.confirm = () => false;
  await click('发给 AI 修改', doc.querySelector('.rd-selection-tools'));
  assert.equal(requests.some(r => r.method === 'PATCH'), false);
  window.confirm = () => true;
  routes.set(path, () => ({ ...letter, content: content.trim(), revision: 2 }));
  routes.set(path + '/versions', () => ({ versions: [version(2, '人工修订'), version(1, 'AI 初稿')], feedback_events: [] }));
  routes.set(path + '/diff?from_rev=1&to_rev=2', () => ({ ops: [], summary: counts }));
  await click('发给 AI 修改', doc.querySelector('.rd-selection-tools'));
  assert.deepEqual(requests.find(r => r.method === 'PATCH').body, { content, expected_revision: 1 });
  assert.equal(doc.querySelector('.rd-versions blockquote').textContent, '新增核查');
  await click('更精炼');
  routes.set(path + '/ai-rewrite', () => ({ event_id: 'ev', from_revision: 2, rewritten_text: '核查', diff_ops: [],
    summary: counts, occurrence_index: 1 }));
  await click('发给 AI 修改', doc.querySelector('.rd-versions'));
  assert.deepEqual(requests.find(r => r.url.endsWith('/ai-rewrite')).body,
    { expected_revision: 2, selected_text: '新增核查', occurrence_index: 1, instruction: '更精炼' });
  await click('查看版本差异');
  assert.equal(doc.querySelector('.rd-version-tabs button').getAttribute('aria-pressed'), 'true');
});

for (const rating of ['good', 'bad']) {
  test('重复片段划词、改写预览与反馈 · ' + rating, async t => {
    const { doc, window, routes, requests, click } = await mount(t);
    const selection = '请逐项核实', rewritten = '请核实';
    if (rating === 'good') {
      // 表格中的同名片段是正文的第二次出现。
      const cell = doc.querySelectorAll('.rd-document td')[1];
      const range = doc.createRange();
      range.setStart(cell.firstChild, 0);
      range.setEnd(cell.firstChild, selection.length);
      doc.getSelection().addRange(range);
      doc.dispatchEvent(new window.Event('selectionchange'));
    } else {
      await click('编辑修订');
      const editor = doc.querySelector('.rd-editor');
      editor.focus();
      const start = editor.value.lastIndexOf(selection);
      editor.setSelectionRange(start, start + selection.length);
      editor.dispatchEvent(new window.Event('select'));
    }
    await flush();
    assert.match(doc.querySelector('.rd-selection-tools').textContent, /已选中 5 字/);
    await click('发给 AI 修改', doc.querySelector('.rd-selection-tools'));
    assert.equal(doc.querySelector('.rd-versions blockquote').textContent, selection);
    assert.equal(doc.activeElement, doc.querySelector('.rd-instruction-label textarea'));
    await click('更精炼');
    const diff_ops = [{ type: 'equal', text: '请' }, { type: 'delete', text: '逐项' }, { type: 'equal', text: '核实' }];
    const proposal = { event_id: 'ev', from_revision: 1, rewritten_text: rewritten, diff_ops,
      summary: { added_chars: 0, deleted_chars: 2, changed: true }, occurrence_index: 1 };
    routes.set(path + '/ai-rewrite', () => proposal);
    await click('发给 AI 修改', doc.querySelector('.rd-versions'));
    assert.deepEqual(requests.find(r => r.url.endsWith('/ai-rewrite')).body,
      { selected_text: selection, instruction: '更精炼', occurrence_index: 1, expected_revision: 1 });
    assert.equal(doc.querySelector('.rd-proposal del').textContent, '逐项');
    assert.equal(doc.querySelector('.rd-final-text').textContent, rewritten);
    const note = doc.querySelector('.rd-proposal textarea');
    note.value = '保留核实要求';
    note.dispatchEvent(new window.Event('input'));
    const accepted = rating === 'good';
    const event = { ...proposal, to_revision: accepted ? 2 : null, rating, selected_text: selection,
      source_type: 'ai_rewrite', instruction: '更精炼', feedback_note: note.value, created_at: '2026-11-20T08:01:00Z' };
    const saved = accepted ? { ...letter, revision: 2, content: original.replace('指标甲 | ' + selection, '指标甲 | ' + rewritten) } : letter;
    routes.set(path + '/feedback', () => ({ letter: saved, event }));
    routes.set(path + '/versions', () => ({ versions: accepted ? [version(2, 'AI 局部改写', rating), version(1, 'AI 初稿')] : initialArchive.versions, feedback_events: [event] }));
    routes.set(path + '/diff?from_rev=1&to_rev=2', () => ({ ops: diff_ops, summary: proposal.summary }));
    await click(accepted ? '👍 好（采纳并保存新版本）' : '👎 不好（拒绝）');
    assert.deepEqual(requests.find(r => r.url.endsWith('/feedback')).body,
      { event_id: 'ev', rating, apply: accepted, expected_revision: 1, occurrence_index: 1, note: note.value });
    const feedback = doc.querySelector('.rd-feedback-history article');
    assert.match(feedback.textContent, accepted ? /👍 好/ : /已拒绝/);
    assert.equal(feedback.querySelector('del').textContent, '逐项');
    assert.match(doc.querySelector('.rd-version').textContent, accepted ? /v2/ : /v1/);
    if (accepted) assert.equal(doc.querySelectorAll('.rd-document td')[1].textContent, rewritten + '。');
    else assert.equal(doc.querySelector('.rd-editor').value, original.replaceAll('\r\n', '\n'));
  });
}
