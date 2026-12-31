<template>
  <section
    class="rqa-shell"
    aria-label="运行病历质控任务记录"
    data-testid="running-qc-tasks-tab"
  >
    <div class="mq-card rqa-toolbar-card">
      <div class="rqa-toolbar-row">
        <div class="rqa-toolbar-left">
          <Select
            v-model:value="triggerMode"
            aria-label="触发方式筛选"
            style="width: 148px"
            :options="triggerOptions"
            @change="loadTasks"
          />
          <Select
            v-model:value="taskStatus"
            aria-label="任务状态筛选"
            style="width: 148px"
            :options="statusOptions"
            @change="loadTasks"
          />
          <RangePicker
            :value="dateRange || undefined"
            value-format="YYYY-MM-DD"
            format="YYYY-MM-DD"
            allow-clear
            :placeholder="['开始日期', '结束日期']"
            @update:value="handleDateRangeChange"
          />
          <button
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="loading"
            @click="loadTasks"
          >
            查询
          </button>
          <button
            type="button"
            class="mq-btn"
            :disabled="loading"
            @click="resetFilters"
          >
            重置
          </button>
        </div>

        <div class="rqa-toolbar-right">
          <span
            v-if="canViewSchedule && scheduleSummary"
            class="rqa-pill rqa-pill--brand"
          >
            凌晨自动质控：{{ scheduleSummary.enabled ? `已启用（${scheduleSummary.run_time}）` : `未启用（默认 ${scheduleSummary.run_time}）` }}
          </span>
        </div>
      </div>

      <div class="rqa-banner rqa-banner--info">
        <span class="rqa-banner__badge">统计说明</span>
        <span class="rqa-banner__body">
          正式与试评分开统计。失败重试与手动复查保留记录，不重复计入。
        </span>
      </div>
    </div>

    <div class="mq-card rqa-panel">
      <div class="rqa-panel__head">
        <div>
          <h2 class="rqa-panel__title">
            任务记录
          </h2>
          <span class="rqa-panel__hint">
            显示 {{ visibleTasks.length }} / {{ tasksData?.total ?? '—' }} 条 · {{ tasksData?.official_date_count ?? '—' }} 个正式统计日
            <template v-if="!officialOnly && tasksData?.trial_date_count != null">
              · {{ tasksData.trial_date_count }} 个试评日
            </template>
          </span>
        </div>
        <label class="rqa-official-only">
          <input
            v-model="officialOnly"
            type="checkbox"
            data-testid="running-qc-official-only"
          >
          只看正式批次
        </label>
      </div>

      <Alert
        v-if="loadError"
        type="error"
        :message="loadError"
        show-icon
      />

      <Spin
        v-else
        :spinning="loading"
        tip="正在加载运行质控任务记录…"
      >
        <div
          v-if="visibleTasks.length > 0"
          class="rqa-table-wrap"
        >
          <table
            class="rqa-table rqa-tasks-table"
            data-testid="running-qc-tasks-table"
          >
            <thead>
              <tr>
                <th>质控日</th>
                <th>任务批次</th>
                <th>统计口径</th>
                <th>执行状态</th>
                <th>纳入 / 完成</th>
                <th>问题病历</th>
                <th>问题变化（项）</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="task in visibleTasks"
                :key="task.id"
                :data-testid="`running-qc-task-row-${task.id}`"
              >
                <td class="mq-mono">
                  {{ task.qc_date }}
                  <div class="rqa-panel__hint">
                    截至 {{ formatRunningQcTimestamp(task.evaluation_cutoff) }}
                  </div>
                </td>
                <td>
                  <div style="display: flex; flex-direction: column; gap: 3px">
                    <span
                      class="rqa-pill"
                      :class="rolePillClass(task.batch_role)"
                    >
                      {{ task.batch_role_label }}
                    </span>
                    <span class="rqa-panel__hint">{{ task.version_relation }}</span>
                  </div>
                </td>
                <td>
                  <span
                    class="rqa-pill"
                    :class="{ 'rqa-pill--success': isOfficialTask(task), 'rqa-pill--warning': taskCohort(task) === 'trial' }"
                  >
                    {{ taskStatisticsLabel(task) }}
                  </span>
                </td>
                <td>
                  <div>{{ task.trigger_mode === 'scheduled' ? '凌晨定时' : '手动复查' }}</div>
                  <span
                    class="rqa-pill"
                    :class="statusPillClass(task.task_status)"
                  >
                    {{ statusLabel(task.task_status) }}
                  </span>
                </td>
                <td>
                  <template v-if="task.scope_unverifiable || task.enrolled_cases === null">
                    <span
                      class="rqa-pill rqa-pill--warning"
                      :title="task.scope_visibility_note || '缺少逐例明细，无法拆分到当前权限范围'"
                    >
                      无法核实
                    </span>
                  </template>
                  <template v-else>
                    {{ task.enrolled_cases }} / {{ task.completed_cases ?? '—' }}
                    <template v-if="!confirmedResultsOnly && ((task.partial_completed_cases ?? 0) > 0 || (task.failed_cases ?? 0) > 0)">
                      <span class="rqa-panel__hint">
                        （部分 {{ task.partial_completed_cases ?? 0 }} · 失败 {{ task.failed_cases ?? 0 }}）
                      </span>
                    </template>
                  </template>
                </td>
                <td>{{ task.scope_unverifiable || task.confirmed_issue_cases === null ? '—' : task.confirmed_issue_cases }}</td>
                <td>
                  <template v-if="task.scope_unverifiable || task.new_issues === null">
                    <span class="rqa-panel__hint">缺逐例明细</span>
                  </template>
                  <template v-else>
                    <span class="rqa-pill rqa-pill--danger">新增 {{ task.new_issues }}</span>
                    <span
                      class="rqa-pill rqa-pill--warning"
                      style="margin-left: 4px"
                    >持续 {{ task.persisting_issues ?? 0 }}</span>
                    <span
                      class="rqa-pill rqa-pill--success"
                      style="margin-left: 4px"
                    >已整改 {{ task.rectified_issues ?? 0 }}</span>
                  </template>
                </td>
                <td>
                  <button
                    type="button"
                    class="mq-btn"
                    :data-testid="`running-qc-task-inspect-${task.qc_date}`"
                    @click="emit('inspect-date', task.qc_date, taskCohort(task))"
                  >
                    查看当日统计
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <Empty
          v-else
          :image="Empty.PRESENTED_IMAGE_SIMPLE"
          :description="officialOnly ? '当前筛选范围内无正式批次' : '暂无运行病历质控任务记录'"
        />
      </Spin>
    </div>
  </section>
</template>

<script setup lang="ts">
import { Alert, Empty, RangePicker, Select, Spin } from 'ant-design-vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  fetchRunningQcTasks,
  type RunningCohortMode,
  type RunningQcTaskRecord,
  type RunningQcTasksResponse,
} from '@/services/running-qc-analytics-service'
import { formatRunningQcTimestamp } from '@/services/running-qc-service'

const props = defineProps<{
  sourceId?: string
  confirmedResultsOnly: boolean
  canViewSchedule?: boolean
  refreshToken?: number
}>()

const emit = defineEmits<{
  (e: 'inspect-date', qcDate: string, cohort: RunningCohortMode): void
}>()

const triggerMode = ref('')
const taskStatus = ref('')
const dateRange = ref<[string, string] | null>(null)
const loading = ref(false)
const loadError = ref('')
const tasksData = ref<RunningQcTasksResponse | null>(null)
let abortController: AbortController | undefined

const triggerOptions = [
  { value: '', label: '全部触发方式' },
  { value: 'scheduled', label: '凌晨定时自动' },
  { value: 'manual', label: '手动补充复查' },
]

const statusOptions = [
  { value: '', label: '全部任务状态' },
  { value: 'completed', label: '已完成' },
  { value: 'partial_failed', label: '部分完成' },
  { value: 'failed', label: '执行失败' },
]

function taskCohort(task: RunningQcTaskRecord): RunningCohortMode {
  if (task.cohort_mode) return task.cohort_mode
  if (task.batch_role === 'trial' || task.is_trial) return 'trial'
  return task.formal_cases === 0 && (task.trial_cases ?? 0) > 0 ? 'trial' : 'formal'
}

function isOfficialTask(task: RunningQcTaskRecord): boolean {
  return taskCohort(task) === 'formal' && task.included_in_official_stats
}

function taskStatisticsLabel(task: RunningQcTaskRecord): string {
  if (isOfficialTask(task)) {
    return task.included_in_trial_stats ? '正式与试评分列' : '计入正式统计'
  }
  if (task.included_in_trial_stats) return '计入试评统计'
  return taskCohort(task) === 'trial' ? '试评不重复计入' : '不重复计入'
}

const officialOnly = ref(false)
const visibleTasks = computed(() => {
  const items = tasksData.value?.items ?? []
  return officialOnly.value ? items.filter(isOfficialTask) : items
})

const scheduleSummary = computed(() => tasksData.value?.schedule ?? null)

function handleDateRangeChange(value: unknown) {
  if (Array.isArray(value) && value.length === 2 && value[0] && value[1]) {
    dateRange.value = [String(value[0]), String(value[1])]
  } else {
    dateRange.value = null
  }
}

function resetFilters() {
  officialOnly.value = false
  triggerMode.value = ''
  taskStatus.value = ''
  dateRange.value = null
  void loadTasks()
}

async function loadTasks() {
  abortController?.abort()
  abortController = new AbortController()
  loading.value = true
  loadError.value = ''
  try {
    const res = await fetchRunningQcTasks(
      {
        source_id: props.sourceId || undefined,
        start_date: dateRange.value?.[0],
        end_date: dateRange.value?.[1],
        trigger_mode: triggerMode.value || undefined,
        task_status: taskStatus.value || undefined,
      },
      { signal: abortController.signal },
    )
    if (res.aborted) return
    if (res.success && res.data) {
      tasksData.value = res.data
    } else {
      loadError.value = res.message || '加载运行病历质控任务记录失败'
    }
  } finally {
    loading.value = false
  }
}

function rolePillClass(role: string): string {
  if (role === 'official') return 'rqa-pill--brand'
  if (role === 'supplemental') return 'rqa-pill--success'
  return 'rqa-pill--warning'
}

function statusPillClass(status: string): string {
  if (status === 'completed') return 'rqa-pill--success'
  if (status === 'partial_failed') return 'rqa-pill--warning'
  if (status === 'failed') return 'rqa-pill--danger'
  return ''
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    completed: '已完成',
    partial_failed: '部分完成',
    failed: '失败',
    running: '执行中',
  }
  return map[status] ?? status
}

watch(
  () => [props.sourceId, props.refreshToken],
  () => {
    void loadTasks()
  },
)

onMounted(() => {
  void loadTasks()
})

onBeforeUnmount(() => {
  abortController?.abort()
})
</script>

<style scoped src="../../styles/running-qc-analytics.css" />
