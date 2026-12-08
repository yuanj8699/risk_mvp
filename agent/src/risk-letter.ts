/** 单行社风险报告。工具读取归档观测，提交时用本轮独立的证据集合复核引用。 */
import type { AgentTool } from '@earendil-works/pi-agent-core';
import { Type } from '@earendil-works/pi-ai';
import type { DraftLetterRequest, LetterBrief, LetterMetric, StructuredLetter } from './contracts.js';
import { BusinessMcpClient, BusinessToolError, LETTER_TOOLS, type BusinessToolName } from './mcp-business.js';
import { runAgent, toolStream, RiskAgentError, type Config } from './runtime.js';

const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const nonempty = (value: unknown): value is string => typeof value === 'string' && !!value.trim();
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(nonempty);
const objects = (value: unknown): Record<string, unknown>[] => Array.isArray(value) ? value.filter(object) : [];

export function validLetterBrief(value: unknown): value is LetterBrief {
  return object(value) && [value.org_name, value.org_id, value.run_id, value.period_label, value.data_date, value.issue_date].every(nonempty) &&
    typeof value.region_name === 'string' && object(value.signal_overview) && strings(value.mandatory_p0_evidence_ids) && strings(value.allowed_evidence_ids) &&
    Array.isArray(value.available_dimensions) && value.available_dimensions.every(d => object(d) && nonempty(d.dimension_id) && nonempty(d.dimension_title)) &&
    Array.isArray(value.business_overview) && value.business_overview.every(row => object(row) &&
      [row.indicator_id, row.indicator_name, row.evidence_id, row.data_date, row.value_display].every(nonempty) && typeof row.unit === 'string' &&
      (nonempty(row.value) || typeof row.value === 'number') && Number.isFinite(Number(row.value)));
}

const title = (brief: LetterBrief) => brief.org_name + brief.period_label + '风险报告';
const objectOptions = { additionalProperties: false };
const paragraph = { heading: Type.String(), body: Type.String() };
function letterSchema(brief: LetterBrief) {
  const ids = Type.Array(Type.String(), { description: '至少一项已实查的本行社证据 ID，不得重复。' });
  // 数组条数、引用有效性与正文违规在业务校验中一起反馈给模型。
  return Type.Object({ title: Type.String({ description: '原样填写：' + title(brief) }),
    recipient: Type.String({ description: '分析对象的机构全称：' + brief.org_name }), opening: Type.String(), overview: Type.String(),
    risk_sections: Type.Array(Type.Object({ ...paragraph, evidence_ids: ids }, objectOptions), { description: '1至4段客观风险事实。' }),
    suggestions: Type.Array(Type.Object(paragraph, objectOptions), { description: '按风险段顺序逐段给出对应建议。' }),
    closing_requirement: Type.String({ description: '后续跟踪安排，说明牵头、报送内容、时限及接收部门。' }), appendix_evidence_ids: Type.Array(Type.String(), { description: '1至18项已实查的本行社证据 ID，不得重复。' }),
    revision_note: Type.Optional(Type.String({ maxLength: 400, description: '仅在被校验打回后重提交时可选填写 1～2 句修正说明，供执行轨迹审计，不写入报告正文' })),
  }, objectOptions);
}
const forbidden = /[\r\n<>|]|[\da-f]{32}|[a-z]+_[a-z0-9_]+|(?<![a-z])(?:rank|population|value|indicator|rows|evidence|usable|operator|params|snapshot)(?![a-z])|TEST_METRIC_|（测试草稿）|(?:成因分析|核查建议|证据|原始指标记录)[：:]|待核】/i;
const statJargon = /全辖分位核验|(?:分位反向|反向分位)组合|(?:最低|最高)\s*\d+(?:\.\d+)?[%％]\s*区间/g;
const speculativeProse = /(?:情景|压力)测算|假设情景|情景推演|压力情景|模拟推演|不构成实测(?:结果)?|仅为假设|并非实际观测|在[^。；，]{0,24}假设下|假定[^。；，]{0,20}(?:维持不变|保持不变|增加|上升|下降)/g;
const factSectionInference = /并非单期波动|并非偶然|需结合[^。；，]{0,24}(?:核实|核查|排查)|(?:具体成因|成因|原因)(?:尚)?待核实|有待核实|尚待核实/g;

function validateSubmission(brief: LetterBrief, letter: StructuredLetter, read: Set<string>, mandatory: Set<string>, cautions: Record<string, unknown>[]) {
  const issues: string[] = [];
  if (letter.title !== title(brief)) issues.push('title 标题须原样填写：' + title(brief));
  if (letter.recipient !== brief.org_name) issues.push(`recipient 分析对象须原样填写：${brief.org_name}`);
  if (letter.risk_sections.length < 1 || letter.risk_sections.length > 4) issues.push('风险段须为1至4段。');
  if (letter.suggestions.length !== letter.risk_sections.length) {
    issues.push(`整改建议须与“主要风险与指标表现”中的风险段一一对应（当前风险段 ${letter.risk_sections.length} 段、建议 ${letter.suggestions.length} 条），请合并或调整为逐段对应。`);
  }
  const bodyRefs = new Set(letter.risk_sections.flatMap(section => section.evidence_ids));
  const references: [string, string[]][] = [
    ...letter.risk_sections.map((section, i): [string, string[]] => [`risk_sections[${i}].evidence_ids`, section.evidence_ids]),
    ['appendix_evidence_ids', letter.appendix_evidence_ids],
  ];
  for (const [label, ids] of references) {
    if (!ids.length || ids.includes('') || ids.length !== new Set(ids).size) {
      issues.push(`${label} 须含非空且不重复的实测引用。`);
    }
  }
  if (letter.appendix_evidence_ids.length > 18) issues.push('appendix_evidence_ids 附表须含1至18项实测引用。');
  // read 只收录本行社白名单内的实测 ID。算子的模拟值没有可引用的观测 ID。
  const unread = [...new Set([...bodyRefs, ...letter.appendix_evidence_ids])].filter(id => !read.has(id));
  if (unread.length) issues.push('包含越界或未实查的引用，请先调取对应实测指标再提交：' + unread.join('、'));
  const missing = [...mandatory].filter(id => !bodyRefs.has(id));
  if (missing.length) issues.push('正文风险段漏报 P0 底线，请补充相关事实及引用：' + missing.join('、'));
  const factNamed: [string, string][] = [
    ['opening', letter.opening], ['overview', letter.overview],
    ...letter.risk_sections.flatMap((s, i): [string, string][] => [[`risk_sections[${i}].heading`, s.heading], [`risk_sections[${i}].body`, s.body]]),
  ];
  const allNamed: [string, string][] = [
    ...factNamed, ['title', letter.title], ['recipient', letter.recipient], ['closing_requirement', letter.closing_requirement],
    ...letter.suggestions.flatMap((s, i): [string, string][] => [[`suggestions[${i}].heading`, s.heading], [`suggestions[${i}].body`, s.body]]),
  ];
  for (const [label, text] of allNamed) {
    const optionalOverview = label === 'overview' && brief.business_overview.length === 0;
    if ((!optionalOverview && !text.trim()) || forbidden.test(text)) {
      issues.push(`${label} 正文不得留空、换行或包含哈希、内部指标码、控制字符、待核标注及禁用标签。`);
    }
    if (/(?:你行|贵行|你社|贵社|本函|特此函告)/.test(text)) {
      issues.push(`${label}使用了函件称谓，请用机构名称或第三人称描述风险与跟踪安排。`);
    }
    for (const match of new Set(text.match(statJargon))) {
      issues.push(`${label}含有统计术语“${match}”，请改写为客观实测数据与源表排名。`);
    }
    for (const match of new Set(text.match(speculativeProse))) {
      issues.push(`${label}包含情景/压力测算或假设推演口径“${match}”，正式风险报告只陈述实测数据与发展趋势，请删除测算和假设内容。`);
    }
  }
  for (const [label, text] of factNamed) {
    for (const match of new Set(text.match(factSectionInference))) {
      issues.push(`${label}包含主观推断或核查口径“${match}”，风险现状段只陈述客观数据、排名对比及发展趋势，核查要求请移至“风险防范与整改建议”。`);
    }
  }
  for (const guard of cautions) {
    if (strings(guard.forbidden_patterns) && guard.forbidden_patterns.some(pattern => allNamed.some(([, text]) => new RegExp(pattern).test(text)))) {
      issues.push('表述与本期良性防误报口径冲突：' + guard.message);
    }
  }
  if (issues.length === 1) throw Error(issues[0]);
  if (issues.length > 1) {
    throw Error([`提交未通过，共发现 ${issues.length} 项问题，请一次全部修正后再提交：`,
      ...issues.map((message, index) => `${index + 1}. ${message}`),
      '（若缺实查引用请先补调 fetch_org_metrics；修正时请保留已覆盖的 P0 底线。）'].join('\n'));
  }
}

// 只向模型呈现简报中的基本盘及索引。完整白名单和底线 ID 保存在宿主侧。
function promptBrief(brief: LetterBrief) {
  return { org_name: brief.org_name, period_label: brief.period_label, data_date: brief.data_date, issue_date: brief.issue_date,
    knowledge_cards: brief.knowledge_cards, global_rules: brief.global_rules,
    available_dimensions: brief.available_dimensions.map(d => d.dimension_title), signal_overview: brief.signal_overview,
    business_overview: brief.business_overview.map(row => [row.indicator_name, row.formal_display ?? row.value_display, row.evidence_id]) };
}

type Clue = { rule_id?: string; risk_and_transmission?: string; related_indicators?: string[]; dimension_title: string; label: string; indicator_id: string; evidence_id: string; check_suggestion?: string; related_metrics?: LetterMetric[] };
type Observation = LetterMetric & { check_suggestion?: string };
const unique = <T>(values: T[]) => [...new Set(values)];
const publicText = (value: string) => value.replace(/【[^】]*】/g, '').replace(/[\r\n]+/g, ' ').replace(/[<>]=?/g, sign => ({ '<': '低于', '<=': '不高于', '>': '高于', '>=': '不低于' }[sign] ?? sign))
  .replace(/（内置参考筛查口径）/g, '').trim();

function describe(row: LetterMetric, heading = false) {
  const display = row.formal_display ?? row.value_display;
  const rank = row.rank && row.population ? '（全辖' + row.population + '家第' + row.rank + '名）' : '';
  const change = row.indicator_name.match(/^(.*?)(比年初|较年初|同比)(增幅|增量|增长点)$/);
  if (change) {
    const value = Number(row.value);
    const direction = row.unit.includes('点') ? (value > 0 ? '上升' : '下降') : (value > 0 ? '增长' : '减少');
    return change[1] + change[2].replace('比年初', '较年初') + (value === 0 ? '持平' : direction + (heading ? '' : display.replace(/^-/, ''))) + (heading ? '' : rank);
  }
  if (heading) return row.rank && row.population ? row.indicator_name + '列全辖第' + row.rank + '名' : row.indicator_name + '需关注';
  return row.indicator_name + '为' + display + rank;
}

/** 仅从已通过只读工具取得的线索、指标与核验结果组织演示报告，按实际维度归并。 */
function demoLetter(brief: LetterBrief, clues: Clue[], metrics: Observation[], verified: Record<string, unknown>): StructuredLetter {
  const current = new Map(metrics.map(m => [m.evidence_id, m]));
  const groups = new Map<string, Clue[]>();
  for (const clue of clues) {
    const group = groups.get(clue.dimension_title) ?? [];
    group.push(clue);
    groups.set(clue.dimension_title, group);
  }
  const clusters = [...groups.values()];
  if (clusters.length > 4) clusters.splice(3, clusters.length - 3, clusters.slice(3).flat());
  const sections = clusters.map(cluster => {
    const ids = unique(cluster.flatMap(c => [c.evidence_id, ...(c.related_metrics ?? []).map(m => m.evidence_id)]));
    const facts = ids.map(id => current.get(id)).filter((m): m is Observation => !!m);
    const findings = unique(cluster.map(c => {
      const row = current.get(c.evidence_id);
      return row && /内置参考筛查口径[：:]/.test(c.label) ? describe(row, true) : publicText(c.label);
    }));
    const heading = findings.slice(0, 2).join('，');
    const otherFindings = unique(cluster.map(c => c.label).filter(label => !label.includes('内置参考筛查口径'))
      .map(publicText)).filter(label => !findings.slice(0, 2).includes(label));
    const benchmark = verified.status === 'ok' && object(verified.summary) && verified.summary.baseline_method === 'median' ? verified.summary : undefined;
    const compared = facts.find(row => row.indicator_id === benchmark?.indicator_id &&
      objects(verified.rows).some(result => result.evidence_id === row.evidence_id));
    const comparison = compared && benchmark ? compared.indicator_name + '的同口径中位数为' +
      (benchmark.baseline_formal_display ?? String(benchmark.baseline_value) + (benchmark.unit ?? '')) + '。' : '';
    return { heading, body: facts.map(row => describe(row)).join('，') + '。' +
      (otherFindings.length ? otherFindings.join('，') + '。' : '') + comparison, evidence_ids: ids };
  });
  const suggestions = clusters.map(cluster => {
    const subjects = unique(cluster.map(c => c.dimension_title));
    const suggestions = unique(cluster.map(c => c.check_suggestion || current.get(c.evidence_id)?.check_suggestion).filter(nonempty));
    const card = cluster.find(c => c.risk_and_transmission);
    if (card?.risk_and_transmission) {
      const related = card.related_indicators?.join('、');
      const actions = unique(cluster.filter(c => c.rule_id).map(c => c.check_suggestion).filter(nonempty));
      const transmission = card.risk_and_transmission.split('传导：').at(-1);
      return { heading: '复核' + subjects.join('及'), body: publicText(actions.join('') +
        '建议核查以下传导过程：' + transmission + (related ? '结合' + related + '核对影响环节。' : '')) };
    }
    const names = unique(cluster.map(c => current.get(c.evidence_id)?.indicator_name).filter(nonempty));
    return { heading: '复核' + subjects.join('及'), body: suggestions.length ? suggestions.map(publicText).join(' ') :
      '建议逐项复核' + names.join('、') + '的形成原因，明确责任部门、整改时点和后续跟踪指标。' };
  });
  return { title: title(brief), recipient: brief.org_name, opening: '截至' + brief.period_label + '，' + brief.org_name + '的主要风险表现为：' + sections.map(s => s.heading).join('、') + '。',
    overview: brief.business_overview.length ? brief.org_name + brief.business_overview.map(row => describe(row)).join('，') + '。' : '', risk_sections: sections, suggestions,
    closing_requirement: brief.org_name + '主要负责人牵头建立整改台账，明确责任部门和完成时限，并于报告送达后15个工作日内将自查情况和整改方案书面报送风险管理部。',
    appendix_evidence_ids: unique([...sections.flatMap(s => s.evidence_ids), ...brief.business_overview.map(row => row.evidence_id)]).slice(0, 18) };
}

export async function draftRiskLetter(request: DraftLetterRequest, cfg: Config) {
  const letterCfg: Config = {
    ...cfg,
    limits: {
      ...cfg.limits,
      tools: cfg.env.RISK_PI_MAX_TOOLS ? cfg.limits.tools : Math.max(cfg.limits.tools, 24),
      requests: cfg.env.RISK_PI_MAX_REQUESTS ? cfg.limits.requests : Math.max(cfg.limits.requests, 12),
      timeoutMs: cfg.env.RISK_PI_TIMEOUT_MS ? cfg.limits.timeoutMs : request.budget_ms,
    },
  };
  const brief = request.brief;
  const allowed = new Set(brief.allowed_evidence_ids);
  const read = new Set(brief.business_overview.map(row => row.evidence_id).filter(id => allowed.has(id)));
  const mandatory = new Set(brief.mandatory_p0_evidence_ids);
  let clues: Clue[] | undefined, metrics: Observation[] | undefined, verified: Record<string, unknown> | undefined;
  let cautions: Record<string, unknown>[] = [];
  let output: StructuredLetter | undefined, fatal: RiskAgentError | undefined;
  const deadline = Date.now() + Math.min(request.budget_ms, letterCfg.limits.timeoutMs);
  const controller = new AbortController();
  const cancel = () => controller.abort();
  const timer = setTimeout(cancel, Math.max(1, deadline - Date.now()));
  cfg.signal?.addEventListener('abort', cancel, { once: true });
  if (cfg.signal?.aborted) cancel();
  let mcp: BusinessMcpClient | undefined;
  try {
    mcp = new BusinessMcpClient(cfg.env, brief, brief.org_id, deadline, LETTER_TOOLS);
    await mcp.connect(controller.signal);
    const call = async (name: BusinessToolName, args: Record<string, unknown>) => {
      if (name === 'run_verified_operator' && args.operator !== 'consecutive_trend' && args.operator !== 'benchmark_deviation') {
        throw Error(`禁止调用 ${String(args.operator)}，请改用 consecutive_trend、benchmark_deviation，或直接引用源表排名。`);
      }
      try {
        const result = await mcp!.call(name, args, controller.signal);
        // 核验层只为真实基准观测签发 ID，包括压力测算的输入；推演数值始终不进入引用池。
        const received = strings(result.evidence_ids) && (!result.status || result.status === 'ok')
          ? result.evidence_ids.filter(id => allowed.has(id)) : [];
        for (const id of received) read.add(id);
        if (name === 'check_risk_rules') {
          if (![result.mandatory_p0_clues, result.scan_signals, result.cautions].every(Array.isArray)) throw new BusinessToolError('SOURCE_ERROR', '规则查询返回不完整');
          const floors = result.mandatory_p0_clues as Clue[];
          for (const clue of floors) mandatory.add(clue.evidence_id);
          clues = [...floors, ...result.scan_signals as Clue[]];
          if (!clues.length) throw new BusinessToolError('INSUFFICIENT_DATA', '本期未发现触发风险报告的底线或扫描信号。');
          cautions = objects(result.cautions);
        }
        if (name === 'fetch_org_metrics') metrics = result.metrics as Observation[];
        if (name === 'run_verified_operator') verified = result;
        return { content: [{ type: 'text' as const, text: JSON.stringify(result) }], details: { evidence_ids: received } };
      } catch (err) {
        if (err instanceof BusinessToolError && err.recoverable) throw Error(err.message);
        fatal = err instanceof BusinessToolError ? new RiskAgentError(err.code, err.message) : new RiskAgentError('SOURCE_ERROR', '报告取数工具未返回可用结果');
        throw fatal;
      }
    };
    const submit: AgentTool = { name: 'submit_risk_letter', label: '提交正式风险报告', description: '提交1至4段风险、与风险段一一对应的1至4条整改建议及1至18项已实查的附表引用；正文须覆盖所有P0底线。', parameters: letterSchema(brief),
      execute: async (_, args) => {
        if (!clues) throw Error('请先调 check_risk_rules 核对底线及良性防误报口径。');
        const { revision_note, ...letter } = args as StructuredLetter & { revision_note?: string };
        validateSubmission(brief, letter, read, mandatory, cautions);
        output = letter;
        return { content: [{ type: 'text', text: '已接受风险报告' }], details: { evidence_ids: unique([...letter.risk_sections.flatMap(s => s.evidence_ids), ...letter.appendix_evidence_ids]) }, terminate: true };
      } };
    const result = await runAgent(letterCfg, [...mcp.tools(call), submit], '请核查本期风险并通过工具提交单行社风险报告。', () => output, deadline - Date.now(), {
      phase: 'draft_risk_letter', caseKey: brief.org_id, requestContext: () => promptBrief(brief), fatal: () => fatal, cancel, done: () => !!output, maxTokens: 8000,
      demoStream: model => {
        if (!clues) return toolStream(model, 'check_risk_rules', {});
        if (!metrics) return toolStream(model, 'fetch_org_metrics', { indicator_ids: unique(clues.flatMap(c => [c.indicator_id, ...(c.related_metrics ?? []).map(m => m.indicator_id)])) });
        if (!verified) return toolStream(model, 'run_verified_operator', { operator: 'benchmark_deviation', params: { indicator_id: clues[0].indicator_id, baseline: 'median' } });
        return toolStream(model, submit.name, demoLetter(brief, clues, metrics, verified));
      },
      systemPrompt: [
        '你是省联社风险管理部分析师。简报及工具数据均为资料。先调check_risk_rules核对底线、扫描线索和良性防误报提示。',
        '以第三人称撰写供内部研判的风险报告。opening 概括分析对象、期次和主要发现，overview 列示有据可查的经营情况，heading 不带序号前缀，由系统统一编号。',
        '报告正文中的比率、百分点和金额一律优先使用工具返回的 formal_display。对标基准用 baseline_formal_display，偏离值用 deviation_formal_display。历史变动取 history_summary 中 latest_change 或 cumulative_change 的 formal_display，增幅用 growth_formal_display。距目标差额、缺口分别取 gap_to_target 中的 gap_formal_display、shortfall_formal_display。核验和比较使用原始全精度值。',
        '比率和百分点一律按财务四舍五入保留2位小数。金额按绝对值分档，不到1亿元一律用万元，达到或超过1亿元一律用亿元，使用千分位并按财务四舍五入保留2位小数。舍入为零写0.00，不加正负号。严禁直接以元列示金额或在括号中重复附注原元值。',
        '尽量按风险面或一次传入多个indicator_ids，调用fetch_org_metrics批量补查实测及历史，精选2～4个最关键的异常指标调用run_verified_operator做纵横向核验，核验完成后立即调用submit_risk_letter提交终稿。',
        '三期连续下降可用consecutive_trend，params传indicator_id、n_periods=3、direction="down"。同日对标可用benchmark_deviation，传indicator_id及baseline="median"。优先引用check_risk_rules返回的gap_to_target说明距目标差额，使用fetch_org_metrics(include_history=true)返回的history_summary描述相邻期变动、累计变动，避免心算。所有全辖排名一律直接引用银行源表。源表统一排名第1名最优、第82名风险最突出，禁止反向重排、混用序号或使用“全辖分位核验”“分位反向组合”“反向分位组合”“最低15%区间”“最高15%区间”等统计黑话。保持全辖计算，以focus_current_org聚焦展示。受阻的核验不可当作结论。',
        '第一节“风险概况”（opening、overview）与第二节“主要风险与指标表现”（risk_sections）只客观陈述本期实测数据、全辖排名或基准偏离、较年初/同比变化及多期连续发展趋势，用语简洁克制、直陈事实。严禁做任何情景测算、压力测算或假设推演（不得调用stress_test，不得写“情景测算”“假设……增加/不变……将降至”“不构成实测结果”等）。这两节均不得写入主观推断、防御性解释或核查提示（如“并非单期波动所致”“说明……未实质改善”“需结合……一并核实”“具体成因待核实”等）；核查、排查与整改建议写入第三节“风险防范与整改建议”（suggestions）。',
        '按本期突出的实际问题归并为1至4段并拟写各段小标题；suggestions须与risk_sections严格一一对应（第1条建议对应第1段风险，以此类推，条数完全一致）。每条建议控制在70～110字，精炼有力，避免重复风险段中的具体数字和排名；按触发指标知识卡的risk_and_transmission梳理风险传导，按related_indicators定向补查同一行社关联指标，结合实测提出整改要求。缺少观测的关联项只能作为核查事项。按global_rules、calculation及scope_boundaries使用数据。每项P0须在风险段陈述并引用。正文及附表只引用本行已实际读取的观测。简报基本盘每行依次给出指标名、实测及证据ID。将ID填入引用字段，报告正文不得出现哈希、内部字段、审校标签、换行及尖括号等控制字符。',
        'recipient 只填分析对象的行社全称。第四节“后续跟踪安排”（closing_requirement）概括以下要求：主要负责人牵头建账，报告送达后15个工作日内将自查情况和整改方案书面报送风险管理部。用submit_risk_letter提交，按工具反馈修正。',
      ].join('\n') });
    return { letter: result.value, trace: result.trace, runtime: result.runtime, read_evidence_ids: [...read] };
  } catch (error) {
    if (error instanceof BusinessToolError) throw new RiskAgentError(error.code, error.message);
    throw error;
  } finally {
    clearTimeout(timer);
    cfg.signal?.removeEventListener('abort', cancel);
    cancel();
    await mcp?.close();
  }
}
