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
        type="text"
        class="mq-input wa-roster__search-input"
        placeholder="搜索姓名、床号、住院号、诊断"
        aria-label="搜索管床患者"
        data-testid="wa-roster-search"
        @compositionstart="isComposing = true"
        @compositionend="onCompositionEnd"
        @input="onSearchInput"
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
      正在加载授权在院患者与窗口动态…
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
      <span v-else-if="filter === 'post_op' && !metricAvailability.post_op">
        术后来源暂不可用，无法按术后筛选。
      </span>
      <span v-else-if="filter === 'has_new' && signalStatus !== 'ok'">
        {{ signalStatus === 'unavailable' ? '临床数据暂不可用，无法按动态筛选。' : '部分临床来源暂不可用，当前可用来源下暂无符合条件的在院患者。' }}
      </span>
      <span v-else>没有符合当前条件的在院患者。</span>
    </div>

    <div
      v-else
      class="wa-roster__list"
      role="listbox"
      aria-label="在院患者列表"
      data-testid="wa-roster-list"
    >
      <div
        v-for="patient in filteredPatients"
        :key="caseKeyOf(patient)"
        role="option"
        tabindex="0"
        class="wa-prow"
        :class="{ 'is-active': caseKeyOf(patient) === selectedCaseKey }"
        :aria-selected="caseKeyOf(patient) === selectedCaseKey"
        :data-testid="`wa-roster-row-${patient.visit_id}`"
        @click="$emit('select', patient)"
        @keydown.enter.prevent="$emit('select', patient)"
        @keydown.space.prevent="$emit('select', patient)"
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
import { computed, ref, watch } from 'vue'
import { Star } from 'lucide-vue-next'
import MqIcon from '@/components/icons/MqIcon.vue'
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
  return buildCaseRecordKey(p.institute_id, p.patient_id, p.visit_id) || `${p.institute_id}||${p.patient_id}||${p.visit_id}`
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
  let total = 0
  if (props.metricAvailability.new_report && typeof p.new_report_count === 'number') {
    total += p.new_report_count
  }
  if (props.metricAvailability.new_consultation && typeof p.new_consultation_count === 'number') {
    total += p.new_consultation_count
  }
  if (props.metricAvailability.new_critical && typeof p.new_critical_count === 'number') {
    total += p.new_critical_count
  }
  return total
}

const filteredPatients = computed(() => {
  const q = localSearch.value.trim().toLowerCase()
  const list = props.patients.filter((p) => {
    if (q) {
      const hay = `${p.name} ${p.bed_no} ${p.visit_id} ${p.diagnosis} ${p.department}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    if (props.filter === 'starred') return p.is_starred
    if (props.filter === 'has_new') return props.signalStatus !== 'unavailable' && rowNewCount(p) > 0
    if (props.filter === 'post_op') return props.metricAvailability.post_op && p.post_op_days !== null
    return true
  })

  return [...list].sort((a, b) => {
    if (props.sort === 'bed') {
      const ab = a.bed_no?.trim() || ''
      const bb = b.bed_no?.trim() || ''
      if (!ab && !bb) return a.visit_id.localeCompare(b.visit_id)
      if (!ab) return 1
      if (!bb) return -1
      return ab.localeCompare(bb, 'zh-CN', { numeric: true })
    }
    if (props.sort === 'visit') {
      return a.visit_id.localeCompare(b.visit_id)
    }
    const critDiff = Number(hasCritical(b)) - Number(hasCritical(a))
    if (critDiff !== 0) return critDiff
    const starDiff = Number(b.is_starred) - Number(a.is_starred)
    if (starDiff !== 0) return starDiff
    const newDiff = rowNewCount(b) - rowNewCount(a)
    if (newDiff !== 0) return newDiff
    return a.visit_id.localeCompare(b.visit_id)
  })
})
</script>

<style scoped src="../../styles/ward-assistant.css"></style>
