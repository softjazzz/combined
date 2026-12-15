<script setup lang="ts">
import { computed, ref } from 'vue'
import type { MdtComparison, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import { mdtIssueLabels, type mdtSections } from './MdtMaterialBody.vue'

const props = defineProps<{
  draft: MdtDraft
  sections: ReturnType<typeof mdtSections>
  signReason: string
  canCompare: boolean
  comparison?: { loading?: boolean; error?: string; data?: MdtComparison }
}>()
const emit = defineEmits<{
  locate: [section: string, blockId?: string]
  compare: [open: boolean]
}>()
const queue = ref<HTMLElement>()
const stats = computed(() => props.draft.stats_json)
const gaps = computed(() => props.draft.content_json.gaps)
const items = computed(() => {
  const list = props.sections.flatMap((section) =>
    section.blocks
      .filter((block) => block.verification_issues?.length)
      .map((block) => ({
        section: section.id,
        block,
        label: block.verification_issues.map((key) => mdtIssueLabels[key] || '待确认').join(' · '),
      })),
  )
  for (const block of props.draft.content_json.data_alerts) {
    if (block.is_error && !block.acknowledged)
      list.push({ section: '3a', block, label: '未阅 · 疑为记录错误' })
  }
  return list
})
let origin: HTMLElement | undefined
function locate(event: MouseEvent, section: string, blockId?: string) {
  origin = event.currentTarget as HTMLElement
  emit('locate', section, blockId)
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
      class="mq-card panel-card"
      tabindex="-1"
      aria-label="核查清单"
    >
      <h2>审核进度</h2>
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
        <span :class="{ attention: stats.unread_alerts }">未阅异常 {{ stats.unread_alerts }} 项</span>
      </div>
      <p v-if="draft.first_signed_at">
        首签 · {{ formatPaddedQcTaskDateTime(draft.first_signed_at) }}
      </p>
      <p v-if="draft.reviewed_at">
        已审核 · {{ formatPaddedQcTaskDateTime(draft.reviewed_at) }}
      </p>
      <p>{{ signReason || '请核对本版材料后签署。' }}</p>
      <p v-if="draft.pending_director">
        首签后正文已锁定，须由另一位获授权科主任复签。
      </p>
      <p v-if="draft.status === 'draft'">
        审核通过前禁止复制与导出。
      </p>
      <p v-else-if="draft.status === 'archived'">
        已归档，禁止复制与导出。
      </p>
      <p v-else>
        本阶段暂不开放复制与导出。
      </p>
    </section>
    <section
      v-if="items.length"
      class="mq-card panel-card"
    >
      <h2>核查清单</h2>
      <button
        v-for="(item, index) in items"
        :key="item.block.block_id + index"
        type="button"
        class="review-row"
        data-testid="mdt-review-item"
        @click="locate($event, item.section, item.block.block_id)"
      >
        <span class="review-figures"><strong class="attention">{{ item.label }}</strong><span>第 {{ item.section }} 节</span></span>
        <span class="excerpt">{{ item.block.text }}</span>
      </button>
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
