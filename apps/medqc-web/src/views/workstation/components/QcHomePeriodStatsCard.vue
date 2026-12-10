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
          <span
            v-if="stats.kpis.qc_record_total > 0"
            class="qc-period-kpi__chip"
            :class="{ 'is-danger': stats.kpis.problem_record_total > 0 }"
          >问题率 {{ formatOneDecimal(stats.kpis.problem_rate) }}%</span>
          <span
            v-else
            class="qc-period-kpi__meta"
          >暂无完成病历</span>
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
              完成病历
            </span>
            <span class="qc-period-legend__item">
              <i class="qc-period-legend__swatch qc-period-legend__swatch--problem" />
              其中确定问题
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

        <!-- 光晕曲线：蓝色为最新完成病历，其下珊瑚色面积为其中的确定问题病历；未到的时段不画线 -->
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
                  stop-color="#3a8dff"
                  stop-opacity="0.32"
                />
                <stop
                  offset="0.7"
                  stop-color="#3a8dff"
                  stop-opacity="0.06"
                />
                <stop
                  offset="1"
                  stop-color="#3a8dff"
                  stop-opacity="0"
                />
              </linearGradient>
              <linearGradient
                :id="`${chartId}-problem`"
                x1="0"
                y1="0"
                x2="0"
                y2="1"
              >
                <stop
                  offset="0"
                  stop-color="#ff8a7e"
                  stop-opacity="0.55"
                />
                <stop
                  offset="1"
                  stop-color="#ff8a7e"
                  stop-opacity="0.08"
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
                  stop-color="#7fb8ff"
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
              v-if="chartPaths.problemArea"
              :d="chartPaths.problemArea"
              :fill="`url(#${chartId}-problem)`"
            />
            <path
              v-if="chartPaths.problems"
              class="qc-period-chart__problems"
              :d="chartPaths.problems"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
            <path
              v-if="chartPaths.events"
              class="qc-period-chart__events"
              :d="chartPaths.events"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
            <!-- 光晕：同一路径的宽半透明描边，随画布拉伸不变形 -->
            <path
              v-if="chartPaths.records"
              class="qc-period-chart__halo"
              :d="chartPaths.records"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
            <path
              v-if="chartPaths.records"
              :d="chartPaths.records"
              fill="none"
              :stroke="`url(#${chartId}-line)`"
              stroke-width="3"
              stroke-linecap="round"
              vector-effect="non-scaling-stroke"
            />
          </svg>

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
                'is-selected': selectedTrendItem?.bucket === item.bucket,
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

          <span
            v-for="point in chartRecordPoints"
            :key="`r-${point.bucket}`"
            class="qc-period-chart__dot"
            :style="{ left: `${point.left}%`, top: `${point.top}px` }"
            aria-hidden="true"
          />
          <template v-if="selectedChartPoint && selectedTrendItem">
            <span
              class="qc-period-chart__dot qc-period-chart__dot--active"
              :style="{ left: `${selectedChartPoint.left}%`, top: `${selectedChartPoint.top}px` }"
              aria-hidden="true"
            />
            <div
              class="qc-period-chart__tip"
              :class="{ 'is-flip': selectedChartPoint.left > 66 }"
              :style="{ left: `${selectedChartPoint.left}%`, top: `${selectedChartPoint.tipTop}px` }"
              data-testid="period-trend-detail"
              aria-hidden="true"
            >
              <small>{{ trendTipTitle(selectedTrendItem) }}</small>
              <div class="qc-period-chart__tip-main">
                <b>{{ selectedTrendItem.latest_record_total }}</b> 份完成
              </div>
              <div class="qc-period-chart__tip-row">
                <i class="qc-period-legend__swatch qc-period-legend__swatch--problem" />
                问题 {{ selectedTrendItem.problem_record_total }} 份 · 缺陷 {{ selectedTrendItem.defect_total }} 处
              </div>
              <div
                v-if="selectedTrendItem.completed_event_total > selectedTrendItem.latest_record_total"
                class="qc-period-chart__tip-row qc-period-chart__tip-row--muted"
              >
                含重跑共 {{ selectedTrendItem.completed_event_total }} 份次
              </div>
            </div>
          </template>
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
const CHART_TOP = 30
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
  return defaultTrendItem(trend)
})

// 默认落在最近一个有完成病历的时段，避免默认停在空的“今日”只显示 0 份
function defaultTrendItem(trend: QcHomePeriodTrendItem[]): QcHomePeriodTrendItem | null {
  const nonFuture = trend.filter((item) => !item.is_future)
  if (!nonFuture.length) return null
  for (let i = nonFuture.length - 1; i >= 0; i -= 1) {
    if (nonFuture[i].latest_record_total > 0) return nonFuture[i]
  }
  return nonFuture.find((item) => item.is_today) ?? nonFuture[nonFuture.length - 1]
}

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

// 单调三次插值（Fritsch–Carlson）：相邻零值之间保持贴底，不会凭空鼓包或下穿基线；
// 只依赖 x、y 的线性关系，画布按容器横向拉伸时形状不变
function smoothPath(points: ChartPoint[]): string {
  if (!points.length) return ''
  if (points.length === 1) {
    const [only] = points
    return `M${only.x - 6},${only.y} L${only.x + 6},${only.y}`
  }
  const n = points.length
  const dx: number[] = []
  const slope: number[] = []
  for (let i = 0; i < n - 1; i += 1) {
    dx.push(points[i + 1].x - points[i].x)
    slope.push((points[i + 1].y - points[i].y) / dx[i])
  }
  const tangent = [slope[0]]
  for (let i = 1; i < n - 1; i += 1) {
    tangent.push(slope[i - 1] * slope[i] <= 0 ? 0 : (slope[i - 1] + slope[i]) / 2)
  }
  tangent.push(slope[n - 2])
  for (let i = 0; i < n - 1; i += 1) {
    if (slope[i] === 0) {
      tangent[i] = 0
      tangent[i + 1] = 0
      continue
    }
    const a = tangent[i] / slope[i]
    const b = tangent[i + 1] / slope[i]
    const h = a * a + b * b
    if (h > 9) {
      const t = 3 / Math.sqrt(h)
      tangent[i] = t * a * slope[i]
      tangent[i + 1] = t * b * slope[i]
    }
  }
  let d = `M${points[0].x.toFixed(1)},${points[0].y.toFixed(1)}`
  for (let i = 0; i < n - 1; i += 1) {
    const p1 = points[i]
    const p2 = points[i + 1]
    const c1x = p1.x + dx[i] / 3
    const c1y = p1.y + (tangent[i] * dx[i]) / 3
    const c2x = p2.x - dx[i] / 3
    const c2y = p2.y - (tangent[i + 1] * dx[i]) / 3
    d += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2.x.toFixed(1)},${p2.y.toFixed(1)}`
  }
  return d
}

function closeArea(path: string, points: ChartPoint[]): string {
  if (points.length < 2) return ''
  const last = points[points.length - 1]
  const first = points[0]
  return `${path} L${last.x},${CHART_BOTTOM} L${first.x},${CHART_BOTTOM} Z`
}

const chartPaths = computed(() => {
  const records = chartPoints((item) => item.latest_record_total)
  const problems = chartPoints((item) => item.problem_record_total)
  const recordsPath = smoothPath(records)
  const problemsPath = smoothPath(problems)
  const hasProblems = (stats.value?.trend ?? []).some((item) => !item.is_future && item.problem_record_total > 0)
  return {
    records: recordsPath,
    area: closeArea(recordsPath, records),
    problems: hasProblems ? problemsPath : '',
    problemArea: hasProblems ? closeArea(problemsPath, problems) : '',
    events: hasRerunDelta.value ? smoothPath(chartPoints((item) => item.completed_event_total)) : '',
  }
})

function toChartPosition(point: ChartPoint) {
  return { left: Number(((point.x / CHART_WIDTH) * 100).toFixed(2)), top: Number(point.y.toFixed(1)) }
}

// 有完成病历的时段画空心点；选中的时段另画实心点
const chartRecordPoints = computed(() => {
  const trend = stats.value?.trend ?? []
  return chartPoints((item) => item.latest_record_total)
    .filter((point) => point.bucket !== selectedTrendItem.value?.bucket)
    .filter((point) => (trend.find((item) => item.bucket === point.bucket)?.latest_record_total ?? 0) > 0)
    .map((point) => ({ bucket: point.bucket, ...toChartPosition(point) }))
})

// 提示框贴在选中点侧边，纵向夹在画布内
const TIP_HEIGHT = 78

const selectedChartPoint = computed(() => {
  const item = selectedTrendItem.value
  if (!item) return null
  const index = (stats.value?.trend ?? []).findIndex((entry) => entry.bucket === item.bucket)
  if (index < 0) return null
  const position = toChartPosition({ bucket: item.bucket, x: chartX(index), y: chartY(item.latest_record_total) })
  const tipTop = Math.min(CHART_BOTTOM - TIP_HEIGHT, Math.max(0, position.top - TIP_HEIGHT / 2))
  return { ...position, tipTop }
})

function trendTipTitle(item: QcHomePeriodTrendItem): string {
  if (period.value === 'today') return `今日 ${item.label}`
  return item.is_today ? `今日 ${item.bucket}` : item.bucket
}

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
    activeTrendBucket.value = defaultTrendItem(res.data.trend ?? [])?.bucket ?? null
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
