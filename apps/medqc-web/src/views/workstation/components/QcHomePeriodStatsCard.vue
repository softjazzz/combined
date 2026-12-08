<template>
  <section
    class="mq-card qc-period-card"
    :class="{ 'is-refreshing': isRefreshing }"
    data-testid="home-period-stats"
    aria-labelledby="qc-period-stats-title"
    :aria-busy="isRefreshing ? 'true' : undefined"
  >
    <header class="qc-period-head">
      <div class="qc-period-head__copy">
        <div class="qc-period-head__title-row">
          <h2
            id="qc-period-stats-title"
            class="qc-period-head__title"
          >
            近期质控统计
          </h2>
        </div>
        <p class="qc-period-head__sub">
          {{ subtitleText }}
        </p>
      </div>

      <div class="qc-period-head__controls">
        <div
          class="mq-segmented mq-segmented--sm"
          role="group"
          aria-label="统计周期"
        >
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': period === 'today' }"
            :aria-pressed="period === 'today'"
            data-testid="period-toggle-today"
            @click="selectPeriod('today')"
          >
            今日
          </button>
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': period === 'last_7d' }"
            :aria-pressed="period === 'last_7d'"
            data-testid="period-toggle-last7d"
            @click="selectPeriod('last_7d')"
          >
            近7天
          </button>
        </div>
        <button
          type="button"
          class="qc-period-head__link"
          data-testid="period-open-analytics"
          title="完整分析页按质控事件累计，与本卡片按病历最新结果去重口径略有差异"
          :disabled="!canOpenFullAnalytics"
          @click="openFullAnalytics"
        >
          查看完整分析
        </button>
      </div>
    </header>

    <div
      v-if="loadError"
      class="qc-period-state"
      data-testid="period-stats-error"
      role="alert"
    >
      <div class="qc-period-state__copy">
        <strong>暂时无法加载近期质控统计</strong>
        <span>首页其余全量汇总仍可正常查看，可稍后重试本模块。</span>
      </div>
      <div class="qc-period-state__actions">
        <button
          type="button"
          class="qc-period-btn"
          data-testid="period-stats-retry"
          @click="void fetchPeriodStats()"
        >
          重试
        </button>
      </div>
    </div>

    <div
      v-else-if="loading && !stats"
      class="qc-period-skeleton"
      data-testid="period-stats-loading"
      aria-busy="true"
    >
      <div class="qc-period-skeleton__box" />
      <div class="qc-period-skeleton__box" />
      <div class="qc-period-skeleton__box" />
      <div class="qc-period-skeleton__box" />
    </div>

    <template v-else-if="stats">
      <div
        class="qc-period-kpis"
        data-testid="period-stats-kpis"
      >
        <div
          class="qc-period-kpi qc-period-kpi--brand"
          :class="{ 'is-zero': stats.kpis.qc_record_total === 0 }"
          data-testid="period-kpi-records"
        >
          <span class="qc-period-kpi__label">质控病历数</span>
          <strong class="qc-period-kpi__value">
            {{ stats.kpis.qc_record_total }}<small>份</small>
          </strong>
          <span class="qc-period-kpi__meta">{{ recordMetaText }}</span>
        </div>

        <div
          class="qc-period-kpi qc-period-kpi--danger"
          :class="{ 'is-zero': stats.kpis.problem_record_total === 0 }"
          data-testid="period-kpi-problems"
        >
          <span class="qc-period-kpi__label">确定问题病历</span>
          <strong class="qc-period-kpi__value">
            {{ stats.kpis.problem_record_total }}<small>份</small>
          </strong>
          <span class="qc-period-kpi__meta">
            {{ stats.kpis.qc_record_total > 0 ? `问题率 ${formatOneDecimal(stats.kpis.problem_rate)}%` : '暂无完成病历' }}
          </span>
        </div>

        <div
          class="qc-period-kpi qc-period-kpi--warning"
          :class="{ 'is-zero': stats.kpis.defect_total === 0 }"
          data-testid="period-kpi-defects"
        >
          <span class="qc-period-kpi__label">确定缺陷总数</span>
          <strong class="qc-period-kpi__value">
            {{ stats.kpis.defect_total }}<small>处</small>
          </strong>
          <span class="qc-period-kpi__meta">
            {{ stats.kpis.qc_record_total > 0 ? `篇均 ${stats.kpis.average_defect_count.toFixed(2)} 处` : '暂无缺陷记录' }}
          </span>
        </div>

        <div
          class="qc-period-kpi"
          :class="{ 'is-zero': stats.kpis.without_confirmed_problem_total === 0 }"
          data-testid="period-kpi-without-problem"
        >
          <span class="qc-period-kpi__label">无确定问题</span>
          <strong class="qc-period-kpi__value">
            {{ stats.kpis.without_confirmed_problem_total }}<small>份</small>
          </strong>
          <span class="qc-period-kpi__meta">最新权威结果未发现确定问题</span>
        </div>
      </div>

      <div
        v-if="isEmptyPeriod"
        class="qc-period-state"
        data-testid="period-stats-empty"
        role="status"
      >
        <div class="qc-period-state__copy">
          <strong>{{ period === 'today' ? '今日暂未产生已完成的病历质控记录' : '近7天暂未产生已完成的病历质控记录' }}</strong>
          <span>{{ period === 'today' ? '可切换到近7天查看近期趋势，或进入病历池发起质控。' : '可在病历池选择病历发起质控，完成后将自动纳入统计。' }}</span>
        </div>
        <div class="qc-period-state__actions">
          <button
            v-if="period === 'today'"
            type="button"
            class="qc-period-btn qc-period-btn--primary"
            data-testid="period-switch-to-7d"
            @click="selectPeriod('last_7d')"
          >
            查看近7天
          </button>
          <button
            type="button"
            class="qc-period-btn"
            @click="emit('open-record-pool')"
          >
            进入病历池
          </button>
        </div>
      </div>

      <div
        v-else
        class="qc-period-grid"
      >
        <div
          class="qc-period-block"
          data-testid="period-trend-block"
        >
          <div class="qc-period-block__head">
            <h3 class="qc-period-block__title">
              {{ period === 'today' ? '今日时段趋势' : '近7天日趋势' }}
            </h3>
            <div class="qc-period-legend">
              <span class="qc-period-legend__item">
                <i class="qc-period-legend__swatch qc-period-legend__swatch--records" />
                最新完成病历
              </span>
              <span class="qc-period-legend__item">
                <i class="qc-period-legend__swatch qc-period-legend__swatch--problem" />
                确定问题
              </span>
              <span
                v-if="hasRerunDelta"
                class="qc-period-legend__item"
              >
                <i class="qc-period-legend__swatch qc-period-legend__swatch--events" />
                完成份次
              </span>
            </div>
          </div>

          <div
            class="qc-period-bars"
            role="list"
            :aria-label="period === 'today' ? '今日各时段质控分布' : '近7天每日质控分布'"
          >
            <button
              v-for="item in stats.trend"
              :key="item.bucket"
              type="button"
              role="listitem"
              class="qc-period-bar"
              :class="{
                'is-today': period === 'last_7d' && item.is_today,
                'is-future': item.is_future,
                'is-selected': activeTrendBucket === item.bucket && !item.is_future,
              }"
              :disabled="item.is_future"
              :data-testid="`period-trend-bucket-${item.bucket}`"
              @mouseenter="!item.is_future && (activeTrendBucket = item.bucket)"
              @focus="!item.is_future && (activeTrendBucket = item.bucket)"
              @click="!item.is_future && (activeTrendBucket = item.bucket)"
            >
              <span
                class="qc-period-bar__count"
                :class="{ 'is-zero': item.is_future || item.latest_record_total === 0 }"
              >
                {{ item.is_future ? '未到' : item.latest_record_total }}
              </span>

              <div
                class="qc-period-bar__stage"
                aria-hidden="true"
              >
                <div
                  v-if="item.is_future"
                  class="qc-period-bar__future-box"
                />
                <template v-else>
                  <div
                    class="qc-period-bar__pillar"
                    :class="{ 'is-zero': item.latest_record_total === 0 }"
                    :style="{ height: `${barHeightPercent(item.latest_record_total)}%` }"
                  >
                    <div
                      v-if="item.problem_record_total > 0"
                      class="qc-period-bar__problem"
                      :style="{ height: `${problemRatioPercent(item)}%` }"
                    />
                  </div>
                  <span
                    v-if="hasRerunDelta && item.completed_event_total > 0"
                    class="qc-period-bar__event-marker"
                    :style="{ bottom: `${barHeightPercent(item.completed_event_total)}%` }"
                  />
                </template>
              </div>

              <span class="qc-period-bar__label">
                {{ period === 'last_7d' && item.is_today ? '今日' : item.label }}
              </span>
            </button>
          </div>

          <div
            v-if="selectedTrendItem"
            class="qc-period-bar-detail"
            data-testid="period-trend-detail"
          >
            {{ trendDetailText(selectedTrendItem) }}
          </div>
        </div>

        <div
          class="qc-period-block"
          data-testid="period-dept-block"
        >
          <div class="qc-period-block__head">
            <h3 class="qc-period-block__title">
              科室分布
            </h3>
            <span class="qc-period-legend">按确定缺陷数排序</span>
          </div>

          <div
            v-if="visibleDepartments.length"
            class="qc-period-depts"
          >
            <button
              v-for="item in visibleDepartments"
              :key="item.department"
              type="button"
              class="qc-period-dept-row"
              :class="{ 'is-active': activeDepartment === item.department }"
              data-testid="period-dept-row"
              :aria-pressed="activeDepartment === item.department"
              @click="emit('select-department', item.department)"
            >
              <div class="qc-period-dept-row__name">
                <strong :title="item.department">{{ item.department }}</strong>
                <span>质控 {{ item.record_total }} 份</span>
              </div>
              <div
                class="qc-period-dept-row__bar"
                aria-hidden="true"
              >
                <i
                  :class="{ 'is-nonzero': item.defect_total > 0 }"
                  :style="{ width: `${deptDefectPercent(item.defect_total)}%` }"
                />
              </div>
              <div class="qc-period-dept-row__stats">
                <span
                  class="qc-period-dept-row__defects"
                  :class="{ 'is-zero': item.defect_total === 0 }"
                >
                  {{ item.defect_total }} 处
                </span>
                <span class="qc-period-dept-row__problems">
                  问题 {{ item.problem_record_total }} 份
                </span>
              </div>
            </button>
            <p
              v-if="hiddenDepartmentCount > 0"
              class="qc-period-depts__note"
            >
              仅展示前 {{ MAX_DEPARTMENTS }} 个科室，其余 {{ hiddenDepartmentCount }} 个已收起。
            </p>
          </div>
          <p
            v-else
            class="qc-period-depts__note"
          >
            当前周期暂无科室质控分布。
          </p>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiService } from '@/services/apiService'
import type {
  QcHomePeriodDepartmentItem,
  QcHomePeriodStatsPayload,
  QcHomePeriodTrendItem,
  QcHomePeriodType,
} from '../types'

const MAX_DEPARTMENTS = 6

const props = withDefaults(
  defineProps<{
    department?: string
    refreshTick?: number
    confirmedResultsOnly?: boolean
  }>(),
  {
    department: 'all',
    refreshTick: 0,
    confirmedResultsOnly: false,
  },
)

const emit = defineEmits<{
  'select-department': [department: string]
  'open-record-pool': []
}>()

const router = useRouter()
const period = ref<QcHomePeriodType>('last_7d')
const loading = ref(true)
const loadError = ref(false)
const stats = ref<QcHomePeriodStatsPayload | null>(null)
const activeTrendBucket = ref<string | null>(null)

const isRefreshing = computed(() => loading.value && Boolean(stats.value))
const activeDepartment = computed(() => {
  const val = String(props.department || '').trim()
  return val && val !== 'all' ? val : ''
})

const canOpenFullAnalytics = computed(() => {
  const scope = stats.value?.scope
  if (!scope || loading.value || loadError.value) return false
  if (scope.period !== period.value) return false
  if ((scope.department || '') !== activeDepartment.value) return false
  return Boolean(scope.date_from && scope.date_to)
})

const subtitleText = computed(() => {
  if (!stats.value) {
    return period.value === 'today'
      ? '按质控完成时间统计今日完成情况（完整分析按质控事件统计）'
      : '按质控完成时间统计近7天完成情况（完整分析按质控事件统计）'
  }
  const { date_from, date_to, department } = stats.value.scope
  const rangeText = date_from === date_to ? date_from : `${date_from} 至 ${date_to}`
  const deptText = department || '全部科室'
  return `${rangeText} / 按质控完成时间 / ${deptText}（完整分析按质控事件统计）`
})

const recordMetaText = computed(() => {
  const kpis = stats.value?.kpis
  if (!kpis) return '按三坐标去重'
  const notes: string[] = []
  if (kpis.completed_event_total > kpis.qc_record_total) {
    notes.push(`含重跑共 ${kpis.completed_event_total} 份次`)
  }
  if (!props.confirmedResultsOnly && kpis.qc_partial_failed_total > 0) {
    notes.push(`未全部完成 ${kpis.qc_partial_failed_total} 份`)
  }
  return notes.length ? notes.join('，') : '按三坐标取最新权威结果'
})

const isEmptyPeriod = computed(() => {
  const kpis = stats.value?.kpis
  return Boolean(kpis && kpis.qc_record_total === 0 && kpis.completed_event_total === 0)
})

const hasRerunDelta = computed(() => {
  const trend = stats.value?.trend ?? []
  return trend.some((item) => item.completed_event_total > item.latest_record_total)
})

const trendMaxValue = computed(() => {
  const trend = stats.value?.trend ?? []
  let maxVal = 0
  for (const item of trend) {
    if (item.is_future) continue
    maxVal = Math.max(maxVal, item.latest_record_total, item.completed_event_total)
  }
  return maxVal > 0 ? maxVal : 1
})

const selectedTrendItem = computed<QcHomePeriodTrendItem | null>(() => {
  const trend = stats.value?.trend ?? []
  if (!trend.length) return null
  if (activeTrendBucket.value) {
    const matched = trend.find((item) => item.bucket === activeTrendBucket.value && !item.is_future)
    if (matched) return matched
  }
  const nonFuture = trend.filter((item) => !item.is_future)
  if (!nonFuture.length) return null
  const todayItem = nonFuture.find((item) => item.is_today)
  return todayItem ?? nonFuture[nonFuture.length - 1]
})

const visibleDepartments = computed<QcHomePeriodDepartmentItem[]>(() =>
  (stats.value?.department_distribution ?? []).slice(0, MAX_DEPARTMENTS),
)

const hiddenDepartmentCount = computed(() =>
  Math.max(0, (stats.value?.department_distribution?.length ?? 0) - visibleDepartments.value.length),
)

const maxDepartmentDefects = computed(() => {
  const maxVal = Math.max(0, ...visibleDepartments.value.map((item) => item.defect_total))
  return maxVal > 0 ? maxVal : 1
})

function formatOneDecimal(value: number): string {
  return String(Math.round(value * 10) / 10)
}

function barHeightPercent(value: number): number {
  if (value <= 0) return 0
  return Math.max(10, Math.round((value / trendMaxValue.value) * 100))
}

function problemRatioPercent(item: QcHomePeriodTrendItem): number {
  if (item.latest_record_total <= 0 || item.problem_record_total <= 0) return 0
  return Math.min(100, Math.max(12, Math.round((item.problem_record_total / item.latest_record_total) * 100)))
}

function deptDefectPercent(defects: number): number {
  if (defects <= 0) return 0
  return Math.max(6, Math.round((defects / maxDepartmentDefects.value) * 100))
}

function trendDetailText(item: QcHomePeriodTrendItem): string {
  const title = period.value === 'today' ? `时段 ${item.bucket}` : item.bucket
  const parts = [
    `${title}`,
    `最新完成 ${item.latest_record_total} 份`,
    `确定问题 ${item.problem_record_total} 份`,
    `缺陷 ${item.defect_total} 处`,
  ]
  if (item.completed_event_total > 0 && item.completed_event_total !== item.latest_record_total) {
    parts.splice(2, 0, `完成 ${item.completed_event_total} 份次`)
  }
  return parts.join('，')
}

function selectPeriod(next: QcHomePeriodType) {
  if (period.value === next) return
  period.value = next
  activeTrendBucket.value = null
}

function openFullAnalytics() {
  if (!canOpenFullAnalytics.value) return
  const scope = stats.value?.scope
  if (!scope) return
  const query: Record<string, string> = {}
  if (scope.date_from) query.completed_from = `${scope.date_from}T00:00:00+08:00`
  if (scope.date_to) query.completed_to = `${scope.date_to}T23:59:59.999999+08:00`
  const dept = scope.department || activeDepartment.value
  if (dept) query.department = dept
  void router.push({
    path: '/workstation-v5/stats',
    query,
  })
}

let fetchSeq = 0
let activeController: AbortController | null = null

function abortActiveFetch() {
  if (activeController) {
    activeController.abort()
    activeController = null
  }
}

async function fetchPeriodStats() {
  abortActiveFetch()
  const controller = new AbortController()
  activeController = controller
  const seq = ++fetchSeq
  const requestDepartment = activeDepartment.value || undefined
  loading.value = true
  loadError.value = false
  try {
    const res = await ApiService.get<QcHomePeriodStatsPayload>(
      '/api/v1/workstation/qc-home/period-stats',
      {
        period: period.value,
        department: requestDepartment,
      },
      { signal: controller.signal },
    )
    if (seq !== fetchSeq || controller.signal.aborted) return
    if (!res.success || !res.data?.kpis) {
      throw new Error(String(res.error || '近期质控统计未返回'))
    }
    stats.value = res.data
    const nonFuture = (res.data.trend ?? []).filter((item) => !item.is_future)
    const todayItem = nonFuture.find((item) => item.is_today)
    activeTrendBucket.value = (todayItem ?? nonFuture[nonFuture.length - 1])?.bucket ?? null
  } catch {
    if (seq !== fetchSeq || controller.signal.aborted) return
    loadError.value = true
  } finally {
    if (activeController === controller) {
      activeController = null
    }
    if (seq === fetchSeq) {
      loading.value = false
    }
  }
}

watch(
  [period, activeDepartment, () => props.refreshTick],
  () => {
    void fetchPeriodStats()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  abortActiveFetch()
  fetchSeq += 1
})
</script>

<style scoped src="../styles/qc-home-period-stats.css"></style>
