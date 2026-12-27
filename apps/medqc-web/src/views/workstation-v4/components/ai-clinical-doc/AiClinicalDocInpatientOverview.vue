<template>
  <section
    class="mq-card ai-doc-overview"
    aria-label="在院患者速览"
    data-testid="ai-doc-inpatient-overview"
  >
    <header class="ai-doc-overview__head">
      <div class="ai-doc-overview__title-group">
        <div class="ai-doc-overview__title-row">
          <h2 class="ai-doc-overview__title">
            {{ scopeTitle }}
          </h2>
          <span class="ai-doc-overview__count-pill">
            {{
              totalInpatients > records.length
                ? `共 ${totalInpatients} 人 · 本页前 ${records.length} 人`
                : `本页 ${records.length} 人`
            }}
          </span>
          <span
            v-if="signalState === 'loading'"
            class="ai-doc-overview__updated"
            data-testid="ai-doc-signal-status-loading"
          >
            临床动态加载中…
          </span>
          <span
            v-else-if="signalState === 'unavailable'"
            class="ai-doc-badge ai-doc-badge--danger"
            data-testid="ai-doc-signal-status-unavailable"
          >
            临床动态暂不可用
          </span>
          <span
            v-else-if="signalState === 'partial'"
            class="ai-doc-badge ai-doc-badge--warn"
            :title="unavailableSources.length ? `不可用来源：${unavailableSources.join('、')}` : '部分来源不可用'"
            data-testid="ai-doc-signal-status-partial"
          >
            数据不完整{{ unavailableSources.length ? `（缺 ${unavailableSources.slice(0, 2).join('、')}${unavailableSources.length > 2 ? '等' : ''}）` : '' }}
          </span>
          <span
            v-else-if="dataUpdatedAt"
            class="ai-doc-overview__updated"
          >
            数据更新 {{ formatShortTime(dataUpdatedAt) }}
          </span>
        </div>
        <div class="ai-doc-overview__kpis">
          <span class="ai-doc-overview__kpi">
            重点星标 <strong>{{ starredOnPageCount }}</strong>
          </span>
          <span class="ai-doc-overview__kpi-sep" />
          <template v-if="signalState === 'loading'">
            <span class="ai-doc-overview__kpi">
              近24h新报告 <strong>加载中</strong>
            </span>
            <span class="ai-doc-overview__kpi-sep" />
            <span class="ai-doc-overview__kpi">
              术后在院 <strong>加载中</strong>
            </span>
          </template>
          <template v-else-if="signalState === 'unavailable'">
            <span
              class="ai-doc-overview__kpi ai-doc-overview__kpi--danger"
              data-testid="ai-doc-kpi-unavailable"
            >
              近24h动态信号 <strong>暂不可用</strong>（请以院内系统核查为准）
            </span>
          </template>
          <template v-else>
            <span
              class="ai-doc-overview__kpi"
              data-testid="ai-doc-kpi-reports"
            >
              近24h新报告
              <strong>{{ reportSignalKnown ? `${newReportOnlyCaseCount} 例` : '暂不可用' }}</strong>
            </span>
            <span class="ai-doc-overview__kpi-sep" />
            <span
              class="ai-doc-overview__kpi"
              data-testid="ai-doc-kpi-consults"
            >
              近24h新会诊
              <strong>{{ consultSignalKnown ? `${newConsultCaseCount} 例` : '暂不可用' }}</strong>
            </span>
            <span class="ai-doc-overview__kpi-sep" />
            <span
              class="ai-doc-overview__kpi"
              data-testid="ai-doc-kpi-postop"
            >
              术后在院
              <strong>{{ postOpSignalKnown ? `${postOpCaseCount} 人` : '暂不可用' }}</strong>
            </span>
            <span class="ai-doc-overview__kpi-sep" />
            <span
              class="ai-doc-overview__kpi"
              :class="{ 'ai-doc-overview__kpi--danger': !criticalSignalKnown || criticalCaseCount > 0 }"
              data-testid="ai-doc-kpi-criticals"
            >
              近24h危急值
              <strong>{{ criticalSignalKnown ? `${criticalCaseCount} 例` : '暂不可用' }}</strong>
            </span>
          </template>
        </div>
      </div>

      <div class="ai-doc-overview__controls">
        <form
          class="ai-doc-overview__search"
          @submit.prevent="fetchInpatients()"
        >
          <input
            v-model="keyword"
            type="text"
            class="mq-input ai-doc-overview__input"
            placeholder="搜索姓名、住院号、科室…"
            aria-label="搜索在院患者"
            data-testid="ai-doc-overview-search"
          >
          <button
            type="submit"
            class="mq-btn ai-doc-action-btn"
            :disabled="loading"
          >
            检索
          </button>
        </form>
        <button
          type="button"
          class="mq-btn ai-doc-action-btn"
          :disabled="loading"
          data-testid="ai-doc-overview-refresh"
          @click="fetchInpatients()"
        >
          刷新
        </button>
      </div>
    </header>

    <div
      class="ai-doc-overview__filter-bar"
      role="tablist"
      aria-label="在院患者筛选"
    >
      <button
        v-for="tab in filterTabs"
        :key="tab.key"
        type="button"
        role="tab"
        class="ai-doc-overview__filter-btn"
        :class="{ 'is-active': activeFilter === tab.key }"
        :aria-selected="activeFilter === tab.key"
        :data-testid="`ai-doc-overview-filter-${tab.key}`"
        @click="activeFilter = tab.key"
      >
        <span>{{ tab.label }}</span>
        <span class="ai-doc-overview__filter-num">{{ tab.count }}</span>
      </button>
    </div>

    <div
      v-if="loading"
      class="ai-doc-overview__state"
      role="status"
      data-testid="ai-doc-overview-loading"
    >
      正在读取在院患者与近期临床动态…
    </div>

    <div
      v-else-if="loadError"
      class="ai-doc-overview__state ai-doc-overview__state--warn"
      role="alert"
    >
      <span>{{ loadError }}</span>
      <button
        type="button"
        class="mq-btn ai-doc-action-btn"
        @click="fetchInpatients()"
      >
        重试
      </button>
    </div>

    <div
      v-else-if="!filteredRows.length"
      class="ai-doc-overview__state mq-soft"
      role="status"
      data-testid="ai-doc-overview-empty"
    >
      <span v-if="activeFilter !== 'all'">当前筛选条件下暂无在院患者，可切换至「全部在院」查看。</span>
      <span v-else>当前范围内暂无在院患者，仍可通过上方三张卡片按全部住院记录检索。</span>
    </div>

    <ul
      v-else
      class="ai-doc-overview__list"
      data-testid="ai-doc-overview-list"
    >
      <li
        v-for="row in filteredRows"
        :key="row.caseKey"
        class="ai-doc-overview__row"
        :class="{ 'is-starred': isStarred(row.caseKey) }"
        :data-testid="`ai-doc-overview-row-${row.record.visitId}`"
      >
        <button
          type="button"
          class="ai-doc-overview__star"
          :class="{ 'is-active': isStarred(row.caseKey) }"
          :aria-pressed="isStarred(row.caseKey)"
          :aria-label="isStarred(row.caseKey) ? `取消关注 ${row.record.name || row.record.visitId}` : `重点关注 ${row.record.name || row.record.visitId}`"
          :data-testid="`ai-doc-star-${row.record.visitId}`"
          @click="emit('toggle-star', row.caseKey)"
        >
          {{ isStarred(row.caseKey) ? '★' : '☆' }}
        </button>

        <div class="ai-doc-overview__info">
          <div class="ai-doc-overview__primary">
            <strong class="ai-doc-overview__name">{{ row.record.name || '未命名患者' }}</strong>
            <span class="ai-doc-overview__meta">
              {{ [row.record.sex, formatAge(row.record.age), row.record.department].filter(Boolean).join(' · ') }}
            </span>
            <span class="ai-doc-overview__visit">住院号 {{ row.record.visitId }}</span>
          </div>

          <div class="ai-doc-overview__secondary">
            <span
              v-if="row.record.diagnosis"
              class="ai-doc-overview__diag"
              :title="row.record.diagnosis"
            >
              {{ row.record.diagnosis }}
            </span>

            <div class="ai-doc-overview__badges">
              <span
                v-if="row.admissionDays !== null"
                class="ai-doc-badge ai-doc-badge--neutral"
              >
                住院第 {{ row.admissionDays }} 天
              </span>
              <span
                v-if="row.postOpDays !== null"
                class="ai-doc-badge ai-doc-badge--info"
              >
                {{ row.postOpDays === 0 ? '术后当日' : `术后第 ${row.postOpDays} 天` }}
              </span>
              <span
                v-if="(row.newCriticalCount ?? 0) > 0"
                class="ai-doc-badge ai-doc-badge--danger"
              >
                新危急值 {{ row.newCriticalCount }}
              </span>
              <span
                v-if="(row.newReportCount ?? 0) > 0"
                class="ai-doc-badge ai-doc-badge--warn"
              >
                新报告 {{ row.newReportCount }}
              </span>
              <span
                v-if="(row.newConsultationCount ?? 0) > 0"
                class="ai-doc-badge ai-doc-badge--accent"
              >
                新会诊 {{ row.newConsultationCount }}
              </span>
            </div>
          </div>
        </div>

        <div class="ai-doc-overview__actions">
          <button
            type="button"
            class="mq-btn ai-doc-row-btn ai-doc-row-btn--ward"
            :data-testid="`ai-doc-quick-ward-${row.record.visitId}`"
            @click="emit('open-tool', { tool: 'ward-round', record: row.record })"
          >
            查房
          </button>
          <button
            type="button"
            class="mq-btn ai-doc-row-btn"
            :data-testid="`ai-doc-quick-mdt-${row.record.visitId}`"
            @click="emit('open-tool', { tool: 'mdt', record: row.record })"
          >
            MDT
          </button>
          <button
            type="button"
            class="mq-btn ai-doc-row-btn"
            :data-testid="`ai-doc-quick-discharge-${row.record.visitId}`"
            @click="emit('open-tool', { tool: 'discharge', record: row.record })"
          >
            出院
          </button>
        </div>
      </li>
    </ul>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import { ApiService } from '@/services/apiService'
import { extractApiErrorMessageFromError } from '@/utils/api-envelope'
import {
  loadInpatientSignals,
  type InpatientCaseSignal,
  type InpatientMetricAvailability,
} from '@/services/ward-round-service'
import { clinicalSourceForRequest, onClinicalSourceChange } from '@/utils/clinical-source'
import { normalizeRecord } from '../../normalize'
import type { PatientRecord } from '../../types'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'

export type OverviewToolKey = 'mdt' | 'ward-round' | 'discharge'
type OverviewFilterKey = 'all' | 'starred' | 'new_reports' | 'post_op'
type SignalLoadState = 'idle' | 'loading' | 'ready' | 'partial' | 'unavailable'

const props = defineProps<{
  isStarred: (caseKey: string) => boolean
  ready: boolean
}>()

const emit = defineEmits<{
  'open-tool': [payload: { tool: OverviewToolKey; record: PatientRecord }]
  'toggle-star': [caseKey: string]
  'records-loaded': [records: PatientRecord[]]
}>()

const WORKSTATION_LIST_URL = '/api/medical-records/workstation'

const keyword = ref('')
const activeFilter = ref<OverviewFilterKey>('all')
const loading = ref(false)
const loadError = ref('')
const scopeTitle = ref('在院患者速览')
const dataUpdatedAt = ref('')
const totalInpatients = ref(0)
const records = shallowRef<PatientRecord[]>([])
const signalsByKey = ref<Record<string, InpatientCaseSignal>>({})
const signalState = ref<SignalLoadState>('idle')
const unavailableSources = ref<string[]>([])
const metricAvailability = ref<InpatientMetricAvailability | null>(null)

let listController: AbortController | null = null
let signalController: AbortController | null = null
let requestSeq = 0
let stopSourceListener: (() => void) | null = null

function computeFallbackAdmissionDays(raw?: string): number | null {
  if (!raw) return null
  const match = raw.trim().match(/^(\d{4})-(\d{2})-(\d{2})/)
  if (!match) return null
  const admitDate = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
  if (Number.isNaN(admitDate.getTime())) return null
  const today = new Date()
  const todayMidnight = new Date(today.getFullYear(), today.getMonth(), today.getDate())
  const diff = Math.floor((todayMidnight.getTime() - admitDate.getTime()) / 86_400_000) + 1
  return diff >= 1 ? diff : null
}

function formatAge(age?: number | string): string {
  if (age === undefined || age === null || age === '') return ''
  const text = String(age).trim()
  return /^\d+(?:\.\d+)?$/.test(text) ? `${text}岁` : text
}

function formatShortTime(iso: string): string {
  return iso ? iso.slice(5, 16).replace('T', ' ') : ''
}

const enrichedRows = computed(() =>
  records.value
    .map((record) => {
      const caseKey = buildCaseRecordKey(record.instituteId, record.patientId, record.visitId) || ''
      const sig = signalsByKey.value[caseKey]
      const admissionDays =
        sig?.admission_days ?? computeFallbackAdmissionDays(record.admissionDate)
      return {
        record,
        caseKey,
        admissionDays,
        postOpDays: sig?.post_op_days ?? null,
        newReportCount: sig ? sig.new_report_count : null,
        newConsultationCount: sig ? sig.new_consultation_count : null,
        newCriticalCount: sig ? sig.new_critical_count : null,
      }
    })
    .filter((item) => Boolean(item.caseKey))
    .sort((a, b) => {
      const starDiff = Number(props.isStarred(b.caseKey)) - Number(props.isStarred(a.caseKey))
      if (starDiff !== 0) return starDiff
      const critDiff = (b.newCriticalCount ?? 0) - (a.newCriticalCount ?? 0)
      if (critDiff !== 0) return critDiff
      return (b.newReportCount ?? 0) - (a.newReportCount ?? 0)
    }),
)

const starredOnPageCount = computed(
  () => enrichedRows.value.filter((r) => props.isStarred(r.caseKey)).length,
)
const newReportOnlyCaseCount = computed(
  () => enrichedRows.value.filter((r) => (r.newReportCount ?? 0) > 0).length,
)
const newConsultCaseCount = computed(
  () => enrichedRows.value.filter((r) => (r.newConsultationCount ?? 0) > 0).length,
)
const newReportCaseCount = computed(
  () =>
    enrichedRows.value.filter(
      (r) =>
        (r.newReportCount ?? 0) > 0 ||
        (r.newConsultationCount ?? 0) > 0 ||
        (r.newCriticalCount ?? 0) > 0,
    ).length,
)
const postOpCaseCount = computed(
  () => enrichedRows.value.filter((r) => r.postOpDays !== null).length,
)
const criticalCaseCount = computed(
  () => enrichedRows.value.filter((r) => (r.newCriticalCount ?? 0) > 0).length,
)

// 分别独立判定四类指标可用性：不得因其他来源正常而把缺表/无权/失败指标误显为 0
const reportSignalKnown = computed(() => {
  if (signalState.value === 'unavailable' || signalState.value === 'loading') return false
  if (metricAvailability.value?.new_report !== undefined) return metricAvailability.value.new_report
  if (!enrichedRows.value.length) return signalState.value === 'ready'
  return enrichedRows.value.some((r) => r.newReportCount !== null)
})
const consultSignalKnown = computed(() => {
  if (signalState.value === 'unavailable' || signalState.value === 'loading') return false
  if (metricAvailability.value?.new_consultation !== undefined) {
    return metricAvailability.value.new_consultation
  }
  if (!enrichedRows.value.length) return signalState.value === 'ready'
  return enrichedRows.value.some((r) => r.newConsultationCount !== null)
})
const criticalSignalKnown = computed(() => {
  if (signalState.value === 'unavailable' || signalState.value === 'loading') return false
  if (metricAvailability.value?.new_critical !== undefined) {
    return metricAvailability.value.new_critical
  }
  if (!enrichedRows.value.length) return signalState.value === 'ready'
  return enrichedRows.value.some((r) => r.newCriticalCount !== null)
})
const postOpSignalKnown = computed(() => {
  if (signalState.value === 'unavailable' || signalState.value === 'loading') return false
  if (metricAvailability.value?.post_op !== undefined) return metricAvailability.value.post_op
  if (postOpCaseCount.value > 0) return true
  return signalState.value === 'ready'
})

const filterTabs = computed(() => [
  { key: 'all' as const, label: '全部在院', count: enrichedRows.value.length },
  { key: 'starred' as const, label: '重点星标', count: starredOnPageCount.value },
  {
    key: 'new_reports' as const,
    label: '近24h新动态',
    count:
      reportSignalKnown.value || consultSignalKnown.value || criticalSignalKnown.value
        ? newReportCaseCount.value
        : '—',
  },
  {
    key: 'post_op' as const,
    label: '术后患者',
    count: postOpSignalKnown.value ? postOpCaseCount.value : '—',
  },
])

const filteredRows = computed(() => {
  switch (activeFilter.value) {
    case 'starred':
      return enrichedRows.value.filter((r) => props.isStarred(r.caseKey))
    case 'new_reports':
      return enrichedRows.value.filter(
        (r) =>
          (r.newReportCount ?? 0) > 0 ||
          (r.newConsultationCount ?? 0) > 0 ||
          (r.newCriticalCount ?? 0) > 0,
      )
    case 'post_op':
      return enrichedRows.value.filter((r) => r.postOpDays !== null)
    default:
      return enrichedRows.value
  }
})

function clearSignalCache() {
  signalsByKey.value = {}
  dataUpdatedAt.value = ''
  unavailableSources.value = []
  metricAvailability.value = null
  signalState.value = 'idle'
}

async function fetchInpatients() {
  const seq = ++requestSeq
  listController?.abort()
  signalController?.abort()
  listController = new AbortController()
  const listSignal = listController.signal
  loading.value = true
  loadError.value = ''
  // 刷新或切换临床数据源时立即清空旧来源信号缓存，杜绝跨源残留提醒
  clearSignalCache()
  try {
    await ensureClinicalSourceModeInitialized()
    if (seq !== requestSeq || listSignal.aborted) return

    const params: Record<string, unknown> = {
      page: 1,
      page_size: 20,
      hospital_status: 'inpatient',
      qc_summary_mode: 'deferred',
    }
    const sourceId = clinicalSourceForRequest(WORKSTATION_LIST_URL)
    if (sourceId) params.source_id = sourceId
    const kw = keyword.value.trim()
    if (kw) params.keyword = kw

    const response = await ApiService.getRaw(WORKSTATION_LIST_URL, params, {
      signal: listSignal,
      skipErrorToast: true,
    })
    if (seq !== requestSeq || listSignal.aborted) return
    const rawOuter = response?.data
    const payload = (
      rawOuter && typeof rawOuter === 'object' && 'data' in rawOuter
        ? (rawOuter as { data: unknown }).data
        : rawOuter
    ) as Record<string, unknown> | null
    const rawItems = Array.isArray(payload?.records)
      ? payload.records
      : Array.isArray(payload?.items)
        ? payload.items
        : []
    const parsed = rawItems
      .map((item) => normalizeRecord(item))
      .filter((rec) => Boolean(buildCaseRecordKey(rec.instituteId, rec.patientId, rec.visitId)))
    const reportedTotal = Number(payload?.total)
    totalInpatients.value =
      Number.isFinite(reportedTotal) && reportedTotal >= parsed.length ? reportedTotal : parsed.length
    records.value = parsed
    // 仅在无关键词筛选时同步给左侧快速切床栏，避免首页检索子集污染全量在院快切栏
    if (!kw) {
      emit('records-loaded', parsed)
    }
    loading.value = false

    // 异步拉取轻量确定性批量信号（0 LLM），明确区分加载中 / 暂不可用 / 数据不完整 / 正常 0 例
    if (parsed.length) {
      signalState.value = 'loading'
      signalController = new AbortController()
      const localSignal = signalController.signal
      try {
        const res = await loadInpatientSignals(
          parsed.map((rec) => ({
            institute_id: rec.instituteId,
            patient_id: rec.patientId,
            visit_id: rec.visitId,
          })),
          { lookbackHours: 24, signal: localSignal },
        )
        if (seq !== requestSeq || localSignal.aborted) return
        if (res.scope_title) scopeTitle.value = res.scope_title
        unavailableSources.value = Array.isArray(res.unavailable_sources) ? res.unavailable_sources : []
        metricAvailability.value = res.metric_availability ?? null
        signalsByKey.value = res.signals || {}
        if (res.signal_status === 'unavailable') {
          dataUpdatedAt.value = ''
          signalState.value = 'unavailable'
        } else if (res.signal_status === 'partial') {
          dataUpdatedAt.value = res.data_updated_at || ''
          signalState.value = 'partial'
        } else {
          dataUpdatedAt.value = res.data_updated_at || ''
          signalState.value = 'ready'
        }
      } catch {
        if (seq !== requestSeq || localSignal.aborted) return
        signalsByKey.value = {}
        dataUpdatedAt.value = ''
        unavailableSources.value = []
        metricAvailability.value = null
        signalState.value = 'unavailable'
      }
    } else {
      clearSignalCache()
    }
  } catch (err) {
    if (seq !== requestSeq || listSignal.aborted) return
    loadError.value = extractApiErrorMessageFromError(err, '读取在院患者列表失败')
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

watch(
  () => props.ready,
  (isReady) => {
    if (isReady && !records.value.length && !loading.value) {
      void fetchInpatients()
    }
  },
)

onMounted(() => {
  stopSourceListener = onClinicalSourceChange(() => {
    clearSignalCache()
    scopeTitle.value = '在院患者速览'
    if (props.ready) void fetchInpatients()
  })
  if (props.ready) {
    void fetchInpatients()
  }
})

onBeforeUnmount(() => {
  stopSourceListener?.()
  stopSourceListener = null
  listController?.abort()
  signalController?.abort()
})

defineExpose({ fetchInpatients })
</script>

<style scoped src="../../styles/ai-clinical-doc.css"></style>
