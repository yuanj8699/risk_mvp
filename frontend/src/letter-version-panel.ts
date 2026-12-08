/** 报告版本侧栏。选区以归档正文的精确位置定位，采纳提案才会写入新版本。 */
import { computed, defineComponent, nextTick, onBeforeUnmount, ref, watch, type PropType } from 'vue';
import { api, ApiError, send } from './api';
import { reportState } from './report-state';
import { dateTime, type Letter } from './workbench-tasks';

export interface ReportSelection { text: string; occurrence_index: number }
type Tab = 'diff' | 'rewrite';
type Rating = 'good' | 'bad';
interface DiffOp { type: 'equal' | 'delete' | 'insert'; text: string }
interface Summary { added_chars: number; deleted_chars: number; changed: boolean }
interface Diff { ops: DiffOp[]; summary: Summary }
interface Version {
  revision: number; source_label: string; created_at: string; diff_summary: Summary;
  rating: Rating | null; feedback_note: string | null;
}
interface FeedbackEvent {
  event_id: string; from_revision: number | null; to_revision: number | null; source_type: string;
  selected_text: string | null; instruction: string | null; diff_ops: DiffOp[];
  rating: Rating | null; feedback_note: string | null; created_at: string;
}
interface Archive { versions: Version[]; feedback_events: FeedbackEvent[] }
interface Proposal {
  event_id: string; from_revision: number; rewritten_text: string; diff_ops: DiffOp[];
  summary: Summary; occurrence_index: number;
}

function selectedAt(content: string, start: number, end: number): ReportSelection | null {
  if (start < 0 || end <= start || end > content.length) return null;
  const text = content.slice(start, end);
  if (Array.from(text.trim()).length < 2) return null;
  let occurrence_index = 0;
  for (let pos = content.indexOf(text); pos >= 0 && pos < start; pos = content.indexOf(text, pos + 1)) occurrence_index++;
  return { text, occurrence_index };
}

/** textarea 会把 CRLF 显示为 LF，保存及定位仍使用归档里的原文。 */
export function readEditorSelection(content: string, start: number, end: number) {
  function sourceIndex(offset: number) {
    for (let i = content.indexOf('\r\n'); i >= 0 && i < offset; i = content.indexOf('\r\n', i + 2)) offset++;
    return offset;
  }
  return selectedAt(content, sourceIndex(start), sourceIndex(end));
}

/** 用首尾元素的源偏移还原 Markdown 表格、段间空行和缩进。 */
export function readReportSelection(element: HTMLElement, content: string): ReportSelection | null {
  if (element.tagName === 'TEXTAREA') {
    const editor = element as HTMLTextAreaElement;
    return readEditorSelection(content, editor.selectionStart, editor.selectionEnd);
  }
  const selection = element.ownerDocument.getSelection();
  if (!selection?.rangeCount || selection.isCollapsed) return null;
  const range = selection.getRangeAt(0);
  if (!element.contains(range.startContainer) || !element.contains(range.endContainer)) return null;
  function sourceOffset(node: Node, offset: number, leading: boolean) {
    const leaf = (node.nodeType === 1 ? node as Element : node.parentElement)?.closest<HTMLElement>('[data-source-start]');
    if (leaf) {
      const prefix = range.cloneRange();
      prefix.selectNodeContents(leaf);
      prefix.setEnd(node, offset);
      return Number(leaf.dataset.sourceStart) + prefix.toString().length;
    }
    // 浏览器的全选或拖到块边界可能把端点放在 article 或 table 元素。
    const candidates = Array.from(element.querySelectorAll<HTMLElement>('[data-source-start]'));
    const boundary = (leading ? candidates : candidates.reverse()).find(el => range.intersectsNode(el));
    return boundary ? Number(boundary.dataset.sourceStart) + (leading ? 0 : boundary.textContent!.length) : -1;
  }
  return selectedAt(content, sourceOffset(range.startContainer, range.startOffset, true),
    sourceOffset(range.endContainer, range.endOffset, false));
}

const DiffText = defineComponent({
  name: 'DiffText',
  props: { ops: { type: Array as PropType<DiffOp[]>, required: true } },
  setup(props) {
    const expanded = ref(false);
    watch(() => props.ops, () => { expanded.value = false; });
    const segments = computed(() => props.ops.map(op => {
      if (op.type !== 'equal' || op.text.length <= 180) return { ...op, compact: op.text, hidden: 0 };
      const chars = Array.from(op.text);
      if (chars.length <= 180) return { ...op, compact: op.text, hidden: 0 };
      const hidden = chars.length - 96;
      const compact = chars.slice(0, 48).join('') + '〔省略 ' + hidden + ' 字相同内容〕' + chars.slice(-48).join('');
      return { ...op, compact, hidden };
    }));
    const collapsible = computed(() => segments.value.some(op => op.hidden > 0));
    return { expanded, segments, collapsible };
  },
  template: `<div><div class="rd-diff-text" aria-label="文本差异"><template v-for="(op, index) in segments" :key="index"><del v-if="op.type==='delete'">{{op.text}}</del><ins v-else-if="op.type==='insert'">{{op.text}}</ins><span v-else>{{expanded ? op.text : op.compact}}</span></template></div><button v-if="collapsible" class="rd-diff-context" :aria-expanded="expanded" @click="expanded=!expanded">{{expanded?'收起相同文本':'展开完整上下文'}}</button></div>`,
});

export const LetterVersionPanel = defineComponent({
  name: 'LetterVersionPanel',
  components: { DiffText },
  props: {
    letter: { type: Object as PropType<Letter>, required: true },
    tab: { type: String as PropType<Tab>, default: 'diff' },
    selection: Object as PropType<ReportSelection | null>,
    editDirty: Boolean,
  },
  emits: ['letter', 'close', 'clear-selection', 'update:tab'],
  setup(props, { emit }) {
    const versions = ref<Version[]>([]), events = ref<FeedbackEvent[]>([]);
    const from = ref(0), to = ref(0), diff = ref<Diff | null>(null);
    const loading = ref(false), comparing = ref(false), action = ref('');
    const readError = ref(''), diffError = ref(''), actionError = ref(''), notice = ref('');
    const instruction = ref(''), note = ref(''), instructionBox = ref<HTMLTextAreaElement | null>(null);
    const proposal = ref<Proposal | null>(null);
    const path = computed(() => '/api/letters/' + encodeURIComponent(props.letter.id));
    const editable = computed(() => reportState(props.letter.status).editable && !props.editDirty);
    const shortcuts = ['更精炼', '补充关联指标抓手', '改为客观事实陈述', '督促语气更有力'];
    const lengthOK = computed(() => !!props.selection && Array.from(props.selection.text).length <= 4000);
    let historyRequest = 0, diffRequest = 0, mounted = true;
    onBeforeUnmount(() => { mounted = false; historyRequest++; diffRequest++; });
    const message = (e: unknown) => e instanceof Error ? e.message : String(e);
    async function load(reset: boolean) {
      const request = ++historyRequest;
      loading.value = true;
      readError.value = '';
      try {
        const data = await api<Archive>(path.value + '/versions');
        if (request !== historyRequest) return;
        versions.value = data.versions;
        events.value = data.feedback_events;
        if (reset) {
          from.value = data.versions[1]?.revision ?? 0;
          to.value = data.versions[0]?.revision ?? 0;
        }
      } catch (e) {
        if (request === historyRequest) readError.value = message(e);
      } finally {
        if (request === historyRequest) loading.value = false;
      }
    }
    async function compare() {
      const request = ++diffRequest;
      diff.value = null;
      diffError.value = '';
      comparing.value = !!from.value && !!to.value;
      if (!comparing.value) return;
      try {
        const result = await api<Diff>(path.value + '/diff?from_rev=' + from.value + '&to_rev=' + to.value);
        if (request === diffRequest) diff.value = result;
      } catch (e) {
        if (request === diffRequest) diffError.value = message(e);
      } finally {
        if (request === diffRequest) comparing.value = false;
      }
    }
    watch([from, to], compare);
    watch(() => props.letter, (letter, previous) => {
      const changed = previous?.revision !== letter.revision;
      if (changed) {
        if (props.selection) emit('clear-selection');
        proposal.value = null;
        actionError.value = '';
      }
      // 同一正文版本也可能有来自其他窗口的反馈，刷新报告时一并回读。
      void load(changed);
    }, { immediate: true });
    watch(() => props.selection, async () => {
      proposal.value = null;
      instruction.value = note.value = actionError.value = '';
      if (props.selection) {
        notice.value = '';
        await nextTick();
        instructionBox.value?.focus();
      }
    }, { immediate: true });

    // 版本、行社切换后忽略旧请求；所有写操作的版本冲突仍由服务端裁决。
    async function perform(kind: string, work: (current: () => boolean) => Promise<void>) {
      if (action.value) return;
      const revision = props.letter.revision;
      const current = () => mounted && props.letter.revision === revision;
      action.value = kind;
      actionError.value = notice.value = '';
      try {
        await work(current);
      } catch (e) {
        if (current()) actionError.value = message(e) + (e instanceof ApiError && e.status === 409 ? '。请刷新报告后重试。' : '');
      } finally {
        if (mounted) action.value = '';
      }
    }
    function compareVersion(rev: number) {
      const previous = versions.value.find(v => v.revision < rev);
      from.value = previous?.revision ?? rev;
      to.value = previous ? rev : versions.value[0].revision;
    }
    function restore(revision: number) {
      if (!editable.value || !window.confirm('将 v' + revision + ' 的正文恢复为新版本？')) return;
      void perform('restore', async current => {
        const result = await send<Letter>(path.value + '/restore', { expected_revision: props.letter.revision, target_revision: revision });
        if (current()) { emit('letter', result); notice.value = '已恢复为 v' + result.revision; }
      });
    }
    function rewrite() {
      const selected = props.selection;
      if (!selected || !instruction.value.trim() || !lengthOK.value || !editable.value) return;
      void perform('rewrite', async current => {
        proposal.value = null;
        note.value = '';
        const result = await send<Proposal>(path.value + '/ai-rewrite', {
          expected_revision: props.letter.revision, selected_text: selected.text,
          occurrence_index: selected.occurrence_index, instruction: instruction.value.trim(),
        });
        if (!current()) return;
        if (selected === props.selection) proposal.value = result;
        await load(false);
      });
    }
    function rate(rating: Rating, revision?: number) {
      const p = proposal.value;
      if (!revision && (!p || (rating === 'good' && !editable.value))) return;
      const apply = !revision && rating === 'good';
      const body = revision ? { revision, rating } : {
        event_id: p!.event_id, rating, apply, expected_revision: p!.from_revision,
        occurrence_index: p!.occurrence_index, note: note.value.trim() || null,
      };
      void perform('rate', async current => {
        const result = await send<{ letter: Letter; event: FeedbackEvent }>(path.value + '/feedback', body);
        if (!current()) return;
        if (!revision) { proposal.value = null; note.value = ''; }
        notice.value = apply ? '已采纳并保存为 v' + result.letter.revision : '反馈已记录';
        if (apply) emit('letter', result.letter);
        else await load(false);
      });
    }
    const ratingLabel = (rating: Rating | null) => rating === 'good' ? '👍 好' : rating === 'bad' ? '👎 不好' : '待反馈';
    return { versions, events, from, to, diff, comparing, loading, readError, diffError, actionError, notice,
      action, load, compare, compareVersion, restore, dateTime, ratingLabel, editable, lengthOK,
      proposal, instruction, instructionBox, shortcuts, note, rewrite, rate };
  },
  template: `
    <aside class="rd-versions" aria-label="报告版本控制">
      <header class="rd-versions-head"><div class="rd-version-tabs" role="group" aria-label="版本控制页签">
        <button type="button" :aria-pressed="tab==='diff'" @click="$emit('update:tab','diff')">版本差异</button>
        <button type="button" :aria-pressed="tab==='rewrite'" @click="$emit('update:tab','rewrite')">AI 改写</button>
      </div><button class="rd-panel-close" aria-label="关闭版本侧栏" title="关闭版本侧栏" @click="$emit('close')">×</button></header>
      <div class="rd-versions-inner">
        <p v-if="readError" class="rd-error" role="alert">{{readError}} <button @click="load(true)">重新读取</button></p>
        <p v-if="loading" role="status" class="rd-meta">正在读取版本记录…</p>
        <template v-if="tab==='diff'">
          <p v-if="versions.length===1" class="rd-version-hint">当前仅 v1 初稿，修订或 AI 改写后可对比文本差异</p>
          <template v-if="versions.length>1">
            <div class="rd-compare-controls">
              <label>对比基准（旧版）<select v-model.number="from"><option v-for="v in versions" :key="v.revision" :value="v.revision">v{{v.revision}} · {{v.source_label}}</option></select></label>
              <label>目标版本（新版）<select v-model.number="to"><option v-for="v in versions" :key="v.revision" :value="v.revision">v{{v.revision}} · {{v.source_label}}</option></select></label>
            </div>
            <p v-if="diffError" role="alert" class="rd-error">{{diffError}} <button @click="compare">重试</button></p>
            <p v-if="comparing" role="status" class="rd-meta">正在对比…</p>
            <template v-if="diff"><div class="rd-change-count"><span>新增 {{diff.summary.added_chars}} 字</span><span>删除 {{diff.summary.deleted_chars}} 字</span></div>
              <diff-text v-if="diff.summary.changed" :ops="diff.ops"/><p v-else class="rd-version-hint">两版正文相同</p>
            </template>
          </template>
          <h3 class="rd-v-section">版本历史</h3>
          <ol class="rd-history"><li v-for="v in versions" :key="v.revision">
            <header><strong>v{{v.revision}}</strong><span class="rd-source">{{v.source_label}}</span><small v-if="v.revision===letter.revision">当前</small><time :datetime="v.created_at">{{dateTime(v.created_at)}}</time></header>
            <p class="rd-history-meta">新增 {{v.diff_summary.added_chars}} 字 · 删除 {{v.diff_summary.deleted_chars}} 字<span v-if="v.rating"> · {{ratingLabel(v.rating)}}</span></p>
            <p v-if="v.feedback_note" class="rd-feedback-note">{{v.feedback_note}}</p>
            <div class="rd-history-actions">
              <button v-if="versions.length>1" @click="compareVersion(v.revision)">对比此版</button>
              <button v-if="v.revision!==letter.revision" :disabled="!!action || !editable" @click="restore(v.revision)">恢复此版</button>
              <button :aria-pressed="v.rating==='good'" :disabled="!!action" @click="rate('good',v.revision)">👍 好</button>
              <button :aria-pressed="v.rating==='bad'" :disabled="!!action" @click="rate('bad',v.revision)">👎 不好</button>
            </div>
          </li></ol>
        </template>
        <template v-else>
          <div class="rd-selection-title"><h3>选中的原文</h3><button v-if="selection" :disabled="!!action" @click="$emit('clear-selection')">清除重选</button></div>
          <blockquote v-if="selection">{{selection.text}}</blockquote><p v-else class="rd-version-hint">在报告正文中选中要修改的片段。</p>
          <p v-if="selection && !lengthOK" class="rd-error">每次可改写最多 4000 字，请缩短选区。</p>
          <label class="rd-instruction-label">修改指令<textarea ref="instructionBox" v-model="instruction" :readonly="!!action" maxlength="500" rows="3" placeholder="说明希望如何修改这段文字"></textarea></label>
          <div class="rd-shortcuts"><button v-for="item in shortcuts" :key="item" :disabled="!!action" @click="instruction=item">{{item}}</button></div>
          <button class="rd-panel-primary" :disabled="!!action || !lengthOK || !editable || !instruction.trim()" @click="rewrite">{{action==='rewrite'?'正在改写…':'发给 AI 修改'}}</button>
          <section v-if="proposal" class="rd-proposal">
            <h3>改写差异</h3><div class="rd-change-count"><span>新增 {{proposal.summary.added_chars}} 字</span><span>删除 {{proposal.summary.deleted_chars}} 字</span></div>
            <diff-text :ops="proposal.diff_ops"/>
            <h4>改后文本</h4><p class="rd-final-text">{{proposal.rewritten_text}}</p>
            <label>反馈备注（可选）<textarea v-model="note" :readonly="!!action" rows="2" placeholder="理由或偏好"></textarea></label>
            <div class="rd-proposal-actions"><button class="rd-panel-primary" :disabled="!!action || !editable" @click="rate('good')">👍 好（采纳并保存新版本）</button>
            <button class="rd-panel-reject" :disabled="!!action" @click="rate('bad')">👎 不好（拒绝）</button></div>
          </section>
          <details class="rd-feedback-history"><summary>近期改写与 Diff 反馈记录 · {{events.length}}</summary>
            <p v-if="!events.length" class="rd-meta">暂无记录</p>
            <article v-for="ev in events" :key="ev.event_id">
              <strong>{{ratingLabel(ev.rating)}}</strong><small> · {{ev.to_revision?'v'+ev.to_revision:ev.rating==='bad'?'已拒绝':'未采纳'}} · {{dateTime(ev.created_at)}}</small>
              <p v-if="ev.selected_text">原文 · {{ev.selected_text}}</p><p v-if="ev.instruction">指令 · {{ev.instruction}}</p>
              <diff-text :ops="ev.diff_ops"/><p v-if="ev.feedback_note">备注 · {{ev.feedback_note}}</p>
            </article>
          </details>
        </template>
        <p v-if="actionError" role="alert" class="rd-error">{{actionError}}</p>
        <p v-if="notice" role="status" class="rd-action-notice">{{notice}}</p>
      </div>
    </aside>`,
});
