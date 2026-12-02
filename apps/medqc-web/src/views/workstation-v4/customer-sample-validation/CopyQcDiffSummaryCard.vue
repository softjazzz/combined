<template>
  <section
    class="copy-qc-diff-card"
    aria-label="副本差量验证对比"
    data-testid="copy-qc-diff-card"
  >
    <header class="copy-qc-diff-card__header">
      <button
        type="button"
        class="copy-qc-diff-card__toggle"
        :aria-expanded="expanded"
        data-testid="copy-qc-diff-toggle"
        @click="expanded = !expanded"
      >
        <span class="copy-qc-diff-card__title-group">
          <span class="copy-qc-diff-card__icon" aria-hidden="true">
            <GitCompareArrows :size="15" />
          </span>
          <span class="copy-qc-diff-card__heading">
            <strong class="copy-qc-diff-card__title">副本差量验证对比</strong>
            <span
              v-if="metadataLine"
              class="copy-qc-diff-card__meta"
              data-testid="copy-qc-diff-metadata"
            >
              {{ metadataLine }}
            </span>
          </span>
        </span>

        <span class="copy-qc-diff-card__header-right">
          <span
            class="copy-qc-diff-card__op-badges"
            data-testid="copy-qc-diff-op-badges"
          >
            <span
              v-if="diff.diffReceiptSummary.totalOps === 0"
              class="copy-qc-diff-op-chip is-zero"
            >
              零差量保真克隆
            </span>
            <template v-else>
              <span
                v-if="diff.diffReceiptSummary.deleteCount > 0"
                class="copy-qc-diff-op-chip is-delete"
              >
                删除 {{ diff.diffReceiptSummary.deleteCount }}
              </span>
              <span
                v-if="diff.diffReceiptSummary.updateCount > 0"
                class="copy-qc-diff-op-chip is-update"
              >
                修改 {{ diff.diffReceiptSummary.updateCount }}
              </span>
              <span
                v-if="diff.diffReceiptSummary.insertCount > 0"
                class="copy-qc-diff-op-chip is-insert"
              >
                新增 {{ diff.diffReceiptSummary.insertCount }}
              </span>
            </template>
          </span>

          <span class="copy-qc-diff-card__chevron-label">
            <span>{{ expanded ? '收起' : '展开' }}</span>
            <ChevronDown
              :size="15"
              class="copy-qc-diff-card__chevron"
              :class="{ 'is-expanded': expanded }"
              aria-hidden="true"
            />
          </span>
        </span>
      </button>
    </header>

    <div
      v-if="hasComparison"
      class="copy-qc-diff-kpi"
      data-testid="copy-qc-diff-kpi"
    >
      <div class="copy-qc-diff-kpi__cell">
        <span class="copy-qc-diff-kpi__label">翻转规则数</span>
        <div class="copy-qc-diff-kpi__value-row">
          <strong
            class="copy-qc-diff-kpi__value"
            :class="flippedKpiToneClass"
            data-testid="copy-qc-diff-flipped-count"
          >
            {{ diff.flippedRules.length }}
          </strong>
          <span class="copy-qc-diff-kpi__sub">{{ flippedBreakdownText }}</span>
        </div>
      </div>

      <div class="copy-qc-diff-kpi__cell">
        <span class="copy-qc-diff-kpi__label">保持一致数</span>
        <div class="copy-qc-diff-kpi__value-row">
          <strong
            class="copy-qc-diff-kpi__value"
            data-testid="copy-qc-diff-unchanged-count"
          >
            {{ diff.unchangedCount }}
          </strong>
          <span class="copy-qc-diff-kpi__sub">一致率 {{ consistencyRateText }}</span>
        </div>
      </div>

      <div class="copy-qc-diff-kpi__cell">
        <span class="copy-qc-diff-kpi__label">总核对数</span>
        <div class="copy-qc-diff-kpi__value-row">
          <strong
            class="copy-qc-diff-kpi__value"
            data-testid="copy-qc-diff-total-count"
          >
            {{ diff.totalCompared }}
          </strong>
          <span
            class="copy-qc-diff-kpi__sub"
            data-testid="copy-qc-diff-total-sub"
          >
            {{
              diff.uncomparedCount > 0
                ? `共同核对 · 未纳入本次对比 ${diff.uncomparedCount}`
                : '原病历 vs 副本'
            }}
          </span>
        </div>
      </div>
    </div>

    <div
      v-else
      class="copy-qc-diff-baseline-note"
      role="status"
      data-testid="copy-qc-diff-baseline-note"
    >
      <span
        class="copy-qc-diff-baseline-note__dot"
        :class="{
          'is-error': Boolean(context.sourceBaselineError),
          'is-loading': Boolean(context.sourceBaselineLoading),
        }"
        aria-hidden="true"
      />
      <span>{{ baselineStatusMessage }}</span>
    </div>

    <div
      v-show="expanded"
      class="copy-qc-diff-card__body"
      data-testid="copy-qc-diff-body"
    >
      <div class="copy-qc-diff-section">
        <div class="copy-qc-diff-section__head">
          <span class="copy-qc-diff-section__title">差量编辑回执</span>
          <span class="copy-qc-diff-section__count">
            {{ diff.diffReceiptSummary.totalOps }} 项变更
          </span>
        </div>

        <p
          v-if="diff.diffReceiptSummary.items.length === 0"
          class="copy-qc-diff-empty"
          data-testid="copy-qc-diff-receipt-empty"
        >
          未对源文书执行删除、修改或新增，按原病历整表零差量保真克隆。
        </p>

        <ul
          v-else
          class="copy-qc-diff-receipt-list"
          data-testid="copy-qc-diff-receipt-list"
        >
          <li
            v-for="entry in diff.diffReceiptSummary.items"
            :key="entry.key"
            class="copy-qc-diff-receipt-row"
            data-testid="copy-qc-diff-receipt-item"
          >
            <span
              class="copy-qc-diff-receipt-op"
              :class="`is-${entry.op}`"
            >
              {{ entry.opLabel }}
            </span>
            <span class="copy-qc-diff-receipt-detail">
              <strong class="copy-qc-diff-receipt-table">{{ entry.tableLabel }}</strong>
              <span v-if="entry.documentTitle" class="copy-qc-diff-receipt-title">
                「{{ entry.documentTitle }}」
              </span>
              <span
                v-if="entry.op === 'update' && entry.patchedFieldLabels.length > 0"
                class="copy-qc-diff-receipt-fields"
              >
                修改字段：{{ entry.patchedFieldLabels.join('、') }}
              </span>
            </span>
            <span
              v-if="entry.affectedRows !== null"
              class="copy-qc-diff-receipt-rows"
            >
              {{ entry.affectedRows }} 行
            </span>
          </li>
        </ul>
      </div>

      <div
        v-if="hasComparison"
        class="copy-qc-diff-section"
      >
        <div class="copy-qc-diff-section__head">
          <span class="copy-qc-diff-section__title">规则结论翻转</span>
          <span class="copy-qc-diff-section__count">
            {{ diff.flippedRules.length }} / {{ diff.totalCompared }}
          </span>
        </div>

        <p
          v-if="diff.flippedRules.length === 0"
          class="copy-qc-diff-zero-drift"
          data-testid="copy-qc-diff-zero-drift"
        >
          <span class="copy-qc-diff-zero-drift__dot" aria-hidden="true" />
          全部 {{ diff.totalCompared }} 项核对规则结论与原病历完全一致，无漂移。
        </p>

        <div
          v-else
          class="copy-qc-diff-rule-list"
          data-testid="copy-qc-diff-flipped-list"
        >
          <button
            v-for="rule in diff.flippedRules"
            :key="rule.ruleId"
            type="button"
            class="copy-qc-diff-rule-row"
            :class="`is-${rule.direction}`"
            :data-rule-id="rule.ruleId"
            data-testid="copy-qc-diff-flipped-row"
            @click="emit('select-rule', rule.ruleId)"
          >
            <span class="copy-qc-diff-rule-row__top">
              <span class="copy-qc-diff-rule-row__identity">
                <span
                  class="copy-qc-diff-direction-tag"
                  :class="`is-${rule.direction}`"
                >
                  {{ rule.directionLabel }}
                </span>
                <strong class="copy-qc-diff-rule-row__name" :title="rule.ruleName">
                  {{ rule.ruleName }}
                </strong>
                <code class="copy-qc-diff-rule-row__id">{{ rule.ruleId }}</code>
              </span>

              <span class="copy-qc-diff-rule-row__transition">
                <span
                  class="copy-qc-diff-status"
                  :class="`is-${rule.beforeTone}`"
                >
                  {{ rule.beforeStatusLabel }}
                </span>
                <ArrowRight :size="12" class="copy-qc-diff-arrow" aria-hidden="true" />
                <span
                  class="copy-qc-diff-status is-after"
                  :class="`is-${rule.afterTone}`"
                >
                  {{ rule.afterStatusLabel }}
                </span>
                <ArrowUpRight
                  :size="14"
                  class="copy-qc-diff-jump"
                  aria-hidden="true"
                />
              </span>
            </span>

            <span
              v-if="rule.afterReason || rule.beforeReason"
              class="copy-qc-diff-rule-row__finding"
            >
              <span v-if="rule.afterReason" class="copy-qc-diff-rule-row__after-reason">
                副本：{{ rule.afterReason }}
              </span>
              <span
                v-if="rule.beforeReason && rule.beforeReason !== rule.afterReason"
                class="copy-qc-diff-rule-row__before-reason"
              >
                原病历：{{ rule.beforeReason }}
              </span>
            </span>
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { ArrowRight, ArrowUpRight, ChevronDown, GitCompareArrows } from 'lucide-vue-next'
import {
  computeCopyQcDiff,
  type CopyDiffContext,
  type QcDiffRuleResultLike,
} from './copyQcDiff'

const props = withDefaults(
  defineProps<{
    context: CopyDiffContext
    copyResults?: QcDiffRuleResultLike[] | null
    defaultExpanded?: boolean
  }>(),
  {
    copyResults: null,
    defaultExpanded: true,
  },
)

const emit = defineEmits<{
  (event: 'select-rule', ruleId: string): void
}>()

const expanded = ref(props.defaultExpanded)

const effectiveCopyResults = computed<QcDiffRuleResultLike[]>(() => {
  if (Array.isArray(props.copyResults)) return props.copyResults
  if (Array.isArray(props.context.copyResults)) return props.context.copyResults
  return []
})

const effectiveSourceResults = computed<QcDiffRuleResultLike[]>(() =>
  Array.isArray(props.context.sourceResults) ? props.context.sourceResults : [],
)

const hasComparison = computed(
  () => effectiveSourceResults.value.length > 0 && effectiveCopyResults.value.length > 0,
)

const diff = computed(() =>
  computeCopyQcDiff({
    sourceResults: effectiveSourceResults.value,
    copyResults: effectiveCopyResults.value,
    diffReceipt: props.context.diffReceipt,
  }),
)

const metadataLine = computed(() => {
  const parts: string[] = []
  if (props.context.cloneMode === 'deep_clone_diff') {
    parts.push('整表深拷贝')
  } else if (props.context.cloneMode === 'legacy_flat') {
    parts.push('兼容副本')
  }
  const tablesCount = props.context.tablesCopiedCount
  const rowsCount = props.context.rowsCopiedCount
  if (typeof tablesCount === 'number' && Number.isFinite(tablesCount) && tablesCount > 0) {
    const rowSuffix =
      typeof rowsCount === 'number' && Number.isFinite(rowsCount) && rowsCount >= 0
        ? ` · ${rowsCount.toLocaleString('zh-CN')} 行完整保留`
        : ' 完整保留'
    parts.push(`已拷贝 ${tablesCount} 张表${rowSuffix}`)
  } else if (typeof rowsCount === 'number' && Number.isFinite(rowsCount) && rowsCount > 0) {
    parts.push(`已拷贝 ${rowsCount.toLocaleString('zh-CN')} 行`)
  }
  const sourceLabel = String(props.context.sourceRecordLabel || '').trim()
  const sourceVisit = String(props.context.sourceVisitId || '').trim()
  if (sourceLabel) {
    parts.push(`原病历 ${sourceLabel}`)
  } else if (sourceVisit) {
    parts.push(`原就诊号 ${sourceVisit}`)
  }
  return parts.join(' · ')
})

const flippedKpiToneClass = computed(() => {
  if (diff.value.newlyFailedCount > 0) return 'is-danger'
  if (diff.value.flippedRules.length > 0) return 'is-brand'
  return 'is-success'
})

const flippedBreakdownText = computed(() => {
  if (diff.value.flippedRules.length === 0) return '零漂移'
  const items: string[] = []
  if (diff.value.newlyFailedCount > 0) items.push(`新增问题 ${diff.value.newlyFailedCount}`)
  if (diff.value.newlyPassedCount > 0) items.push(`转为合规 ${diff.value.newlyPassedCount}`)
  if (diff.value.scopeChangedCount > 0) items.push(`状态变化 ${diff.value.scopeChangedCount}`)
  return items.join(' · ')
})

const consistencyRateText = computed(() => {
  if (diff.value.totalCompared === 0) return '—'
  const pct = (diff.value.unchangedCount / diff.value.totalCompared) * 100
  return `${pct.toFixed(pct === 100 || pct === 0 ? 0 : 1)}%`
})

const baselineStatusMessage = computed(() => {
  if (props.context.sourceBaselineLoading) {
    return '正在加载原病历基线质控结果，加载完成后将自动展示规则翻转对比…'
  }
  if (props.context.sourceBaselineError) {
    return props.context.sourceBaselineError
  }
  if (effectiveSourceResults.value.length === 0) {
    return '当前尚未加载原病历基线结果，已展示副本整表拷贝与差量编辑回执。'
  }
  return '副本当前暂无可对比的质控结果，完成质控后即可查看逐条翻转对比。'
})
</script>

<style scoped>
.copy-qc-diff-card {
  margin: 12px 16px 0;
  border: 1px solid rgba(15, 23, 42, 0.09);
  border-radius: 12px;
  background: var(--mq-bg-surface, #ffffff);
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
  color: var(--mq-text-primary, #1d1d1f);
  overflow: hidden;
  font-variant-numeric: tabular-nums;
}

.copy-qc-diff-card__header {
  background: #f8fafc;
}

.copy-qc-diff-card__toggle {
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  padding: 10px 14px;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: background-color 150ms cubic-bezier(0.23, 1, 0.32, 1);
}

.copy-qc-diff-card__toggle:hover {
  background: rgba(10, 108, 255, 0.035);
}

.copy-qc-diff-card__toggle:focus-visible {
  outline: 2px solid var(--mq-brand-600, #0a6cff);
  outline-offset: -2px;
}

.copy-qc-diff-card__title-group {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.copy-qc-diff-card__icon {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  flex: none;
  border: 1px solid color-mix(in srgb, var(--mq-brand-600, #0a6cff) 16%, transparent);
  border-radius: 8px;
  background: var(--mq-brand-50, #eaf2ff);
  color: var(--mq-brand-600, #0a6cff);
}

.copy-qc-diff-card__heading {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  min-width: 0;
}

.copy-qc-diff-card__title {
  font-size: 14px;
  line-height: 20px;
  font-weight: 650;
  color: var(--mq-text-primary, #1d1d1f);
  white-space: nowrap;
}

.copy-qc-diff-card__meta {
  font-size: 12px;
  line-height: 18px;
  color: var(--mq-text-tertiary, #59595e);
  font-weight: 400;
}

.copy-qc-diff-card__header-right {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  margin-inline-start: auto;
}

.copy-qc-diff-card__op-badges {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.copy-qc-diff-op-chip {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  background: #ffffff;
  font-size: 11px;
  font-weight: 550;
  line-height: 1;
  white-space: nowrap;
}

.copy-qc-diff-op-chip.is-zero {
  color: var(--mq-success-text, #147344);
  border-color: var(--mq-success-border, rgba(52, 199, 89, 0.24));
  background: var(--mq-success-bg, rgba(52, 199, 89, 0.1));
}

.copy-qc-diff-op-chip.is-delete {
  color: var(--mq-danger-text, #c41c30);
  border-color: var(--mq-danger-border, rgba(255, 59, 48, 0.22));
  background: var(--mq-danger-bg, rgba(255, 59, 48, 0.08));
}

.copy-qc-diff-op-chip.is-update {
  color: var(--mq-warning-text, #9a4a00);
  border-color: var(--mq-warning-border, rgba(255, 149, 0, 0.22));
  background: var(--mq-warning-bg, rgba(255, 149, 0, 0.08));
}

.copy-qc-diff-op-chip.is-insert {
  color: var(--mq-brand-700, #0a5fd6);
  border-color: var(--mq-info-border, rgba(10, 108, 255, 0.18));
  background: var(--mq-info-bg, rgba(10, 108, 255, 0.07));
}

.copy-qc-diff-card__chevron-label {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 12px;
  font-weight: 500;
  color: var(--mq-text-tertiary, #59595e);
  white-space: nowrap;
}

.copy-qc-diff-card__chevron {
  transition: transform 180ms cubic-bezier(0.23, 1, 0.32, 1);
}

.copy-qc-diff-card__chevron.is-expanded {
  transform: rotate(180deg);
}

.copy-qc-diff-kpi {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  border-top: 1px solid rgba(15, 23, 42, 0.07);
  background: var(--mq-bg-surface, #ffffff);
}

.copy-qc-diff-kpi__cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px 14px;
  min-width: 0;
}

.copy-qc-diff-kpi__cell + .copy-qc-diff-kpi__cell {
  border-left: 1px solid rgba(15, 23, 42, 0.07);
}

.copy-qc-diff-kpi__label {
  font-size: 11px;
  line-height: 16px;
  font-weight: 500;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-kpi__value-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 8px;
}

.copy-qc-diff-kpi__value {
  font-size: 18px;
  line-height: 24px;
  font-weight: 650;
  letter-spacing: -0.01em;
  color: var(--mq-text-primary, #1d1d1f);
}

.copy-qc-diff-kpi__value.is-danger {
  color: var(--mq-danger-text, #c41c30);
}

.copy-qc-diff-kpi__value.is-brand {
  color: var(--mq-brand-600, #0a6cff);
}

.copy-qc-diff-kpi__value.is-success {
  color: var(--mq-success-text, #147344);
}

.copy-qc-diff-kpi__sub {
  font-size: 12px;
  line-height: 18px;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-baseline-note {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 14px;
  border-top: 1px solid rgba(15, 23, 42, 0.07);
  font-size: 12px;
  line-height: 18px;
  color: var(--mq-text-secondary, #515154);
  background: var(--mq-bg-surface, #ffffff);
}

.copy-qc-diff-baseline-note__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
  background: var(--mq-brand-600, #0a6cff);
}

.copy-qc-diff-baseline-note__dot.is-error {
  background: var(--mq-danger-icon, #ff3b30);
}

.copy-qc-diff-baseline-note__dot.is-loading {
  background: var(--mq-warning-icon, #ff9500);
}

.copy-qc-diff-card__body {
  display: grid;
  gap: 12px;
  padding: 12px 14px 14px;
  border-top: 1px solid rgba(15, 23, 42, 0.07);
  background: var(--mq-bg-surface, #ffffff);
}

.copy-qc-diff-section {
  display: grid;
  gap: 8px;
}

.copy-qc-diff-section__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.copy-qc-diff-section__title {
  font-size: 11px;
  line-height: 16px;
  font-weight: 600;
  letter-spacing: 0.03em;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-section__count {
  font-size: 11px;
  line-height: 16px;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-empty {
  margin: 0;
  padding: 8px 10px;
  border: 1px solid rgba(15, 23, 42, 0.06);
  border-radius: 8px;
  background: #f8fafc;
  font-size: 12px;
  line-height: 18px;
  color: var(--mq-text-secondary, #515154);
}

.copy-qc-diff-receipt-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border: 1px solid rgba(15, 23, 42, 0.07);
  border-radius: 8px;
  overflow: hidden;
  background: #fbfcfe;
}

.copy-qc-diff-receipt-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 7px 10px;
  font-size: 12px;
  line-height: 18px;
}

.copy-qc-diff-receipt-row + .copy-qc-diff-receipt-row {
  border-top: 1px solid rgba(15, 23, 42, 0.06);
}

.copy-qc-diff-receipt-op {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 5px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  font-size: 11px;
  font-weight: 550;
  white-space: nowrap;
}

.copy-qc-diff-receipt-op.is-delete {
  color: var(--mq-danger-text, #c41c30);
  border-color: var(--mq-danger-border, rgba(255, 59, 48, 0.22));
  background: var(--mq-danger-bg, rgba(255, 59, 48, 0.08));
}

.copy-qc-diff-receipt-op.is-update {
  color: var(--mq-warning-text, #9a4a00);
  border-color: var(--mq-warning-border, rgba(255, 149, 0, 0.22));
  background: var(--mq-warning-bg, rgba(255, 149, 0, 0.08));
}

.copy-qc-diff-receipt-op.is-insert {
  color: var(--mq-brand-700, #0a5fd6);
  border-color: var(--mq-info-border, rgba(10, 108, 255, 0.18));
  background: var(--mq-info-bg, rgba(10, 108, 255, 0.07));
}

.copy-qc-diff-receipt-op.is-other {
  color: var(--mq-neutral-text, #4a5468);
  background: var(--mq-neutral-bg, rgba(118, 128, 160, 0.12));
}

.copy-qc-diff-receipt-detail {
  flex: 1;
  min-width: 0;
  color: var(--mq-text-secondary, #515154);
  overflow-wrap: anywhere;
}

.copy-qc-diff-receipt-table {
  font-weight: 600;
  color: var(--mq-text-primary, #1d1d1f);
}

.copy-qc-diff-receipt-title {
  color: var(--mq-text-primary, #1d1d1f);
}

.copy-qc-diff-receipt-fields {
  margin-inline-start: 6px;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-receipt-rows {
  flex: none;
  font-size: 11px;
  color: var(--mq-text-tertiary, #59595e);
  white-space: nowrap;
}

.copy-qc-diff-zero-drift {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  padding: 9px 12px;
  border: 1px solid var(--mq-success-border, rgba(52, 199, 89, 0.24));
  border-radius: 8px;
  background: var(--mq-success-bg, rgba(52, 199, 89, 0.08));
  font-size: 12px;
  line-height: 18px;
  font-weight: 500;
  color: var(--mq-success-text, #147344);
}

.copy-qc-diff-zero-drift__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  background: var(--mq-success-icon, #34c759);
}

.copy-qc-diff-rule-list {
  display: grid;
  border: 1px solid rgba(15, 23, 42, 0.08);
  border-radius: 8px;
  overflow: hidden;
  max-height: 260px;
  overflow-y: auto;
}

.copy-qc-diff-rule-row {
  width: 100%;
  display: grid;
  gap: 4px;
  padding: 9px 12px;
  border: 0;
  border-left: 3px solid transparent;
  background: #ffffff;
  text-align: left;
  color: inherit;
  cursor: pointer;
  transition:
    background-color 140ms cubic-bezier(0.23, 1, 0.32, 1),
    transform 100ms cubic-bezier(0.23, 1, 0.32, 1);
}

.copy-qc-diff-rule-row + .copy-qc-diff-rule-row {
  border-top: 1px solid rgba(15, 23, 42, 0.06);
}

.copy-qc-diff-rule-row.is-newly_failed {
  border-left-color: var(--mq-danger-icon, #ff3b30);
}

.copy-qc-diff-rule-row.is-newly_passed {
  border-left-color: var(--mq-success-icon, #34c759);
}

.copy-qc-diff-rule-row.is-scope_changed {
  border-left-color: var(--mq-warning-icon, #ff9500);
}

.copy-qc-diff-rule-row:hover {
  background: #f5f9ff;
}

.copy-qc-diff-rule-row:active {
  transform: scale(0.995);
}

.copy-qc-diff-rule-row:focus-visible {
  outline: 2px solid var(--mq-brand-600, #0a6cff);
  outline-offset: -2px;
}

.copy-qc-diff-rule-row__top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 12px;
}

.copy-qc-diff-rule-row__identity {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1 1 260px;
}

.copy-qc-diff-direction-tag {
  flex: none;
  font-size: 11px;
  line-height: 16px;
  font-weight: 600;
  white-space: nowrap;
}

.copy-qc-diff-direction-tag.is-newly_failed {
  color: var(--mq-danger-text, #c41c30);
}

.copy-qc-diff-direction-tag.is-newly_passed {
  color: var(--mq-success-text, #147344);
}

.copy-qc-diff-direction-tag.is-scope_changed {
  color: var(--mq-warning-text, #9a4a00);
}

.copy-qc-diff-rule-row__name {
  min-width: 0;
  font-size: 13px;
  line-height: 19px;
  font-weight: 600;
  color: var(--mq-text-primary, #1d1d1f);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.copy-qc-diff-rule-row__id {
  flex: none;
  font-family: var(--mq-font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  color: var(--mq-text-tertiary, #59595e);
}

.copy-qc-diff-rule-row__transition {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex: none;
  white-space: nowrap;
}

.copy-qc-diff-status {
  font-size: 12px;
  line-height: 18px;
  font-weight: 500;
  color: var(--mq-text-secondary, #515154);
}

.copy-qc-diff-status.is-after {
  font-weight: 650;
}

.copy-qc-diff-status.is-danger {
  color: var(--mq-danger-text, #c41c30);
}

.copy-qc-diff-status.is-success {
  color: var(--mq-success-text, #147344);
}

.copy-qc-diff-status.is-warning {
  color: var(--mq-warning-text, #9a4a00);
}

.copy-qc-diff-status.is-neutral {
  color: var(--mq-neutral-text, #4a5468);
}

.copy-qc-diff-arrow {
  color: var(--mq-text-disabled, #9a9da4);
  flex: none;
}

.copy-qc-diff-jump {
  margin-inline-start: 4px;
  color: var(--mq-brand-600, #0a6cff);
  opacity: 0.72;
  transition: transform 140ms cubic-bezier(0.23, 1, 0.32, 1), opacity 140ms ease;
}

.copy-qc-diff-rule-row:hover .copy-qc-diff-jump {
  opacity: 1;
  transform: translate(1px, -1px);
}

.copy-qc-diff-rule-row__finding {
  display: grid;
  gap: 2px;
  font-size: 12px;
  line-height: 18px;
  text-wrap: pretty;
}

.copy-qc-diff-rule-row__after-reason {
  color: var(--mq-text-secondary, #515154);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.copy-qc-diff-rule-row__before-reason {
  color: var(--mq-text-tertiary, #59595e);
  display: -webkit-box;
  -webkit-line-clamp: 1;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

@media (max-width: 760px) {
  .copy-qc-diff-kpi {
    grid-template-columns: minmax(0, 1fr);
  }

  .copy-qc-diff-kpi__cell + .copy-qc-diff-kpi__cell {
    border-left: 0;
    border-top: 1px solid rgba(15, 23, 42, 0.07);
  }
}

@media (prefers-reduced-motion: reduce) {
  .copy-qc-diff-card__chevron,
  .copy-qc-diff-rule-row,
  .copy-qc-diff-jump {
    transition: none;
  }

  .copy-qc-diff-rule-row:active,
  .copy-qc-diff-rule-row:hover .copy-qc-diff-jump {
    transform: none;
  }
}
</style>
