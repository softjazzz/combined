<template>
  <main
    class="wv4-list min-w-0 flex-1"
    :class="{ 'record-pool-refined': !isStageQueueMode }"
  >
    <div class="mq-page wv4-list__page">
      <div class="wv4-list__stack">
        <div class="workstation-surface-enter">
          <section
            class="wv4-analysis-overview wv4-record-pool-hero"
            aria-labelledby="workstation-list-overview-title"
          >
            <div class="wv4-analysis-overview__header mq-page-head">
              <div class="mq-page-head__copy">
                <span class="mq-page-eyebrow">{{ overviewEyebrow }}</span>
                <h1
                  id="workstation-list-overview-title"
                  class="wv4-analysis-overview__title mq-page-title"
                >
                  {{ overviewTitle }}
                </h1>
                <p
                  v-if="isStageQueueMode"
                  class="wv4-analysis-overview__subtitle"
                >
                  {{ overviewSubtitle }}
                </p>
              </div>
              <div
                v-if="isFrontpageGenerateStage"
                class="wv4-analysis-overview__actions"
              >
                <a-button
                  size="small"
                  class="wv4-analysis-overview__action"
                  data-testid="frontpage-tender-validation-entry"
                  @click="tenderValidationOpen = true"
                >
                  招标字段验证
                </a-button>
                <a-button
                  size="small"
                  class="wv4-analysis-overview__action"
                  @click="emit('refresh')"
                >
                  刷新
                </a-button>
              </div>
            </div>

            <!-- 统计下钻放在页面最上方，进入即可看出“这是统计分析的命中病历”而非普通病历池 -->
            <AnalyticsDrilldownBar
              v-if="analyticsDrilldown && !isStageQueueMode"
              class="wv4-list__drilldown"
              :drilldown="analyticsDrilldown"
              :total="displayLoading ? null : displayServerTotal"
              @back="emit('back-to-analytics')"
              @clear="emit('clear-analytics-drilldown')"
            />

            <div
              class="wv4-analysis-overview__controls wv4-record-pool-filter mq-card"
              :class="{ 'wv4-record-pool-filter--pool': !isStageQueueMode }"
            >
              <div class="workbench-filter-toolbar">
                <a-input
                  :value="searchText"
                  class="workbench-controls__search-input"
                  :placeholder="searchPlaceholder"
                  :aria-label="searchPlaceholder"
                  size="large"
                  allow-clear
                  @update:value="emit('update:searchText', $event)"
                  @press-enter="emit('search')"
                >
                  <template #prefix>
                    <SearchOutlined class="text-slate-400" />
                  </template>
                </a-input>

                <div
                  v-if="!isStageQueueMode"
                  class="record-pool-date-field"
                  role="group"
                  aria-label="日期筛选"
                >
                  <span class="record-pool-field-label">
                    <CalendarDays
                      :size="15"
                      aria-hidden="true"
                    />
                  </span>
                  <a-select
                    :value="normalizedDateField"
                    class="record-pool-date-field__select"
                    size="large"
                    popup-class-name="wv4-record-pool-select-popup"
                    aria-label="日期筛选口径"
                    data-testid="record-pool-date-field-select"
                    @update:value="handleDateFieldChange"
                  >
                    <a-select-option
                      v-for="option in WORKSTATION_DATE_FIELD_OPTIONS"
                      :key="option.value"
                      :value="option.value"
                    >
                      {{ option.label }}
                    </a-select-option>
                  </a-select>
                  <a-range-picker
                    :value="dateRange || undefined"
                    :presets="dateRangePresets"
                    class="workbench-date-row__range"
                    :aria-label="`${formatWorkstationDateFieldLabel(dateField)}范围`"
                    size="large"
                    allow-clear
                    :allow-empty="[true, true]"
                    value-format="YYYY-MM-DD"
                    format="YYYY-MM-DD"
                    :placeholder="['开始日期', '结束日期']"
                    @update:value="handleDateRangeChange"
                  />
                </div>

                <div
                  v-if="!isStageQueueMode"
                  class="workbench-hosp-filter"
                  role="group"
                  aria-label="住院状态筛选"
                >
                  <span class="workbench-hosp-filter__label">住院状态</span>
                  <a-segmented
                    :value="hospFilter"
                    :options="hospOptions"
                    class="workbench-hosp-segmented"
                    aria-label="住院状态"
                    @update:value="emit('selectHospFilter', normalizeHospFilterValue($event))"
                  />
                  <!-- 暂按用户要求隐藏「核验当日在院」快捷按钮，保留 props / emits 及父级联动逻辑 -->
                  <a-button
                    v-if="false"
                    :type="syncScope === 'today_inpatient' ? 'primary' : 'default'"
                    :loading="hospitalizationStatusVerifying"
                    :disabled="hospitalizationStatusVerifying"
                    class="wv4-record-pool-filter__sync-shortcut"
                    @click="emit('toggleTodayInpatient')"
                  >
                    <component
                      :is="syncScope === 'today_inpatient' ? BadgeCheck : ShieldCheck"
                      :size="15"
                      aria-hidden="true"
                      class="record-pool-verify-icon"
                    />
                    {{ syncScope === 'today_inpatient' ? '当日在院 · 已核验' : '核验当日在院' }}
                  </a-button>
                </div>

                <div class="workbench-dept-filter">
                  <span
                    v-if="!isStageQueueMode"
                    id="record-pool-dept-label"
                    class="record-pool-field-label"
                  ><Building2
                    :size="15"
                    aria-hidden="true"
                  />科室</span>
                  <a-select
                    :aria-labelledby="!isStageQueueMode ? 'record-pool-dept-label' : undefined"
                    aria-label="科室筛选"
                    :value="readonlyDepartmentMode && lockedDepartment ? lockedDepartment : activeDept"
                    :disabled="readonlyDepartmentMode"
                    class="workbench-dept-select"
                    size="large"
                    show-search
                    popup-class-name="wv4-record-pool-select-popup"
                    :filter-option="filterDepartmentSelectOption"
                    @update:value="emit('selectDept', normalizeDepartmentValue($event))"
                  >
                    <a-select-option
                      v-for="dept in departmentSelectOptions"
                      :key="dept.name"
                      :value="dept.name"
                      :label="dept.name"
                    >
                      <span class="workbench-dept-select__option">
                        <span class="workbench-dept-select__name">{{ dept.name }}</span>
                        <span
                          v-if="showStageDepartmentOptionCount"
                          class="workbench-dept-select__count"
                        >{{
                          dept.total
                        }}</span>
                      </span>
                    </a-select-option>
                  </a-select>
                  <span
                    v-if="isStageQueueMode"
                    class="workbench-dept-filter__count"
                    :aria-label="`当前阶段共 ${activeDepartmentTotal} 份病历`"
                  >
                    {{ activeDepartmentTotal }}
                  </span>
                </div>

                <div
                  v-if="!isStageQueueMode"
                  class="workbench-doctor-filter"
                >
                  <span
                    id="record-pool-doctor-label"
                    class="record-pool-field-label"
                  ><Stethoscope
                    :size="15"
                    aria-hidden="true"
                  />主管医师</span>
                  <a-select
                    aria-labelledby="record-pool-doctor-label"
                    aria-label="主管医师筛选"
                    :value="activeDoctor"
                    class="workbench-doctor-select"
                    size="large"
                    show-search
                    popup-class-name="wv4-record-pool-select-popup"
                    :filter-option="filterDepartmentSelectOption"
                    @update:value="emit('selectDoctor', normalizeDoctorValue($event))"
                  >
                    <a-select-option
                      v-for="doctor in doctorSelectOptions"
                      :key="doctor.name"
                      :value="doctor.name"
                      :label="doctor.name"
                    >
                      <span class="workbench-dept-select__option">
                        <span class="workbench-dept-select__name">{{ doctor.name }}</span>
                      </span>
                    </a-select-option>
                  </a-select>
                </div>

                <div class="wv4-filter-actions">
                  <a-button
                    type="primary"
                    size="small"
                    class="wv4-filter-actions__button"
                    @click="emit('search')"
                  >
                    查询
                  </a-button>
                  <a-button
                    size="small"
                    class="wv4-filter-actions__button"
                    @click="emit('clear-filters')"
                  >
                    重置
                  </a-button>
                </div>
              </div>
              <div class="workbench-filter-summary wv4-record-pool-filter__summary">
                <span class="wv4-record-pool-filter__summary-text">{{ tableSummaryText }}</span>
                <div
                  v-if="!isStageQueueMode && activeFilterChips.length > 0"
                  class="wv4-filter-chips"
                  aria-label="已生效筛选条件"
                  data-testid="record-pool-filter-chips"
                >
                  <span
                    v-for="chip in activeFilterChips"
                    :key="chip.key"
                    class="wv4-filter-chip"
                    :data-testid="`filter-chip-${chip.key}`"
                  >
                    <span class="wv4-filter-chip__label">{{ chip.label }}</span>
                    <button
                      v-if="chip.removable"
                      type="button"
                      class="wv4-filter-chip__close"
                      :aria-label="`清除${chip.label}`"
                      :data-testid="`filter-chip-remove-${chip.key}`"
                      @click="emit('remove-filter-chip', chip.key)"
                    >
                      ×
                    </button>
                  </span>
                </div>
              </div>
            </div>

            <div
              v-if="isFrontpageGenerateStage"
              class="wv4-analysis-kpis"
            >
              <article
                v-for="card in kpiCards"
                :key="card.key"
                :class="['wv4-analysis-kpi-card', `wv4-analysis-kpi-card--${card.tone}`]"
              >
                <div class="wv4-analysis-kpi-card__icon">
                  <component :is="card.icon" />
                </div>
                <div class="min-w-0">
                  <div class="wv4-analysis-kpi-card__label">
                    {{ card.label }}
                  </div>
                  <div class="wv4-analysis-kpi-card__value">
                    {{ card.value }}
                  </div>
                  <div class="wv4-analysis-kpi-card__desc">
                    {{ card.desc }}
                  </div>
                </div>
              </article>
            </div>
          </section>
        </div>

        <Alert
          v-if="!displayLoading && loadError"
          type="error"
          class="wv4-list__status-alert wv4-list__status-alert--error"
          message="病历列表加载失败"
          show-icon
        >
          <template #action>
            <a-button
              size="small"
              @click="emit('refresh')"
            >
              重试
            </a-button>
          </template>
        </Alert>
        <Alert
          v-else-if="!isStageQueueMode && !displayLoading && qcSummaryState === 'unavailable'"
          type="warning"
          class="wv4-list__status-alert wv4-list__status-alert--warning"
          message="质控摘要暂不可用"
          show-icon
        >
          <template #action>
            <a-button
              size="small"
              data-testid="retry-qc-summary"
              @click="emit('refresh')"
            >
              重试
            </a-button>
          </template>
        </Alert>
        <Alert
          v-if="filterQcBlockedReason"
          type="warning"
          class="wv4-list__status-alert wv4-list__status-alert--warning"
          :message="filterQcBlockedReason"
          show-icon
          data-testid="filter-qc-blocked-warning"
        />

        <div
          v-if="isFrontpageGenerateStage"
          class="workstation-surface-enter"
        >
          <section class="wv4-stage-notice mq-card">
            <div class="wv4-stage-notice__title">
              生成指引
            </div>
            <div class="wv4-stage-notice__items">
              <span>优先处理“待生成 / 生成失败”病历，降低阻塞积压。</span>
              <span>批量生成后可在详情页复核草稿内容，不写入正式首页表。</span>
            </div>
          </section>
        </div>

        <div class="workstation-surface-enter workstation-surface-enter--delay-1">
          <BatchQcResultsPanel
            v-if="batchQcResults && !isStageQueueMode"
            :items="batchQcResults.items"
            :loading="batchQcResults.loading"
            :active-record-key="batchQcResults.activeRecordKey"
            export-scope="all"
            @open-record="emit('open-batch-qc-result', $event)"
            @exit="emit('exit-batch-qc-results')"
          />
          <div
            v-else
            class="wv4-record-pool-main"
            :class="{ 'wv4-record-pool-main--preview': !isStageQueueMode }"
          >
            <div class="wv4-record-pool-main__list">
              <BatchTablePanel
                :rows="workbenchRows"
                :selected-row-keys="selectedWorkbenchKeys"
                :summary-text="tableSummaryText"
                :current-page="currentPage"
                :page-size="pageSize"
                :total="displayServerTotal"
                :loading="displayLoading"
                :load-error="loadError"
                :empty-description="stageEmptyText"
                :title="isStageQueueMode ? stageMeta.tableTitle || '批量工作台' : '病历池列表'"
                :primary-action-label="
                  isStageQueueMode
                    ? stageMeta.batchActionText
                    : `质控所选（${selectedWorkbenchKeys.length}）`
                "
                :primary-action-loading="batchActionLoading"
                :show-filter-qc-action="!readonlyDepartmentMode && !isStageQueueMode && !filterQcBlockedReason"
                :filter-qc-count="qcScopeTotal"
                :filter-qc-loading="batchActionLoading"
                :row-action-label="stageMeta.singleActionText"
                :show-primary-action="!readonlyDepartmentMode"
                :show-selection="!readonlyDepartmentMode"
                :record-pool-mode="!isStageQueueMode"
                :sort-by="sortBy"
                :sort-order="sortOrder"
                :show-defer-action="false"
                :show-assign-action="false"
                :active-row-key="!isStageQueueMode ? activePreviewKey : undefined"
                @select-row="activePreviewKey = $event"
                @update:selected-row-keys="emit('update:selectedRowKeys', $event)"
                @open-record="emit('open-record', $event)"
                @batch-extract="emit('batch-extract', $event)"
                @filter-qc="emit('filter-qc')"
                @batch-defer="emit('batch-defer', $event)"
                @batch-assign="emit('batch-assign', $event)"
                @clear-filters="emit('clear-filters')"
                @page-change="handleBatchPageChange"
                @sort-change="(by, order) => emit('select-sort', by, order)"
              >
                <template
                  v-if="!isStageQueueMode && !readonlyDepartmentMode"
                  #toolbar-actions
                >
                  <RecordPoolQcTaskHistory />
                </template>
                <template
                  v-if="recordPoolQcTask && !isStageQueueMode"
                  #task-status
                >
                  <RecordPoolQcTaskStatusBar
                    :job="recordPoolQcTask"
                    :inline-result-viewer="true"
                    @dismiss="emit('dismiss-qc-task')"
                    @canceled="emit('canceled-qc-task', $event)"
                    @results-updated="handleQcTaskRefresh"
                    @completed="handleQcTaskRefresh"
                    @view-results="emit('view-qc-results', $event)"
                  />
                </template>
              </BatchTablePanel>
            </div>
            <RecordPoolPreviewPanel
              v-if="!isStageQueueMode"
              :row="previewRow"
              :qc-loading="batchActionLoading"
              :qc-summary-state="qcSummaryState"
              :allow-run-qc="!readonlyDepartmentMode"
              @open-record="emit('open-record', $event)"
              @run-qc="emit('preview-run-qc', $event)"
            />
          </div>
        </div>
      </div>
    </div>
    <FrontpageTenderValidationDrawer v-model:open="tenderValidationOpen" />
  </main>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Alert } from 'ant-design-vue'
import {
  Building2,
  Stethoscope,
  CalendarDays,
  ShieldCheck,
  BadgeCheck,
} from 'lucide-vue-next'
import {
  CheckCircleOutlined,
  FileTextOutlined,
  SearchOutlined,
  SyncOutlined,
  WarningOutlined,
} from '@ant-design/icons-vue'

import BatchTablePanel, { type WorkbenchRow } from './workbench/BatchTablePanel.vue'
import BatchQcResultsPanel from './workbench/BatchQcResultsPanel.vue'
import RecordPoolQcTaskHistory from './workbench/RecordPoolQcTaskHistory.vue'
import RecordPoolQcTaskStatusBar from './workbench/RecordPoolQcTaskStatusBar.vue'
import type { BatchResultRecordItem } from '../utils/batchResultViewer'
import AnalyticsDrilldownBar from './workbench/AnalyticsDrilldownBar.vue'
import type { AnalyticsDrilldown } from '../utils/analyticsDrilldown'
import RecordPoolPreviewPanel from './workbench/RecordPoolPreviewPanel.vue'
import FrontpageTenderValidationDrawer from './FrontpageTenderValidationDrawer.vue'
import type { SichuanBatchJob } from '../semantic-rules/types'
import type { PriorityCard, PriorityGroup } from './workbench/PriorityLane.vue'
import type { DeptInfo, DoctorInfo, QcSummaryLoadState } from '../types'
import type { WorkflowStageKey } from '@/types/workflow'
import type {
  InpatientSort,
  WorkstationDateField,
  WorkstationDateRange,
  WorkstationSortBy,
  WorkstationSortOrder,
} from '../composables/usePatientRecords'
import {
  WORKSTATION_DATE_FIELD_OPTIONS,
  buildActiveFilterChips,
  buildWorkstationDatePresets,
  filterDepartmentOption,
  formatWorkstationDateFieldLabel,
  normalizeWorkstationDateRange,
  type ActiveFilterChipKey,
} from '../utils/workstationFilterPresentation'
import { getActivePinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'
import { isDepartmentReadonlyRoles } from '@/utils/departmentScope'

const authStore = getActivePinia() ? useAuthStore() : null
const readonlyDepartmentMode = computed(() =>
  isDepartmentReadonlyRoles(authStore?.userRoles ?? []),
)
const lockedDepartment = computed(() =>
  readonlyDepartmentMode.value ? String(authStore?.user?.department || '').trim() : '',
)

interface StageMetaLike {
  pageTitle?: string
  pageDesc?: string
  tableTitle?: string
  batchActionText: string
  singleActionText: string
}

type HospFilterValue = 'all' | 'inpatient' | 'discharged' | 'unknown'

interface HospFilterOption {
  value: HospFilterValue
  label: string
}

const props = defineProps<{
  activePriorityGroup: string
  priorityGroups: PriorityGroup[]
  priorityCardsFiltered: PriorityCard[]
  isStageQueueMode: boolean
  searchText: string
  committedSearchText?: string
  dateRange: WorkstationDateRange
  committedDateRange?: WorkstationDateRange
  dateField: WorkstationDateField
  departmentSelectOptions: DeptInfo[]
  doctorSelectOptions: DoctorInfo[]
  quickDepartments: DeptInfo[]
  activeDept: string
  activeDoctor: string
  hospFilter: string
  hospOptions: HospFilterOption[]
  syncScope: 'all' | 'today_inpatient'
  inpatientSort: InpatientSort
  sortBy?: WorkstationSortBy
  sortOrder?: WorkstationSortOrder
  hospitalizationStatusVerifying: boolean
  workbenchRows: WorkbenchRow[]
  selectedWorkbenchKeys: string[]
  tableSummaryText: string
  displayLoading: boolean
  batchActionLoading: boolean
  stageMeta: StageMetaLike
  currentStageFilter?: WorkflowStageKey | ''
  listRecords: unknown[]
  stageEmptyText: string
  displayServerTotalPages: number
  currentPage: number
  pageSize: number
  displayServerTotal: number
  qcScopeTotal: number
  qcSummaryState: QcSummaryLoadState
  recordPoolQcTask?: SichuanBatchJob | null
  batchQcResults?: {
    jobId: string
    loading: boolean
    items: BatchResultRecordItem[]
    activeRecordKey?: string
  } | null
  analyticsDrilldown?: AnalyticsDrilldown | null
  loadError: boolean
}>()

const emit = defineEmits<{
  'update:activePriorityGroup': [value: string]
  'update:searchText': [value: string]
  'update:dateRange': [value: WorkstationDateRange]
  'update:dateField': [value: WorkstationDateField]
  'update:selectedRowKeys': [keys: string[]]
  'priority-open': [recordId: string]
  'priority-defer': [recordId: string]
  selectDept: [deptName: string]
  selectDoctor: [doctorName: string]
  selectHospFilter: [value: HospFilterValue]
  selectInpatientSort: [value: InpatientSort]
  'select-sort': [sortBy: WorkstationSortBy, sortOrder: WorkstationSortOrder]
  'select-date-field': [value: WorkstationDateField]
  'select-date-range': [value: WorkstationDateRange]
  'remove-filter-chip': [key: ActiveFilterChipKey]
  toggleTodayInpatient: []
  'open-record': [recordId: string]
  'batch-extract': [keys: string[]]
  'preview-run-qc': [recordKey: string]
  'filter-qc': []
  'dismiss-qc-task': []
  'canceled-qc-task': [job: SichuanBatchJob]
  'view-qc-results': [job: SichuanBatchJob]
  'open-batch-qc-result': [payload: { item: BatchResultRecordItem; queue: BatchResultRecordItem[]; index: number }]
  'exit-batch-qc-results': []
  'back-to-analytics': []
  'clear-analytics-drilldown': []
  'batch-defer': [keys: string[]]
  'batch-assign': [keys: string[]]
  'clear-filters': []
  search: []
  refresh: []
  'page-change': [page: number, pageSize?: number]
}>()

function handleBatchPageChange(page: number, pageSize?: number) {
  emit('page-change', page, pageSize)
}

function normalizeDepartmentValue(value: unknown): string {
  return String(value || '全部科室').trim() || '全部科室'
}

function normalizeDoctorValue(value: unknown): string {
  return String(value || '全部主管医师').trim() || '全部主管医师'
}

function normalizeHospFilterValue(value: unknown): HospFilterValue {
  const normalized = String(value || 'all').trim()
  return normalized === 'inpatient' || normalized === 'discharged' || normalized === 'unknown' ? normalized : 'all'
}

const normalizedDateField = computed<Extract<WorkstationDateField, 'visit' | 'discharge' | 'admission'>>(
  () =>
    props.dateField === 'discharge' || props.dateField === 'admission' ? props.dateField : 'visit',
)

const dateRangePresets = computed(() => buildWorkstationDatePresets())

function handleDateFieldChange(value: unknown) {
  const normalized: WorkstationDateField =
    value === 'discharge' || value === 'admission' ? value : 'visit'
  emit('update:dateField', normalized)
  emit('select-date-field', normalized)
}

function handleDateRangeChange(value: unknown) {
  const normalized = normalizeWorkstationDateRange(value)
  emit('update:dateRange', normalized)
  emit('select-date-range', normalized)
}

const activeFilterChips = computed(() =>
  buildActiveFilterChips({
    activeDept:
      readonlyDepartmentMode.value && lockedDepartment.value
        ? lockedDepartment.value
        : props.activeDept,
    activeDoctor: props.activeDoctor,
    keyword: props.committedSearchText ?? props.searchText,
    hospFilter: props.hospFilter,
    dateField: props.dateField,
    dateRange: props.committedDateRange !== undefined ? props.committedDateRange : props.dateRange,
    sortBy: props.sortBy || 'default',
    sortOrder: props.sortOrder || 'desc',
    readonlyDepartmentMode: readonlyDepartmentMode.value,
  }),
)

function filterDepartmentSelectOption(
  input: string,
  option?: { value?: unknown; label?: unknown },
) {
  return filterDepartmentOption(input, option)
}

const tenderValidationOpen = ref(false)

// 病历池：点击行在右侧预览，当前行不在本页时回到第一行
const activePreviewKey = ref('')
const rowKeyOf = (row: WorkbenchRow) => row.recordKey || row.id
watch(
  () => props.workbenchRows,
  (rows) => {
    if (!rows.some((row) => rowKeyOf(row) === activePreviewKey.value)) {
      activePreviewKey.value = rows[0] ? rowKeyOf(rows[0]) : ''
    }
  },
  { immediate: true },
)
const previewRow = computed(
  () => props.workbenchRows.find((row) => rowKeyOf(row) === activePreviewKey.value) ?? null,
)

const isFrontpageGenerateStage = computed(() => props.currentStageFilter === 'frontpage_generate')

const isAnalyticsDrilldown = computed(() => Boolean(props.analyticsDrilldown) && !props.isStageQueueMode)
const filterQcBlockedReason = computed(() => {
  if (props.isStageQueueMode) return ''
  if (isAnalyticsDrilldown.value) {
    return '统计分析下钻结果暂不支持「质控当前筛选」，请勾选病历后使用「质控所选」。'
  }
  if (props.hospFilter === 'unknown') {
    return '「状态未知」筛选暂不支持「质控当前筛选」，请勾选病历后使用「质控所选」。'
  }
  return ''
})

let lastRefreshedTaskId = ''
watch(
  () => props.recordPoolQcTask?.id,
  () => {
    lastRefreshedTaskId = ''
  },
)
function handleQcTaskRefresh() {
  const jobId = String(props.recordPoolQcTask?.id || '')
  if (jobId && lastRefreshedTaskId === jobId) return
  lastRefreshedTaskId = jobId
  emit('refresh')
}

const overviewEyebrow = computed(() => {
  if (props.isStageQueueMode) return '首页与结算清单 · 批量工作台'
  return isAnalyticsDrilldown.value ? '统计分析 · 下钻结果' : '质控作业 · 全部病历'
})

const overviewTitle = computed(() => {
  if (isFrontpageGenerateStage.value) return props.stageMeta.pageTitle || '参考首页生成队列'
  if (isAnalyticsDrilldown.value) {
    const ruleId = props.analyticsDrilldown?.ruleId
    return ruleId ? `${ruleId} 命中病历` : '统计下钻病历'
  }
  return '病历池'
})

const overviewSubtitle = computed(() =>
  isFrontpageGenerateStage.value
    ? props.stageMeta.pageDesc || '对待生成病历进行批量生成和阻塞清理，不影响正式首页数据。'
    : '筛选病历，发起质控',
)

const searchPlaceholder = computed(() =>
  isFrontpageGenerateStage.value ? '搜索病案号、姓名、住院号、生成状态' : '搜索患者、住院号、科室',
)

const activeDepartmentTotal = computed(() => {
  if (props.isStageQueueMode) {
    return Math.max(0, Number(props.displayServerTotal || 0))
  }
  const selected = props.departmentSelectOptions.find(
    (department) => department.name === props.activeDept,
  )
  return selected?.total ?? props.qcScopeTotal
})

const showStageDepartmentOptionCount = computed(() => {
  if (!props.isStageQueueMode) return false
  if (props.searchText.trim()) return false
  const serverTotal = Math.max(0, Number(props.displayServerTotal || 0))
  const selected = props.departmentSelectOptions.find(
    (department) => department.name === props.activeDept,
  )
  return Boolean(selected && Number(selected.total || 0) === serverTotal)
})

const totalRows = computed(() =>
  isFrontpageGenerateStage.value ? props.displayServerTotal : props.qcScopeTotal,
)

const pendingGenerateCount = computed(
  () =>
    props.workbenchRows.filter((row) => /(待生成|待处理|pending)/i.test(row.stageStatus)).length,
)

const generatingCount = computed(
  () =>
    props.workbenchRows.filter((row) => /(生成中|处理中|running)/i.test(row.stageStatus)).length,
)

const failedGenerateCount = computed(
  () =>
    props.workbenchRows.filter((row) => /(失败|异常|错误|failed)/i.test(row.stageStatus)).length,
)

const failedRate = computed(() => {
  if (totalRows.value <= 0) return 0
  return Math.round((failedGenerateCount.value / totalRows.value) * 100)
})

const kpiCards = computed(() => [
  {
    key: 'total',
    label: '待生成总量',
    value: totalRows.value,
    desc: '当前筛选范围内病历总数',
    icon: FileTextOutlined,
    tone: 'brand',
  },
  {
    key: 'pending',
    label: '待生成',
    value: pendingGenerateCount.value,
    desc: '尚未启动生成任务',
    icon: CheckCircleOutlined,
    tone: 'success',
  },
  {
    key: 'running',
    label: '生成中',
    value: generatingCount.value,
    desc: '后台任务执行中',
    icon: SyncOutlined,
    tone: 'info',
  },
  {
    key: 'failed-rate',
    label: '失败占比',
    value: `${failedRate.value}%`,
    desc: '需优先排查失败病历',
    icon: WarningOutlined,
    tone: 'warning',
  },
])
</script>

<style scoped>
@import '../styles/record-pool-refined.css';

.wv4-list__drilldown {
  margin-bottom: 12px;
}
</style>
