import { computed, watch, type Ref } from 'vue'
import type {
  ManualSamplePool,
  ManualSamplePoolRecord,
  ManualSamplePoolSyncJob,
  SyncPhase,
} from './types'

export interface CustomerSampleSyncPresentationDependencies {
  syncJobDetail: Ref<ManualSamplePoolSyncJob | undefined>
  dismissedSyncJobId: Ref<string>
  selectedPool: Ref<ManualSamplePool | undefined>
  records: Ref<ManualSamplePoolRecord[]>
  isRecordSyncedForValidation: (record: ManualSamplePoolRecord) => boolean
  isSyncJobRunning: (status?: string) => boolean
}

export function useCustomerSampleSyncPresentation(
  dependencies: CustomerSampleSyncPresentationDependencies,
) {
  const {
    syncJobDetail,
    dismissedSyncJobId,
    selectedPool,
    records,
    isRecordSyncedForValidation,
    isSyncJobRunning,
  } = dependencies
  let syncStatusAutoHideTimer: ReturnType<typeof setTimeout> | null = null

  const syncProgress = computed(() => syncJobDetail.value?.summary?.progress || {})
  const syncPhase = computed(() => String(syncProgress.value.phase || '') as SyncPhase | '')
  const syncPrimaryVisible = computed(
    () =>
      syncProgress.value.primary_visible === true ||
      ['primary_visible', 'detail_sync', 'bundle_refresh', 'completed'].includes(syncPhase.value),
  )
  const syncCustomerStepText = computed(() => {
    const status = String(syncJobDetail.value?.status || '').trim().toLowerCase()
    if (status === 'completed' || status === 'succeeded') return '同步执行成功（资料完整性尚未核验）'
    if (status === 'completed_with_source_limitations') return '执行完成（来源受限，资料完整性尚未核验）'
    if (status === 'source_limited') return '来源受限（资料完整性尚未核验）'
    if (status === 'recovery_required') return '等待恢复'
    if (status === 'failed') return '执行失败，已保留现有病历'
    if (status === 'cancelled' || status === 'canceled') return '已取消'
    if (syncPrimaryVisible.value) return '病历已进入样本池，文书整理中'
    if (status === 'running') return '正在同步病历基本信息'
    if (status === 'queued' || !status) return '排队中，等待同步开始'
    return '状态未知'
  })
  const syncHospitalizationSummary = computed(() => {
    const hospitalization = syncJobDetail.value?.summary?.hospitalization_scope
    if (hospitalization?.scope) {
      const departments = hospitalization.scope.departments || []
      const departmentLabel = departments.length ? departments.join('、') : '全部科室'
      const modeLabel =
        hospitalization.scope.mode === 'active'
          ? '当前在院'
          : hospitalization.scope.mode === 'discharged'
            ? '期间出院'
            : '当前在院 + 期间出院'
      return {
        range: `${modeLabel} · ${departmentLabel}`,
        newCount: Number(hospitalization.new_count || 0),
        existingCount: Number(hospitalization.existing_count || 0),
        failedCount: Number(hospitalization.failed_count || 0),
      }
    }
    const legacy = syncJobDetail.value?.summary?.admission_filter
    if (!legacy?.filter) return null
    const departments = legacy.filter.departments || []
    const departmentLabel = departments.length ? departments.join('、') : '全部科室'
    return {
      range: `${legacy.filter.start_date || '—'} 至 ${legacy.filter.end_date || '—'} · ${departmentLabel}`,
      newCount: Number(legacy.new_count || 0),
      existingCount: Number(legacy.existing_count || 0),
      failedCount: Number(legacy.failed_count || 0),
    }
  })
  const syncRecordProgress = computed(() => {
    const summary = syncJobDetail.value?.summary || {}
    const rawProgress = syncProgress.value.record_progress || summary.record_progress || {}
    const total = Number(
      rawProgress.total ??
        syncProgress.value.eligible_visits ??
        summary.eligible_visits ??
        selectedPool.value?.matched_items ??
        0,
    )
    const fallbackCompleted = records.value.filter((record) =>
      isRecordSyncedForValidation(record),
    ).length
    const completed = Math.min(
      Math.max(0, Number(rawProgress.completed ?? fallbackCompleted ?? 0)),
      Math.max(total, 0),
    )
    const remaining = Math.max(0, Number(rawProgress.remaining ?? Math.max(total - completed, 0)))
    const missingMr = Math.max(0, Number(rawProgress.missing_mr ?? remaining))
    const ready =
      total > 0
        ? Math.min(
            Math.max(
              0,
              Number(
                selectedPool.value?.ready_items ??
                  records.value.filter((record) => record.bundle_status === 'ready').length,
              ),
            ),
            Math.max(total, 0),
          )
        : 0
    const readyHint =
      completed > ready
        ? '有病历已同步，文书仍在整理中。'
        : ready > 0
          ? '文书已可用于质控。'
          : '等待文书整理完成。'
    return {
      total,
      completed,
      remaining,
      missingMr,
      detailOnly: Math.max(0, Number(rawProgress.detail_only ?? 0)),
      ready,
      readyHint,
    }
  })
  const syncResolvedStats = computed(() => {
    const summary = syncJobDetail.value?.summary || {}
    const progress = syncProgress.value
    return {
      matched: Number(progress.matched ?? summary.matched ?? 0),
      ambiguous: Number(progress.ambiguous ?? summary.ambiguous ?? 0),
      unmatched: Number(progress.unmatched ?? summary.unmatched ?? 0),
    }
  })

  function customerFacingSyncError(errorMessage?: string | null): string {
    const rawMessage = String(errorMessage || '').trim()
    if (
      /connection to server|connection refused|timeout|timed out|econn|could not connect|server closed|网络|连接超时/i.test(
        rawMessage,
      )
    ) {
      return '暂时无法连接医院数据源，请确认数据服务可用后重试。'
    }
    if (/permission|denied|not authorized|权限/i.test(rawMessage)) {
      return '当前账号无权读取部分病历资料，请联系管理员检查数据访问权限。'
    }
    if (
      /relation .* does not exist|table .* not found|undefined table|缺少.*表/i.test(rawMessage)
    ) {
      return '医院数据源缺少本次同步所需的病历资料，请联系管理员检查数据配置。'
    }
    return '本次同步未完成，请稍后重试；如持续失败，请联系管理员查看同步日志。'
  }

  const syncResultNotice = computed(() => {
    const job = syncJobDetail.value
    if (!job) return null
    const normalizedStatus = String(job.status || '').toLowerCase()
    const summary = job.summary || {}
    const progress = syncProgress.value
    const totalCandidates = Number(progress.total_candidates ?? 0)
    const eligibleVisits = Number(progress.eligible_visits ?? summary.eligible_visits ?? 0)
    const rowsUpserted = Number(progress.total_rows_upserted ?? summary.total_rows_upserted ?? 0)
    if (normalizedStatus === 'failed') {
      return {
        kind: 'error' as const,
        canRetry: true,
        title: '同步失败',
        description: customerFacingSyncError(job.error_message),
        className: 'border-rose-200 bg-rose-50 text-rose-700',
      }
    }
    if (normalizedStatus === 'completed' && totalCandidates === 0) {
      return {
        kind: 'warning' as const,
        canRetry: true,
        title: '没有找到可同步样本',
        description:
          '当前筛选条件下没有进入同步的样本病历，请检查是否被“仅内涵/仅首批”过滤，或先执行病历匹配。',
        className: 'border-amber-200 bg-amber-50 text-amber-800',
      }
    }
    if (normalizedStatus === 'completed' && eligibleVisits === 0) {
      return {
        kind: 'warning' as const,
        canRetry: true,
        title: '未匹配到可同步病历',
        description:
          '同步任务已结束，但没有找到对应病历。请检查住院号或就诊标识是否正确，并确认医院数据源配置可用。',
        className: 'border-amber-200 bg-amber-50 text-amber-800',
      }
    }
    if (normalizedStatus === 'completed' && rowsUpserted === 0) {
      return {
        kind: 'info' as const,
        canRetry: false,
        title: '同步执行成功（无新增写入）',
        description:
          '本次同步任务已按配置执行结束，未发现新增写入记录；不代表全部住院资料已齐全。',
        className: 'border-slate-200 bg-slate-50 text-slate-700',
      }
    }
    if (
      normalizedStatus === 'completed_with_source_limitations' ||
      normalizedStatus === 'source_limited'
    ) {
      return {
        kind: 'warning' as const,
        canRetry: true,
        title: '执行完成（来源受限）',
        description: '存在来源受限接口，数据完整性尚未核验，请结合实际质控任务核对。',
        className: 'border-amber-200 bg-amber-50 text-amber-800',
      }
    }
    return null
  })

  const showSyncStatusBar = computed(() => {
    const job = syncJobDetail.value
    if (!job) return false
    return String(job.id) !== dismissedSyncJobId.value
  })

  const syncStatusBar = computed(() => {
    const job = syncJobDetail.value
    const normalizedStatus = String(job?.status || '').toLowerCase()
    const progressSummary = `病历 ${syncRecordProgress.value.completed}/${syncRecordProgress.value.total} · 文书就绪 ${syncRecordProgress.value.ready} · 表 ${syncProgress.value.processed_tables ?? 0}/${syncProgress.value.total_tables ?? 0}`

    if (normalizedStatus === 'failed') {
      return {
        title: '执行失败',
        summary: customerFacingSyncError(job?.error_message),
        description: '数据完整性：尚未核验；本次同步不联动质控。',
        className: 'border-rose-200 bg-rose-50/70 text-rose-700',
        dotClassName: 'bg-rose-500',
        canRetry: true,
        canDismiss: true,
      }
    }
    if (
      normalizedStatus === 'completed_with_source_limitations' ||
      normalizedStatus === 'source_limited'
    ) {
      const notice = syncResultNotice.value
      return {
        title: notice?.title || '执行完成（来源受限）',
        summary: notice?.description || progressSummary,
        description: `${progressSummary} · 数据完整性：来源受限，尚未核验`,
        className: 'border-amber-200 bg-amber-50/70 text-amber-800',
        dotClassName: 'bg-amber-500',
        canRetry: true,
        canDismiss: true,
      }
    }
    if (normalizedStatus === 'recovery_required') {
      return {
        title: '等待恢复',
        summary: progressSummary,
        description: '存在未完成同步单元，数据完整性：尚未核验。',
        className: 'border-amber-200 bg-amber-50/70 text-amber-800',
        dotClassName: 'bg-amber-500',
        canRetry: true,
        canDismiss: true,
      }
    }
    if (normalizedStatus === 'completed' || normalizedStatus === 'succeeded') {
      const notice = syncResultNotice.value
      // 使用显式结构化字段决定警示态与重试能力，不依赖标题文案匹配。
      const isWarningNotice = notice?.kind === 'warning' || notice?.kind === 'error'
      const isNeutralInfoNotice = notice?.kind === 'info'
      return {
        title: notice?.title || '同步执行成功',
        summary: notice?.description || progressSummary,
        description: notice
          ? `${progressSummary} · 数据完整性：尚未核验`
          : '执行成功不代表全部住院资料已经齐全（数据完整性：尚未核验）。',
        className: isWarningNotice
          ? 'border-amber-200 bg-amber-50/70 text-amber-800'
          : isNeutralInfoNotice
            ? 'border-slate-200 bg-slate-50 text-slate-700'
            : 'border-emerald-200 bg-emerald-50/60 text-emerald-700',
        dotClassName: isWarningNotice
          ? 'bg-amber-500'
          : isNeutralInfoNotice
            ? 'bg-slate-400'
            : 'bg-emerald-500',
        canRetry: Boolean(notice?.canRetry),
        canDismiss: true,
      }
    }
    if (normalizedStatus && !['queued', 'running'].includes(normalizedStatus)) {
      return {
        title: normalizedStatus === 'cancelled' || normalizedStatus === 'canceled' ? '已取消' : '状态未知',
        summary: progressSummary,
        description: '数据完整性：尚未核验；未将未知状态视为执行成功。',
        className: 'border-slate-200 bg-slate-50 text-slate-700',
        dotClassName: 'bg-slate-400',
        canRetry: false,
        canDismiss: true,
      }
    }
    return {
      title: syncCustomerStepText.value,
      summary: progressSummary,
      description: syncPrimaryVisible.value
        ? '可先查看病历，文书将在后台继续整理。'
        : '正在准备病例基本信息。',
      className: 'border-blue-200 bg-blue-50/60 text-[#0057b8]',
      dotClassName: normalizedStatus === 'running' ? 'bg-blue-500 animate-pulse' : 'bg-amber-500',
      canRetry: false,
      canDismiss: false,
    }
  })

  watch(
    () => [String(syncJobDetail.value?.id || ''), String(syncJobDetail.value?.status || '')],
    ([jobId, status], [previousJobId]) => {
      if (syncStatusAutoHideTimer) {
        clearTimeout(syncStatusAutoHideTimer)
        syncStatusAutoHideTimer = null
      }
      if (!jobId) return
      if (jobId !== previousJobId || isSyncJobRunning(status)) {
        dismissedSyncJobId.value = ''
      }
      if (status.toLowerCase() === 'completed' && !syncResultNotice.value) {
        syncStatusAutoHideTimer = setTimeout(() => {
          if (String(syncJobDetail.value?.id || '') === jobId) {
            dismissedSyncJobId.value = jobId
          }
          syncStatusAutoHideTimer = null
        }, 6000)
      }
    },
  )

  function stopSyncStatusAutoHideTimer() {
    if (!syncStatusAutoHideTimer) return
    clearTimeout(syncStatusAutoHideTimer)
    syncStatusAutoHideTimer = null
  }

  return {
    syncProgress,
    syncCustomerStepText,
    syncHospitalizationSummary,
    syncRecordProgress,
    syncResolvedStats,
    customerFacingSyncError,
    syncResultNotice,
    showSyncStatusBar,
    syncStatusBar,
    stopSyncStatusAutoHideTimer,
  }
}
