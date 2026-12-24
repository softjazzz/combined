<template>
  <div class="qc-home-shell">
    <div class="mq-page">
      <!-- 页头：眉标一行写清范围（纯文字，不做胶囊）；右侧工具栏只留科室筛选与刷新 -->
      <header
        class="mq-page-head"
        data-testid="home-scope"
      >
        <div class="mq-page-head__copy">
          <span class="mq-page-eyebrow">{{ scopeLine }}</span>
          <h1 class="mq-page-title">
            质控首页概览
          </h1>
        </div>
        <div
          v-if="clinicalQc || loadError || departmentFilter !== 'all' || keyword.trim()"
          class="qc-home-toolbar"
        >
          <span
            v-if="keyword.trim()"
            class="qc-home-toolbar__keyword-group"
          >
            <span
              class="qc-home-toolbar__keyword"
              :title="`关键词：${keyword.trim()}`"
            >关键词：{{ keyword.trim() }}</span>
            <button
              type="button"
              class="qc-home-toolbar__clear"
              aria-label="清除关键词"
              @click="clearKeyword"
            >
              清除
            </button>
          </span>
          <label class="qc-home-pulldown qc-home-pulldown--bordered">
            <select
              v-model="displayedDepartmentFilter"
              class="qc-home-department"
              aria-label="统计科室"
              :title="scopeDepartmentText"
              :disabled="isDepartmentReadonly"
            >
              <option v-if="!isDepartmentReadonly" value="all">全部科室</option>
              <option
                v-for="department in departmentOptions"
                :key="department"
                :value="department"
              >
                {{ department }}
              </option>
            </select>
            <svg
              class="qc-home-pulldown__caret"
              width="11"
              height="11"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2.6"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            ><path d="m6 9 6 6 6-6" /></svg>
          </label>
          <span
            v-if="isRefreshing"
            class="qc-home-toolbar__refreshing"
            role="status"
            aria-live="polite"
          >更新中…</span>
          <span
            v-else-if="clinicalQc"
            class="qc-home-toolbar__time"
          >生成于 {{ formatDateTime(clinicalQc.scope.generated_at) }}</span>
          <button
            type="button"
            class="qc-home-icon-button"
            :class="{ 'is-refreshing': isRefreshing }"
            aria-label="刷新首页数据"
            :disabled="loading"
            @click="refreshHome"
          >
            <MqIcon
              name="sync"
              :size="16"
              color="#515154"
            />
          </button>
        </div>
      </header>

      <section
        v-if="loadError"
        class="mq-card qc-home-notice"
        data-testid="home-load-error"
        role="alert"
      >
        <MqIconTile
          name="tech_error"
          tone="danger"
          :size="36"
        />
        <div class="qc-home-notice__copy">
          <strong>暂时无法加载质控首页</strong>
          <span>请稍后刷新；不会以旧任务或缓存数据替代当前结果。</span>
        </div>
        <button
          type="button"
          class="qc-home-button"
          @click="void fetchHome()"
        >
          重新加载
        </button>
      </section>

      <section
        v-else-if="loading && !clinicalQc"
        class="mq-card qc-home-loading"
        data-testid="home-loading"
        aria-live="polite"
        aria-busy="true"
      >
        <HospitalLoading
          label="正在加载全院质控概览"
          delayed
        />
      </section>

      <div
        v-else-if="clinicalQc"
        class="qc-home-body"
        :class="{ 'is-refreshing': isRefreshing }"
        :aria-busy="isRefreshing ? 'true' : undefined"
      >
        <section
          v-if="recordsTotal === 0"
          class="mq-card qc-home-zero-hint"
          data-testid="home-zero-records"
          role="status"
        >
          <MqIconTile
            name="stack"
            tone="neutral"
            :size="36"
          />
          <div class="qc-home-zero-hint__copy">
            <strong>{{ hasActiveFilters ? '当前筛选范围内暂无纳入病历' : '当前范围内暂无纳入病历' }}</strong>
            <span>{{ hasActiveFilters ? '可切换回全部科室、清除关键词，或前往病历池查看病历。' : '请先在病历池同步或选择病历发起质控。' }}</span>
          </div>
          <div class="qc-home-zero-hint__actions">
            <button
              v-if="hasActiveFilters"
              type="button"
              class="qc-home-button"
              @click="resetFilters"
            >
              重置筛选
            </button>
            <button
              type="button"
              class="qc-home-button qc-home-button--primary"
              @click="openRecordPool"
            >
              进入病历池
            </button>
          </div>
        </section>

        <!-- 总览卡：蓝色数字块（待质控）+ 进度 + 确定问题 + 工作入口；底部一行数据与服务状态 -->
        <section
          class="mq-card qc-home-summary"
          aria-label="质控总览"
          data-testid="home-overview"
        >
          <div class="qc-home-summary__main">
            <div
              class="qc-home-summary__kpis"
              data-testid="home-kpis"
              aria-label="质控指标汇总"
            >
              <div
                class="qc-home-tile"
                :class="{ 'is-zero': pendingTotal === 0 }"
              >
                <small class="qc-home-tile__label">待质控</small>
                <strong class="qc-home-tile__value">{{ pendingTotal }}</strong>
                <span class="qc-home-tile__sub">/ {{ recordsTotal }} 份纳入病历</span>
              </div>

              <div
                class="qc-home-progress"
                aria-label="质控进度"
              >
                <p class="qc-home-progress__kicker">
                  质控进度
                </p>
                <div class="qc-home-progress__big">
                  <strong>{{ formatRate(rates.completion) }}</strong><small>%</small>
                  <span>完成率 · 已完成 {{ completedTotal }} 份，待质控 {{ pendingTotal }} 份，占 {{ formatRate(rates.pending) }}%</span>
                </div>
                <div
                  class="qc-home-progress__track"
                  role="img"
                  :aria-label="progressAriaLabel"
                >
                  <i
                    v-for="segment in progressSegments"
                    :key="segment.key"
                    :class="`is-${segment.key}`"
                    :style="{ width: `${segment.percent}%` }"
                  />
                </div>
                <dl
                  class="qc-home-progress__legend"
                  :data-testid="hasExecutionFailures ? 'qc-execution-failures' : undefined"
                >
                  <div
                    v-for="segment in progressSegments"
                    :key="segment.key"
                  >
                    <dt><i :class="`is-${segment.key}`" />{{ segment.label }}</dt>
                    <dd>{{ segment.value }}</dd>
                  </div>
                </dl>
              </div>

              <div
                class="qc-home-risk"
                :class="{ 'is-zero': riskTotal === 0 }"
                data-testid="home-risk"
              >
                <small class="qc-home-risk__label">有确定问题的病历</small>
                <strong class="qc-home-risk__value">{{ riskTotal }}<small>份</small></strong>
                <span class="qc-home-risk__rate">{{ riskRateLabel }}</span>
              </div>
            </div>

            <nav
              class="qc-home-shortcuts"
              data-testid="home-workspace"
              aria-label="质控工作入口"
            >
              <button
                type="button"
                class="qc-home-shortcuts__primary"
                @click="openRecordPool"
              >
                选择病历质控
              </button>
              <template v-if="canAccessStageRecordLists">
                <button
                  type="button"
                  @click="openStageRecordList('running')"
                >
                  运行病历质控
                </button>
                <button
                  type="button"
                  @click="openStageRecordList('final')"
                >
                  终末病历质控
                </button>
              </template>
            </nav>
          </div>

          <dl
            class="qc-home-health"
            data-testid="data-health"
            aria-label="数据与服务状态（不代表医疗结论）"
          >
            <div data-testid="health-status-item">
              <dt><i class="qc-home-health__dot is-brand" />资料同步</dt>
              <dd>{{ sourceStateText }}</dd>
            </div>
            <div data-testid="health-status-item">
              <dt><i class="qc-home-health__dot is-brand" />质控任务</dt>
              <dd>{{ runningTaskText }}</dd>
            </div>
            <div
              v-if="!confirmedResultsOnly"
              data-testid="health-status-item"
            >
              <dt><i class="qc-home-health__dot is-warning" />技术异常</dt>
              <dd :class="{ 'is-danger': clinicalQc.data_health.technical_error_total > 0 }">
                {{ clinicalQc.data_health.technical_error_total }} 份
              </dd>
            </div>
            <div data-testid="health-status-item">
              <dt><i class="qc-home-health__dot is-success" />最近成功质控</dt>
              <dd>{{ formatDateTime(clinicalQc.data_health.last_successful_qc_at) }}</dd>
            </div>
          </dl>
        </section>

        <section
          class="qc-home-analysis"
          :class="{ 'has-period': canViewAdminPeriodStats }"
          data-testid="home-analysis"
        >
          <!-- 管理员专属：今日 / 近7天质控统计 -->
          <QcHomePeriodStatsCard
            v-if="canViewAdminPeriodStats"
            class="qc-home-analysis__period"
            :department="departmentFilter"
            :refresh-tick="periodRefreshTick"
            :confirmed-results-only="confirmedResultsOnly"
            @open-record-pool="openRecordPool"
          />

          <!-- 高频问题：哪些质控点最常判出确定问题（同一病历同一规则只计一次） -->
          <section
            class="mq-card qc-home-panel qc-home-top"
            data-testid="home-top-rules"
            aria-labelledby="top-rules-title"
          >
            <header class="qc-home-panel__head qc-home-top__head">
              <div>
                <h2
                  id="top-rules-title"
                  class="mq-card__title"
                >
                  高频问题
                </h2>
                <p>按涉及病历数排序，只统计确定问题。</p>
              </div>
            </header>
            <ol
              v-if="topRuleItems.length"
              class="qc-home-top__list"
            >
              <li
                v-for="(item, index) in topRuleItems"
                :key="item.ruleId"
                data-testid="top-rule-row"
              >
                <em :class="{ 'is-lead': index < 3 }">{{ index + 1 }}</em>
                <div class="qc-home-top__main">
                  <strong :title="`${item.ruleName}（${item.ruleId}）`">{{ item.ruleName }}</strong>
                  <div class="qc-home-top__meta">
                    <span
                      v-if="item.sourceDocument"
                      class="qc-home-top__doc"
                    >{{ item.sourceDocument }}</span>
                    <span
                      class="qc-home-top__bar"
                      aria-hidden="true"
                    ><i :style="{ width: `${item.barPercent}%` }" /></span>
                  </div>
                </div>
                <div class="qc-home-top__num">
                  <strong>{{ item.recordTotal }}</strong>
                  <small>份<template v-if="item.sharePercent !== null"> · {{ item.sharePercent }}%</template></small>
                </div>
              </li>
            </ol>
            <p
              v-if="hiddenTopRuleCount"
              class="qc-home-top__note"
            >
              仅展示前 {{ TOP_RULE_LIMIT }} 项；其余 {{ hiddenTopRuleCount }} 个质控点已收起。
            </p>
            <a-empty
              v-if="!topRuleItems.length"
              :description="riskTotal > 0 ? '暂无按质控点的问题分布' : '当前范围内暂无确定问题'"
              :image-style="{ height: '52px' }"
            />
          </section>

          <section
            class="mq-card qc-home-panel qc-home-defect-analysis"
            data-testid="defect-analysis-chart"
            aria-labelledby="defect-analysis-title"
          >
            <header class="qc-home-panel__head qc-home-defect-analysis__head">
              <div>
                <h2
                  id="defect-analysis-title"
                  class="mq-card__title"
                >
                  质控缺陷分析
                </h2>
                <p>{{ confirmedResultsOnly ? '缺陷仅统计确定问题。' : '缺陷仅统计确定问题，数据不足与需人工复核不计入缺陷数。' }}</p>
              </div>
              <!-- 一个分段控件切统计对象；指标与排序收进下拉 -->
              <div class="qc-home-defect-analysis__toolbar">
                <div
                  class="mq-segmented mq-segmented--sm"
                  role="group"
                  aria-label="统计对象"
                >
                  <button
                    type="button"
                    class="mq-segmented__item"
                    :class="{ 'is-active': analysisObject === 'department' }"
                    :aria-pressed="analysisObject === 'department'"
                    data-testid="analysis-object-department"
                    @click="analysisObject = 'department'"
                  >
                    按科室
                  </button>
                  <button
                    type="button"
                    class="mq-segmented__item"
                    :class="{ 'is-active': analysisObject === 'physician' }"
                    :aria-pressed="analysisObject === 'physician'"
                    data-testid="analysis-object-physician"
                    @click="analysisObject = 'physician'"
                  >
                    按主治医师
                  </button>
                </div>
                <label class="qc-home-pulldown">
                  <span class="qc-home-pulldown__label">指标</span>
                  <select
                    v-model="analysisMetric"
                    data-testid="analysis-metric"
                    aria-label="分析指标"
                  >
                    <option value="total">缺陷总数</option>
                    <option value="average">平均缺陷数</option>
                  </select>
                  <svg
                    class="qc-home-pulldown__caret"
                    width="11"
                    height="11"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="2.6"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  ><path d="m6 9 6 6 6-6" /></svg>
                </label>
                <label class="qc-home-pulldown">
                  <span class="qc-home-pulldown__label">排序</span>
                  <select
                    v-model="analysisSort"
                    data-testid="analysis-sort"
                    aria-label="排序方式"
                  >
                    <option value="metric">当前指标</option>
                    <option value="risk">高风险病历</option>
                    <option
                      v-if="!confirmedResultsOnly"
                      value="gap"
                    >
                      数据不足
                    </option>
                  </select>
                  <svg
                    class="qc-home-pulldown__caret"
                    width="11"
                    height="11"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="2.6"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  ><path d="m6 9 6 6 6-6" /></svg>
                </label>
              </div>
            </header>
            <div
              v-if="defectAnalysisItems.length"
              class="qc-home-defect-analysis__list"
            >
              <component
                :is="analysisObject === 'department' ? 'button' : 'div'"
                v-for="(item, index) in defectAnalysisItems"
                :key="item.name"
                :type="analysisObject === 'department' ? 'button' : undefined"
                :class="[
                  'qc-home-defect-analysis__row',
                  {
                    'is-active': analysisObject === 'department' && departmentFilter === item.name,
                    'is-physician': analysisObject === 'physician',
                  },
                ]"
                data-testid="defect-analysis-row"
                :aria-pressed="
                  analysisObject === 'department' ? departmentFilter === item.name : undefined
                "
                :aria-label="
                  analysisObject === 'department'
                    ? departmentFilter === item.name
                      ? `取消${item.name}科室筛选，返回全部科室`
                      : `切换到${item.name}科室质控范围`
                    : undefined
                "
                @click="analysisObject === 'department' && selectDepartment(item.name)"
              >
                <em class="qc-home-defect-analysis__rank">{{ String(index + 1).padStart(2, '0') }}</em>
                <div class="qc-home-defect-analysis__meta">
                  <strong :title="item.name">{{ item.name }}</strong>
                  <span>纳入 {{ item.recordsTotal }} 份 · 完成 {{ item.completedRecordTotal }} 份<template v-if="!confirmedResultsOnly && item.partialFailedRecordTotal > 0"> · 未全部完成 {{ item.partialFailedRecordTotal }} 份</template></span>
                </div>
                <div class="qc-home-defect-analysis__metric">
                  <div
                    class="qc-home-defect-analysis__track"
                    aria-hidden="true"
                  >
                    <i
                      :class="{ 'is-nonzero': defectAnalysisValue(item) > 0 }"
                      :style="{ width: `${defectAnalysisPercent(item)}%` }"
                    />
                  </div>
                  <strong>{{ formatAnalysisMetric(item) }}</strong>
                </div>
                <div class="qc-home-defect-analysis__counts">
                  <strong :class="{ 'is-zero': !item.highRiskReviewTotal }">高风险 {{ item.highRiskReviewTotal }}</strong>
                  <span
                    v-if="!confirmedResultsOnly"
                    :class="{ 'is-zero': !item.dataGapRecordTotal }"
                  >数据不足 {{ item.dataGapRecordTotal }}</span>
                </div>
                <svg
                  v-if="analysisObject === 'department'"
                  class="qc-home-defect-analysis__chevron"
                  width="14"
                  height="14"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2.2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                ><path d="m9 6 6 6-6 6" /></svg>
              </component>
              <p
                v-if="hiddenDefectAnalysisCount"
                class="qc-home-defect-analysis__note"
              >
                仅展示前 8 项；其余 {{ hiddenDefectAnalysisCount }} 个{{
                  analysisObjectLabel
                }}已收起。
              </p>
            </div>
            <a-empty
              v-else
              :description="`当前范围内暂无${analysisObjectLabel}统计`"
              :image-style="{ height: '58px' }"
            />
          </section>
        </section>
      </div>

      <section
        v-else-if="!loading"
        class="mq-card qc-home-empty"
        data-testid="home-empty"
      >
        <a-empty>
          <template #description>
            <strong class="qc-home-empty__title">当前暂无可展示的全病历质控汇总</strong>
            <p class="qc-home-empty__desc">请先在病历池完成质控；系统不会用旧工作流数据代替正式质控结果。</p>
          </template>
          <button
            type="button"
            class="qc-home-button qc-home-button--primary"
            @click="openRecordPool"
          >
            进入病历池
          </button>
        </a-empty>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import dayjs from 'dayjs'
import MqIcon from '@/components/icons/MqIcon.vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import QcHomePeriodStatsCard from './components/QcHomePeriodStatsCard.vue'
import { useQcResultVisibility } from '@/composables/useQcResultVisibility'
import { ApiService } from '@/services/apiService'
import { useAuthStore } from '@/stores/auth'
import { isDepartmentReadonlyRoles } from '@/utils/departmentScope'
import { parseQcTaskTime, shanghaiQcTaskTimeParts } from '../workstation-v4/utils/qcTaskTime'
import type {
  ClinicalQcHomeDepartmentItem,
  ClinicalQcHomePhysicianItem,
  ClinicalQcHomePayload,
} from './types'

interface ProgressSegment {
  key: 'completed' | 'partial' | 'failed' | 'pending'
  label: string
  value: number
  percent: number
}

interface TopRuleItem {
  ruleId: string
  ruleName: string
  sourceDocument: string
  recordTotal: number
  barPercent: number
  sharePercent: number | null
}

const TOP_RULE_LIMIT = 5

type AnalysisObject = 'department' | 'physician'
type AnalysisMetric = 'total' | 'average'
type AnalysisSort = 'metric' | 'risk' | 'gap'

interface DefectAnalysisItem {
  name: string
  recordsTotal: number
  completedRecordTotal: number
  partialFailedRecordTotal: number
  highRiskReviewTotal: number
  dataGapRecordTotal: number
  defectTotal: number
  averageDefectCount: number
}

const QC_STAGE_RECORD_LIST_ROLES = new Set([
  'admin',
  'qc_manager',
  'dept_qc',
  'dept_director',
  'sync_admin',
])
const QC_HOME_ADMIN_PERIOD_ROLES = new Set([
  'admin',
  'super_admin',
  'qc_manager',
  'sync_admin',
])
const SOURCE_SYNC_STATUS_LABELS: Record<string, string> = {
  synced: '已同步',
  healthy: '正常',
  ok: '正常',
  degraded: '部分异常',
  failed: '同步失败',
  error: '同步失败',
  syncing: '同步中',
  running: '同步中',
}

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()
const { confirmedResultsOnly } = useQcResultVisibility()
// 首次进入即处于加载态，避免请求尚未发起时短暂展示无内容的页面框架。
const loading = ref(true)
const loadError = ref(false)
const departmentFilter = ref('all')
const keyword = ref('')
const analysisObject = ref<AnalysisObject>('department')
const analysisMetric = ref<AnalysisMetric>('total')
const analysisSort = ref<AnalysisSort>('metric')
const syncingFromRoute = ref(false)
const homeData = ref<ClinicalQcHomePayload | null>(null)
const cachedDepartmentOptions = ref<string[]>([])

const clinicalQc = computed(() => homeData.value?.clinical_qc ?? null)
const isRefreshing = computed(() => loading.value && Boolean(clinicalQc.value))
const hasActiveFilters = computed(
  () => departmentFilter.value !== 'all' || Boolean(keyword.value.trim()),
)
const currentUserRoles = computed<string[]>(() => {
  if (Array.isArray(authStore.userRoles)) {
    return authStore.userRoles.map((role) => String(role).trim().toLowerCase()).filter(Boolean)
  }
  const user = authStore.user
  if (Array.isArray(user?.roles)) {
    return user.roles.map((role) => String(role).trim().toLowerCase()).filter(Boolean)
  }
  if (typeof user?.role === 'string' && user.role.trim()) {
    return [user.role.trim().toLowerCase()]
  }
  return []
})
const canAccessStageRecordLists = computed(() =>
  currentUserRoles.value.some((role) => QC_STAGE_RECORD_LIST_ROLES.has(role)),
)
const canViewAdminPeriodStats = computed(() =>
  currentUserRoles.value.some((role) => QC_HOME_ADMIN_PERIOD_ROLES.has(role)),
)
const periodRefreshTick = ref(0)

function refreshHome() {
  periodRefreshTick.value += 1
  void fetchHome()
}
const isDepartmentReadonly = computed(() => isDepartmentReadonlyRoles(currentUserRoles.value))
const lockedDepartment = computed(() =>
  isDepartmentReadonly.value
    ? String(authStore.user?.department || clinicalQc.value?.scope.department || '').trim()
    : '',
)
const displayedDepartmentFilter = computed({
  get: () =>
    isDepartmentReadonly.value && lockedDepartment.value
      ? lockedDepartment.value
      : departmentFilter.value,
  set: (value: string) => {
    if (isDepartmentReadonly.value) return
    departmentFilter.value = value
  },
})
const departmentOptions = computed(() => {
  if (isDepartmentReadonly.value && lockedDepartment.value) {
    return [lockedDepartment.value]
  }
  const merged = new Set<string>()
  for (const dept of cachedDepartmentOptions.value) {
    const normalized = dept.trim()
    if (normalized) merged.add(normalized)
  }
  for (const dept of homeData.value?.department_options ?? []) {
    const normalized = dept.trim()
    if (normalized) merged.add(normalized)
  }
  const active = departmentFilter.value.trim()
  if (active && active !== 'all') {
    merged.add(active)
  }
  return Array.from(merged)
})
const scopeHospitalText = computed(() => {
  const scope = String(clinicalQc.value?.scope.hospital_scope || '').trim().toLowerCase()
  if (scope === 'doctor') return '本人负责病历'
  if (scope === 'department') return '本科室病历'
  if (scope === 'institute') return '本院区'
  if (scope === 'all') return '全院'
  return '当前范围'
})
const activeDepartmentLabel = computed(() => {
  if (isDepartmentReadonly.value && lockedDepartment.value) {
    return lockedDepartment.value
  }
  const active = departmentFilter.value.trim()
  if (active && active !== 'all') return active
  return clinicalQc.value?.scope.department?.trim() || ''
})
const scopeDepartmentText = computed(() => activeDepartmentLabel.value || '全部科室')
const scopeSceneText = computed(() =>
  clinicalQc.value?.scope.scene === 'final'
    ? '最终结果'
    : clinicalQc.value?.scope.scene || '场景待确认',
)

function formatRuleSetLabel(ruleSetKey?: string | null, ruleSetVersion?: string | null): string {
  const key = String(ruleSetKey || '').trim()
  const version = String(ruleSetVersion || '').trim()
  if (!key || key.toLowerCase().startsWith('luxian_0609')) {
    return '泸县0609质控点'
  }
  if (version && !key.toLowerCase().includes(version.toLowerCase())) {
    return `${key} ${version}`
  }
  return key
}

const scopeRuleSetText = computed(() =>
  formatRuleSetLabel(
    clinicalQc.value?.scope.rule_set_key,
    clinicalQc.value?.scope.rule_set_version,
  ),
)

const kpis = computed(() => clinicalQc.value?.kpis)
const recordsTotal = computed(() => Math.max(0, Number(kpis.value?.records_total || 0)))
const pendingTotal = computed(() => Math.max(0, Number(kpis.value?.qc_pending_total || 0)))
const completedTotal = computed(() => Math.max(0, Number(kpis.value?.qc_completed_total || 0)))
const partialFailedTotal = computed(() => Math.max(0, Number(kpis.value?.qc_partial_failed_total || 0)))
const failedTotal = computed(() => Math.max(0, Number(kpis.value?.qc_failed_total || 0)))
const riskTotal = computed(() => Math.max(0, Number(kpis.value?.high_risk_review_total || 0)))

function ratio(part: number, whole: number): number {
  return whole > 0 ? Math.min(100, (part / whole) * 100) : 0
}

function formatRate(value: number): string {
  return String(Math.round(value * 10) / 10)
}

// 进度比例全部由现有 KPI 计算，不引入新口径
const rates = computed(() => ({
  pending: ratio(pendingTotal.value, recordsTotal.value),
  completion: ratio(completedTotal.value, recordsTotal.value),
  issue: ratio(riskTotal.value, completedTotal.value + partialFailedTotal.value),
}))

const riskRateLabel = computed(
  () => `占${partialFailedTotal.value ? '有结果病历' : '已完成'} ${formatRate(rates.value.issue)}%`,
)

// 进度条分段：完成、部分失败、执行失败、待质控各自成段；技术异常不在医疗进度里，留作底色。
// 演示账号只看已完成与待质控，不展示未全部完成与执行失败。
const progressSegments = computed<ProgressSegment[]>(() => {
  const segments: Omit<ProgressSegment, 'percent'>[] = [
    { key: 'completed', label: '已完成', value: completedTotal.value },
  ]
  if (!confirmedResultsOnly.value) {
    if (partialFailedTotal.value) {
      segments.push({ key: 'partial', label: '部分失败', value: partialFailedTotal.value })
    }
    if (failedTotal.value) {
      segments.push({ key: 'failed', label: '执行失败', value: failedTotal.value })
    }
  }
  segments.push({ key: 'pending', label: '待质控', value: pendingTotal.value })
  return segments.map((segment) => ({
    ...segment,
    percent: Number(ratio(segment.value, recordsTotal.value).toFixed(2)),
  }))
})

const hasExecutionFailures = computed(
  () => !confirmedResultsOnly.value && Boolean(partialFailedTotal.value || failedTotal.value),
)

const progressAriaLabel = computed(
  () =>
    `纳入 ${recordsTotal.value} 份：` +
    progressSegments.value.map((segment) => `${segment.label} ${segment.value} 份`).join('，'),
)

const allTopRules = computed(() =>
  (clinicalQc.value?.rule_family_distribution ?? []).filter(
    (item) => Number(item?.non_compliant_record_total || 0) > 0 && String(item?.rule_id || '').trim(),
  ),
)

// 占比分母为“有确定问题的病历”，与左侧确定问题数一致
const topRuleItems = computed<TopRuleItem[]>(() => {
  const items = allTopRules.value.slice(0, TOP_RULE_LIMIT)
  const lead = Math.max(1, ...items.map((item) => Number(item.non_compliant_record_total || 0)))
  return items.map((item) => {
    const recordTotal = Math.max(0, Number(item.non_compliant_record_total || 0))
    const ruleId = String(item.rule_id).trim()
    return {
      ruleId,
      ruleName: String(item.rule_name || '').trim() || ruleId,
      sourceDocument: String(item.source_document || '').trim(),
      recordTotal,
      barPercent: Number(((recordTotal / lead) * 100).toFixed(1)),
      sharePercent: riskTotal.value > 0 ? Math.round((recordTotal / riskTotal.value) * 100) : null,
    }
  })
})

const hiddenTopRuleCount = computed(() =>
  Math.max(0, allTopRules.value.length - topRuleItems.value.length),
)

const todayLabel = computed(() => dayjs().format('M月D日 dddd'))

// 眉标：日期与范围合成一行纯文字（原先拆成多个胶囊）
const scopeLine = computed(() => {
  const parts = [todayLabel.value]
  if (clinicalQc.value) {
    parts.push(scopeHospitalText.value)
    if (activeDepartmentLabel.value) parts.push(activeDepartmentLabel.value)
    parts.push(scopeSceneText.value)
  } else if (activeDepartmentLabel.value) {
    parts.push(activeDepartmentLabel.value)
  }
  parts.push(scopeRuleSetText.value)
  return parts.join(' · ')
})

const sourceStateText = computed(() => {
  const rawStatus = String(clinicalQc.value?.data_health?.source_sync_status || '').trim()
  const normalized = rawStatus.toLowerCase()
  if (!normalized || normalized === 'unknown') return '待核实'
  return SOURCE_SYNC_STATUS_LABELS[normalized] || rawStatus
})
const runningTaskText = computed(() => {
  const health = clinicalQc.value?.data_health
  const rawState = String(health?.running_task_state || '').trim()
  const normalized = rawState.toLowerCase()
  const total =
    typeof health?.running_task_total === 'number' && Number.isFinite(health.running_task_total)
      ? Math.max(0, health.running_task_total)
      : null

  if (!normalized || normalized === 'unknown') {
    if (total !== null) return total > 0 ? `运行中（${total} 个）` : '空闲'
    return '待接入'
  }
  if (normalized === 'running') {
    return total !== null && total > 0 ? `运行中（${total} 个）` : '运行中'
  }
  if (normalized === 'idle') {
    return total !== null && total > 0 ? `运行中（${total} 个）` : '空闲'
  }
  if (normalized === 'failed' || normalized === 'error') {
    return '任务异常'
  }
  return total !== null && total > 0 ? `${rawState}（${total} 个）` : rawState
})
const analysisObjectLabel = computed(() =>
  analysisObject.value === 'department' ? '科室' : '主治医师',
)
const allDefectAnalysisItems = computed<DefectAnalysisItem[]>(() => {
  if (analysisObject.value === 'physician') {
    return (clinicalQc.value?.physician_distribution || []).map(
      (item: ClinicalQcHomePhysicianItem) => ({
        name: item.physician,
        recordsTotal: Math.max(0, Number(item.records_total || 0)),
        completedRecordTotal: Math.max(0, Number(item.completed_record_total || 0)),
        partialFailedRecordTotal: Math.max(0, Number(item.partial_failed_record_total || 0)),
        highRiskReviewTotal: Math.max(0, Number(item.high_risk_review_total || 0)),
        dataGapRecordTotal: Math.max(0, Number(item.data_gap_record_total || 0)),
        defectTotal: Math.max(0, Number(item.defect_total || 0)),
        averageDefectCount: Math.max(0, Number(item.average_defect_count || 0)),
      }),
    )
  }
  return (clinicalQc.value?.department_distribution || []).map(
    (item: ClinicalQcHomeDepartmentItem) => ({
      name: item.department,
      recordsTotal: Math.max(0, Number(item.records_total || 0)),
      completedRecordTotal: Math.max(0, Number(item.completed_record_total || 0)),
      partialFailedRecordTotal: Math.max(0, Number(item.partial_failed_record_total || 0)),
      highRiskReviewTotal: Math.max(0, Number(item.high_risk_review_total || 0)),
      dataGapRecordTotal: Math.max(0, Number(item.data_gap_record_total || 0)),
      defectTotal: Math.max(0, Number(item.defect_total || 0)),
      averageDefectCount: Math.max(0, Number(item.average_defect_count || 0)),
    }),
  )
})
const defectAnalysisItems = computed(() => {
  const effectiveSort =
    confirmedResultsOnly.value && analysisSort.value === 'gap' ? 'metric' : analysisSort.value
  return [...allDefectAnalysisItems.value]
    .sort((left, right) => {
      const primary =
        effectiveSort === 'risk'
          ? right.highRiskReviewTotal - left.highRiskReviewTotal
          : effectiveSort === 'gap'
            ? right.dataGapRecordTotal - left.dataGapRecordTotal
            : analysisMetric.value === 'average'
              ? right.averageDefectCount - left.averageDefectCount
              : right.defectTotal - left.defectTotal
      return (
        primary ||
        right.defectTotal - left.defectTotal ||
        right.recordsTotal - left.recordsTotal ||
        left.name.localeCompare(right.name, 'zh-CN')
      )
    })
    .slice(0, 8)
})
const hiddenDefectAnalysisCount = computed(() =>
  Math.max(0, allDefectAnalysisItems.value.length - defectAnalysisItems.value.length),
)
function defectAnalysisValue(item: DefectAnalysisItem): number {
  return analysisMetric.value === 'average' ? item.averageDefectCount : item.defectTotal
}

const defectAnalysisMaximum = computed(() => {
  const max = Math.max(0, ...defectAnalysisItems.value.map((item) => defectAnalysisValue(item)))
  return max > 0 ? max : 1
})

function defectAnalysisPercent(item: DefectAnalysisItem): number {
  const value = defectAnalysisValue(item)
  return Number(((value / defectAnalysisMaximum.value) * 100).toFixed(1))
}

function formatAnalysisMetric(item: DefectAnalysisItem): string {
  return analysisMetric.value === 'average'
    ? item.averageDefectCount.toFixed(2)
    : String(item.defectTotal)
}

function selectDepartment(department: string) {
  departmentFilter.value = departmentFilter.value === department ? 'all' : department
}

function formatDateTime(value?: string | null): string {
  const date = parseQcTaskTime(value)
  if (!date) return '暂未返回'
  const { year, month, day, hour, minute } = shanghaiQcTaskTimeParts(date)
  return `${year}-${month}-${day} ${hour}:${minute}`
}

function readQueryText(value: unknown): string {
  const raw = Array.isArray(value) ? value[0] : value
  return typeof raw === 'string' ? raw.trim() : ''
}

function applyRouteFilters(): boolean {
  const department = readQueryText(route.query.department) || 'all'
  const queryKeyword = readQueryText(route.query.keyword)
  const currentDepartment = departmentFilter.value.trim() || 'all'
  const currentKeyword = keyword.value.trim()
  const changed = department !== currentDepartment || queryKeyword !== currentKeyword
  syncingFromRoute.value = true
  departmentFilter.value = department
  keyword.value = queryKeyword
  syncingFromRoute.value = false
  return changed
}

function syncDepartmentQuery(department: string) {
  const normalized = department.trim()
  const target = normalized && normalized !== 'all' ? normalized : ''
  const current = readQueryText(route.query.department)
  if (current === target) return
  const query = { ...route.query }
  if (target) query.department = target
  else delete query.department
  void router.replace({ query })
}

function openRecordPool() {
  void router.push({
    path: '/workstation-v5/worklist',
    query: {
      source: 'dashboard',
      department: departmentFilter.value !== 'all' ? departmentFilter.value : undefined,
      keyword: keyword.value.trim() || undefined,
    },
  })
}

function openStageRecordList(stage: 'running' | 'final') {
  void router.push({
    path: `/workstation-v5/records/${stage}`,
    query: {
      department: departmentFilter.value !== 'all' ? departmentFilter.value : undefined,
      keyword: keyword.value.trim() || undefined,
    },
  })
}

function clearKeyword() {
  const query = { ...route.query }
  delete query.keyword
  if (departmentFilter.value === 'all') delete query.department
  else query.department = departmentFilter.value
  void router.replace({ query })
}

function resetFilters() {
  if (route.query.keyword !== undefined || route.query.department !== undefined) {
    const hadRouteValues = Boolean(
      readQueryText(route.query.keyword) || readQueryText(route.query.department),
    )
    const query = { ...route.query }
    delete query.keyword
    delete query.department
    void router.replace({ query })
    if (!hadRouteValues && (keyword.value.trim() || departmentFilter.value !== 'all')) {
      syncingFromRoute.value = true
      keyword.value = ''
      departmentFilter.value = 'all'
      syncingFromRoute.value = false
      clearKeywordDebounceTimer()
      void fetchHome()
    }
    return
  }
  if (keyword.value.trim()) {
    syncingFromRoute.value = true
    keyword.value = ''
    departmentFilter.value = 'all'
    syncingFromRoute.value = false
    clearKeywordDebounceTimer()
    void fetchHome()
    return
  }
  departmentFilter.value = 'all'
}

const KEYWORD_DEBOUNCE_MS = 280
let fetchSeq = 0
let activeFetchController: AbortController | null = null
let keywordDebounceTimer: ReturnType<typeof setTimeout> | null = null

function clearKeywordDebounceTimer() {
  if (keywordDebounceTimer !== null) {
    clearTimeout(keywordDebounceTimer)
    keywordDebounceTimer = null
  }
}

function abortActiveFetch() {
  if (activeFetchController) {
    activeFetchController.abort()
    activeFetchController = null
  }
}

async function fetchHome() {
  abortActiveFetch()
  const controller = new AbortController()
  activeFetchController = controller
  const seq = ++fetchSeq
  const requestDepartment = departmentFilter.value !== 'all' ? departmentFilter.value : undefined
  const requestKeyword = keyword.value.trim() || undefined
  loading.value = true
  loadError.value = false
  try {
    const res = await ApiService.get<ClinicalQcHomePayload>(
      '/api/v1/workstation/qc-home',
      {
        department: requestDepartment,
        keyword: requestKeyword,
        priority_limit: 0,
      },
      { signal: controller.signal },
    )
    if (seq !== fetchSeq || controller.signal.aborted) return
    if (!res.success || !res.data?.clinical_qc)
      throw new Error(String(res.error || '首页聚合未返回'))
    homeData.value = res.data
    const incomingDepartments = (res.data.department_options ?? [])
      .map((dept) => dept.trim())
      .filter(Boolean)
    if (!requestDepartment && !requestKeyword) {
      cachedDepartmentOptions.value = incomingDepartments
    } else if (incomingDepartments.length) {
      const merged = new Set(cachedDepartmentOptions.value)
      for (const dept of incomingDepartments) merged.add(dept)
      cachedDepartmentOptions.value = Array.from(merged)
    }
  } catch {
    if (seq !== fetchSeq || controller.signal.aborted) return
    homeData.value = null
    loadError.value = true
  } finally {
    if (activeFetchController === controller) {
      activeFetchController = null
    }
    if (seq === fetchSeq) {
      loading.value = false
    }
  }
}

watch(
  confirmedResultsOnly,
  (restricted) => {
    if (restricted && analysisSort.value === 'gap') {
      analysisSort.value = 'metric'
    }
  },
  { immediate: true },
)

let routeFiltersInitialized = false

watch(
  [() => route.query.department, () => route.query.keyword],
  () => {
    const changed = applyRouteFilters()
    if (routeFiltersInitialized && !changed) return
    routeFiltersInitialized = true
    clearKeywordDebounceTimer()
    void fetchHome()
  },
  { immediate: true },
)

watch(
  departmentFilter,
  (nextDepartment) => {
    if (syncingFromRoute.value) return
    clearKeywordDebounceTimer()
    syncDepartmentQuery(nextDepartment)
    void fetchHome()
  },
  // 路由同步期间立即识别保护标记，由路由监听统一请求，避免重复加载。
  { flush: 'sync' },
)

watch(
  keyword,
  () => {
    if (syncingFromRoute.value) return
    clearKeywordDebounceTimer()
    keywordDebounceTimer = setTimeout(() => {
      keywordDebounceTimer = null
      void fetchHome()
    }, KEYWORD_DEBOUNCE_MS)
  },
  { flush: 'sync' },
)

onBeforeUnmount(() => {
  clearKeywordDebounceTimer()
  abortActiveFetch()
  fetchSeq += 1
})
</script>

<style scoped src="./styles/qc-overview.css"></style>
