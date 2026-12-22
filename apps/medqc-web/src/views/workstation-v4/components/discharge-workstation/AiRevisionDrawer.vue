<template>
  <Drawer
    :open="open"
    :title="field ? `AI 局部修改 · ${field.title}` : 'AI 局部修改'"
    placement="right"
    :width="560"
    destroy-on-close
    @update:open="emit('update:open', $event)"
  >
    <div
      v-if="open && field"
      class="revise-drawer"
      data-testid="ai-revision-drawer"
    >
      <div class="revise-meta mq-soft">
        <div class="revise-meta__row">
          <strong>目标章节：{{ field.title }}</strong>
          <span class="mq-status mq-status--info">仅改写本章节正文</span>
        </div>
        <p class="revise-muted">
          严格遵循病历原文与已确认事实；不会改动已锁定的诊断或出院带药，采纳后将递增修订号并重置旧审核。
        </p>
        <div
          v-if="selectedText"
          class="revise-selection"
          data-testid="revise-selected-excerpt"
        >
          <span class="revise-selection__label">划词范围：</span>
          <span>{{ selectedText }}</span>
        </div>
        <div
          v-if="manualRanges.length"
          class="revise-manual-hint"
          data-testid="revise-manual-range-count"
        >
          当前章节已登记 {{ manualRanges.length }} 处医生手工编辑区（默认保护，未授权不覆盖）。
        </div>
      </div>

      <div class="revise-form">
        <label class="revise-label">自然语言修改指令（调整结构、精简表述、补齐已存在依据）</label>
        <Input.TextArea
          v-model:value="instruction"
          aria-label="AI 局部修改指令"
          :disabled="loading"
          :auto-size="{ minRows: 3, maxRows: 6 }"
          :maxlength="500"
          placeholder="例如：将诊疗经过按时间顺序精简，保留手术、病理及关键检验转归，不新增未记录措施。"
          data-testid="revise-instruction-input"
        />

        <div class="revise-options">
          <label
            v-if="normalizedStyleOptions.length"
            class="revise-style"
          >
            <span>参考风格</span>
            <select
              v-model="localStyleKey"
              :disabled="loading"
            >
              <option value="">沿用当前风格</option>
              <option
                v-for="item in normalizedStyleOptions"
                :key="item.key"
                :value="item.key"
              >
                {{ item.display_name }}
              </option>
            </select>
          </label>
          <button
            type="button"
            class="link-btn"
            data-testid="revise-toggle-supplement-btn"
            @click="showSupplementInput = !showSupplementInput"
          >
            {{ showSupplementInput ? '收起医生确认补充事实' : '+ 附加医生明确确认补充事实' }}
          </button>
        </div>

        <div
          v-if="showSupplementInput"
          class="revise-supplement-box mq-inset"
          data-testid="revise-supplement-box"
        >
          <div class="revise-supplement-box__head">
            <select
              v-model="supplementCategory"
              aria-label="补充事实类型"
            >
              <option value="doctor_confirmed_fact">医生明确确认事实</option>
              <option value="pending_intent">待确认意向（如拟/考虑）</option>
            </select>
            <span class="revise-muted">仅免除本条内容在旧病历无原句，模型扩展不继承确认</span>
          </div>
          <Input.TextArea
            v-model:value="supplementText"
            aria-label="局部修改补充事实"
            :auto-size="{ minRows: 2, maxRows: 4 }"
            :maxlength="300"
            placeholder="输入本次明确确认的补充事实…"
            data-testid="revise-supplement-input"
          />
        </div>

        <div class="revise-submit-bar">
          <Button
            type="primary"
            :loading="loading"
            :disabled="!instruction.trim() || loading"
            data-testid="submit-revision-btn"
            @click="handleSubmit"
          >
            生成改写建议
          </Button>
          <Button
            v-if="canUndo"
            :disabled="loading"
            data-testid="drawer-undo-btn"
            @click="emit('undo')"
          >
            撤销上一步（{{ undoCount }}）
          </Button>
        </div>
      </div>

      <Alert
        v-if="error"
        type="error"
        :message="error"
        show-icon
        data-testid="revise-error-alert"
      />

      <div
        v-if="result"
        class="revise-result"
        data-testid="revise-result-panel"
      >
        <Alert
          v-if="isBlockedResult"
          type="error"
          :message="result.blocked_reason || '本次改写被安全规则拦截，无法直接采纳'"
          show-icon
          data-testid="revise-blocked-alert"
        />

        <Alert
          v-if="result.warning"
          type="warning"
          :message="result.warning"
          show-icon
        />

        <div
          v-if="result.rejected_unconfirmed_expansions?.length"
          class="revise-box revise-box--warn"
          data-testid="revise-rejected-expansions"
        >
          <strong>已拦截模型未经医生确认的新增扩展（{{ result.rejected_unconfirmed_expansions.length }} 项）：</strong>
          <p
            v-for="(item, idx) in result.rejected_unconfirmed_expansions"
            :key="idx"
          >
            {{ formatRejectedItem(item) }}
          </p>
        </div>

        <div
          v-if="result.l1_issues?.length"
          class="revise-box revise-box--danger"
          data-testid="revise-l1-issues"
        >
          <strong>改写草稿触发强规则提示（采纳前请核对）：</strong>
          <p
            v-for="(issue, idx) in result.l1_issues"
            :key="idx"
          >
            {{ issue }}
          </p>
        </div>

        <div
          v-if="result.affects_medication_confirmation"
          class="revise-box revise-box--warn"
          data-testid="revise-med-impact-notice"
        >
          本次改写涉及用药或出院医嘱变动，采纳后将同步重置出院带药核对及无带药理由，请重新复核。
        </div>

        <div class="diff-card mq-inset">
          <div class="diff-card__head">
            <strong>前后修改对照（Diff）</strong>
            <span class="diff-legend">
              <span class="diff-del-sample">删除</span>
              <span class="diff-ins-sample">新增</span>
            </span>
          </div>
          <div
            class="diff-body"
            data-testid="revise-diff-view"
          >
            <template v-if="result.diff_ops?.length">
              <span
                v-for="(seg, idx) in result.diff_ops"
                :key="idx"
                :class="`diff-op diff-op--${seg.op}`"
                :data-diff-op="seg.op"
              >{{ seg.text }}</span>
            </template>
            <template v-else>
              <div class="diff-fallback">
                <p class="diff-op--delete">{{ result.original_text }}</p>
                <p class="diff-op--insert">{{ resolvedCandidateText }}</p>
              </div>
            </template>
          </div>
        </div>

        <div
          v-if="hasManualOverlap"
          class="revise-box revise-box--warn"
          data-testid="manual-overwrite-warning"
        >
          <strong>检测到本次改写涉及 {{ result.touched_manual_ranges.length }} 处医生手工编辑区</strong>
          <p class="revise-muted">
            为防止 AI 误覆盖临床手稿，系统默认禁止覆盖手工编辑内容；如确需替换，请先核对上方 Diff 后再明确勾选授权。
          </p>
          <Checkbox
            v-model:checked="allowOverwriteManual"
            data-testid="allow-overwrite-manual-checkbox"
          >
            我已核对并授权覆盖上述医生手工编辑区
          </Checkbox>
        </div>

        <div class="revise-footer-actions">
          <Button
            type="primary"
            :disabled="loading || isBlockedResult || (hasManualOverlap && !allowOverwriteManual)"
            data-testid="adopt-revision-btn"
            @click="handleAdopt"
          >
            采纳修改
          </Button>
          <Button
            :disabled="loading"
            data-testid="discard-revision-btn"
            @click="handleDiscard"
          >
            放弃建议
          </Button>
        </div>
      </div>
    </div>
  </Drawer>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Alert, Button, Checkbox, Drawer, Input } from 'ant-design-vue'
import {
  normalizeStyleOptions,
  type AvailableStylesCatalog,
  type ConfirmedSupplementInput,
  type DraftField,
  type ManualRange,
  type RejectedExpansionItem,
  type ReviseSectionResult,
  type StyleProfileOption,
} from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    open: boolean
    field?: DraftField | null
    currentText: string
    selectedText?: string
    initialPrompt?: string
    manualRanges?: ManualRange[]
    loading?: boolean
    result?: ReviseSectionResult | null
    error?: string
    canUndo?: boolean
    undoCount?: number
    styleOptions?: StyleProfileOption[] | AvailableStylesCatalog
    selectedStyleKey?: string
    confirmedSupplements?: ConfirmedSupplementInput[]
  }>(),
  {
    field: null,
    selectedText: '',
    initialPrompt: '',
    manualRanges: () => [],
    loading: false,
    result: null,
    error: '',
    canUndo: false,
    undoCount: 0,
    styleOptions: () => [],
    selectedStyleKey: '',
    confirmedSupplements: () => [],
  },
)

const emit = defineEmits<{
  'update:open': [value: boolean]
  submit: [
    payload: {
      instruction: string
      selected_text?: string
      allow_overwrite_manual: boolean
      style_profile_key?: string
      supplements: ConfirmedSupplementInput[]
    },
  ]
  adopt: [
    payload: {
      revised_text: string
      allow_overwrite_manual: boolean
      affects_medication_confirmation: boolean
      supplements: ConfirmedSupplementInput[]
    },
  ]
  discard: []
  undo: []
}>()

const instruction = ref('')
const localStyleKey = ref(props.selectedStyleKey || '')
const showSupplementInput = ref(false)
const supplementCategory = ref<'doctor_confirmed_fact' | 'pending_intent'>('doctor_confirmed_fact')
const supplementText = ref('')
const allowOverwriteManual = ref(false)

watch(
  () => [props.open, props.initialPrompt, props.field?.key] as const,
  ([isOpen, prompt]) => {
    if (isOpen) {
      instruction.value = prompt || ''
      localStyleKey.value = props.selectedStyleKey || ''
      allowOverwriteManual.value = false
      supplementText.value = ''
      showSupplementInput.value = false
    }
  },
  { immediate: true },
)

watch(
  () => props.result,
  () => {
    // 每次收到新的改写结果，默认取消授权覆盖手工编辑区，杜绝沿用旧勾选
    allowOverwriteManual.value = false
  },
)

const normalizedStyleOptions = computed(() => normalizeStyleOptions(props.styleOptions).options)
const hasManualOverlap = computed(() =>
  Boolean(props.result?.requires_manual_overwrite_confirm || props.result?.touched_manual_ranges?.length),
)
const isBlockedResult = computed(() => Boolean(props.result?.blocked || props.result?.blocked_reason))
const resolvedCandidateText = computed(
  () => props.result?.candidate_text ?? props.result?.revised_text ?? '',
)

function formatRejectedItem(item: string | RejectedExpansionItem): string {
  if (typeof item === 'string') return item
  const parts = [item.text ? `「${item.text}」` : '', item.reason || ''].filter(Boolean)
  return parts.join('：') || '未确认扩展内容'
}

function collectNewSupplements(): ConfirmedSupplementInput[] {
  const txt = supplementText.value.trim()
  if (!txt) return []
  return [
    {
      category: supplementCategory.value,
      field_key: props.field?.key,
      text: txt,
      confirmed_at: new Date().toISOString(),
    },
  ]
}

function handleSubmit() {
  if (!instruction.value.trim()) return
  emit('submit', {
    instruction: instruction.value.trim(),
    selected_text: props.selectedText || undefined,
    allow_overwrite_manual: allowOverwriteManual.value,
    style_profile_key: localStyleKey.value || undefined,
    supplements: [...props.confirmedSupplements, ...collectNewSupplements()],
  })
}

function handleAdopt() {
  if (!props.result || isBlockedResult.value) return
  if (hasManualOverlap.value && !allowOverwriteManual.value) return
  emit('adopt', {
    revised_text: resolvedCandidateText.value,
    allow_overwrite_manual: allowOverwriteManual.value,
    affects_medication_confirmation: Boolean(props.result.affects_medication_confirmation),
    supplements: collectNewSupplements(),
  })
}

function handleDiscard() {
  allowOverwriteManual.value = false
  emit('discard')
}
</script>

<style scoped>
.revise-drawer {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.revise-meta {
  padding: 10px 12px;
  border-radius: 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.revise-meta__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.revise-muted {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  line-height: 1.5;
}
.revise-selection {
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--mq-brand-50);
  color: var(--mq-info-text);
  font-size: var(--mq-font-12);
}
.revise-selection__label {
  font-weight: 600;
}
.revise-manual-hint {
  font-size: var(--mq-font-12);
  color: var(--mq-warning-text);
}
.revise-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.revise-label {
  font-size: var(--mq-font-13);
  font-weight: 600;
  color: var(--mq-text-primary);
}
.revise-options {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}
.revise-style {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--mq-font-12);
}
.revise-style select,
.revise-supplement-box__head select {
  min-height: 30px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--mq-border-strong);
  background: var(--mq-bg-surface);
  font-size: var(--mq-font-12);
}
.revise-supplement-box {
  padding: 10px;
  border-radius: 10px;
  border: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.revise-supplement-box__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.revise-submit-bar {
  display: flex;
  align-items: center;
  gap: 8px;
}
.revise-result {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.revise-box {
  padding: 10px 12px;
  border-radius: 8px;
  font-size: var(--mq-font-12);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.revise-box p {
  margin: 0;
}
.revise-box--warn {
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
}
.revise-box--danger {
  background: var(--mq-danger-bg);
  border: 1px solid var(--mq-danger-border);
  color: var(--mq-danger-text);
}
.diff-card {
  padding: 12px;
  border-radius: 10px;
  border: 1px solid var(--mq-border);
}
.diff-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: var(--mq-font-13);
}
.diff-legend {
  display: inline-flex;
  gap: 8px;
  font-size: var(--mq-font-12);
}
.diff-del-sample,
.diff-op--delete {
  background: var(--mq-danger-bg);
  color: var(--mq-danger-text);
  text-decoration: line-through;
  padding: 0 2px;
  border-radius: 3px;
}
.diff-ins-sample,
.diff-op--insert {
  background: var(--mq-success-bg);
  color: var(--mq-success-text);
  text-decoration: underline;
  padding: 0 2px;
  border-radius: 3px;
}
.diff-body {
  font-size: var(--mq-font-13);
  line-height: 1.75;
  white-space: pre-wrap;
  word-break: break-word;
}
.revise-footer-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  padding-top: 4px;
}
.link-btn {
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: var(--mq-font-12);
  cursor: pointer;
  padding: 2px 4px;
}
.link-btn:hover {
  text-decoration: underline;
}
</style>
