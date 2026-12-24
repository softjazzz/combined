<script setup lang="ts">
import { computed, ref } from 'vue'
import type { MdtComparison, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import type { RawPanelKey, mdtSections } from './MdtMaterialBody.vue'

const props = defineProps<{
  draft: MdtDraft
  sections: ReturnType<typeof mdtSections>
  activeSection?: string
  activeBlockId?: string
  signReason: string
  signLabel?: string
  busy?: boolean
  opinionDirty?: boolean
  embedded?: boolean
  canCompare: boolean
  comparison?: { loading?: boolean; error?: string; data?: MdtComparison }
}>()
const emit = defineEmits<{
  locate: [section: string, blockId?: string, rawPanel?: RawPanelKey]
  compare: [open: boolean]
  sign: []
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
    :class="{ 'review-panel--embedded': embedded }"
    tabindex="-1"
  >
    <div class="panel-scroll">
      <section
        v-if="embedded"
        class="panel-card panel-card--flat"
        aria-label="章节定位"
      >
        <div class="panel-head">
          <h2>章节定位</h2>
          <small>零逐句审核</small>
        </div>
        <div class="rail-toc">
          <button
            v-for="sec in sections"
            :key="sec.id"
            type="button"
            class="rail-toc__btn"
            :class="{ 'is-active': activeSection === sec.id }"
            @click="emit('locate', sec.id)"
          >
            <span class="mq-mono rail-toc__idx">0{{ sec.id }}</span>
            <span>{{ sec.title }}</span>
          </button>
        </div>
      </section>

      <section
        v-if="embedded && content.discussion_points?.length"
        class="panel-card panel-card--flat"
        aria-label="本次讨论议题"
      >
        <div class="panel-head">
          <h2>本次讨论议题</h2>
        </div>
        <div
          v-for="(pt, idx) in content.discussion_points"
          :key="idx"
          class="rail-agenda"
          @click="emit('locate', '4')"
        >
          <strong>0{{ idx + 1 }} {{ pt.text }}</strong>
          <small v-if="content.departments?.length">拟邀：{{ content.departments.join('、') }}</small>
        </div>
      </section>

      <section
        v-if="!embedded"
        class="mq-card panel-card"
      >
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
        class="panel-card"
        :class="embedded ? 'panel-card--flat' : 'mq-card'"
        aria-label="原始临床资料速览"
      >
        <div class="panel-head">
          <h2>原始临床资料速览</h2>
          <small v-if="embedded">点击直达第 5 部分</small>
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
        class="panel-card"
        :class="embedded ? 'panel-card--flat' : 'mq-card'"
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
        class="panel-card"
        :class="embedded ? 'panel-card--flat' : 'mq-card'"
      >
        <div class="panel-head">
          <h2>资料与来源提示</h2>
          <small v-if="embedded">仅提示 · 不阻断</small>
        </div>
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
    </div>

    <div
      v-if="embedded"
      class="panel-pinned-foot"
    >
      <p
        v-if="draft.status === 'draft' && opinionDirty"
        class="panel-autosave-tip"
      >
        第 6 部分有未保存讨论意见，点击签署将自动先保存再签署。
      </p>
      <button
        v-if="draft.status === 'draft'"
        type="button"
        class="panel-sign-cta"
        data-testid="mdt-rail-sign-btn"
        :disabled="busy || !!signReason"
        @click="emit('sign')"
      >
        {{ signLabel || '整篇审阅并签署' }}
      </button>
      <div
        v-else
        class="panel-signed-banner"
      >
        <strong>{{ draft.status === 'reviewed' ? '已完成整篇签署锁定' : '已归档只读' }}</strong>
        <span v-if="draft.reviewed_at">签署时间 {{ formatPaddedQcTaskDateTime(draft.reviewed_at) }} · 非电子签名</span>
      </div>
      <button
        type="button"
        class="gap-link"
        data-testid="mdt-jump-opinion"
        @click="emit('locate', '6')"
      >
        前往第 06 部分填写 MDT 讨论意见 ›
      </button>
    </div>
  </aside>
</template>
<style scoped src="../styles/mdt-review-panel.css"></style>
