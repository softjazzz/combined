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

const SPECIFIC_S04_BY_RULE: Record<string, string> = {
  'LX0609-10-01-01': '无法确认经治医师变更',
  'LX0609-02-01-02': '缺少查房医师职称依据',
  'LX0609-03-01-01': '未取得有效会诊意见',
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
  'LX0609-06-04-01': '缺少危急值报告时间或处置来源证明',
  'LX0609-06-04-02': '缺少危急值处置来源覆盖证明',
  'LX0609-05-02-01': '缺少院方正式化疗药品目录或医嘱依据',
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
  'LX0609-06-01-01': { groupKey: 'ct_mri_result_recording', primary: 'LX0609-06-01-04' },
  'LX0609-06-01-05': { groupKey: 'ct_mri_result_recording', primary: 'LX0609-06-01-04' },
  'LX0609-06-03-04': { groupKey: 'culture_result_recording', primary: 'LX0609-06-03-03' },
  'LX0609-06-04-01': { groupKey: 'critical_value_disposition', primary: 'LX0609-06-04-02' },
  'LX0609-04-02-08': { groupKey: 'death_record_missing', primary: 'LX0609-04-02-06' },
  'LX0609-04-02-09': { groupKey: 'death_record_missing', primary: 'LX0609-04-02-06' },
}

const BUILTIN_PRIMARY_SET = new Set([
  'LX0609-06-01-04',
  'LX0609-06-03-03',
  'LX0609-06-04-02',
  'LX0609-04-02-06',
])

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

function isForbiddenMergePair(ruleA: string, ruleB: string): boolean {
  return (
    (ruleA === 'LX0609-04-02-06' && ruleB === 'LX0609-09-02-01') ||
    (ruleA === 'LX0609-09-02-01' && ruleB === 'LX0609-04-02-06')
  )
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
  dedupGroupKey: string
  linkedPrimaryRuleId: string
  isDeductionCounted: boolean | undefined
  linkedDefectNote: string
  eventKey: string
  effectiveEventKey: string
  independentDefect: boolean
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
  let eventKey = ''
  for (const key of [
    'dedup_event_key',
    'event_key',
    'event_ref',
    'medical_event_key',
    'medical_event_id',
    'event_id',
  ]) {
    for (const src of sources) {
      const val = normEventToken(src[key])
      if (val) {
        eventKey = val
        break
      }
    }
    if (eventKey) break
  }
  if (!eventKey) {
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
          if (val) {
            eventKey = `${prefix}:${val}`
            break
          }
        }
        if (eventKey) break
      }
      if (eventKey) break
    }
  }
  const ruleId = norm(item.rule_id || item.rule_code).toUpperCase()
  const independentDefect = firstBool('independent_defect') === true
  const effectiveEventKey =
    eventKey ||
    (!independentDefect && DEATH_RECORD_SINGLETON_RULES.has(ruleId)
      ? DEATH_RECORD_SINGLETON_EVENT_KEY
      : '')
  return {
    ruleId,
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
    independentDefect,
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

export function projectSevenState(item: SevenStateInput): SevenStateProjection {
  const backendCode = norm(item.business_status_code).toUpperCase()
  const backendLabel = norm(item.business_status_label)
  const backendSummary = norm(item.business_reason_summary)
  const backendKey = norm(item.business_status) as SevenStateKey
  if (
    ['S01', 'S02', 'S03', 'S04', 'S05', 'S06', 'S07'].includes(backendCode) &&
    backendLabel
  ) {
    const code = backendCode as SevenStateCode
    return {
      code,
      key: backendKey || 'insufficient_data',
      label: backendLabel,
      reasonSummary: backendSummary || backendLabel,
      dimension:
        item.business_dimension === 'clinical' || ['S01', 'S02', 'S03', 'S05'].includes(code)
          ? 'clinical'
          : 'system_material',
      tone: toneForCode(code),
      dataGapSubcode: norm(item.data_gap_subcode) || null,
    }
  }

  const ruleId = norm(item.rule_id || item.rule_code).toUpperCase()
  const status = norm(item.status || item.result_status).toLowerCase()
  const reasonCode = norm(item.reason_code).toLowerCase()
  const failureKind = norm(item.customer_display_facts?.failure_kind).toLowerCase()
  const verificationKind = norm(item.customer_display_facts?.verification_kind).toLowerCase()

  if (
    ['technical_error', 'failed', 'error', 'technical_error_internal', 'rejected_by_system'].includes(
      status,
    ) ||
    TECHNICAL_REASON_CODES.has(reasonCode)
  ) {
    let detail = '模型或系统执行异常'
    if (reasonCode.includes('grounding')) detail = '模型引用证据校验失败'
    else if (['schema_mismatch', 'model_invalid_output', 'json_parse_error'].includes(reasonCode)) {
      detail = '模型输出格式校验失败'
    } else if (reasonCode.includes('timeout')) detail = '模型调用超时'
    else if (reasonCode.includes('rate_limit')) detail = '模型服务限流'
    else if (reasonCode.includes('contract')) detail = '结果交付合同校验失败'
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
  if (status === 'not_executed' && reasonCode === 'policy_definition_pending') {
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

  const missingSources = item.missing_sources || item.data_gap_details?.missing_sources || []
  const missingFields = item.missing_fields || item.data_gap_details?.missing_fields || []
  const detail =
    SPECIFIC_S04_BY_RULE[ruleId] ||
    (missingSources.length ? `缺少${missingSources.slice(0, 2).join('、')}` : '') ||
    (missingFields.length ? `缺少${missingFields.slice(0, 2).join('、')}` : '') ||
    (norm(item.data_gap_details?.reason_label) &&
    !['待核实', '资料待核实'].includes(norm(item.data_gap_details?.reason_label))
      ? norm(item.data_gap_details?.reason_label)
      : '材料覆盖范围未证明')
  return {
    code: 'S04',
    key: 'insufficient_data',
    label: '数据不足',
    reasonSummary: `数据不足·${detail}`,
    dimension: 'system_material',
    tone: 'warning',
    dataGapSubcode: 'D08',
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
    | 'explicit_primary_link_verified'
    | 'event_identity_unproven'
    | 'none'
  dedupEvidenceNote: string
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
    const sk = slotKeyOf(meta.ruleId, meta.effectiveEventKey)
    const existing = slots.get(sk)
    if (!existing) {
      slots.set(sk, { ...meta })
    } else {
      for (const k of ['dedupGroupKey', 'linkedPrimaryRuleId', 'linkedDefectNote', 'eventKey'] as const) {
        const a = existing[k]
        const b = meta[k]
        if (b && (!a || b < a)) existing[k] = b
      }
      if (existing.isDeductionCounted === true || meta.isDeductionCounted === true) {
        existing.isDeductionCounted = true
      } else if (existing.isDeductionCounted === false || meta.isDeductionCounted === false) {
        existing.isDeductionCounted = false
      }
      existing.independentDefect = existing.independentDefect || meta.independentDefect
    }
    if (!confirmedByRule.has(meta.ruleId)) confirmedByRule.set(meta.ruleId, new Set())
    confirmedByRule.get(meta.ruleId)!.add(meta.effectiveEventKey)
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

  // 1. 显式 linked_primary_rule_id：主责必须确诊且无冲突/单侧事件键缺失
  for (const sk of sortedKeys) {
    const meta = slots.get(sk)!
    if (meta.independentDefect || meta.isDeductionCounted === true) continue
    const primary = meta.linkedPrimaryRuleId
    if (!primary || primary === meta.ruleId || isForbiddenMergePair(meta.ruleId, primary)) continue
    const primaryEkeys = confirmedByRule.get(primary)
    if (!primaryEkeys) continue
    const ekey = meta.effectiveEventKey
    if (ekey) {
      const psk = slotKeyOf(primary, ekey)
      if (slots.has(psk) && !suppressed.has(psk)) {
        suppressed.set(sk, {
          suppressed: true,
          suppressionNote: defaultSuppressionNote(primary, meta.linkedDefectNote),
          linkedPrimaryRuleId: primary,
          dedupGroupKey: meta.dedupGroupKey || `linked:${primary}`,
          eventKey: ekey,
          dedupEvidenceStatus: 'same_event_verified',
          dedupEvidenceNote: '',
        })
      } else if (primaryEkeys.has('')) {
        recordUnproven(sk, primary, meta.dedupGroupKey || `linked:${primary}`)
      }
    } else {
      const psk = slotKeyOf(primary, '')
      if (meta.isDeductionCounted === false && slots.has(psk) && !suppressed.has(psk)) {
        suppressed.set(sk, {
          suppressed: true,
          suppressionNote: defaultSuppressionNote(primary, meta.linkedDefectNote),
          linkedPrimaryRuleId: primary,
          dedupGroupKey: meta.dedupGroupKey || `linked:${primary}`,
          eventKey: '',
          dedupEvidenceStatus: 'explicit_primary_link_verified',
          dedupEvidenceNote: '',
        })
      } else {
        recordUnproven(sk, primary, meta.dedupGroupKey || `linked:${primary}`)
      }
    }
  }

  // 2. 共享 dedup_group_key：仅当双方均具备非空且完全一致的可靠事件标识时合并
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
      if (isForbiddenMergePair(meta.ruleId, primaryMeta.ruleId)) continue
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
      const otherRules = Array.from(distinctRules)
        .filter((r) => r !== meta.ruleId && !isForbiddenMergePair(meta.ruleId, r))
        .sort()
      if (!otherRules.length) continue
      if (
        !meta.effectiveEventKey ||
        members.some((otherSk) => {
          const om = slots.get(otherSk)!
          return (
            om.ruleId !== meta.ruleId &&
            !om.effectiveEventKey &&
            !suppressed.has(otherSk) &&
            !isForbiddenMergePair(meta.ruleId, om.ruleId)
          )
        })
      ) {
        recordUnproven(sk, otherRules[0], gkey)
      }
    }
  }

  // 3. 内置规则组：仅当双方具备非空且一致的可靠事件标识（含死亡记录同住院唯一特例）
  for (const sk of sortedKeys) {
    if (suppressed.has(sk)) continue
    const meta = slots.get(sk)!
    if (meta.independentDefect || meta.isDeductionCounted === true) continue
    const builtin = BUILTIN_DEDUP_PRIMARY[meta.ruleId]
    if (!builtin || isForbiddenMergePair(meta.ruleId, builtin.primary)) continue
    const primaryEkeys = confirmedByRule.get(builtin.primary)
    if (!primaryEkeys) continue
    const ekey = meta.effectiveEventKey
    const psk = slotKeyOf(builtin.primary, ekey)
    if (ekey && slots.has(psk) && !suppressed.has(psk)) {
      const pmeta = slots.get(psk)!
      if (meta.dedupGroupKey && pmeta.dedupGroupKey && meta.dedupGroupKey !== pmeta.dedupGroupKey) {
        continue
      }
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
      recordUnproven(sk, builtin.primary, meta.dedupGroupKey || builtin.groupKey)
    }
  }

  return { suppressed, unproven }
}

export function resolveDedupDecision(
  item: SevenStateInput,
  allItems: readonly SevenStateInput[],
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
  const pool = allItems.length ? allItems : [item]
  const { suppressed, unproven } = resolveAllEventDedup(pool)
  const sk = slotKeyOf(meta.ruleId, meta.effectiveEventKey)
  return suppressed.get(sk) || unproven.get(sk) || { ...empty, eventKey: meta.effectiveEventKey }
}

export function resolveDedupSuppressionNote(
  item: SevenStateInput,
  allItems: readonly SevenStateInput[],
): string {
  const decision = resolveDedupDecision(item, allItems)
  return decision.suppressed ? decision.suppressionNote : ''
}

export interface AuthoritativeCaseCoverage {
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
}

export interface CaseCoverageSummary {
  sevenStateCounts: Record<SevenStateCode, number>
  evaluableNumerator: number
  evaluableDenominator: number
  evaluableCoverage: number
  evaluableCoveragePct: number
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
  const anonymousProjections: SevenStateProjection[] = []

  for (const item of items) {
    const proj = projectSevenState(item)
    const rid = norm(item.rule_id || item.rule_code).toUpperCase()
    if (!rid) {
      anonymousProjections.push(proj)
      continue
    }
    if (!allCodesByRule.has(rid)) allCodesByRule.set(rid, new Set())
    allCodesByRule.get(rid)!.add(proj.code)
    const existing = byRule.get(rid)
    const curPrio = proj.code ? STATE_PRIORITY[proj.code] : 0
    const prevPrio = existing?.code ? STATE_PRIORITY[existing.code] : 0
    if (!existing || curPrio > prevPrio) {
      byRule.set(rid, proj)
    }
  }

  for (const proj of [...byRule.values(), ...anonymousProjections]) {
    if (proj.code) counts[proj.code] += 1
  }

  const totalIncluded =
    counts.S01 + counts.S02 + counts.S03 + counts.S04 + counts.S05 + counts.S06 + counts.S07
  const localNumerator = counts.S01 + counts.S02
  const localDenominator = totalIncluded - counts.S03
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
  const hasAuthoritativeBackend =
    hasBackendWithheld ||
    hasBackendReasons ||
    hasBackendUnevalCritical ||
    hasBackendScoreDisplay ||
    hasBackendCoverageSummary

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
    typeof options?.evaluable_denominator === 'number' &&
    Number.isFinite(options.evaluable_denominator)
      ? options.evaluable_denominator
      : localDenominator
  const evaluableCoverage =
    typeof options?.evaluable_coverage === 'number' && Number.isFinite(options.evaluable_coverage)
      ? options.evaluable_coverage
      : localCoverage
  const evaluableCoveragePct =
    typeof options?.evaluable_coverage_pct === 'number' &&
    Number.isFinite(options.evaluable_coverage_pct)
      ? options.evaluable_coverage_pct
      : localCoveragePct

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
    scoreNum === null ? '' : Number.isInteger(scoreNum) ? String(scoreNum) : String(Number(scoreNum.toFixed(2)))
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
        : localCoveragePctText
    const parts = [
      evaluableDenominator <= 0
        ? '可评价覆盖率0.0%（无可评价规则）'
        : `可评价覆盖率${pctText}`,
    ]
    if (finalCounts.S04 > 0) parts.push(`${finalCounts.S04}项数据不足`)
    if (finalCounts.S05 > 0) parts.push(`${finalCounts.S05}项需人工复核`)
    if (finalCounts.S06 > 0) parts.push(`${finalCounts.S06}项暂未到评价时点`)
    if (finalCounts.S07 > 0) parts.push(`${finalCounts.S07}项技术异常`)
    if (unevaluatedCriticalRuleIds.length > 0) {
      parts.push(`${unevaluatedCriticalRuleIds.length}项关键/否决规则未完成评价`)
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
