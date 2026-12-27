export type SevenStateCode = 'S01' | 'S02' | 'S03' | 'S04' | 'S05' | 'S06' | 'S07'

export type SevenStateKey =
  | 'compliant'
  | 'non_compliant'
  | 'not_applicable'
  | 'insufficient_data'
  | 'manual_review'
  | 'evaluation_pending'
  | 'technical_failure'
  | 'not_executed'

export type SevenStateTone = 'success' | 'danger' | 'neutral' | 'warning' | 'info'

export interface SevenStateProjection {
  code: SevenStateCode | null
  key: SevenStateKey
  label: string
  reasonSummary: string
  dimension: 'clinical' | 'system_material'
  tone: SevenStateTone
  dataGapSubcode: string | null
}

export interface SevenStateInput {
  rule_id?: string
  rule_code?: string
  status?: string
  result_status?: string
  reason_code?: string
  is_compliant?: boolean | null
  is_confirmed_issue?: boolean
  business_status_code?: string | null
  business_status?: string | null
  business_status_label?: string | null
  business_reason_summary?: string | null
  business_dimension?: string | null
  data_gap_subcode?: string | null
  missing_sources?: string[]
  missing_fields?: string[]
  data_gap_details?: {
    reason_code?: string
    reason_label?: string
    missing_sources?: string[]
    missing_fields?: string[]
  }
  customer_display_facts?: Record<string, unknown>
  decision_facts?: Record<string, unknown>
  metadata?: Record<string, unknown>
  dedup_group_key?: string
  linked_primary_rule_id?: string
  is_deduction_counted?: boolean
  linked_defect_note?: string
  event_key?: string
  dedup_event_key?: string
  dedup_event_keys?: readonly string[]
  event_keys?: readonly string[]
  event_results?: readonly Record<string, unknown>[]
  event_ref?: string
  medical_event_key?: string
  medical_event_id?: string
  event_id?: string
  exam_id?: string
  exam_no?: string
  lab_id?: string
  culture_id?: string
  critical_value_id?: string
  crisis_value_id?: string
  death_event_id?: string
  independent_defect?: boolean
  actual_defect_key?: string
  defect_key?: string
  defect_type?: string
  deduction_suppressed?: boolean
  suppression_note?: string
}

const TECHNICAL_REASON_CODES = new Set([
  'model_invalid_output',
  'model_call_failed',
  'model_timeout',
  'model_rate_limited',
  'model_unavailable',
  'model_response_truncated',
  'schema_mismatch',
  'evidence_grounding_failed',
  'json_parse_error',
  'llm_client_unconfigured',
  'source_query_error',
  'decision_contract_violation',
  'customer_result_contract_violation',
  'canonical_result_envelope_invalid',
  'execution_exception',
  'internal_error',
])

const PENDING_WINDOW_CODES = new Set([
  'evaluation_window_not_mature',
  'evaluation_window_not_started',
])

const MANUAL_REVIEW_CODES = new Set([
  'manual_review_required',
  'applicability_conflict',
  'evidence_conflict',
  'diagnosis_conflict',
  'malignancy_diagnosis_conflict',
  'semantic_conflict',
  'clinical_judgment_required',
])

const DATA_GAP_SUBCODE_LABELS: Record<string, string> = {
  D01: '来源未接入',
  D02: '来源查询失败或权限不足',
  D03: '必要文书未取得',
  D04: '必要字段缺失',
  D05: '权威时间缺失',
  D06: '事件关联无法确定',
  D07: '数据版本或时间冲突',
  D08: '材料覆盖范围未证明',
  D09: '数据迟到或尚未发布',
  D10: '数据质量异常',
}

const DATA_GAP_SUBCODE_BY_REASON: Record<string, string> = {
  source_unavailable: 'D01',
  source_query_failed: 'D02',
  target_report_missing: 'D03',
  rescue_record_missing_after_trigger: 'D03',
  required_field_missing: 'D04',
  transfusion_comparison_fields_unavailable: 'D04',
  authoritative_time_missing: 'D05',
  authoritative_report_time_missing: 'D05',
  document_completion_time_missing: 'D05',
  rescue_end_time_missing: 'D05',
  positive_assertion_not_explicit: 'D05',
  association_failed: 'D06',
  linkage_unresolved: 'D06',
  authoritative_time_conflict: 'D07',
  source_empty: 'D08',
  source_truncated: 'D08',
  source_readiness_unproven: 'D08',
  applicability_source_gap: 'D08',
  candidate_scope_incomplete: 'D08',
  diagnosis_scope_uncertain: 'D08',
  report_not_final: 'D09',
  data_late_arrival: 'D09',
}

const SPECIFIC_S04_BY_RULE_AND_CODE: Record<string, string> = {
  'LX0609-06-01-01::source_unavailable': '缺少检查报告',
  'LX0609-06-01-01::source_empty': '缺少检查报告',
  'LX0609-06-01-01::target_report_missing': '缺少检查报告',
  'LX0609-06-01-02::source_unavailable': '缺少检查医嘱或检查前病程依据',
  'LX0609-06-01-03::source_unavailable': '缺少检查报告',
  'LX0609-06-01-03::source_empty': '缺少检查报告',
  'LX0609-06-01-03::target_report_missing': '缺少检查报告',
  'LX0609-06-01-04::source_unavailable': '缺少检查报告',
  'LX0609-06-01-04::source_empty': '缺少检查报告',
  'LX0609-06-01-04::target_report_missing': '缺少检查报告',
  'LX0609-06-01-04::authoritative_report_time_missing': '缺少检查报告权威时间',
  'LX0609-06-01-04::association_failed': '检查医嘱与报告关联无法确定',
  'LX0609-06-01-05::source_unavailable': '缺少检查报告',
  'LX0609-06-01-05::source_empty': '缺少检查报告',
  'LX0609-06-01-05::target_report_missing': '缺少检查报告',
  'LX0609-06-03-02::target_report_missing': '缺少微生物培养报告',
  'LX0609-06-03-03::target_report_missing': '缺少微生物培养报告',
  'LX0609-06-03-04::target_report_missing': '缺少微生物培养报告',
  'LX0609-06-02-01::target_report_missing': '缺少病理检查报告',
  'LX0609-06-02-01::source_empty': '缺少病理检查报告',
  'LX0609-02-01-02::positive_assertion_not_explicit': '缺少查房医师职称依据',
  'LX0609-02-01-02::required_field_missing': '缺少查房医师职称依据',
  'LX0609-02-01-02::physician_title_missing': '缺少查房医师职称依据',
  'LX0609-02-01-02::source_readiness_unproven': '缺少查房医师职称依据',
  'LX0609-02-01-02::source_empty': '缺少查房医师职称依据',
  'LX0609-02-01-01::positive_assertion_not_explicit': '缺少主治医师查房时间或职称依据',
  'LX0609-01-02-01::document_completion_time_missing': '缺少首次病程记录完成时间',
  'LX0609-01-01-01::document_completion_time_missing': '缺少入院记录完成时间',
  'LX0609-01-01-01::authoritative_time_missing': '缺少入院时间或入院记录时间',
  'LX0609-08-01-01::authoritative_time_missing': '缺少出院时间或出院记录完成时间',
  'LX0609-05-01-04::authoritative_time_missing': '缺少病原学标本采样时间',
}

const SPECIFIC_S04_BY_RULE: Record<string, string> = {
  'LX0609-10-01-01': '无法确认经治医师变更',
  'LX0609-02-01-02': '缺少查房医师职称依据',
  'LX0609-03-01-01': '未取得有效会诊意见',
  'LX0609-03-01-02': '未取得有效会诊申请资料',
  'LX0609-03-01-03': '未取得有效会诊意见',
  'LX0609-03-01-04': '未取得有效会诊意见',
  'LX0609-03-01-05': '未取得有效会诊意见',
  'LX0609-06-01-01': '缺少检查报告',
  'LX0609-06-01-03': '缺少检查报告',
  'LX0609-06-01-04': '缺少检查报告',
  'LX0609-06-01-05': '缺少检查报告',
  'LX0609-06-03-02': '缺少微生物培养报告',
  'LX0609-06-03-03': '缺少微生物培养报告',
  'LX0609-06-03-04': '缺少微生物培养报告',
  'LX0609-06-02-01': '缺少病理检查报告或覆盖证明',
  'LX0609-06-02-02': '缺少病理取材资料或覆盖证明',
  'LX0609-06-02-03': '缺少病理报告或病程覆盖证明',
  'LX0609-04-02-06': '缺少住院转归或死亡记录依据',
  'LX0609-04-02-08': '缺少死亡记录或死亡时间依据',
  'LX0609-04-02-09': '缺少死亡记录权威时间依据',
  'LX0609-09-02-01': '缺少住院转归或死亡讨论依据',
  'LX0609-04-01-01': '缺少手术资料覆盖范围证明',
  'LX0609-04-02-01': '缺少手术记录或手术时间依据',
  'LX0609-04-04-03': '缺少麻醉方式或麻醉记录单依据',
  'LX0609-04-05-03': '缺少手术或术后首次病程依据',
  'LX0609-06-04-01': '缺少危急值报告时间或处置来源证明',
  'LX0609-06-04-02': '缺少危急值处置来源覆盖证明',
  'LX0609-05-02-01': '缺少院方正式化疗药品目录或医嘱依据',
  'LX0609-08-01-02': '缺少出院带药处方或带药明细依据',
}

function collectDiagnosticCodes(item: SevenStateInput): Set<string> {
  const codes = new Set<string>()
  const sources: Array<Record<string, unknown>> = [item as Record<string, unknown>]
  const meta = item.metadata
  if (meta && typeof meta === 'object' && !Array.isArray(meta)) {
    sources.push(meta)
    for (const diagKey of ['model_failure_diagnostics', 'delivery_contract_diagnostics']) {
      const diag = meta[diagKey]
      if (diag && typeof diag === 'object' && !Array.isArray(diag)) {
        sources.push(diag as Record<string, unknown>)
      }
    }
  }
  const raw = item as Record<string, unknown>
  for (const diagKey of ['model_failure_diagnostics', 'delivery_contract_diagnostics']) {
    const diag = raw[diagKey]
    if (diag && typeof diag === 'object' && !Array.isArray(diag)) {
      sources.push(diag as Record<string, unknown>)
    }
  }
  for (const src of sources) {
    for (const key of ['reason_code', 'failure_kind', 'error_code', 'error_kind', 'validation_code']) {
      const val = norm(src[key]).toLowerCase()
      if (val) codes.add(val)
    }
    const valCodes = src.validation_codes
    if (Array.isArray(valCodes)) {
      for (const vc of valCodes) {
        const t = norm(vc).toLowerCase()
        if (t) codes.add(t)
      }
    }
  }
  return codes
}

function specificS07Reason(reasonCode: string, diagCodes: Set<string>): string {
  const allCodes = new Set<string>(diagCodes)
  if (reasonCode) allCodes.add(reasonCode)
  const arr = Array.from(allCodes)
  if (arr.some((c) => c.includes('grounding'))) return '模型引用证据校验失败'
  if (arr.some((c) => ['schema_mismatch', 'model_invalid_output', 'json_parse_error'].includes(c))) {
    return '模型输出格式校验失败'
  }
  if (arr.some((c) => c.includes('timeout'))) return '模型调用超时'
  if (arr.some((c) => c.includes('rate_limit'))) return '模型服务限流'
  if (arr.some((c) => ['source_query_error', 'source_query_failed'].includes(c))) {
    return '数据来源查询异常'
  }
  if (
    arr.some((c) =>
      ['customer_result_contract_violation', 'decision_contract_violation'].includes(c),
    )
  ) {
    return '结果交付合同校验失败'
  }
  return '模型或系统执行异常'
}

const SPECIFIC_S06_BY_RULE: Record<string, string> = {
  'LX0609-06-02-01': '病理报告尚未到期',
  'LX0609-06-02-03': '病理报告尚未到期',
  'LX0609-09-02-01': '死亡讨论7日时限尚未到期',
  'LX0609-05-01-03': '抗菌药物48～72小时评价窗未到期',
  'LX0609-06-01-04': '检查报告后24小时观察窗未到期',
  'LX0609-06-01-05': '检查报告后24小时观察窗未到期',
  'LX0609-06-03-03': '培养报告后24小时观察窗未到期',
  'LX0609-06-03-04': '培养报告后24小时观察窗未到期',
}

const SPECIFIC_S05_BY_RULE: Record<string, string> = {
  'LX0609-08-01-04': '恶性肿瘤诊断存在冲突',
  'LX0609-01-02-02': '鉴别诊断关联需临床确认',
  'LX0609-08-01-05': '出院诊疗经过关联需临床确认',
  'LX0609-04-01-02': '急诊抢救手术判定存在冲突',
}

const BUILTIN_DEDUP_PRIMARY: Record<string, { groupKey: string; primary: string }> = {
  'LX0609-06-01-05': { groupKey: 'ct_mri_result_recording', primary: 'LX0609-06-01-04' },
  'LX0609-06-03-04': { groupKey: 'culture_result_recording', primary: 'LX0609-06-03-03' },
  'LX0609-06-04-01': { groupKey: 'critical_value_disposition', primary: 'LX0609-06-04-02' },
  'LX0609-04-02-08': { groupKey: 'death_record_missing', primary: 'LX0609-04-02-06' },
  'LX0609-04-02-09': { groupKey: 'death_record_missing', primary: 'LX0609-04-02-06' },
  'LX0609-03-01-05': { groupKey: 'consultation_recommendation_disposition', primary: 'LX0609-03-01-04' },
  'LX0609-10-02-01': { groupKey: 'transfer_record_missing', primary: 'LX0609-10-02-02' },
}

const BUILTIN_PRIMARY_SET = new Set([
  'LX0609-06-01-04',
  'LX0609-06-03-03',
  'LX0609-06-04-02',
  'LX0609-04-02-06',
  'LX0609-03-01-04',
  'LX0609-10-02-02',
])

// 与后端 luxian_0609_rule_master_v1.json phase_status != phase_1_target 及 acceptance_only 保持一致，
// 用于 SC02 排除冻结暂停占位与仅验收规则，同时严格保留正式启用规则的真实 not_executed 覆盖率保护。
const PAUSED_PHASE_RULE_IDS = new Set([
  'LX0609-03-01-02',
  'LX0609-03-01-03',
  'LX0609-03-02-01',
  'LX0609-04-02-02',
  'LX0609-04-02-03',
  'LX0609-04-02-04',
  'LX0609-04-02-05',
  'LX0609-04-02-06',
  'LX0609-04-02-07',
  'LX0609-04-02-08',
  'LX0609-04-02-09',
  'LX0609-04-04-01',
  'LX0609-04-04-02',
  'LX0609-05-01-01',
  'LX0609-05-01-02',
  'LX0609-05-01-05',
  'LX0609-05-03-01',
  'LX0609-06-03-01',
  'LX0609-07-01-01',
  'LX0609-07-01-02',
  'LX0609-07-01-03',
  'LX0609-07-02-01',
  'LX0609-07-02-02',
  'LX0609-07-03-01',
  'LX0609-07-04-01',
  'LX0609-07-04-02',
  'LX0609-08-01-03',
  'LX0609-09-02-01',
  'LX0609-11-01-01',
  'LX0609-11-02-01',
  'LX0609-11-02-02',
  'LX0609-11-03-01',
  'LX0609-11-03-02',
  'LX0609-12-02-01',
])

const ACCEPTANCE_ONLY_RULE_IDS = new Set([
  'LX0609-04-01-02',
  'LX0609-04-03-01',
])

const CONSULTATION_DEDUP_RULES = new Set(['LX0609-03-01-04', 'LX0609-03-01-05'])
const CONSULTATION_HASHED_MEASURE_RE = /^m_[0-9a-fA-F]{6,}$/
const CONSULTATION_TEMPORAL_MODIFIER_RE =
  /(?:明晨|今晨|今日|今天|明天|明日|次日|当日|当天|择期|择日|近期|随时|必要时|定期|动态|及时|尽快|尽早|按时|立即|急查|急行|即刻|早日)/g
const CONSULTATION_LEADING_VERB_RE =
  /^(?:建议|可|请|考虑|予以|给予|予|加用|使用|应用|口服|静脉|静推|静滴|完善|复查|查|行|做|进行|接受|继续|维持|该|此|上述|相关|进一步|再)+/
const CONSULTATION_NON_WORD_RE = /[^\u4e00-\u9fffA-Za-z0-9]+/g
const CONSULTATION_GENERIC_MEASURE_RE = /^(?:检查|治疗|操作|处理|手术治疗)+$/

const DEATH_RECORD_SINGLETON_RULES = new Set([
  'LX0609-04-02-06',
  'LX0609-04-02-08',
  'LX0609-04-02-09',
])
const DEATH_RECORD_SINGLETON_EVENT_KEY = 'same_visit_singleton_death_record'
const EVENT_IDENTITY_UNPROVEN_STATUS = 'event_identity_unproven'
const EVENT_IDENTITY_UNPROVEN_NOTE =
  '缺少同事件唯一标识，无法确认是否同一医疗事件，暂不自动免重复扣分'
const PLACEHOLDER_EVENT_KEYS = new Set(['', 'none', 'null', 'unknown', 'n/a', 'na', '-'])

const STATE_PRIORITY: Record<SevenStateCode, number> = {
  S07: 70,
  S02: 60,
  S05: 50,
  S04: 40,
  S06: 30,
  S01: 20,
  S03: 10,
}
const NOT_EXECUTED_PRIORITY = 25

function isKnownDistinctDefectPair(ruleA: string, ruleB: string): boolean {
  const pair = [ruleA, ruleB].sort().join('::')
  return (
    pair === 'LX0609-04-02-06::LX0609-09-02-01' ||
    pair === 'LX0609-06-01-01::LX0609-06-01-04' ||
    pair === 'LX0609-06-01-01::LX0609-06-01-05'
  )
}

function canMergeAsSameDefect(
  metaA: ExtractedLinkageMeta,
  metaB: ExtractedLinkageMeta,
): boolean {
  if (metaA.independentDefect || metaB.independentDefect) return false
  if (metaA.actualDefectKey && metaB.actualDefectKey && metaA.actualDefectKey !== metaB.actualDefectKey) {
    return false
  }
  if (metaA.defectKey && metaB.defectKey && metaA.defectKey !== metaB.defectKey) {
    return false
  }
  if (metaA.defectType && metaB.defectType && metaA.defectType !== metaB.defectType) {
    return false
  }
  if (isKnownDistinctDefectPair(metaA.ruleId, metaB.ruleId)) {
    return Boolean(
      metaA.actualDefectKey &&
        metaB.actualDefectKey &&
        metaA.actualDefectKey === metaB.actualDefectKey,
    )
  }
  const pair = [metaA.ruleId, metaB.ruleId].sort().join('::')
  if (pair === 'LX0609-10-02-01::LX0609-10-02-02') {
    const meta01 = metaA.ruleId === 'LX0609-10-02-01' ? metaA : metaB
    if (meta01.effectiveEventKey.endsWith(':late')) return false
    if (
      meta01.reasonCode === 'threshold_exceeded' &&
      !meta01.effectiveEventKey.endsWith(':missing')
    ) {
      return false
    }
  }
  return true
}

function normalizeConsultationDedupKey(ruleId: string, token: string): string {
  if (!CONSULTATION_DEDUP_RULES.has(ruleId) || !token.includes(':')) return token
  const idx = token.lastIndexOf(':')
  const prefix = token.slice(0, idx)
  const measure = token.slice(idx + 1)
  if (!prefix || !measure || CONSULTATION_HASHED_MEASURE_RE.test(measure)) return token
  const cleaned = measure.trim().replace(CONSULTATION_NON_WORD_RE, '')
  if (!cleaned) return token
  let stripped = cleaned.replace(CONSULTATION_LEADING_VERB_RE, '')
  stripped = stripped.replace(CONSULTATION_TEMPORAL_MODIFIER_RE, '')
  stripped = stripped.replace(CONSULTATION_LEADING_VERB_RE, '')
  if (stripped.length < 2 || CONSULTATION_GENERIC_MEASURE_RE.test(stripped)) return token
  return `${prefix}:${stripped.toUpperCase()}`
}

function normEventToken(value: unknown): string {
  if (value === null || value === undefined || typeof value === 'boolean') return ''
  if (typeof value !== 'string' && typeof value !== 'number') return ''
  const text = String(value).trim()
  if (PLACEHOLDER_EVENT_KEYS.has(text.toLowerCase())) return ''
  return text
}

interface ExtractedLinkageMeta {
  ruleId: string
  reasonCode: string
  dedupGroupKey: string
  linkedPrimaryRuleId: string
  isDeductionCounted: boolean | undefined
  linkedDefectNote: string
  eventKey: string
  effectiveEventKey: string
  effectiveEventKeys: string[]
  independentDefect: boolean
  actualDefectKey: string
  defectKey: string
  defectType: string
}

function extractSingleEventKeyFromSources(sources: Array<Record<string, unknown>>): string {
  for (const key of [
    'dedup_event_key',
    'event_key',
    'event_ref',
    'medical_event_key',
    'medical_event_id',
    'event_id',
    'consultation_defect_key',
  ]) {
    for (const src of sources) {
      const val = normEventToken(src[key])
      if (val) return val
    }
  }
  const typedGroups: Array<[string, string[]]> = [
    ['exam', ['exam_id', 'exam_no', 'exam_event_id', 'study_id']],
    ['lab', ['lab_id', 'lab_no', 'culture_id', 'lab_event_id', 'specimen_id']],
    ['cv', ['critical_value_id', 'crisis_value_id', 'cv_id', 'critical_event_id']],
    ['death', ['death_event_id']],
  ]
  for (const [prefix, keys] of typedGroups) {
    for (const key of keys) {
      for (const src of sources) {
        const val = normEventToken(src[key])
        if (val) return `${prefix}:${val}`
      }
    }
  }
  return ''
}

function extractEventKeysFromSources(
  sources: Array<Record<string, unknown>>,
  ruleId: string,
): string[] {
  const collected: string[] = []
  for (const key of ['dedup_event_keys', 'event_keys']) {
    for (const src of sources) {
      const rawList = src[key]
      if (Array.isArray(rawList)) {
        for (const rawVal of rawList) {
          const token = normEventToken(rawVal)
          if (token) {
            const normalized = normalizeConsultationDedupKey(ruleId, token)
            if (!collected.includes(normalized)) collected.push(normalized)
          }
        }
      }
    }
    if (collected.length) return collected.sort()
  }
  const single = extractSingleEventKeyFromSources(sources)
  for (const src of sources) {
    const eventResults = src.event_results
    if (!Array.isArray(eventResults) || eventResults.length < 2) continue
    const nonCompliant = eventResults.filter((ev) => {
      if (!ev || typeof ev !== 'object' || Array.isArray(ev)) return false
      const st = norm((ev as Record<string, unknown>).event_status || (ev as Record<string, unknown>).status).toLowerCase()
      return st === 'non_compliant' || st === 'failed'
    }) as Array<Record<string, unknown>>
    if (!nonCompliant.length) continue
    const derived: string[] = []
    let allIdentifiable = true
    for (const ev of nonCompliant) {
      let evKey = extractSingleEventKeyFromSources([ev])
      if (!evKey && single) {
        const evPos = ev.event_position
        const evTime = normEventToken(ev.report_time || ev.order_time || ev.transfer_order_time)
        if (typeof evPos === 'number' && Number.isInteger(evPos) && evPos >= 1) {
          evKey = evTime ? `event_pos:${evPos}|time:${evTime}` : `event_pos:${evPos}`
        }
      }
      if (!evKey) {
        allIdentifiable = false
        break
      }
      if (!derived.includes(evKey)) derived.push(evKey)
    }
    if (allIdentifiable && derived.length) return derived.sort()
  }
  return single ? [normalizeConsultationDedupKey(ruleId, single)] : []
}

function extractLinkageMeta(item: SevenStateInput): ExtractedLinkageMeta {
  const sources: Array<Record<string, unknown>> = [item as Record<string, unknown>]
  for (const containerKey of ['customer_display_facts', 'decision_facts', 'metadata'] as const) {
    const nested = item[containerKey]
    if (nested && typeof nested === 'object' && !Array.isArray(nested)) {
      sources.push(nested)
    }
  }
  const firstStr = (...keys: string[]): string => {
    for (const src of sources) {
      for (const key of keys) {
        const val = src[key]
        if (typeof val === 'string' && val.trim()) return val.trim()
      }
    }
    return ''
  }
  const firstBool = (...keys: string[]): boolean | undefined => {
    for (const src of sources) {
      for (const key of keys) {
        const val = src[key]
        if (typeof val === 'boolean') return val
      }
    }
    return undefined
  }
  const ruleId = norm(item.rule_id || item.rule_code).toUpperCase()
  const eventKeys = extractEventKeysFromSources(sources, ruleId)
  const eventKey = eventKeys[0] || ''
  const independentDefect = firstBool('independent_defect') === true
  const effectiveEventKeys = eventKeys.length
    ? eventKeys
    : !independentDefect && DEATH_RECORD_SINGLETON_RULES.has(ruleId)
      ? [DEATH_RECORD_SINGLETON_EVENT_KEY]
      : ['']
  const effectiveEventKey = effectiveEventKeys[0] || ''
  return {
    ruleId,
    reasonCode: firstStr('reason_code').toLowerCase(),
    dedupGroupKey: firstStr('dedup_group_key'),
    linkedPrimaryRuleId: firstStr(
      'linked_primary_rule_id',
      'primary_defect_rule_id',
      'dedup_primary_rule_id',
    ).toUpperCase(),
    isDeductionCounted: firstBool('is_deduction_counted'),
    linkedDefectNote: firstStr('linked_defect_note', 'deduction_suppression_note'),
    eventKey,
    effectiveEventKey,
    effectiveEventKeys,
    independentDefect,
    actualDefectKey: normEventToken(firstStr('actual_defect_key')),
    defectKey: normEventToken(firstStr('defect_key')),
    defectType: normEventToken(firstStr('defect_type')),
  }
}

function isConfirmedIssueItem(item: SevenStateInput): boolean {
  if (typeof item.is_confirmed_issue === 'boolean') return item.is_confirmed_issue
  return norm(item.status || item.result_status).toLowerCase() === 'non_compliant'
}

function norm(value: unknown): string {
  return String(value ?? '').trim()
}

function toneForCode(code: SevenStateCode | null): SevenStateTone {
  switch (code) {
    case 'S01':
      return 'success'
    case 'S02':
      return 'danger'
    case 'S03':
      return 'neutral'
    case 'S04':
      return 'warning'
    case 'S05':
      return 'info'
    case 'S06':
      return 'info'
    case 'S07':
      return 'danger'
    default:
      return 'neutral'
  }
}

function strictString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

const TECHNICAL_RAW_STATUSES = new Set([
  'technical_error',
  'technical_failure',
  'failed',
  'error',
  'technical_error_internal',
  'rejected_by_system',
])

const FORBIDDEN_GENERIC_SUMMARY_DETAILS = new Set([
  '待核实',
  '资料待核实',
  '现有数据不足',
  '合规',
  '不合规',
  '不适用',
])

function isValidPersistedSummary(
  summary: string,
  label: string,
  code: SevenStateCode | null,
): boolean {
  if (!summary || summary.includes('待核实')) return false
  if (code === 'S01' || code === 'S02' || code === 'S03') {
    return summary === label
  }
  if (code === 'S06' && summary === label) return true
  for (const sep of ['·', ' · ']) {
    const prefix = `${label}${sep}`
    if (summary.startsWith(prefix)) {
      const detail = summary.slice(prefix.length).trim()
      return Boolean(detail) && !FORBIDDEN_GENERIC_SUMMARY_DETAILS.has(detail)
    }
  }
  return false
}

function computeAuthoritativeSevenState(item: SevenStateInput): SevenStateProjection {
  if (!item || typeof item !== 'object') {
    return {
      code: 'S04',
      key: 'insufficient_data',
      label: '数据不足',
      reasonSummary: '数据不足·缺少必要受控资料',
      dimension: 'system_material',
      tone: 'warning',
      dataGapSubcode: 'D08',
    }
  }

  const ruleId = (strictString(item.rule_id) || strictString(item.rule_code)).toUpperCase()
  let status = (strictString(item.status) || strictString(item.result_status)).toLowerCase()
  if (!status) {
    if (item.is_confirmed_issue === true || item.is_compliant === false) status = 'non_compliant'
    else if (item.is_compliant === true) status = 'compliant'
  }
  const reasonCode = strictString(item.reason_code).toLowerCase()
  const diagCodes = collectDiagnosticCodes(item)
  const facts =
    (item.customer_display_facts && typeof item.customer_display_facts === 'object'
      ? item.customer_display_facts
      : null) ||
    (item.decision_facts && typeof item.decision_facts === 'object' ? item.decision_facts : null)
  const failureKind = strictString(facts?.failure_kind).toLowerCase()
  const verificationKind = strictString(facts?.verification_kind).toLowerCase()

  if (
    TECHNICAL_RAW_STATUSES.has(status) ||
    TECHNICAL_REASON_CODES.has(reasonCode) ||
    Array.from(diagCodes).some((code) => TECHNICAL_REASON_CODES.has(code))
  ) {
    const detail = specificS07Reason(reasonCode, diagCodes)
    return {
      code: 'S07',
      key: 'technical_failure',
      label: '技术异常',
      reasonSummary: `技术异常·${detail}`,
      dimension: 'system_material',
      tone: 'danger',
      dataGapSubcode: null,
    }
  }

  if (status === 'compliant') {
    return {
      code: 'S01',
      key: 'compliant',
      label: '合规',
      reasonSummary: '合规',
      dimension: 'clinical',
      tone: 'success',
      dataGapSubcode: null,
    }
  }
  if (status === 'non_compliant') {
    return {
      code: 'S02',
      key: 'non_compliant',
      label: '不合规',
      reasonSummary: '不合规',
      dimension: 'clinical',
      tone: 'danger',
      dataGapSubcode: null,
    }
  }
  // 暂未到评价时点 (S06)：无论底层规范状态为 not_applicable 还是 data_gap，未到期均统一投影为 S06，不得误投 S03
  if (PENDING_WINDOW_CODES.has(reasonCode) || PENDING_WINDOW_CODES.has(failureKind)) {
    const detail = SPECIFIC_S06_BY_RULE[ruleId] || '观察时限尚未届满'
    return {
      code: 'S06',
      key: 'evaluation_pending',
      label: '暂未到评价时点',
      reasonSummary: `暂未到评价时点·${detail}`,
      dimension: 'system_material',
      tone: 'info',
      dataGapSubcode: null,
    }
  }
  if (status === 'not_applicable') {
    return {
      code: 'S03',
      key: 'not_applicable',
      label: '不适用',
      reasonSummary: '不适用',
      dimension: 'clinical',
      tone: 'neutral',
      dataGapSubcode: null,
    }
  }
  const isMalignancyUncertain =
    ruleId === 'LX0609-08-01-04' &&
    verificationKind === 'malignant_diagnosis_applicability_uncertain'
  const isMalignancyConflict =
    ruleId === 'LX0609-08-01-04' &&
    (['association_failed', 'applicability_conflict', 'evidence_conflict', 'manual_review_required'].includes(
      reasonCode,
    ) ||
      failureKind.includes('conflict') ||
      isMalignancyUncertain)
  if (
    isMalignancyConflict ||
    MANUAL_REVIEW_CODES.has(reasonCode) ||
    ['rescue_evidence_conflict', 'diagnosis_conflict', 'malignancy_diagnosis_conflict'].includes(
      failureKind,
    ) ||
    ['uncertain', 'evaluation_unknown', 'ai_suggested_non_compliant', 'ai_suggested_compliant'].includes(
      status,
    )
  ) {
    const detail =
      isMalignancyUncertain &&
      !['association_failed', 'applicability_conflict', 'evidence_conflict'].includes(reasonCode)
        ? '恶性肿瘤诊断待排需临床复核'
        : SPECIFIC_S05_BY_RULE[ruleId] ||
          (reasonCode.includes('conflict') || failureKind.includes('conflict')
            ? '临床证据存在冲突'
            : '需临床专业确认')
    return {
      code: 'S05',
      key: 'manual_review',
      label: '需人工复核',
      reasonSummary: `需人工复核·${detail}`,
      dimension: 'clinical',
      tone: 'info',
      dataGapSubcode: null,
    }
  }
  if (status === 'not_executed') {
    if (reasonCode === 'policy_definition_pending') {
      return {
        code: null,
        key: 'not_executed',
        label: '未执行',
        reasonSummary: '未执行·规则口径待明确暂停',
        dimension: 'system_material',
        tone: 'neutral',
        dataGapSubcode: null,
      }
    }
    return {
      code: 'S04',
      key: 'insufficient_data',
      label: '数据不足',
      reasonSummary: '数据不足·该项本次未完成执行',
      dimension: 'system_material',
      tone: 'warning',
      dataGapSubcode: 'D08',
    }
  }

  let subcode = DATA_GAP_SUBCODE_BY_REASON[reasonCode] || 'D08'
  if (
    ruleId === 'LX0609-10-01-01' &&
    (reasonCode === 'source_empty' || reasonCode === 'source_readiness_unproven')
  ) {
    subcode = reasonCode === 'source_empty' ? 'D01' : 'D08'
  } else if (
    ruleId === 'LX0609-02-01-02' &&
    (reasonCode === 'positive_assertion_not_explicit' || reasonCode === 'required_field_missing')
  ) {
    subcode = 'D04'
  } else if (
    ['LX0609-03-01-01', 'LX0609-03-01-03', 'LX0609-03-01-04', 'LX0609-03-01-05'].includes(
      ruleId,
    ) &&
    (reasonCode === 'source_empty' || reasonCode === 'source_unavailable')
  ) {
    subcode = 'D03'
  }

  const missingSources = item.missing_sources || item.data_gap_details?.missing_sources || []
  const missingFields = item.missing_fields || item.data_gap_details?.missing_fields || []
  let detail = ''
  if (failureKind.includes('title') || failureKind.includes('physician_title')) {
    detail = '缺少查房医师职称依据'
  } else if (failureKind.includes('handoff') || failureKind.includes('physician_change')) {
    detail = '无法确认经治医师变更'
  } else if (failureKind.includes('consultation') && failureKind.includes('opinion')) {
    detail = '未取得有效会诊意见'
  } else if (
    failureKind.includes('chemotherapy_catalog') ||
    failureKind.includes('catalog_unconfirmed')
  ) {
    detail = '缺少院方正式化疗药品目录依据'
  } else {
    detail =
      SPECIFIC_S04_BY_RULE_AND_CODE[`${ruleId}::${reasonCode}`] ||
      SPECIFIC_S04_BY_RULE[ruleId] ||
      (missingSources.length ? `缺少${missingSources.slice(0, 2).join('、')}` : '') ||
      (missingFields.length ? `缺少${missingFields.slice(0, 2).join('、')}` : '') ||
      (norm(item.data_gap_details?.reason_label) &&
      !['待核实', '资料待核实', '现有数据不足'].includes(norm(item.data_gap_details?.reason_label))
        ? norm(item.data_gap_details?.reason_label)
        : DATA_GAP_SUBCODE_LABELS[subcode] || '缺少必要受控资料')
  }
  return {
    code: 'S04',
    key: 'insufficient_data',
    label: '数据不足',
    reasonSummary: `数据不足·${detail}`,
    dimension: 'system_material',
    tone: 'warning',
    dataGapSubcode: subcode,
  }
}

export function projectSevenState(item: SevenStateInput): SevenStateProjection {
  const authoritative = computeAuthoritativeSevenState(item)
  if (!item || typeof item !== 'object') return authoritative

  const reasonCode = strictString(item.reason_code).toLowerCase()
  const backendCode = strictString(item.business_status_code).toUpperCase()
  const backendKey = strictString(item.business_status).toLowerCase()
  const backendLabel = strictString(item.business_status_label)
  const backendSummary = strictString(item.business_reason_summary)
  const backendDimension = strictString(item.business_dimension).toLowerCase()

  if (authoritative.code === null && authoritative.key === 'not_executed') {
    if (
      item.business_status_code == null &&
      item.data_gap_subcode == null &&
      backendKey === authoritative.key &&
      backendLabel === authoritative.label &&
      backendDimension === authoritative.dimension &&
      isValidPersistedSummary(backendSummary, authoritative.label, null)
    ) {
      return {
        code: null,
        key: 'not_executed',
        label: backendLabel,
        reasonSummary: backendSummary,
        dimension: 'system_material',
        tone: toneForCode(null),
        dataGapSubcode: null,
      }
    }
    return authoritative
  }

  if (
    backendCode !== authoritative.code ||
    backendKey !== authoritative.key ||
    backendLabel !== authoritative.label ||
    backendDimension !== authoritative.dimension ||
    !isValidPersistedSummary(backendSummary, authoritative.label, authoritative.code)
  ) {
    return authoritative
  }

  if (authoritative.code === 'S04') {
    const subcode = strictString(item.data_gap_subcode).toUpperCase()
    if (!Object.prototype.hasOwnProperty.call(DATA_GAP_SUBCODE_LABELS, subcode)) {
      return authoritative
    }
    if (reasonCode && subcode !== authoritative.dataGapSubcode) {
      return authoritative
    }
    return {
      code: 'S04',
      key: 'insufficient_data',
      label: backendLabel,
      reasonSummary: backendSummary,
      dimension: 'system_material',
      tone: toneForCode('S04'),
      dataGapSubcode: subcode,
    }
  }

  if (item.data_gap_subcode != null) {
    return authoritative
  }

  return {
    code: authoritative.code,
    key: authoritative.key,
    label: backendLabel,
    reasonSummary: backendSummary,
    dimension: authoritative.dimension,
    tone: toneForCode(authoritative.code),
    dataGapSubcode: null,
  }
}

export interface DedupDecision {
  suppressed: boolean
  suppressionNote: string
  linkedPrimaryRuleId: string
  dedupGroupKey: string
  eventKey: string
  dedupEvidenceStatus:
    | 'same_event_verified'
    | 'event_identity_unproven'
    | 'none'
  dedupEvidenceNote: string
}

export interface AuthoritativeSuppressedDeduction {
  rule_id?: string
  event_key?: string
  linked_primary_rule_id?: string
  dedup_group_key?: string
  suppression_note?: string
  dedup_evidence_status?: string
}

export interface AuthoritativeDedupEvidenceNote {
  rule_id?: string
  event_key?: string
  dedup_evidence_status?: string
  dedup_evidence_note?: string
  candidate_primary_rule_id?: string
  dedup_group_key?: string
}

export interface AuthoritativeDedupContext {
  suppressed_deductions?: readonly AuthoritativeSuppressedDeduction[] | null
  dedup_links?: Record<string, AuthoritativeSuppressedDeduction> | null
  dedup_evidence_notes?: Record<string, AuthoritativeDedupEvidenceNote> | null
}

function slotKeyOf(ruleId: string, effectiveEventKey: string): string {
  return `${ruleId}::${effectiveEventKey}`
}

function defaultSuppressionNote(primaryRuleId: string, customNote = ''): string {
  return customNote || `已由主责规则 ${primaryRuleId} 扣分，不重复扣分`
}

function resolveAllEventDedup(allItems: readonly SevenStateInput[]) {
  const slots = new Map<string, ExtractedLinkageMeta>()
  const confirmedByRule = new Map<string, Set<string>>()

  for (const raw of allItems) {
    if (!isConfirmedIssueItem(raw)) continue
    const meta = extractLinkageMeta(raw)
    if (!meta.ruleId) continue
    for (const ekey of meta.effectiveEventKeys) {
      const sk = slotKeyOf(meta.ruleId, ekey)
      const slotMeta: ExtractedLinkageMeta = {
        ...meta,
        eventKey: ekey === DEATH_RECORD_SINGLETON_EVENT_KEY ? '' : ekey,
        effectiveEventKey: ekey,
        effectiveEventKeys: [ekey],
      }
      const existing = slots.get(sk)
      if (!existing) {
        slots.set(sk, slotMeta)
      } else {
        for (const k of [
          'reasonCode',
          'dedupGroupKey',
          'linkedPrimaryRuleId',
          'linkedDefectNote',
          'eventKey',
          'actualDefectKey',
          'defectKey',
          'defectType',
        ] as const) {
          const a = existing[k]
          const b = slotMeta[k]
          if (b && (!a || b < a)) existing[k] = b
        }
        if (existing.isDeductionCounted === true || slotMeta.isDeductionCounted === true) {
          existing.isDeductionCounted = true
        } else if (existing.isDeductionCounted === false || slotMeta.isDeductionCounted === false) {
          existing.isDeductionCounted = false
        }
        existing.independentDefect = existing.independentDefect || slotMeta.independentDefect
      }
      if (!confirmedByRule.has(meta.ruleId)) confirmedByRule.set(meta.ruleId, new Set())
      confirmedByRule.get(meta.ruleId)!.add(ekey)
    }
  }

  const suppressed = new Map<string, DedupDecision>()
  const unproven = new Map<string, DedupDecision>()
  const sortedKeys = Array.from(slots.keys()).sort()

  const recordUnproven = (sk: string, primary: string, groupKey: string) => {
    if (suppressed.has(sk) || unproven.has(sk)) return
    const meta = slots.get(sk)!
    unproven.set(sk, {
      suppressed: false,
      suppressionNote: '',
      linkedPrimaryRuleId: primary,
      dedupGroupKey: groupKey,
      eventKey: meta.effectiveEventKey,
      dedupEvidenceStatus: EVENT_IDENTITY_UNPROVEN_STATUS,
      dedupEvidenceNote: EVENT_IDENTITY_UNPROVEN_NOTE,
    })
  }

  // 1. 显式 linked_primary_rule_id：仅当双方具备非空且一致的可靠事件标识、属同一实际缺陷且主责自身未被免扣
  const candidateExplicitLinks = new Map<string, { psk: string; primary: string }>()
  for (const sk of sortedKeys) {
    const meta = slots.get(sk)!
    if (meta.independentDefect || meta.isDeductionCounted === true) continue
    const primary = meta.linkedPrimaryRuleId
    if (!primary || primary === meta.ruleId) continue
    const primaryEkeys = confirmedByRule.get(primary)
    if (!primaryEkeys) continue
    const ekey = meta.effectiveEventKey
    if (ekey) {
      const psk = slotKeyOf(primary, ekey)
      if (slots.has(psk) && canMergeAsSameDefect(meta, slots.get(psk)!)) {
        candidateExplicitLinks.set(sk, { psk, primary })
      } else if (primaryEkeys.has('')) {
        const emptyPsk = slotKeyOf(primary, '')
        if (slots.has(emptyPsk) && canMergeAsSameDefect(meta, slots.get(emptyPsk)!)) {
          recordUnproven(sk, primary, meta.dedupGroupKey || `linked:${primary}`)
        }
      }
    } else {
      // 无可靠事件标识时绝不凭 linked_primary_rule_id / is_deduction_counted=false 自动免扣
      const anyCompatible = Array.from(primaryEkeys).some((pek) => {
        const pmeta = slots.get(slotKeyOf(primary, pek))
        return pmeta ? canMergeAsSameDefect(meta, pmeta) : false
      })
      if (anyCompatible) {
        recordUnproven(sk, primary, meta.dedupGroupKey || `linked:${primary}`)
      }
    }
  }
  for (const [sk, { psk, primary }] of candidateExplicitLinks.entries()) {
    if (candidateExplicitLinks.has(psk)) continue
    const meta = slots.get(sk)!
    suppressed.set(sk, {
      suppressed: true,
      suppressionNote: defaultSuppressionNote(primary, meta.linkedDefectNote),
      linkedPrimaryRuleId: primary,
      dedupGroupKey: meta.dedupGroupKey || `linked:${primary}`,
      eventKey: meta.effectiveEventKey,
      dedupEvidenceStatus: 'same_event_verified',
      dedupEvidenceNote: '',
    })
  }

  // 2. 共享 dedup_group_key：仅当双方均具备非空且完全一致的可靠事件标识且属同一实际缺陷时合并
  const byGroupAndEvent = new Map<string, string[]>()
  const byGroupAll = new Map<string, string[]>()
  for (const sk of sortedKeys) {
    if (suppressed.has(sk)) continue
    const meta = slots.get(sk)!
    if (meta.independentDefect || !meta.dedupGroupKey) continue
    const gList = byGroupAll.get(meta.dedupGroupKey) || []
    gList.push(sk)
    byGroupAll.set(meta.dedupGroupKey, gList)
    if (meta.effectiveEventKey) {
      const geKey = `${meta.dedupGroupKey}::${meta.effectiveEventKey}`
      const list = byGroupAndEvent.get(geKey) || []
      list.push(sk)
      byGroupAndEvent.set(geKey, list)
    }
  }

  for (const members of byGroupAndEvent.values()) {
    if (members.length < 2) continue
    const ordered = [...members].sort((a, b) => {
      const ma = slots.get(a)!
      const mb = slots.get(b)!
      const pa = ma.isDeductionCounted === true ? 0 : 1
      const pb = mb.isDeductionCounted === true ? 0 : 1
      if (pa !== pb) return pa - pb
      const ba = BUILTIN_PRIMARY_SET.has(ma.ruleId) ? 0 : 1
      const bb = BUILTIN_PRIMARY_SET.has(mb.ruleId) ? 0 : 1
      if (ba !== bb) return ba - bb
      return ma.ruleId.localeCompare(mb.ruleId)
    })
    const primaryMeta = slots.get(ordered[0])!
    for (const sk of ordered.slice(1)) {
      const meta = slots.get(sk)!
      if (meta.isDeductionCounted === true) continue
      if (!canMergeAsSameDefect(meta, primaryMeta)) continue
      suppressed.set(sk, {
        suppressed: true,
        suppressionNote: defaultSuppressionNote(primaryMeta.ruleId, meta.linkedDefectNote),
        linkedPrimaryRuleId: primaryMeta.ruleId,
        dedupGroupKey: meta.dedupGroupKey,
        eventKey: meta.effectiveEventKey,
        dedupEvidenceStatus: 'same_event_verified',
        dedupEvidenceNote: '',
      })
    }
  }

  for (const [gkey, members] of byGroupAll.entries()) {
    const distinctRules = new Set(members.map((sk) => slots.get(sk)!.ruleId))
    if (distinctRules.size < 2) continue
    const hasMissing = members.some((sk) => !suppressed.has(sk) && !slots.get(sk)!.effectiveEventKey)
    if (!hasMissing) continue
    for (const sk of members) {
      if (suppressed.has(sk)) continue
      const meta = slots.get(sk)!
      const compatibleOthers = members.filter((otherSk) => {
        const om = slots.get(otherSk)!
        return (
          om.ruleId !== meta.ruleId &&
          !suppressed.has(otherSk) &&
          canMergeAsSameDefect(meta, om)
        )
      })
      if (!compatibleOthers.length) continue
      if (
        !meta.effectiveEventKey ||
        compatibleOthers.some((otherSk) => !slots.get(otherSk)!.effectiveEventKey)
      ) {
        const otherRules = Array.from(
          new Set(compatibleOthers.map((otherSk) => slots.get(otherSk)!.ruleId)),
        ).sort()
        recordUnproven(sk, otherRules[0], gkey)
      }
    }
  }

  // 3. 内置规则组：仅当双方具备非空且一致的可靠事件标识且无缺陷冲突（含死亡记录同住院唯一特例）
  for (const sk of sortedKeys) {
    if (suppressed.has(sk)) continue
    const meta = slots.get(sk)!
    if (meta.independentDefect || meta.isDeductionCounted === true) continue
    const builtin = BUILTIN_DEDUP_PRIMARY[meta.ruleId]
    if (!builtin) continue
    const primaryEkeys = confirmedByRule.get(builtin.primary)
    if (!primaryEkeys) continue
    const ekey = meta.effectiveEventKey
    const psk = slotKeyOf(builtin.primary, ekey)
    if (ekey && slots.has(psk) && !suppressed.has(psk)) {
      const pmeta = slots.get(psk)!
      if (meta.dedupGroupKey && pmeta.dedupGroupKey && meta.dedupGroupKey !== pmeta.dedupGroupKey) {
        continue
      }
      if (!canMergeAsSameDefect(meta, pmeta)) continue
      suppressed.set(sk, {
        suppressed: true,
        suppressionNote: defaultSuppressionNote(builtin.primary, meta.linkedDefectNote),
        linkedPrimaryRuleId: builtin.primary,
        dedupGroupKey: meta.dedupGroupKey || pmeta.dedupGroupKey || builtin.groupKey,
        eventKey: ekey,
        dedupEvidenceStatus: 'same_event_verified',
        dedupEvidenceNote: '',
      })
    } else if (!ekey || primaryEkeys.has('')) {
      const anyCompatible = Array.from(primaryEkeys).some((pek) => {
        if (ekey && pek !== '') return false
        const pmeta = slots.get(slotKeyOf(builtin.primary, pek))
        return pmeta ? canMergeAsSameDefect(meta, pmeta) : false
      })
      if (anyCompatible) {
        recordUnproven(sk, builtin.primary, meta.dedupGroupKey || builtin.groupKey)
      }
    }
  }

  return { suppressed, unproven }
}

export function resolveDedupDecision(
  item: SevenStateInput,
  allItems: readonly SevenStateInput[],
  authoritative?: AuthoritativeDedupContext | null,
): DedupDecision {
  const empty: DedupDecision = {
    suppressed: false,
    suppressionNote: '',
    linkedPrimaryRuleId: '',
    dedupGroupKey: '',
    eventKey: '',
    dedupEvidenceStatus: 'none',
    dedupEvidenceNote: '',
  }
  if (!isConfirmedIssueItem(item)) return empty
  const meta = extractLinkageMeta(item)
  if (!meta.ruleId) return empty

  // 优先读取后端权威防重结论（如主责禁用时后端返回 suppressed_deductions=[]，前端绝不本地误标免扣）
  const hasAuthoritativeDedup = Boolean(
    authoritative &&
      (Array.isArray(authoritative.suppressed_deductions) ||
        (authoritative.dedup_links && typeof authoritative.dedup_links === 'object')),
  )
  if (hasAuthoritativeDedup && authoritative) {
    const suppressedList = Array.isArray(authoritative.suppressed_deductions)
      ? authoritative.suppressed_deductions
      : []
    const matchedEntries = meta.effectiveEventKeys.map((ekey) =>
      suppressedList.find((entry) => {
        const rid = norm(entry.rule_id).toUpperCase()
        if (rid !== meta.ruleId) return false
        const entryEvent = norm(entry.event_key)
        return !entryEvent || entryEvent === ekey
      }),
    )
    if (matchedEntries.length > 0 && matchedEntries.every(Boolean)) {
      const firstMatched = matchedEntries[0]!
      const primary = norm(firstMatched.linked_primary_rule_id).toUpperCase()
      return {
        suppressed: true,
        suppressionNote: defaultSuppressionNote(primary, norm(firstMatched.suppression_note)),
        linkedPrimaryRuleId: primary,
        dedupGroupKey: norm(firstMatched.dedup_group_key),
        eventKey: norm(firstMatched.event_key) || meta.effectiveEventKey,
        dedupEvidenceStatus: 'same_event_verified',
        dedupEvidenceNote: '',
      }
    }
    const linkEntry = authoritative.dedup_links?.[meta.ruleId]
    if (linkEntry) {
      const entryEvent = norm(linkEntry.event_key)
      if (
        !entryEvent ||
        (meta.effectiveEventKeys.length === 1 && entryEvent === meta.effectiveEventKey)
      ) {
        const primary = norm(linkEntry.linked_primary_rule_id).toUpperCase()
        return {
          suppressed: true,
          suppressionNote: defaultSuppressionNote(primary, norm(linkEntry.suppression_note)),
          linkedPrimaryRuleId: primary,
          dedupGroupKey: norm(linkEntry.dedup_group_key),
          eventKey: entryEvent || meta.effectiveEventKey,
          dedupEvidenceStatus: 'same_event_verified',
          dedupEvidenceNote: '',
        }
      }
    }
    const evidenceEntry = authoritative.dedup_evidence_notes?.[meta.ruleId]
    if (evidenceEntry) {
      const entryEvent = norm(evidenceEntry.event_key)
      if (!entryEvent || meta.effectiveEventKeys.includes(entryEvent)) {
        return {
          suppressed: false,
          suppressionNote: '',
          linkedPrimaryRuleId: norm(evidenceEntry.candidate_primary_rule_id).toUpperCase(),
          dedupGroupKey: norm(evidenceEntry.dedup_group_key),
          eventKey: meta.effectiveEventKey,
          dedupEvidenceStatus: EVENT_IDENTITY_UNPROVEN_STATUS,
          dedupEvidenceNote: norm(evidenceEntry.dedup_evidence_note) || EVENT_IDENTITY_UNPROVEN_NOTE,
        }
      }
    }
    return { ...empty, eventKey: meta.effectiveEventKey }
  }

  if (item.deduction_suppressed === false) {
    return { ...empty, eventKey: meta.effectiveEventKey }
  }

  const pool = allItems.length ? allItems : [item]
  const { suppressed, unproven } = resolveAllEventDedup(pool)
  const slotKeys = meta.effectiveEventKeys.map((ekey) => slotKeyOf(meta.ruleId, ekey))
  if (slotKeys.length > 0 && slotKeys.every((sk) => suppressed.has(sk))) {
    return suppressed.get(slotKeys[0])!
  }
  for (const sk of slotKeys) {
    if (!suppressed.has(sk) && unproven.has(sk)) {
      return unproven.get(sk)!
    }
  }
  return { ...empty, eventKey: meta.effectiveEventKey }
}

export function resolveDedupSuppressionNote(
  item: SevenStateInput,
  allItems: readonly SevenStateInput[],
  authoritative?: AuthoritativeDedupContext | null,
): string {
  const decision = resolveDedupDecision(item, allItems, authoritative)
  return decision.suppressed ? decision.suppressionNote : ''
}

export interface AuthoritativeCaseCoverage extends AuthoritativeDedupContext {
  score?: number | null
  grade?: string | null
  grade_withheld?: boolean | null
  grade_withheld_reasons?: readonly string[] | null
  grade_display?: string | null
  score_display?: string | null
  evaluable_coverage?: number | null
  evaluable_coverage_pct?: number | null
  evaluable_numerator?: number | null
  evaluable_denominator?: number | null
  coverage_summary?: string | null
  seven_state_counts?: Partial<Record<SevenStateCode, number>> | null
  critical_rule_config_status?: string | null
  critical_rule_config_gap?: string | null
  unevaluated_critical_rule_ids?: readonly string[] | null
  critical_rule_ids?: readonly string[] | null
  included_rule_ids?: readonly string[] | null
  expected_rule_ids?: readonly string[] | null
  expected_rule_count?: number | null
  missing_rule_ids?: readonly string[] | null
  failed_rule_ids?: readonly string[] | null
  formal_included_count?: number | null
  missing_result_count?: number | null
  missing_result_rule_ids?: readonly string[] | null
  evaluation_scope_status?: string | null
}

export interface CaseCoverageSummary {
  sevenStateCounts: Record<SevenStateCode, number>
  evaluableNumerator: number
  evaluableDenominator: number
  evaluableCoverage: number
  evaluableCoveragePct: number
  formalIncludedCount: number
  missingResultCount: number
  missingResultRuleIds: string[]
  evaluationScopeStatus: 'explicit_included' | 'standard_configured' | 'unknown'
  gradeWithheld: boolean
  gradeWithheldReasons: string[]
  gradeDisplay: string
  scoreDisplay: string
  coverageSummary: string
  criticalRuleConfigStatus: string | null
  criticalRuleConfigGap: string | null
  unevaluatedCriticalRuleIds: string[]
  source: 'backend' | 'local'
}

export function evaluateCaseCoverageSummary(
  items: readonly SevenStateInput[],
  options?: AuthoritativeCaseCoverage | null,
): CaseCoverageSummary {
  const counts: Record<SevenStateCode, number> = {
    S01: 0,
    S02: 0,
    S03: 0,
    S04: 0,
    S05: 0,
    S06: 0,
    S07: 0,
  }
  // 与后端 scoring_service 保持一致：同一 rule_id 出现多条冲突状态时按保守优先级聚合（顺序无关）
  const byRule = new Map<string, SevenStateProjection>()
  const allCodesByRule = new Map<string, Set<SevenStateCode | null>>()
  const allPausedPlaceholdersByRule = new Map<string, boolean>()
  const anonymousProjections: SevenStateProjection[] = []

  const isFrozenPausedPlaceholder = (item: SevenStateInput, rid: string): boolean => {
    const rawStatus = (strictString(item.status) || strictString(item.result_status)).toLowerCase()
    const rc = strictString(item.reason_code).toLowerCase()
    if (rawStatus !== 'not_executed' || rc !== 'policy_definition_pending') return false
    const execSource =
      item.metadata && typeof item.metadata === 'object'
        ? strictString(item.metadata.execution_source).toLowerCase()
        : ''
    return PAUSED_PHASE_RULE_IDS.has(rid) || execSource === 'lx0609_phase_gate'
  }

  for (const item of items) {
    const proj = projectSevenState(item)
    const rid = norm(item.rule_id || item.rule_code).toUpperCase()
    if (!rid) {
      anonymousProjections.push(proj)
      continue
    }
    const isPlaceholder = isFrozenPausedPlaceholder(item, rid)
    if (!allPausedPlaceholdersByRule.has(rid)) {
      allPausedPlaceholdersByRule.set(rid, isPlaceholder)
    } else {
      allPausedPlaceholdersByRule.set(rid, Boolean(allPausedPlaceholdersByRule.get(rid)) && isPlaceholder)
    }
    if (!allCodesByRule.has(rid)) allCodesByRule.set(rid, new Set())
    allCodesByRule.get(rid)!.add(proj.code)
    const existing = byRule.get(rid)
    const curPrio = proj.code ? STATE_PRIORITY[proj.code] : NOT_EXECUTED_PRIORITY
    const prevPrio = existing
      ? existing.code
        ? STATE_PRIORITY[existing.code]
        : NOT_EXECUTED_PRIORITY
      : -1
    if (!existing || curPrio > prevPrio) {
      byRule.set(rid, proj)
    }
  }

  const pausedPlaceholderRules = new Set<string>()
  for (const [rid, allPlaceholder] of allPausedPlaceholdersByRule.entries()) {
    if (allPlaceholder) pausedPlaceholderRules.add(rid)
  }

  const explicitIncludedIds = Array.from(
    new Set(
      [
        ...(options?.included_rule_ids || []),
        ...(options?.expected_rule_ids || []),
      ]
        .map((id) => norm(id).toUpperCase())
        .filter(Boolean),
    ),
  ).sort()
  const extraMissingIds = Array.from(
    new Set(
      [
        ...(options?.missing_result_rule_ids || []),
        ...(options?.missing_rule_ids || []),
        ...(options?.failed_rule_ids || []),
      ]
        .map((id) => norm(id).toUpperCase())
        .filter(Boolean),
    ),
  ).sort()

  const expectedRuleCount =
    typeof options?.expected_rule_count === 'number' &&
    Number.isInteger(options.expected_rule_count) &&
    options.expected_rule_count > 0
      ? options.expected_rule_count
      : null

  let localScopeStatus: 'explicit_included' | 'standard_configured' | 'unknown' = 'unknown'
  const localMissingRuleIds: string[] = []
  let localNotExecutedCount = 0
  let localFormalIncludedCount = 0

  if (explicitIncludedIds.length > 0) {
    localScopeStatus = 'explicit_included'
    const formalSet = new Set<string>(
      [...explicitIncludedIds, ...extraMissingIds].filter(
        (rid) => !pausedPlaceholderRules.has(rid) && !ACCEPTANCE_ONLY_RULE_IDS.has(rid),
      ),
    )
    localFormalIncludedCount = formalSet.size
    for (const rid of Array.from(formalSet).sort()) {
      const proj = byRule.get(rid)
      if (!proj) {
        localMissingRuleIds.push(rid)
      } else if (proj.code) {
        counts[proj.code] += 1
      } else {
        localNotExecutedCount += 1
      }
    }
  } else {
    let returnedFormalRuleCount = 0
    for (const [rid, proj] of byRule.entries()) {
      if (pausedPlaceholderRules.has(rid) || ACCEPTANCE_ONLY_RULE_IDS.has(rid)) continue
      returnedFormalRuleCount += 1
      if (proj.code) counts[proj.code] += 1
      else localNotExecutedCount += 1
    }
    for (const proj of anonymousProjections) {
      returnedFormalRuleCount += 1
      if (proj.code) counts[proj.code] += 1
      else localNotExecutedCount += 1
    }
    const returnedRuleCount = returnedFormalRuleCount
    for (const rid of extraMissingIds) {
      if (
        !byRule.has(rid) &&
        !pausedPlaceholderRules.has(rid) &&
        !ACCEPTANCE_ONLY_RULE_IDS.has(rid)
      ) {
        localMissingRuleIds.push(rid)
      }
    }
    if (expectedRuleCount !== null) {
      localScopeStatus = 'explicit_included'
      const inferredMissing = Math.max(localMissingRuleIds.length, expectedRuleCount - returnedRuleCount)
      localFormalIncludedCount = returnedRuleCount + inferredMissing
    } else if (localMissingRuleIds.length > 0) {
      localScopeStatus = 'explicit_included'
      localFormalIncludedCount = returnedRuleCount + localMissingRuleIds.length
    } else {
      localScopeStatus = 'unknown'
      localFormalIncludedCount = returnedRuleCount
    }
  }

  const localMissingCount = Math.max(
    localMissingRuleIds.length,
    localFormalIncludedCount -
      (counts.S01 +
        counts.S02 +
        counts.S03 +
        counts.S04 +
        counts.S05 +
        counts.S06 +
        counts.S07 +
        localNotExecutedCount),
  )

  const localNumerator = counts.S01 + counts.S02
  // 只有 S03（已确认不适用）从分母扣除；S04/S05/S06/S07/未返回结果/not_executed 全部留在分母
  const localDenominator = localFormalIncludedCount - counts.S03
  const localReasons: string[] = []
  let localCoverage = 0
  let localCoveragePct = 0
  let localCoveragePctText = '0.0%'
  if (localDenominator <= 0) {
    localReasons.push('coverage_denominator_zero')
  } else {
    localCoverage = Math.round((localNumerator / localDenominator) * 10000) / 10000
    const rawPct1 = Math.round((localNumerator / localDenominator) * 1000) / 10
    if (localNumerator * 100 < localDenominator * 80) {
      localReasons.push('low_evaluable_coverage')
      if (rawPct1 >= 80) {
        const rawPct2 = Math.min(79.99, Math.round((localNumerator / localDenominator) * 10000) / 100)
        localCoveragePct = rawPct2
        localCoveragePctText = `${rawPct2.toFixed(2)}%`
      } else {
        localCoveragePct = rawPct1
        localCoveragePctText = `${rawPct1.toFixed(1)}%`
      }
    } else {
      localCoveragePct = rawPct1
      localCoveragePctText = `${rawPct1.toFixed(1)}%`
    }
  }
  if (localMissingCount > 0) {
    localReasons.push('missing_included_results')
  }
  if (localScopeStatus === 'unknown') {
    localReasons.push('evaluation_scope_unknown')
  }

  const localUnevaluatedCritical: string[] = []
  const configuredCriticalIds = Array.from(
    new Set(
      (options?.critical_rule_ids || [])
        .map((id) => norm(id).toUpperCase())
        .filter(Boolean),
    ),
  ).sort()
  if (configuredCriticalIds.length > 0) {
    for (const rid of configuredCriticalIds) {
      const proj = byRule.get(rid)
      const allCodes = allCodesByRule.get(rid)
      const hasUnevaluatedCode =
        !allCodes ||
        Array.from(allCodes).some((code) => !code || !['S01', 'S02', 'S03'].includes(code))
      if (!proj || !proj.code || !['S01', 'S02', 'S03'].includes(proj.code) || hasUnevaluatedCode) {
        localUnevaluatedCritical.push(rid)
      }
    }
    if (localUnevaluatedCritical.length > 0) {
      localReasons.push('critical_rule_not_evaluated')
    }
  }
  if (counts.S07 > 0) {
    localReasons.push('technical_failure_present')
  }

  const hasBackendWithheld = typeof options?.grade_withheld === 'boolean'
  const hasBackendReasons = Array.isArray(options?.grade_withheld_reasons)
  const hasBackendUnevalCritical = Array.isArray(options?.unevaluated_critical_rule_ids)
  const hasBackendScoreDisplay = Boolean(norm(options?.score_display))
  const hasBackendCoverageSummary = Boolean(norm(options?.coverage_summary))
  const hasBackendCoverageNumber =
    typeof options?.evaluable_coverage === 'number' && Number.isFinite(options.evaluable_coverage)
  const hasBackendDenominator =
    typeof options?.evaluable_denominator === 'number' &&
    Number.isFinite(options.evaluable_denominator)
  const hasAuthoritativeBackend =
    hasBackendWithheld ||
    hasBackendReasons ||
    hasBackendUnevalCritical ||
    hasBackendScoreDisplay ||
    hasBackendCoverageSummary ||
    hasBackendCoverageNumber ||
    hasBackendDenominator

  const finalCounts: Record<SevenStateCode, number> = options?.seven_state_counts
    ? {
        S01: options.seven_state_counts.S01 ?? counts.S01,
        S02: options.seven_state_counts.S02 ?? counts.S02,
        S03: options.seven_state_counts.S03 ?? counts.S03,
        S04: options.seven_state_counts.S04 ?? counts.S04,
        S05: options.seven_state_counts.S05 ?? counts.S05,
        S06: options.seven_state_counts.S06 ?? counts.S06,
        S07: options.seven_state_counts.S07 ?? counts.S07,
      }
    : counts

  const evaluableNumerator =
    typeof options?.evaluable_numerator === 'number' && Number.isFinite(options.evaluable_numerator)
      ? options.evaluable_numerator
      : localNumerator
  const evaluableDenominator =
    hasBackendDenominator ? options!.evaluable_denominator! : localDenominator
  const evaluableCoverage =
    hasBackendCoverageNumber ? options!.evaluable_coverage! : localCoverage
  const evaluableCoveragePct =
    typeof options?.evaluable_coverage_pct === 'number' &&
    Number.isFinite(options.evaluable_coverage_pct)
      ? options.evaluable_coverage_pct
      : hasBackendCoverageNumber
        ? Math.round(evaluableCoverage * 1000) / 10
        : localCoveragePct

  const formalIncludedCount =
    typeof options?.formal_included_count === 'number' &&
    Number.isFinite(options.formal_included_count)
      ? options.formal_included_count
      : localFormalIncludedCount
  const missingResultRuleIds = Array.isArray(options?.missing_result_rule_ids)
    ? Array.from(
        new Set(
          options!.missing_result_rule_ids
            .map((id) => norm(id).toUpperCase())
            .filter(Boolean),
        ),
      ).sort()
    : localMissingRuleIds
  const missingResultCount =
    typeof options?.missing_result_count === 'number' &&
    Number.isFinite(options.missing_result_count)
      ? options.missing_result_count
      : localMissingCount
  const rawScopeStatus = norm(options?.evaluation_scope_status)
  const evaluationScopeStatus: 'explicit_included' | 'standard_configured' | 'unknown' =
    rawScopeStatus === 'explicit_included' ||
    rawScopeStatus === 'standard_configured' ||
    rawScopeStatus === 'unknown'
      ? rawScopeStatus
      : hasAuthoritativeBackend
        ? 'standard_configured'
        : localScopeStatus

  const unevaluatedCriticalRuleIds = hasBackendUnevalCritical
    ? Array.from(
        new Set(
          (options!.unevaluated_critical_rule_ids || [])
            .map((id) => norm(id).toUpperCase())
            .filter(Boolean),
        ),
      ).sort()
    : localUnevaluatedCritical

  const gradeWithheldReasons = hasBackendReasons
    ? Array.from(
        new Set([
          ...(options!.grade_withheld_reasons || []).map((r) => norm(r)).filter(Boolean),
          ...(unevaluatedCriticalRuleIds.length > 0 ? ['critical_rule_not_evaluated'] : []),
        ]),
      )
    : Array.from(
        new Set([
          ...localReasons,
          ...(unevaluatedCriticalRuleIds.length > 0 ? ['critical_rule_not_evaluated'] : []),
        ]),
      )

  // 当后端返回权威 grade_withheld / unevaluated_critical_rule_ids 时，前端绝不用本地重算覆盖“暂未评级”
  const gradeWithheld = hasBackendWithheld
    ? Boolean(
        options!.grade_withheld ||
          unevaluatedCriticalRuleIds.length > 0 ||
          (hasBackendReasons && gradeWithheldReasons.length > 0),
      )
    : gradeWithheldReasons.length > 0 || unevaluatedCriticalRuleIds.length > 0

  const scoreNum =
    typeof options?.score === 'number' && Number.isFinite(options.score) ? options.score : null
  const scoreStr =
    scoreNum === null
      ? ''
      : Number.isInteger(scoreNum)
        ? String(scoreNum)
        : String(Number(scoreNum.toFixed(2)))
  const gradeDisplay =
    norm(options?.grade_display) ||
    (gradeWithheld ? '暂未评级' : norm(options?.grade) || '具备评级条件')

  const scoreDisplay =
    norm(options?.score_display) ||
    (gradeWithheld
      ? scoreStr
        ? `暂计${scoreStr}分｜暂未评级`
        : '暂未评级'
      : scoreStr
        ? `${scoreStr}分｜${gradeDisplay}`
        : gradeDisplay)

  let coverageSummary = norm(options?.coverage_summary)
  if (!coverageSummary) {
    const pctText =
      typeof options?.evaluable_coverage_pct === 'number' &&
      Number.isFinite(options.evaluable_coverage_pct)
        ? gradeWithheld &&
          gradeWithheldReasons.includes('low_evaluable_coverage') &&
          options.evaluable_coverage_pct > 79.9 &&
          options.evaluable_coverage_pct < 80
          ? `${options.evaluable_coverage_pct.toFixed(2)}%`
          : `${options.evaluable_coverage_pct.toFixed(1)}%`
        : hasBackendCoverageNumber
          ? `${evaluableCoveragePct.toFixed(1)}%`
          : localCoveragePctText
    const parts = [
      evaluableDenominator <= 0
        ? '可评价覆盖率0.0%（无可评价规则）'
        : `可评价覆盖率${pctText}`,
    ]
    if (missingResultCount > 0) parts.push(`${missingResultCount}项规则结果缺失`)
    if (localNotExecutedCount > 0) parts.push(`${localNotExecutedCount}项未执行`)
    if (finalCounts.S04 > 0) parts.push(`${finalCounts.S04}项数据不足`)
    if (finalCounts.S05 > 0) parts.push(`${finalCounts.S05}项需人工复核`)
    if (finalCounts.S06 > 0) parts.push(`${finalCounts.S06}项暂未到评价时点`)
    if (finalCounts.S07 > 0) parts.push(`${finalCounts.S07}项技术异常`)
    if (unevaluatedCriticalRuleIds.length > 0) {
      parts.push(`${unevaluatedCriticalRuleIds.length}项关键/否决规则未完成评价`)
    }
    if (evaluationScopeStatus === 'unknown') {
      parts.push('正式纳入评价范围未知')
    }
    coverageSummary = parts.join('，')
  } else if (
    unevaluatedCriticalRuleIds.length > 0 &&
    !coverageSummary.includes('关键/否决规则未完成评价')
  ) {
    coverageSummary = `${coverageSummary}，${unevaluatedCriticalRuleIds.length}项关键/否决规则未完成评价`
  }

  return {
    sevenStateCounts: finalCounts,
    evaluableNumerator,
    evaluableDenominator,
    evaluableCoverage,
    evaluableCoveragePct,
    formalIncludedCount,
    missingResultCount,
    missingResultRuleIds,
    evaluationScopeStatus,
    gradeWithheld,
    gradeWithheldReasons,
    gradeDisplay,
    scoreDisplay,
    coverageSummary,
    criticalRuleConfigStatus:
      norm(options?.critical_rule_config_status) ||
      (configuredCriticalIds.length > 0 ? 'configured' : null),
    criticalRuleConfigGap: norm(options?.critical_rule_config_gap) || null,
    unevaluatedCriticalRuleIds,
    source: hasAuthoritativeBackend ? 'backend' : 'local',
  }
}
