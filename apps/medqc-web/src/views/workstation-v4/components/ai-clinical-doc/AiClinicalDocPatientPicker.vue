<template>
  <a-modal
    :open="open"
    wrap-class-name="mq-modal ai-doc-picker-modal"
    width="min(840px, 94vw)"
    centered
    :footer="null"
    destroy-on-close
    @cancel="handleClose"
  >
    <template #title>
      <div class="ai-doc-picker__head">
        <span
          class="ai-doc-picker__icon"
          aria-hidden="true"
        >
          <AiClinicalDocIcon
            :name="targetToolIcon"
            :size="20"
          />
        </span>
        <div>
          <h2 class="mq-card__title">
            选择患者与住院记录 · {{ targetToolLabel }}
          </h2>
          <p class="mq-card__desc">
            支持按姓名、住院号、患者 ID 或科室检索；若同一患者存在多次住院，请明确选定目标住院记录。
          </p>
        </div>
      </div>
    </template>

    <div
      class="ai-doc-picker__toolbar"
      data-testid="ai-doc-picker-toolbar"
    >
      <form
        class="ai-doc-picker__search"
        @submit.prevent="handleSearch"
      >
        <input
          v-model="keyword"
          type="text"
          class="mq-input"
          placeholder="输入患者姓名、住院号、患者 ID 或科室"
          aria-label="检索患者与住院记录"
          data-testid="ai-doc-picker-search-input"
        >
        <button
          type="submit"
          class="mq-btn mq-btn--primary"
          :disabled="loading"
          data-testid="ai-doc-picker-search-btn"
        >
          检索
        </button>
        <button
          v-if="keyword.trim() || hospitalStatus !== 'all'"
          type="button"
          class="mq-btn"
          :disabled="loading"
          data-testid="ai-doc-picker-reset-btn"
          @click="handleReset"
        >
          重置
        </button>
      </form>

      <div
        class="mq-segmented mq-segmented--sm"
        role="group"
        aria-label="住院状态筛选"
      >
        <button
          v-for="option in statusOptions"
          :key="option.value"
          type="button"
          class="mq-segmented__item"
          :class="{ 'is-active': hospitalStatus === option.value }"
          :aria-pressed="hospitalStatus === option.value"
          :disabled="loading"
          :data-testid="`ai-doc-picker-status-${option.value}`"
          @click="handleStatusChange(option.value)"
        >
          {{ option.label }}
        </button>
      </div>
    </div>

    <div
      class="ai-doc-picker__list"
      data-testid="ai-doc-picker-list"
      :aria-busy="loading"
    >
      <div
        v-if="loading"
        class="ai-doc-picker__empty"
        role="status"
        data-testid="ai-doc-picker-loading"
      >
        <a-spin />
        <span>正在加载患者与住院记录…</span>
      </div>

      <div
        v-else-if="loadError"
        class="ai-doc-picker__error"
        role="alert"
        data-testid="ai-doc-picker-error"
      >
        <strong>读取患者列表失败</strong>
        <span>{{ loadError }}</span>
        <button
          type="button"
          class="mq-btn"
          data-testid="ai-doc-picker-retry-btn"
          @click="fetchRecords(currentPage)"
        >
          重新加载
        </button>
      </div>

      <div
        v-else-if="!records.length"
        class="ai-doc-picker__empty mq-soft"
        role="status"
        data-testid="ai-doc-picker-empty"
      >
        <strong>未找到符合条件的患者住院记录</strong>
        <span>请调整姓名、住院号、科室关键词或切换住院状态后重试。</span>
        <button
          v-if="keyword.trim() || hospitalStatus !== 'all'"
          type="button"
          class="mq-btn"
          @click="handleReset"
        >
          清除筛选条件
        </button>
      </div>

      <template v-else>
        <button
          v-for="item in records"
          :key="rowDomKey(item)"
          type="button"
          class="ai-doc-picker__row"
          :class="{ 'is-selected': isSelected(item) }"
          :disabled="!recordTriKey(item)"
          :data-testid="`ai-doc-picker-row-${item.visitId}`"
          @click="selectCandidate(item)"
        >
          <div class="ai-doc-picker__row-main">
            <div class="ai-doc-picker__row-top">
              <span class="ai-doc-picker__name">{{ item.name || '未提供姓名' }}</span>
              <span class="ai-doc-picker__sub">{{ formatDemographics(item) }}</span>
              <span
                class="mq-status"
                :class="hospitalStatusClass(item)"
              >
                {{ hospitalStatusLabel(item) }}
              </span>
              <span
                v-if="visitCountFor(item) > 1"
                class="mq-status mq-status--warning"
                data-testid="ai-doc-picker-multi-visit-badge"
              >
                多次住院 · 共 {{ visitCountFor(item) }} 次
              </span>
              <span
                v-if="isCurrentCase(item)"
                class="mq-status mq-status--info"
              >
                当前已选
              </span>
            </div>

            <div class="ai-doc-picker__row-meta">
              <span class="mq-mono">住院号 {{ item.visitId || '—' }}</span>
              <span class="mq-mono">患者 ID {{ item.patientId || '—' }}</span>
              <span v-if="item.department">{{ item.department }}</span>
              <span v-if="item.admissionDate">入院 {{ formatDateOnly(item.admissionDate) }}</span>
              <span v-if="item.dischargeDate">出院 {{ formatDateOnly(item.dischargeDate) }}</span>
            </div>

            <div
              v-if="item.diagnosis"
              class="ai-doc-picker__diagnosis"
              :title="item.diagnosis"
            >
              诊断：{{ item.diagnosis }}
            </div>
            <div
              v-else-if="!recordTriKey(item)"
              class="ai-doc-picker__diagnosis"
            >
              缺少完整院区/患者/住院三键标识，暂不可发起生成
            </div>
          </div>

          <span class="ai-doc-picker__row-action">
            <span
              class="mq-btn ai-doc-action-btn"
              :class="{ 'mq-btn--primary': isSelected(item) }"
            >
              {{ isSelected(item) ? '已选定' : '选择此住院' }}
            </span>
          </span>
        </button>
      </template>
    </div>

    <footer class="ai-doc-picker__footer">
      <div class="ai-doc-picker__pager">
        <span>共 {{ total }} 条住院记录</span>
        <template v-if="totalPages > 1">
          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            :disabled="loading || currentPage <= 1"
            data-testid="ai-doc-picker-prev-page"
            @click="fetchRecords(currentPage - 1)"
          >
            上一页
          </button>
          <span>第 {{ currentPage }} / {{ totalPages }} 页</span>
          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            :disabled="loading || currentPage >= totalPages"
            data-testid="ai-doc-picker-next-page"
            @click="fetchRecords(currentPage + 1)"
          >
            下一页
          </button>
        </template>
      </div>

      <div class="ai-doc-picker__footer-actions">
        <button
          type="button"
          class="mq-btn"
          @click="handleClose"
        >
          取消
        </button>
        <button
          type="button"
          class="mq-btn mq-btn--primary"
          :disabled="!selectedRecord || confirming"
          data-testid="ai-doc-picker-confirm-btn"
          @click="confirmSelection"
        >
          确认并进入{{ targetToolLabel }}
        </button>
      </div>
    </footer>
  </a-modal>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Modal as AModal, Spin as ASpin } from 'ant-design-vue'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import { ApiService } from '@/services/apiService'
import { extractApiErrorMessageFromError } from '@/utils/api-envelope'
import { clinicalSourceForRequest } from '@/utils/clinical-source'
import { normalizeRecord } from '../../normalize'
import type { PatientRecord } from '../../types'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import { WORKSTATION_LIST_PAGE_SIZE } from '../../utils/workstationListPagination'
import AiClinicalDocIcon, { type ClinicalDocIconName } from './AiClinicalDocIcon.vue'

export type PickerHospitalStatus = 'all' | 'inpatient' | 'discharged'

const WORKSTATION_LIST_URL = '/api/medical-records/workstation'

const props = withDefaults(
  defineProps<{
    open: boolean
    targetToolLabel: string
    targetToolIcon: ClinicalDocIconName
    currentCaseKey?: string
  }>(),
  {
    currentCaseKey: '',
  },
)

const emit = defineEmits<{
  'update:open': [open: boolean]
  select: [record: PatientRecord]
}>()

const statusOptions: ReadonlyArray<{ value: PickerHospitalStatus; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'inpatient', label: '在院' },
  { value: 'discharged', label: '已出院' },
]

const keyword = ref('')
const hospitalStatus = ref<PickerHospitalStatus>('all')
const records = ref<PatientRecord[]>([])
const loading = ref(false)
const loadError = ref('')
const currentPage = ref(1)
const total = ref(0)
const totalPages = ref(1)
const selectedKey = ref('')
const confirming = ref(false)

let requestSeq = 0
let abortController: AbortController | null = null

const visitCountByPatient = computed(() => {
  const counts = new Map<string, number>()
  for (const record of records.value) {
    const patientGroupKey = patientIdentityGroupKey(record)
    if (!patientGroupKey) continue
    counts.set(patientGroupKey, (counts.get(patientGroupKey) ?? 0) + 1)
  }
  return counts
})

const selectedRecord = computed(() => {
  if (!selectedKey.value) return null
  return records.value.find((item) => recordTriKey(item) === selectedKey.value) ?? null
})

function patientIdentityGroupKey(record: PatientRecord): string {
  const inst = record.instituteId?.trim() || ''
  const pat = record.patientId?.trim() || ''
  return inst && pat ? `${inst}::${pat}` : ''
}

function recordTriKey(record: PatientRecord): string {
  return buildCaseRecordKey(record.instituteId, record.patientId, record.visitId) || ''
}

function rowDomKey(record: PatientRecord): string {
  return recordTriKey(record) || record.visitId || record.id
}

function visitCountFor(record: PatientRecord): number {
  const key = patientIdentityGroupKey(record)
  return key ? (visitCountByPatient.value.get(key) ?? 0) : 0
}

function isSelected(record: PatientRecord): boolean {
  const key = recordTriKey(record)
  return Boolean(key && key === selectedKey.value)
}

function isCurrentCase(record: PatientRecord): boolean {
  const key = recordTriKey(record)
  return Boolean(key && props.currentCaseKey && key === props.currentCaseKey)
}

function formatDemographics(record: PatientRecord): string {
  const age = record.age ? `${record.age}岁` : ''
  return [record.sex, age].filter(Boolean).join(' · ') || '性别/年龄未注明'
}

function formatDateOnly(raw?: string): string {
  if (!raw) return ''
  const trimmed = raw.trim()
  const match = trimmed.match(/^(\d{4}-\d{2}-\d{2})/)
  return match ? match[1] : trimmed
}

function hospitalStatusLabel(record: PatientRecord): string {
  if (record.hospitalizationStatus === 'inpatient') return '在院'
  if (record.hospitalizationStatus === 'discharged' || record.dischargeDate) return '已出院'
  return '住院状态待核'
}

function hospitalStatusClass(record: PatientRecord): string {
  if (record.hospitalizationStatus === 'inpatient') return 'mq-status--info'
  if (record.hospitalizationStatus === 'discharged' || record.dischargeDate) return 'mq-status--success'
  return ''
}

function isAbortError(error: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true
  if (!error || typeof error !== 'object') return false
  const candidate = error as { code?: unknown; name?: unknown }
  return (
    candidate.code === 'ERR_CANCELED' ||
    candidate.name === 'CanceledError' ||
    candidate.name === 'AbortError'
  )
}

function extractPayload(raw: unknown): Record<string, unknown> {
  const payload = raw && typeof raw === 'object' && 'data' in raw ? (raw as { data: unknown }).data : raw
  if (!payload || typeof payload !== 'object') return {}
  return payload as Record<string, unknown>
}

async function fetchRecords(page = 1) {
  const seq = ++requestSeq
  abortController?.abort()
  abortController = new AbortController()
  const { signal } = abortController

  loading.value = true
  loadError.value = ''

  try {
    await ensureClinicalSourceModeInitialized()
    if (seq !== requestSeq || signal.aborted) return

    const params: Record<string, unknown> = {
      page,
      page_size: WORKSTATION_LIST_PAGE_SIZE,
      qc_summary_mode: 'deferred',
    }
    const sourceId = clinicalSourceForRequest(WORKSTATION_LIST_URL)
    if (sourceId) {
      params.source_id = sourceId
    }
    const trimmedKeyword = keyword.value.trim()
    if (trimmedKeyword) {
      params.keyword = trimmedKeyword
    }
    if (hospitalStatus.value !== 'all') {
      params.hospital_status = hospitalStatus.value
    }

    const response = await ApiService.getRaw(WORKSTATION_LIST_URL, params, {
      signal,
      skipErrorToast: true,
    })
    if (seq !== requestSeq || signal.aborted) return

    const data = extractPayload(response.data)
    const rawList = Array.isArray(data.records)
      ? data.records
      : Array.isArray(data.items)
        ? data.items
        : []
    const normalized = rawList.map((entry) => normalizeRecord(entry))
    const resolvedTotal = Number(data.total ?? data.total_count ?? normalized.length) || 0
    const resolvedPage = Number(data.page ?? data.current_page ?? page) || 1
    const resolvedTotalPages = Math.max(
      1,
      Math.ceil(resolvedTotal / WORKSTATION_LIST_PAGE_SIZE) || 1,
    )

    records.value = normalized
    total.value = resolvedTotal
    currentPage.value = resolvedPage
    totalPages.value = resolvedTotalPages

    // 若已选记录不在新页中则清空选中态，避免跨页误确认
    if (selectedKey.value && !normalized.some((item) => recordTriKey(item) === selectedKey.value)) {
      selectedKey.value = ''
    }
  } catch (error) {
    if (seq !== requestSeq || isAbortError(error, signal)) return
    records.value = []
    total.value = 0
    totalPages.value = 1
    selectedKey.value = ''
    loadError.value = extractApiErrorMessageFromError(error, '无法获取患者与住院列表，请稍后重试。')
  } finally {
    if (seq === requestSeq) {
      loading.value = false
    }
  }
}

function handleSearch() {
  if (loading.value) return
  void fetchRecords(1)
}

function handleStatusChange(next: PickerHospitalStatus) {
  if (loading.value || hospitalStatus.value === next) return
  hospitalStatus.value = next
  void fetchRecords(1)
}

function handleReset() {
  if (loading.value) return
  keyword.value = ''
  hospitalStatus.value = 'all'
  selectedKey.value = ''
  void fetchRecords(1)
}

function selectCandidate(record: PatientRecord) {
  const key = recordTriKey(record)
  if (!key) return
  selectedKey.value = key
}

function confirmSelection() {
  if (confirming.value || !selectedRecord.value) return
  confirming.value = true
  try {
    emit('select', selectedRecord.value)
  } finally {
    confirming.value = false
  }
}

function handleClose() {
  abortController?.abort()
  emit('update:open', false)
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      confirming.value = false
      selectedKey.value = props.currentCaseKey || ''
      void fetchRecords(1)
    } else {
      abortController?.abort()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  abortController?.abort()
})
</script>

<style scoped src="../../styles/ai-clinical-doc.css"></style>
