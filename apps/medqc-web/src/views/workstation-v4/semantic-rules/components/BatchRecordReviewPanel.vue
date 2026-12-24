<template>
  <section class="record-review mq-card" data-testid="batch-record-review">
    <header class="record-review__head">
      <div>
        <h3 class="record-review__title">按病历查看结果</h3>
        <p v-if="confirmedOnly" class="record-review__desc">
          共 {{ records.length }} 份病历，其中 {{ issueRecordCount }} 份发现确定问题；可切换“全部”查看任一病例的本轮结果。
        </p>
        <p v-else class="record-review__desc">
          共 {{ records.length }} 份病历，{{ issueRecordCount }} 份发现问题；问题多的病历排在前面。
        </p>
      </div>
    </header>

    <div class="record-review__body">
      <aside class="record-review__list mq-inset">
        <input
          v-model="keyword"
          class="mq-input record-review__search"
          placeholder="搜索住院号、科室或病历序号"
          data-testid="record-review-search"
        />
        <div class="mq-segmented mq-segmented--sm record-review__scope">
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': scope === 'issues' }"
            data-testid="record-review-scope-issues"
            @click="scope = 'issues'"
          >
            有问题 {{ issueRecordCount }}
          </button>
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': scope === 'all' }"
            data-testid="record-review-scope-all"
            @click="scope = 'all'"
          >
            全部 {{ records.length }}
          </button>
        </div>
        <div class="record-review__records">
          <button
            v-for="record in visibleRecords"
            :key="record.key"
            type="button"
            class="record-review__record"
            :class="{ 'is-active': record.key === selectedRecord?.key }"
            :data-testid="`record-review-record-${record.sequence}`"
            :data-record-ref="record.key"
            @click="selectRecord(record.key)"
          >
            <span class="record-review__record-title">
              {{ record.title
              }}<template v-if="record.department"> · {{ record.department }}</template>
            </span>
            <span class="record-review__record-meta">{{ recordMeta(record) }}</span>
            <span class="record-review__record-counts">
              <span :class="{ 'is-danger': record.counts.non_compliant > 0 }"
                >问题 {{ record.counts.non_compliant }}</span
              >
              <span v-if="!confirmedOnly && record.counts.data_gap > 0" class="is-warning"
                >数据不足 {{ record.counts.data_gap }}</span
              >
              <span v-if="!confirmedOnly && record.counts.manual_review > 0" class="is-info"
                >人工复核 {{ record.counts.manual_review }}</span
              >
              <span v-if="!confirmedOnly && record.counts.evaluation_pending > 0" class="is-info"
                >未到期 {{ record.counts.evaluation_pending }}</span
              >
              <span v-if="!confirmedOnly && record.counts.technical_error > 0" class="is-danger"
                >技术异常 {{ record.counts.technical_error }}</span
              >
              <span v-if="!hideIncompleteDiagnostics && record.failedCount > 0" class="is-warning"
                >未完成 {{ record.failedCount }}</span
              >
            </span>
          </button>
          <p v-if="!visibleRecords.length" class="record-review__empty">{{ confirmedOnly ? (records.length === 0 ? '本次未发现已确认的质控问题' : '当前筛选下没有可展示的病历，可切换“全部”查看') : '没有符合条件的病历' }}</p>
        </div>
      </aside>

      <div v-if="selectedRecord" class="record-review__detail">
        <div class="record-review__detail-head">
          <div>
            <h4>
              {{ selectedRecord.title
              }}<template v-if="selectedRecord.department">
                · {{ selectedRecord.department }}
              </template>
            </h4>
            <p>{{ recordDetailMeta(selectedRecord) }}</p>
          </div>
          <button
            v-if="enableRecordComparison"
            type="button"
            class="record-review__compare-btn"
            data-testid="record-review-open-compare"
            @click="emit('open-compare', selectedRecord.key)"
          >
            病历原文对照
          </button>
        </div>

        <section
          v-if="activeRecordLoading"
          class="record-review__job-summary mq-soft"
          data-testid="record-review-job-record-loading"
          role="status"
        >
          正在读取本轮任务的单病历结果…
        </section>
        <section
          v-else-if="activeRecordError && !confirmedOnly"
          class="record-review__job-summary record-review__job-summary--error mq-soft"
          data-testid="record-review-job-record-error"
          role="alert"
        >
          {{ activeRecordError }}
        </section>
        <section
          v-else-if="matchedActiveRecordResult && !hideIncompleteDiagnostics"
          class="record-review__job-summary mq-soft"
          :class="activeRecordStatusBadge.cardClass"
          data-testid="record-review-job-record-summary"
          :data-job-id="matchedActiveRecordResult.job_id"
          :data-record-ref="matchedActiveRecordResult.record_ref"
        >
          <div class="record-review__job-summary-head">
            <span
              class="mq-status"
              :class="activeRecordStatusBadge.statusClass"
              data-testid="record-review-completeness-badge"
            >
              {{ activeRecordStatusBadge.label }}
            </span>
            <span class="record-review__job-summary-ref">
              本轮任务 <code class="mq-mono">{{ matchedActiveRecordResult.job_id }}</code>
            </span>
          </div>
          <p class="record-review__job-summary-counts" data-testid="record-review-job-record-counts">
            <span>已保存 {{ activeSavedCount }}/{{ activeExpectedCount }} 项</span>
            <span v-if="activeExecutableCount !== null">
              正式启用 {{ activeExecutableCount }}<template v-if="activeExecutionRuleCount !== null">/{{ activeExecutionRuleCount }}</template> 项
            </span>
            <span v-if="activePausedCount !== null && activePausedCount > 0">
              暂停占位 {{ activePausedCount }} 项
            </span>
            <span v-if="!hideIncompleteDiagnostics">未完成 {{ activeFailedCount }} 项</span>
            <span v-if="activeConfirmedIssueCount !== null">
              确定问题 {{ activeConfirmedIssueCount }} 条
            </span>
          </p>
          <div
            v-if="!confirmedOnly && activeFailedRules.length"
            class="record-review__failed-rules"
            data-testid="record-review-failed-rules"
          >
            <strong>未完成规则（{{ activeFailedRules.length }} 项）</strong>
            <ul>
              <li v-for="(failure, index) in activeFailedRules" :key="`${failure.rule_id}-${index}`">
                <code class="mq-mono">{{ failure.rule_id }}</code>
                <span>{{ failedRuleReasonLabel(failure) }}</span>
                <code v-if="failure.reason_code" class="mq-mono">{{ failure.reason_code }}</code>
                <p
                  v-if="failureFindingsText(failure)"
                  class="record-review__failed-rule-findings"
                  data-testid="record-review-failed-rule-findings"
                >
                  {{ failureFindingsText(failure) }}
                </p>
              </li>
            </ul>
          </div>
        </section>

        <section
          v-if="!confirmedOnly && activeCoverageInfo"
          class="record-review__job-summary mq-soft"
          :class="{ 'record-review__job-summary--partial': activeCoverageInfo.gradeWithheld }"
          data-testid="record-review-coverage-banner"
        >
          <strong v-if="activeCoverageInfo.gradeWithheld || activeCoverageInfo.source === 'backend'">{{
            activeCoverageInfo.scoreDisplay
          }}</strong>
          <span>{{ activeCoverageInfo.coverageSummary }}</span>
        </section>

        <template v-if="confirmedOnly && activeRecordLoading" />
        <p
          v-else-if="showRestrictedUnavailableNotice"
          class="record-review__empty"
          data-testid="record-review-unavailable-notice"
          role="status"
        >
          本次结果暂不可查看
        </p>
        <template v-else>
          <div class="mq-segmented record-review__status-tabs" role="tablist">
            <button
              v-for="status in statusTabs"
              :key="status"
              type="button"
              role="tab"
              class="mq-segmented__item"
              :class="{ 'is-active': activeStatus === status }"
              :aria-selected="activeStatus === status"
              :data-testid="`record-review-tab-${status}`"
              @click="activeStatus = status"
            >
              {{ REVIEW_STATUS_LABELS[status] }} {{ effectiveCounts[status] }}
            </button>
          </div>

          <template v-if="chapterGroups.length">
            <section
              v-for="group in chapterGroups"
              :key="group.chapter"
              class="record-review__chapter"
            >
              <div class="record-review__chapter-title">
                {{ group.chapter }} · {{ group.items.length }} 条
              </div>
              <article
                v-for="item in group.items"
                :key="item.key"
                class="record-review__item mq-inset"
                :class="{ 'is-expanded': expandedKeys.has(item.key) }"
              >
                <button
                  type="button"
                  class="record-review__item-head"
                  :aria-expanded="expandedKeys.has(item.key)"
                  @click="toggleItem(item.key)"
                >
                  <span class="record-review__item-title">{{ item.title }}</span>
                  <span class="mq-status" :class="statusClass(item.status)">{{
                    item.businessReasonSummary || STATUS_PILL_LABELS[item.status]
                  }}</span>
                </button>
                <p
                  v-if="item.dedupNote"
                  class="record-review__item-summary"
                  data-testid="record-review-dedup-note"
                >
                  {{ item.dedupNote }}
                </p>
                <p
                  v-else-if="item.dedupEvidenceNote"
                  class="record-review__item-summary"
                  data-testid="record-review-dedup-evidence-note"
                >
                  {{ item.dedupEvidenceNote }}
                </p>
                <p v-if="item.summary" class="record-review__item-summary">
                  {{ item.summary }}
                </p>
                <div v-if="expandedKeys.has(item.key)" class="record-review__item-detail">
                  <div v-if="item.evidence.length" class="record-review__evidence mq-soft">
                    <span class="record-review__label">依据</span>
                    <div
                      v-for="evidence in item.evidence"
                      :key="evidence.key"
                      class="record-review__evidence-row"
                    >
                      <strong>{{ evidence.source }}</strong>
                      <span v-if="evidence.time">{{ evidence.time }}</span>
                      <q v-if="evidence.quote">{{ evidence.quote }}</q>
                    </div>
                  </div>
                  <p v-if="item.suggestion" class="record-review__suggestion">
                    <span class="record-review__label">修改建议</span>
                    {{ item.suggestion }}
                  </p>
                  <span class="record-review__rule-code mq-mono">{{ item.ruleCode }}</span>
                </div>
                <button type="button" class="record-review__toggle" @click="toggleItem(item.key)">
                  {{ expandedKeys.has(item.key) ? '收起' : '查看依据和建议' }}
                </button>
              </article>
            </section>
          </template>
          <p v-else class="record-review__empty">
            <template v-if="confirmedOnly && activeStatus === 'non_compliant' && matchedActiveRecordResult && showAuthorizedIncompleteCounts">
              该病例本轮已保存 {{ activeSavedCount }} 项结果<template v-if="activeExecutableCount !== null">（正式启用 {{ activeExecutableCount }} 项）</template>，本次未发现已确认的质控问题。
            </template>
            <template v-else-if="confirmedOnly && activeStatus === 'non_compliant'">
              本次未发现已确认的质控问题。
            </template>
            <template v-else>
              这份病历没有“{{ REVIEW_STATUS_LABELS[activeStatus] }}”类结果。
            </template>
          </p>
        </template>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type {
  BatchJobRecordResultFailedRule,
  BatchJobRecordResultPayload,
} from '@/services/sichuan-rule-workspace-service'
import {
  evaluateCaseCoverageSummary,
  type AuthoritativeCaseCoverage,
  type AuthoritativeDedupContext,
  type AuthoritativeDedupEvidenceNote,
  type AuthoritativeSuppressedDeduction,
  type SevenStateCode,
  type SevenStateInput,
} from '@/domain/customer-qc/sevenStateProjection'
import {
  emptyReviewCounts,
  enrichReviewItemWithSevenState,
  groupByChapter,
  REVIEW_STATUS_LABELS,
  REVIEW_STATUS_ORDER,
  REVIEW_STATUS_TONES,
  type ReviewItem,
  type ReviewRecord,
  type ReviewStatusKey,
} from '@/views/workstation-v4/semantic-rules/batchRecordReviewModel'

type LoadedBatchRecordResult = BatchJobRecordResultPayload & {
  reviewItems: ReviewItem[]
}

const props = defineProps<{
  records: ReviewRecord[]
  jobId?: string
  activeRecordResult?: LoadedBatchRecordResult | null
  activeRecordLoading?: boolean
  activeRecordError?: string
  confirmedOnly?: boolean
  showAuthorizedIncompleteCounts?: boolean
  enableRecordComparison?: boolean
}>()

const hideIncompleteDiagnostics = computed(() =>
  Boolean(props.confirmedOnly && !props.showAuthorizedIncompleteCounts),
)
const hasJobScope = computed(() => Boolean(String(props.jobId || '').trim()))

const emit = defineEmits<{
  (event: 'select-record', recordKey: string): void
  (event: 'open-compare', recordKey: string): void
}>()

const STATUS_PILL_LABELS: Record<ReviewStatusKey, string> = {
  ...REVIEW_STATUS_LABELS,
  non_compliant: '确定问题',
}

const FAILED_CATEGORY_LABELS: Record<string, string> = {
  execution_contract: '任务冻结合同不满足',
  execution_timeout: '规则执行超时',
  model_timeout: '模型请求超时',
  model_connection: '模型连接失败',
  model_rate_limit: '模型服务限流',
  model_unavailable: '模型服务暂不可用',
  model_request: '模型请求被拒绝',
  model_configuration: '模型配置不可用',
  model_output: '模型响应不符合合同',
  privacy_guard: '隐私保护检查未通过',
  model_context: '模型输入超出上下文限制',
  material: '病历资料准备失败',
}

const keyword = ref('')
const scope = ref<'issues' | 'all'>('issues')
const selectedKey = ref('')
const activeStatus = ref<ReviewStatusKey>('non_compliant')
const expandedKeys = ref(new Set<string>())

const issueRecordCount = computed(
  () => props.records.filter((record) => record.counts.non_compliant > 0).length,
)

const visibleRecords = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  return props.records.filter((record) => {
    if (
      scope.value === 'issues' &&
      record.counts.non_compliant === 0 &&
      issueRecordCount.value > 0
    ) {
      return false
    }
    if (!text) return true
    return [record.title, record.department, record.inpatientNo, String(record.sequence)].some(
      (value) => value.toLowerCase().includes(text),
    )
  })
})

const selectedRecord = computed(
  () =>
    props.records.find((record) => record.key === selectedKey.value) ||
    visibleRecords.value[0] ||
    props.records[0] ||
    null,
)

const matchedActiveRecordResult = computed<LoadedBatchRecordResult | null>(() => {
  const result = props.activeRecordResult
  const record = selectedRecord.value
  if (!result || !record) return null
  if (result.record_ref !== record.key) return null
  if (props.jobId && result.job_id !== props.jobId) return null
  return result
})

const effectiveItems = computed<ReviewItem[]>(() => {
  if (matchedActiveRecordResult.value) {
    const result = matchedActiveRecordResult.value as unknown as Record<string, unknown>
    const rawItems = Array.isArray(matchedActiveRecordResult.value.items)
      ? (matchedActiveRecordResult.value.items as unknown as SevenStateInput[])
      : []
    const authDedup: AuthoritativeDedupContext | null =
      Array.isArray(result.suppressed_deductions) ||
      Boolean(result.dedup_links && typeof result.dedup_links === 'object')
        ? {
            suppressed_deductions: Array.isArray(result.suppressed_deductions)
              ? (result.suppressed_deductions as AuthoritativeSuppressedDeduction[])
              : undefined,
            dedup_links:
              result.dedup_links && typeof result.dedup_links === 'object'
                ? (result.dedup_links as Record<string, AuthoritativeSuppressedDeduction>)
                : undefined,
            dedup_evidence_notes:
              result.dedup_evidence_notes && typeof result.dedup_evidence_notes === 'object'
                ? (result.dedup_evidence_notes as Record<string, AuthoritativeDedupEvidenceNote>)
                : undefined,
          }
        : null
    const rawByRule = new Map<string, SevenStateInput>()
    for (const raw of rawItems) {
      const code = String(raw.rule_id || raw.rule_code || '')
        .trim()
        .toUpperCase()
      if (code && !rawByRule.has(code)) rawByRule.set(code, raw)
    }
    return matchedActiveRecordResult.value.reviewItems.map((item) => {
      const code = String(item.ruleCode || '')
        .trim()
        .toUpperCase()
      const matchedRaw = code ? rawByRule.get(code) : undefined
      return matchedRaw ? enrichReviewItemWithSevenState(item, matchedRaw, rawItems, authDedup) : item
    })
  }
  return selectedRecord.value?.items || []
})

const activeCoverageInfo = computed(() => {
  const result = matchedActiveRecordResult.value as unknown as Record<string, unknown> | null
  if (result) {
    const rawItems = Array.isArray(result.items)
      ? (result.items as unknown as SevenStateInput[])
      : []
    const authoritative: AuthoritativeCaseCoverage = {
      score: typeof result.score === 'number' ? result.score : null,
      grade: typeof result.grade === 'string' ? result.grade : null,
      grade_withheld:
        typeof result.grade_withheld === 'boolean' ? result.grade_withheld : undefined,
      grade_withheld_reasons: Array.isArray(result.grade_withheld_reasons)
        ? (result.grade_withheld_reasons as string[])
        : undefined,
      grade_display: typeof result.grade_display === 'string' ? result.grade_display : undefined,
      score_display: typeof result.score_display === 'string' ? result.score_display : undefined,
      evaluable_coverage:
        typeof result.evaluable_coverage === 'number' ? result.evaluable_coverage : undefined,
      evaluable_coverage_pct:
        typeof result.evaluable_coverage_pct === 'number'
          ? result.evaluable_coverage_pct
          : undefined,
      evaluable_numerator:
        typeof result.evaluable_numerator === 'number' ? result.evaluable_numerator : undefined,
      evaluable_denominator:
        typeof result.evaluable_denominator === 'number' ? result.evaluable_denominator : undefined,
      coverage_summary:
        typeof result.coverage_summary === 'string' ? result.coverage_summary : undefined,
      seven_state_counts:
        result.seven_state_counts && typeof result.seven_state_counts === 'object'
          ? (result.seven_state_counts as Partial<Record<SevenStateCode, number>>)
          : undefined,
      critical_rule_config_status:
        typeof result.critical_rule_config_status === 'string'
          ? result.critical_rule_config_status
          : undefined,
      critical_rule_config_gap:
        typeof result.critical_rule_config_gap === 'string'
          ? result.critical_rule_config_gap
          : undefined,
      unevaluated_critical_rule_ids: Array.isArray(result.unevaluated_critical_rule_ids)
        ? (result.unevaluated_critical_rule_ids as string[])
        : undefined,
      expected_rule_count:
        typeof result.expected_rule_count === 'number' ? result.expected_rule_count : undefined,
      missing_rule_ids: Array.isArray(result.missing_rule_ids)
        ? (result.missing_rule_ids as string[])
        : undefined,
      failed_rule_ids: Array.isArray(result.failed_rule_ids)
        ? (result.failed_rule_ids as string[])
        : undefined,
      formal_included_count:
        typeof result.formal_included_count === 'number' ? result.formal_included_count : undefined,
      missing_result_count:
        typeof result.missing_result_count === 'number' ? result.missing_result_count : undefined,
      missing_result_rule_ids: Array.isArray(result.missing_result_rule_ids)
        ? (result.missing_result_rule_ids as string[])
        : undefined,
      evaluation_scope_status:
        typeof result.evaluation_scope_status === 'string'
          ? result.evaluation_scope_status
          : undefined,
    }
    const hasBackendAuth =
      typeof authoritative.grade_withheld === 'boolean' ||
      Boolean(authoritative.score_display) ||
      Boolean(authoritative.coverage_summary) ||
      Array.isArray(authoritative.unevaluated_critical_rule_ids)
    if (rawItems.length || hasBackendAuth) {
      return evaluateCaseCoverageSummary(rawItems, authoritative)
    }
  }
  return selectedRecord.value?.coverageSummary || null
})

const effectiveCounts = computed<Record<ReviewStatusKey, number>>(() => {
  if (!matchedActiveRecordResult.value) {
    return selectedRecord.value?.counts || emptyReviewCounts()
  }
  const counts = emptyReviewCounts()
  for (const item of effectiveItems.value) counts[item.status] += 1
  return counts
})

function finiteCount(value: unknown): number | null {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null
  const num = Number(value)
  return Number.isFinite(num) && num >= 0 ? Math.trunc(num) : null
}

const activeSavedCount = computed(() => {
  const r = matchedActiveRecordResult.value
  return finiteCount(r?.result_rule_count) ?? finiteCount(r?.completed_rule_count) ?? effectiveItems.value.length
})
const activeExpectedCount = computed(() => {
  const r = matchedActiveRecordResult.value
  return finiteCount(r?.expected_rule_count) ?? activeSavedCount.value + activeFailedCount.value
})
const activeExecutableCount = computed(() => finiteCount(matchedActiveRecordResult.value?.executable_result_count))
const activeExecutionRuleCount = computed(() => finiteCount(matchedActiveRecordResult.value?.execution_rule_count))
const activePausedCount = computed(() => finiteCount(matchedActiveRecordResult.value?.paused_placeholder_count))
const activeConfirmedIssueCount = computed(() => finiteCount(matchedActiveRecordResult.value?.confirmed_issue_count))
const activeFailedRules = computed<BatchJobRecordResultFailedRule[]>(() => {
  const r = matchedActiveRecordResult.value
  if (!r) return []
  if (Array.isArray(r.failed_rules) && r.failed_rules.length > 0) return r.failed_rules
  return (r.failed_rule_ids || []).map((rule_id) => ({ rule_id }))
})
const activeFailedCount = computed(() => {
  const r = matchedActiveRecordResult.value
  return finiteCount(r?.failed_rule_count) ?? activeFailedRules.value.length
})

const activeResultHasBlockingFailure = computed(() => {
  const r = matchedActiveRecordResult.value
  if (!r) return false
  const state = String(r.state || '').trim().toLowerCase()
  const execStatus = String(r.execution_status || '').trim().toLowerCase()
  const hasConflict = Array.isArray(r.conflicting_rule_ids) && r.conflicting_rule_ids.length > 0
  return (
    state === 'technical_error' ||
    hasConflict ||
    execStatus === 'failed' ||
    activeExecutableCount.value === 0 ||
    !r.is_complete ||
    activeFailedCount.value > 0
  )
})

const selectedRecordHasFailures = computed(() => (selectedRecord.value?.failedCount || 0) > 0)

const showRestrictedUnavailableNotice = computed(() => {
  if (!props.confirmedOnly || props.activeRecordLoading) return false
  if (props.activeRecordError) return true
  if (matchedActiveRecordResult.value) {
    return activeResultHasBlockingFailure.value && effectiveCounts.value.non_compliant === 0
  }
  if (hasJobScope.value) return true
  return selectedRecordHasFailures.value && effectiveCounts.value.non_compliant === 0
})
const activeRecordStatusBadge = computed(() => {
  const r = matchedActiveRecordResult.value
  if (!r) {
    return {
      label: '状态待返回',
      statusClass: '',
      cardClass: '',
    }
  }
  const state = String(r.state || '').trim().toLowerCase()
  const reasonCode = String(r.reason_code || '').trim().toLowerCase()
  const failureStage = String(r.failure_stage || '').trim().toLowerCase()
  const execStatus = String(r.execution_status || '').trim().toLowerCase()
  const hasConflict = Array.isArray(r.conflicting_rule_ids) && r.conflicting_rule_ids.length > 0
  if (state === 'technical_error' && failureStage === 'material_capture') {
    return {
      label: '资料准备失败',
      statusClass: 'mq-status--danger',
      cardClass: 'record-review__job-summary--failed',
    }
  }
  if (
    state === 'technical_error' &&
    (reasonCode === 'saved_record_scope_invalid' || reasonCode === 'saved_record_scope_mismatch')
  ) {
    return {
      label: '无法核验本轮规则范围',
      statusClass: 'mq-status--danger',
      cardClass: 'record-review__job-summary--failed',
    }
  }
  if (state === 'technical_error' || hasConflict) {
    return {
      label: '结果异常，待核验',
      statusClass: 'mq-status--danger',
      cardClass: 'record-review__job-summary--failed',
    }
  }
  if (r.is_complete) {
    return {
      label: '结果齐全',
      statusClass: 'mq-status--success',
      cardClass: 'record-review__job-summary--complete',
    }
  }
  if (execStatus === 'failed' || activeExecutableCount.value === 0) {
    return {
      label: '未形成有效结果',
      statusClass: 'mq-status--danger',
      cardClass: 'record-review__job-summary--failed',
    }
  }
  return {
    label: '部分完成',
    statusClass: 'mq-status--warning',
    cardClass: 'record-review__job-summary--partial',
  }
})

function failedRuleReasonLabel(failure: BatchJobRecordResultFailedRule): string {
  if (
    failure.error_category &&
    Object.prototype.hasOwnProperty.call(FAILED_CATEGORY_LABELS, failure.error_category)
  ) {
    return FAILED_CATEGORY_LABELS[failure.error_category]
  }
  if (failure.reason_code === 'model_transport_error') return '模型请求失败'
  if (failure.reason_code === 'model_invalid_output') return '模型响应不符合合同'
  if (failure.reason_code === 'source_query_error') return '数据源读取失败'
  return '执行未完成，未形成质控结论'
}

function failureFindingsText(failure: BatchJobRecordResultFailedRule): string {
  return typeof failure.findings === 'string' ? failure.findings.trim() : ''
}

// 七态各自独立分栏；暂停占位和 AI 建议项仅有记录时展示。
const statusTabs = computed(() =>
  REVIEW_STATUS_ORDER.filter((status) =>
    props.confirmedOnly
      ? status === 'non_compliant'
      : ![
          'evaluation_pending',
          'technical_error',
          'paused',
          'ai_suggested_non_compliant',
          'ai_suggested_compliant',
        ].includes(status) || effectiveCounts.value[status] > 0,
  ),
)

const chapterGroups = computed(() =>
  groupByChapter(effectiveItems.value.filter((item) => item.status === activeStatus.value)),
)

function defaultStatus(counts: Record<ReviewStatusKey, number>): ReviewStatusKey {
  if (props.confirmedOnly) return 'non_compliant'
  return REVIEW_STATUS_ORDER.find((status) => counts[status] > 0) || 'non_compliant'
}

watch(
  () => selectedRecord.value?.key,
  (recordKey) => {
    if (recordKey && !matchedActiveRecordResult.value) {
      emit('select-record', recordKey)
    }
  },
  { immediate: true },
)

watch(
  () => [selectedRecord.value?.key, matchedActiveRecordResult.value?.record_ref, props.confirmedOnly] as const,
  () => {
    activeStatus.value = defaultStatus(effectiveCounts.value)
    expandedKeys.value = new Set()
  },
  { immediate: true },
)

function selectRecord(key: string) {
  if (selectedRecord.value?.key === key) {
    if (props.activeRecordError && !matchedActiveRecordResult.value) {
      emit('select-record', key)
    }
    return
  }
  selectedKey.value = key
}

function toggleItem(key: string) {
  const next = new Set(expandedKeys.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expandedKeys.value = next
}

function statusClass(status: ReviewStatusKey) {
  const tone = REVIEW_STATUS_TONES[status]
  return tone === 'neutral' ? '' : `mq-status--${tone}`
}

function recordMeta(record: ReviewRecord) {
  return (
    [
      record.inpatientNo ? `住院号 ${record.inpatientNo}` : '',
      record.dischargeDate ? `${record.dischargeDate.slice(5)} 出院` : '',
    ]
      .filter(Boolean)
      .join(' · ') || '病历标识暂不可用'
  )
}

function recordDetailMeta(record: ReviewRecord) {
  return (
    [
      record.inpatientNo ? `住院号 ${record.inpatientNo}` : '',
      record.admissionDate ? `${record.admissionDate} 入院` : '',
      record.dischargeDate ? `${record.dischargeDate} 出院` : '',
      record.doctor ? `主治 ${record.doctor}` : '',
    ]
      .filter(Boolean)
      .join(' · ') || '病历标识暂不可用，可按序号与任务病历清单对应'
  )
}
</script>

<style scoped src="./styles/batch-record-review.css"></style>
