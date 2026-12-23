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

export interface LinkedQcMetrics {
  totalRecords: number | null
  executedRules: number | null
  compliantCount: number | null
  nonCompliantCount: number | null
  dataGapCount: number | null
  technicalFailureCount: number | null
  notApplicableCount: number | null
  failedRecordCount: number | null
}

export interface LinkedQcJobInput {
  jobId?: string | null
  status?: string | null
  executionStatus?: string | null
  errorMessage?: string | null
  totalRecords?: number | null
  executedRules?: number | null
  compliantCount?: number | null
  nonCompliantCount?: number | null
  dataGapCount?: number | null
  technicalFailureCount?: number | null
  notApplicableCount?: number | null
  failedRecordCount?: number | null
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

function toNonNegativeInt(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    return null
  }
  return Math.floor(value)
}

function normalizeStatusToken(value?: string | null): string {
  return String(value ?? '').trim().toLowerCase()
}

function countUnitsByStatus(units?: readonly SyncUnit[] | null): {
  limited: number
  failed: number
  succeeded: number
} {
  if (!Array.isArray(units) || units.length === 0) {
    return { limited: 0, failed: 0, succeeded: 0 }
  }
  let limited = 0
  let failed = 0
  let succeeded = 0
  for (const unit of units) {
    const token = normalizeStatusToken(unit?.status)
    if (token === 'source_limited' || token === 'completed_with_source_limitations') {
      limited += 1
    } else if (token === 'failed') {
      failed += 1
    } else if (token === 'succeeded') {
      succeeded += 1
    }
  }
  return { limited, failed, succeeded }
}

/**
 * 解析单个日期单元/接口执行状态（严格区分未知状态与正常状态）。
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
    default:
      return {
        code: token || 'unknown',
        label: raw ? `状态未知（${raw}）` : '状态未知',
        tone: 'neutral',
      }
  }
}

/**
 * 维度 A：同步任务执行状态。
 * 只反映接口与任务执行进度，严禁由此推导病历资料完整性或质控结论。
 */
export function resolveSyncExecutionStatus(input: {
  status?: string | null
  counts?: Record<string, number> | null
  units?: readonly SyncUnit[] | null
  requestFailed?: boolean
  stale?: boolean
}): SyncExecutionStatusView {
  const counts = input.counts && typeof input.counts === 'object' ? input.counts : {}
  const unitTallies = countUnitsByStatus(input.units)
  const unitsTotal = toNonNegativeInt(counts.units_total)
  const unitsCompleted = toNonNegativeInt(counts.units_completed)
  const unitsLimited = Math.max(toNonNegativeInt(counts.units_limited) ?? 0, unitTallies.limited)
  const unitsFailed = Math.max(toNonNegativeInt(counts.units_failed) ?? 0, unitTallies.failed)
  const fetched = toNonNegativeInt(counts.fetched)
  const written = toNonNegativeInt(counts.written)

  const totalText = unitsTotal !== null ? String(unitsTotal) : '未返回'
  const completedText = unitsCompleted !== null ? String(unitsCompleted) : '未返回'
  const writtenText = written !== null ? String(written) : '未返回'

  let progressPercent: number | null = null
  if (unitsTotal !== null && unitsTotal > 0 && unitsCompleted !== null) {
    const executed = Math.min(unitsTotal, unitsCompleted + unitsLimited + unitsFailed)
    progressPercent = Math.round((executed / unitsTotal) * 100)
  }

  let unitSummaryText = `日期单元：${completedText} / ${totalText}；发布行数：${writtenText}`
  const breakdownParts: string[] = []
  if (unitsTotal !== null && unitsCompleted !== null) {
    if (unitsLimited > 0 || unitsFailed > 0) {
      breakdownParts.push(`${unitsCompleted} 个接口/单元执行成功`)
      if (unitsLimited > 0) breakdownParts.push(`${unitsLimited} 个来源受限`)
      if (unitsFailed > 0) breakdownParts.push(`${unitsFailed} 个执行失败`)
      unitSummaryText = `日期单元：${completedText} / ${totalText}（${breakdownParts.join('，')}）；发布行数：${writtenText}`
    } else if (unitsTotal > 0) {
      const pctSuffix =
        progressPercent !== null ? `，接口执行进度 ${progressPercent}%` : ''
      unitSummaryText = `日期单元：${completedText} / ${totalText}（接口/单元执行成功${pctSuffix}）；发布行数：${writtenText}`
    }
  } else if (unitsLimited > 0 || unitsFailed > 0) {
    if (unitsLimited > 0) breakdownParts.push(`${unitsLimited} 个来源受限`)
    if (unitsFailed > 0) breakdownParts.push(`${unitsFailed} 个执行失败`)
    unitSummaryText = `日期单元：${completedText} / ${totalText}（${breakdownParts.join('，')}）；发布行数：${writtenText}`
  }

  const progressText =
    progressPercent !== null
      ? `任务执行进度 ${progressPercent}%（仅表示接口执行进度，不表示数据完整率）`
      : ''

  if (input.requestFailed === true) {
    return {
      code: 'request_failed',
      label: '状态读取失败（未确认）',
      tone: 'warning',
      isConfirmedSuccess: false,
      isStale: true,
      progressPercent: null,
      progressText: '',
      unitSummaryText: '本次接口请求失败，未保留上一次成功状态，请重新刷新核对。',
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

  // 防止存在受限或失败单元时仍展示为纯执行成功。
  const effectiveToken =
    (token === 'succeeded' || token === 'completed') && unitsFailed > 0
      ? 'failed'
      : (token === 'succeeded' || token === 'completed') && unitsLimited > 0
        ? 'completed_with_source_limitations'
        : token

  const base = resolveSyncUnitStatus(effectiveToken || raw)

  // 列表刷新失败时，若上次缓存为成功态，不再以绿色“当前执行成功”展示，避免误导。
  if (input.stale === true && base.code === 'succeeded') {
    return {
      code: 'stale_unconfirmed',
      label: '状态未确认（上次刷新失败）',
      tone: 'neutral',
      isConfirmedSuccess: false,
      isStale: true,
      progressPercent,
      progressText,
      unitSummaryText,
      detailNote: '最新一次刷新请求失败，不保留上一次执行成功作为当前确认状态，请重试刷新。',
      unitsTotal,
      unitsCompleted,
      unitsLimited,
      unitsFailed,
      fetched,
      written,
    }
  }

  let detailNote = '仅反映本次同步任务的接口执行情况，不代表病历资料已完整核验。'
  if (base.code === 'completed_with_source_limitations' || base.code === 'source_limited') {
    detailNote = '本次同步存在来源受限接口，请结合单元详情核查受限原因；不代表全部接口成功。'
  } else if (base.code === 'recovery_required') {
    detailNote = '任务存在待恢复单元，需人工核对后按需重试未完成单元。'
  } else if (base.code === 'failed') {
    detailNote = '任务存在执行失败，请查看失败原因及单元详情。'
  } else if (base.code === 'queued') {
    detailNote = '任务已进入同步队列，尚未开始执行。'
  } else if (base.code === 'running') {
    detailNote = '同步任务正在按配置执行，请等待结束后查看结果。'
  } else if (base.code === 'cancelled') {
    detailNote = '任务已取消，后续单元未继续执行。'
  } else if (base.tone === 'neutral' && base.label.startsWith('状态未知')) {
    detailNote = '服务端返回了未识别的任务状态，已按未知状态保守展示，不视为执行成功。'
  }

  return {
    code: base.code,
    label: base.label,
    tone: base.tone,
    isConfirmedSuccess: base.code === 'succeeded' && input.stale !== true,
    isStale: input.stale === true,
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
 * 严禁由 succeeded、40/40、100%、fetched===written、发布回执、HTTP 200、0 行数据等推导“完整性已核验”或“已发现数据缺口”。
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

  // 1. 仅当正式后端明确给出适用于当前范围且已核验的完整性证明时，才允许展示“完整性已核验”。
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

  // 2. 仅当正式后端明确提供适用于当前范围的缺失证据时，才显示“已发现数据缺口”。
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

  // 3. 权限不足或元数据不可用：标为核验受限，不自动判定实际缺失。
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

  // 4. 单纯存在来源受限证据，但无正式缺口证明时：提示来源受限且完整性尚未核验。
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
        '本次同步存在来源受限接口，且当前接口未提供住院期材料完整性证明；不直接认定齐全，也不自动认定实际缺失。',
    }
  }

  // 5. 默认安全回退：任何执行成功、发布回执存在、抽取写入数一致、0 行数据均保持“完整性尚未核验”。
  const receiptNote = input.publishReceiptPresent
    ? '发布回执存在仅说明发布步骤已记录，不能证明指定住院期间全部临床资料完整。'
    : '当前同步接口未提供可靠的住院期材料完整性证明；执行成功、接口全部执行或行数一致均不能证明病历资料齐全。'

  return {
    code: 'unverified',
    label: '完整性尚未核验',
    compactLabel: '尚未核验',
    tone: 'neutral',
    detail: receiptNote,
  }
}

function buildQcMetricsText(metrics: LinkedQcMetrics): string {
  const parts: string[] = []
  if (metrics.totalRecords !== null) parts.push(`纳入病历 ${metrics.totalRecords} 份`)
  if (metrics.executedRules !== null) parts.push(`已执行规则 ${metrics.executedRules} 项`)
  if (metrics.nonCompliantCount !== null) parts.push(`已发现不合规 ${metrics.nonCompliantCount} 项`)
  if (metrics.dataGapCount !== null) parts.push(`待核实 ${metrics.dataGapCount} 项`)
  if (metrics.technicalFailureCount !== null) parts.push(`技术失败 ${metrics.technicalFailureCount} 项`)
  if (metrics.notApplicableCount !== null) parts.push(`不适用 ${metrics.notApplicableCount} 项`)
  return parts.join(' · ')
}

/**
 * 维度 C：病历质控状态。
 * 独立于同步任务执行状态；独立同步页明确展示“本次同步不联动质控”；
 * 联动质控场景分别统计不合规、待核实（data_gap）、技术失败（technical_failure）与不适用（not_applicable）。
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
    executedRules: toNonNegativeInt(linkedJob?.executedRules),
    compliantCount: toNonNegativeInt(linkedJob?.compliantCount),
    nonCompliantCount: toNonNegativeInt(linkedJob?.nonCompliantCount),
    dataGapCount: toNonNegativeInt(linkedJob?.dataGapCount),
    technicalFailureCount: toNonNegativeInt(linkedJob?.technicalFailureCount),
    notApplicableCount: toNonNegativeInt(linkedJob?.notApplicableCount),
    failedRecordCount: toNonNegativeInt(linkedJob?.failedRecordCount),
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

  const dataGapCount = metrics.dataGapCount ?? 0
  const technicalFailureCount = metrics.technicalFailureCount ?? 0
  const failedRecordCount = metrics.failedRecordCount ?? 0
  const nonCompliantCount = metrics.nonCompliantCount ?? 0

  if (
    jobStatus === 'partial_failed' ||
    execStatus === 'partial_failed' ||
    ((jobStatus === 'completed' || jobStatus === 'succeeded') &&
      (technicalFailureCount > 0 || failedRecordCount > 0))
  ) {
    return {
      code: 'partial_failed',
      label: '部分执行失败',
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
    if (nonCompliantCount > 0) {
      return {
        code: 'results_ready',
        label: '已出结果',
        tone: 'warning',
        detail: '质控任务已出结果并发现不合规项，执行结束不等于全部病历合规。',
        metricsText,
        metrics: hasAnyMetric ? metrics : null,
      }
    }
    const allZeroVerified =
      metrics.dataGapCount === 0 &&
      metrics.technicalFailureCount === 0 &&
      metrics.nonCompliantCount === 0 &&
      (metrics.failedRecordCount === null || metrics.failedRecordCount === 0)
    return {
      code: 'results_ready',
      label: '已出结果',
      tone: allZeroVerified ? 'success' : 'info',
      detail:
        '质控任务已出结果；不适用项已与待核实分别统计，具体结论请以实际质控明细为准。',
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
    execution.fetched === 0 && (execution.code === 'succeeded' || execution.code === 'completed_with_source_limitations')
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
