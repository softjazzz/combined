<template>
  <section class="discharge-course-basis" data-testid="discharge-course-basis-block">
    <header class="discharge-basis-header">
      <div class="discharge-basis-heading">
        <h4>诊疗经过核对依据</h4>
        <p>逐项核对出院记录三要素，并对照住院期间重要事件</p>
      </div>
      <p
        v-if="summaryParts.length"
        class="discharge-basis-counts"
        aria-label="出院诊疗经过核对统计"
      >
        <template v-for="(part, idx) in summaryParts" :key="part.label">
          <span v-if="idx > 0" class="discharge-counts-sep" aria-hidden="true">，</span>
          <span>
            {{ part.label }}
            <strong>{{ part.count }}</strong>
            项
          </span>
        </template>
      </p>
    </header>

    <section
      v-if="presentation.checkRows.length"
      class="discharge-basis-section"
      :aria-labelledby="checksTitleId"
    >
      <h5 :id="checksTitleId">出院记录三要素</h5>
      <ol class="discharge-basis-list">
        <li
          v-for="(row, index) in presentation.checkRows"
          :key="row.key"
          class="discharge-basis-row"
          data-testid="discharge-course-check-row"
        >
          <span class="discharge-basis-index" aria-hidden="true">
            {{ index + 1 }}
          </span>
          <div class="discharge-basis-content">
            <div class="discharge-item-head">
              <div class="discharge-item-title-group">
                <strong class="discharge-item-title">{{ row.label }}</strong>
                <span v-if="row.multiDoc" class="discharge-item-meta">
                  第{{ row.documentIndex }}份出院记录
                </span>
              </div>
              <span
                class="mq-status discharge-item-status"
                :class="{
                  'mq-status--danger': row.state === 'missing',
                  'mq-status--warning': row.state === 'uncertain',
                  'mq-status--success': row.state === 'present',
                }"
              >
                {{ row.statusLabel }}
              </span>
            </div>
            <p v-if="row.basis" class="discharge-item-basis">
              {{ row.basis }}
            </p>
            <div v-if="row.excerpt" class="discharge-item-excerpt mq-soft">
              <span class="discharge-excerpt-label">原文摘录</span>
              <p>{{ row.excerpt }}</p>
            </div>
          </div>
        </li>
      </ol>
    </section>

    <section
      v-if="attentionEventRows.length"
      class="discharge-basis-section"
      :aria-labelledby="attentionEventsTitleId"
    >
      <h5 :id="attentionEventsTitleId">需补充的重要住院事件</h5>
      <ol class="discharge-basis-list">
        <li
          v-for="(ev, index) in attentionEventRows"
          :key="ev.key"
          class="discharge-basis-row"
          data-testid="discharge-course-event-row"
        >
          <span class="discharge-basis-index" aria-hidden="true">
            {{ index + 1 }}
          </span>
          <div class="discharge-basis-content">
            <div class="discharge-item-head">
              <strong class="discharge-item-title">{{ ev.sourceLabel }}</strong>
              <span
                class="mq-status discharge-item-status"
                :class="{
                  'mq-status--danger': ev.state === 'missing',
                  'mq-status--warning': ev.state === 'uncertain',
                }"
              >
                {{ ev.statusLabel }}
              </span>
            </div>
            <p v-if="ev.excerpt" class="discharge-item-basis">
              {{ ev.excerpt }}
            </p>
          </div>
        </li>
      </ol>
    </section>

    <section
      v-if="mentionedEventRows.length"
      class="discharge-mentioned-events mq-soft"
      :aria-labelledby="mentionedEventsTitleId"
    >
      <div class="discharge-mentioned-head">
        <h5 :id="mentionedEventsTitleId">
          {{ attentionEventRows.length ? '已提及的重要住院事件' : '重要住院事件对照' }}
        </h5>
        <span>共 {{ mentionedEventRows.length }} 项</span>
      </div>
      <div
        v-for="ev in mentionedEventRows"
        :key="ev.key"
        class="discharge-mentioned-row"
        data-testid="discharge-course-event-row"
      >
        <div class="discharge-item-head">
          <strong class="discharge-item-title">{{ ev.sourceLabel }}</strong>
          <span class="mq-status mq-status--success discharge-item-status">
            {{ ev.statusLabel }}
          </span>
        </div>
        <p v-if="ev.excerpt" class="discharge-mentioned-excerpt">
          {{ ev.excerpt }}
        </p>
      </div>
    </section>
  </section>
</template>

<script lang="ts">
let dischargeBasisInstanceSeed = 0
</script>

<script setup lang="ts">
import { computed } from 'vue'
import type { DischargeCoursePresentation } from './single-record-result-model'

const props = defineProps<{
  presentation: DischargeCoursePresentation
}>()

const instanceId = ++dischargeBasisInstanceSeed
const checksTitleId = `discharge-checks-title-${instanceId}`
const attentionEventsTitleId = `discharge-attention-events-title-${instanceId}`
const mentionedEventsTitleId = `discharge-mentioned-events-title-${instanceId}`

const summaryParts = computed(() => {
  const parts: Array<{ label: string; count: number }> = []
  if (props.presentation.missingCount > 0) {
    parts.push({ label: '缺失', count: props.presentation.missingCount })
  }
  if (props.presentation.uncertainCount > 0) {
    parts.push({ label: '待复核', count: props.presentation.uncertainCount })
  }
  if (props.presentation.presentCount > 0) {
    parts.push({ label: '已记录', count: props.presentation.presentCount })
  }
  if (props.presentation.omittedEventCount > 0) {
    parts.push({ label: '遗漏事件', count: props.presentation.omittedEventCount })
  }
  return parts
})

const attentionEventRows = computed(() =>
  props.presentation.eventRows.filter((ev) => ev.state !== 'present'),
)

const mentionedEventRows = computed(() =>
  props.presentation.eventRows.filter((ev) => ev.state === 'present'),
)
</script>

<style scoped>
.discharge-course-basis {
  margin: 0 var(--mq-space-4) var(--mq-space-3);
  padding: var(--mq-space-4) 0 var(--mq-space-2);
  border-top: 1px solid var(--mq-border);
}

.discharge-basis-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--mq-space-2) var(--mq-space-4);
  margin-bottom: var(--mq-space-4);
}

.discharge-basis-heading h4,
.discharge-basis-heading p,
.discharge-basis-counts,
.discharge-basis-section h5,
.discharge-mentioned-events h5,
.discharge-item-basis,
.discharge-item-excerpt p,
.discharge-mentioned-excerpt {
  margin: 0;
}

.discharge-basis-heading h4 {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  font-weight: 600;
  line-height: 20px;
}

.discharge-basis-heading p {
  margin-top: 2px;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 18px;
}

.discharge-basis-counts {
  flex-shrink: 0;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 20px;
  white-space: nowrap;
}

.discharge-basis-counts strong {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-13);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.discharge-counts-sep {
  color: var(--mq-text-tertiary);
}

.discharge-basis-section + .discharge-basis-section {
  margin-top: var(--mq-space-4);
}

.discharge-basis-section h5,
.discharge-mentioned-events h5 {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  font-weight: 600;
  line-height: 18px;
}

.discharge-basis-list {
  margin: var(--mq-space-2) 0 0;
  padding: 0;
  list-style: none;
}

.discharge-basis-row {
  display: grid;
  grid-template-columns: 24px minmax(0, 1fr);
  gap: var(--mq-space-3);
  padding: var(--mq-space-3) 0;
  border-bottom: 1px solid var(--mq-border);
}

.discharge-basis-row:last-child {
  border-bottom: 0;
}

.discharge-basis-index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--mq-bg-muted);
  color: var(--mq-text-secondary);
  font-family: var(--mq-font-mono);
  font-size: var(--mq-font-12);
  font-weight: 600;
  line-height: 1;
}

.discharge-basis-content {
  min-width: 0;
}

.discharge-item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--mq-space-3);
}

.discharge-item-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--mq-space-2);
  min-width: 0;
}

.discharge-item-title {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-13);
  font-weight: 600;
  line-height: 20px;
}

.discharge-item-meta {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 18px;
}

.discharge-item-status {
  flex-shrink: 0;
}

.discharge-item-basis {
  margin-top: var(--mq-space-1) !important;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  line-height: 20px;
  overflow-wrap: anywhere;
}

.discharge-item-excerpt {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: baseline;
  gap: var(--mq-space-2);
  margin-top: var(--mq-space-2);
  padding: var(--mq-space-2) var(--mq-space-3);
  border-radius: var(--mq-radius-control);
}

.discharge-excerpt-label {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  font-weight: 600;
  line-height: 18px;
  white-space: nowrap;
}

.discharge-item-excerpt p {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  line-height: 18px;
  overflow-wrap: anywhere;
}

.discharge-mentioned-events {
  margin-top: var(--mq-space-3);
  padding: var(--mq-space-3) var(--mq-space-4);
}

.discharge-mentioned-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--mq-space-3);
}

.discharge-mentioned-head span {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}

.discharge-mentioned-row {
  margin-top: var(--mq-space-3);
  padding-top: var(--mq-space-3);
  border-top: 1px solid var(--mq-border);
}

.discharge-mentioned-excerpt {
  margin-top: var(--mq-space-1) !important;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  line-height: 18px;
  overflow-wrap: anywhere;
}
</style>
