<template>
  <aside
    class="mq-card wa-roster"
    aria-label="管床花名册"
    data-testid="wa-roster-pane"
  >
    <div class="wa-roster__head">
      <h2 class="wa-sub-title">
        管床花名册
        <span class="wa-desc wa-num">({{ filteredPatients.length }}/{{ patients.length }})</span>
      </h2>
      <select
        :value="sort"
        aria-label="花名册排序方式"
        class="mq-input wa-roster__sort"
        data-testid="wa-roster-sort"
        @change="onSortChange"
      >
        <option value="priority">
          按重要程度
        </option>
        <option value="bed">
          按床号
        </option>
        <option value="visit">
          按住院号
        </option>
      </select>
    </div>

    <label class="wa-roster__search">
      <span
        class="wa-roster__search-icon"
        aria-hidden="true"
      >
        <MqIcon
          name="search"
          :size="15"
        />
      </span>
      <input
        :value="localSearch"
        type="search"
        class="mq-input wa-roster__search-input"
        placeholder="搜索姓名、床号、住院号、诊断"
        aria-label="搜索管床患者"
        title="输入姓名、床号、住院号或诊断，唯一结果按回车选中，方向键切床"
        data-testid="wa-roster-search"
        @compositionstart="isComposing = true"
        @compositionend="onCompositionEnd"
        @input="onSearchInput"
        @keydown="onSearchKey"
      >
    </label>

    <div
      class="wa-roster__filters"
      role="group"
      aria-label="管床花名册筛选"
    >
      <button
        v-for="item in FILTER_OPTIONS"
        :key="item.key"
        type="button"
        class="wa-chip"
        :class="{ 'is-active': filter === item.key }"
        :aria-pressed="filter === item.key"
        :data-testid="`wa-roster-filter-${item.key}`"
        @click="$emit('update:filter', item.key)"
      >
        {{ item.label }}
      </button>
    </div>

    <div
      v-if="rosterCoverageStatus === 'registration_empty_with_admissions'"
      class="wa-banner wa-banner--warning"
      role="alert"
      data-testid="wa-roster-coverage-notice"
    >
      <MqIcon
        name="pending"
        :size="15"
      />
      <span>{{ rosterCoverageNotice || '当前数据源在院登记表为空但存在入院记录，在院名单未完整覆盖，不代表已确认 0 名在院患者。' }}</span>
    </div>

    <div
      v-if="truncated"
      class="wa-banner wa-banner--warning"
      role="status"
      data-testid="wa-roster-truncated"
    >
      <MqIcon
        name="pending"
        :size="15"
      />
      <span>授权在院共 {{ totalAuthorized }} 人，当前按上限展示前 {{ cap }} 人。</span>
    </div>

    <div
      v-if="loading"
      class="wa-empty-box"
      role="status"
      data-testid="wa-roster-loading"
    >
      正在加载在院患者…
    </div>

    <div
      v-else-if="error"
      class="wa-banner wa-banner--danger"
      role="alert"
      data-testid="wa-roster-error"
    >
      <span class="wa-banner__msg">{{ error }}</span>
      <button
        type="button"
        class="mq-btn wa-btn-xs"
        @click="$emit('retry')"
      >
        重试
      </button>
    </div>

    <div
      v-else-if="!filteredPatients.length"
      class="wa-empty-box"
      role="status"
      data-testid="wa-roster-empty"
    >
      <span v-if="rosterCoverageStatus === 'registration_empty_with_admissions'">
        在院登记表暂未同步当前在院名单（检测到入院记录），不可判定为 0 名在院患者。
      </span>
      <span v-else-if="unavailableFilter">
        {{ unavailableFilter }}来源暂不可用，请切换筛选。
      </span>
      <span v-else-if="filter === 'has_new' && signalStatus !== 'ok'">
        {{ signalStatus === 'unavailable' ? '临床数据暂不可用，无法按动态筛选。' : '部分临床来源暂不可用，当前可用来源下暂无符合条件的在院患者。' }}
      </span>
      <span v-else>没有符合当前条件的在院患者。</span>
    </div>

    <div
      v-else
      ref="listEl"
      class="wa-roster__list"
      role="listbox"
      aria-label="在院患者列表"
      data-testid="wa-roster-list"
    >
      <div
        v-for="(patient, index) in filteredPatients"
        :key="caseKeyOf(patient)"
        role="option"
        tabindex="0"
        class="wa-prow"
        :class="{ 'is-active': caseKeyOf(patient) === selectedCaseKey }"
        :aria-selected="caseKeyOf(patient) === selectedCaseKey"
        :data-testid="`wa-roster-row-${patient.visit_id}`"
        @click="$emit('select', patient)"
        @keydown.down.self.exact.prevent="moveToRow(index + 1)"
        @keydown.up.self.exact.prevent="moveToRow(index - 1)"
        @keydown.enter.self.prevent="$emit('select', patient)"
        @keydown.space.self.prevent="$emit('select', patient)"
      >
        <div
          class="wa-bed"
          :class="{ 'wa-bed--empty': !patient.bed_no?.trim() }"
          :data-testid="`wa-roster-bed-${patient.visit_id}`"
        >
          <template v-if="patient.bed_no?.trim()">
            {{ patient.bed_no.trim() }}
          </template>
          <template v-else>
            床号<br>未同步
          </template>
        </div>

        <div class="wa-prow__body">
          <div class="wa-prow__name">
            <span>{{ patient.name || '未命名患者' }}</span>
            <span class="wa-prow__meta">
              {{ [patient.sex, formatAge(patient.age)].filter(Boolean).join(' · ') }}
            </span>
            <span
              v-if="patient.has_unread && signalStatus !== 'unavailable'"
              class="wa-dot wa-dot--info"
              title="自上次查看有未读动态"
            />
          </div>
          <div
            class="wa-prow__dx"
            :title="patient.diagnosis"
          >
            {{ patient.diagnosis || '待补充主诊断' }}
          </div>
          <div class="wa-prow__days wa-num">
            <span>{{ patient.admission_days !== null ? `住院第 ${patient.admission_days} 天` : '在院' }}</span>
            <template v-if="metricAvailability.post_op && patient.post_op_days !== null">
              <span> · {{ patient.post_op_days === 0 ? '术后当日' : `术后第 ${patient.post_op_days} 天` }}</span>
            </template>
            <template v-else-if="!metricAvailability.post_op && signalStatus !== 'ok'">
              <span> · 术后天数暂不可用</span>
            </template>
          </div>
        </div>

        <div class="wa-prow__sig">
          <button
            type="button"
            class="wa-star-btn"
            :class="{ 'is-active': patient.is_starred }"
            :aria-pressed="patient.is_starred"
            :aria-label="patient.is_starred ? `取消星标 ${patient.name}` : `重点星标 ${patient.name}`"
            :data-testid="`wa-roster-star-${patient.visit_id}`"
            @click.stop="$emit('toggle-star', patient)"
          >
            <Star
              :size="15"
              :fill="patient.is_starred ? 'currentColor' : 'none'"
            />
          </button>

          <div class="wa-prow__sig-row">
            <template v-if="signalStatus === 'unavailable'">
              <span>暂不可用</span>
            </template>
            <template v-else-if="rowNewCount(patient) > 0">
              <span
                class="wa-dot"
                :class="hasCritical(patient) ? 'wa-dot--danger' : 'wa-dot--info'"
                :title="hasCritical(patient) ? '含危急值提醒' : '窗口内有新增动态'"
              />
              <span class="wa-num">
                {{ rowNewCount(patient) }} 新{{ signalStatus === 'partial' ? '(部分)' : '' }}
              </span>
            </template>
            <template v-else-if="signalStatus === 'partial'">
              <span>部分缺失</span>
            </template>
            <template v-else>
              <span>无新增</span>
            </template>
          </div>
        </div>
      </div>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Star } from 'lucide-vue-next'
import MqIcon from '@/components/icons/MqIcon.vue'
import { matchesWardRoster, sortWardRoster, wardPatientNewCount } from '@/services/ward-assistant-service'
import type {
  WardMetricAvailability,
  WardRosterFilter,
  WardRosterPatient,
  WardRosterSort,
  WardSignalStatus,
} from '@/services/ward-assistant-service'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'

const FILTER_OPTIONS: ReadonlyArray<{ key: WardRosterFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'has_new', label: '有新动态' },
  { key: 'starred', label: '重点星标' },
  { key: 'post_op', label: '术后' },
]

const props = defineProps<{
  patients: readonly WardRosterPatient[]
  selectedCaseKey: string
  loading: boolean
  error: string
  signalStatus: WardSignalStatus
  metricAvailability: WardMetricAvailability
  truncated: boolean
  totalAuthorized: number
  cap: number
  rosterCoverageStatus?: string
  rosterCoverageNotice?: string
  sort: WardRosterSort
  filter: WardRosterFilter
  searchQuery: string
}>()

const emit = defineEmits<{
  select: [patient: WardRosterPatient]
  'toggle-star': [patient: WardRosterPatient]
  'update:sort': [value: WardRosterSort]
  'update:filter': [value: WardRosterFilter]
  'update:searchQuery': [value: string]
  retry: []
}>()

const localSearch = ref(props.searchQuery)
const isComposing = ref(false)
const listEl = ref<HTMLElement | null>(null)

function moveToRow(index: number) {
  const patient = filteredPatients.value[index]
  if (!patient || !listEl.value) return
  emit('select', patient)
  void nextTick(() => {
    const row = listEl.value?.querySelector<HTMLElement>('[aria-selected="true"]')
    row?.focus({ preventScroll: true })
    row?.scrollIntoView?.({ block: 'nearest' })
  })
}

function onSearchKey(event: KeyboardEvent) {
  if (event.isComposing || isComposing.value || event.keyCode === 229 ||
      event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return
  if (event.key === 'Enter' && filteredPatients.value.length === 1) {
    event.preventDefault()
    moveToRow(0)
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    moveToRow(event.key === 'ArrowDown' ? 0 : filteredPatients.value.length - 1)
  }
}

watch(
  () => props.searchQuery,
  (next) => {
    if (!isComposing.value && next !== localSearch.value) {
      localSearch.value = next
    }
  },
)

function onSearchInput(event: Event) {
  const val = (event.target as HTMLInputElement).value
  localSearch.value = val
  if (!isComposing.value) {
    emit('update:searchQuery', val)
  }
}

function onCompositionEnd(event: CompositionEvent) {
  isComposing.value = false
  const val = (event.target as HTMLInputElement).value
  localSearch.value = val
  emit('update:searchQuery', val)
}

function onSortChange(event: Event) {
  const val = (event.target as HTMLSelectElement).value as WardRosterSort
  emit('update:sort', val)
}

function caseKeyOf(p: WardRosterPatient): string {
  return buildCaseRecordKey(p.institute_id, p.patient_id, p.visit_id) || ''
}

function formatAge(age: string | number | null | undefined): string {
  if (age === null || age === undefined || age === '') return ''
  const text = String(age).trim()
  return /^\d+(?:\.\d+)?$/.test(text) ? `${text}岁` : text
}

function hasCritical(p: WardRosterPatient): boolean {
  return props.metricAvailability.new_critical && (p.new_critical_count ?? 0) > 0
}

function rowNewCount(p: WardRosterPatient): number {
  return wardPatientNewCount(p, props.metricAvailability)
}

const unavailableFilter = computed(() => {
  const key = props.filter
  if (key === 'all' || key === 'starred' || key === 'has_new') return ''
  if (props.signalStatus !== 'unavailable' && props.metricAvailability[key]) return ''
  return { post_op: '术后', new_report: '报告', new_consultation: '会诊', new_critical: '危急值' }[key]
})

const filteredPatients = computed(() => {
  const list = props.patients.filter((p) =>
    matchesWardRoster(p, props.searchQuery, props.filter, props.signalStatus, props.metricAvailability),
  )

  return sortWardRoster(list, props.sort, props.metricAvailability)
})

// 从待办或清单返回时仅定位名册内的当前床，不改变工作台外层滚动位置。
watch([listEl, () => props.selectedCaseKey, filteredPatients], () => {
  const list = listEl.value
  const row = list?.querySelector<HTMLElement>('[aria-selected="true"]')
  if (!list || !row) return
  const bounds = list.getBoundingClientRect()
  const target = row.getBoundingClientRect()
  if (target.top < bounds.top) list.scrollTop += target.top - bounds.top
  else if (target.bottom > bounds.bottom) list.scrollTop += target.bottom - bounds.bottom
}, { flush: 'post' })
</script>

<style scoped src="../../styles/ward-assistant.css"></style>

<style scoped>
.wa-roster {
  gap: 5px;
  padding: 9px;
  min-width: 0;
}

.wa-roster__search-input {
  height: 30px;
}

.wa-roster__filters {
  gap: 4px;
}

.wa-roster__filters .wa-chip {
  height: 26px;
  padding-inline: 8px;
}

.wa-roster__list {
  gap: 1px;
}

.wa-prow {
  grid-template-columns: 40px minmax(0, 1fr) auto;
  padding: 3px 6px;
  gap: 6px;
  line-height: 15px;
  border-radius: var(--mq-radius-control);
}

.wa-prow:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: -2px;
}

.wa-prow .wa-bed {
  width: 40px;
  min-height: 36px;
  height: auto;
  overflow-wrap: anywhere;
}

.wa-prow__name {
  flex-wrap: wrap;
  gap: 0 4px;
  overflow-wrap: anywhere;
}

.wa-prow__meta {
  white-space: nowrap;
}

.wa-prow__sig {
  gap: 2px;
}
</style>
