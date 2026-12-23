import type { IndependentSyncJob, SyncUnit } from '@/api/dataPipelines'
import type { SyncAutoQcSummary } from '@/api/sync'

export type SyncStatusTone = 'success' | 'warning' | 'danger' | 'info' | 'neutral'

export const SYNC_STATUS_UNIFIED_NOTE =
  '执行成功表示本次同步任务已按配置执行，不代表全部住院资料已经齐全。病历质控结果请以实际质控任务为准。'

export const ZERO_ROWS_CLINICAL_NOTE =
  '本次抽取 0 条记录；无数据不能推导临床未发生相应诊疗事件，也不能推导住院资料已完整。'

export function statusPillClass(tone: SyncStatusTone): string {
  if (tone === 'success') return 'mq-status mq-status--success'
  if (tone === 'warning') return 'mq-status mq-status--warning'
  if (tone === 'danger') return 'mq-status mq-status--danger'
  if (tone === 'info') return 'mq-status mq-status--info'
  return 'mq-status'
}

export interface SyncExecutionStatusView {
  code: string
  label: string
  tone: SyncStatusTone
  isConfirmedSuccess: boolean
  isStale: boolean
  hasCountContradiction: boolean
  progressPercent: number | null
  progressText: string
  unitSummaryText: string
  detailNote: string
  unitsTotal: number | null
  unitsCompleted: number | null
  unitsLimited: number
  unitsFailed: number
  fetched: number | null
  written: number | null
}

export interface DataCompletenessProofInput {
  status?: 'verified' | 'gap_detected' | 'unverified' | 'verification_limited' | string | null
  verified?: boolean | null
  scopeMatches?: boolean | null
  proofId?: string | null
  evidenceSource?: string | null
  gapCount?: number | null
  gapReasons?: string[] | null
  detail?: string | null
}

export interface DataCompletenessStatusView {
  code:
    | 'verified'
    | 'gap_detected'
    | 'source_limited_unverified'
    | 'verification_limited'
    | 'unverified'
  label: string
  compactLabel: string
  tone: SyncStatusTone
  detail: string
}

/**
 * 正式质控任务统计指标（严格区分三个粒度：病历份数“份”、配置规则数“条”、规则执行项数“项”）。
 * 缺失字段一律保持 null，绝不自动补 0。
 */
export interface LinkedQcMetrics {
  /** 纳入病历份数（单位：份） */
  totalRecords: number | null
  /** 存在不合规问题的病历份数（单位：份；绝不等同于不合规规则项数） */
  issueRecordCount: number | null
  /** 合规病历份数（单位：份；绝不等同于合规规则项数） */
  compliantRecordCount: number | null
  /** 失败病历份数（单位：份；绝不等同于技术失败规则项数） */
  failedRecordCount: number | null
  /** 配置的质控规则条数（单位：条；绝不等同于已执行规则项数） */
  ruleDefinitionCount: number | null
  /** 已执行规则项数（单位：项，如 30例×52条=1560项） */
  executedRuleItemCount: number | null
  /** 合规规则项数（单位：项；不含不适用项） */
  compliantItemCount: number | null
  /** 已发现不合规规则项数（单位：项） */
  nonCompliantItemCount: number | null
  /** 待核实规则项数（data_quality_gap / data_gap，单位：项；不含技术失败与不确定项） */
  dataGapItemCount: number | null
  /** 待人工复核/不确定规则项数（qc_review_candidate / needs_review / uncertain，单位：项；不与待核实混加） */
  reviewCandidateItemCount: number | null
  /** 技术失败规则项数（technical_error_internal / technical_error / failed_rule_count，单位：项） */
  technicalFailureItemCount: number | null
  /** 不适用规则项数（not_applicable，单位：项；不吞并入合规或待核实） */
  notApplicableItemCount: number | null
}

export interface LinkedQcJobInput {
  jobId?: string | null
  status?: string | null
  executionStatus?: string | null
  errorMessage?: string | null
  /** 病历份数（份） */
  totalRecords?: number | null
  issueRecordCount?: number | null
  compliantRecordCount?: number | null
  failedRecordCount?: number | null
  /** 配置规则数（条） */
  ruleDefinitionCount?: number | null
  /** 规则执行项数（项） */
  executedRuleItemCount?: number | null
  compliantItemCount?: number | null
  nonCompliantItemCount?: number | null
  dataGapItemCount?: number | null
  reviewCandidateItemCount?: number | null
  technicalFailureItemCount?: number | null
  notApplicableItemCount?: number | null
}

export interface QcLinkageStatusView {
  code:
    | 'not_linked_by_design'
    | 'unlinked'
    | 'not_started'
    | 'running'
    | 'results_ready'
    | 'results_with_data_gap'
    | 'partial_failed'
    | 'failed'
    | 'unknown'
  label: string
  tone: SyncStatusTone
  detail: string
  metricsText: string
  metrics: LinkedQcMetrics | null
}

export interface IndependentSyncJobPresentation {
  execution: SyncExecutionStatusView
  completeness: DataCompletenessStatusView
  qc: QcLinkageStatusView
  unifiedNote: string
  zeroRowsNote: string
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function toNonNegativeInt(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    return null
  }
  return Math.floor(value)
}

function normalizeStatusToken(value?: string | null): string {
  return String(value ?? '').trim().toLowerCase()
}

function readCountMap(value: unknown): Record<string, number> {
  const result: Record<string, number> = {}
  if (Array.isArray(value)) {
    for (const item of value) {
      const row = asRecord(item)
      const key = normalizeStatusToken(typeof row.key === 'string' ? row.key : typeof row.status === 'string' ? row.status : '')
      const count = toNonNegativeInt(row.count ?? row.value)
      if (key && count !== null) {
        result[key] = count
      }
    }
    return result
  }
  const record = asRecord(value)
  for (const [rawKey, rawVal] of Object.entries(record)) {
    const key = normalizeStatusToken(rawKey)
    const count = toNonNegativeInt(rawVal)
    if (key && count !== null) {
      result[key] = count
    }
  }
  return result
}

function pickFromMap(map: Record<string, number>, keys: readonly string[]): number | null {
  for (const key of keys) {
    if (Object.prototype.hasOwnProperty.call(map, key)) {
      return map[key]
    }
  }
  return null
}

function sumCountMap(map: Record<string, number>): number | null {
  const values = Object.values(map)
  if (values.length === 0) return null
  return values.reduce((acc, item) => acc + item, 0)
}

function countUnitsByStatus(units?: readonly SyncUnit[] | null): {
  total: number
  succeeded: number
  limited: number
  failed: number
  other: number
} {
  if (!Array.isArray(units) || units.length === 0) {
    return { total: 0, succeeded: 0, limited: 0, failed: 0, other: 0 }
  }
  let succeeded = 0
  let limited = 0
  let failed = 0
  let other = 0
  for (const unit of units) {
    const token = normalizeStatusToken(unit?.status)
    if (token === 'succeeded') {
      succeeded += 1
    } else if (token === 'source_limited' || token === 'completed_with_source_limitations') {
      limited += 1
    } else if (token === 'failed') {
      failed += 1
    } else {
      other += 1
    }
  }
  return { total: units.length, succeeded, limited, failed, other }
}

/**
 * 解析单个日期单元执行状态（严格区分未知状态与正常状态）。
 */
export function resolveSyncUnitStatus(status?: string | null): {
  code: string
  label: string
  tone: SyncStatusTone
} {
  const raw = String(status ?? '').trim()
  const token = raw.toLowerCase()
  switch (token) {
    case 'queued':
      return { code: 'queued', label: '排队中', tone: 'neutral' }
    case 'running':
      return { code: 'running', label: '执行中', tone: 'info' }
    case 'succeeded':
    case 'completed':
      return { code: 'succeeded', label: '执行成功', tone: 'success' }
    case 'completed_with_source_limitations':
      return {
        code: 'completed_with_source_limitations',
        label: '执行完成（来源受限）',
        tone: 'warning',
      }
    case 'source_limited':
      return { code: 'source_limited', label: '来源受限', tone: 'warning' }
    case 'failed':
      return { code: 'failed', label: '执行失败', tone: 'danger' }
    case 'recovery_required':
      return { code: 'recovery_required', label: '等待恢复', tone: 'warning' }
    case 'cancelled':
    case 'canceled':
      return { code: 'cancelled', label: '已取消', tone: 'neutral' }
    case '':
    case 'unknown':
      return { code: 'unknown', label: '状态未知', tone: 'neutral' }
    default:
      return {
        code: token,
        label: `状态未知（${raw}）`,
        tone: 'neutral',
      }
  }
}

/**
 * 维度 A：同步任务执行状态。
 * 后端单元模型：UNIT_DONE = {'succeeded', 'source_limited'}，每个单元对应 (source_date, interface, phase)。
 * 严格要求：
 * 1. 不将日期单元误称为业务接口；
 * 2. 不重复累加 units_completed 与 units_limited，不用 Math.min 掩盖统计异常；
 * 3. 非执行成功态（queued/running/failed/recovery_required/cancelled/unknown/stale）绝不出现“执行成功”补充说明；
 * 4. 终态与单元统计矛盾时保守降级为“执行状态待确认”。
 */
export function resolveSyncExecutionStatus(input: {
  status?: string | null
  counts?: Record<string, number> | null
  units?: readonly SyncUnit[] | null
  requestFailed?: boolean
  stale?: boolean
}): SyncExecutionStatusView {
  const counts = input.counts && typeof input.counts === 'object' ? input.counts : {}
  const hasUnits = Array.isArray(input.units) && input.units.length > 0
  const unitTallies = countUnitsByStatus(input.units)

  const unitsTotal = toNonNegativeInt(counts.units_total) ?? (hasUnits ? unitTallies.total : null)
  const unitsCompleted =
    toNonNegativeInt(counts.units_completed) ??
    (hasUnits ? unitTallies.succeeded + unitTallies.limited : null)
  const unitsLimited = Math.max(toNonNegativeInt(counts.units_limited) ?? 0, unitTallies.limited)
  const unitsFailed = Math.max(toNonNegativeInt(counts.units_failed) ?? 0, unitTallies.failed)
  const fetched = toNonNegativeInt(counts.fetched)
  const written = toNonNegativeInt(counts.written)

  const totalText = unitsTotal !== null ? String(unitsTotal) : '未返回'
  const completedText = unitsCompleted !== null ? String(unitsCompleted) : '未返回'
  const writtenText = written !== null ? String(written) : '未返回'

  if (input.requestFailed === true) {
    return {
      code: 'request_failed',
      label: '状态读取失败（未确认）',
      tone: 'warning',
      isConfirmedSuccess: false,
      isStale: true,
      hasCountContradiction: false,
      progressPercent: null,
      progressText: '',
      unitSummaryText: '上次刷新失败，当前状态待确认（未保留上一次成功状态）。',
      detailNote: '未能从同步服务获取最新任务状态，不能沿用历史成功结论。',
      unitsTotal: null,
      unitsCompleted: null,
      unitsLimited: 0,
      unitsFailed: 0,
      fetched: null,
      written: null,
    }
  }

  const raw = String(input.status ?? '').trim()
  const token = raw.toLowerCase()
  const baseRaw = resolveSyncUnitStatus(raw)

  // 统计一致性核验：禁止 Math.min 静默截断掩盖口径冲突。
  const completedExceedsTotal =
    unitsTotal !== null && unitsCompleted !== null && unitsCompleted > unitsTotal
  const succeededButIncomplete =
    (token === 'succeeded' || token === 'completed') &&
    ((unitsTotal !== null && unitsTotal > 0 && unitsCompleted !== null && unitsCompleted < unitsTotal) ||
      (hasUnits && unitTallies.other > 0))
  const succeededButFailed =
    (token === 'succeeded' || token === 'completed') && unitsFailed > 0
  const hasCountContradiction =
    completedExceedsTotal || succeededButIncomplete || succeededButFailed

  // 列表刷新失败时，历史缓存绝不再展示为“执行成功”或带有“执行成功”补充说明。
  if (input.stale === true) {
    if (baseRaw.code === 'succeeded') {
      return {
        code: 'stale_unconfirmed',
        label: '状态未确认（上次刷新失败）',
        tone: 'neutral',
        isConfirmedSuccess: false,
        isStale: true,
        hasCountContradiction,
        progressPercent: null,
        progressText: '',
        unitSummaryText: `上次刷新失败，当前状态待确认（上次记录单元：${completedText} / ${totalText}；发布行数：${writtenText}）`,
        detailNote: '最新一次刷新请求失败，不保留上一次执行成功作为当前确认状态，请重试刷新。',
        unitsTotal,
        unitsCompleted,
        unitsLimited,
        unitsFailed,
        fetched,
        written,
      }
    }
    return {
      code: baseRaw.code,
      label: baseRaw.label,
      tone: baseRaw.tone === 'success' ? 'neutral' : baseRaw.tone,
      isConfirmedSuccess: false,
      isStale: true,
      hasCountContradiction,
      progressPercent: null,
      progressText: '',
      unitSummaryText: `上次刷新失败，当前状态待确认（上次记录单元：${completedText} / ${totalText}；发布行数：${writtenText}）`,
      detailNote: '最新一次刷新请求失败，当前展示为上次缓存记录，请重试刷新核对。',
      unitsTotal,
      unitsCompleted,
      unitsLimited,
      unitsFailed,
      fetched,
      written,
    }
  }

  // 终态与返回统计发生明确矛盾时，保守降级为“执行状态待确认”。
  if (hasCountContradiction) {
    const issueBits: string[] = []
    if (completedExceedsTotal) issueBits.push(`已完成单元 ${completedText} 超过总单元 ${totalText}`)
    if (succeededButFailed) issueBits.push(`存在失败单元 ${unitsFailed} 个`)
    if (succeededButIncomplete) issueBits.push(`仅完成 ${completedText} / ${totalText} 个单元`)
    return {
      code: 'status_unconfirmed',
      label: '执行状态待确认',
      tone: 'warning',
      isConfirmedSuccess: false,
      isStale: false,
      hasCountContradiction: true,
      progressPercent: null,
      progressText: '',
      unitSummaryText: `日期单元：${completedText} / ${totalText} · 执行状态待确认（${issueBits.join('，')}）；发布行数：${writtenText}`,
      detailNote: '服务端返回的任务状态与单元统计存在矛盾，已按保守口径标为执行状态待确认。',
      unitsTotal,
      unitsCompleted,
      unitsLimited,
      unitsFailed,
      fetched,
      written,
    }
  }

  // 若主状态为 succeeded 但存在来源受限单元，保守降级为执行完成（来源受限）。
  const effectiveToken =
    (token === 'succeeded' || token === 'completed') && unitsLimited > 0
      ? 'completed_with_source_limitations'
      : token
  const base = resolveSyncUnitStatus(effectiveToken || raw)

  // 仅基于有效 units_completed / units_total 计算进度，且不重复累加 limited/failed。
  let progressPercent: number | null = null
  if (
    unitsTotal !== null &&
    unitsTotal > 0 &&
    unitsCompleted !== null &&
    unitsCompleted <= unitsTotal &&
    (base.code === 'running' || base.code === 'succeeded')
  ) {
    progressPercent = Math.round((unitsCompleted / unitsTotal) * 100)
  }

  let unitSummaryText = `日期单元：${completedText} / ${totalText}；发布行数：${writtenText}`
  let progressText = ''
  let detailNote = '仅反映本次同步任务的日期单元执行情况，不代表住院资料已完整核验。'

  if (base.code === 'queued') {
    unitSummaryText = `已完成单元 ${completedText} / ${totalText}；发布行数：${writtenText}`
    detailNote = '任务已进入同步队列，尚未开始执行。'
  } else if (base.code === 'running') {
    const pctPart = progressPercent !== null ? ` · 执行进度 ${progressPercent}%` : ''
    unitSummaryText = `已完成单元 ${completedText} / ${totalText}${pctPart}；发布行数：${writtenText}`
    progressText =
      progressPercent !== null
        ? `任务执行进度 ${progressPercent}%（仅表示日期单元执行进度，不表示数据完整率）`
        : ''
    detailNote = '同步任务正在按配置执行，请等待结束后查看结果。'
  } else if (base.code === 'succeeded') {
    if (unitsTotal !== null && unitsTotal > 0 && unitsCompleted === unitsTotal) {
      unitSummaryText = `${completedText}/${totalText} 个单元执行成功（执行进度 ${progressPercent}%）；发布行数：${writtenText}`
      progressText = `任务执行进度 ${progressPercent}%（仅表示日期单元执行进度，不表示数据完整率）`
    } else {
      // 缺少完整单元计数时不擅自宣称“全部成功”。
      unitSummaryText = `日期单元：${completedText} / ${totalText}；发布行数：${writtenText}`
    }
    detailNote = '仅反映本次同步任务的日期单元已按配置执行，不代表全部住院资料已齐全。'
  } else if (base.code === 'completed_with_source_limitations' || base.code === 'source_limited') {
    if (hasUnits) {
      const parts = [`${unitTallies.succeeded} 个单元成功`, `${unitTallies.limited} 个单元来源受限`]
      if (unitTallies.failed > 0) parts.push(`${unitTallies.failed} 个单元失败`)
      unitSummaryText = `${parts.join(' · ')}（共 ${totalText} 个单元）；发布行数：${writtenText}`
    } else {
      const suffix = [
        unitsLimited > 0 ? `来源受限 ${unitsLimited} 个` : '存在来源受限单元',
        unitsFailed > 0 ? `失败单元 ${unitsFailed} 个` : '',
      ]
        .filter(Boolean)
        .join(' · ')
      unitSummaryText = `已完成单元 ${completedText} / ${totalText} · ${suffix}；发布行数：${writtenText}`
    }
    detailNote = '本次同步存在来源受限单元，请结合单元详情核查受限原因；不代表全部单元成功。'
  } else if (base.code === 'failed') {
    const extras = [
      unitsFailed > 0 ? `失败单元 ${unitsFailed} 个` : '',
      unitsLimited > 0 ? `来源受限 ${unitsLimited} 个` : '',
    ]
      .filter(Boolean)
      .join(' · ')
    unitSummaryText = `已完成单元 ${completedText} / ${totalText}${extras ? ` · ${extras}` : ''}；发布行数：${writtenText}`
    detailNote = '任务存在执行失败，请查看失败原因及单元详情。'
  } else if (base.code === 'recovery_required') {
    const failedPart = unitsFailed > 0 ? `（失败单元 ${unitsFailed} 个）` : ''
    unitSummaryText = `已完成单元 ${completedText} / ${totalText} · 等待恢复${failedPart}；发布行数：${writtenText}`
    detailNote = '任务存在待恢复单元，需人工核对后按需重试未完成单元。'
  } else if (base.code === 'cancelled') {
    unitSummaryText = `已完成单元 ${completedText} / ${totalText} · 已取消；发布行数：${writtenText}`
    detailNote = '任务已取消，后续单元未继续执行。'
  } else {
    unitSummaryText = `日期单元：${completedText} / ${totalText} · 执行状态待确认；发布行数：${writtenText}`
    detailNote = '服务端返回了未识别的任务状态，已按未知状态保守展示，不视为执行成功。'
  }

  return {
    code: base.code,
    label: base.label,
    tone: base.tone,
    isConfirmedSuccess: base.code === 'succeeded',
    isStale: false,
    hasCountContradiction: false,
    progressPercent,
    progressText,
    unitSummaryText,
    detailNote,
    unitsTotal,
    unitsCompleted,
    unitsLimited,
    unitsFailed,
    fetched,
    written,
  }
}

/**
 * 维度 B：数据完整性状态。
 * 严禁由 succeeded、40/40、100%、fetched===written、发布回执、HTTP 200、0 行数据推导“完整性已核验”或“已发现数据缺口”。
 */
export function resolveDataCompletenessStatus(input: {
  coverageProof?: DataCompletenessProofInput | null
  executionStatus?: string | null
  counts?: Record<string, number> | null
  units?: readonly SyncUnit[] | null
  publishReceiptPresent?: boolean
  permissionRestricted?: boolean
  metadataUnavailable?: boolean
}): DataCompletenessStatusView {
  const proof = input.coverageProof

  if (
    proof &&
    proof.verified === true &&
    normalizeStatusToken(proof.status) === 'verified' &&
    proof.scopeMatches === true &&
    Boolean(String(proof.proofId ?? '').trim()) &&
    Boolean(String(proof.evidenceSource ?? '').trim())
  ) {
    return {
      code: 'verified',
      label: '完整性已核验',
      compactLabel: '完整性已核验',
      tone: 'success',
      detail:
        String(proof.detail ?? '').trim() ||
        '已收到适用于当前任务与范围的正式完整性证明。',
    }
  }

  const gapCount = toNonNegativeInt(proof?.gapCount) ?? 0
  const gapReasons = Array.isArray(proof?.gapReasons)
    ? proof.gapReasons.map((item) => String(item ?? '').trim()).filter(Boolean)
    : []
  if (
    proof &&
    normalizeStatusToken(proof.status) === 'gap_detected' &&
    proof.scopeMatches === true &&
    (gapCount > 0 || gapReasons.length > 0)
  ) {
    const reasonSuffix = gapReasons.length > 0 ? `（${gapReasons.join('；')}）` : ''
    return {
      code: 'gap_detected',
      label: '已发现数据缺口',
      compactLabel: '已发现数据缺口',
      tone: 'warning',
      detail:
        String(proof.detail ?? '').trim() ||
        `服务端已报告当前范围存在明确数据缺口${gapCount > 0 ? `（${gapCount} 项）` : ''}${reasonSuffix}。`,
    }
  }

  if (
    input.permissionRestricted === true ||
    input.metadataUnavailable === true ||
    normalizeStatusToken(proof?.status) === 'verification_limited'
  ) {
    return {
      code: 'verification_limited',
      label: '核验受限',
      compactLabel: '核验受限',
      tone: 'neutral',
      detail:
        String(proof?.detail ?? '').trim() ||
        '当前权限不足或元数据不可用，无法核验完整住院期资料；不自动认定存在实际数据缺失。',
    }
  }

  const execToken = normalizeStatusToken(input.executionStatus)
  const counts = input.counts && typeof input.counts === 'object' ? input.counts : {}
  const unitTallies = countUnitsByStatus(input.units)
  const hasSourceLimitation =
    execToken === 'completed_with_source_limitations' ||
    execToken === 'source_limited' ||
    (toNonNegativeInt(counts.units_limited) ?? 0) > 0 ||
    unitTallies.limited > 0

  if (hasSourceLimitation) {
    return {
      code: 'source_limited_unverified',
      label: '来源受限，完整性尚未核验',
      compactLabel: '来源受限，尚未核验',
      tone: 'warning',
      detail:
        '本次同步存在来源受限单元，且当前接口未提供住院期材料完整性证明；不直接认定齐全，也不自动认定实际缺失。',
    }
  }

  const receiptNote = input.publishReceiptPresent
    ? '发布回执存在仅说明发布步骤已记录，不能证明指定住院期间全部临床资料完整。'
    : '当前同步接口未提供可靠的住院期材料完整性证明；执行成功、单元全部执行或发布行数一致均不能证明病历资料齐全。'

  return {
    code: 'unverified',
    label: '完整性尚未核验',
    compactLabel: '尚未核验',
    tone: 'neutral',
    detail: receiptNote,
  }
}

/**
 * 按正式后端 sichuan_workspace_batch_worker.py / qc_result_postprocessor.py / case_ledger.py
 * 实际返回的批量质控任务结构解析统计口径：
 * - 严格隔离病历份数（份）、配置规则数（条）、规则执行项数（项）；
 * - 优先采纳互斥分桶（display_status_counts / status_breakdown）与正式后处理字段；
 * - 绝不将 issue_records 当作不合规规则项数，绝不将 compliant_records 当作合规规则项数；
 * - 绝不将 rule_count 当作已执行规则项数，绝不将 uncertain_count 等同于 data_gap；
 * - 绝不将 needs_review_count 与 data_quality_gap_count 盲目累加，绝不将缺失字段自动补 0。
 */
export function extractLinkedQcJobInputFromBatchJob(raw: unknown): LinkedQcJobInput {
  const job = asRecord(raw)
  const summary = asRecord(job.summary)
  const postprocess = asRecord(summary.postprocess_summary)
  const resultAggregation = asRecord(summary.result_aggregation)
  const recordBreakdown = asRecord(summary.record_status_breakdown)

  const displayCounts = readCountMap(
    summary.display_status_counts ?? postprocess.display_status_counts,
  )
  const statusBreakdown = readCountMap(
    summary.status_breakdown ?? summary.status_counts ?? resultAggregation.status_breakdown,
  )
  const hasDisplayCounts = Object.keys(displayCounts).length > 0
  const hasStatusBreakdown = Object.keys(statusBreakdown).length > 0
  const hasPostprocessSummary = Object.keys(postprocess).length > 0

  // 1) 病历份数层（单位：份）
  const totalRecords =
    toNonNegativeInt(summary.total_records) ?? toNonNegativeInt(job.total_records)
  const issueRecordCount =
    toNonNegativeInt(summary.issue_records) ??
    toNonNegativeInt(recordBreakdown.non_compliant) ??
    toNonNegativeInt(job.issue_records)
  const compliantRecordCount =
    toNonNegativeInt(summary.compliant_records) ??
    toNonNegativeInt(recordBreakdown.compliant) ??
    toNonNegativeInt(job.compliant_records)
  const failedRecordCount =
    toNonNegativeInt(summary.failed_record_count) ??
    toNonNegativeInt(summary.material_failed_record_count) ??
    toNonNegativeInt(recordBreakdown.failed)

  // 2) 配置规则数（单位：条；区别于规则执行项数）
  const ruleDefinitionCount =
    toNonNegativeInt(summary.customer_rule_count) ??
    toNonNegativeInt(summary.rule_count) ??
    toNonNegativeInt(job.customer_rule_count) ??
    toNonNegativeInt(job.rule_count)

  // 3) 规则执行项数层（单位：项；互斥优先，避免新旧字段重复累加）
  const executedRuleItemCount =
    toNonNegativeInt(summary.completed_rule_count) ??
    toNonNegativeInt(summary.executable_result_count) ??
    toNonNegativeInt(postprocess.total) ??
    (hasDisplayCounts ? sumCountMap(displayCounts) : null) ??
    (hasStatusBreakdown ? sumCountMap(statusBreakdown) : null)

  // 合规项数：仅取项级统计，绝不回退到 compliant_records，也不吞并 not_applicable
  const compliantItemCount =
    pickFromMap(displayCounts, ['compliant']) ??
    pickFromMap(statusBreakdown, ['compliant']) ??
    toNonNegativeInt(summary.compliant_count)

  // 不合规项数：优先 confirmed_issue_count / display_status_counts / status_breakdown / postprocess_summary
  // 后端在 postprocess_summary 为空对象 {} 时，summary.confirmed_defect_count 会回退到 stats["issue_records"]（病历份数），
  // 因此该场景下绝不将其误作项级不合规数。
  const hasExplicitEmptyPostprocess =
    Object.prototype.hasOwnProperty.call(summary, 'postprocess_summary') && !hasPostprocessSummary
  const safeTopLevelConfirmedDefect =
    hasExplicitEmptyPostprocess &&
    issueRecordCount !== null &&
    toNonNegativeInt(summary.confirmed_defect_count) === issueRecordCount
      ? null
      : toNonNegativeInt(summary.confirmed_defect_count)

  const explicitConfirmedDefectItemCount =
    toNonNegativeInt(summary.confirmed_issue_count) ??
    pickFromMap(displayCounts, ['confirmed_defect', 'non_compliant']) ??
    pickFromMap(statusBreakdown, ['non_compliant']) ??
    toNonNegativeInt(postprocess.confirmed_defect_count) ??
    safeTopLevelConfirmedDefect ??
    toNonNegativeInt(summary.non_compliant_count)

  // 待核实项数（data_quality_gap / data_gap）：绝不等同于 uncertain_count，绝不与 needs_review_count 盲目累加
  const dataGapItemCount =
    pickFromMap(displayCounts, ['data_quality_gap', 'data_gap']) ??
    pickFromMap(statusBreakdown, ['data_gap']) ??
    toNonNegativeInt(postprocess.data_quality_gap_count) ??
    toNonNegativeInt(summary.data_quality_gap_count) ??
    toNonNegativeInt(summary.data_gap_count) ??
    toNonNegativeInt(job.data_gap_count)

  // 待人工复核 / 不确定项数（独立桶，不混入待核实）
  const reviewCandidateItemCount =
    pickFromMap(displayCounts, ['qc_review_candidate', 'needs_review', 'ai_suggested_non_compliant', 'uncertain']) ??
    pickFromMap(statusBreakdown, ['uncertain', 'ai_suggested_non_compliant']) ??
    toNonNegativeInt(postprocess.qc_review_candidate_count) ??
    toNonNegativeInt(summary.qc_review_candidate_count) ??
    toNonNegativeInt(postprocess.needs_review_count) ??
    toNonNegativeInt(summary.needs_review_count) ??
    toNonNegativeInt(summary.uncertain_count)

  // 技术失败项数（technical_error_internal / technical_error / failed_rule_count）：独立于待核实与失败病历份数
  const technicalFailureItemCount =
    pickFromMap(displayCounts, ['technical_error_internal', 'technical_error']) ??
    pickFromMap(statusBreakdown, ['technical_error']) ??
    toNonNegativeInt(postprocess.technical_error_internal_count) ??
    toNonNegativeInt(summary.technical_error_internal_count) ??
    toNonNegativeInt(summary.failed_rule_count) ??
    toNonNegativeInt(summary.technical_failure_count) ??
    toNonNegativeInt(job.technical_failure_count)

  // 不适用项数（not_applicable）：绝不吞并入合规或待核实
  const notApplicableItemCount =
    pickFromMap(displayCounts, ['not_applicable']) ??
    pickFromMap(statusBreakdown, ['not_applicable']) ??
    toNonNegativeInt(summary.not_applicable_count) ??
    toNonNegativeInt(job.not_applicable_count)

  const idValue = typeof job.id === 'string' && job.id.trim()
    ? job.id.trim()
    : typeof job.job_id === 'string' && job.job_id.trim()
      ? job.job_id.trim()
      : undefined
  const statusValue = typeof job.status === 'string' && job.status.trim() ? job.status.trim() : undefined
  const executionStatusValue =
    typeof job.execution_status === 'string' && job.execution_status.trim()
      ? job.execution_status.trim()
      : typeof summary.execution_status === 'string' && summary.execution_status.trim()
        ? summary.execution_status.trim()
        : undefined
  const errorMessageValue =
    typeof job.error_message === 'string' && job.error_message.trim()
      ? job.error_message.trim()
      : undefined

  return {
    jobId: idValue,
    status: statusValue,
    executionStatus: executionStatusValue,
    errorMessage: errorMessageValue,
    totalRecords,
    issueRecordCount,
    compliantRecordCount,
    failedRecordCount,
    ruleDefinitionCount,
    executedRuleItemCount,
    compliantItemCount,
    nonCompliantItemCount: explicitConfirmedDefectItemCount,
    dataGapItemCount,
    reviewCandidateItemCount,
    technicalFailureItemCount,
    notApplicableItemCount,
  }
}

function buildQcMetricsText(metrics: LinkedQcMetrics): string {
  const parts: string[] = []
  if (metrics.totalRecords !== null) parts.push(`纳入病历 ${metrics.totalRecords} 份`)
  if (metrics.issueRecordCount !== null && metrics.issueRecordCount > 0) {
    parts.push(`问题病历 ${metrics.issueRecordCount} 份`)
  }
  if (metrics.failedRecordCount !== null && metrics.failedRecordCount > 0) {
    parts.push(`失败病历 ${metrics.failedRecordCount} 份`)
  }
  if (metrics.ruleDefinitionCount !== null) parts.push(`配置规则 ${metrics.ruleDefinitionCount} 条`)
  if (metrics.executedRuleItemCount !== null) parts.push(`已执行规则项 ${metrics.executedRuleItemCount} 项`)
  if (metrics.compliantItemCount !== null) parts.push(`合规 ${metrics.compliantItemCount} 项`)
  if (metrics.nonCompliantItemCount !== null) parts.push(`已发现不合规 ${metrics.nonCompliantItemCount} 项`)
  if (metrics.dataGapItemCount !== null) parts.push(`待核实 ${metrics.dataGapItemCount} 项`)
  if (metrics.reviewCandidateItemCount !== null && metrics.reviewCandidateItemCount > 0) {
    parts.push(`待复核 ${metrics.reviewCandidateItemCount} 项`)
  }
  if (metrics.technicalFailureItemCount !== null) parts.push(`技术失败 ${metrics.technicalFailureItemCount} 项`)
  if (metrics.notApplicableItemCount !== null) parts.push(`不适用 ${metrics.notApplicableItemCount} 项`)
  return parts.join(' · ')
}

/**
 * 维度 C：病历质控状态。
 * 独立于同步任务执行状态；严格区分病历份数、配置规则条数与规则执行项数，
 * 缺失项级统计时不误显绿色正常状态。
 */
export function resolveQcLinkageStatus(input: {
  mode: 'standalone_sync' | 'linked_qc'
  autoQc?: SyncAutoQcSummary | null
  linkedJob?: LinkedQcJobInput | null
  qcTriggerFailed?: boolean
  requestFailed?: boolean
}): QcLinkageStatusView {
  if (input.mode === 'standalone_sync') {
    return {
      code: 'not_linked_by_design',
      label: '本次同步不联动质控',
      tone: 'neutral',
      detail: '独立数据同步任务不会自动启动或关联质控任务，病历质控结果请以实际质控任务为准。',
      metricsText: '',
      metrics: null,
    }
  }

  if (input.requestFailed === true) {
    return {
      code: 'unknown',
      label: '质控状态未知',
      tone: 'neutral',
      detail: '质控任务状态读取失败，未保留上一次成功结果，请稍后刷新核对。',
      metricsText: '',
      metrics: null,
    }
  }

  const autoQc = input.autoQc
  const autoQcStatus = normalizeStatusToken(autoQc?.status)
  if (
    input.qcTriggerFailed === true ||
    ['failed', 'error', 'not_created', 'enqueue_failed'].includes(autoQcStatus)
  ) {
    return {
      code: 'failed',
      label: '执行失败',
      tone: 'danger',
      detail: '质控任务创建或启动失败，不影响本次同步执行记录的独立状态。',
      metricsText: '',
      metrics: null,
    }
  }

  const linkedJob = input.linkedJob
  if (!linkedJob && !autoQc) {
    return {
      code: 'unlinked',
      label: '未关联质控任务',
      tone: 'neutral',
      detail: '当前同步任务未关联任何质控任务，未借用其他全院任务统计。',
      metricsText: '',
      metrics: null,
    }
  }

  if (!linkedJob && autoQc) {
    const eligible = Number(autoQc.eligible_records)
    const queued = Number(autoQc.queued_records)
    if (
      eligible === 0 ||
      (!String(autoQc.job_id || '').trim() && queued === 0) ||
      ['empty', 'skipped', 'no_records', 'no_eligible_records', 'not_applicable', 'not_needed'].includes(
        autoQcStatus,
      )
    ) {
      return {
        code: 'not_started',
        label: '未启动质控',
        tone: 'neutral',
        detail: '本次未形成可质控病历，未启动质控任务。',
        metricsText: '',
        metrics: null,
      }
    }
    if (['queued', 'pending', 'enqueueing', 'running', 'syncing', 'in_progress'].includes(autoQcStatus)) {
      return {
        code: 'running',
        label: '质控中',
        tone: 'info',
        detail: '关联质控任务正在创建或执行中。',
        metricsText: '',
        metrics: null,
      }
    }
    return {
      code: 'unknown',
      label: '质控状态未知',
      tone: 'neutral',
      detail: '未获取到明确的关联质控任务状态。',
      metricsText: '',
      metrics: null,
    }
  }

  const jobStatus = normalizeStatusToken(linkedJob?.status)
  const execStatus = normalizeStatusToken(linkedJob?.executionStatus)
  const metrics: LinkedQcMetrics = {
    totalRecords: toNonNegativeInt(linkedJob?.totalRecords),
    issueRecordCount: toNonNegativeInt(linkedJob?.issueRecordCount),
    compliantRecordCount: toNonNegativeInt(linkedJob?.compliantRecordCount),
    failedRecordCount: toNonNegativeInt(linkedJob?.failedRecordCount),
    ruleDefinitionCount: toNonNegativeInt(linkedJob?.ruleDefinitionCount),
    executedRuleItemCount: toNonNegativeInt(linkedJob?.executedRuleItemCount),
    compliantItemCount: toNonNegativeInt(linkedJob?.compliantItemCount),
    nonCompliantItemCount: toNonNegativeInt(linkedJob?.nonCompliantItemCount),
    dataGapItemCount: toNonNegativeInt(linkedJob?.dataGapItemCount),
    reviewCandidateItemCount: toNonNegativeInt(linkedJob?.reviewCandidateItemCount),
    technicalFailureItemCount: toNonNegativeInt(linkedJob?.technicalFailureItemCount),
    notApplicableItemCount: toNonNegativeInt(linkedJob?.notApplicableItemCount),
  }
  const hasAnyMetric = Object.values(metrics).some((v) => v !== null)
  const metricsText = hasAnyMetric ? buildQcMetricsText(metrics) : ''

  if (['queued', 'pending', 'running', 'in_progress'].includes(jobStatus)) {
    return {
      code: 'running',
      label: '质控中',
      tone: 'info',
      detail: '关联质控任务正在执行，完成后将展示实际质控结果。',
      metricsText,
      metrics: hasAnyMetric ? metrics : null,
    }
  }

  if (['failed', 'canceled', 'cancelled'].includes(jobStatus) || execStatus === 'failed') {
    return {
      code: 'failed',
      label: '执行失败',
      tone: 'danger',
      detail: String(linkedJob?.errorMessage ?? '').trim() || '关联质控任务执行失败。',
      metricsText,
      metrics: hasAnyMetric ? metrics : null,
    }
  }

  const dataGapCount = metrics.dataGapItemCount ?? 0
  const reviewCandidateCount = metrics.reviewCandidateItemCount ?? 0
  const technicalFailureCount = metrics.technicalFailureItemCount ?? 0
  const failedRecordCount = metrics.failedRecordCount ?? 0
  const nonCompliantCount = metrics.nonCompliantItemCount ?? 0
  const issueRecordCount = metrics.issueRecordCount ?? 0

  if (
    jobStatus === 'partial_failed' ||
    execStatus === 'partial_failed' ||
    ((jobStatus === 'completed' || jobStatus === 'succeeded') &&
      (technicalFailureCount > 0 || failedRecordCount > 0))
  ) {
    const label = dataGapCount > 0 ? '部分执行失败（且存在待核实）' : '部分执行失败'
    return {
      code: 'partial_failed',
      label,
      tone: 'danger',
      detail:
        dataGapCount > 0
          ? '质控任务存在技术失败或失败病历，同时存在待核实项；技术失败与待核实已分别统计。'
          : '质控任务存在技术失败或失败病历，并非全部规则成功执行。',
      metricsText,
      metrics: hasAnyMetric ? metrics : null,
    }
  }

  if (jobStatus === 'completed' || jobStatus === 'succeeded') {
    if (dataGapCount > 0) {
      return {
        code: 'results_with_data_gap',
        label: '已出结果（存在待核实）',
        tone: 'warning',
        detail:
          '质控任务已出结果，但包含待核实项；待核实与合规、不适用及技术失败分别统计，不代表全部规则已完成有效医学判断。',
        metricsText,
        metrics: hasAnyMetric ? metrics : null,
      }
    }
    if (reviewCandidateCount > 0) {
      return {
        code: 'results_with_data_gap',
        label: '已出结果（存在待复核）',
        tone: 'warning',
        detail: '质控任务已出结果，但包含待人工复核/不确定项，请以实际质控明细为准。',
        metricsText,
        metrics: hasAnyMetric ? metrics : null,
      }
    }
    if (nonCompliantCount > 0 || issueRecordCount > 0) {
      return {
        code: 'results_ready',
        label: '已出结果',
        tone: 'warning',
        detail: '质控任务已出结果并发现不合规问题，执行结束不等于全部病历合规。',
        metricsText,
        metrics: hasAnyMetric ? metrics : null,
      }
    }

    // 缺失任何关键项级统计时不得显示绿色“全部正常”，必须以中性/信息色提示明细未返回。
    const hasReliableZeroItemStats =
      metrics.dataGapItemCount === 0 &&
      metrics.technicalFailureItemCount === 0 &&
      metrics.nonCompliantItemCount === 0 &&
      (metrics.failedRecordCount === null || metrics.failedRecordCount === 0) &&
      (metrics.issueRecordCount === null || metrics.issueRecordCount === 0) &&
      (metrics.reviewCandidateItemCount === null || metrics.reviewCandidateItemCount === 0) &&
      (metrics.executedRuleItemCount !== null ||
        metrics.compliantItemCount !== null ||
        metrics.notApplicableItemCount !== null)

    if (!hasReliableZeroItemStats) {
      return {
        code: 'results_ready',
        label: '已出结果',
        tone: 'info',
        detail:
          '质控任务已出结果，但接口未返回完整规则级统计明细，无法确认是否全部合规或无待核实项，请以实际结果页为准。',
        metricsText,
        metrics: hasAnyMetric ? metrics : null,
      }
    }

    return {
      code: 'results_ready',
      label: '已出结果',
      tone: 'success',
      detail:
        '质控任务已出结果；不适用项已与合规、待核实分别统计，具体结论请以实际质控明细为准。',
      metricsText,
      metrics: hasAnyMetric ? metrics : null,
    }
  }

  return {
    code: 'unknown',
    label: '质控状态未知',
    tone: 'neutral',
    detail: '关联质控任务返回了未识别状态，已按未知状态展示。',
    metricsText,
    metrics: hasAnyMetric ? metrics : null,
  }
}

/**
 * 将独立同步服务任务组装为三维度独立展示模型。
 */
export function presentIndependentSyncJob(
  job: IndependentSyncJob,
  options?: {
    stale?: boolean
    coverageProof?: DataCompletenessProofInput | null
    permissionRestricted?: boolean
    metadataUnavailable?: boolean
  },
): IndependentSyncJobPresentation {
  const execution = resolveSyncExecutionStatus({
    status: job.status,
    counts: job.counts,
    units: job.units,
    stale: options?.stale,
  })
  const completeness = resolveDataCompletenessStatus({
    coverageProof: options?.coverageProof ?? null,
    executionStatus: job.status,
    counts: job.counts,
    units: job.units,
    publishReceiptPresent: job.published === true,
    permissionRestricted: options?.permissionRestricted,
    metadataUnavailable: options?.metadataUnavailable,
  })
  const qc = resolveQcLinkageStatus({ mode: 'standalone_sync' })
  const zeroRowsNote =
    execution.fetched === 0 &&
    !execution.isStale &&
    !execution.hasCountContradiction &&
    (execution.code === 'succeeded' || execution.code === 'completed_with_source_limitations')
      ? ZERO_ROWS_CLINICAL_NOTE
      : ''
  return {
    execution,
    completeness,
    qc,
    unifiedNote: SYNC_STATUS_UNIFIED_NOTE,
    zeroRowsNote,
  }
}
