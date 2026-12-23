<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Modal as AModal } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { MdtBlock, MdtDraft, MdtVersion, PanoramaCaseRef } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from './utils/qcTaskTime'
import MdtMaterialBody, { mdtSections, type RawPanelKey } from './components/MdtMaterialBody.vue'
import MdtReviewPanel from './components/MdtReviewPanel.vue'
import { useMdtExport } from './components/useMdtExport'
import { useMdtReview } from './components/useMdtReview'

const props = withDefaults(
  defineProps<{
    caseRef: PanoramaCaseRef
    materialId: string
    embedded?: boolean
    versions?: MdtVersion[]
  }>(),
  {
    embedded: false,
    versions: () => [],
  },
)
const emit = defineEmits<{
  back: []
  regenerate: [draft: MdtDraft, hint: string]
  reconfigure: [draft: MdtDraft]
  'select-version': [materialId: string]
  'draft-change': [draft: MdtDraft | undefined]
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
  hasUnsavedOpinion,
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
const {
  withAiAppendix,
  exporting,
  exportFailure,
  copied,
  copiedSectionLabel,
  exportReason,
  exportDisabled,
  runExport,
  copySection,
} = useMdtExport(props, review)
const exportLabels = { text: '复制纯文本', docx: 'Word', pdf: 'PDF', json: 'JSON' } as const
const UNIFIED_NOTICE = 'AI 根据现有病历资料整理，仅供 MDT 讨论参考，请结合原始资料审核确认。'
const declaration = computed(() => {
  const d = draft.value
  if (d?.status === 'draft') return UNIFIED_NOTICE
  return d?.review_declaration || UNIFIED_NOTICE
})
const modes = { live: '在院实时', replay: '回放', post_discharge: '出院后复盘材料' }
const scenes = { internal: '院内', remote: '远程', external: '院外' }
const statuses = { draft: '草稿 · 待审核', reviewed: '已审核', archived: '已归档' }
const sections = computed(() => (draft.value ? mdtSections(draft.value) : []))
const directory = computed(() =>
  sections.value.map(({ id, title }) => ({
    id,
    title,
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
const directoryCollapsed = ref(false)
const goalsExpanded = ref(false)
const nav = ref<HTMLElement>()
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
  void readEvidence(factIds)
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
  else nav.value?.querySelector<HTMLButtonElement>('[aria-current]')?.focus()
}
watch(draft, (d) => {
  emit('draft-change', d)
  if (!d) {
    side.value = undefined
    active.value = '1'
    activeBlockId.value = ''
    showStickyIdentity.value = false
    goalsExpanded.value = false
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
type PendingLeaveAction =
  | { kind: 'reconfigure'; draft: MdtDraft }
  | { kind: 'select-version'; materialId: string }
  | { kind: 'regenerate'; draft: MdtDraft; hintId: string }
  | { kind: 'reload' }

const pendingLeave = ref<PendingLeaveAction | null>(null)
const versionSelectEl = ref<HTMLSelectElement | null>(null)
const copyLocalOpinionStatus = ref('')

function isReadableVersionStatus(status: string): boolean {
  return status === 'draft' || status === 'reviewed' || status === 'archived'
}

function versionOptionLabel(status: string): string {
  if (status === 'draft') return '草稿'
  if (status === 'reviewed') return '已审核'
  if (status === 'archived') return '已归档'
  if (status === 'generating' || status === 'queued' || status === 'running') return '生成中（暂不可打开）'
  if (status === 'failed') return '生成失败（不可打开）'
  return '不可打开'
}

function executeLeave(action: PendingLeaveAction) {
  pendingLeave.value = null
  copyLocalOpinionStatus.value = ''
  if (action.kind === 'reconfigure') {
    emit('reconfigure', action.draft)
  } else if (action.kind === 'select-version') {
    emit('select-version', action.materialId)
  } else if (action.kind === 'regenerate') {
    emit('regenerate', action.draft, action.hintId)
  } else if (action.kind === 'reload') {
    void load()
  }
}

function requestLeave(action: PendingLeaveAction) {
  if (hasUnsavedOpinion.value) {
    copyLocalOpinionStatus.value = ''
    pendingLeave.value = action
    // 还原版本下拉框显示，避免在医生决定前误显示目标版本
    if (action.kind === 'select-version' && versionSelectEl.value && draft.value) {
      versionSelectEl.value.value = draft.value.material_id
    }
    return
  }
  executeLeave(action)
}

function handleReloadClick() {
  if (busy.value) return
  if (hasUnsavedOpinion.value && dialog.value) {
    close()
  }
  requestLeave({ kind: 'reload' })
}

async function copyLocalOpinion() {
  const text = opinionText.value
  if (!text.trim()) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      copyLocalOpinionStatus.value = '已复制当前本地讨论意见，可在重新加载后粘贴合并。'
      return
    }
  } catch {
    // 降级提示用户手动复制
  }
  copyLocalOpinionStatus.value = '无法直接写入剪贴板，请取消后手动复制第 6 部分内容。'
}

function handleReconfigureClick() {
  if (!draft.value || busy.value || conflict.value || !review.current()) return
  requestLeave({ kind: 'reconfigure', draft: draft.value })
}

function handleVersionChange(event: Event) {
  const nextId = (event.target as HTMLSelectElement).value
  if (!draft.value || !nextId || nextId === draft.value.material_id) return
  const targetVersion = props.versions.find((v) => v.material_id === nextId)
  if (targetVersion && !isReadableVersionStatus(targetVersion.status)) {
    if (versionSelectEl.value) versionSelectEl.value.value = draft.value.material_id
    return
  }
  requestLeave({ kind: 'select-version', materialId: nextId })
}

async function confirmLeaveWithSave() {
  const action = pendingLeave.value
  if (!action || busy.value || conflict.value) return
  const ok = await saveOpinion(opinionText.value)
  if (!ok || !draft.value) return
  if (action.kind === 'reconfigure') {
    executeLeave({ kind: 'reconfigure', draft: draft.value })
  } else if (action.kind === 'regenerate') {
    executeLeave({ kind: 'regenerate', draft: draft.value, hintId: action.hintId })
  } else {
    executeLeave(action)
  }
}

function confirmLeaveDiscard() {
  const action = pendingLeave.value
  if (!action || busy.value) return
  executeLeave(action)
}

function cancelPendingLeave() {
  if (busy.value) return
  copyLocalOpinionStatus.value = ''
  pendingLeave.value = null
}

function regenerate(hint?: MdtBlock) {
  if (draft.value && canRegenerate.value && !busy.value && !conflict.value && review.current()) {
    requestLeave({ kind: 'regenerate', draft: draft.value, hintId: hint?.block_id ?? '' })
  }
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
  <main
    class="mq-page review-page"
    :class="{ 'review-page--embedded': embedded }"
  >
    <header
      v-if="!embedded"
      ref="headerEl"
      class="mq-page-head review-top-bar"
    >
      <div class="mq-page-head__copy">
        <div class="mq-page-eyebrow review-identity-line">
          <span>AI 病历速读 · MDT 讨论材料</span>
          <template v-if="draft">
            <span class="review-identity-sep">·</span>
            <span class="mq-mono">就诊号 {{ props.caseRef.visit_id }}</span>
            <span class="review-identity-sep">·</span>
            <span>{{ modes[draft.mode] }} · 截至 {{ formatPaddedQcTaskDateTime(draft.cutoff_time) }}</span>
            <span class="review-identity-sep">·</span>
            <span>{{ scenes[draft.scene] }}{{ draft.length === 'standard' ? '标准' : '精简' }}版 V{{ draft.version }}</span>
          </template>
        </div>
        <h1 class="mq-page-title review-main-title">
          MDT 讨论材料
        </h1>
      </div>
      <div class="mq-page-head__actions">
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
        <button
          type="button"
          class="mq-btn"
          @click="emit('back')"
        >
          <MqIcon
            name="back"
            :size="16"
          />返回速读
        </button>
        <template v-if="draft">
          <button
            v-for="(label, format) in exportLabels"
            :key="format"
            type="button"
            class="mq-btn"
            :disabled="exportDisabled"
            :aria-busy="exporting?.format === format"
            aria-describedby="mdt-export-hint"
            @click="runExport(format)"
          >
            <MqIcon
              :name="format === 'text' ? 'copy' : 'download'"
              :size="16"
            />{{ label }}
          </button>
          <button
            v-if="draft.status === 'draft'"
            type="button"
            class="mq-btn mq-btn--primary"
            data-testid="mdt-sign-btn"
            :disabled="busy || !!signReason"
            @click="dialog = 'sign'"
          >
            {{ signLabel }}
          </button>
          <button
            v-else-if="canArchive"
            type="button"
            class="mq-btn"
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
      class="mq-card mq-card--padded"
      role="status"
    >
      正在读取 MDT 讨论材料…
    </div>
    <div
      v-else-if="failure"
      class="mq-card mq-card--padded"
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
      <!-- 嵌入式工作台精简纸面顶条 -->
      <div
        v-if="embedded"
        class="embedded-paper-bar"
        data-testid="mdt-embedded-toolbar"
      >
        <div class="embedded-paper-bar__left">
          <span
            class="embedded-save-dot"
            :class="{
              'is-locked': draft.status !== 'draft',
              'is-dirty': draft.status === 'draft' && opinionDirty,
            }"
            role="status"
          >
            {{
              draft.status === 'reviewed'
                ? `已审核锁定 · V${draft.version} (r${draft.revision}) · 非电子签名`
                : draft.status === 'archived'
                  ? `已归档 · V${draft.version}`
                  : opinionDirty
                    ? `草稿 V${draft.version} (r${draft.revision}) · 第 6 部分有未保存意见`
                    : `草稿已同步 · V${draft.version} (r${draft.revision})`
            }}
          </span>
          <select
            v-if="versions.length > 1"
            ref="versionSelectEl"
            class="embedded-ver-select"
            aria-label="切换 MDT 版本"
            :value="draft.material_id"
            @change="handleVersionChange"
          >
            <option
              v-for="v in versions"
              :key="v.material_id"
              :value="v.material_id"
              :disabled="!isReadableVersionStatus(v.status)"
            >
              V{{ v.version }} · {{ versionOptionLabel(v.status) }}
            </option>
          </select>
        </div>
        <div class="embedded-paper-bar__right">
          <button
            v-if="canRegenerate"
            type="button"
            class="embedded-bar-btn"
            :disabled="busy || conflict"
            data-testid="mdt-reconfigure-btn"
            @click="handleReconfigureClick"
          >
            重新配置
          </button>
          <button
            v-for="(label, format) in exportLabels"
            :key="format"
            type="button"
            class="embedded-bar-btn"
            :data-testid="`mdt-export-${format}`"
            :disabled="exportDisabled"
            :aria-busy="exporting?.format === format"
            @click="runExport(format)"
          >
            {{ label }}
          </button>
          <button
            v-if="draft.status === 'draft'"
            type="button"
            class="embedded-bar-btn embedded-bar-btn--primary"
            data-testid="mdt-sign-btn"
            :disabled="busy || !!signReason"
            @click="dialog = 'sign'"
          >
            {{ signLabel }}
          </button>
          <button
            v-else-if="canArchive"
            type="button"
            class="embedded-bar-btn"
            :disabled="busy"
            @click="dialog = 'archive'"
          >
            归档材料
          </button>
        </div>
      </div>

      <div
        v-if="!embedded"
        class="mq-card unified-notice-banner"
        role="note"
        data-testid="mdt-unified-notice"
      >
        {{ UNIFIED_NOTICE }}
      </div>

      <div
        v-if="!embedded && showStickyIdentity"
        ref="stickyBarEl"
        class="review-sticky-bar"
        role="region"
        aria-label="当前病例常驻身份栏"
        data-testid="mdt-sticky-identity"
        @keydown.esc="closeSide"
      >
        <div class="review-sticky-main">
          <div class="review-sticky-left">
            <button
              type="button"
              class="review-sticky-back"
              data-testid="mdt-sticky-back"
              aria-label="返回病历速读"
              @click="emit('back')"
            >
              <MqIcon
                name="back"
                :size="15"
              />
            </button>
            <strong class="review-sticky-title">MDT 讨论材料</strong>
            <span class="review-identity-sep">·</span>
            <span class="mq-mono review-sticky-visit">就诊号 {{ props.caseRef.visit_id }}</span>
            <span class="review-identity-sep">·</span>
            <span class="review-sticky-meta">{{ modes[draft.mode] }}</span>
            <span class="review-identity-sep">·</span>
            <span class="mq-mono review-sticky-meta">V{{ draft.version }}</span>
            <span
              class="mq-status review-sticky-status"
              :class="{
                'mq-status--warning': draft.status === 'draft',
                'mq-status--success': draft.status === 'reviewed',
              }"
            >
              {{ draft.pending_director ? '待科主任二审' : statuses[draft.status] }}
            </span>
          </div>
          <div class="review-sticky-right">
            <button
              v-if="draft.status === 'draft'"
              type="button"
              class="mq-btn mq-btn--primary review-sticky-cta"
              :disabled="busy || !!signReason"
              @click="dialog = 'sign'"
            >
              {{ signLabel }}
            </button>
          </div>
        </div>
        <div class="review-sticky-nav">
          <button
            type="button"
            class="mq-btn review-sticky-nav-btn"
            data-testid="mdt-sticky-contents"
            :aria-expanded="side === 'contents'"
            @click="toggleSide('contents')"
          >
            <MqIcon
              name="stack"
              :size="15"
            />材料目录
          </button>
          <button
            type="button"
            class="mq-btn review-sticky-nav-btn"
            data-testid="mdt-sticky-panel"
            :aria-expanded="side === 'panel'"
            @click="toggleSide('panel')"
          >
            <MqIcon
              name="doc"
              :size="15"
            />原始资料与签署
          </button>
        </div>
      </div>

      <section
        v-if="!embedded"
        class="mq-card review-hero"
        aria-label="当前病例"
      >
        <div class="review-copy">
          <div class="review-hero-head">
            <h2 class="review-hero-title">
              {{ draft.content_json.title.text }}
            </h2>
            <div class="review-hero-meta">
              <span class="departments">
                拟请科室：{{ draft.content_json.departments.join('、') || '未指定' }}
              </span>
              <button
                v-if="draft.content_json.discussion_points.length"
                type="button"
                class="review-goals-toggle"
                :aria-expanded="goalsExpanded"
                @click="goalsExpanded = !goalsExpanded"
              >
                {{ goalsExpanded ? '收起讨论目标' : `展开讨论目标（${draft.content_json.discussion_points.length} 项）` }}
              </button>
            </div>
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
          <p
            v-else-if="draft.content_json.discussion_points.length"
            class="review-question-preview"
          >
            <span class="mq-mono">01</span>
            <span>{{ draft.content_json.discussion_points[0].text }}</span>
            <small v-if="draft.content_json.discussion_points[0].origin !== 'doctor'">{{
              draft.content_json.discussion_points[0].origin === 'ai' ? '来自补充建议' : '来自会诊申请'
            }}</small>
          </p>
        </div>
        <dl class="review-metrics">
          <div
            v-for="metric in metrics"
            :key="metric.label"
            class="review-metric-item"
            :class="{
              'is-clickable': metric.clickable,
            }"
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
        v-if="!embedded"
        class="review-meta-bar"
      >
        <div class="review-meta">
          <span>{{ declaration }} · 仅限本次会诊讨论</span>
          <strong v-if="draft.source_outdated">病历已有更新，本版材料保持不变。</strong>
          <button
            v-if="draft.source_outdated && canRegenerate"
            class="mq-btn"
            :disabled="busy || conflict"
            @click="regenerate()"
          >
            重新生成新版本
          </button>
        </div>
        <div class="review-meta review-export">
          <span id="mdt-export-hint">
            {{ exportReason || (draft.scene === 'internal'
              ? '院内材料含敏感信息，请勿外传。'
              : scenes[draft.scene] + '材料将脱敏，请在外发前复核。') }}
          </span>
          <template v-if="!exportReason && draft.content_json.schema_version !== 'mdt-v3'">
            <label class="review-appendix">
              <input
                v-model="withAiAppendix"
                type="checkbox"
                :disabled="exportDisabled"
              >
              附录含历史 AI 提示
            </label>
          </template>
          <strong
            v-if="exportFailure"
            role="alert"
          >{{ exportFailure }}</strong>
          <span
            v-else-if="exporting || copied || copiedSectionLabel"
            role="status"
          >{{
            exporting
              ? '正在准备' + exportLabels[exporting.format] + '…'
              : copiedSectionLabel
                ? `已复制「${copiedSectionLabel}」。`
                : '纯文本已复制。'
          }}</span>
        </div>
      </div>

      <div
        v-if="embedded && (exportFailure || exporting || copied || copiedSectionLabel)"
        class="embedded-feedback-strip"
        role="status"
      >
        <strong v-if="exportFailure">{{ exportFailure }}</strong>
        <span v-else>{{
          exporting
            ? '正在准备 ' + exportLabels[exporting.format] + '…'
            : copiedSectionLabel
              ? `已复制「${copiedSectionLabel}」（同源已审核内容 · 非电子签名）。`
              : '纯文本已复制。'
        }}</span>
      </div>

      <div
        v-if="(conflict || error) && !dialog"
        class="mq-card review-message"
        role="alert"
      >
        {{ conflict ? '版本冲突，材料已更新。请重新加载后再操作。' : error }}
        <button
          v-if="conflict"
          class="mq-btn"
          data-testid="mdt-conflict-reload"
          @click="handleReloadClick"
        >
          重新加载
        </button>
      </div>

      <div
        v-if="!embedded"
        ref="switcher"
        class="review-switch"
        :class="{ 'is-superseded': showStickyIdentity }"
        @keydown.esc="closeSide"
      >
        <button
          class="mq-btn"
          :aria-expanded="side === 'contents'"
          @click="toggleSide('contents')"
        >
          <MqIcon name="stack" />材料目录
        </button>
        <button
          class="mq-btn"
          :aria-expanded="side === 'panel'"
          @click="toggleSide('panel')"
        >
          <MqIcon name="doc" />原始资料与签署
        </button>
      </div>

      <div
        class="review-layout"
        :class="{
          'review-layout--embedded': embedded,
          'review-layout--dir-collapsed': !embedded && directoryCollapsed,
          'review-layout--sticky-active': !embedded && showStickyIdentity,
        }"
        @keydown.esc="closeSide"
      >
        <nav
          v-if="!embedded"
          ref="nav"
          class="mq-card review-directory"
          aria-label="材料目录"
          :class="{ 'side-open': side === 'contents', 'is-collapsed': directoryCollapsed }"
        >
          <div class="directory-head">
            <h2 v-if="!directoryCollapsed">
              目录
            </h2>
            <button
              type="button"
              class="directory-collapse-btn"
              :aria-label="directoryCollapsed ? '展开目录' : '收起目录'"
              :title="directoryCollapsed ? '展开目录' : '收起目录'"
              @click="directoryCollapsed = !directoryCollapsed"
            >
              {{ directoryCollapsed ? '»' : '«' }}
            </button>
          </div>
          <template v-if="!directoryCollapsed">
            <button
              v-for="section in directory"
              :key="section.id"
              :aria-current="active === section.id ? 'location' : undefined"
              @click="fromDirectory(section.id)"
            >
              <span class="mq-mono">0{{ section.id }}</span>
              <span class="directory-title">{{ section.title }}</span>
            </button>
          </template>
          <template v-else>
            <button
              v-for="section in directory"
              :key="section.id"
              class="directory-compact-btn"
              :aria-current="active === section.id ? 'location' : undefined"
              :title="`0${section.id} · ${section.title}`"
              @click="fromDirectory(section.id)"
            >
              <span class="mq-mono">0{{ section.id }}</span>
            </button>
          </template>
        </nav>

        <div :class="embedded ? 'embedded-desk' : 'standalone-desk'">
          <p
            v-if="embedded"
            class="embedded-paper-notice"
            data-testid="mdt-unified-notice"
          >
            {{ UNIFIED_NOTICE }}
          </p>
          <MdtMaterialBody
            ref="body"
            :draft="draft"
            :readonly="!editable"
            :busy="busy"
            :conflict="conflict"
            :can-evidence="canEvidence"
            :opinion-text="opinionText"
            :can-copy-section="!exportDisabled"
            @edit="edit"
            @update:opinion-text="setOpinionText"
            @save-opinion="saveOpinion"
            @evidence="openEvidence"
            @adopt="regenerate"
            @copy-section="copySection"
          />
        </div>

        <MdtReviewPanel
          ref="panel"
          :class="{ 'side-open': side === 'panel' }"
          :draft="draft"
          :sections="sections"
          :active-section="active"
          :active-block-id="activeBlockId"
          :sign-reason="signReason"
          :sign-label="signLabel"
          :busy="busy"
          :opinion-dirty="opinionDirty"
          :embedded="embedded"
          :can-compare="!!canCompare"
          :comparison="comparison"
          @locate="locate"
          @compare="readComparison"
          @sign="dialog = 'sign'"
        />
      </div>

      <a-modal
        :open="!!dialog"
        :width="dialog === 'evidence' ? 720 : 520"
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
          v-if="dialog"
          class="review-dialog"
        >
          <template v-if="dialog === 'evidence'">
            <div
              v-if="evidenceContextText"
              class="evidence-context-box"
            >
              <span class="evidence-context-label">当前查看内容</span>
              <p>{{ evidenceContextText }}</p>
            </div>
            <p class="mq-field__hint">
              仅显示本版取材范围内的授权原始片段。
            </p>
            <p
              v-if="evidence?.loading"
              role="status"
            >
              正在读取原文…
            </p>
            <p
              v-else-if="evidence?.error"
              role="alert"
            >
              {{ evidence.error }}<button
                class="mq-btn"
                @click="openEvidence()"
              >
                重试
              </button>
            </p>
            <template v-else>
              <div
                v-if="evidence?.incomplete"
                role="alert"
                class="review-message evidence-incomplete-alert"
                data-testid="mdt-evidence-incomplete"
              >
                部分原文证据未能完整返回（缺少 {{ evidence.missingCount || 0 }}／{{ evidence.requestedCount || 0 }} 条），当前仅展示已返回片段，请重试或核对原始病历。
                <button
                  type="button"
                  class="mq-btn"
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
                  class="mq-soft evidence-entry"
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
                        <template v-else>{{ seg.text }}</template>
                      </template>
                    </p>
                    <p v-else>
                      未找到对应原句。
                    </p>
                  </template>
                  <span v-else>未找到对应原句。</span>
                </section>
              </div>
              <p v-else-if="!evidence?.incomplete">
                未找到对应原句。
              </p>
            </template>
            <div class="evidence-dialog-footer">
              <button
                class="mq-btn"
                @click="cancel"
              >
                关闭
              </button>
            </div>
          </template>
          <template v-else>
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
              版本冲突，材料已更新。重新加载前请先确认是否保留本地未保存的修改。
              <button
                class="mq-btn"
                @click="handleReloadClick"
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
          </template>
        </div>
      </a-modal>

      <!-- 第六部分未保存讨论意见离开保护弹窗 -->
      <a-modal
        :open="!!pendingLeave"
        :width="520"
        wrap-class-name="mq-modal mdt-review-modal"
        :footer="null"
        :mask-closable="false"
        :closable="!busy"
        :keyboard="!busy"
        @cancel="cancelPendingLeave"
      >
        <template #title>
          <div class="review-modal-title">
            <MqIcon name="doc" />第六部分 MDT 讨论意见尚未保存
          </div>
        </template>
        <div
          v-if="pendingLeave"
          class="review-dialog"
          data-testid="mdt-unsaved-leave-dialog"
        >
          <p>
            {{
              conflict
                ? '当前材料已发生版本冲突，无法直接覆盖服务端最新版本；您输入的第 6 部分 MDT 讨论意见已保留。可先复制本地意见，或取消后留在本页核对：'
                : '当前第 6 部分 MDT 讨论意见存在未保存改动。直接离开将丢失本次未保存内容，请选择处理方式：'
            }}
          </p>
          <div
            v-if="conflict"
            role="alert"
            class="review-message"
          >
            版本冲突，材料已更新。您的本地输入已保留，不会自动覆盖其他医生提交的新版本。
          </div>
          <div
            v-else-if="error"
            role="alert"
            class="review-message"
          >
            {{ error }}
          </div>
          <p
            v-if="copyLocalOpinionStatus"
            role="status"
            class="mq-field__hint"
            data-testid="mdt-unsaved-copy-status"
          >
            {{ copyLocalOpinionStatus }}
          </p>
          <div class="review-dialog-actions">
            <button
              type="button"
              class="mq-btn"
              data-testid="mdt-unsaved-cancel"
              :disabled="busy"
              @click="cancelPendingLeave"
            >
              取消
            </button>
            <button
              v-if="conflict && opinionText.trim()"
              type="button"
              class="mq-btn"
              data-testid="mdt-unsaved-copy-local"
              :disabled="busy"
              @click="copyLocalOpinion"
            >
              复制本地意见
            </button>
            <button
              type="button"
              class="mq-btn"
              data-testid="mdt-unsaved-discard-continue"
              :disabled="busy"
              @click="confirmLeaveDiscard"
            >
              放弃未保存意见并继续
            </button>
            <button
              v-if="!conflict"
              type="button"
              class="mq-btn mq-btn--primary"
              data-testid="mdt-unsaved-save-continue"
              :disabled="busy"
              @click="confirmLeaveWithSave"
            >
              {{ busy ? '正在保存…' : '保存意见并继续' }}
            </button>
          </div>
        </div>
      </a-modal>
    </template>
  </main>
</template>
<style scoped src="./styles/mdt-review.css"></style>
