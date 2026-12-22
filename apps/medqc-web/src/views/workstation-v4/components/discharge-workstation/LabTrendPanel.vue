<template>
  <section
    class="lab-trends"
    aria-label="检验趋势分析"
    data-testid="lab-trend-panel"
  >
    <div class="lab-trends__head">
      <div class="lab-trends__title">
        <h3>检验趋势</h3>
        <span
          v-if="trends"
          class="muted-note"
          data-testid="lab-trend-counts"
        >
          共 {{ trends.total_count }} 项 · 异常序列 {{ trends.abnormal_count }} 项
        </span>
      </div>
      <div class="lab-trends__controls">
        <Checkbox
          :checked="onlyAbnormal"
          data-testid="lab-only-abnormal-toggle"
          @change="emit('update:onlyAbnormal', !onlyAbnormal)"
        >
          只看异常
        </Checkbox>
        <Button
          size="small"
          :loading="loading"
          data-testid="lab-trend-refresh-btn"
          @click="emit('refresh')"
        >
          刷新趋势
        </Button>
      </div>
    </div>

    <div
      v-if="trends?.unmerged_notes?.length"
      class="lab-unmerged mq-soft"
      data-testid="lab-unmerged-notes"
    >
      <strong>异单位 / 异标本未合并提示：</strong>
      <p
        v-for="(note, idx) in trends.unmerged_notes"
        :key="idx"
      >
        {{ note }}
      </p>
    </div>

    <div
      v-if="loading && !trends"
      class="lab-empty"
    >
      <Spin />
      <span>正在归一化检验项目并计算趋势…</span>
    </div>

    <p
      v-else-if="!visibleItems.length"
      class="muted-note"
      data-testid="lab-trend-empty"
    >
      {{ onlyAbnormal ? '当前无异常检验趋势序列。' : '当前病历暂无可计算的检验趋势序列。' }}
    </p>

    <div
      v-else
      class="lab-list"
    >
      <div
        v-for="item in visibleItems"
        :key="item.trend_key"
        class="lab-card mq-inset"
        data-testid="lab-trend-item"
        :data-trend-key="item.trend_key"
      >
        <div class="lab-card__head">
          <div class="lab-card__name">
            <strong>{{ item.canonical_name }}</strong>
            <span
              v-if="item.specimen"
              class="lab-meta-chip"
            >{{ item.specimen }}</span>
            <span
              v-if="item.unit"
              class="lab-meta-chip"
            >{{ item.unit }}</span>
            <span class="lab-meta-chip">{{ item.point_count }} 次</span>
          </div>
          <span
            :class="['mq-status', directionStatusClass(item.clinical_direction)]"
            data-testid="lab-clinical-direction"
          >
            {{ item.clinical_direction }}
          </span>
        </div>

        <!-- 三层严格分开展示：数值变化 / 参考区间状态变化 / 临床方向 -->
        <dl class="lab-layers">
          <div class="lab-layer">
            <dt>数值变化</dt>
            <dd data-testid="lab-numeric-change">{{ item.numeric_change }}</dd>
          </div>
          <div class="lab-layer">
            <dt>参考区间状态</dt>
            <dd data-testid="lab-reference-shift">{{ item.reference_shift }}</dd>
          </div>
          <div class="lab-layer">
            <dt>临床方向</dt>
            <dd data-testid="lab-clinical-direction-text">{{ item.clinical_direction }}</dd>
          </div>
        </dl>

        <div
          v-if="item.warnings?.length"
          class="lab-warnings"
          data-testid="lab-item-warnings"
        >
          <p
            v-for="(w, idx) in item.warnings"
            :key="idx"
          >
            {{ w }}
          </p>
        </div>

        <details
          v-if="item.points?.length"
          class="lab-points-fold"
        >
          <summary>查看原始检验明细（{{ item.points.length }} 条）</summary>
          <div class="lab-points-list">
            <div
              v-for="(pt, idx) in item.points"
              :key="idx"
              class="lab-point-row"
            >
              <span class="lab-point-time">{{ pt.time }}</span>
              <strong class="lab-point-val">{{ pt.value_raw }} {{ pt.unit }}</strong>
              <span
                v-if="pt.abnormal_indicator"
                class="lab-point-flag"
              >[{{ pt.abnormal_indicator }}]</span>
              <span
                v-if="pt.reference_range"
                class="lab-point-ref"
              >参考 {{ pt.reference_range }}</span>
              <button
                v-if="pt.document_id"
                type="button"
                class="link-btn"
                @click="emit('open-document', { documentId: pt.document_id })"
              >
                原文
              </button>
            </div>
          </div>
        </details>

        <div
          v-if="canInsert"
          class="lab-card__actions"
        >
          <Button
            size="small"
            data-testid="insert-trend-course"
            @click="emit('insert-trend', { item, target: 'course' })"
          >
            插入诊疗经过
          </Button>
          <Button
            size="small"
            data-testid="insert-trend-condition"
            @click="emit('insert-trend', { item, target: 'condition' })"
          >
            插入出院情况
          </Button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { Button, Checkbox, Spin } from 'ant-design-vue'
import type { LabTrendItem, LabTrendsResult } from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    trends?: LabTrendsResult | null
    loading?: boolean
    onlyAbnormal?: boolean
    canInsert?: boolean
  }>(),
  {
    trends: null,
    loading: false,
    onlyAbnormal: false,
    canInsert: false,
  },
)

const emit = defineEmits<{
  'update:onlyAbnormal': [value: boolean]
  refresh: []
  'insert-trend': [payload: { item: LabTrendItem; target: 'course' | 'condition' }]
  'open-document': [payload: { documentId: string; documentType?: string }]
}>()

const visibleItems = computed(() => {
  const all = props.trends?.items ?? []
  return props.onlyAbnormal ? all.filter((item) => item.is_abnormal_series) : all
})

function directionStatusClass(direction: string) {
  if (direction === '回升至正常' || direction === '下降至正常' || direction === '改善') {
    return 'mq-status--success'
  }
  if (direction === '加重' || direction === '新发异常') {
    return 'mq-status--danger'
  }
  if (direction === '持续异常') {
    return 'mq-status--warning'
  }
  return 'mq-status--info'
}
</script>

<style scoped>
.lab-trends {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.lab-trends__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}
.lab-trends__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.lab-trends__title h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}
.lab-trends__controls {
  display: flex;
  align-items: center;
  gap: 8px;
}
.muted-note {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}
.lab-unmerged {
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
}
.lab-unmerged p {
  margin: 3px 0 0;
}
.lab-empty {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 18px 8px;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
}
.lab-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.lab-card {
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.lab-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
}
.lab-card__name {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: var(--mq-font-13);
}
.lab-meta-chip {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--mq-bg-muted);
  color: var(--mq-text-secondary);
}
.lab-layers {
  margin: 0;
  display: grid;
  grid-template-columns: 1fr;
  gap: 4px;
  padding: 6px 8px;
  border-radius: 8px;
  background: var(--mq-bg-subtle);
}
.lab-layer {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
  gap: 6px;
  font-size: var(--mq-font-12);
}
.lab-layer dt {
  color: var(--mq-text-tertiary);
  font-weight: 500;
}
.lab-layer dd {
  margin: 0;
  color: var(--mq-text-primary);
  font-family: var(--mq-font-mono);
}
.lab-warnings {
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
}
.lab-warnings p {
  margin: 2px 0;
}
.lab-points-fold {
  font-size: var(--mq-font-12);
}
.lab-points-fold summary {
  cursor: pointer;
  color: var(--mq-brand-600);
}
.lab-points-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 6px;
}
.lab-point-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 11px;
  color: var(--mq-text-secondary);
}
.lab-point-time,
.lab-point-val {
  font-family: var(--mq-font-mono);
}
.lab-point-flag {
  color: var(--mq-danger-text);
  font-weight: 600;
}
.lab-point-ref {
  color: var(--mq-text-tertiary);
}
.lab-card__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.link-btn {
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: 11px;
  cursor: pointer;
  padding: 0 2px;
}
</style>
