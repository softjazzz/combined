<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { MdtBlock, MdtComparison, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import { mdtIssueLabels, type mdtSections } from './MdtMaterialBody.vue'

type RiskFilter = 'all' | 'hard' | 'verify' | 'routine'

const props = defineProps<{
  draft: MdtDraft
  sections: ReturnType<typeof mdtSections>
  activeBlockId?: string
  signReason: string
  canCompare: boolean
  comparison?: { loading?: boolean; error?: string; data?: MdtComparison }
}>()
const emit = defineEmits<{
  locate: [section: string, blockId?: string]
  compare: [open: boolean]
}>()
const queue = ref<HTMLElement>()
const filter = ref<RiskFilter>('all')
const stats = computed(() => props.draft.stats_json)
const gaps = computed(() => props.draft.content_json.gaps)

function classifyRisk(block: MdtBlock, isAlert = false): Exclude<RiskFilter, 'all'> {
  if (
    isAlert ||
    block.review_status === 'hard_conflict' ||
    block.verification_issues?.includes('directive_unverified')
  ) {
    return 'hard'
  }
  if (
    block.review_status === 'evidence_stale' ||
    block.verification_issues?.some(
      (code) => code === 'citation_unverified' || code === 'number_unverified',
    )
  ) {
    return 'verify'
  }
  return 'routine'
}

const items = computed(() => {
  const list = props.sections.flatMap((section) =>
    section.blocks
      .filter((block) => block.verification_issues?.length)
      .map((block) => ({
        section: section.id,
        block,
        risk: classifyRisk(block, false),
        label: block.verification_issues.map((key) => mdtIssueLabels[key] || '待确认').join(' · '),
      })),
  )
  for (const block of props.draft.content_json.data_alerts) {
    if (block.is_error && !block.acknowledged) {
      list.push({ section: '3a', block, risk: 'hard', label: '未阅 · 疑为记录错误' })
    }
  }
  return list
})

const riskCounts = computed(() => ({
  all: items.value.length,
  hard: items.value.filter((i) => i.risk === 'hard').length,
  verify: items.value.filter((i) => i.risk === 'verify').length,
  routine: items.value.filter((i) => i.risk === 'routine').length,
}))

const filterTabs = computed(() => [
  { key: 'all' as const, label: '全部', count: riskCounts.value.all },
  { key: 'hard' as const, label: '冲突异常', count: riskCounts.value.hard },
  { key: 'verify' as const, label: '证据待核', count: riskCounts.value.verify },
  { key: 'routine' as const, label: '常规待审', count: riskCounts.value.routine },
])

const visibleItems = computed(() =>
  filter.value === 'all' ? items.value : items.value.filter((item) => item.risk === filter.value),
)

watch(
  () => props.draft.material_id,
  () => {
    filter.value = 'all'
  },
)

let origin: HTMLElement | undefined
function locate(event: MouseEvent, section: string, blockId?: string) {
  origin = event.currentTarget as HTMLElement
  emit('locate', section, blockId)
}
function locateNext() {
  const list = visibleItems.value
  if (!list.length) return
  const currentIdx = props.activeBlockId
    ? list.findIndex((item) => item.block.block_id === props.activeBlockId)
    : -1
  const next = list[(currentIdx + 1) % list.length]
  emit('locate', next.section, next.block.block_id)
}
function prioritizeRisk(risk: Exclude<RiskFilter, 'all'>) {
  filter.value = risk
  const first = items.value.find((item) => item.risk === risk)
  if (first) emit('locate', first.section, first.block.block_id)
}
function focusQueue() {
  const target = origin?.isConnected ? origin : queue.value
  target?.focus({ preventScroll: true })
  target?.scrollIntoView?.({ block: 'nearest' })
}
defineExpose({ focusQueue })
</script>

<template>
  <aside
    aria-label="审核栏"
    class="review-panel"
  >
    <section
      ref="queue"
      class="mq-card panel-card panel-progress"
      tabindex="-1"
      aria-label="核查清单"
    >
      <div class="panel-head">
        <h2>审核进度</h2>
        <button
          v-if="visibleItems.length"
          type="button"
          class="panel-next-btn"
          data-testid="mdt-locate-next"
          @click="locateNext"
        >
          下一项 ›
        </button>
      </div>
      <progress
        v-if="stats.total_blocks"
        :value="stats.total_blocks - stats.pending_count"
        :max="stats.total_blocks"
        aria-label="无需待确认的句数"
      />
      <div
        class="review-figures"
        aria-live="polite"
      >
        <span :class="{ attention: stats.pending_count }">待确认 {{ stats.pending_count }}／{{ stats.total_blocks }} 句</span>
        <span :class="{ 'attention--danger': stats.unread_alerts }">未阅异常 {{ stats.unread_alerts }} 项</span>
      </div>
      <div
        v-if="items.length"
        class="risk-breakdown"
      >
        <button
          v-if="riskCounts.hard"
          type="button"
          class="risk-pill risk-pill--hard"
          data-testid="mdt-risk-jump-hard"
          title="筛选并优先定位冲突/异常项"
          @click="prioritizeRisk('hard')"
        >
          冲突/异常 {{ riskCounts.hard }}
        </button>
        <button
          v-if="riskCounts.verify"
          type="button"
          class="risk-pill risk-pill--verify"
          data-testid="mdt-risk-jump-verify"
          title="筛选并定位证据待核项"
          @click="prioritizeRisk('verify')"
        >
          证据待核 {{ riskCounts.verify }}
        </button>
        <button
          v-if="riskCounts.routine"
          type="button"
          class="risk-pill risk-pill--routine"
          data-testid="mdt-risk-jump-routine"
          title="筛选常规待审项"
          @click="prioritizeRisk('routine')"
        >
          常规待审 {{ riskCounts.routine }}
        </button>
      </div>
      <p v-if="draft.first_signed_at">
        首签 · {{ formatPaddedQcTaskDateTime(draft.first_signed_at) }}
      </p>
      <p v-if="draft.reviewed_at">
        已审核 · {{ formatPaddedQcTaskDateTime(draft.reviewed_at) }}
      </p>
      <p>{{ signReason || '请核对本版材料后签署。' }}</p>
      <p v-if="draft.pending_director && !draft.history_only">
        首签后正文已锁定，须由另一位获授权科主任复签。
      </p>
    </section>
    <section
      v-if="items.length"
      class="mq-card panel-card panel-queue-card"
    >
      <div class="panel-head">
        <h2>核查清单</h2>
        <span class="panel-count">{{ visibleItems.length }} 项</span>
      </div>
      <div
        class="filter-tabs"
        role="tablist"
        aria-label="按风险筛选核查项"
      >
        <button
          v-for="tab in filterTabs"
          :key="tab.key"
          type="button"
          role="tab"
          class="filter-tab"
          :class="{ 'is-active': filter === tab.key }"
          :aria-selected="filter === tab.key"
          :disabled="tab.key !== 'all' && tab.count === 0"
          @click="filter = tab.key"
        >
          {{ tab.label }}<span>{{ tab.count }}</span>
        </button>
      </div>
      <div class="queue-list">
        <button
          v-for="(item, index) in visibleItems"
          :key="item.block.block_id + index"
          type="button"
          class="review-row"
          :class="[`review-row--${item.risk}`, { 'is-active': activeBlockId === item.block.block_id }]"
          data-testid="mdt-review-item"
          @click="locate($event, item.section, item.block.block_id)"
        >
          <span class="review-figures">
            <strong :class="`risk-label--${item.risk}`">{{ item.label }}</strong>
            <span class="section-tag">第 {{ item.section }} 节</span>
          </span>
          <span class="excerpt">{{ item.block.text }}</span>
        </button>
        <p
          v-if="!visibleItems.length"
          class="queue-empty"
        >
          当前筛选下暂无待核查项。
        </p>
      </div>
    </section>
    <section
      v-if="canCompare"
      class="mq-card panel-card"
    >
      <button
        type="button"
        class="compare-toggle"
        :aria-expanded="!!comparison"
        @click="emit('compare', !comparison)"
      >
        实际会诊意见
      </button>
      <template v-if="comparison">
        <p>当前会诊记录，仅供回放对照，不进入正文或导出。</p>
        <p
          v-if="comparison.loading"
          role="status"
        >
          正在读取会诊意见…
        </p>
        <p
          v-else-if="comparison.error"
          role="alert"
        >
          {{ comparison.error }}<button
            class="mq-btn"
            @click="emit('compare', true)"
          >
            重试
          </button>
        </p>
        <template v-else-if="comparison.data?.text">
          <p>
            {{ comparison.data.source }} · {{ formatPaddedQcTaskDateTime(comparison.data.time) }}
          </p>
          <div class="opinion">
            {{ comparison.data.text }}
          </div>
        </template>
        <p v-else>
          未找到可独立对照的会诊意见。
        </p>
      </template>
    </section>
    <section
      v-if="gaps.qc.length || gaps.department_checklist.length"
      class="mq-card panel-card"
    >
      <h2>资料缺口</h2>
      <p v-if="gaps.qc.length">
        质控缺口 · {{ gaps.qc.length }} 项
      </p>
      <p v-if="gaps.department_checklist.length">
        科室清单未见 · {{ gaps.department_checklist.length }} 项
      </p>
      <button
        type="button"
        class="gap-link"
        @click="locate($event, '9')"
      >
        查看第 9 节
      </button>
    </section>
  </aside>
</template>
<style scoped src="../styles/mdt-review-panel.css"></style>
