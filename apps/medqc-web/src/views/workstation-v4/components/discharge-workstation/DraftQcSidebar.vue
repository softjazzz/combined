<template>
  <section
    v-if="draftQc"
    class="draft-qc"
    aria-label="草稿态三级质控"
    data-testid="draft-qc-sidebar"
  >
    <div class="draft-qc__summary">
      <strong>草稿态质控分级</strong>
      <div class="draft-qc__pills">
        <span
          class="mq-status mq-status--danger"
          data-testid="qc-stat-must-fix"
        >必须修正 {{ draftQc.must_fix.length }}</span>
        <span
          class="mq-status mq-status--warning"
          data-testid="qc-stat-targeted"
        >逐项核对 {{ draftQc.targeted_check.length }}</span>
        <span
          class="mq-status mq-status--info"
          data-testid="qc-stat-notice"
        >提示/暂不可评 {{ draftQc.notice_or_unassessed.length }}</span>
      </div>
    </div>

    <!-- Tier 1: 🔴 必须修正 -->
    <div
      v-if="draftQc.must_fix.length"
      class="qc-tier qc-tier--danger"
      data-testid="draft-qc-must-fix"
    >
      <div class="qc-tier__head">
        <strong>🔴 必须修正（阻断审核与导出）</strong>
        <span class="qc-tier__count">{{ draftQc.must_fix.length }} 项</span>
      </div>
      <div
        v-for="item in draftQc.must_fix"
        :key="item.id"
        class="qc-item mq-inset"
        :class="{ 'is-located': highlightedPendingId === `qc:${item.id}` }"
        :data-qc-id="item.id"
        data-testid="qc-must-fix-item"
      >
        <div class="qc-item__head">
          <span
            v-if="item.rule_id"
            class="qc-rule-id"
          >{{ item.rule_id }}</span>
          <span
            v-if="item.field_key"
            class="qc-field-tag"
          >{{ fieldTitle(item.field_key) }}</span>
        </div>
        <p class="qc-item__msg">{{ item.message }}</p>
        <div class="qc-item__actions">
          <button
            v-if="item.field_key"
            type="button"
            class="link-btn"
            data-testid="qc-locate-section-btn"
            @click="emit('locate-section', item.field_key)"
          >
            定位章节
          </button>
          <button
            v-for="(refItem, rIdx) in item.evidence_refs || []"
            :key="rIdx"
            type="button"
            class="link-btn"
            data-testid="qc-locate-doc-btn"
            @click="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
          >
            {{ refItem.title ? `原文：${refItem.title}` : '定位原文' }}
          </button>
          <Button
            v-if="item.can_ai_fix === true && canAiRevise && isProseField(item.field_key)"
            size="small"
            type="primary"
            ghost
            :disabled="busy"
            data-testid="qc-ai-fix-btn"
            @click="emit('ai-fix', { fieldKey: item.field_key, prompt: `请依据病历原文修正以下问题：${item.message}`, itemId: item.id })"
          >
            AI辅助修正
          </Button>
        </div>
      </div>
    </div>

    <!-- Tier 2: 🟠 逐项定向核对（严禁提供一键全选） -->
    <div
      v-if="draftQc.targeted_check.length"
      class="qc-tier qc-tier--warning"
      data-testid="draft-qc-targeted-check"
    >
      <div class="qc-tier__head">
        <strong>🟠 逐项定向核对（需逐条确认）</strong>
        <span class="qc-tier__count">{{ draftQc.targeted_check.length }} 项</span>
      </div>
      <div
        v-for="item in draftQc.targeted_check"
        :key="item.id"
        class="qc-item mq-inset"
        :class="{ 'is-located': highlightedPendingId === `qc:${item.id}` }"
        :data-qc-id="item.id"
        data-testid="qc-targeted-item"
      >
        <div class="qc-item__head">
          <Checkbox
            v-if="item.task_key && canReview"
            :checked="acknowledged.includes(item.task_key)"
            :disabled="busy"
            :data-testid="`qc-targeted-checkbox-${item.task_key}`"
            @change="emit('toggle-task', item.task_key)"
          >
            <span class="qc-item__msg-inline">{{ item.message }}</span>
          </Checkbox>
          <p
            v-else
            class="qc-item__msg"
          >
            {{ item.message }}
          </p>
        </div>
        <div class="qc-item__actions">
          <span
            v-if="item.rule_id"
            class="qc-rule-id"
          >{{ item.rule_id }}</span>
          <button
            v-if="item.field_key"
            type="button"
            class="link-btn"
            data-testid="qc-locate-section-btn"
            @click="emit('locate-section', item.field_key)"
          >
            定位章节
          </button>
          <button
            v-for="(refItem, rIdx) in item.evidence_refs || []"
            :key="rIdx"
            type="button"
            class="link-btn"
            data-testid="qc-locate-doc-btn"
            @click="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
          >
            {{ refItem.title ? `原文：${refItem.title}` : '定位原文' }}
          </button>
          <Button
            v-if="item.can_ai_fix === true && canAiRevise && isProseField(item.field_key)"
            size="small"
            ghost
            type="primary"
            :disabled="busy"
            data-testid="qc-ai-fix-btn"
            @click="emit('ai-fix', { fieldKey: item.field_key, prompt: `请核对并优化：${item.message}`, itemId: item.id })"
          >
            AI辅助修正
          </Button>
        </div>
      </div>
    </div>

    <!-- Tier 3: 🟡 提示或暂不可评（严禁混入已通过、严禁提供 AI 补造按钮） -->
    <div
      v-if="draftQc.notice_or_unassessed.length"
      class="qc-tier qc-tier--notice"
      data-testid="draft-qc-notice"
    >
      <div class="qc-tier__head">
        <strong>🟡 提示或暂不可评（未计入已通过）</strong>
        <span class="qc-tier__count">{{ draftQc.notice_or_unassessed.length }} 项</span>
      </div>
      <div
        v-for="item in draftQc.notice_or_unassessed"
        :key="item.id"
        class="qc-item mq-inset"
        :data-sub-status="item.sub_status"
        data-testid="qc-notice-item"
      >
        <div class="qc-item__head">
          <span :class="['mq-status', subStatusMeta(item.sub_status).cls]">
            {{ subStatusMeta(item.sub_status).label }}
          </span>
          <span
            v-if="item.rule_id"
            class="qc-rule-id"
          >{{ item.rule_id }}</span>
        </div>
        <p class="qc-item__msg">{{ item.message }}</p>
        <p
          v-if="item.next_step"
          class="qc-item__next"
        >
          下一步：{{ item.next_step }}
        </p>
        <div class="qc-item__actions">
          <button
            v-if="item.field_key"
            type="button"
            class="link-btn"
            @click="emit('locate-section', item.field_key)"
          >
            定位章节
          </button>
          <button
            v-for="(refItem, rIdx) in item.evidence_refs || []"
            :key="rIdx"
            type="button"
            class="link-btn"
            @click="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
          >
            {{ refItem.title ? `原文：${refItem.title}` : '定位原文' }}
          </button>
        </div>
      </div>
    </div>

    <details
      v-if="draftQc.passed_rules?.length"
      class="qc-passed-fold"
      data-testid="draft-qc-passed"
    >
      <summary>
        <span>已通过规则（{{ draftQc.passed_rules.length }} 项）</span>
        <span class="mq-status mq-status--success">已通过</span>
      </summary>
      <ul class="qc-passed-list">
        <li
          v-for="(rule, idx) in draftQc.passed_rules"
          :key="idx"
        >
          {{ typeof rule === 'string' ? rule : `${rule.rule_id}${rule.title ? ' · ' + rule.title : ''}` }}
        </li>
      </ul>
    </details>
  </section>
</template>

<script setup lang="ts">
import { Button, Checkbox } from 'ant-design-vue'
import {
  SECTION_TITLES,
  type DraftQcNoticeSubStatus,
  type DraftQcResult,
  type ProseFieldKey,
} from '@/services/discharge-records'

const PROSE_KEYS = new Set<ProseFieldKey>(['entry', 'course', 'condition', 'advice'])

withDefaults(
  defineProps<{
    draftQc?: DraftQcResult | null
    acknowledged: string[]
    busy?: boolean
    canReview?: boolean
    canAiRevise?: boolean
    highlightedPendingId?: string
  }>(),
  {
    draftQc: null,
    busy: false,
    canReview: false,
    canAiRevise: false,
    highlightedPendingId: '',
  },
)

const emit = defineEmits<{
  'toggle-task': [taskKey: string]
  'locate-section': [fieldKey: string]
  'open-document': [payload: { documentId: string; documentType?: string }]
  'ai-fix': [payload: { fieldKey: ProseFieldKey; prompt: string; itemId: string }]
}>()

function isProseField(key?: string): key is ProseFieldKey {
  return Boolean(key && PROSE_KEYS.has(key as ProseFieldKey))
}

function fieldTitle(key: string) {
  return SECTION_TITLES[key] || key
}

const SUB_STATUS_META: Record<DraftQcNoticeSubStatus, { cls: string; label: string }> = {
  evidence_insufficient: { cls: 'mq-status--warning', label: '证据不足' },
  not_at_eval_point: { cls: 'mq-status--info', label: '尚未到评估时点' },
  execution_failed: { cls: 'mq-status--danger', label: '执行失败' },
  paused: { cls: '', label: '规则暂停' },
  info: { cls: 'mq-status--info', label: '参考提示' },
}

function subStatusMeta(subStatus: DraftQcNoticeSubStatus) {
  return SUB_STATUS_META[subStatus] ?? { cls: '', label: subStatus }
}
</script>

<style scoped>
.draft-qc {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-bottom: 10px;
}
.draft-qc__summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  font-size: var(--mq-font-13);
}
.draft-qc__pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.qc-tier {
  border-radius: 10px;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.qc-tier--danger {
  background: color-mix(in srgb, var(--mq-danger-icon) 5%, var(--mq-bg-surface));
  border: 1px solid var(--mq-danger-border);
}
.qc-tier--warning {
  background: color-mix(in srgb, var(--mq-warning-icon) 5%, var(--mq-bg-surface));
  border: 1px solid var(--mq-warning-border);
}
.qc-tier--notice {
  background: var(--mq-bg-subtle);
  border: 1px solid var(--mq-border);
}
.qc-tier__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--mq-font-13);
}
.qc-tier__count {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}
.qc-item {
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.qc-item__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.qc-rule-id {
  font-family: var(--mq-font-mono);
  font-size: 11px;
  color: var(--mq-text-tertiary);
}
.qc-field-tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--mq-bg-muted);
  color: var(--mq-text-secondary);
}
.qc-item__msg,
.qc-item__msg-inline {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-primary);
  line-height: 1.5;
}
.qc-item__next {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}
.qc-item__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 2px;
}
.link-btn {
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: var(--mq-font-12);
  cursor: pointer;
  padding: 0 2px;
}
.link-btn:hover {
  text-decoration: underline;
}
.qc-passed-fold {
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  padding: 8px 10px;
  background: var(--mq-bg-subtle);
  font-size: var(--mq-font-12);
}
.qc-passed-fold summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  cursor: pointer;
  list-style: none;
}
.qc-passed-fold summary::-webkit-details-marker {
  display: none;
}
.qc-passed-list {
  margin: 6px 0 0;
  padding-left: 16px;
  color: var(--mq-text-secondary);
}
</style>
