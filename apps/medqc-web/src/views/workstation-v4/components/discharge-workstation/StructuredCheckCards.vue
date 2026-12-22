<template>
  <div
    v-if="structuredFields.length"
    class="structured-cards"
    data-testid="structured-check-cards"
  >
    <div class="structured-cards__label">
      <span>结构化核对区</span>
      <span class="structured-cards__hint">诊断与出院带药独立核验，不与正文章节混编</span>
    </div>

    <section
      v-for="field in structuredFields"
      :key="field.key"
      class="field structured-card"
      :data-section="field.key"
      :class="{
        active: currentKey === field.key,
        'is-highlighted': highlightedSection === field.key,
        'is-warning-field': isWarning(field),
      }"
      @focusin="emit('select-field', field)"
    >
      <div class="field-head">
        <strong class="field-title">{{ field.title }}</strong>
        <span
          v-if="field.locked"
          class="field-tag field-tag--locked"
        >来源已锁定</span>
        <span
          v-if="field.key === 'medication' && !field.locked"
          class="field-tag field-tag--warn"
        >{{ medicationLabel }}</span>
        <span
          v-else-if="values[field.key] !== field.text"
          class="field-tag field-tag--edited"
        >已修改</span>
        <span
          v-else-if="!field.text"
          class="field-tag field-tag--warn"
        >{{ field.key === 'discharge_dx' && draftMode === 'inpatient' ? '待医生核定' : '待补录' }}</span>

        <div class="field-head__actions">
          <button
            v-if="field.locked && field.key !== 'medication' && canReview"
            type="button"
            class="link-btn"
            :data-testid="`toggle-diff-note-${field.key}`"
            @click="toggleNote(field.key)"
          >
            {{ openNoteKeys[field.key] ? '收起差异备注' : (diffNotes[field.key] ? '查看差异备注' : '提差异备注') }}
          </button>
          <button
            v-if="output"
            type="button"
            class="link-btn"
            :data-testid="`copy-section-${field.key}`"
            @click="emit('copy-section', field)"
          >
            复制本节
          </button>
          <button
            class="structured-source"
            type="button"
            :data-testid="`structured-source-${field.key}`"
            @click="emit('focus-field', field)"
          >
            {{ field.source || (field.evidence.length ? field.evidence.length + ' 条依据' : '核对来源') }}
          </button>
        </div>
      </div>

      <p
        v-if="field.locked"
        class="text locked-text"
        :data-testid="`locked-value-${field.key}`"
      >
        {{ field.text }}
      </p>

      <div
        v-if="field.locked && field.key !== 'medication' && openNoteKeys[field.key]"
        class="diff-note-box mq-soft"
        :data-testid="`diff-note-box-${field.key}`"
      >
        <span class="diff-note-box__tip">
          锁定诊断原文不可直接修改，以下差异备注仅作复核留痕提示：
        </span>
        <input
          type="text"
          class="mq-input diff-note-input"
          :value="diffNotes[field.key] || ''"
          :disabled="busy || !canReview"
          :aria-label="`${field.title}差异备注`"
          placeholder="记录与 HIS 诊断的差异说明，便于返回原系统更正…"
          @input="emit('update-diff-note', field.key, ($event.target as HTMLInputElement).value)"
        >
      </div>

      <p
        v-if="!field.locked && field.key === 'medication'"
        class="changed med-empty-line"
      >
        {{ decision === 'none' ? '无出院带药（医生已明确选择）' : '暂未取得可用处方，请在右侧核对区核实' }}
        <button
          class="structured-source"
          type="button"
          @click="emit('open-medication-check')"
        >
          查看带药核对项
        </button>
      </p>

      <Input.TextArea
        v-else-if="!field.locked"
        class="paper-editor"
        :value="values[field.key]"
        :aria-label="field.title"
        :disabled="busy || !canReview"
        :maxlength="20000"
        :auto-size="{ minRows: 2, maxRows: 8 }"
        placeholder="未提取到明确依据，请核对后补录"
        @update:value="emit('edit', field.key, $event)"
      />
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive } from 'vue'
import { Input } from 'ant-design-vue'
import type { CheckRequest, DraftField, ReviewOutput } from '@/services/discharge-records'

const STRUCTURED_ORDER = ['admission_dx', 'discharge_dx', 'medication']

const props = defineProps<{
  fields: DraftField[]
  values: Record<string, string>
  draftMode: 'inpatient' | 'replay'
  canReview: boolean
  busy: boolean
  currentKey?: string
  highlightedSection?: string
  medicationLabel: string
  decision: CheckRequest['medication_decision']
  output?: ReviewOutput
  diffNotes: Record<string, string>
}>()

const emit = defineEmits<{
  edit: [key: string, value: string]
  'focus-field': [field: DraftField]
  'select-field': [field: DraftField]
  'open-medication-check': []
  'update-diff-note': [key: string, note: string]
  'copy-section': [field: DraftField]
}>()

const openNoteKeys = reactive<Record<string, boolean>>({})

const structuredFields = computed(() =>
  STRUCTURED_ORDER.map((k) => props.fields.find((f) => f.key === k)).filter(
    (f): f is DraftField => Boolean(f),
  ),
)

function isWarning(field: DraftField) {
  if (!field.locked && field.key !== 'medication' && !props.values[field.key]?.trim()) return true
  if (field.key === 'medication' && !field.locked && props.decision !== 'none') return true
  return false
}

function toggleNote(key: string) {
  openNoteKeys[key] = !openNoteKeys[key]
}
</script>

<style scoped>
.structured-cards {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 14px;
  padding-bottom: 12px;
  border-bottom: 1px dashed var(--mq-border-strong);
}
.structured-cards__label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  font-size: var(--mq-font-12);
  font-weight: 600;
  color: var(--mq-text-secondary);
}
.structured-cards__hint {
  font-weight: 400;
  color: var(--mq-text-tertiary);
}
.structured-card {
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  padding: 10px 12px;
  background: var(--mq-bg-subtle);
  transition: background-color 0.2s ease, box-shadow 0.2s ease;
}
.structured-card.is-highlighted {
  background: var(--mq-brand-tint-6);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}
.structured-card.is-warning-field {
  background: color-mix(in srgb, var(--mq-warning-icon) 5%, var(--mq-bg-subtle));
}
.field-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  margin-bottom: 6px;
}
.field-head__actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}
.field-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--mq-text-primary);
}
.active .field-title {
  color: var(--mq-brand-600);
}
.field-tag {
  font-size: 12px;
  padding: 1px 8px;
  border-radius: 999px;
  line-height: 1.6;
}
.field-tag--locked {
  color: var(--mq-text-tertiary);
  background: var(--mq-bg-muted);
}
.field-tag--edited {
  color: var(--mq-info-text);
  background: var(--mq-brand-50);
}
.field-tag--warn {
  color: var(--mq-warning-text);
  background: var(--mq-warning-bg);
}
.text {
  white-space: pre-wrap;
  margin: 0;
}
.locked-text {
  font-size: 14px;
  color: var(--mq-text-primary);
  padding: 4px 2px;
}
.changed {
  color: var(--mq-warning-text);
  margin: 4px 0 0;
  font-size: 13px;
}
.structured-source,
.link-btn {
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: 12px;
  padding: 2px 4px;
  cursor: pointer;
  white-space: nowrap;
}
.link-btn:hover,
.structured-source:hover {
  text-decoration: underline;
}
.diff-note-box {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.diff-note-box__tip {
  font-size: 12px;
  color: var(--mq-text-tertiary);
}
.diff-note-input {
  width: 100%;
  min-height: 32px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--mq-border-strong);
  background: var(--mq-bg-surface);
  font-size: 13px;
}
</style>
