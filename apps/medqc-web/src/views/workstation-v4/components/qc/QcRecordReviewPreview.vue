<template>
  <aside
    class="qc-review-preview"
    aria-label="复核预览"
    data-testid="qc-review-preview"
  >
    <header class="preview-heading">
      <div class="preview-heading-main">
        <div class="preview-heading-title">
          <ClipboardCheck
            :size="17"
            class="preview-heading-icon"
            aria-hidden="true"
          />
          <h2>复核预览</h2>
        </div>
        <div
          v-if="row && ready && !loading && !loadError"
          class="preview-primary-action"
        >
          <button
            type="button"
            class="full-result-button"
            @click="openFull()"
          >
            <span class="full-result-label">
              <FileText
                :size="14"
                aria-hidden="true"
              />
              查看完整质控结果
            </span>
            <ArrowRight
              :size="14"
              aria-hidden="true"
            />
          </button>
        </div>
      </div>
      <div
        v-if="row && ready && !loading && !loadError && loadedResult && !confirmedResultsOnly"
        class="preview-heading-actions"
      >
        <QcDiagnosticExport
          :items="loadedResult.items"
          :context="diagnosticContext"
        />
      </div>
    </header>
    <div
      v-if="!row"
      class="preview-state"
    >
      请选择左侧病历，查看最近一次质控结果
    </div>
    <template v-else>
      <section
        class="patient-context"
        aria-label="当前患者"
      >
        <h3>
          <img
            class="patient-avatar"
            :src="patientAvatarSrc(row)"
            alt=""
          >{{
            row.patientName || '患者信息待接入'
          }}
        </h3>
        <dl>
          <div>
            <dt>住院号</dt>
            <dd>{{ row.visitId || '—' }}</dd>
          </div>
          <div>
            <dt>科室</dt>
            <dd>{{ row.department || '—' }}</dd>
          </div>
          <div>
            <dt>{{ carePhase === 'discharged' ? '出院时间' : '入院时间' }}</dt>
            <dd>
              {{ (carePhase === 'discharged' ? row.dischargeTime : row.admissionTime) || '—' }}
            </dd>
          </div>
          <div>
            <dt>最近质控</dt>
            <dd>{{ row.latestQcTime || '—' }}</dd>
          </div>
        </dl>
      </section>
      <div
        v-if="loading"
        class="preview-state"
      >
        <HospitalLoading
          compact
          delayed
          label="正在读取质控结果"
        />
      </div>
      <div
        v-else-if="loadError"
        class="preview-state"
        role="alert"
      >
        <p>{{ confirmedResultsOnly ? '本次结果暂不可查看' : loadError }}</p>
        <button
          v-if="previousRequest"
          type="button"
          class="mq-btn"
          @click="emit('open-full', row.recordKey, previousRequest)"
        >
          {{ previousRequest.anchorJobId ? '查看上一次有效结果' : '查找可查看的历史结果' }}
        </button>
        <button
          v-else
          type="button"
          class="text-button"
          @click="loadResult"
        >
          <RotateCcw :size="14" />重试
        </button>
      </div>
      <div
        v-else-if="!ready"
        class="preview-state"
      >
        {{ row.resultStatus === 'unknown' ? row.resultLabel : '暂无已保存质控结果，请先运行质控' }}
      </div>
      <template v-else>
        <section
          class="preview-conclusion mq-inset"
          :class="{ 'is-clear': previewIssueCount === 0 }"
          data-testid="preview-conclusion"
        >
          <div class="preview-conclusion__num">
            <b>{{ previewIssueCount }}</b><small>确定问题</small>
          </div>
          <div
            v-if="previewStats.length"
            class="preview-conclusion__stats"
          >
            <span
              v-for="stat in previewStats"
              :key="stat.key"
              class="mq-status"
              :class="stat.tone ? `mq-status--${stat.tone}` : ''"
            >{{ stat.label }} {{ stat.count }}</span>
          </div>
          <p
            v-if="
              !confirmedResultsOnly &&
              previewCoverageInfo &&
              (viewItems.length > 0 || previewCoverageInfo.source === 'backend')
            "
            class="preview-conclusion__coverage"
            data-testid="preview-coverage-banner"
          >
            <strong v-if="previewCoverageInfo.gradeWithheld || previewCoverageInfo.source === 'backend'">{{
              previewCoverageInfo.scoreDisplay
            }}</strong>
            <span>{{ previewCoverageInfo.coverageSummary }}</span>
          </p>
          <p
            v-else
            class="preview-conclusion__note"
          >
            {{
              previewIssueCount
                ? '请逐项复核确定问题'
                : confirmedResultsOnly
                  ? '本次未发现已确认的质控问题'
                  : '未发现确定问题'
            }}
          </p>
        </section>
        <div class="status-tabs">
          <span>问题预览</span>
          <div class="status-select">
            <Select
              v-model:value="activeTab"
              aria-label="质控状态筛选"
              class="preview-status-select"
              popup-class-name="preview-status-popup"
              :options="
                tabs.map((tab) => ({ value: tab.key, label: `${tab.label} · ${tab.count}` }))
              "
            />
          </div>
        </div>
        <div
          class="preview-results"
          aria-live="polite"
        >
          <p
            v-if="!filteredItems.length"
            class="preview-state"
          >
            {{ confirmedResultsOnly ? '本次未发现已确认的质控问题' : '该状态暂无质控项' }}
          </p>
          <article
            v-for="item in filteredItems.slice(0, 3)"
            :key="item.key"
            class="preview-item"
            data-testid="preview-item"
          >
            <div class="item-heading">
              <div class="item-meta">
                <span
                  v-if="item.source_document"
                  class="item-source"
                >{{
                  item.source_document
                }}</span>
                <span
                  class="status-label"
                  :data-tone="item.tone"
                >{{ item.displayStatus }}</span>
              </div>
              <h3 :title="item.rule_name || item.rule_id">
                {{ displayRuleTitle(item) }}
              </h3>
            </div>
            <p class="section-label">
              判定说明
            </p>
            <p
              class="item-summary"
              :class="{ 'is-expanded': expandedItems.includes(item.key) }"
            >
              {{ item.conclusionText || '暂无结论说明' }}
            </p>
            <p
              v-if="documentLabels(item) && documentLabels(item) !== item.source_document"
              class="document-label"
            >
              <FileText :size="14" />{{ documentLabels(item) }}
            </p>
            <button
              type="button"
              class="expand-button"
              :aria-expanded="expandedItems.includes(item.key)"
              @click="toggleExplanation(item.key)"
            >
              {{ expandedItems.includes(item.key) ? '收起说明' : '查看完整说明' }}
            </button>
            <div
              v-if="expandedItems.includes(item.key)"
              class="explanation-extra"
            >
              <p
                v-if="item.detail && item.detail !== item.conclusionText"
                class="full-text"
              >
                {{ item.detail }}
              </p>
              <p
                v-if="item.actual"
                class="full-text"
              >
                实际情况：{{ item.actual }}
              </p>
              <p
                v-if="item.standard"
                class="full-text"
              >
                质控标准：{{ item.standard }}
              </p>
            </div>
            <QcRemediationSuggestion
              v-if="item.suggestion"
              :suggestion="item.suggestion"
              :status="item.status"
              :rule-id="item.rule_id"
              :record-context="diagnosticContext"
              dense
              @locate-evidence="openFull(item.rule_id)"
            />
            <div class="preview-item-actions">
              <button
                type="button"
                class="text-button"
                @click="openFull(item.rule_id)"
              >
                原文核对<ArrowUpRight :size="14" />
              </button>
            </div>
          </article>
        </div>
        <footer class="preview-footer">
          <span>共 {{ viewItems.length }} 项 · 当前分组 {{ filteredItems.length }} 项<span
            v-if="filteredItems.length > 3"
          >，预览前 3 项</span></span>
        </footer>
      </template>
    </template>
    <CaseCommunicationPanel
      v-if="row && ready && loadedResult?.job_id && !loading && !loadError"
      :institute-id="row.instituteId"
      :patient-id="row.patientId"
      :visit-id="row.visitId"
      :scene="carePhase === 'discharged' ? 'final' : 'running'"
      :job-id="loadedResult.job_id"
    />
  </aside>
</template>

<script setup lang="ts">
import { ArrowRight, ArrowUpRight, ClipboardCheck, FileText, RotateCcw } from 'lucide-vue-next'
import {
  evaluateCaseCoverageSummary,
  type AuthoritativeCaseCoverage,
  type AuthoritativeDedupContext,
  type AuthoritativeDedupEvidenceNote,
  type AuthoritativeSuppressedDeduction,
  type SevenStateCode,
} from '@/domain/customer-qc/sevenStateProjection'
import { QC_RESULT_STATUS_LABELS } from '../../utils/qcResultStatusLabels'
import { Select } from 'ant-design-vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useQcResultVisibility } from '@/composables/useQcResultVisibility'
import QcDiagnosticExport from '@/components/qc/QcDiagnosticExport.vue'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import CaseCommunicationPanel from '@/components/qc/CaseCommunicationPanel.vue'
import { getLatestLuxian0609RecordResult } from '@/services/sichuan-rule-workspace-service'
import {
  buildSingleRecordQcResultItems,
  buildSingleRecordQcStatusTabs,
  CAPTURE_FAILED_NOTICE,
  previousResultRequest,
  resolveSingleRecordQcResultTab,
  type SingleRecordQcResultPayload,
  type PreviousResultRequest,
  type SingleRecordQcResultItem,
  type SingleRecordQcResultTabKey,
} from '../../customer-sample-validation/single-record-result-model'
import type { QcRecordCarePhase, QcRecordResultRow } from './QcRecordResultTable.vue'
import QcRemediationSuggestion from './QcRemediationSuggestion.vue'
import { patientAvatarSrc } from './patient-avatar'

const props = withDefaults(
  defineProps<{
    row: QcRecordResultRow | null
    refreshKey?: number
    carePhase?: QcRecordCarePhase
  }>(),
  {
    refreshKey: 0,
    carePhase: 'inpatient',
  },
)
const emit = defineEmits<{
  'open-full': [recordKey: string, previous?: PreviousResultRequest, ruleId?: string]
}>()
const { confirmedResultsOnly } = useQcResultVisibility()
const items = ref<SingleRecordQcResultItem[]>([])
const loadedResult = ref<SingleRecordQcResultPayload | null>(null)
const loading = ref(false)
const ready = ref(false)
const loadError = ref('')
const previousRequest = ref<PreviousResultRequest>()
const activeTab = ref<SingleRecordQcResultTabKey>(
  confirmedResultsOnly.value ? 'non_compliant' : 'all',
)
const expandedItems = ref<string[]>([])
function toggleExplanation(key: string) {
  expandedItems.value = expandedItems.value.includes(key)
    ? expandedItems.value.filter((entry) => entry !== key)
    : [...expandedItems.value, key]
}
let requestSequence = 0
let activeAbortController: AbortController | null = null
const previewDedupContext = computed<AuthoritativeDedupContext | null>(() => {
  const raw = loadedResult.value as unknown as Record<string, unknown> | null
  if (!raw) return null
  const hasDedup =
    Array.isArray(raw.suppressed_deductions) ||
    Boolean(raw.dedup_links && typeof raw.dedup_links === 'object')
  if (!hasDedup) return null
  return {
    suppressed_deductions: Array.isArray(raw.suppressed_deductions)
      ? (raw.suppressed_deductions as AuthoritativeSuppressedDeduction[])
      : undefined,
    dedup_links:
      raw.dedup_links && typeof raw.dedup_links === 'object'
        ? (raw.dedup_links as Record<string, AuthoritativeSuppressedDeduction>)
        : undefined,
    dedup_evidence_notes:
      raw.dedup_evidence_notes && typeof raw.dedup_evidence_notes === 'object'
        ? (raw.dedup_evidence_notes as Record<string, AuthoritativeDedupEvidenceNote>)
        : undefined,
  }
})
const allViewItems = computed(() =>
  buildSingleRecordQcResultItems(items.value, previewDedupContext.value),
)
const viewItems = computed(() =>
  confirmedResultsOnly.value
    ? allViewItems.value.filter((item) => item.status === 'non_compliant')
    : allViewItems.value,
)
const tabs = computed(() =>
  buildSingleRecordQcStatusTabs(viewItems.value).filter(
    (tab) => !confirmedResultsOnly.value || tab.key === 'non_compliant',
  ),
)
/** 预览结论卡：数字块只数确定问题，其余分类只在非客户视图列出。 */
const previewIssueCount = computed(
  () => tabs.value.find((tab) => tab.key === 'non_compliant')?.count || 0,
)
const previewCoverageInfo = computed(() => {
  const raw = loadedResult.value as unknown as Record<string, unknown> | null
  const hasBackendAuth = Boolean(
    raw &&
      (typeof raw.grade_withheld === 'boolean' ||
        Array.isArray(raw.grade_withheld_reasons) ||
        Array.isArray(raw.unevaluated_critical_rule_ids) ||
        (typeof raw.score_display === 'string' && raw.score_display.trim()) ||
        (typeof raw.coverage_summary === 'string' && raw.coverage_summary.trim())),
  )
  if (!items.value.length && !hasBackendAuth) return null
  const authoritative: AuthoritativeCaseCoverage = {
    score: typeof raw?.score === 'number' ? raw.score : null,
    grade: typeof raw?.grade === 'string' ? raw.grade : null,
    grade_withheld: typeof raw?.grade_withheld === 'boolean' ? raw.grade_withheld : undefined,
    grade_withheld_reasons: Array.isArray(raw?.grade_withheld_reasons)
      ? (raw.grade_withheld_reasons as string[])
      : undefined,
    grade_display: typeof raw?.grade_display === 'string' ? raw.grade_display : undefined,
    score_display: typeof raw?.score_display === 'string' ? raw.score_display : undefined,
    evaluable_coverage:
      typeof raw?.evaluable_coverage === 'number' ? raw.evaluable_coverage : undefined,
    evaluable_coverage_pct:
      typeof raw?.evaluable_coverage_pct === 'number' ? raw.evaluable_coverage_pct : undefined,
    evaluable_numerator:
      typeof raw?.evaluable_numerator === 'number' ? raw.evaluable_numerator : undefined,
    evaluable_denominator:
      typeof raw?.evaluable_denominator === 'number' ? raw.evaluable_denominator : undefined,
    coverage_summary: typeof raw?.coverage_summary === 'string' ? raw.coverage_summary : undefined,
    seven_state_counts:
      raw?.seven_state_counts && typeof raw.seven_state_counts === 'object'
        ? (raw.seven_state_counts as Partial<Record<SevenStateCode, number>>)
        : undefined,
    critical_rule_config_status:
      typeof raw?.critical_rule_config_status === 'string'
        ? raw.critical_rule_config_status
        : undefined,
    critical_rule_config_gap:
      typeof raw?.critical_rule_config_gap === 'string' ? raw.critical_rule_config_gap : undefined,
    unevaluated_critical_rule_ids: Array.isArray(raw?.unevaluated_critical_rule_ids)
      ? (raw.unevaluated_critical_rule_ids as string[])
      : undefined,
    expected_rule_count:
      typeof raw?.expected_rule_count === 'number' ? raw.expected_rule_count : undefined,
    missing_rule_ids: Array.isArray(raw?.missing_rule_ids)
      ? (raw.missing_rule_ids as string[])
      : undefined,
    failed_rule_ids: Array.isArray(raw?.failed_rule_ids)
      ? (raw.failed_rule_ids as string[])
      : undefined,
    formal_included_count:
      typeof raw?.formal_included_count === 'number' ? raw.formal_included_count : undefined,
    missing_result_count:
      typeof raw?.missing_result_count === 'number' ? raw.missing_result_count : undefined,
    missing_result_rule_ids: Array.isArray(raw?.missing_result_rule_ids)
      ? (raw.missing_result_rule_ids as string[])
      : undefined,
    evaluation_scope_status:
      typeof raw?.evaluation_scope_status === 'string' ? raw.evaluation_scope_status : undefined,
  }
  return evaluateCaseCoverageSummary(items.value, authoritative)
})
const previewStats = computed(() => {
  if (confirmedResultsOnly.value || !previewCoverageInfo.value) return []
  const c = previewCoverageInfo.value.sevenStateCounts
  return [
    { key: 'S04', label: QC_RESULT_STATUS_LABELS.data_gap, count: c.S04, tone: 'warning' },
    { key: 'S05', label: QC_RESULT_STATUS_LABELS.uncertain, count: c.S05, tone: 'info' },
    { key: 'S06', label: QC_RESULT_STATUS_LABELS.evaluation_pending, count: c.S06, tone: 'info' },
    { key: 'S07', label: QC_RESULT_STATUS_LABELS.technical_error, count: c.S07, tone: 'danger' },
    { key: 'S03', label: '不适用', count: c.S03, tone: '' },
    { key: 'S01', label: '合规', count: c.S01, tone: 'success' },
  ].filter((stat) => stat.count > 0)
})
const filteredItems = computed(() =>
  confirmedResultsOnly.value
    ? viewItems.value
    : viewItems.value.filter(
        (item) => activeTab.value === 'all' || resolveSingleRecordQcResultTab(item) === activeTab.value,
      ),
)
function resolveDefaultTab(): SingleRecordQcResultTabKey {
  if (confirmedResultsOnly.value) return 'non_compliant'
  return (
    tabs.value.find((tab) => tab.key === 'non_compliant' && tab.count)?.key ||
    tabs.value.find((tab) => tab.key === 'pending' && tab.count)?.key ||
    'all'
  )
}
watch(confirmedResultsOnly, (onlyConfirmed) => {
  if (onlyConfirmed) {
    activeTab.value = 'non_compliant'
  }
})
const diagnosticContext = computed(() => {
  const result = loadedResult.value
  const row = props.row
  if (!result || !row?.visitId) return undefined
  return {
    instituteId: row.instituteId,
    patientId: row.patientId,
    visitId: row.visitId,
    recordRef: result.record_ref,
    jobId: result.job_id,
    ruleSetKey: result.rule_set_key,
    ruleSetVersion: result.rule_set_version,
    resultSchemaVersion: result.schema_version,
    expectedRuleCount: result.expected_rule_count,
    resultRuleCount: result.result_rule_count,
    isComplete: result.is_complete,
    missingRuleIds: result.missing_rule_ids,
    conflictingRuleIds: result.conflicting_rule_ids,
    patientName: row.patientName,
  }
})


function documentLabels(item: SingleRecordQcResultItem): string {
  return [
    ...new Set(
      [item.source_document, ...(item.evidence || []).map((entry) => entry.source_label)].filter(
        (label): label is string => Boolean(label?.trim()),
      ),
    ),
  ].join(' · ')
}

function displayRuleTitle(item: SingleRecordQcResultItem): string {
  const title = (item.rule_name || item.rule_id).trim()
  const source = item.source_document?.trim()
  if (!source) return title
  for (const separator of ['：', ':']) {
    const prefix = `${source}${separator}`
    if (title.startsWith(prefix) && title.slice(prefix.length).trim()) {
      return title.slice(prefix.length).trim()
    }
  }
  return title
}

function openFull(ruleId?: string) {
  if (!ready.value || !props.row) return
  const normalizedRuleId = typeof ruleId === 'string' ? ruleId.trim() : ''
  if (normalizedRuleId) {
    emit('open-full', props.row.recordKey, undefined, normalizedRuleId)
    return
  }
  emit('open-full', props.row.recordKey)
}

async function loadResult() {
  const sequence = ++requestSequence
  activeAbortController?.abort()
  activeAbortController = null
  const row = props.row
  items.value = []
  loadedResult.value = null
  expandedItems.value = []
  ready.value = false
  loading.value = false
  loadError.value = ''
  previousRequest.value = undefined
  activeTab.value = confirmedResultsOnly.value ? 'non_compliant' : 'all'
  if (!row || row.resultStatus === 'not-run' || row.resultStatus === 'unknown') return
  if (!row.instituteId || !row.patientId || !row.visitId) {
    loadError.value = '当前病历身份信息不完整，已停止读取'
    return
  }
  const controller = new AbortController()
  activeAbortController = controller
  loading.value = true
  try {
    const result = await getLatestLuxian0609RecordResult(
      {
        instituteId: row.instituteId,
        patientId: row.patientId,
        visitId: row.visitId,
      },
      undefined,
      { signal: controller.signal },
    )
    if (sequence !== requestSequence || controller.signal.aborted) return
    previousRequest.value = previousResultRequest(result)
    if (!result.success || !result.data) {
      loadError.value = result.message || '质控结果读取失败，请稍后重试'
      return
    }
    if (result.data.state === 'technical_error') {
      loadError.value = previousRequest.value?.anchorJobId
        ? CAPTURE_FAILED_NOTICE : '质控结果读取异常，请联系管理员核对结果交付'
      return
    }
    if (result.data.state !== 'ready') return
    if (!String(result.data.record_ref || '').trim()) {
      loadError.value = '该质控任务缺少当前病历的服务端授权引用，已停止展示'
      return
    }
    items.value = result.data.items
    loadedResult.value = result.data
    ready.value = true
    activeTab.value = resolveDefaultTab()
  } catch {
    if (sequence === requestSequence && !controller.signal.aborted) {
      loadError.value = '质控结果读取失败，请稍后重试'
    }
  } finally {
    if (activeAbortController === controller) activeAbortController = null
    if (sequence === requestSequence) loading.value = false
  }
}

watch(
  () => [
    props.row?.recordKey,
    props.row?.instituteId,
    props.row?.patientId,
    props.row?.visitId,
    props.row?.resultStatus,
    props.refreshKey,
  ],
  () => void loadResult(),
  { immediate: true },
)
onBeforeUnmount(() => {
  requestSequence += 1
  activeAbortController?.abort()
  activeAbortController = null
})
</script>

<style scoped>
.qc-review-preview {
  min-width: 0;
  border-left: 1px solid var(--mq-border);
  color: var(--ws-text-primary, #1d1d1f);
  background: var(--mq-bg-muted);
  border-radius: 12px;
  padding-bottom: 4px;
  font-size: 14px;
  line-height: 1.6;
  font-family: 'Microsoft YaHei', 'PingFang SC', system-ui, sans-serif;
}
.preview-heading {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 16px 18px 12px;
}
.preview-heading-main {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-width: 0;
}
.preview-heading-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-shrink: 0;
}
.preview-heading-icon {
  flex-shrink: 0;
}
.preview-heading h2 {
  margin: 0;
  font-size: 16px;
  line-height: 1.3;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}
.preview-primary-action {
  flex-shrink: 0;
  margin-left: auto;
}
.preview-heading-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  width: 100%;
}
.patient-context {
  margin: 0 16px 16px;
  padding: 16px;
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  background: #ffffff;
  box-shadow: 0 2px 6px rgba(36, 65, 100, 0.025);
}
.patient-context h3 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 12px;
  color: var(--mq-text-primary);
  font-size: 16px;
  font-weight: 600;
}
.patient-avatar {
  width: 28px;
  height: 28px;
  flex: 0 0 28px;
  border-radius: 50%;
  background: var(--mq-brand-tint-10);
  object-fit: cover;
}
dl {
  margin: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 5px;
}
dl div {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 8px;
  font-size: 12px;
}
dt,
.preview-footer > span,
.document-label {
  color: rgba(29, 29, 31, 0.6);
}
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.status-tabs {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 0 18px 12px;
  background: transparent;
}
button {
  font: inherit;
  cursor: pointer;
}
.status-tabs select {
  appearance: none;
  width: 100%;
  min-height: 36px;
  padding: 6px 34px 6px 12px;
  border: 1px solid var(--mq-info-border);
  border-radius: 7px;
  background: var(--mq-brand-tint-6);
  color: var(--mq-brand-700);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
}
.status-select {
  position: relative;
  min-width: 148px;
  max-width: 100%;
}
.status-select-arrow {
  position: absolute;
  right: 13px;
  top: 13px;
  width: 7px;
  height: 7px;
  border-right: 2px solid var(--mq-brand-700);
  border-bottom: 2px solid var(--mq-brand-700);
  transform: rotate(45deg);
  pointer-events: none;
}
.status-tabs select:hover {
  border-color: var(--mq-info-border);
  background: var(--mq-brand-tint-10);
}
.status-tabs select:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 2px;
}
.status-tabs > span {
  font-size: 14px;
  font-weight: 600;
  color: var(--mq-text-secondary);
}
.preview-results {
  display: grid;
  gap: 12px;
  padding: 0 16px;
}
.preview-item {
  min-width: 0;
  padding: 18px;
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  background: #ffffff;
  box-shadow: 0 3px 10px rgba(36, 65, 100, 0.045);
}
.item-heading {
  display: grid;
  gap: 8px;
  align-items: baseline;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--mq-border);
}
.item-heading h3 {
  margin: 0;
  font-size: 16px;
  line-height: 1.55;
  color: var(--mq-text-primary);
  font-weight: 600;
  overflow-wrap: anywhere;
}
.item-meta {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px;
  font-size: 12px;
  font-weight: 400;
}
.item-source {
  color: var(--mq-text-tertiary);
}
.status-label {
  flex: none;
  font-size: 12px;
  color: var(--mq-text-tertiary);
}
.status-label[data-tone='danger'] {
  color: var(--mq-danger-text);
}
.status-label[data-tone='warning'] {
  color: var(--mq-warning-text);
}
.status-label[data-tone='success'] {
  color: var(--mq-success-text);
}
.item-summary {
  margin: 8px 0;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  white-space: pre-line;
  color: var(--mq-text-secondary);
  font-size: 13px;
  line-height: 1.8;
  font-weight: 400;
}
.item-summary.is-expanded {
  display: block;
  -webkit-line-clamp: unset;
}
.section-label {
  margin: 12px 0 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--mq-text-secondary);
}
.expand-button {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: 12px;
}
.document-label {
  display: flex;
  align-items: baseline;
  gap: 5px;
  margin: 8px 0;
  font-size: 12px;
  overflow-wrap: anywhere;
}
.document-label svg {
  flex: none;
}
summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--mq-brand-600);
}
.full-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.text-button {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 10px;
  padding: 0;
  color: var(--mq-brand-600);
  border: 0;
  background: transparent;
  font-size: 13px;
}
.preview-state {
  padding: 28px 20px;
  color: rgba(29, 29, 31, 0.6);
}
.preview-state p {
  margin: 0;
}
.preview-footer {
  display: grid;
  gap: 12px;
  padding: 16px 20px 20px;
}
.preview-footer > span {
  font-size: 12px;
}
.full-result-button {
  display: inline-flex;
  justify-content: center;
  align-items: center;
  gap: 5px;
  min-height: 34px;
  padding: 5px 12px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: var(--mq-brand-tint-10);
  color: var(--mq-brand-700);
  font-size: 12px;
  line-height: 1.2;
  font-weight: 600;
  text-align: left;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: background-color 160ms ease;
}
.full-result-button:hover {
  background: var(--mq-brand-tint-10);
}
.full-result-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
}
.full-result-label > svg,
.full-result-button > svg {
  flex-shrink: 0;
}
.full-result-button > svg {
  color: var(--mq-text-tertiary);
}
button:focus-visible,
summary:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 3px;
}
</style>

<style scoped>
.preview-status-select {
  width: 156px;
}
.preview-status-select :deep(.ant-select-selector) {
  border-radius: 8px !important;
  border-color: var(--mq-border) !important;
  background: rgba(255, 255, 255, 0.85) !important;
  font-size: 13px;
  font-weight: 400;
}
:global(.preview-status-popup) {
  padding: 5px;
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  box-shadow: 0 8px 28px rgba(38, 58, 86, 0.14);
  font-family: 'Source Han Sans SC', 'Microsoft YaHei UI', sans-serif;
}
:global(.preview-status-popup .ant-select-item) {
  min-height: 34px;
  padding: 7px 10px;
  border-radius: 6px;
  font-size: 13px;
}
:global(.preview-status-popup .ant-select-item-option-selected) {
  color: var(--mq-brand-600);
  background: var(--mq-brand-tint-10);
  font-weight: 500;
}
/* 预览结论卡：与结果抽屉一致的蓝色数字块 */
.preview-conclusion {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 12px;
  margin: 0 0 12px;
  padding: 10px;
}
.preview-conclusion__coverage {
  display: flex;
  flex: 1 1 100%;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin: 0;
  padding: 6px 9px;
  border: 1px solid rgba(217, 119, 6, 0.25);
  border-radius: 8px;
  background: rgba(254, 243, 199, 0.52);
  color: #92400e;
  font-size: 12px;
  line-height: 1.45;
}
.preview-conclusion__coverage strong {
  font-weight: 700;
}
.preview-conclusion__num {
  display: flex;
  flex: none;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  width: 64px;
  height: 64px;
  border-radius: 14px;
  background: var(--mq-brand-hero);
  box-shadow: var(--mq-brand-shadow);
  color: #ffffff;
}
.preview-conclusion__num b {
  font-family: var(--mq-font-display);
  font-size: var(--mq-font-24);
  font-weight: 700;
  line-height: 1;
}
.preview-conclusion__num small {
  font-size: var(--mq-font-12);
  opacity: 0.9;
}
.preview-conclusion.is-clear .preview-conclusion__num {
  background: var(--mq-bg-muted);
  box-shadow: none;
  color: var(--mq-text-primary);
}
.preview-conclusion.is-clear .preview-conclusion__num small {
  color: var(--mq-text-tertiary);
  opacity: 1;
}
.preview-conclusion__stats {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.preview-conclusion__note {
  margin: 0;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
}
</style>
