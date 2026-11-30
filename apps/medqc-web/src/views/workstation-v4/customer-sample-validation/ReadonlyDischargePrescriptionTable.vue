<template>
  <section
    class="readonly-discharge-prescription"
    data-testid="readonly-discharge-prescription-view"
    aria-label="出院带药处方"
  >
    <HospitalLoading
      v-if="loading"
      label="正在读取出院带药处方"
      fill
    />

    <div
      v-else-if="error"
      class="discharge-prescription-state is-error"
      data-testid="discharge-prescription-error"
      role="alert"
    >
      <strong>出院带药处方读取失败</strong>
      <span>{{ error }}</span>
      <button
        v-if="canRetry"
        type="button"
        class="discharge-prescription-retry-btn"
        data-testid="discharge-prescription-retry"
        @click="emit('retry')"
      >
        重新读取
      </button>
    </div>

    <div
      v-else-if="result?.availability_status === 'not_retained'"
      class="discharge-prescription-state is-warning"
      data-testid="discharge-prescription-not-retained"
      role="status"
    >
      <strong>{{ result.message || '本次质控未保存可查看的处方明细' }}</strong>
      <span v-if="focusTarget?.summaryText">
        原质控结论：{{ focusTarget.summaryText }}
      </span>
      <span v-else>
        为保持历史判定可追溯，未用当前最新处方替代历史任务记录。
      </span>
    </div>

    <div
      v-else-if="result?.availability_status === 'validity_unverifiable'"
      class="discharge-prescription-state is-warning"
      data-testid="discharge-prescription-validity-unverifiable"
      role="status"
    >
      <strong>{{ result.message || '无法核实处方有效性' }}</strong>
      <span>当前只读账号缺少处方状态或删除标记列权限，为避免误展示已删除处方或误报无处方，本次未展示药单。</span>
    </div>

    <div
      v-else-if="result?.availability_status === 'material_missing'"
      class="discharge-prescription-state is-warning"
      data-testid="discharge-prescription-material-missing"
      role="status"
    >
      <strong>{{ result.message || '当前病历材料缺少出院带药处方数据' }}</strong>
      <span>请联系数据管理员核对出院处方材料同步状态，其余病历文书仍可正常查看。</span>
    </div>

    <div
      v-else-if="result?.availability_status === 'incomplete' && !prescriptions.length"
      class="discharge-prescription-state is-warning"
      data-testid="discharge-prescription-incomplete"
      role="status"
    >
      <strong>{{ result.message || '出院带药处方记录超出单次读取上限，当前展示可能不完整' }}</strong>
      <span>读取结果已被截断，请结合原始病历或 HIS 系统完整核对。</span>
    </div>

    <div
      v-else-if="!result || result.availability_status === 'empty' || (!prescriptions.length && result.availability_status !== 'items_missing')"
      class="discharge-prescription-state"
      data-testid="discharge-prescription-empty"
      role="status"
    >
      <strong>{{ result?.message || '未见出院带药处方' }}</strong>
      <span v-if="focusTarget?.summaryText">
        当前质控结论：{{ focusTarget.summaryText }}
      </span>
      <span v-else>当前就诊未查到有效的正式出院带药处方。</span>
    </div>

    <div
      v-else
      ref="contentContainer"
      class="discharge-prescription-list"
      data-testid="discharge-prescription-list"
    >
      <div
        v-if="result.availability_status === 'incomplete' || result.is_truncated"
        class="discharge-prescription-notice is-warning"
        data-testid="discharge-prescription-incomplete-banner"
        role="status"
      >
        <strong>处方读取不完整</strong>
        <span>{{ result.message || '出院带药处方记录超出单次读取上限，当前仅展示部分结果，请结合原始处方核对。' }}</span>
      </div>

      <div
        v-else-if="result.availability_status === 'items_missing'"
        class="discharge-prescription-notice is-warning"
        data-testid="discharge-prescription-items-missing"
        role="status"
      >
        <strong>存在有效处方表头，但缺少可用明细</strong>
        <span>{{ result.message || '存在有效出院带药处方表头，但未查到可用处方明细' }}</span>
      </div>

      <div
        v-else-if="result.availability_status === 'available' && result.message"
        class="discharge-prescription-notice is-info"
        data-testid="discharge-prescription-partial-note"
        role="status"
      >
        <strong>字段留存说明</strong>
        <span>{{ result.message }}</span>
      </div>

      <div
        v-if="focusTarget && hasAnyItems"
        class="discharge-prescription-focus-banner"
        :class="`is-${matchResult.mode}`"
        data-testid="discharge-prescription-focus-banner"
        role="status"
      >
        <div class="discharge-prescription-focus-summary">
          <strong>处方明细对照</strong>
          <span>{{ matchResult.reasonText }}</span>
        </div>
        <div
          v-if="matchResult.mode === 'candidates'"
          class="discharge-prescription-candidates"
          data-testid="discharge-prescription-candidates"
        >
          <button
            v-for="(candidate, index) in matchResult.candidateItems"
            :key="candidate.itemKey"
            type="button"
            class="discharge-prescription-candidate-btn"
            :class="{ 'is-selected': activeRowKey === candidate.itemKey }"
            data-testid="discharge-prescription-candidate-btn"
            @click="selectCandidateRow(candidate.itemKey)"
          >
            候选 {{ index + 1 }} · 处方 {{ candidate.prescriptionId }} · {{ candidate.drugName }}（规格 {{ candidate.specification }} · 单次 {{ candidate.singleDoseDisplay }}）
          </button>
        </div>
      </div>

      <article
        v-for="group in prescriptions"
        :key="group.prescription_id"
        class="discharge-prescription-card"
        data-testid="discharge-prescription-group"
      >
        <header class="discharge-prescription-card-head">
          <div class="discharge-prescription-card-title">
            <strong>处方号：{{ group.prescription_id }}</strong>
            <span
              v-if="group.order_status"
              class="discharge-prescription-status-tag"
            >
              {{ group.order_status }}
            </span>
          </div>
          <div class="discharge-prescription-card-meta">
            <span v-if="group.prescribed_datetime">开方时间：{{ group.prescribed_datetime }}</span>
            <span v-if="group.prescribed_doctor">开方医师：{{ group.prescribed_doctor }}</span>
            <span v-if="group.dept_name">科室：{{ group.dept_name }}</span>
            <span>共 {{ group.items.length }} 条明细</span>
          </div>
        </header>

        <div
          v-if="group.items.length"
          class="discharge-prescription-table-wrap"
        >
          <table class="discharge-prescription-table">
            <thead>
              <tr>
                <th>药名</th>
                <th>规格</th>
                <th>单次剂量及单位</th>
                <th>给药途径</th>
                <th>频次</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in group.items"
                :key="item.item_key"
                :ref="(el) => setRowElement(item.item_key, el)"
                :data-item-key="item.item_key"
                :class="{
                  'is-focused-target': activeRowKey === item.item_key,
                  'is-candidate-row':
                    matchResult.mode === 'candidates' &&
                    candidateKeySet.has(item.item_key) &&
                    activeRowKey !== item.item_key,
                }"
                data-testid="discharge-prescription-row"
              >
                <td class="is-drug-name">
                  {{ displayCell(item.drug_name) }}
                </td>
                <td>{{ displayCell(item.specification) }}</td>
                <td>{{ displayCell(item.single_dose_display) }}</td>
                <td>{{ displayCell(item.route) }}</td>
                <td>{{ displayCell(item.frequency) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div
          v-else
          class="discharge-prescription-group-empty"
          data-testid="discharge-prescription-group-empty"
        >
          该处方未查到药品明细
        </div>
      </article>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import type { DischargePrescriptionResult } from './types'
import { matchDischargePrescriptionRows } from './dischargePrescriptionDisplay'

export type DischargePrescriptionFocusTarget = {
  targetDrugNames: string[]
  summaryText?: string
  requestNonce?: number
}

const props = withDefaults(
  defineProps<{
    loading?: boolean
    error?: string
    canRetry?: boolean
    result: DischargePrescriptionResult | null
    focusTarget?: DischargePrescriptionFocusTarget | null
  }>(),
  {
    loading: false,
    error: '',
    canRetry: true,
    focusTarget: null,
  },
)

const emit = defineEmits<{
  (event: 'retry'): void
}>()

const prescriptions = computed(() => props.result?.prescriptions || [])
const hasAnyItems = computed(() =>
  prescriptions.value.some((group) => Array.isArray(group.items) && group.items.length > 0),
)
const matchResult = computed(() =>
  matchDischargePrescriptionRows(
    prescriptions.value,
    props.focusTarget?.targetDrugNames || [],
  ),
)
const candidateKeySet = computed(() => new Set(matchResult.value.matchedItemKeys))
const manualSelectedRowKey = ref('')
const rowElements = new Map<string, HTMLElement>()

const activeRowKey = computed(
  () => manualSelectedRowKey.value || matchResult.value.focusedItemKey,
)

function setRowElement(itemKey: string, value: unknown) {
  if (value instanceof HTMLElement) {
    rowElements.set(itemKey, value)
  } else {
    rowElements.delete(itemKey)
  }
}

function displayCell(value?: string): string {
  const text = String(value || '').trim()
  return text || '未提供'
}

async function scrollToRow(itemKey: string) {
  if (!itemKey) return
  await nextTick()
  const target = rowElements.get(itemKey)
  target?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
}

function selectCandidateRow(itemKey: string) {
  manualSelectedRowKey.value = itemKey
  void scrollToRow(itemKey)
}

watch(
  () => [props.focusTarget?.requestNonce, props.focusTarget?.targetDrugNames.join('|'), prescriptions.value.length],
  () => {
    manualSelectedRowKey.value = ''
    if (matchResult.value.mode === 'unique' && matchResult.value.focusedItemKey) {
      void scrollToRow(matchResult.value.focusedItemKey)
    }
  },
  { immediate: true },
)
</script>

<style scoped>
.readonly-discharge-prescription {
  display: flex;
  min-height: 240px;
  flex-direction: column;
  gap: 14px;
}

.discharge-prescription-state {
  display: flex;
  min-height: 220px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 28px 24px;
  border: 1px dashed var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-subtle);
  text-align: center;
}

.discharge-prescription-state strong {
  color: var(--mq-text-primary);
  font-size: 15px;
  font-weight: 700;
}

.discharge-prescription-state span {
  max-width: 520px;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  line-height: 20px;
}

.discharge-prescription-state.is-warning {
  border-color: var(--mq-warning-border);
  background: var(--mq-warning-bg);
}

.discharge-prescription-state.is-warning strong {
  color: var(--mq-warning-text);
}

.discharge-prescription-state.is-error {
  border-color: var(--mq-danger-border);
  background: var(--mq-danger-bg);
}

.discharge-prescription-state.is-error strong {
  color: var(--mq-danger-text);
}

.discharge-prescription-retry-btn {
  margin-top: 4px;
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--mq-info-border);
  border-radius: var(--mq-radius-tag);
  background: var(--mq-bg-surface);
  color: var(--mq-brand-600);
  font-size: var(--mq-font-13);
  font-weight: 600;
  cursor: pointer;
}

.discharge-prescription-retry-btn:hover {
  background: var(--mq-brand-50);
}

.discharge-prescription-list {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.discharge-prescription-notice {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 10px;
  padding: 10px 14px;
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  font-size: var(--mq-font-13);
  line-height: 20px;
}

.discharge-prescription-notice.is-warning {
  border-color: var(--mq-warning-border);
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
}

.discharge-prescription-notice.is-info {
  border-color: var(--mq-info-border);
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
}

.discharge-prescription-notice strong {
  font-weight: 700;
}

.discharge-prescription-focus-banner {
  display: grid;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid var(--mq-info-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-info-bg);
}

.discharge-prescription-focus-banner.is-candidates {
  border-color: var(--mq-warning-border);
  background: var(--mq-warning-bg);
}

.discharge-prescription-focus-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px 10px;
}

.discharge-prescription-focus-summary strong {
  color: var(--mq-info-text);
  font-size: var(--mq-font-13);
  font-weight: 700;
}

.discharge-prescription-focus-banner.is-candidates .discharge-prescription-focus-summary strong {
  color: var(--mq-warning-text);
}

.discharge-prescription-focus-summary span {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  line-height: 20px;
}

.discharge-prescription-candidates {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.discharge-prescription-candidate-btn {
  padding: 6px 12px;
  border: 1px solid var(--mq-warning-border);
  border-radius: var(--mq-radius-tag);
  background: var(--mq-bg-surface);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}

.discharge-prescription-candidate-btn:hover,
.discharge-prescription-candidate-btn.is-selected {
  border-color: var(--mq-brand-600);
  background: var(--mq-brand-50);
  color: var(--mq-brand-700);
}

.discharge-prescription-card {
  overflow: hidden;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  box-shadow: var(--mq-workbench-shadow);
}

.discharge-prescription-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--mq-border);
  background: var(--mq-table-header-bg);
}

.discharge-prescription-card-title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.discharge-prescription-card-title strong {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  font-weight: 700;
}

.discharge-prescription-status-tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
  font-size: var(--mq-font-12);
  font-weight: 600;
}

.discharge-prescription-card-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
}

.discharge-prescription-table-wrap {
  width: 100%;
  overflow-x: auto;
}

.discharge-prescription-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--mq-font-13);
}

.discharge-prescription-table thead th {
  padding: 10px 14px;
  border-bottom: 1px solid var(--mq-border);
  background: var(--mq-table-header-bg);
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  font-weight: 600;
  text-align: left;
  white-space: nowrap;
}

.discharge-prescription-table tbody td {
  padding: 10px 14px;
  border-bottom: 1px solid var(--mq-border);
  color: var(--mq-text-primary);
  line-height: 20px;
  vertical-align: top;
}

.discharge-prescription-table tbody tr:last-child td {
  border-bottom: none;
}

.discharge-prescription-table tbody tr:hover {
  background: var(--mq-table-row-hover-bg);
}

.discharge-prescription-table tbody tr.is-focused-target {
  background: var(--mq-brand-50);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}

.discharge-prescription-table tbody tr.is-focused-target td.is-drug-name {
  color: var(--mq-brand-700);
  font-weight: 700;
}

.discharge-prescription-table tbody tr.is-candidate-row {
  background: var(--mq-warning-bg);
  box-shadow: inset 3px 0 0 var(--mq-warning-icon);
}

.discharge-prescription-table td.is-drug-name {
  font-weight: 600;
}

.discharge-prescription-group-empty {
  padding: 16px;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-13);
}
</style>
