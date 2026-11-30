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
      v-else-if="result?.availability_status === 'material_missing'"
      class="discharge-prescription-state is-warning"
      data-testid="discharge-prescription-material-missing"
      role="status"
    >
      <strong>{{ result.message || '当前病历材料缺少出院带药处方数据' }}</strong>
      <span>请联系数据管理员核对出院处方材料同步状态，其余病历文书仍可正常查看。</span>
    </div>

    <div
      v-else-if="!result || result.availability_status === 'empty' || !prescriptions.length"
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
        v-if="focusTarget"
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

        <div class="discharge-prescription-table-wrap">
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
  border: 1px dashed rgba(0, 0, 0, 0.14);
  border-radius: 14px;
  background: rgba(248, 250, 252, 0.72);
  text-align: center;
}

.discharge-prescription-state strong {
  color: #1d1d1f;
  font-size: 15px;
  font-weight: 700;
}

.discharge-prescription-state span {
  max-width: 520px;
  color: rgba(29, 29, 31, 0.62);
  font-size: 13px;
  line-height: 20px;
}

.discharge-prescription-state.is-warning {
  border-color: rgba(217, 119, 6, 0.28);
  background: #fffbeb;
}

.discharge-prescription-state.is-warning strong {
  color: #92400e;
}

.discharge-prescription-state.is-error {
  border-color: rgba(220, 38, 38, 0.25);
  background: rgba(254, 242, 242, 0.75);
}

.discharge-prescription-state.is-error strong {
  color: #b91c1c;
}

.discharge-prescription-retry-btn {
  margin-top: 4px;
  height: 32px;
  padding: 0 14px;
  border: 1px solid rgba(10, 108, 255, 0.28);
  border-radius: 999px;
  background: #fff;
  color: #0a6cff;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}

.discharge-prescription-retry-btn:hover {
  background: #f0f7ff;
}

.discharge-prescription-list {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.discharge-prescription-focus-banner {
  display: grid;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid rgba(10, 108, 255, 0.22);
  border-radius: 12px;
  background: rgba(10, 108, 255, 0.05);
}

.discharge-prescription-focus-banner.is-candidates {
  border-color: rgba(217, 119, 6, 0.3);
  background: rgba(255, 251, 235, 0.9);
}

.discharge-prescription-focus-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px 10px;
}

.discharge-prescription-focus-summary strong {
  color: #0052cc;
  font-size: 13px;
  font-weight: 700;
}

.discharge-prescription-focus-banner.is-candidates .discharge-prescription-focus-summary strong {
  color: #92400e;
}

.discharge-prescription-focus-summary span {
  color: rgba(29, 29, 31, 0.78);
  font-size: 13px;
  line-height: 20px;
}

.discharge-prescription-candidates {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.discharge-prescription-candidate-btn {
  padding: 6px 10px;
  border: 1px solid rgba(217, 119, 6, 0.35);
  border-radius: 8px;
  background: #fff;
  color: #78350f;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  text-align: left;
  transition:
    border-color 150ms ease,
    background 150ms ease;
}

.discharge-prescription-candidate-btn:hover,
.discharge-prescription-candidate-btn.is-selected {
  border-color: #0a6cff;
  background: rgba(10, 108, 255, 0.08);
  color: #0052cc;
}

.discharge-prescription-card {
  overflow: hidden;
  border: 1px solid rgba(0, 0, 0, 0.09);
  border-radius: 14px;
  background: #fff;
}

.discharge-prescription-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.07);
  background: rgba(248, 250, 252, 0.85);
}

.discharge-prescription-card-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.discharge-prescription-card-title strong {
  color: #1d1d1f;
  font-size: 14px;
  font-weight: 700;
}

.discharge-prescription-status-tag {
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(10, 108, 255, 0.09);
  color: #0052cc;
  font-size: 12px;
  font-weight: 600;
}

.discharge-prescription-card-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  color: rgba(29, 29, 31, 0.6);
  font-size: 12px;
}

.discharge-prescription-table-wrap {
  overflow: auto;
}

.discharge-prescription-table {
  width: 100%;
  min-width: 680px;
  border-collapse: collapse;
}

.discharge-prescription-table th {
  padding: 10px 14px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.08);
  background: #f5f5f7;
  color: rgba(29, 29, 31, 0.6);
  font-size: 12px;
  font-weight: 700;
  text-align: left;
  white-space: nowrap;
}

.discharge-prescription-table td {
  padding: 11px 14px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
  color: rgba(29, 29, 31, 0.86);
  font-size: 13px;
  line-height: 20px;
  vertical-align: top;
}

.discharge-prescription-table td.is-drug-name {
  font-weight: 600;
  color: #1d1d1f;
}

.discharge-prescription-table tbody tr:last-child td {
  border-bottom: 0;
}

.discharge-prescription-table tbody tr.is-focused-target {
  background: rgba(10, 108, 255, 0.11);
  outline: 2px solid rgba(10, 108, 255, 0.45);
  outline-offset: -2px;
}

.discharge-prescription-table tbody tr.is-candidate-row {
  background: rgba(245, 158, 11, 0.12);
}
</style>
