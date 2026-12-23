<template>
  <section
    v-if="draftQc"
    class="v2-qc"
    aria-label="草稿态三级质控"
    data-testid="draft-qc-sidebar"
  >
    <!-- 必须修正 -->
    <div
      v-if="draftQc.must_fix.length"
      class="v2-qc-group"
      data-testid="draft-qc-must-fix"
    >
      <h5>
        <span>必须修正 {{ draftQc.must_fix.length }}</span>
        <span class="v2-qc-group__r">处理后才能审核</span>
      </h5>
      <div
        v-for="item in draftQc.must_fix"
        :key="item.id"
        class="v2-qi v2-qi--r"
        :class="{ 'is-located': highlightedPendingId === `qc:${item.id}` }"
        :data-qc-id="item.id"
        data-testid="qc-must-fix-item"
        @click="item.field_key && emit('locate-section', item.field_key)"
      >
        <span class="v2-qi__ic">!</span>
        <div class="v2-qi__body">
          <div class="v2-qi__t">
            <span>{{ item.field_key ? fieldTitle(item.field_key) : '阻断项' }}</span>
            <span
              v-if="item.rule_id"
              class="v2-qi__rule"
            >{{ item.rule_id }}</span>
          </div>
          <div class="v2-qi__d">{{ item.message }}</div>
          <div class="v2-qi__acts">
            <button
              v-if="item.field_key"
              type="button"
              class="v2-qbtn"
              data-testid="qc-locate-section-btn"
              @click.stop="emit('locate-section', item.field_key)"
            >
              定位章节
            </button>
            <button
              v-for="(refItem, rIdx) in item.evidence_refs || []"
              :key="rIdx"
              type="button"
              class="v2-qbtn v2-qbtn--ghost"
              data-testid="qc-locate-doc-btn"
              @click.stop="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
            >
              {{ refItem.title ? `看${refItem.title}` : '看原文' }}
            </button>
            <button
              v-if="item.can_ai_fix === true && canAiRevise && isProseField(item.field_key)"
              type="button"
              class="v2-qbtn v2-qbtn--accent"
              :disabled="busy"
              data-testid="qc-ai-fix-btn"
              @click.stop="emit('ai-fix', { fieldKey: item.field_key, prompt: `请依据病历原文修正以下问题：${item.message}`, itemId: item.id })"
            >
              AI辅助修正
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 需要核对（逐条确认，严禁一键全选） -->
    <div
      v-if="draftQc.targeted_check.length"
      class="v2-qc-group"
      data-testid="draft-qc-targeted-check"
    >
      <h5>
        <span>需要核对 {{ draftQc.targeted_check.length }}</span>
        <span class="v2-qc-group__r">逐条确认</span>
      </h5>
      <div
        v-for="item in draftQc.targeted_check"
        :key="item.id"
        class="v2-qi v2-qi--a"
        :class="{ 'is-located': highlightedPendingId === `qc:${item.id}` }"
        :data-qc-id="item.id"
        data-testid="qc-targeted-item"
      >
        <span class="v2-qi__ic">?</span>
        <div class="v2-qi__body">
          <div class="v2-qi__t">
            <Checkbox
              v-if="item.task_key && canReview"
              :checked="acknowledged.includes(item.task_key)"
              :disabled="busy"
              :data-testid="`qc-targeted-checkbox-${item.task_key}`"
              @change="emit('toggle-task', item.task_key)"
            >
              <span class="v2-qi__check-txt">{{ item.message }}</span>
            </Checkbox>
            <span v-else>{{ item.message }}</span>
            <span
              v-if="item.rule_id"
              class="v2-qi__rule"
            >{{ item.rule_id }}</span>
          </div>
          <div class="v2-qi__acts">
            <button
              v-if="item.field_key"
              type="button"
              class="v2-qbtn"
              data-testid="qc-locate-section-btn"
              @click="emit('locate-section', item.field_key)"
            >
              定位章节
            </button>
            <button
              v-for="(refItem, rIdx) in item.evidence_refs || []"
              :key="rIdx"
              type="button"
              class="v2-qbtn v2-qbtn--ghost"
              data-testid="qc-locate-doc-btn"
              @click="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
            >
              {{ refItem.title ? `看${refItem.title}` : '看原文' }}
            </button>
            <button
              v-if="item.can_ai_fix === true && canAiRevise && isProseField(item.field_key)"
              type="button"
              class="v2-qbtn v2-qbtn--accent"
              :disabled="busy"
              data-testid="qc-ai-fix-btn"
              @click="emit('ai-fix', { fieldKey: item.field_key, prompt: `请核对并优化：${item.message}`, itemId: item.id })"
            >
              AI辅助修正
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 暂不可评（绝不混入已通过，绝不提供 AI 补造按钮） -->
    <div
      v-if="draftQc.notice_or_unassessed.length"
      class="v2-qc-group"
      data-testid="draft-qc-notice"
    >
      <h5>
        <span>暂不可评 {{ draftQc.notice_or_unassessed.length }}</span>
        <span class="v2-qc-group__r">不计入通过</span>
      </h5>
      <div
        v-for="item in draftQc.notice_or_unassessed"
        :key="item.id"
        class="v2-qi v2-qi--n"
        :data-sub-status="item.sub_status"
        data-testid="qc-notice-item"
      >
        <span class="v2-qi__ic">–</span>
        <div class="v2-qi__body">
          <div class="v2-qi__t">
            <span>{{ subStatusLabel(item.sub_status) }}</span>
            <span
              v-if="item.rule_id"
              class="v2-qi__rule"
            >{{ item.rule_id }}</span>
          </div>
          <div class="v2-qi__d">{{ item.message }}</div>
          <div
            v-if="item.next_step"
            class="v2-qi__d"
          >
            下一步：{{ item.next_step }}
          </div>
          <div
            v-if="item.field_key || (item.evidence_refs && item.evidence_refs.length)"
            class="v2-qi__acts"
          >
            <button
              v-if="item.field_key"
              type="button"
              class="v2-qbtn v2-qbtn--ghost"
              @click="emit('locate-section', item.field_key)"
            >
              定位章节
            </button>
            <button
              v-for="(refItem, rIdx) in item.evidence_refs || []"
              :key="rIdx"
              type="button"
              class="v2-qbtn v2-qbtn--ghost"
              @click="refItem.document_id && emit('open-document', { documentId: refItem.document_id, documentType: refItem.document_type })"
            >
              {{ refItem.title ? `看${refItem.title}` : '看原文' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 已通过（默认折叠） -->
    <details
      v-if="draftQc.passed_rules?.length"
      class="v2-qc-group v2-qc-passed"
      data-testid="draft-qc-passed"
    >
      <summary>
        <span>已通过 {{ draftQc.passed_rules.length }} 项</span>
        <span class="v2-qc-passed__toggle">展开</span>
      </summary>
      <div class="v2-qc-passed__list">
        <div
          v-for="(rule, idx) in draftQc.passed_rules"
          :key="idx"
          class="v2-qi v2-qi--g"
        >
          <span class="v2-qi__ic">✓</span>
          <div class="v2-qi__body">
            <div class="v2-qi__t">
              {{ typeof rule === 'string' ? rule : (rule.title || rule.rule_id) }}
              <span
                v-if="typeof rule !== 'string' && rule.title"
                class="v2-qi__rule"
              >{{ rule.rule_id }}</span>
            </div>
          </div>
        </div>
      </div>
    </details>
  </section>
</template>

<script setup lang="ts">
import { Checkbox } from 'ant-design-vue'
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

const SUB_STATUS_LABELS: Record<DraftQcNoticeSubStatus, string> = {
  evidence_insufficient: '证据不足',
  not_at_eval_point: '尚未到评估时点',
  execution_failed: '执行失败',
  paused: '规则暂停',
  info: '参考提示',
}

function subStatusLabel(subStatus: DraftQcNoticeSubStatus) {
  return SUB_STATUS_LABELS[subStatus] ?? subStatus
}
</script>

<style scoped>
.v2-qc {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 8px;
}
.v2-qc-group {
  padding-top: 6px;
}
.v2-qc-group h5 {
  margin: 0 0 4px;
  font-size: 11px;
  letter-spacing: 0.05em;
  color: #8a93a1;
  font-weight: 600;
  display: flex;
  align-items: center;
}
.v2-qc-group__r {
  margin-left: auto;
  letter-spacing: 0;
  font-weight: 400;
}
.v2-qi {
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr);
  gap: 8px;
  padding: 7px 8px;
  margin: 0 -8px;
  border-radius: 8px;
  cursor: pointer;
  transition: background-color 0.15s ease;
}
.v2-qi:hover {
  background: #f7f8fa;
}
.v2-qi__ic {
  width: 16px;
  height: 16px;
  border-radius: 50%;
  margin-top: 2px;
  display: grid;
  place-items: center;
  font-size: 10px;
  font-weight: 700;
  color: #ffffff;
}
.v2-qi--r .v2-qi__ic {
  background: #c8202f;
}
.v2-qi--a .v2-qi__ic {
  background: #f59e0b;
}
.v2-qi--n .v2-qi__ic {
  background: #c0c6cf;
}
.v2-qi--g .v2-qi__ic {
  background: #15803d;
}
.v2-qi__body {
  min-width: 0;
}
.v2-qi__t {
  font-size: 13px;
  font-weight: 500;
  color: #1b1f24;
  line-height: 1.45;
}
.v2-qi--g .v2-qi__t {
  color: #4a5260;
  font-weight: 400;
}
.v2-qi__check-txt {
  font-size: 12.5px;
  color: #1b1f24;
  line-height: 1.45;
}
.v2-qi__rule {
  font-size: 11px;
  color: #b9c0cb;
  margin-left: 5px;
  font-weight: 400;
  font-family: var(--mq-font-mono, ui-monospace, monospace);
}
.v2-qi__d {
  font-size: 12px;
  color: #4a5260;
  line-height: 1.5;
  margin-top: 2px;
}
.v2-qi__acts {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.v2-qbtn {
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 0;
  background: #ffffff;
  color: #1b1f24;
  font-size: 12px;
  font-weight: 500;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.14);
  cursor: pointer;
}
.v2-qbtn:hover:not(:disabled) {
  box-shadow: 0 0 0 1px #8a93a1;
}
.v2-qbtn--ghost {
  box-shadow: none;
  color: #4a5260;
  background: transparent;
}
.v2-qbtn--ghost:hover:not(:disabled) {
  background: #f2f3f5;
}
.v2-qbtn--accent {
  color: #0a6cff;
  background: rgba(10, 108, 255, 0.08);
  box-shadow: none;
}
.v2-qbtn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.v2-qc-passed summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  list-style: none;
  cursor: pointer;
  font-size: 11.5px;
  font-weight: 600;
  color: #8a93a1;
  padding: 4px 0;
}
.v2-qc-passed summary::-webkit-details-marker {
  display: none;
}
.v2-qc-passed__toggle {
  color: #0a6cff;
  font-weight: 400;
}
.v2-qc-passed__list {
  margin-top: 2px;
}
</style>
