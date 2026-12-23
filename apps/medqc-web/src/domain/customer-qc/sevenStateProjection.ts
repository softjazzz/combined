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
  metadata?: Record<string, unknown>
  dedup_group_key?: string
  linked_primary_rule_id?: string
  is_deduction_counted?: boolean
  linked_defect_note?: string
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

const BUILTIN_DEDUP_PRIMARY: Record<string, string> = {
  'LX0609-06-01-01': 'LX0609-06-01-04',
  'LX0609-06-01-05': 'LX0609-06-01-04',
  'LX0609-06-03-04': 'LX0609-06-03-03',
  'LX0609-06-04-01': 'LX0609-06-04-02',
  'LX0609-04-02-08': 'LX0609-04-02-06',
  'LX0609-04-02-09': 'LX0609-04-02-06',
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

export function resolveDedupSuppressionNote(
  item: SevenStateInput,
  allItems: readonly SevenStateInput[],
): string {
  const facts = item.customer_display_facts || {}
  const explicitNote = norm(item.linked_defect_note || facts.linked_defect_note)
  const explicitPrimary = norm(
    item.linked_primary_rule_id || facts.linked_primary_rule_id,
  ).toUpperCase()
  const counted =
    typeof item.is_deduction_counted === 'boolean'
      ? item.is_deduction_counted
      : typeof facts.is_deduction_counted === 'boolean'
        ? facts.is_deduction_counted
        : undefined
  if (counted === false) {
    if (explicitNote) return explicitNote
    if (explicitPrimary) return `已由主责规则 ${explicitPrimary} 扣分，不重复扣分`
    return '已由主责规则扣分，不重复扣分'
  }
  const ruleId = norm(item.rule_id || item.rule_code).toUpperCase()
  const isConfirmed =
    item.is_confirmed_issue === true || norm(item.status || item.result_status) === 'non_compliant'
  if (!isConfirmed || !ruleId) return ''
  const confirmedIds = new Set(
    allItems
      .filter(
        (entry) =>
          entry.is_confirmed_issue === true ||
          norm(entry.status || entry.result_status) === 'non_compliant',
      )
      .map((entry) => norm(entry.rule_id || entry.rule_code).toUpperCase())
      .filter(Boolean),
  )
  if (explicitPrimary && explicitPrimary !== ruleId && confirmedIds.has(explicitPrimary)) {
    return explicitNote || `已由主责规则 ${explicitPrimary} 扣分，不重复扣分`
  }
  const builtinPrimary = BUILTIN_DEDUP_PRIMARY[ruleId]
  if (builtinPrimary && confirmedIds.has(builtinPrimary)) {
    return `已由主责规则 ${builtinPrimary} 扣分，不重复扣分`
  }
  return ''
}

export interface CaseCoverageSummary {
  sevenStateCounts: Record<SevenStateCode, number>
  evaluableNumerator: number
  evaluableDenominator: number
  evaluableCoverage: number
  evaluableCoveragePct: number
  gradeWithheld: boolean
  gradeWithheldReasons: string[]
  scoreDisplay: string
  coverageSummary: string
}

export function evaluateCaseCoverageSummary(
  items: readonly SevenStateInput[],
  options?: { score?: number | null; grade?: string | null },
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
  const seen = new Set<string>()
  for (const item of items) {
    const rid = norm(item.rule_id || item.rule_code).toUpperCase()
    if (rid) {
      if (seen.has(rid)) continue
      seen.add(rid)
    }
    const proj = projectSevenState(item)
    if (proj.code) counts[proj.code] += 1
  }
  const totalIncluded =
    counts.S01 + counts.S02 + counts.S03 + counts.S04 + counts.S05 + counts.S06 + counts.S07
  const evaluableNumerator = counts.S01 + counts.S02
  const evaluableDenominator = totalIncluded - counts.S03
  const reasons: string[] = []
  let evaluableCoverage = 0
  let evaluableCoveragePct = 0
  if (evaluableDenominator <= 0) {
    reasons.push('coverage_denominator_zero')
  } else {
    evaluableCoverage = evaluableNumerator / evaluableDenominator
    evaluableCoveragePct = Math.round(evaluableCoverage * 1000) / 10
    if (evaluableNumerator * 100 < evaluableDenominator * 80) {
      reasons.push('low_evaluable_coverage')
    }
  }
  if (counts.S07 > 0) {
    reasons.push('technical_failure_present')
  }
  const gradeWithheld = reasons.length > 0
  const scoreNum = typeof options?.score === 'number' && Number.isFinite(options.score) ? options.score : null
  const scoreStr = scoreNum === null ? '' : Number.isInteger(scoreNum) ? String(scoreNum) : scoreNum.toFixed(1)
  const scoreDisplay = gradeWithheld
    ? scoreStr
      ? `暂计${scoreStr}分｜暂未评级`
      : '暂未评级'
    : scoreStr
      ? `${scoreStr}分｜${options?.grade || '具备评级条件'}`
      : options?.grade || '具备评级条件'

  const parts = [
    evaluableDenominator <= 0
      ? '可评价覆盖率0.0%（无可评价规则）'
      : `可评价覆盖率${evaluableCoveragePct.toFixed(1)}%`,
  ]
  if (counts.S04 > 0) parts.push(`${counts.S04}项数据不足`)
  if (counts.S05 > 0) parts.push(`${counts.S05}项需人工复核`)
  if (counts.S06 > 0) parts.push(`${counts.S06}项暂未到评价时点`)
  if (counts.S07 > 0) parts.push(`${counts.S07}项技术异常`)
  return {
    sevenStateCounts: counts,
    evaluableNumerator,
    evaluableDenominator,
    evaluableCoverage,
    evaluableCoveragePct,
    gradeWithheld,
    gradeWithheldReasons: reasons,
    scoreDisplay,
    coverageSummary: parts.join('，'),
  }
}
