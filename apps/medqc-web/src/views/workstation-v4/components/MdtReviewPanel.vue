<script setup lang="ts">
import { computed, ref } from 'vue'
import type { MdtComparison, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import type { RawPanelKey, mdtSections } from './MdtMaterialBody.vue'

const props = defineProps<{
  draft: MdtDraft
  sections: ReturnType<typeof mdtSections>
  activeBlockId?: string
  signReason: string
  canCompare: boolean
  comparison?: { loading?: boolean; error?: string; data?: MdtComparison }
}>()
const emit = defineEmits<{
  locate: [section: string, blockId?: string, rawPanel?: RawPanelKey]
  compare: [open: boolean]
}>()
const panelRoot = ref<HTMLElement>()
const content = computed(() => props.draft.content_json)
const gaps = computed(() => content.value.gaps || { qc: [], department_checklist: [] })

const rawShortcuts = computed(() => {
  const c = content.value
  const avail = c.source_availability || {}
  return [
    {
      section: '1',
      label: '原始诊断记录',
      count: `${(c.raw_diagnoses || []).length || (c.diagnoses || []).length} 条`,
      rawPanel: undefined as RawPanelKey | undefined,
    },
    {
      section: '5',
      label: '检验结果与趋势',
      count: avail.lab === 'missing' ? '未接入' : `${(c.labs || []).length} 条`,
      rawPanel: 'labs' as RawPanelKey,
    },
    {
      section: '5',
      label: '影像与病理报告',
      count: avail.exam === 'missing' ? '未接入' : `${(c.exams || []).length} 份`,
      rawPanel: 'exams' as RawPanelKey,
    },
    {
      section: '5',
      label: '手术与操作记录',
      count: `${(c.surgeries || []).length} 份`,
      rawPanel: 'surgeries' as RawPanelKey,
    },
    {
      section: '5',
      label: '长期用药医嘱',
      count:
        avail.drug_order === 'missing'
          ? '未接入'
          : `在用 ${(c.orders || []).length} · 已停 ${(c.stopped_orders || []).length}`,
      rawPanel: 'orders' as RawPanelKey,
    },
    {
      section: '5',
      label: '既往会诊记录',
      count: `${(c.raw_consultations || []).length || (c.prior_consults || []).length} 条`,
      rawPanel: 'consults' as RawPanelKey,
    },
  ]
})

function focusQueue() {
  panelRoot.value?.focus({ preventScroll: true })
  panelRoot.value?.scrollIntoView?.({ block: 'nearest' })
}
defineExpose({ focusQueue })
</script>

<template>
  <aside
    ref="panelRoot"
    aria-label="原始资料与签署辅助栏"
    class="review-panel"
    tabindex="-1"
  >
    <section class="mq-card panel-card">
      <div class="panel-head">
        <h2>整篇审阅与签署</h2>
      </div>
      <p v-if="draft.first_signed_at">
        首签 · {{ formatPaddedQcTaskDateTime(draft.first_signed_at) }}
      </p>
      <p v-if="draft.reviewed_at">
        已签署 · {{ formatPaddedQcTaskDateTime(draft.reviewed_at) }}
      </p>
      <p>{{ signReason || '请结合原始资料审阅材料，可直接编辑正文与讨论意见，确认无误后整篇签署。' }}</p>
      <p v-if="draft.pending_director && !draft.history_only">
        首签后正文已锁定，须由另一位获授权科主任复签。
      </p>
      <button
        type="button"
        class="gap-link"
        data-testid="mdt-jump-opinion"
        @click="emit('locate', '6')"
      >
        前往第 06 部分填写 MDT 讨论意见 ›
      </button>
    </section>

    <section
      class="mq-card panel-card"
      aria-label="原始临床资料速览"
    >
      <div class="panel-head">
        <h2>原始临床资料速览</h2>
      </div>
      <div class="raw-shortcut-list">
        <button
          v-for="item in rawShortcuts"
          :key="item.label"
          type="button"
          class="raw-shortcut-row"
          :data-testid="`mdt-shortcut-${item.rawPanel || 'diagnoses'}`"
          @click="emit('locate', item.section, undefined, item.rawPanel)"
        >
          <span>{{ item.label }}</span>
          <strong class="mq-mono">{{ item.count }}</strong>
        </button>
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
      v-if="gaps.qc.length || gaps.department_checklist.length || content.warnings?.length"
      class="mq-card panel-card"
    >
      <h2>资料与来源提示</h2>
      <p v-if="content.warnings?.length">
        系统/取材提示 · {{ content.warnings.length }} 项
      </p>
      <p v-if="gaps.qc.length">
        质控提示 · {{ gaps.qc.length }} 项
      </p>
      <p v-if="gaps.department_checklist.length">
        未见项提示 · {{ gaps.department_checklist.length }} 项
      </p>
      <button
        type="button"
        class="gap-link"
        @click="emit('locate', '5', undefined, 'gaps')"
      >
        查看原始资料提示 ›
      </button>
    </section>
  </aside>
</template>
<style scoped src="../styles/mdt-review-panel.css"></style>
