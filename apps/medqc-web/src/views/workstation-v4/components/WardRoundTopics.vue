<template>
  <section
    aria-label="查房问题清单"
    class="topics"
  >
    <div class="heading">
      <h3>本次核对</h3>
      <span>{{ review.specialty }}方向 · {{ review.basis }} · {{ review.stage }}</span>
    </div>
    <div
      v-if="review.availability"
      class="hint"
      aria-label="可用资料"
    >
      近期可展示 · 检验检查 {{ review.availability.reports }} 项 · 文书 {{ review.availability.notes }} 条
      · 医嘱 {{ review.availability.orders }} 条 · 计划 {{ review.availability.plans }} 项
      · 较早资料 {{ review.availability.history }} 条
      <p v-if="!review.availability.reports && !review.availability.notes">
        近期未取得可展示的报告或文书。医嘱、计划和既往记录不能确认当前情况。
      </p>
    </div>
    <div
      v-if="review.topics.length"
      class="choices"
      role="group"
      aria-label="选择核对主题"
    >
      <button
        v-for="(topic, i) in review.topics"
        :key="topic.name"
        type="button"
        class="mq-btn"
        :aria-pressed="index === i"
        @click="index = i"
      >
        {{ topic.name }}
        <small :class="topic.state">{{ states[topic.state] }}</small>
      </button>
    </div>
    <div
      v-if="active"
      aria-live="polite"
    >
      <p
        v-if="active.state === 'pending'"
        class="hint"
      >
        请核实{{ active.name }}的最新情况。未匹配到直接结果，不能据此判断未执行。
      </p>
      <p
        v-if="active.state === 'history'"
        class="hint"
      >
        只有历史描述，请在床旁确认当前状态。
      </p>
      <div
        v-for="row in lines"
        :key="row.label"
        class="line"
      >
        <strong>{{ row.label }}</strong>
        <div>
          {{ row.item.text }}
          <span v-if="row.item.flag"> · 原标识 {{ row.item.flag }}</span>
          <span v-if="row.item.previous"> · 前值 {{ row.item.previous }} {{ row.item.unit }}</span>
          <p
            v-if="row.item.state"
            class="hint"
          >
            {{ row.item.state }}
          </p>
          <RoundSources
            :fact="row.item"
            @open="emit('open', $event)"
          />
        </div>
      </div>
      <small
        v-if="active.order"
        class="hint"
      >同主题医嘱仅作核对线索，不能证明计划已执行。</small>
    </div>
    <div
      v-if="review.continuing?.length"
      class="checks"
      aria-label="持续关注"
    >
      <div class="heading">
        <h3>持续关注</h3>
        <span>来自较早记录，需核对当前状态</span>
      </div>
      <details
        v-for="item in review.continuing"
        :key="item.name"
      >
        <summary>
          {{ item.name }} · {{ item.progress ? '有后续线索' : '未匹配到后续线索' }}
        </summary>
        <p>较早记录 · {{ item.origin.text }}</p>
        <RoundSources
          :fact="item.origin"
          @open="emit('open', $event)"
        />
        <template v-if="item.progress">
          <p>后续提及 · {{ item.progress.text }}</p>
          <RoundSources
            :fact="item.progress"
            @open="emit('open', $event)"
          />
          <small class="hint">请核实两条记录是否相关及实际处理情况。</small>
        </template>
      </details>
    </div>
    <div
      v-if="review.checks?.length"
      class="checks"
      aria-label="床旁追问"
    >
      <div class="heading">
        <h3>床旁追问</h3>
        <span>供查房时核实，不代表已发生</span>
      </div>
      <ul>
        <li
          v-for="check in review.checks"
          :key="check.name"
          class="line"
        >
          <span class="hint">{{ check.reason }}</span>
          <div>
            {{ check.question }}
            <details v-if="check.reference">
              <summary>查看依据</summary>
              <p>{{ check.reference.text }}</p>
              <RoundSources
                :fact="check.reference"
                @open="emit('open', $event)"
              />
            </details>
          </div>
        </li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { RoundReview, RoundTopic } from '@/services/ward-round-service'
import RoundSources from './WardRoundSources.vue'

const props = defineProps<{ review: RoundReview }>()
const emit = defineEmits<{ open: [documentId: string] }>()
const states: Record<RoundTopic['state'], string> = {
  current: '已有证据',
  history: '历史背景',
  pending: '待核实',
}
const index = ref(0)
const active = computed(() => props.review.topics[index.value])
const lines = computed(() => {
  const t = active.value
  if (!t) return []
  const rows = [
    { label: '窗口内证据', item: t.evidence },
    { label: '先前记录', item: t.history },
    { label: '计划与进展', item: t.plan },
    { label: '相关医嘱', item: t.order },
  ]
  return rows.flatMap(({ label, item }) => item ? [{ label, item }] : [])
})
</script>

<style scoped>
.topics {
  margin-top: 16px;
  padding-block: 14px;
  border-block: 1px solid var(--mq-border);
}
.heading,
.choices {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.heading h3 {
  font-size: 16px;
  margin: 0;
}
.heading span,
.hint,
.history {
  color: var(--mq-text-secondary);
  font-size: 13px;
}
.choices {
  margin-block: 12px;
}
.choices button {
  white-space: normal;
  min-height: 34px;
  height: auto;
  gap: 6px;
}
.choices button[aria-pressed='true'] {
  color: var(--mq-brand-700);
  border-color: var(--mq-brand-600);
  background: var(--mq-bg-subtle);
}
.pending {
  color: var(--mq-warning-text);
}
.current {
  color: var(--mq-brand-700);
}
.checks {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--mq-border);
}
.checks details {
  margin-block: 6px;
  overflow-wrap: anywhere;
}
.checks summary {
  color: var(--mq-brand-700);
  cursor: pointer;
}
.checks p {
  margin: 6px 0;
}
.checks .line details {
  font-size: 13px;
}
.checks ul,
.checks .hint {
  margin: 0;
  padding: 0;
}
.checks .line {
  line-height: 1.6;
}
.line {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr);
  margin-top: 10px;
  gap: 6px;
}
.hint {
  margin: 6px 0;
}
@media (max-width: 520px) {
  .line {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
