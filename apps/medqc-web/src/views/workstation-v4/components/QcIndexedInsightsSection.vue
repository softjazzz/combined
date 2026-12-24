<template>
  <section
    class="indexed-insights-root"
    data-testid="qc-indexed-insights"
    aria-label="全量索引统计与模型观测"
  >
    <div
      v-if="hasValidJobId && jobBreakdown"
      class="insights-surface insights-panel insights-job-panel"
      data-testid="indexed-job-panel"
    >
      <header class="insights-panel-header">
        <div>
          <p class="insights-eyebrow">
            任务级索引分析
          </p>
          <h2>任务规则缺陷分布与明细分页</h2>
        </div>
        <div class="insights-meta-group">
          <span class="insights-chip">
            规则 {{ jobBreakdown.total_rules.toLocaleString() }} 条
          </span>
          <span class="insights-chip">
            明细 {{ jobBreakdown.total_items.toLocaleString() }} 项
          </span>
          <span class="insights-chip is-danger">
            缺陷 {{ jobBreakdown.total_defects.toLocaleString() }} 项
          </span>
        </div>
      </header>

      <div class="insights-job-grid">
        <div class="insights-rule-list">
          <button
            v-for="rule in topJobRules"
            :key="rule.rule_id"
            type="button"
            class="insights-rule-row"
            :class="{ 'is-active': selectedJobRuleId === rule.rule_id }"
            @click="toggleJobRuleFilter(rule.rule_id)"
          >
            <div class="insights-rule-head">
              <span class="insights-rule-id">{{ rule.rule_id }}</span>
              <span class="insights-rule-name">{{ rule.rule_name || rule.rule_id }}</span>
              <strong
                class="insights-rate"
                :class="{ 'is-danger': rule.non_compliant > 0 }"
              >
                {{ formatPercent(rule.defect_rate) }}
              </strong>
            </div>
            <div class="insights-bar-track">
              <i
                class="insights-bar-fill is-danger"
                :style="{ width: `${Math.min(100, Math.round(rule.defect_rate * 100))}%` }"
              />
            </div>
            <div class="insights-rule-foot">
              <span>不合规 {{ rule.non_compliant }}</span>
              <span>合规 {{ rule.compliant }}</span>
              <span v-if="!confirmedResultsOnly">数据不足 {{ rule.data_gap }}</span>
              <span>Token {{ formatCompactNumber(rule.tokens_total) }}</span>
            </div>
          </button>
        </div>

        <div class="insights-items-pane">
          <div class="insights-items-toolbar">
            <div class="insights-status-tabs">
              <button
                v-for="tab in jobStatusTabs"
                :key="tab.value"
                type="button"
                class="insights-tab-btn"
                :class="{ 'is-active': jobItemStatus === tab.value }"
                @click="selectJobItemStatus(tab.value)"
              >
                {{ tab.label }}
              </button>
            </div>
            <span class="insights-page-summary">
              共 {{ jobItemsPage?.total.toLocaleString() || 0 }} 条
            </span>
          </div>

          <div
            v-if="jobItemsLoading"
            class="insights-empty-note"
          >
            正在读取任务明细...
          </div>
          <div
            v-else-if="jobItemsPage && jobItemsPage.items.length"
            class="insights-items-table-wrap"
          >
            <table class="insights-table">
              <thead>
                <tr>
                  <th>规则编号</th>
                  <th>科室</th>
                  <th>判定状态</th>
                  <th>原因码</th>
                  <th class="is-num">
                    耗时(s)
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="item in jobItemsPage.items"
                  :key="item.id"
                >
                  <td class="is-mono">
                    {{ item.rule_id }}
                  </td>
                  <td>{{ item.department || '-' }}</td>
                  <td>
                    <span
                      class="insights-status-pill"
                      :class="`is-${item.business_status || item.status}`"
                    >
                      {{ item.business_reason_summary || item.business_status_label || statusLabel(item.status) }}
                    </span>
                  </td>
                  <td class="is-mono is-muted">
                    {{ item.reason_code || '-' }}
                  </td>
                  <td class="is-num is-mono">
                    {{ Number(item.duration_seconds || 0).toFixed(2) }}
                  </td>
                </tr>
              </tbody>
            </table>
            <div
              v-if="jobItemsTotalPages > 1"
              class="insights-pager"
            >
              <a-button
                size="small"
                :disabled="jobItemsPageNum <= 1"
                @click="changeJobItemsPage(jobItemsPageNum - 1)"
              >
                上一页
              </a-button>
              <span>{{ jobItemsPageNum }} / {{ jobItemsTotalPages }}</span>
              <a-button
                size="small"
                :disabled="jobItemsPageNum >= jobItemsTotalPages"
                @click="changeJobItemsPage(jobItemsPageNum + 1)"
              >
                下一页
              </a-button>
            </div>
          </div>
          <div
            v-else
            class="insights-empty-note"
          >
            当前筛选条件下暂无任务明细
          </div>
        </div>
      </div>
    </div>

    <div
      class="insights-grid"
      :class="{ 'is-single': !showLlmPanel }"
    >
      <article
        class="insights-surface insights-panel"
        data-testid="indexed-department-summary"
      >
        <header class="insights-panel-header">
          <div>
            <p class="insights-eyebrow">
              SQL 索引直读聚合
            </p>
            <h2>规范科室缺陷率排行</h2>
          </div>
          <span class="insights-note">
            覆盖 {{ deptTotalItems.toLocaleString() }} 条质控明细
          </span>
        </header>

        <div
          v-if="deptLoading"
          class="insights-empty-note"
        >
          正在汇总规范科室缺陷率...
        </div>
        <div
          v-else-if="topDepartments.length"
          class="insights-dept-list"
        >
          <button
            v-for="row in topDepartments"
            :key="`${row.institute_id}-${row.department}`"
            type="button"
            class="insights-dept-row"
            @click="emit('selectDepartment', row.department)"
          >
            <div class="insights-dept-head">
              <span class="insights-dept-name">{{ row.department || '未标注科室' }}</span>
              <span class="insights-dept-metrics">
                <strong>{{ formatPercent(row.defect_rate) }}</strong>
                <small>
                  缺陷 {{ row.defect_items.toLocaleString() }} / 有效 {{ row.evaluated_items.toLocaleString() }}
                </small>
                <small
                  v-if="!confirmedResultsOnly && row.data_gap_items > 0"
                  class="is-warn"
                >
                  缺口 {{ row.data_gap_items.toLocaleString() }}
                </small>
              </span>
            </div>
            <div class="insights-bar-track">
              <i
                class="insights-bar-fill is-danger"
                :style="{ width: `${Math.min(100, Math.round(row.defect_rate * 100))}%` }"
              />
            </div>
          </button>
        </div>
        <div
          v-else
          class="insights-empty-note"
        >
          当前条件下暂无规范化科室汇总数据
        </div>
      </article>

      <article
        v-if="showLlmPanel"
        class="insights-surface insights-panel"
        data-testid="indexed-llm-daily-stats"
      >
        <header class="insights-panel-header">
          <div>
            <p class="insights-eyebrow">
              模型观测日汇总
            </p>
            <h2>大模型调用趋势与消耗</h2>
          </div>
          <div class="insights-window-switch">
            <button
              v-for="opt in llmWindowOptions"
              :key="opt"
              type="button"
              class="insights-tab-btn"
              :class="{ 'is-active': llmDays === opt }"
              @click="selectLlmDays(opt)"
            >
              近 {{ opt }} 天
            </button>
          </div>
        </header>

        <div
          v-if="llmLoading"
          class="insights-empty-note"
        >
          正在读取模型调用日汇总...
        </div>
        <template v-else-if="llmStats">
          <div class="insights-kpi-strip">
            <div class="insights-kpi-cell">
              <span>总调用</span>
              <strong>{{ llmStats.summary.total_calls.toLocaleString() }}</strong>
            </div>
            <div class="insights-kpi-cell">
              <span>成功率</span>
              <strong class="is-ok">{{ formatPercent(llmStats.summary.success_rate) }}</strong>
            </div>
            <div class="insights-kpi-cell">
              <span>累计 Token</span>
              <strong>{{ formatCompactNumber(llmStats.summary.total_tokens) }}</strong>
            </div>
            <div class="insights-kpi-cell">
              <span>平均耗时</span>
              <strong>{{ formatLatencySeconds(llmStats.summary.avg_latency_ms) }}</strong>
            </div>
          </div>

          <div
            v-if="llmDailySeries.length"
            class="insights-sparkline"
            role="img"
            aria-label="近期大模型每日调用趋势"
          >
            <div
              v-for="day in llmDailySeries"
              :key="day.stat_date"
              class="insights-spark-col"
              :title="`${day.stat_date}: ${day.total_calls} 次调用, ${formatCompactNumber(day.total_tokens)} tokens`"
            >
              <span class="insights-spark-val">{{ formatCompactNumber(day.total_calls) }}</span>
              <div class="insights-spark-track">
                <i :style="{ height: `${sparkPercent(day.total_calls)}%` }" />
              </div>
              <small>{{ day.stat_date.slice(5) }}</small>
            </div>
          </div>

          <div
            v-if="llmTopModels.length"
            class="insights-model-list"
          >
            <div
              v-for="m in llmTopModels"
              :key="m.model"
              class="insights-model-row"
            >
              <span class="insights-model-name">{{ m.model || '未标记模型' }}</span>
              <span class="insights-model-meta">
                {{ m.total_calls.toLocaleString() }} 次 / {{ formatCompactNumber(m.total_tokens) }} tok
              </span>
            </div>
          </div>
        </template>
      </article>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  fetchDepartmentDefectSummary,
  fetchJobEvaluationItems,
  fetchJobRuleBreakdown,
  fetchLlmDailyStats,
  type DepartmentDefectGroup,
  type JobEvaluationItemsPage,
  type JobRuleBreakdownResponse,
  type LlmDailyStatsResponse,
} from '@/api/qcAnalytics'

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const props = withDefaults(
  defineProps<{
    department?: string
    jobId?: string
    ruleSetKey?: string
    days?: number
    confirmedResultsOnly?: boolean
  }>(),
  {
    department: undefined,
    jobId: '',
    ruleSetKey: 'luxian_0609_qc_v1',
    days: undefined,
    confirmedResultsOnly: false,
  },
)

const emit = defineEmits<{
  (e: 'selectDepartment', department: string): void
}>()

const deptLoading = ref(false)
const deptGroups = ref<DepartmentDefectGroup[]>([])

const llmLoading = ref(false)
const llmStats = ref<LlmDailyStatsResponse | null>(null)
const llmForbidden = ref(false)
const llmDays = ref<number>(30)
const llmWindowOptions = [30, 90, 365] as const

const jobBreakdown = ref<JobRuleBreakdownResponse | null>(null)
const jobItemsPage = ref<JobEvaluationItemsPage | null>(null)
const jobItemsLoading = ref(false)
const selectedJobRuleId = ref<string>('')
const jobItemStatus = ref<string>('non_compliant')
const jobItemsPageNum = ref<number>(1)

let deptAbort: AbortController | null = null
let llmAbort: AbortController | null = null
let jobAbort: AbortController | null = null
let jobItemsAbort: AbortController | null = null
let jobItemsSeq = 0

const hasValidJobId = computed(() => UUID_RE.test((props.jobId || '').trim()))

const jobStatusTabs = computed(() => {
  const base = [
    { value: 'non_compliant', label: '不合规' },
    { value: 'compliant', label: '合规' },
    { value: '', label: '全部' },
  ]
  if (!props.confirmedResultsOnly) {
    base.splice(1, 0, { value: 'data_gap', label: '数据不足' })
  }
  return base
})

const topDepartments = computed(() =>
  [...deptGroups.value]
    .filter((row) => row.evaluated_items > 0)
    .sort((a, b) => b.defect_rate - a.defect_rate || b.defect_items - a.defect_items)
    .slice(0, 8),
)

const deptTotalItems = computed(() =>
  deptGroups.value.reduce((acc, row) => acc + Number(row.total_items || 0), 0),
)

const showLlmPanel = computed(
  () => !llmForbidden.value && (llmLoading.value || (llmStats.value?.summary.total_calls ?? 0) > 0),
)

const llmDailySeries = computed(() => {
  if (!llmStats.value) return []
  const byDate = new Map<string, { stat_date: string; total_calls: number; total_tokens: number }>()
  for (const row of llmStats.value.items) {
    const existing = byDate.get(row.stat_date) || {
      stat_date: row.stat_date,
      total_calls: 0,
      total_tokens: 0,
    }
    existing.total_calls += row.total_calls
    existing.total_tokens += row.total_tokens
    byDate.set(row.stat_date, existing)
  }
  return [...byDate.values()]
    .sort((a, b) => a.stat_date.localeCompare(b.stat_date))
    .slice(-14)
})

const llmTopModels = computed(() => {
  if (!llmStats.value) return []
  const byModel = new Map<string, { model: string; total_calls: number; total_tokens: number }>()
  for (const row of llmStats.value.items) {
    const key = row.model || '未标记模型'
    const existing = byModel.get(key) || { model: key, total_calls: 0, total_tokens: 0 }
    existing.total_calls += row.total_calls
    existing.total_tokens += row.total_tokens
    byModel.set(key, existing)
  }
  return [...byModel.values()]
    .sort((a, b) => b.total_calls - a.total_calls)
    .slice(0, 4)
})

const topJobRules = computed(() => (jobBreakdown.value?.rules || []).slice(0, 8))

const jobItemsTotalPages = computed(() => {
  const total = jobItemsPage.value?.total || 0
  const size = jobItemsPage.value?.page_size || 10
  return Math.max(1, Math.ceil(total / size))
})

function formatPercent(ratio: number): string {
  const val = Number.isFinite(ratio) ? ratio * 100 : 0
  return `${val.toFixed(1)}%`
}

function formatCompactNumber(value: number): string {
  const n = Number(value || 0)
  if (n >= 100_000_000) return `${(n / 100_000_000).toFixed(2)}亿`
  if (n >= 10_000) return `${(n / 10_000).toFixed(1)}万`
  return n.toLocaleString()
}

function formatLatencySeconds(ms: number): string {
  const n = Number(ms || 0)
  return `${(n / 1000).toFixed(2)}s`
}

function sparkPercent(calls: number): number {
  const maxVal = Math.max(1, ...llmDailySeries.value.map((d) => d.total_calls))
  return Math.min(100, Math.max(10, Math.round((calls / maxVal) * 100)))
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    non_compliant: '不合规',
    compliant: '合规',
    data_gap: '数据不足',
    not_applicable: '不适用',
    not_executed: '未执行',
    uncertain: '需人工复核',
    manual_review: '需人工复核',
    evaluation_pending: '暂未到评价时点',
    technical_error: '技术异常',
  }
  return map[status] || status
}

async function loadDepartmentSummary() {
  deptAbort?.abort()
  const controller = new AbortController()
  deptAbort = controller
  deptLoading.value = true
  try {
    const res = await fetchDepartmentDefectSummary(
      {
        department: props.department || undefined,
        rule_set_key: props.ruleSetKey || undefined,
        days: props.days,
      },
      controller.signal,
    )
    if (controller.signal.aborted) return
    deptGroups.value = res?.groups || []
  } catch {
    if (!controller.signal.aborted) {
      deptGroups.value = []
    }
  } finally {
    if (deptAbort === controller) {
      deptAbort = null
      deptLoading.value = false
    }
  }
}

async function loadLlmStats() {
  llmAbort?.abort()
  const controller = new AbortController()
  llmAbort = controller
  llmLoading.value = true
  try {
    const res = await fetchLlmDailyStats({ days: llmDays.value }, controller.signal)
    if (controller.signal.aborted) return
    llmStats.value = res
    llmForbidden.value = res === null
  } catch {
    if (!controller.signal.aborted) {
      llmStats.value = null
      llmForbidden.value = true
    }
  } finally {
    if (llmAbort === controller) {
      llmAbort = null
      llmLoading.value = false
    }
  }
}

async function loadJobItems() {
  const reqSeq = ++jobItemsSeq
  jobItemsAbort?.abort()
  const trimmed = (props.jobId || '').trim()
  if (!UUID_RE.test(trimmed)) {
    jobItemsAbort = null
    jobItemsPage.value = null
    jobItemsLoading.value = false
    return
  }
  const controller = new AbortController()
  jobItemsAbort = controller
  jobItemsLoading.value = true
  try {
    const res = await fetchJobEvaluationItems(
      trimmed,
      {
        department: props.department || undefined,
        rule_id: selectedJobRuleId.value || undefined,
        status: jobItemStatus.value || undefined,
        page: jobItemsPageNum.value,
        page_size: 10,
      },
      controller.signal,
    )
    if (controller.signal.aborted || reqSeq !== jobItemsSeq) return
    jobItemsPage.value = res
  } catch {
    if (!controller.signal.aborted && reqSeq === jobItemsSeq) {
      jobItemsPage.value = null
    }
  } finally {
    if (reqSeq === jobItemsSeq) {
      jobItemsAbort = null
      jobItemsLoading.value = false
    }
  }
}

async function loadJobAnalytics() {
  jobAbort?.abort()
  jobItemsAbort?.abort()
  jobItemsAbort = null
  jobItemsSeq += 1
  jobItemsLoading.value = false
  const trimmed = (props.jobId || '').trim()
  if (!UUID_RE.test(trimmed)) {
    jobBreakdown.value = null
    jobItemsPage.value = null
    return
  }
  const controller = new AbortController()
  jobAbort = controller
  try {
    const res = await fetchJobRuleBreakdown(trimmed, controller.signal)
    if (controller.signal.aborted) return
    jobBreakdown.value = res
    selectedJobRuleId.value = ''
    jobItemsPageNum.value = 1
    await loadJobItems()
  } catch {
    if (!controller.signal.aborted) {
      jobBreakdown.value = null
      jobItemsPage.value = null
    }
  }
}

function selectLlmDays(days: number) {
  if (llmDays.value === days) return
  llmDays.value = days
  void loadLlmStats()
}

function toggleJobRuleFilter(ruleId: string) {
  selectedJobRuleId.value = selectedJobRuleId.value === ruleId ? '' : ruleId
  jobItemsPageNum.value = 1
  void loadJobItems()
}

function selectJobItemStatus(nextStatus: string) {
  jobItemStatus.value = nextStatus
  jobItemsPageNum.value = 1
  void loadJobItems()
}

function changeJobItemsPage(nextPage: number) {
  jobItemsPageNum.value = nextPage
  void loadJobItems()
}

watch(
  () => [props.department, props.ruleSetKey, props.days],
  ([nextDept], [prevDept]) => {
    void loadDepartmentSummary()
    if (nextDept !== prevDept && hasValidJobId.value) {
      jobItemsPageNum.value = 1
      void loadJobItems()
    }
  },
)

watch(
  () => props.jobId,
  () => {
    void loadJobAnalytics()
  },
)

onMounted(() => {
  void loadDepartmentSummary()
  void loadLlmStats()
  if (hasValidJobId.value) {
    void loadJobAnalytics()
  }
})

onBeforeUnmount(() => {
  deptAbort?.abort()
  llmAbort?.abort()
  jobAbort?.abort()
  jobItemsAbort?.abort()
})
</script>

<style scoped>
.indexed-insights-root {
  display: grid;
  gap: 16px;
}

.insights-surface {
  background: rgba(255, 255, 255, 0.88);
  border: 1px solid rgba(0, 0, 0, 0.08);
  border-radius: 18px;
  box-shadow: 0 2px 12px rgba(15, 23, 42, 0.035);
}

.insights-panel {
  padding: 20px 22px;
}

.insights-grid {
  display: grid;
  gap: 16px;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.insights-grid.is-single {
  grid-template-columns: minmax(0, 1fr);
}

.insights-panel-header {
  align-items: flex-start;
  display: flex;
  gap: 12px;
  justify-content: space-between;
  margin-bottom: 16px;
}

.insights-eyebrow {
  color: #0a6cff;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  margin: 0;
}

.insights-panel-header h2 {
  color: #1d1d1f;
  font-size: 16px;
  font-weight: 700;
  margin: 2px 0 0;
}

.insights-note {
  color: #64748b;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.insights-meta-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.insights-chip {
  background: #f1f5f9;
  border-radius: 999px;
  color: #334155;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  padding: 2px 10px;
}

.insights-chip.is-danger {
  background: #fef2f2;
  color: #dc2626;
}

.insights-dept-list {
  display: grid;
  gap: 10px;
}

.insights-dept-row,
.insights-rule-row {
  background: transparent;
  border: 1px solid transparent;
  border-radius: 10px;
  box-sizing: border-box;
  cursor: pointer;
  display: grid;
  gap: 6px;
  max-width: 100%;
  min-width: 0;
  overflow: hidden;
  padding: 8px 10px;
  text-align: left;
  transition: background-color 0.15s ease, border-color 0.15s ease;
  width: 100%;
}

.insights-dept-row:hover,
.insights-rule-row:hover {
  background: rgba(10, 108, 255, 0.04);
  border-color: rgba(10, 108, 255, 0.16);
}

.insights-rule-row.is-active {
  background: rgba(10, 108, 255, 0.08);
  border-color: rgba(10, 108, 255, 0.35);
}

.insights-dept-head {
  align-items: baseline;
  display: flex;
  gap: 8px;
  justify-content: space-between;
}

.insights-dept-name {
  color: #1d1d1f;
  font-size: 13px;
  font-weight: 600;
}

.insights-dept-metrics {
  align-items: baseline;
  display: flex;
  font-variant-numeric: tabular-nums;
  gap: 8px;
}

.insights-dept-metrics strong {
  color: #dc2626;
  font-size: 13px;
}

.insights-dept-metrics small {
  color: #64748b;
  font-size: 11px;
}

.insights-dept-metrics small.is-warn {
  color: #d97706;
}

.insights-bar-track {
  background: #f1f5f9;
  border-radius: 999px;
  height: 6px;
  overflow: hidden;
  width: 100%;
}

.insights-bar-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
}

.insights-bar-fill.is-danger {
  background: linear-gradient(90deg, #f87171, #ef4444);
}

.insights-window-switch,
.insights-status-tabs {
  display: flex;
  gap: 4px;
}

.insights-tab-btn {
  background: #f1f5f9;
  border: none;
  border-radius: 8px;
  color: #475569;
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  padding: 4px 10px;
}

.insights-tab-btn.is-active {
  background: #0a6cff;
  color: #ffffff;
}

.insights-kpi-strip {
  display: grid;
  gap: 10px;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  margin-bottom: 16px;
}

.insights-kpi-cell {
  background: #f8fafc;
  border: 1px solid rgba(15, 23, 42, 0.06);
  border-radius: 12px;
  padding: 10px 12px;
}

.insights-kpi-cell span {
  color: #64748b;
  display: block;
  font-size: 11px;
}

.insights-kpi-cell strong {
  color: #1d1d1f;
  display: block;
  font-size: 17px;
  font-variant-numeric: tabular-nums;
  margin-top: 2px;
}

.insights-kpi-cell strong.is-ok {
  color: #059669;
}

.insights-sparkline {
  align-items: flex-end;
  display: grid;
  gap: 6px;
  grid-auto-columns: minmax(0, 1fr);
  grid-auto-flow: column;
  height: 120px;
  margin-bottom: 14px;
}

.insights-spark-col {
  align-items: center;
  display: flex;
  flex-direction: column;
  gap: 4px;
  height: 100%;
  justify-content: flex-end;
}

.insights-spark-val {
  color: #475569;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}

.insights-spark-track {
  align-items: flex-end;
  background: #f1f5f9;
  border-radius: 6px;
  display: flex;
  flex: 1;
  max-width: 24px;
  overflow: hidden;
  width: 100%;
}

.insights-spark-track i {
  background: linear-gradient(180deg, #3b82f6, #0a6cff);
  border-radius: 6px;
  display: block;
  width: 100%;
}

.insights-spark-col small {
  color: #94a3b8;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}

.insights-model-list {
  border-top: 1px solid rgba(0, 0, 0, 0.06);
  display: grid;
  gap: 6px;
  padding-top: 12px;
}

.insights-model-row {
  align-items: center;
  display: flex;
  font-size: 12px;
  justify-content: space-between;
}

.insights-model-name {
  color: #334155;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-weight: 600;
}

.insights-model-meta {
  color: #64748b;
  font-variant-numeric: tabular-nums;
}

.insights-job-grid {
  align-items: start;
  display: grid;
  gap: 20px;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
}

.insights-rule-list {
  display: grid;
  gap: 8px;
  min-width: 0;
  overflow: hidden;
}

.insights-rule-head {
  align-items: baseline;
  display: flex;
  gap: 8px;
  min-width: 0;
  overflow: hidden;
}

.insights-rule-id {
  color: #0a6cff;
  flex: 0 0 auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  font-weight: 700;
}

.insights-rule-name {
  color: #334155;
  flex: 1 1 auto;
  font-size: 12px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.insights-rate {
  color: #475569;
  flex: 0 0 auto;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.insights-rate.is-danger {
  color: #dc2626;
}

.insights-rule-foot {
  color: #64748b;
  display: flex;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  gap: 10px;
}

.insights-items-pane {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.insights-items-toolbar {
  align-items: center;
  display: flex;
  justify-content: space-between;
}

.insights-page-summary {
  color: #64748b;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.insights-items-table-wrap {
  overflow-x: auto;
}

.insights-table {
  border-collapse: collapse;
  font-size: 12px;
  width: 100%;
}

.insights-table th,
.insights-table td {
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
  padding: 7px 8px;
  text-align: left;
}

.insights-table th {
  color: #64748b;
  font-weight: 600;
}

.insights-table .is-num {
  text-align: right;
}

.insights-table .is-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.insights-table .is-muted {
  color: #64748b;
}

.insights-status-pill {
  border-radius: 999px;
  display: inline-block;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 8px;
}

.insights-status-pill.is-non_compliant {
  background: #fef2f2;
  color: #dc2626;
}

.insights-status-pill.is-compliant {
  background: #ecfdf5;
  color: #059669;
}

.insights-status-pill.is-data_gap {
  background: #fffbeb;
  color: #d97706;
}

.insights-pager {
  align-items: center;
  display: flex;
  font-size: 12px;
  gap: 10px;
  justify-content: flex-end;
  margin-top: 10px;
}

.insights-empty-note {
  color: #64748b;
  font-size: 13px;
  padding: 20px 0;
  text-align: center;
}

@media (max-width: 980px) {
  .insights-grid,
  .insights-job-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .insights-kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
