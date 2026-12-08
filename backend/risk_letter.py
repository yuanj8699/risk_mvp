"""按单家行社归档观测提供只读取证、规则研判和正式风险报告的宿主复核。"""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import operator
import re

from .analysis import AnalysisError, provider
from . import risk_knowledge as knowledge
from . import verification_primitives as primitives


FORBIDDEN = re.compile(
    r'[\r\n<>|]|[0-9a-f]{32}|[a-z]+_[a-z0-9_]+|TEST_METRIC_|'
    r'(?<![a-z])(?:rank|population|value|indicator|rows|evidence|usable|operator|params|snapshot)(?![a-z])|'
    r'（测试草稿）|(?:成因分析|核查建议|证据|原始指标记录)[：:]|待核】', re.I)
LETTER_SALUTATION = re.compile(r'你行|贵行|你社|贵社|本函|特此函告')
SPECULATIVE_PROSE = re.compile(
    r'(?:情景|压力)测算|假设情景|情景推演|压力情景|模拟推演|不构成实测(?:结果)?|仅为假设|并非实际观测|'
    r'在[^。；，]{0,24}假设下|假定[^。；，]{0,20}(?:维持不变|保持不变|增加|上升|下降)')
STAT_JARGON = re.compile(r'全辖分位核验|(?:分位反向|反向分位)组合|(?:最低|最高)\s*\d+(?:\.\d+)?[%％]\s*区间')
FACT_SECTION_INFERENCE = re.compile(
    r'并非单期波动|并非偶然|需结合[^。；，]{0,24}(?:核实|核查|排查)|(?:具体成因|成因|原因)(?:尚)?待核实|有待核实|尚待核实')
NUMERALS = '一二三四五六七八'
NUMBERING_PREFIX = re.compile(
    r'^\s*(?:[（(]?[一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十\d]+(?:、|[.．](?!\d)))\s*')
OVERVIEW_IDS = ('TEST_METRIC_001', 'TEST_METRIC_002', 'TEST_METRIC_004',
                'TEST_METRIC_005', 'TEST_METRIC_010', 'deposit_growth')
COMPARE = {'<': operator.lt, '<=': operator.le, '>': operator.gt, '>=': operator.ge, '==': operator.eq}
PROSE_NUMBER = r'(?<![a-zA-Z0-9_.])(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)'
PROSE_DECIMAL = re.compile(PROSE_NUMBER + r'(?P<unit>%|％|个?百分点)')
PROSE_MONEY = re.compile(PROSE_NUMBER + r'(?P<unit>亿元|万元|元)(?!以上|以下|以内|及)')

RATE_UNITS = ('%', '％', '百分点', '个百分点')
MONEY_UNITS = ('元', '万元', '亿元')


def format_formal_display(value, unit, value_display, *, signed=False):
    """金额按原值的绝对量级选单位，再按公文精度舍入；其他量纲沿用原展示。"""
    if unit in MONEY_UNITS:
        yuan = primitives.convert_unit(value, unit, '元')
        unit = '亿元' if yuan.copy_abs() >= Decimal('100000000') else '万元'
        amount = primitives.convert_unit(yuan, '元', unit)
        grouping = ','
    elif unit in RATE_UNITS:
        amount = Decimal(str(value))
        grouping = ''
    else:
        return value_display
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_UP
        formatted = format(amount, f'{grouping}.2f')
    if formatted in ('0.00', '-0.00'):
        return '0.00' + unit
    return ('+' if signed and amount > 0 else '') + formatted + unit


def _formal_prose(match):
    value, unit = match.group('value', 'unit')
    return format_formal_display(value.replace(',', ''), unit, match.group(), signed=value.startswith('+'))


def add_verified_formal_displays(result, indicators):
    """在核验通过后附加展示字段。比率之差使用百分点，情景结果保留推演语义。"""
    if result['status'] != 'ok':
        return
    op, summary = result['operator'], result['summary']
    unit = summary.get('unit')
    if op == 'consecutive_trend':
        unit = next(item['unit'] for item in indicators if item['indicator_id'] == summary['indicator_id'])

    def display(value, unit):
        return format_formal_display(value, unit, f'{value}{unit}')

    change_unit = '个百分点' if unit in ('%', '％') else unit
    if op == 'benchmark_deviation':
        summary['baseline_formal_display'] = display(summary['baseline_value'], unit)
    for row in result['rows']:
        if op == 'benchmark_deviation':
            row['formal_display'] = display(row['value'], unit)
            row['deviation_formal_display'] = display(row['deviation'], change_unit)
        elif op == 'consecutive_trend':
            row['formal_display'] = display(row['total_change'], change_unit)
            for point in row['series']:
                point['formal_display'] = display(point['value'], unit)
        elif op == 'metric_divergence':
            row['formal_display'] = '、'.join(display(row[f'value_{k}'], row[f'unit_{k}']) for k in ('a', 'b'))
        elif op == 'concentration_cr':
            row['formal_display'] = display(row['cr_pct'], '%')
            for org in row['top_orgs']:
                org['formal_display'] = display(org['value'], unit)
        elif op == 'incremental_contribution':
            row['formal_display'] = display(row['contribution_pct'], '%')
        elif op == 'bucket_distribution':
            row['formal_display'] = f"占有效行社{display(row['ratio_of_valid'], '%')}，占全部行社{display(row['ratio_of_total'], '%')}"
        elif op == 'stress_test':
            row['formal_display'] = (display(row['shocked_coverage'], '%') if 'shocked_coverage' in row
                                     else display(row['estimated_loss'], row['unit']))


def _clean(value):
    return ' '.join(re.sub(r'【[^】]*】', '', value or '').split())


def _chinese_date(day):
    return f'{day.year}年{day.month}月{day.day}日'


def _archive_metrics(case):
    """仅本行社可用实测有资格被引用。保留真实日期，不用历史值填补当期缺数。"""
    current, observed = {}, {}
    as_of = str(case.data_date)
    snapshot = case.analysis.get('snapshot_id')
    # 旧归档未单列快照 ID，月频和季频的当期可用值可能早于报告日。
    if not snapshot and hasattr(case, '_sa_instance_state'):
        from sqlalchemy import select
        from sqlalchemy.orm import object_session
        from .models import AnalysisRun
        session = object_session(case)
        if session is not None:
            snapshot = session.scalar(select(AnalysisRun.snapshot_id).where(AnalysisRun.id == case.run_id))
    for row in case.evidence:
        if (row.get('org_id') != case.org_id or not row.get('usable') or row.get('quality_status') != 'valid'
                or row.get('result_type') == 'simulated' or row.get('value') is None
                or not row.get('evidence_id') or str(row['data_date']) > as_of):
            continue
        # 展示标签不洁净不能使真实观测脱离底线检查。优先使用知识库名称和原量纲。
        name, display = _clean(row.get('indicator_name')), _clean(row.get('value_display'))
        if not name or FORBIDDEN.search(name):
            name = _clean(knowledge.INDICATORS.get(row['indicator_id'], {}).get('name'))
        if not display or FORBIDDEN.search(display):
            display = str(row['value']) + row['unit']
        if not name or FORBIDDEN.search(name) or FORBIDDEN.search(display) or FORBIDDEN.search(row['unit']):
            raise AnalysisError(f"归档实测 {row['indicator_id']} 缺少可用于公文的名称、数值或单位，请核对来源")
        rank, population = row.get('rank'), row.get('population')
        if (population != 82 or row.get('rank_scope') not in (None, '', 'province_societies')
                or type(rank) is not int or not 1 <= rank <= population):
            rank, population = None, None
        record = dict(indicator_id=row['indicator_id'], indicator_name=name, value=str(row['value']),
                      value_display=display, unit=row['unit'], data_date=str(row['data_date']),
                      rank=rank, population=population, evidence_id=row['evidence_id'])
        record['formal_display'] = format_formal_display(record['value'], record['unit'], display)
        for key in ('dimension_id', 'dimension_title', 'aspect'):
            if row.get(key):
                record[key] = _clean(row[key])
        observed[record['evidence_id']] = record
        is_current = row.get('snapshot_id') == snapshot if snapshot else record['data_date'] == as_of
        if is_current:
            current[record['indicator_id']] = record
    return current, observed


def _dimension_title(ident, hint=None):
    return knowledge.DIMENSIONS.get(ident, {}).get('title') or hint or '其他风险'


def _card_fields(spec):
    """保持知识卡原文，关联指标名称供撰写报告时定向补查。"""
    return {key: spec.get(key, [] if key == 'related_indicators' else '')
            for key in ('definition', 'calculation', 'risk_and_transmission', 'related_indicators',
                        'core_standards', 'scope_boundaries', 'bank_calculation')}


def _metric_details(row, dimension_id=None, context=None):
    spec = knowledge.INDICATORS.get(row['indicator_id'], {})
    context = context or {}
    dimensions = spec.get('dimensions') or []
    dim = dimension_id or context.get('dimension_id') or row.get('dimension_id') or next(iter(dimensions), '')
    aspect = _clean(context.get('aspect') or row.get('aspect') or spec.get('aspect') or row['indicator_name'])
    return {**row, 'dimension_id': dim, 'dimension_title': _dimension_title(dim, context.get('dimension_title') or row.get('dimension_title') or aspect),
            'aspect': aspect, **_card_fields(spec),
            'meaning': _clean(spec.get('definition')),
            'check_suggestion': _clean(spec.get('check_suggestion') or context.get('check_suggestion'))}


def _scan_context(case):
    """归档事项的建议与维度可补充知识库，不能用背景指标替代已归档的触发指标。"""
    issues = case.analysis.get('issues', [])
    by_aspect = {(i['dimension_id'], i.get('aspect')): i for i in issues}
    signals = []
    seen_groups = set()
    for sig in case.analysis.get('signals', []):
        group = (sig['dimension_id'], sig.get('aspect'))
        signals.append({**by_aspect.get(group, {}), **sig})
        seen_groups.add(group)
    for issue in issues:
        if (issue['dimension_id'], issue.get('aspect')) not in seen_groups:
            signals.extend({**issue, 'evidence_id': ref} for ref in issue.get('evidence_ids', []))
    return signals


def _derived_display(value, unit, signed=False):
    return format_formal_display(value, unit, primitives.format_value(value, unit, signed=signed), signed=signed)


def _history_change(first, last):
    """用原值计算变化，比率按百分点、正基期金额另算增幅。"""
    unit = last['unit']
    rate = unit in RATE_UNITS
    change = (primitives.delta_points(last['value'], first['value'], unit='pp') if rate
              else primitives.diff(last['value'], first['value']))
    change_unit = '个百分点' if rate else unit
    result = {'from_date': first['data_date'], 'to_date': last['data_date'],
              'change': str(change), 'unit': change_unit, 'formal_display': _derived_display(change, change_unit, signed=True)}
    if not rate and Decimal(first['value']) > 0:
        growth = primitives.growth(last['value'], first['value'], as_pct=True)
        result.update(growth_pct=str(growth), growth_formal_display=_derived_display(growth, '%', signed=True))
    return result


def fetch_org_metrics_for_case(case, dimension_id=None, indicator_ids=None, keyword=None, include_history=False):
    """按指标、维度和关键词交集返回实测事实；额外历史仅按该指标实际月末期次列出。"""
    current, observed = _archive_metrics(case)
    signals = defaultdict(list)
    for signal in _scan_context(case):
        signals[signal['evidence_id']].append(signal)
    series = defaultdict(list)
    if include_history:
        for point in observed.values():
            day = date.fromisoformat(point['data_date'])
            if day.day == monthrange(day.year, day.month)[1] or point == current.get(point['indicator_id']):
                series[point['indicator_id']].append(point)
    metrics, refs = [], []
    for ident, row in current.items():
        if indicator_ids is not None and ident not in indicator_ids:
            continue
        contexts = signals[row['evidence_id']]
        dimensions = {c['dimension_id'] for c in contexts} | set(knowledge.INDICATORS.get(ident, {}).get('dimensions', []))
        if row.get('dimension_id'):
            dimensions.add(row['dimension_id'])
        if dimension_id and dimension_id not in dimensions:
            continue
        context = next((c for c in contexts if not dimension_id or c['dimension_id'] == dimension_id), None)
        metric = _metric_details(row, dimension_id, context)
        if keyword and not any(keyword.casefold() in metric[key].casefold() for key in
                               ('indicator_id', 'indicator_name', 'aspect', 'dimension_title', 'meaning')):
            continue
        if include_history:
            metric['history'] = sorted(series[ident], key=lambda r: r['data_date'])
            periods = metric['history']
            if len(periods) >= 2:
                summary = {'period_count': len(periods), 'from_date': periods[0]['data_date'],
                           'to_date': periods[-1]['data_date'], 'latest_change': _history_change(*periods[-2:])}
                if len(periods) >= 3:
                    summary['cumulative_change'] = _history_change(periods[0], periods[-1])
                metric['history_summary'] = summary
            refs.extend(r['evidence_id'] for r in metric['history'])
        metrics.append(metric)
        refs.append(row['evidence_id'])
    return {'metrics': metrics, 'evidence_ids': list(dict.fromkeys(refs))}


def _evaluate(condition, current):
    """返回命中条件的实测指标 ID；未命中用 None，合法缺数条件用空集合表示。"""
    for join in ('all', 'any'):
        if join in condition:
            matches = [_evaluate(part, current) for part in condition[join]]
            hits = [hit for hit in matches if hit is not None]
            if not hits or (join == 'all' and len(hits) != len(matches)):
                return None
            return set.union(*hits)
    ident, op = condition['indicator_id'], condition['op']
    row = current.get(ident)
    if op == 'missing':
        return set() if row is None else None
    if row is None:
        return None
    if op == 'tail':
        matched = row['rank'] is not None and row['rank'] > row['population'] - condition['value']
    else:
        matched = COMPARE[op](Decimal(row['value']), Decimal(str(condition['value'])))
    return {ident} if matched else None


def _threshold_analysis(rule, row):
    """直接阈值取自规则条件，资本逼近底线按10.5%计算安全余量。"""
    when = rule['when']
    if rule['rule_id'] in ('profit_decline', 'npl_double_rise', 'funds_npl'):
        return {}
    when = next((part for part in when.get('all', [when])
                 if part.get('indicator_id') == row['indicator_id']), {})
    if rule['rule_id'] == 'capital_near_floor':
        target, direction = str(when['value']), 'gte'
    elif when.get('indicator_id') == row['indicator_id'] and when['op'] in ('<', '<=', '>', '>='):
        target = str(when['value'])
        direction = 'gte' if when['op'].startswith('<') else 'lte'
    else:
        return {}
    result = primitives.gap_to_target(row['value'], target, direction=direction)
    unit = row['unit']
    gap_unit = '个百分点' if unit in ('%', '％') else unit
    analysis = {'target': target, 'target_formal_display': _derived_display(target, unit),
                'direction': direction, 'met': result['met']}
    for key in ('gap', 'shortfall'):
        analysis[key] = str(result[key])
        analysis[key + '_formal_display'] = _derived_display(result[key], gap_unit)
    return {"gap_to_target": analysis}


def _rules_for_case(case, current):
    clues, cautions, signals = [], [], []
    refs, suppressed = [], {}
    for rule in knowledge.get_letter_regulatory_floors():
        ids = _evaluate(rule['when'], current)
        ident = rule['indicator_id']
        if ids is None or ident not in current:
            continue
        row = _metric_details(current[ident])
        related = [_metric_details(current[k]) for k in sorted(ids - {ident})]
        clues.append({**row, **_threshold_analysis(rule, row), 'rule_id': rule['rule_id'], 'label': rule['label'],
                      'check_suggestion': rule.get('check_suggestion') or row['check_suggestion'],
                      'related_metrics': related})
        refs.extend([row['evidence_id'], *(r['evidence_id'] for r in related)])

    for guard in knowledge.get_letter_caution_guards():
        ids = _evaluate(guard['when'], current)
        if ids is None:
            continue
        facts = [_metric_details(current[k]) for k in sorted(ids)]
        cautions.append({'rule_id': guard['rule_id'], 'message': guard['message'], 'metrics': facts,
                         'forbidden_patterns': guard['forbidden_patterns']})
        refs.extend(r['evidence_id'] for r in facts)
        retain = 'retain_when' in guard and _evaluate(guard['retain_when'], current) is not None
        for ident in guard['suppress_indicators']:
            suppressed[ident] = guard['retained_label'] if retain else None

    by_ref = {r['evidence_id']: r for r in current.values()}
    seen = set()
    for sig in _scan_context(case):
        row = by_ref.get(sig['evidence_id'])
        if row is None or (row['indicator_id'] in suppressed and not suppressed[row['indicator_id']]):
            continue
        ident = row['indicator_id']
        label = suppressed.get(ident) or _clean(sig.get('reason') or sig.get('title') or sig.get('aspect') or row['indicator_name'])
        # 阈值公式可用于计算，对外描述不携带表达式控制符。
        label = label.replace('>=', '大于等于').replace('<=', '小于等于').replace('>', '大于').replace('<', '小于')
        key = sig['dimension_id'], row['evidence_id'], label
        if key in seen:
            continue
        seen.add(key)
        metric = _metric_details(row, sig['dimension_id'], sig)
        if ident in suppressed:
            metric['aspect'] = label
        signals.append({**metric, 'label': label})
        refs.append(row['evidence_id'])
    return {'mandatory_p0_clues': clues, 'scan_signals': signals, 'cautions': cautions,
            'evidence_ids': list(dict.fromkeys(refs)), 'global_rules': knowledge.get_global_rules(),
            'knowledge_cards': _letter_cards(clues, signals)}


def _letter_cards(clues, signals):
    """汇集触发指标、复合规则支撑指标与一层关联指标的知识卡。"""
    cards = {}
    related_names = set()
    condition_metrics = [row for clue in clues for row in clue['related_metrics']]
    for row in [*clues, *signals, *condition_metrics]:
        spec = knowledge.INDICATORS.get(row['indicator_id'])
        if spec:
            cards[spec['name']] = {'name': spec['name'], 'indicator_id': row['indicator_id'], **_card_fields(spec)}
            related_names.update(spec.get('related_indicators', []))
    for name in sorted(related_names - cards.keys()):
        spec = knowledge.get_card_by_name(name)
        if spec:
            cards[name] = {'name': name, **_card_fields(spec)}
    return list(cards.values())


def evaluate_letter_rules(case):
    """以当前有效观测匹配知识库，输出 P0、保留的扫描线索与良性口径。"""
    current, _ = _archive_metrics(case)
    return _rules_for_case(case, current)


def _brief(case, current, observed, rules):
    day = date.fromisoformat(str(case.data_date))
    org = case.org_name.strip()
    if not org.endswith(('银行', '农商行', '行社', '联社', '信用社')):
        org += '农商银行'
    dimensions = {dim: _dimension_title(dim) for ident in current
                  for dim in knowledge.INDICATORS.get(ident, {}).get('dimensions', [])}
    for row in current.values():
        if row.get('dimension_id'):
            dim = row['dimension_id']
            dimensions[dim] = _dimension_title(dim, row.get('dimension_title') or row.get('aspect'))
    for row in rules['scan_signals']:
        dimensions[row['dimension_id']] = row['dimension_title']
    return dict(run_id=case.run_id, org_id=case.org_id, org_name=org, region_name=case.region_name,
                data_date=day.isoformat(), global_rules=rules['global_rules'], knowledge_cards=rules['knowledge_cards'],
                period_label=f'{day.year}年{day.month}月末' if day.day == monthrange(day.year, day.month)[1] else _chinese_date(day),
                issue_date=_chinese_date(date.today()), business_overview=[current[k] for k in OVERVIEW_IDS if k in current],
                available_dimensions=[{'dimension_id': k, 'dimension_title': v} for k, v in sorted(dimensions.items())],
                signal_overview={'p0_count': len(rules['mandatory_p0_clues']), 'scan_signal_count': len(rules['scan_signals']),
                                 'caution_count': len(rules['cautions'])},
                mandatory_p0_evidence_ids=list(dict.fromkeys(r['evidence_id'] for r in rules['mandatory_p0_clues'])),
                allowed_evidence_ids=list(observed))


def build_letter_brief(case):
    """简报携带基本盘和范围；完整白名单仅供宿主及提交工具校验。"""
    current, observed = _archive_metrics(case)
    return _brief(case, current, observed, _rules_for_case(case, current))


def validate_letter(brief, letter, read_evidence_ids, cautions=()):
    """先确认跨进程数据可解析，再一次报告正文、引用、底线覆盖和防误报问题。"""
    issues = []

    def require(condition, message):
        if not condition:
            raise AnalysisError('风险报告：' + message)

    def fields(obj, names):
        require(isinstance(obj, dict) and set(obj) == set(names.split()), '结构字段不符：' + names)

    def text(value, field, empty=False, fact_only=False):
        require(isinstance(value, str), f'{field} 正文须为字符串')
        if (not empty and not value.strip()) or FORBIDDEN.search(value):
            issues.append(f'{field} 正文为空或包含内部标记、哈希或排版控制字符')
        for pattern, reason in ((LETTER_SALUTATION, '请用机构名称或第三人称描述报告事项。'),
                                (STAT_JARGON, '请使用客观数据与源表排名。'),
                                (SPECULATIVE_PROSE, '正文不得包含情景/压力测算或假设推演口径。'),
                                (FACT_SECTION_INFERENCE, '风险现状段仅客观陈述数据与发展趋势，不得包含推断或核查口径。')):
            if pattern is FACT_SECTION_INFERENCE and not fact_only:
                continue
            hits = list(dict.fromkeys(m.group() for m in pattern.finditer(value)))
            if hits:
                issues.append(f'{field} 命中“{"”、“".join(hits)}”，{reason}')
        for guard in cautions:
            if any(re.search(p, value) for p in guard['forbidden_patterns']):
                issues.append(f"{field} 表述与本期良性防误报口径冲突：{guard['message']}")

    allowed = set(brief['allowed_evidence_ids'])
    require(isinstance(read_evidence_ids, (list, tuple, set, frozenset))
            and all(isinstance(item, str) for item in read_evidence_ids), '缺少本轮实查证据清单')
    read = set(read_evidence_ids) | {row['evidence_id'] for row in brief['business_overview']}

    def refs(ids, field):
        require(isinstance(ids, list) and all(isinstance(ref, str) for ref in ids),
                f'{field} 证据须为非空且不重复的引用（字符串列表）')
        cited = set(ids)
        if not ids or len(ids) != len(cited):
            issues.append(f'{field} 证据须为非空且不重复的引用')
        if outside := cited - allowed:
            issues.append(f'{field} 引用超出本行社实测白名单：' + '、'.join(sorted(outside)))
        if unread := (cited & allowed) - read:
            issues.append(f'{field} 先查后引：含本轮尚未实查的观测：' + '、'.join(sorted(unread)))

    fields(letter, 'title recipient opening overview risk_sections suggestions closing_requirement appendix_evidence_ids')
    for key in ('title', 'recipient', 'opening', 'overview', 'closing_requirement'):
        text(letter[key], key, key == 'overview' and not brief['business_overview'],
             fact_only=key in ('opening', 'overview'))
    if (letter['title'] != f"{brief['org_name']}{brief['period_label']}风险报告"
            or letter['recipient'] != brief['org_name']):
        issues.append('标题、分析对象或期次不符')
    sections, suggestions = letter['risk_sections'], letter['suggestions']
    require(isinstance(sections, list), '风险段须为1至4段')
    require(isinstance(suggestions, list), '整改建议须与风险段一一对应（建议须为列表）')
    if not 1 <= len(sections) <= 4:
        issues.append('风险段须为1至4段')
    if len(suggestions) != len(sections):
        issues.append(f'整改建议须与风险段一一对应（当前风险段{len(sections)}段、建议{len(suggestions)}条）')
    cited = set()
    for index, section in enumerate(sections):
        fields(section, 'heading body evidence_ids')
        refs(section['evidence_ids'], f'risk_sections[{index}].evidence_ids')
        cited.update(section['evidence_ids'])
        text(section['heading'], f'risk_sections[{index}].heading', fact_only=True)
        text(section['body'], f'risk_sections[{index}].body', fact_only=True)
    if missing := set(brief['mandatory_p0_evidence_ids']) - cited:
        issues.append('正文遗漏P0底线实测引用：' + '、'.join(sorted(missing)))
    for index, advice in enumerate(suggestions):
        fields(advice, 'heading body')
        text(advice['heading'], f'suggestions[{index}].heading')
        text(advice['body'], f'suggestions[{index}].body')
    appendix = letter['appendix_evidence_ids']
    require(isinstance(appendix, list), '附表须含1至18项实测引用')
    if not 1 <= len(appendix) <= 18:
        issues.append('附表须含1至18项实测引用')
    refs(appendix, 'appendix_evidence_ids')

    if len(issues) == 1:
        raise AnalysisError('风险报告：' + issues[0])
    if issues:
        details = '\n'.join(f'{i}. {issue}' for i, issue in enumerate(issues, 1))
        raise AnalysisError(f'风险报告：提交未通过，共发现 {len(issues)} 项问题，请一次全部修正后再提交：\n'
                            f'{details}\n（若缺实查引用请先补调 fetch_org_metrics；修正时请保留已覆盖的 P0 底线。）')


def _render(brief, structured, rows):
    parts = [structured['title'], f"分析对象：{structured['recipient']}", '一、风险概况', structured['opening']]
    if structured['overview']:
        parts.append(structured['overview'])
    for key, section_title in (('risk_sections', '二、主要风险与指标表现'), ('suggestions', '三、风险防范与整改建议')):
        parts.append(section_title)
        for index, item in enumerate(structured[key]):
            heading = NUMBERING_PREFIX.sub('', item['heading']).rstrip('。')
            parts.append(f"（{NUMERALS[index]}）{heading}。{item['body']}")
    closing = NUMBERING_PREFIX.sub('', structured['closing_requirement'])
    parts.extend(['四、后续跟踪安排', closing, '编制部门：风险管理部', f"报告日期：{brief['issue_date']}",
                  '附表：主要监测指标实测情况一览表'])
    table = ['| 监测指标 | 本期实测 | 全辖排名 | 数据日期 |', '| --- | --- | --- | --- |']
    displays = {ref: format_formal_display(row['value'], row['unit'], row['value_display'])
                for ref, row in rows.items()}
    for ref in structured['appendix_evidence_ids']:
        row = rows[ref]
        rank = f"第 {row['rank']} / {row['population']} 名" if row['rank'] else '—'
        table.append(f"| {row['indicator_name']} | {displays[ref]} | {rank} | {row['data_date']} |")

    # 原值略低于一亿元时可显示为 10,000.00万元，正文照录实测展示时须保留原分档。
    rounded_limits = {'10,000.00万元', '-10,000.00万元'}.intersection(displays.values())

    def format_prose_money(match):
        if match.group().lstrip('+') in rounded_limits:
            return match.group()
        return _formal_prose(match)

    # 编号、日期及表格的结构化列不参加正文的数值替换。
    body = PROSE_DECIMAL.sub(_formal_prose, '\n\n'.join(parts[2:]))
    body = PROSE_MONEY.sub(format_prose_money, body)
    return '\n\n'.join([*parts[:2], body, '\n'.join(table)])


def render_structured_letter(case, structured, read_evidence_ids):
    current, observed = _archive_metrics(case)
    rules = _rules_for_case(case, current)
    brief = _brief(case, current, observed, rules)
    validate_letter(brief, structured, read_evidence_ids, rules['cautions'])
    return _render(brief, structured, observed)


def compose_risk_letter(case) -> str:
    return compose_risk_letter_with_trace(case)[0]


def compose_risk_letter_with_trace(case) -> tuple[str, dict]:
    current, observed = _archive_metrics(case)
    rules = _rules_for_case(case, current)
    if not (rules['mandatory_p0_clues'] or rules['scan_signals']):
        raise AnalysisError('当期有效观测未达到突出风险条件，不生成风险报告。')
    brief = _brief(case, current, observed, rules)
    result = provider.draft_risk_letter(brief)
    try:
        validate_letter(brief, result['letter'], result['read_evidence_ids'], rules['cautions'])
    except AnalysisError as exc:
        raise AnalysisError(str(exc), diagnostics=result['diagnostics']) from exc
    return _render(brief, result['letter'], observed), result['diagnostics']

