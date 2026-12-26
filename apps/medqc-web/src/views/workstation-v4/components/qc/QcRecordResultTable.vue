<template>
  <div
    class="qc-record-result-table"
    :class="{
      'qc-record-result-table--inpatient': carePhase === 'inpatient' || compactReview,
      'qc-record-result-table--compact-review': compactReview,
    }"
    data-testid="qc-record-result-table"
  >
    <div class="qc-record-result-table__scroll">
      <table class="qc-record-result-table__table">
        <colgroup v-if="compactReview">
          <col class="qc-record-result-table__col-select">
          <col class="qc-record-result-table__col-patient">
          <col class="qc-record-result-table__col-dept">
          <col class="qc-record-result-table__col-conclusion">
          <col class="qc-record-result-table__col-time">
          <col class="qc-record-result-table__col-actions">
        </colgroup>
        <thead>
          <tr>
            <th
              scope="col"
              class="qc-record-result-table__selection-heading"
            >
              <input
                type="checkbox"
                aria-label="选择当前页全部病历"
                :checked="allPageRowsSelected"
                :indeterminate="somePageRowsSelected"
                :disabled="rows.length === 0"
                @click.stop
                @change="togglePageSelection"
              >
            </th>
            <th scope="col">
              患者 / 住院号
            </th>
            <th scope="col">
              {{ compactReview ? '科室' : '科室 / 床位' }}
            </th>
            <th
              v-if="!compactReview"
              scope="col"
            >
              {{ timeColumnLabel }}
            </th>
            <th scope="col">
              质控结论
            </th>
            <th scope="col">
              最近质控
            </th>
            <th
              scope="col"
              class="qc-record-result-table__action-heading"
            >
              {{ compactReview ? '操作' : '查看结果' }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in rows"
            :key="row.recordKey"
            class="qc-record-result-table__row"
            :class="{
              'qc-record-result-table__row--selected': selectedRecordKeys.includes(row.recordKey),
              'qc-record-result-table__row--active':
                compactReview && activeRecordKey === row.recordKey,
            }"
            :data-record-key="row.recordKey"
            :aria-current="activeRecordKey && activeRecordKey === row.recordKey ? 'true' : undefined"
            tabindex="0"
            @click="openResult(row.recordKey)"
            @keydown.enter.self.prevent="openResult(row.recordKey)"
            @keydown.space.self.prevent="openResult(row.recordKey)"
          >
            <td class="qc-record-result-table__selection-cell">
              <input
                type="checkbox"
                :aria-label="`选择${row.patientName || row.visitId || '当前病历'}`"
                :checked="selectedRecordKeys.includes(row.recordKey)"
                @click.stop
                @change="toggleRowSelection(row.recordKey, $event)"
              >
            </td>
            <td>
              <div class="qc-record-result-table__patient-cell">
                <img
                  class="qc-record-result-table__avatar"
                  :src="patientAvatarSrc(row)"
                  :alt="`${row.patientName || '患者'}头像`"
                >
                <span class="qc-record-result-table__patient-meta">
                  <span
                    class="qc-record-result-table__patient-name"
                    :title="compactReview ? row.patientName : undefined"
                  >
                    {{ row.patientName || '患者信息待接入' }}
                  </span>
                  <span class="qc-record-result-table__visit-line">
                    <span
                      v-if="carePhase !== 'inpatient' || compactReview"
                      class="qc-record-result-table__visit-label"
                    >住院号：</span>
                    <span
                      class="qc-record-result-table__visit-id"
                      :title="carePhase === 'inpatient' || compactReview ? row.visitId : undefined"
                    >{{ row.visitId || '待接入' }}</span>
                  </span>
                  <span
                    v-if="row.sourceLabel"
                    class="qc-record-result-table__source-state"
                  >{{
                    row.sourceLabel
                  }}</span>
                </span>
              </div>
            </td>
            <td>
              <span
                class="qc-record-result-table__department"
                :title="compactReview ? row.department : undefined"
              >
                {{ row.department || '未分科室' }}
              </span>
              <span
                v-if="row.bedNumber"
                class="qc-record-result-table__bed-number"
                :title="row.bedNumber"
              >{{
                row.bedNumber
              }}</span>
            </td>
            <td v-if="!compactReview">
              {{ displayTime(row) }}
            </td>
            <td
              class="qc-record-result-table__summary"
              :title="row.issueSummary || row.resultLabel"
            >
              <span
                class="qc-record-result-table__conclusion mq-status"
                :class="conclusionToneClass(row)"
                :title="row.resultLabel"
                data-testid="qc-record-conclusion-status"
              >{{ row.resultLabel }}</span>
              <span
                v-if="(carePhase === 'inpatient' || compactReview) && conclusionDetailParts(row).length > 0"
                class="qc-record-result-table__summary-items"
              >
                <template
                  v-for="(part, index) in conclusionDetailParts(row)"
                  :key="index"
                >
                  <span
                    v-if="index > 0"
                    class="qc-record-result-table__summary-separator"
                  >{{
                    ' · '
                  }}</span>
                  <span
                    class="qc-record-result-table__summary-item"
                    :class="{
                      'qc-record-result-table__summary-item--issue': part.startsWith('确定问题 '),
                    }"
                  >{{ part }}</span>
                </template>
              </span>
              <span
                v-else-if="!(carePhase === 'inpatient' || compactReview)"
                class="qc-record-result-table__summary-text"
              >{{ row.issueSummary }}</span>
            </td>
            <td
              class="qc-record-result-table__latest-qc-cell"
              :title="formatDisplayTime(row.latestQcTime)"
            >
              {{ formatDisplayTime(row.latestQcTime) }}
            </td>
            <td class="qc-record-result-table__action-cell">
              <div
                v-if="compactReview"
                class="qc-record-result-table__action-group"
              >
                <button
                  class="qc-record-result-table__view-button"
                  type="button"
                  :aria-label="`查看${row.patientName || '当前病历'}病历文书`"
                  @click.stop="emit('open-record', row.recordKey)"
                >
                  查看病历
                </button>
                <button
                  v-if="row.resultStatus !== 'not-run'"
                  class="qc-record-result-table__view-button"
                  data-testid="open-saved-result"
                  type="button"
                  :aria-label="`查看${row.patientName || row.visitId || '当前病历'}质控结果`"
                  @click.stop="emit('open-full', row.recordKey)"
                >
                  查看结果
                </button>
                <button
                  v-if="showBriefAction && row.visitId && row.patientId && row.instituteId"
                  class="qc-record-result-table__view-button"
                  data-testid="open-doctor-workstation"
                  type="button"
                  :aria-label="`进入${row.patientName || row.visitId || '当前病历'}医生工作台`"
                  @click.stop="emit('open-workstation', row.recordKey)"
                >
                  医生工作台
                </button>
                <button
                  v-if="showBriefAction && row.visitId"
                  class="qc-record-result-table__view-button qc-record-result-table__view-button--brief"
                  data-testid="open-ai-brief"
                  type="button"
                  :aria-label="`查看${row.patientName || row.visitId || '当前病历'}AI 速读`"
                  @click.stop="emit('open-brief', row.recordKey)"
                >
                  <MqIcon
                    name="ai_brief"
                    :size="13"
                  />
                  AI 速读
                </button>
              </div>
              <button
                v-if="!compactReview"
                class="qc-record-result-table__result-button"
                :class="{
                  'qc-record-result-table__result-button--available':
                    row.resultStatus !== 'not-run',
                }"
                type="button"
                :aria-label="
                  row.resultStatus === 'not-run'
                    ? `${row.patientName || row.visitId || '当前病历'}暂无质控结果`
                    : `查看${row.patientName || row.visitId || '当前病历'}质控结果`
                "
                @click.stop="openResult(row.recordKey)"
              >
                {{ row.resultStatus === 'not-run' ? '暂无结果' : '查看结果' }}
              </button>
            </td>
          </tr>
          <tr
            v-if="rows.length === 0"
            class="qc-record-result-table__empty-row"
          >
            <td :colspan="compactReview ? 6 : 7">
              {{ emptyMessage }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'

import MqIcon from '@/components/icons/MqIcon.vue'

import { patientAvatarSrc } from './patient-avatar'

export type QcRecordCarePhase = 'inpatient' | 'discharged'

export interface QcRecordResultRow {
  recordKey: string
  instituteId: string
  patientId: string
  patientName?: string
  patientSex?: string
  patientAge?: number
  visitId?: string
  department?: string
  bedNumber?: string
  admissionTime?: string
  dischargeTime?: string
  resultStatus:
    | 'priority'
    | 'data-gap'
    | 'uncertain'
    | 'technical-error'
    | 'not-run'
    | 'completed'
    | 'unknown'
  resultLabel: string
  issueSummary: string
  latestQcTime?: string
  sourceLabel?: string
}

const props = withDefaults(
  defineProps<{
    carePhase: QcRecordCarePhase
    rows: QcRecordResultRow[]
    selectedRecordKeys?: string[]
    emptyMessage?: string
    compactReview?: boolean
    /** 紧凑列表是否显示「AI 速读」入口（由宿主按权限决定） */
    showBriefAction?: boolean
    activeRecordKey?: string
  }>(),
  {
    selectedRecordKeys: () => [],
    emptyMessage: '暂无符合当前范围的病历',
    compactReview: false,
    showBriefAction: false,
  },
)

const emit = defineEmits<{
  'open-result': [recordKey: string]
  'open-full': [recordKey: string]
  'open-record': [recordKey: string]
  'open-brief': [recordKey: string]
  'open-workstation': [recordKey: string]
  'update:selectedRecordKeys': [recordKeys: string[]]
}>()

const timeColumnLabel = computed(() => (props.carePhase === 'inpatient' ? '入院时间' : '出院时间'))
const allPageRowsSelected = computed(
  () =>
    props.rows.length > 0 &&
    props.rows.every((row) => props.selectedRecordKeys.includes(row.recordKey)),
)
const somePageRowsSelected = computed(
  () =>
    props.rows.length > 0 &&
    !allPageRowsSelected.value &&
    props.rows.some((row) => props.selectedRecordKeys.includes(row.recordKey)),
)

/** 结论列次要说明：去掉与状态标签重复的首段，其余原样保留。 */
function conclusionDetailParts(row: QcRecordResultRow): string[] {
  return row.issueSummary.split(' · ').filter((part) => part !== row.resultLabel)
}

/** 质控结论标签：只按已有 resultStatus 上色，红色只给确定问题。 */
function conclusionToneClass(row: QcRecordResultRow): string {
  const tones: Partial<Record<QcRecordResultRow['resultStatus'], string>> = {
    priority: 'mq-status--danger',
    'data-gap': 'mq-status--warning',
    'technical-error': 'mq-status--warning',
    uncertain: 'mq-status--info',
    completed: 'mq-status--success',
  }
  return tones[row.resultStatus] || ''
}

function displayTime(row: QcRecordResultRow): string {
  return formatDisplayTime(props.carePhase === 'inpatient' ? row.admissionTime : row.dischargeTime)
}

function formatDisplayTime(value?: string): string {
  const text = String(value || '').trim()
  if (!text) return '—'
  const match = text.match(/^(\d{4}-\d{2}-\d{2})(?:[T\s](\d{2}):(\d{2}))?/u)
  if (!match) return '—'
  return match[2] && match[3] ? `${match[1]} ${match[2]}:${match[3]}` : match[1]
}

function openResult(recordKey: string) {
  emit('open-result', recordKey)
}

function toggleRowSelection(recordKey: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  const next = new Set(props.selectedRecordKeys)
  if (checked) next.add(recordKey)
  else next.delete(recordKey)
  emit('update:selectedRecordKeys', [...next])
}

function togglePageSelection(event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  const next = new Set(props.selectedRecordKeys)
  for (const row of props.rows) {
    if (checked) next.add(row.recordKey)
    else next.delete(row.recordKey)
  }
  emit('update:selectedRecordKeys', [...next])
}
</script>

<style scoped>
.qc-record-result-table {
  min-width: 0;
}

.qc-record-result-table__scroll {
  overflow-x: auto;
}

.qc-record-result-table__table {
  width: 100%;
  min-width: 1120px;
  border-collapse: collapse;
  color: var(--mq-text-primary);
  font-family:
    'Source Han Sans SC', 'San Francisco', 'SF Pro Text', Inter, 'PingFang SC',
    'Microsoft YaHei UI', sans-serif;
  font-size: 13px;
}

.qc-record-result-table__table th {
  height: 46px;
  padding: 0 16px;
  border-bottom: 1px solid rgba(226, 232, 240, 0.88);
  background: rgba(248, 250, 252, 0.92);
  color: var(--mq-text-tertiary);
  font-size: 13px;
  font-weight: 650;
  letter-spacing: 0.01em;
  line-height: 20px;
  text-align: left;
  white-space: nowrap;
}

.qc-record-result-table__selection-heading,
.qc-record-result-table__selection-cell {
  width: 44px;
  max-width: 44px !important;
  padding-right: 4px !important;
  text-align: center !important;
}

.qc-record-result-table__selection-heading input,
.qc-record-result-table__selection-cell input {
  width: 15px;
  height: 15px;
  margin: 0;
  accent-color: var(--mq-brand-600);
  cursor: pointer;
}

.qc-record-result-table__table td {
  max-width: 230px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(241, 245, 249, 0.9);
  line-height: 20px;
  vertical-align: middle;
  white-space: nowrap;
}

.qc-record-result-table__row {
  cursor: pointer;
  outline: none;
  transition:
    background-color 220ms ease,
    box-shadow 220ms ease;
}

.qc-record-result-table__row:hover,
.qc-record-result-table__row:focus-visible {
  background: rgba(248, 250, 252, 0.88);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}

.qc-record-result-table__row--selected {
  background: color-mix(in srgb, var(--mq-brand-600) 4.5%, transparent);
}

.qc-record-result-table__patient-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.qc-record-result-table__avatar {
  display: block;
  width: 24px;
  height: 24px;
  flex: 0 0 auto;
  border-radius: 999px;
  background: var(--mq-brand-50);
  object-fit: cover;
  box-shadow:
    inset 0 0 0 1px rgba(255, 255, 255, 0.96),
    0 2px 6px var(--mq-info-bg);
}

.qc-record-result-table__patient-meta {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.qc-record-result-table__patient-name {
  color: var(--mq-text-primary);
  font-size: 13px;
  font-weight: 700;
  letter-spacing: -0.02em;
}

.qc-record-result-table__visit-line {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 2px;
}

.qc-record-result-table__visit-label {
  color: #94a3b8;
  font-size: 12px;
  font-weight: 600;
}

.qc-record-result-table__visit-id,
.qc-record-result-table__department,
.qc-record-result-table__bed-number {
  color: #5b6b84;
  font-size: 12px;
}

.qc-record-result-table__department,
.qc-record-result-table__bed-number {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
}

.qc-record-result-table__department {
  font-weight: 600;
}

.qc-record-result-table__bed-number {
  color: #94a3b8;
}

.qc-record-result-table__summary {
  overflow: hidden;
  color: rgba(29, 29, 31, 0.72);
  text-overflow: ellipsis;
}

.qc-record-result-table__source-state {
  display: block;
  margin-top: 2px;
  color: #94a3b8;
  font-size: 11px;
}

.qc-record-result-table__action-heading,
.qc-record-result-table__action-cell {
  width: 136px;
  text-align: right !important;
}

.qc-record-result-table__result-button {
  display: inline-flex;
  min-width: 84px;
  height: 30px;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 0 11px;
  border: 1px solid rgba(148, 163, 184, 0.32);
  border-radius: 8px;
  background: var(--mq-bg-surface);
  color: #5b6b84;
  box-shadow: 0 1px 5px rgba(15, 42, 74, 0.05);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  font-weight: 700;
  transition:
    color 180ms ease,
    background-color 180ms ease,
    border-color 180ms ease,
    box-shadow 180ms ease,
    transform 180ms ease;
}

.qc-record-result-table__result-button--available {
  border-color: var(--mq-brand-600);
  background: var(--mq-brand-600);
  color: var(--mq-bg-surface);
  box-shadow: 0 3px 9px var(--mq-info-border);
}

.qc-record-result-table__result-button:hover {
  color: var(--mq-brand-600);
  border-color: var(--mq-brand-600);
  box-shadow: 0 4px 11px var(--mq-info-border);
  transform: translateY(-1px);
}

.qc-record-result-table__result-button--available:hover {
  color: var(--mq-bg-surface);
  background: var(--mq-brand-700);
}

.qc-record-result-table__empty-row td {
  padding: 48px 16px;
  color: rgba(29, 29, 31, 0.52);
  text-align: center;
}

/* 运行病历使用安静的数据行；出院病历继续沿用原有展示。 */
.qc-record-result-table--inpatient .qc-record-result-table__table th {
  height: 44px;
  background: #f8fafc;
  font-weight: 500;
}

.qc-record-result-table--inpatient .qc-record-result-table__row td {
  padding-top: 10px;
  padding-bottom: 10px;
  border-bottom-color: rgba(29, 29, 31, 0.065);
}

.qc-record-result-table--inpatient:not(.qc-record-result-table--compact-review) .qc-record-result-table__row td:nth-child(2) {
  min-width: 190px;
}

.qc-record-result-table--inpatient:not(.qc-record-result-table--compact-review) .qc-record-result-table__row td:nth-child(3) {
  min-width: 130px;
}

.qc-record-result-table--inpatient:not(.qc-record-result-table--compact-review) .qc-record-result-table__row td:nth-child(4),
.qc-record-result-table--inpatient:not(.qc-record-result-table--compact-review) .qc-record-result-table__row td:nth-child(6) {
  min-width: 160px;
  color: var(--mq-text-tertiary);
  font-variant-numeric: tabular-nums;
}

.qc-record-result-table--inpatient:not(.qc-record-result-table--compact-review) .qc-record-result-table__summary {
  min-width: 230px;
  max-width: 340px;
}

.qc-record-result-table--inpatient .qc-record-result-table__summary {
  white-space: normal;
}

/* 质控结论列：上行状态标签，下行次要说明 */
.qc-record-result-table__summary .qc-record-result-table__conclusion {
  margin-bottom: 4px;
}

.qc-record-result-table__summary-text,
.qc-record-result-table__summary-items {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 18px;
}

.qc-record-result-table__summary-items {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0 10px;
}
.qc-record-result-table__summary-separator {
  display: none;
}
.qc-record-result-table__summary-item {
  display: inline-block;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 18px;
  overflow-wrap: anywhere;
}
.qc-record-result-table--inpatient .qc-record-result-table__table input[type='checkbox'] {
  appearance: none;
  width: 16px;
  height: 16px;
  border: 1px solid #bdcbdd;
  border-radius: 4px;
  background: var(--mq-bg-surface);
  vertical-align: middle;
}
.qc-record-result-table--inpatient .qc-record-result-table__table input[type='checkbox']:checked,
.qc-record-result-table--inpatient .qc-record-result-table__table input[type='checkbox']:indeterminate {
  appearance: auto;
  accent-color: var(--mq-brand-600);
}
.qc-record-result-table--inpatient .qc-record-result-table__table input[type='checkbox']:disabled {
  background: #f1f4f8;
  cursor: not-allowed;
}

.qc-record-result-table--inpatient .qc-record-result-table__patient-meta {
  gap: 2px;
}

.qc-record-result-table--inpatient .qc-record-result-table__patient-name {
  font-weight: 700;
  letter-spacing: 0;
}

.qc-record-result-table--inpatient .qc-record-result-table__visit-id {
  overflow: hidden;
  color: var(--mq-text-tertiary);
  font-variant-numeric: tabular-nums;
  text-overflow: ellipsis;
}

.qc-record-result-table--inpatient .qc-record-result-table__department {
  font-weight: 400;
}

.qc-record-result-table--inpatient .qc-record-result-table__row:hover {
  background: #f8fafc;
  box-shadow: none;
}

.qc-record-result-table--inpatient .qc-record-result-table__row--selected,
.qc-record-result-table--inpatient .qc-record-result-table__row--selected:hover {
  background: var(--mq-info-bg);
}

.qc-record-result-table--inpatient .qc-record-result-table__row:focus-visible {
  background: var(--mq-info-bg);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}

.qc-record-result-table--inpatient .qc-record-result-table__result-button {
  border-color: transparent;
  background: transparent;
  color: var(--mq-text-tertiary);
  box-shadow: none;
  font-size: 13px;
  font-weight: 500;
}

.qc-record-result-table--inpatient .qc-record-result-table__result-button--available {
  background: transparent;
  color: var(--mq-brand-600);
}

.qc-record-result-table--inpatient .qc-record-result-table__result-button:hover {
  border-color: var(--mq-info-border);
  background: var(--mq-info-bg);
  color: var(--mq-brand-600);
  transform: none;
}

.qc-record-result-table--inpatient .qc-record-result-table__result-button:focus-visible,
.qc-record-result-table--inpatient input:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 3px;
}

/* 主从复核列表：对齐表头与数据列、克制无色块状态点、轻量文字操作，彻底杜绝红绿块噪点与右侧裁切。 */
.qc-record-result-table--compact-review .qc-record-result-table__table {
  min-width: 720px;
  table-layout: fixed;
}

.qc-record-result-table--compact-review .qc-record-result-table__table th,
.qc-record-result-table--compact-review .qc-record-result-table__row td:nth-child(n) {
  box-sizing: border-box;
  min-width: 0;
  max-width: none;
  padding-right: 10px;
  padding-left: 10px;
}

.qc-record-result-table--compact-review .qc-record-result-table__col-select,
.qc-record-result-table--compact-review .qc-record-result-table__selection-heading,
.qc-record-result-table--compact-review .qc-record-result-table__selection-cell,
.qc-record-result-table--compact-review th:nth-child(1) {
  width: 38px;
  max-width: 38px !important;
  padding-left: 8px;
  padding-right: 4px !important;
}
.qc-record-result-table--compact-review .qc-record-result-table__col-patient,
.qc-record-result-table--compact-review th:nth-child(2) {
  width: auto;
}
.qc-record-result-table--compact-review .qc-record-result-table__col-dept,
.qc-record-result-table--compact-review th:nth-child(3) {
  width: 112px;
}
.qc-record-result-table--compact-review .qc-record-result-table__col-conclusion,
.qc-record-result-table--compact-review th:nth-child(4) {
  width: 128px;
}
.qc-record-result-table--compact-review .qc-record-result-table__col-time,
.qc-record-result-table--compact-review th:nth-child(5) {
  width: 132px;
}
.qc-record-result-table--compact-review .qc-record-result-table__col-actions,
.qc-record-result-table--compact-review .qc-record-result-table__action-heading,
.qc-record-result-table--compact-review .qc-record-result-table__action-cell,
.qc-record-result-table--compact-review th:nth-child(6) {
  width: 274px;
  padding-left: 8px;
  padding-right: 12px;
}
.qc-record-result-table--compact-review .qc-record-result-table__table thead th {
  font-size: 12px;
  font-weight: 500;
  text-align: left;
}
.qc-record-result-table--compact-review .qc-record-result-table__table thead th.qc-record-result-table__action-heading {
  text-align: right;
}

.qc-record-result-table--compact-review .qc-record-result-table__patient-name {
  display: block;
  overflow: hidden;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.qc-record-result-table--compact-review .qc-record-result-table__visit-line {
  display: flex;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
}
.qc-record-result-table--compact-review .qc-record-result-table__visit-label,
.qc-record-result-table--compact-review .qc-record-result-table__visit-id {
  color: var(--mq-text-tertiary);
  font-family: inherit;
  font-size: 12px;
  font-weight: 400;
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}
.qc-record-result-table--compact-review .qc-record-result-table__visit-id {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.qc-record-result-table--compact-review .qc-record-result-table__department {
  display: block;
  overflow: hidden;
  color: var(--mq-text-primary);
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.qc-record-result-table--compact-review .qc-record-result-table__bed-number {
  display: block;
  color: var(--mq-text-tertiary);
  font-size: 12px;
}
.qc-record-result-table--compact-review .qc-record-result-table__summary {
  min-width: 0;
  text-align: left;
}
/* 紧凑列表结论状态：去红绿底块，改用极克制的 6px 语义圆点 + 清晰字重层级 */
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 0;
  padding: 0;
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  font-size: 13px;
  font-weight: 500;
  line-height: 20px;
  font-variant-numeric: tabular-nums;
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--success {
  background: transparent;
  color: var(--mq-text-secondary);
  font-weight: 500;
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--success::before {
  background: #22c55e;
  opacity: 0.78;
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--danger {
  background: transparent;
  color: var(--mq-danger-text);
  font-weight: 600;
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--danger::before {
  background: var(--mq-danger-icon);
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--warning {
  background: transparent;
  color: var(--mq-text-primary);
  font-weight: 500;
}
.qc-record-result-table--compact-review .qc-record-result-table__conclusion.mq-status--info {
  background: transparent;
  color: var(--mq-text-primary);
  font-weight: 500;
}
.qc-record-result-table--compact-review .qc-record-result-table__summary-items {
  justify-content: flex-start;
  margin-top: 2px;
  padding-left: 12px;
}

.qc-record-result-table--compact-review .qc-record-result-table__summary-item {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  background: transparent;
  padding: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  overflow-wrap: normal;
  font-variant-numeric: tabular-nums;
}
.qc-record-result-table--compact-review .qc-record-result-table__summary-item--issue {
  color: var(--mq-danger-text);
  font-weight: 500;
}
.qc-record-result-table--compact-review .qc-record-result-table__row td:nth-child(n) {
  height: 62px;
  padding-top: 8px;
  padding-bottom: 8px;
}
.qc-record-result-table--compact-review .qc-record-result-table__row td:nth-child(5),
.qc-record-result-table--compact-review .qc-record-result-table__latest-qc-cell {
  overflow: hidden;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  font-variant-numeric: tabular-nums;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.qc-record-result-table--compact-review .qc-record-result-table__summary-separator {
  display: inline;
  color: #c4ccd7;
}

/* 行内操作组：轻量透明文字按钮，悬停浅蓝底，杜绝 60 枚灰块堆砌与横向裁切 */
.qc-record-result-table__action-group {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 2px;
  max-width: 100%;
  flex-wrap: nowrap;
}
.qc-record-result-table__view-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 26px;
  padding: 0 6px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--mq-text-secondary);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 26px;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 140ms ease,
    color 140ms ease;
}
.qc-record-result-table__view-button:hover {
  background: color-mix(in srgb, var(--mq-brand-600) 10%, transparent);
  color: var(--mq-brand-600);
}
.qc-record-result-table__row--active .qc-record-result-table__view-button {
  color: var(--mq-text-primary);
}
.qc-record-result-table__row--active .qc-record-result-table__view-button:hover {
  background: color-mix(in srgb, var(--mq-brand-600) 12%, transparent);
  color: var(--mq-brand-700);
}
/* AI 速读入口：克制品牌蓝文字，悬停柔和浅蓝底，不抢主视觉 */
.qc-record-result-table__view-button--brief {
  gap: 3px;
  background: transparent;
  color: var(--mq-brand-600);
  font-weight: 500;
}
.qc-record-result-table__row--active .qc-record-result-table__view-button--brief {
  color: var(--mq-brand-600);
}
.qc-record-result-table__view-button--brief:hover,
.qc-record-result-table__row--active .qc-record-result-table__view-button--brief:hover {
  background: color-mix(in srgb, var(--mq-brand-600) 12%, transparent);
  color: var(--mq-brand-700);
}
.qc-record-result-table__view-button:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 2px;
}

.qc-record-result-table--compact-review .qc-record-result-table__row--active,
.qc-record-result-table--compact-review .qc-record-result-table__row--active:hover {
  background: color-mix(in srgb, var(--mq-brand-600) 5%, transparent);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}

@media (max-width: 768px) {
  .qc-record-result-table__scroll {
    margin: 0 -16px;
  }

  .qc-record-result-table__table th,
  .qc-record-result-table__table td {
    padding-right: 14px;
    padding-left: 14px;
  }

  .qc-record-result-table--compact-review .qc-record-result-table__scroll {
    margin: 0;
  }
}
</style>
