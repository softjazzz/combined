<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Modal as AModal } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { MdtBlock, MdtDraft, PanoramaCaseRef } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from './utils/qcTaskTime'
import MdtMaterialBody, { mdtSections, type RawPanelKey } from './components/MdtMaterialBody.vue'
import MdtReviewPanel from './components/MdtReviewPanel.vue'
import { useMdtExport } from './components/useMdtExport'
import { useMdtReview } from './components/useMdtReview'

const props = defineProps<{
  caseRef: PanoramaCaseRef
  materialId: string
  enableHandoff?: boolean
}>()
const emit = defineEmits<{
  back: []
  regenerate: [draft: MdtDraft, hint: string]
  'carry-to-ward-round': [points: string[]]
  'carry-to-discharge': [points: string[]]
}>()
const review = useMdtReview(props)
const {
  draft,
  loading,
  failure,
  busy,
  conflict,
  error,
  dialog,
  editing,
  input,
  opinionText,
  opinionDirty,
  evidence,
  comparison,
  editable,
  signReason,
  canArchive,
  canRegenerate,
  canEvidence,
  canCompare,
  canDelete,
  close,
  load,
  edit,
  setOpinionText,
  saveOpinion,
  commit,
  readEvidence,
  readComparison,
} = review
const { withAiAppendix, exporting, exportFailure, copied, exportReason, exportDisabled, runExport } =
  useMdtExport(props, review)
const exportLabels = { text: '复制纯文本', docx: 'Word', pdf: 'PDF' } as const
const UNIFIED_NOTICE = 'AI 根据现有病历资料整理，仅供 MDT 讨论参考，请结合原始资料审核确认。'
const declaration = computed(() => {
  const d = draft.value
  if (d?.status === 'draft') return UNIFIED_NOTICE
  return d?.review_declaration || UNIFIED_NOTICE
})
const modes = { live: '在院实时', replay: '回放', post_discharge: '出院后复盘材料' }
const scenes = { internal: '院内', remote: '远程', external: '院外' }
const statuses = { draft: '草稿 · 待审核', reviewed: '已审核', archived: '已归档' }
const mdtHandoffPoints = computed<string[]>(() => {
  const d = draft.value
  if (!d) return []
  const items: string[] = []
  const opinion = String(opinionText.value || '').trim()
  if (opinion) {
    for (const line of opinion.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)) {
      items.push(`MDT讨论意见：${line}`)
    }
  }
  if (!items.length && Array.isArray(d.content_json?.discussion_points)) {
    const prefix = d.status === 'reviewed' ? 'MDT讨论议题：' : 'MDT待讨论议题（草稿参考）：'
    for (const pt of d.content_json.discussion_points) {
      const txt = String(pt?.text || '').trim()
      if (txt) items.push(`${prefix}${txt}`)
    }
  }
  return Array.from(new Set(items)).slice(0, 6)
})
const sections = computed(() => (draft.value ? mdtSections(draft.value) : []))
const SHORT_CHAPTER_TITLES: Record<string, string> = {
  '1': '基本情况',
  '2': '病情摘要',
  '3': '诊疗经过',
  '4': '讨论重点',
  '5': '原始资料',
  '6': '讨论意见',
}
const directory = computed(() =>
  sections.value.map(({ id, title }) => ({
    id,
    title,
    shortTitle: SHORT_CHAPTER_TITLES[id] || title,
  })),
)
const metrics = computed(() => {
  const d = draft.value
  if (!d) return []
  const { intensive_docs, light_docs } = d.stats_json
  const labsCount = d.content_json.labs?.length ?? 0
  const examsCount = d.content_json.exams?.length ?? 0
  const gaps = d.content_json.gaps
  const tipsCount =
    (gaps?.qc?.length || 0) +
    (gaps?.department_checklist?.length || 0) +
    (d.content_json.warnings?.length || 0)
  return [
    { key: 'docs', label: '参考文书', count: intensive_docs + light_docs, unit: '份', clickable: false },
    { key: 'labs', label: '原始检验', count: labsCount, unit: '条', clickable: true },
    { key: 'exams', label: '检查报告', count: examsCount, unit: '份', clickable: true },
    { key: 'gaps', label: '资料提示', count: tipsCount, unit: '项', clickable: tipsCount > 0 },
  ]
})
const body = ref<InstanceType<typeof MdtMaterialBody>>()
const panel = ref<InstanceType<typeof MdtReviewPanel>>()
const headerEl = ref<HTMLElement>()
const active = ref('1')
const activeBlockId = ref('')
const showStickyIdentity = ref(false)
const side = ref<'contents' | 'panel'>()
const goalsExpanded = ref(false)
const rightTab = ref<'review' | 'evidence'>('review')
const mdtFontSize = ref<14 | 16 | 18>(16)
const switcher = ref<HTMLElement>()
const stickyBarEl = ref<HTMLElement>()
const evidenceContextText = ref('')
let lastEvidenceTrigger: HTMLElement | null = null

interface EvidenceSegment {
  text: string
  mark: boolean
}
interface MergedEvidenceCard {
  available: boolean
  source: string
  time: string
  refCount: number
  highlightCount: number
  segments: EvidenceSegment[]
}

const mergedEvidence = computed<MergedEvidenceCard[]>(() => {
  const items = evidence.value?.data ?? []
  if (!items.length) return []
  type Bucket = {
    source: string
    time: string
    fullText: string
    ranges: Array<[number, number]>
    factIds: string[]
    hasContext: boolean
    stableId: string
  }
  const cards: Array<MergedEvidenceCard | { bucket: Bucket }> = []
  const bucketsByDoc = new Map<string, Bucket[]>()
  for (const item of items) {
    if (!item.available || !item.quote) {
      cards.push({
        available: false,
        source: item.source || '',
        time: item.time || '',
        refCount: 0,
        highlightCount: 0,
        segments: [],
      })
      continue
    }
    const before = item.before ?? ''
    const quote = item.quote ?? ''
    const after = item.after ?? ''
    const fullText = `${before}${quote}${after}`
    const start = before.length
    const end = start + quote.length
    const stableId = (item.source_key || item.document_id || item.record_id || '').trim()
    const hasContext = before.length > 0 || after.length > 0
    const docKey = stableId
      ? `id:${stableId}\u0000${item.source || ''}\u0000${item.time || ''}`
      : `fact:${item.fact_id || ''}\u0000${item.source || ''}\u0000${item.time || ''}`
    const canTryMerge = Boolean(stableId || item.fact_id)
    const docBuckets = canTryMerge ? bucketsByDoc.get(docKey) || [] : []
    let matched = false
    for (const bucket of docBuckets) {
      if (!stableId && !bucket.factIds.includes(item.fact_id)) {
        continue
      }
      if (bucket.fullText === fullText) {
        bucket.ranges.push([start, end])
        bucket.factIds.push(item.fact_id)
        matched = true
        break
      }
      if (fullText.length >= 1) {
        const posInBucket = bucket.fullText.indexOf(fullText)
        if (posInBucket >= 0 && posInBucket === bucket.fullText.lastIndexOf(fullText)) {
          bucket.ranges.push([posInBucket + start, posInBucket + end])
          bucket.factIds.push(item.fact_id)
          matched = true
          break
        }
      }
      if (bucket.fullText.length >= 1) {
        const bucketInPos = fullText.indexOf(bucket.fullText)
        if (bucketInPos >= 0 && bucketInPos === fullText.lastIndexOf(bucket.fullText)) {
          bucket.fullText = fullText
          bucket.hasContext = bucket.hasContext || hasContext
          bucket.ranges = [
            ...bucket.ranges.map(([s, e]): [number, number] => [bucketInPos + s, bucketInPos + e]),
            [start, end],
          ]
          bucket.factIds.push(item.fact_id)
          matched = true
          break
        }
      }
    }
    if (!matched) {
      const bucket: Bucket = {
        source: item.source || '',
        time: item.time || '',
        fullText,
        ranges: [[start, end]],
        factIds: [item.fact_id],
        hasContext,
        stableId,
      }
      if (canTryMerge) {
        docBuckets.push(bucket)
        bucketsByDoc.set(docKey, docBuckets)
      }
      cards.push({ bucket })
    }
  }
  return cards.map((entry) => {
    if (!('bucket' in entry)) return entry
    const { source, time, fullText, ranges } = entry.bucket
    const sorted = [...ranges].sort((a, b) => a[0] - b[0] || a[1] - b[1])
    const merged: Array<[number, number]> = []
    for (const [s, e] of sorted) {
      if (e <= s) continue
      const prev = merged[merged.length - 1]
      if (prev && s <= prev[1]) {
        prev[1] = Math.max(prev[1], e)
      } else {
        merged.push([s, e])
      }
    }
    const segments: EvidenceSegment[] = []
    let cursor = 0
    for (const [s, e] of merged) {
      if (s > cursor) segments.push({ text: fullText.slice(cursor, s), mark: false })
      segments.push({ text: fullText.slice(s, e), mark: true })
      cursor = e
    }
    if (cursor < fullText.length) segments.push({ text: fullText.slice(cursor), mark: false })
    return {
      available: true,
      source,
      time,
      refCount: ranges.length,
      highlightCount: merged.length,
      segments,
    }
  })
})

function resolveEvidenceContextText(factIds: string[]): string {
  const activeEl =
    typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null
  const blockEl = activeEl?.closest<HTMLElement>('[data-block-id]')
  const blockId = blockEl?.dataset.blockId
  if (blockId) {
    for (const section of sections.value) {
      const matched = section.blocks.find((b) => b.block_id === blockId)
      if (matched?.text) return matched.text
    }
  }
  const rowContext = activeEl?.closest<HTMLElement>('[data-evidence-context]')?.dataset.evidenceContext
  if (rowContext) return rowContext
  const key = factIds.join(',')
  const byFacts = sections.value
    .flatMap((s) => s.blocks)
    .filter((b) => (b.fact_ids || []).join(',') === key)
  return byFacts.length === 1 ? byFacts[0].text : ''
}

function openEvidence(factIds?: string[]) {
  if (typeof document !== 'undefined' && document.activeElement instanceof HTMLElement) {
    lastEvidenceTrigger = document.activeElement
  }
  if (factIds?.length) {
    evidenceContextText.value = resolveEvidenceContextText(factIds)
  }
  rightTab.value = 'evidence'
  void readEvidence(factIds).then(() => {
    if (dialog.value === 'evidence') dialog.value = undefined
  })
}

function syncScrollState() {
  if (!draft.value) {
    showStickyIdentity.value = false
    return
  }
  if (headerEl.value) {
    const headRect = headerEl.value.getBoundingClientRect()
    showStickyIdentity.value = headRect.height > 0 && headRect.bottom < 12
  }
  const chapters = body.value?.getChapterElements() ?? []
  if (!chapters.length) return
  const threshold = showStickyIdentity.value ? 156 : 120
  let current = chapters[0].dataset.section || '1'
  for (const el of chapters) {
    const rect = el.getBoundingClientRect()
    if (rect.top <= threshold) {
      current = el.dataset.section || current
    } else {
      break
    }
  }
  if (current && current !== active.value) active.value = current
}

function onScrollCapture(event: Event) {
  const target = event.target
  if (
    target instanceof HTMLElement &&
    (target.closest('.review-directory') ||
      target.closest('.review-panel') ||
      target.closest('.ant-modal'))
  ) {
    return
  }
  syncScrollState()
}

onMounted(() => {
  if (typeof window !== 'undefined') {
    window.addEventListener('scroll', onScrollCapture, { passive: true, capture: true })
  }
})

onBeforeUnmount(() => {
  if (typeof window !== 'undefined') {
    window.removeEventListener('scroll', onScrollCapture, true)
  }
})

function closeSide() {
  if (!side.value) return
  const container = showStickyIdentity.value ? stickyBarEl.value : switcher.value
  const trigger = container?.querySelector<HTMLButtonElement>('[aria-expanded="true"]')
  side.value = undefined
  trigger?.focus({ preventScroll: true })
}
async function toggleSide(name: 'contents' | 'panel') {
  if (side.value === name) return closeSide()
  side.value = name
  await nextTick()
  if (name === 'panel') panel.value?.focusQueue()
}
watch(draft, (d) => {
  if (!d) {
    side.value = undefined
    active.value = '1'
    activeBlockId.value = ''
    showStickyIdentity.value = false
    goalsExpanded.value = false
    rightTab.value = 'review'
    evidenceContextText.value = ''
  }
})
async function locate(section: string, blockId?: string, rawPanel?: RawPanelKey) {
  active.value = section
  activeBlockId.value = blockId || ''
  side.value = undefined
  await nextTick()
  body.value?.focusSection(section, blockId, rawPanel)
}
async function fromDirectory(section: string) {
  active.value = section
  side.value = undefined
  await nextTick()
  body.value?.focusSection(section)
}
async function onMetricClick(key: string) {
  if (key === 'labs') await locate('5', undefined, 'labs')
  else if (key === 'exams') await locate('5', undefined, 'exams')
  else if (key === 'gaps') await locate('5', undefined, 'gaps')
}
function regenerate(hint?: MdtBlock) {
  if (draft.value && canRegenerate.value && !busy.value && !conflict.value && review.current())
    emit('regenerate', draft.value, hint?.block_id ?? '')
}
const signLabel = computed(() =>
  draft.value?.pending_director
    ? '主任复签'
    : draft.value?.require_director_review
      ? '提交初审'
      : '整篇审核并签署',
)
const modalTitle = computed(() =>
  dialog.value
    ? {
        evidence: '查看原文',
        edit: '修改此句',
        delete: '删除此句',
        sign: signLabel.value,
        archive: '归档材料',
      }[dialog.value]
    : '',
)
function cancel() {
  if (busy.value) return
  if (dialog.value === 'delete' && !conflict.value) {
    dialog.value = 'edit'
    return
  }
  const wasEvidence = dialog.value === 'evidence'
  close()
  if (wasEvidence) {
    evidenceContextText.value = ''
    void nextTick(() => {
      lastEvidenceTrigger?.focus({ preventScroll: true })
      lastEvidenceTrigger = null
    })
  }
}
</script>

<template>
  <main class="mq-page review-page">
    <!-- V7.1 52px 单行半透明玻璃顶栏 -->
    <header
      ref="headerEl"
      class="review-top-bar"
    >
      <div class="review-top-bar__left">
        <button
          type="button"
          class="mdt-pill-btn"
          @click="emit('back')"
        >
          <MqIcon
            name="back"
            :size="15"
          />返回速读
        </button>

        <span
          class="mdt-bar-sep"
          aria-hidden="true"
        />

        <h1 class="review-main-title">
          MDT 讨论方案
        </h1>

        <div
          v-if="draft"
          class="mdt-patient-chip"
        >
          <span class="mq-mono mdt-patient-chip__visit">就诊号 {{ props.caseRef.visit_id }}</span>
          <span class="review-identity-sep">·</span>
          <span>{{ modes[draft.mode] }}</span>
          <span class="review-identity-sep">·</span>
          <span>截至 {{ formatPaddedQcTaskDateTime(draft.cutoff_time) }}</span>
          <span class="review-identity-sep">·</span>
          <span class="mq-mono">{{ scenes[draft.scene] }}{{ draft.length === 'standard' ? '标准' : '精简' }} V{{ draft.version }}</span>
        </div>

        <span
          v-if="draft"
          class="mq-status"
          :class="{
            'mq-status--warning': draft.status === 'draft',
            'mq-status--success': draft.status === 'reviewed',
          }"
          role="status"
        >
          {{ draft.pending_director ? '待科主任二审' : statuses[draft.status] }}
        </span>
      </div>

      <div class="review-top-bar__actions">
        <template v-if="draft">
          <button
            v-if="props.enableHandoff && draft && mdtHandoffPoints.length"
            type="button"
            class="mdt-pill-btn"
            data-testid="mdt-carry-ward-round-btn"
            @click="emit('carry-to-ward-round', mdtHandoffPoints)"
          >
            带入查房跟进
          </button>
          <button
            v-if="props.enableHandoff && draft && mdtHandoffPoints.length"
            type="button"
            class="mdt-pill-btn"
            data-testid="mdt-carry-discharge-btn"
            @click="emit('carry-to-discharge', mdtHandoffPoints)"
          >
            带入出院计划
          </button>
          <button
            v-for="(label, format) in exportLabels"
            :key="format"
            type="button"
            class="mdt-pill-btn"
            :disabled="exportDisabled"
            :aria-busy="exporting?.format === format"
            aria-describedby="mdt-export-hint"
            @click="runExport(format)"
          >
            <MqIcon
              :name="format === 'text' ? 'copy' : 'download'"
              :size="14"
            />{{ label }}
          </button>
          <button
            v-if="draft.status === 'draft'"
            type="button"
            class="mdt-pill-btn mdt-pill-btn--primary"
            data-testid="mdt-sign-btn"
            :disabled="busy || !!signReason"
            @click="dialog = 'sign'"
          >
            {{ signLabel }}
          </button>
          <button
            v-else-if="canArchive"
            type="button"
            class="mdt-pill-btn"
            :disabled="busy"
            @click="dialog = 'archive'"
          >
            归档材料
          </button>
        </template>
      </div>
    </header>

    <div
      v-if="loading"
      class="mq-card mq-card--padded mdt-state-card"
      role="status"
    >
      正在读取 MDT 讨论材料…
    </div>
    <div
      v-else-if="failure"
      class="mq-card mq-card--padded mdt-state-card"
      role="alert"
    >
      {{ failure }}
      <button
        v-if="failure.includes('重试')"
        class="mq-btn"
        @click="load"
      >
        重试
      </button>
    </div>

    <template v-else-if="draft">
      <!-- 紧凑半透明白底摘要条（含统一提示、拟邀科室、讨论目标折叠、4项指标） -->
      <section
        class="mq-card review-hero"
        aria-label="当前病例"
      >
        <div class="review-copy">
          <div class="review-hero-head">
            <h2 class="review-hero-title">
              {{ draft.content_json.title.text }}
            </h2>
            <span
              class="unified-notice-inline"
              role="note"
              data-testid="mdt-unified-notice"
            >
              {{ UNIFIED_NOTICE }}
            </span>
          </div>

          <div class="review-hero-meta">
            <div class="mdt-dept-chips">
              <span class="mdt-dept-label">拟请科室</span>
              <span
                v-for="dept in draft.content_json.departments"
                :key="dept"
                class="mdt-dept-chip"
              >{{ dept }}</span>
              <span
                v-if="!draft.content_json.departments.length"
                class="mdt-dept-empty"
              >未指定</span>
            </div>

            <button
              v-if="draft.content_json.discussion_points.length"
              type="button"
              class="review-goals-toggle"
              :aria-expanded="goalsExpanded"
              @click="goalsExpanded = !goalsExpanded"
            >
              {{ goalsExpanded ? '收起讨论目标 ▴' : `讨论目标 (${draft.content_json.discussion_points.length}) ▾` }}
            </button>

            <span
              v-if="draft.source_outdated"
              class="mdt-outdated-tag"
            >
              病历已有更新
              <button
                v-if="canRegenerate"
                type="button"
                class="mdt-link-inline"
                :disabled="busy || conflict"
                @click="regenerate()"
              >
                重新生成新版本
              </button>
            </span>
          </div>

          <div
            v-if="draft.content_json.discussion_points.length && goalsExpanded"
            class="review-goals-list"
          >
            <div
              v-for="(point, index) in draft.content_json.discussion_points"
              :key="index"
              class="review-question"
            >
              <span class="mq-mono">{{ String(index + 1).padStart(2, '0') }}</span>
              <span>{{ point.text }}
                <small v-if="point.origin !== 'doctor'">{{
                  point.origin === 'ai' ? '来自补充建议' : '来自会诊申请'
                }}</small></span>
            </div>
          </div>
        </div>

        <dl class="review-metrics">
          <div
            v-for="metric in metrics"
            :key="metric.label"
            class="review-metric-item"
            :class="{ 'is-clickable': metric.clickable }"
            @click="metric.clickable && onMetricClick(metric.key)"
          >
            <dt>{{ metric.label }}</dt>
            <dd>
              {{ metric.count }}<small>{{ metric.unit }}</small>
            </dd>
          </div>
        </dl>
      </section>

      <div
        v-if="(conflict || error) && !dialog"
        class="mq-card review-message"
        role="alert"
      >
        {{ conflict ? '版本冲突，材料已更新。请重新加载后再操作。' : error }}
        <button
          v-if="conflict"
          class="mq-btn"
          @click="load"
        >
          重新加载
        </button>
      </div>

      <!-- V7.1 液态玻璃双栏主工作区：左 60% MDT 讨论单 | 右 40% 审核导出与原文依据 -->
      <div
        class="review-layout"
        @keydown.esc="closeSide"
      >
        <!-- 左栏玻璃卡 -->
        <section class="mq-card mdt-pane-card mdt-pane-card--left">
          <header class="mdt-card-bar">
            <nav
              class="mdt-chapter-pills"
              aria-label="材料目录"
            >
              <button
                v-for="section in directory"
                :key="section.id"
                type="button"
                class="mdt-chap-pill"
                :class="{ 'is-active': active === section.id }"
                :aria-current="active === section.id ? 'location' : undefined"
                :title="section.title"
                @click="fromDirectory(section.id)"
              >
                <span class="mq-mono">0{{ section.id }}</span>
                <span>{{ section.shortTitle }}</span>
              </button>
            </nav>

            <div
              class="mdt-fs-seg"
              role="group"
              aria-label="讨论单字号"
            >
              <button
                v-for="sz in ([14, 16, 18] as const)"
                :key="sz"
                type="button"
                class="mdt-fs-btn"
                :class="{ 'is-active': mdtFontSize === sz }"
                @click="mdtFontSize = sz"
              >
                {{ sz }}
              </button>
            </div>
          </header>

          <div
            class="mdt-card-scroll"
            :style="{ '--mdt-fs': `${mdtFontSize}px` }"
          >
            <MdtMaterialBody
              ref="body"
              :draft="draft"
              :readonly="!editable"
              :busy="busy"
              :conflict="conflict"
              :can-evidence="canEvidence"
              :opinion-text="opinionText"
              @edit="edit"
              @update:opinion-text="setOpinionText"
              @save-opinion="saveOpinion"
              @evidence="openEvidence"
              @adopt="regenerate"
            />
          </div>
        </section>

        <!-- 右栏玻璃卡：审核与导出 / 病历原文依据 -->
        <aside class="mq-card mdt-pane-card mdt-pane-card--right">
          <header class="mdt-card-bar">
            <div
              class="mdt-right-seg"
              role="tablist"
              aria-label="右栏视图切换"
            >
              <button
                type="button"
                role="tab"
                class="mdt-right-seg__btn"
                :class="{ 'is-active': rightTab === 'review' }"
                :aria-selected="rightTab === 'review'"
                @click="rightTab = 'review'"
              >
                审核与资料快捷栏
              </button>
              <button
                type="button"
                role="tab"
                class="mdt-right-seg__btn"
                :class="{ 'is-active': rightTab === 'evidence' }"
                :aria-selected="rightTab === 'evidence'"
                @click="rightTab = 'evidence'"
              >
                病历原文依据
                <span
                  v-if="mergedEvidence.length"
                  class="mdt-right-badge"
                >{{ mergedEvidence.length }}</span>
              </button>
            </div>
          </header>

          <div class="mdt-card-scroll mdt-card-scroll--right">
            <div
              v-show="rightTab === 'review'"
              class="mdt-right-pane"
            >
              <MdtReviewPanel
                ref="panel"
                :draft="draft"
                :sections="sections"
                :active-block-id="activeBlockId"
                :sign-reason="signReason"
                :can-compare="!!canCompare"
                :comparison="comparison"
                @locate="locate"
                @compare="readComparison"
              />
            </div>

            <div
              v-show="rightTab === 'evidence'"
              class="mdt-right-pane mdt-evidence-pane"
              aria-label="病历原文依据"
            >
              <div
                v-if="evidenceContextText"
                class="evidence-context-box"
              >
                <span class="evidence-context-label">当前关联语句</span>
                <p>{{ evidenceContextText }}</p>
              </div>
              <p class="mq-field__hint">
                仅显示本版取材范围内的授权原始片段。
              </p>
              <p
                v-if="evidence?.loading"
                role="status"
                class="mdt-ev-status"
              >
                正在读取原文…
              </p>
              <p
                v-else-if="evidence?.error"
                role="alert"
                class="mdt-ev-error"
              >
                {{ evidence.error }}
                <button
                  type="button"
                  class="mdt-pill-btn"
                  @click="openEvidence()"
                >
                  重试
                </button>
              </p>
              <template v-else-if="evidence">
                <div
                  v-if="evidence?.incomplete"
                  role="alert"
                  class="review-message evidence-incomplete-alert"
                  data-testid="mdt-evidence-incomplete"
                >
                  部分原文证据未能完整返回（缺少 {{ evidence.missingCount || 0 }}／{{ evidence.requestedCount || 0 }} 条），当前仅展示已返回片段，请重试或核对原始病历。
                  <button
                    type="button"
                    class="mdt-pill-btn"
                    @click="openEvidence()"
                  >
                    重试
                  </button>
                </div>
                <div
                  v-if="mergedEvidence.length"
                  class="evidence-list"
                >
                  <section
                    v-for="(item, index) in mergedEvidence"
                    :key="index"
                    class="mdt-white-paper evidence-entry"
                  >
                    <template v-if="item.available">
                      <div class="evidence-entry-head">
                        <strong>{{ item.source }} · {{ formatPaddedQcTaskDateTime(item.time) }}</strong>
                        <span
                          v-if="item.refCount > 1"
                          class="evidence-hit-badge"
                        >
                          引用 {{ item.refCount }} 处 · {{ item.highlightCount }} 处高亮
                        </span>
                      </div>
                      <p v-if="item.segments.length">
                        <template
                          v-for="(seg, sIdx) in item.segments"
                          :key="sIdx"
                        >
                          <mark v-if="seg.mark">{{ seg.text }}</mark>
                          <template v-else>
                            {{ seg.text }}
                          </template>
                        </template>
                      </p>
                      <p v-else>
                        未找到对应原句。
                      </p>
                    </template>
                    <span v-else>未找到对应原句。</span>
                  </section>
                </div>
                <p
                  v-else-if="!evidence?.incomplete"
                  class="mdt-ev-empty"
                >
                  未找到对应原句。
                </p>
              </template>
              <div
                v-else
                class="mdt-ev-empty-box mq-inset"
              >
                点击左侧讨论单任意条目上的「查看原文」按钮，即可在此直接对照高亮后的病历原始片段。
              </div>
            </div>
          </div>

          <footer class="mdt-card-foot">
            <span
              id="mdt-export-hint"
              class="mdt-foot-hint"
            >
              {{ exportReason || (draft.scene === 'internal'
                ? `${declaration} · 院内材料含敏感信息，请勿外传。`
                : `${declaration} · ${scenes[draft.scene]}材料将脱敏，请在外发前复核。`) }}
            </span>
            <label
              v-if="!exportReason && draft.content_json.schema_version !== 'mdt-v3'"
              class="review-appendix"
            >
              <input
                v-model="withAiAppendix"
                type="checkbox"
                :disabled="exportDisabled"
              >
              附录含历史 AI 提示
            </label>
            <strong
              v-if="exportFailure"
              role="alert"
              class="mdt-foot-warn"
            >{{ exportFailure }}</strong>
            <span
              v-else-if="exporting || copied"
              role="status"
              class="mdt-foot-status"
            >{{ exporting ? '正在准备' + exportLabels[exporting.format] + '…' : '纯文本已复制。' }}</span>
          </footer>
        </aside>
      </div>

      <a-modal
        :open="Boolean(dialog && dialog !== 'evidence')"
        :width="520"
        wrap-class-name="mq-modal mdt-review-modal"
        :footer="null"
        :mask-closable="false"
        :closable="!busy"
        :keyboard="!busy"
        @cancel="cancel"
      >
        <template #title>
          <div class="review-modal-title">
            <MqIcon name="doc" />{{ modalTitle }}
          </div>
        </template>
        <div
          v-if="dialog && dialog !== 'evidence'"
          class="review-dialog"
        >
          <template v-if="dialog === 'edit'">
            <label class="mq-field">
              <span class="mq-field__label">请结合原始病历直接修改，保存后将更新本版草稿。</span>
              <textarea
                v-model="input"
                class="mq-input"
                aria-label="修改此句"
                rows="5"
                :disabled="busy || conflict"
              />
            </label>
            <button
              v-if="canDelete"
              class="delete-link"
              :disabled="busy"
              @click="dialog = 'delete'"
            >
              删除此句
            </button>
          </template>
          <template v-else-if="dialog === 'delete'">
            <div class="mq-soft evidence-entry">
              {{ editing?.text }}
            </div>
            <p>确认删除此句？删除后将更新本版草稿。</p>
          </template>
          <template v-else>
            <div class="mq-soft evidence-entry">
              V{{ draft.version }} · {{ draft.content_json.title.text }}
              <p v-if="dialog === 'sign'">
                {{ UNIFIED_NOTICE }}
              </p>
              <p
                v-if="dialog === 'sign' && opinionDirty"
                data-testid="mdt-sign-autosave-hint"
              >
                检测到第 6 部分 MDT 讨论意见有未保存改动，确认签署时将先自动保存最新讨论意见，再使用最新版本执行整篇签署。
              </p>
            </div>
            <p>
              {{
                dialog === 'archive'
                  ? '归档后本版仅可查看，不可再编辑、签署或导出。'
                  : draft.require_director_review && !draft.pending_director
                    ? '初审后将锁定本版正文，须由另一位获授权科主任复签。'
                    : '请确认已结合原始病历审阅本版材料。整篇签署后，正文及讨论意见将锁定。'
              }}
            </p>
          </template>
          <div
            v-if="conflict"
            role="alert"
            class="review-message"
          >
            版本冲突，材料已更新。重新加载将放弃本次未保存的修改。
            <button
              class="mq-btn"
              @click="load"
            >
              重新加载
            </button>
          </div>
          <div
            v-else-if="error"
            role="alert"
            class="review-message"
          >
            {{ error }}
          </div>
          <div class="review-dialog-actions">
            <button
              class="mq-btn"
              :disabled="busy"
              @click="cancel"
            >
              取消
            </button>
            <button
              class="mq-btn mq-btn--primary"
              data-testid="mdt-modal-confirm"
              :disabled="busy || conflict || (dialog === 'edit' && !input.trim())"
              @click="commit"
            >
              {{
                busy
                  ? '正在提交…'
                  : dialog === 'edit'
                    ? '保存'
                    : dialog === 'delete'
                      ? '确认删除'
                      : dialog === 'archive'
                        ? '确认归档'
                        : '确认签署'
              }}
            </button>
          </div>
        </div>
      </a-modal>
    </template>
  </main>
</template>
<style scoped src="./styles/mdt-review.css"></style>
