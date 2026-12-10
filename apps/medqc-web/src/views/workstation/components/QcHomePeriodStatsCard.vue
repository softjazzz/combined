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
        class="qc-period-trend"
        data-testid="period-trend-block"
      >
        <div class="qc-period-trend__head">
          <h3 class="qc-period-trend__title">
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

        <!-- 平滑面积曲线：蓝色为最新完成病历，红线为确定问题病历；未到的时段不画线 -->
        <div class="qc-period-chart">
          <svg
            class="qc-period-chart__svg"
            :viewBox="`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`"
            preserveAspectRatio="none"
            aria-hidden="true"
          >
            <defs>
              <linearGradient
                :id="`${chartId}-area`"
                x1="0"
                y1="0"
                x2="0"
                y2="1"
              >
                <stop
                  offset="0"
                  stop-color="#0a6cff"
                  stop-opacity="0.26"
                />
                <stop
                  offset="1"
                  stop-color="#0a6cff"
                  stop-opacity="0"
                />
              </linearGradient>
              <linearGradient
                :id="`${chartId}-line`"
                x1="0"
                y1="0"
                x2="1"
                y2="0"
              >
                <stop
                  offset="0"
                  stop-color="#5aa2ff"
                />
                <stop
                  offset="1"
                  stop-color="#0a6cff"
                />
              </linearGradient>
            </defs>
            <g class="qc-period-chart__grid">
              <line
                v-for="y in CHART_GRID_LINES"
                :key="y"
                x1="0"
                :x2="CHART_WIDTH"
                :y1="y"
                :y2="y"
                vector-effect="non-scaling-stroke"
              />
            </g>
            <path
              v-if="chartPaths.area"
              :d="chartPaths.area"
              :fill="`url(#${chartId}-area)`"
            />
            <path
              v-if="chartPaths.events"
              class="qc-period-chart__events"
              :d="chartPaths.events"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
            <path
              v-if="chartPaths.records"
              :d="chartPaths.records"
              fill="none"
              :stroke="`url(#${chartId}-line)`"
              stroke-width="2.5"
              stroke-linecap="round"
              vector-effect="non-scaling-stroke"
            />
            <path
              v-if="chartPaths.problems"
              class="qc-period-chart__problems"
              :d="chartPaths.problems"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
          </svg>

          <span
            v-for="point in chartProblemPoints"
            :key="`p-${point.bucket}`"
            class="qc-period-chart__dot qc-period-chart__dot--problem"
            :style="{ left: `${point.left}%`, top: `${point.top}px` }"
            aria-hidden="true"
          />
          <template v-if="selectedChartPoint">
            <span
              class="qc-period-chart__guide"
              :style="{ left: `${selectedChartPoint.left}%`, top: `${selectedChartPoint.top}px` }"
              aria-hidden="true"
            />
            <span
              class="qc-period-chart__dot qc-period-chart__dot--active"
              :style="{ left: `${selectedChartPoint.left}%`, top: `${selectedChartPoint.top}px` }"
              aria-hidden="true"
            />
            <span
              class="qc-period-chart__bubble"
              :class="{ 'is-edge-end': selectedChartPoint.left > 80, 'is-edge-start': selectedChartPoint.left < 20 }"
              :style="{ left: `${selectedChartPoint.left}%`, top: `${selectedChartPoint.top}px` }"
              aria-hidden="true"
            ><b>{{ selectedChartPoint.records }}</b> 份 · 问题 {{ selectedChartPoint.problems }}</span>
          </template>

          <div
            class="qc-period-chart__cols"
            role="list"
            :aria-label="period === 'today' ? '今日各时段质控分布' : '近7天每日质控分布'"
          >
            <button
              v-for="item in stats.trend"
              :key="item.bucket"
              type="button"
              role="listitem"
              class="qc-period-col"
              :class="{
                'is-today': period === 'last_7d' && item.is_today,
                'is-future': item.is_future,
                'is-selected': activeTrendBucket === item.bucket && !item.is_future,
              }"
              :disabled="item.is_future"
              :data-testid="`period-trend-bucket-${item.bucket}`"
              :aria-label="item.is_future ? `${item.label} 未到` : trendDetailText(item)"
              @mouseenter="!item.is_future && (activeTrendBucket = item.bucket)"
              @focus="!item.is_future && (activeTrendBucket = item.bucket)"
              @click="!item.is_future && (activeTrendBucket = item.bucket)"
            >
              <span
                v-if="item.is_future"
                class="qc-period-col__future"
              >未到</span>
              <span class="qc-period-col__label">
                {{ period === 'last_7d' && item.is_today ? '今日' : item.label }}
              </span>
            </button>
          </div>
        </div>

        <div
          v-if="selectedTrendItem"
          class="qc-period-bar-detail"
          data-testid="period-trend-detail"
        >
          {{ trendDetailText(selectedTrendItem) }}
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiService } from '@/services/apiService'
import type {
  QcHomePeriodStatsPayload,
  QcHomePeriodTrendItem,
  QcHomePeriodType,
} from '../types'

// 曲线画布：viewBox 坐标，按容器拉伸；线宽用 non-scaling-stroke 保持不变形
const CHART_WIDTH = 600
const CHART_HEIGHT = 200
const CHART_TOP = 26
const CHART_BOTTOM = 192
const CHART_GRID_LINES = [CHART_TOP, (CHART_TOP + CHART_BOTTOM) / 2, CHART_BOTTOM]

interface ChartPoint {
  bucket: string
  x: number
  y: number
}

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
  'open-record-pool': []
}>()

const router = useRouter()
const chartId = `qc-period-${useId()}`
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

function chartX(index: number): number {
  const count = Math.max(1, stats.value?.trend?.length ?? 1)
  return ((index + 0.5) / count) * CHART_WIDTH
}

function chartY(value: number): number {
  const ratio = Math.max(0, value) / trendMaxValue.value
  return CHART_BOTTOM - ratio * (CHART_BOTTOM - CHART_TOP)
}

function chartPoints(pick: (item: QcHomePeriodTrendItem) => number): ChartPoint[] {
  const trend = stats.value?.trend ?? []
  return trend.flatMap((item, index) =>
    item.is_future ? [] : [{ bucket: item.bucket, x: chartX(index), y: chartY(pick(item)) }],
  )
}

// Catmull-Rom 转三次贝塞尔得到平滑曲线；控制点夹在画布内，避免零值附近下穿基线
function smoothPath(points: ChartPoint[]): string {
  if (!points.length) return ''
  if (points.length === 1) {
    const [only] = points
    return `M${only.x - 6},${only.y} L${only.x + 6},${only.y}`
  }
  const clampY = (y: number) => Math.min(CHART_BOTTOM, Math.max(CHART_TOP - 12, y))
  let d = `M${points[0].x},${points[0].y}`
  for (let i = 0; i < points.length - 1; i += 1) {
    const p0 = points[i - 1] ?? points[i]
    const p1 = points[i]
    const p2 = points[i + 1]
    const p3 = points[i + 2] ?? p2
    const c1x = p1.x + (p2.x - p0.x) / 6
    const c1y = clampY(p1.y + (p2.y - p0.y) / 6)
    const c2x = p2.x - (p3.x - p1.x) / 6
    const c2y = clampY(p2.y - (p3.y - p1.y) / 6)
    d += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2.x.toFixed(1)},${p2.y.toFixed(1)}`
  }
  return d
}

const chartPaths = computed(() => {
  const records = chartPoints((item) => item.latest_record_total)
  const recordsPath = smoothPath(records)
  const last = records[records.length - 1]
  const first = records[0]
  return {
    records: recordsPath,
    area:
      records.length > 1
        ? `${recordsPath} L${last.x},${CHART_HEIGHT} L${first.x},${CHART_HEIGHT} Z`
        : '',
    problems: smoothPath(chartPoints((item) => item.problem_record_total)),
    events: hasRerunDelta.value ? smoothPath(chartPoints((item) => item.completed_event_total)) : '',
  }
})

function toChartPosition(point: ChartPoint) {
  return { left: Number(((point.x / CHART_WIDTH) * 100).toFixed(2)), top: Number(point.y.toFixed(1)) }
}

const chartProblemPoints = computed(() =>
  chartPoints((item) => item.problem_record_total)
    .filter((point) => point.bucket !== selectedTrendItem.value?.bucket)
    .map((point) => ({ bucket: point.bucket, ...toChartPosition(point) })),
)

const selectedChartPoint = computed(() => {
  const item = selectedTrendItem.value
  if (!item) return null
  const index = (stats.value?.trend ?? []).findIndex((entry) => entry.bucket === item.bucket)
  if (index < 0) return null
  return {
    ...toChartPosition({ bucket: item.bucket, x: chartX(index), y: chartY(item.latest_record_total) }),
    records: item.latest_record_total,
    problems: item.problem_record_total,
  }
})

function formatOneDecimal(value: number): string {
  return String(Math.round(value * 10) / 10)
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
