<script lang="ts">
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'

export const mdtIssueLabels: Record<string, string> = {
  citation_unverified: '引用待核',
  number_unverified: '数值待核',
  wording_unverified: '措辞待核',
  directive_unverified: '指令性表述',
}

type Content = MdtDraft['content_json']
type RuleDetail = NonNullable<MdtDraft['rule_details']>[number]

function timelineLines(detail?: RuleDetail) {
  return detail?.timeline.map(({ drug, status, last_seen }) => {
    const label = status === 'active' ? '在用' : status === 'stopped' ? '已停' : '无法判断'
    return [drug, label, '末次记录 ' + formatPaddedQcTaskDateTime(last_seen)].join(' · ')
  })
}

type Row = {
  block: MdtBlock
  label?: string
  question?: Content['discussion_points'][number]
  issue?: Content['issues'][number]
  extra?: boolean
  firstExtra?: boolean
  dept?: string
  firstInDept?: boolean
  isError?: boolean
  ruleDetail?: RuleDetail
}

const rows = (blocks: MdtBlock[]): Row[] => blocks.map((block) => ({ block }))

// 目录、问题定位与正文共用顺序。只读原始表、缺口与医生确认的问题不参与逐句计数。
export function mdtSections(draft: MdtDraft) {
  const d = draft.content_json
  const sections: Array<{ id: string; title: string; rows: Row[] }> = [
    {
      id: '1',
      title: '病情概要',
      rows: [{ block: d.title, label: '一句话病情' }, ...rows(d.summary)],
    },
    { id: '2', title: '诊疗经过', rows: rows(d.course) },
    { id: '3', title: '关键检查检验', rows: rows(d.key_findings) },
    {
      id: '3a',
      title: '数据异常提示',
      rows: d.data_alerts.map((block) => ({ block, isError: block.is_error })),
    },
    { id: '4', title: '诊断与鉴别', rows: rows(d.diagnoses) },
    { id: '5', title: '当前治疗与反应', rows: rows(d.treatment) },
    { id: '6', title: '既往会诊意见', rows: rows(d.prior_consults) },
    {
      id: '7',
      title: '难点与拟讨论问题',
      rows: [
        ...d.issues.flatMap((issue) => [
          {
            block: issue.conflict,
            label: '矛盾与难点',
            issue,
            question: d.discussion_points[issue.point_index - 1],
          },
          ...issue.evidence.map((block, i) => ({ block, label: '依据 ' + (i + 1) })),
        ]),
        ...d.extra_hints.map((block, index) => ({
          block,
          extra: true,
          firstExtra: index === 0,
          label: 'AI 提示 · 可能还需讨论',
        })),
      ],
    },
    {
      id: '7a',
      title: '用药风险提示',
      rows: d.rule_hints.map((block) => ({
        block,
        ruleDetail: draft.rule_details?.find(
          (detail) => !detail.excluded_reason && detail.rule_id === block.rule,
        ),
        label: block.applicable ? '适用，供核对' : '不适用',
      })),
    },
    {
      id: '8',
      title: '各科关注点',
      rows: d.dept_focus.flatMap((group) =>
        group.items.map((block, index) => ({
          block,
          dept: group.dept,
          firstInDept: index === 0,
          label: group.dept + ' · ' + block.check,
        })),
      ),
    },
    { id: '9', title: '资料缺口', rows: [] },
  ]
  return sections.map((section) => ({ ...section, blocks: section.rows.map((row) => row.block) }))
}
</script>

<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch, type ComponentPublicInstance } from 'vue'
import { Button as AButton } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import {
  criticIssueLabels,
  doctorStatus,
  provenanceLabels,
  reviewStatusLabels,
} from './mdtVerificationLabels'

const props = defineProps<{
  draft: MdtDraft
  readonly: boolean
  busy: boolean
  canEvidence: boolean
}>()
const emit = defineEmits<{
  edit: [block: MdtBlock]
  confirm: [block: MdtBlock, issue: string]
  'confirm-section': [sectionId: string]
  evidence: [factIds: string[]]
  acknowledge: [alertId: string]
  adopt: [block: MdtBlock]
}>()

const content = computed(() => props.draft.content_json)
const sections = computed(() => mdtSections(props.draft))
const criticHintsByBlock = computed(() => {
  const map = new Map<string, string[]>()
  for (const hint of props.draft.critic_hints || []) {
    if (!hint?.block_id) continue
    const labels = (hint.issue_types || [])
      .map((code) => criticIssueLabels[code])
      .filter((label): label is string => Boolean(label))
    const text = labels.length ? labels.join('、') : '请对照原文复核语义'
    const list = map.get(hint.block_id) || []
    list.push(text)
    map.set(hint.block_id, list)
  }
  return map
})
const origins = { ai: '来自补充建议', consultation: '来自会诊申请', doctor: '医生拟题' }
const emptyGroups = computed(() => content.value.dept_focus.filter((group) => !group.items.length))
const excludedRules = computed(
  () => props.draft.rule_details?.filter((item) => item.excluded_reason) || [],
)
const showExcluded = ref(false)
const folded = reactive(new Set<string>())
const hiddenRows = reactive(new Set<string>())

watch(
  () => props.draft.material_id,
  () => {
    showExcluded.value = false
    folded.clear()
    hiddenRows.clear()
    for (const alert of content.value.data_alerts) {
      if (!alert.is_error) hiddenRows.add(alert.block_id)
    }
  },
  { immediate: true },
)

function toggle(set: Set<string>, id: string) {
  if (set.has(id)) set.delete(id)
  else set.add(id)
}

const articleEl = ref<HTMLElement>()
const targets = new Map<string, HTMLElement>()
function target(key: string, element: Element | ComponentPublicInstance | null) {
  if (element instanceof HTMLElement) targets.set(key, element)
  else targets.delete(key)
}

async function focusSection(sectionId: string, blockId?: string) {
  folded.delete(sectionId)
  if (blockId) hiddenRows.delete(blockId)
  await nextTick()
  const element = (blockId && targets.get(blockId)) || targets.get(sectionId)
  element?.focus({ preventScroll: true })
  element?.scrollIntoView?.({ block: blockId ? 'center' : 'start' })
}

function getChapterElements(): HTMLElement[] {
  if (!articleEl.value) return []
  return Array.from(articleEl.value.querySelectorAll<HTMLElement>('.chapter[data-section]'))
}

defineExpose({ focusSection, getChapterElements })

function references(block: MdtBlock) {
  return [block.alert, block.rule, ...(block.fact_ids || [])].filter((id): id is string => !!id)
}

function canConfirm(block: MdtBlock, issue: string) {
  return (
    !props.readonly &&
    !block.verification_issues.includes('directive_unverified') &&
    props.draft.block_actions?.[block.block_id]?.confirmable_issues.includes(issue)
  )
}

function flagClass(flag?: string) {
  if (['H', 'HH', '↑', '偏高'].includes(flag || '')) return 'is-high'
  if (['L', 'LL', '↓', '偏低'].includes(flag || '')) return 'is-low'
  return ''
}

function flagSymbol(flag?: string) {
  if (['H', 'HH', '偏高'].includes(flag || '')) return '↑ '
  if (['L', 'LL', '偏低'].includes(flag || '')) return '↓ '
  return ''
}

const ROUTINE_AI_SUMMARY_NOTE = 'AI 归纳内容，请医生核对原引文后审阅确认'

function isRoutineAiPending(block: MdtBlock, isError?: boolean) {
  if (isError || block.review_status !== 'pending_review') return false
  const issues = block.verification_issues || []
  if (issues.length !== 1 || issues[0] !== 'wording_unverified') return false
  // 仅当提示文案为空或严格等于常规默认归纳提示时收归章节级提醒；任何专项核实提示一律保留在句级展示，不靠关键词维护
  const notes = (block.verification_notes || []).map((note) => note.trim()).filter(Boolean)
  return notes.every((note) => note === ROUTINE_AI_SUMMARY_NOTE)
}

function shouldShowReviewStatusTag(block: MdtBlock, isError?: boolean) {
  if (!block.review_status || !reviewStatusLabels[block.review_status]) return false
  // 客观事实去掉常态绿色角标，常规 AI 归纳待审改由章节级审核提醒承载
  if (block.review_status === 'data_consistent') return false
  if (isRoutineAiPending(block, isError)) return false
  return true
}

function shouldShowReasons(block: MdtBlock, isError?: boolean) {
  if (!block.verification_issues?.length) return false
  if (isRoutineAiPending(block, isError)) return false
  return true
}

function sectionPendingCount(sectionKey: string) {
  return props.draft.section_actions?.[sectionKey]?.pending_block_ids?.length || 0
}

function sectionBlockedReason(sectionKey: string) {
  return props.draft.section_actions?.[sectionKey]?.blocked_reason || ''
}

function collapsedHintLabel(block: MdtBlock, extra?: boolean) {
  if (!extra) return '真实病情变化'
  if (block.review_status === 'hard_conflict' || block.review_status === 'evidence_stale') {
    return '已收起的 AI 提示（含冲突未处理，收起不解除签署校验）'
  }
  if (block.verification_issues?.length) {
    return '已收起的 AI 提示（含待审阅项，收起不解除签署校验）'
  }
  return '已收起的 AI 提示'
}

function sentenceTone(block: MdtBlock, isError?: boolean) {
  if (
    block.review_status === 'hard_conflict' ||
    block.verification_issues?.includes('directive_unverified') ||
    (isError && !block.acknowledged)
  ) {
    return 'danger'
  }
  if (
    block.review_status === 'evidence_stale' ||
    block.verification_issues?.some(
      (code) => code === 'citation_unverified' || code === 'number_unverified',
    )
  ) {
    return 'warning'
  }
  if (block.review_status === 'pending_review' || block.verification_issues?.length) {
    return 'pending'
  }
  return 'ok'
}

const examRows = computed(() =>
  content.value.exams.map((row) => ({
    id: row.fact_id,
    examName: row.exam_name || '未命名检查',
    reportTime: formatPaddedQcTaskDateTime(row.report_time),
    conclusion: row.conclusion || '—',
  })),
)

const labRows = computed(() =>
  content.value.labs.map((row) => ({
    id: row.fact_id,
    itemName: row.item_name || row.item_code || '—',
    reportTime: formatPaddedQcTaskDateTime(row.report_time),
    value: row.value || '—',
    unit: row.unit || '',
    abnormalIndicator: row.abnormal_indicator || '',
    flag: flagClass(row.abnormal_indicator),
    referenceRange: row.reference_range || '—',
  })),
)

const orderRows = computed(() =>
  content.value.orders.map((row) => ({
    id: row.fact_id,
    drugName: row.drug_name || '—',
    dosage: [[row.dose, row.unit].filter(Boolean).join(' '), row.route, row.frequency]
      .filter(Boolean)
      .join(' · ') || '—',
    prescribedAt: formatPaddedQcTaskDateTime(row.prescribed_datetime),
  })),
)

function sectionHasStructuredData(sectionId: string) {
  if (sectionId === '3') return examRows.value.length > 0 || labRows.value.length > 0
  if (sectionId === '5') return orderRows.value.length > 0
  return false
}
</script>

<template>
  <article
    ref="articleEl"
    class="mq-card mq-card--padded material-body"
    aria-label="讨论材料正文"
  >
    <section
      v-for="section in sections"
      :key="section.id"
      class="chapter"
      :data-section="section.id"
    >
      <div class="chapter-head">
        <h3>
          <button
            :ref="(el) => target(section.id, el)"
            class="chapter-toggle"
            type="button"
            :aria-expanded="!folded.has(section.id)"
            @click="toggle(folded, section.id)"
          >
            <span class="chapter-number">{{ section.id }}</span>
            {{ section.title }}
            <small>{{ folded.has(section.id) ? '展开' : '收起' }}</small>
          </button>
        </h3>
        <span
          v-if="section.id !== '7' && section.id !== '8' && sectionBlockedReason(section.id)"
          class="mq-status mq-status--danger section-blocker-cue"
          data-testid="mdt-section-blocker"
          :data-section="section.id"
        >
          {{ sectionBlockedReason(section.id) }}
        </span>
        <span
          v-else-if="section.id !== '7' && section.id !== '8' && sectionPendingCount(section.id) > 0"
          class="mq-status sentence-chip--pending section-ai-cue"
          data-testid="mdt-section-ai-cue"
          :data-section="section.id"
        >
          AI 归纳 · 待审阅 {{ sectionPendingCount(section.id) }} 句
        </span>
        <button
          v-if="
            !readonly &&
              section.id !== '7' &&
              section.id !== '8' &&
              draft.section_actions?.[section.id]?.can_confirm &&
              !folded.has(section.id)
          "
          type="button"
          class="mq-btn section-confirm-btn"
          data-testid="mdt-section-confirm"
          :data-section="section.id"
          :disabled="busy"
          @click="emit('confirm-section', section.id)"
        >
          审阅确认本节（{{ draft.section_actions[section.id].pending_block_ids.length }}）
        </button>
        <button
          v-else-if="
            !readonly &&
              section.id !== '7' &&
              section.id !== '8' &&
              draft.section_actions?.[section.id]?.can_confirm &&
              folded.has(section.id)
          "
          type="button"
          class="mq-btn section-confirm-btn"
          data-testid="mdt-section-unfold"
          :data-section="section.id"
          @click="folded.delete(section.id)"
        >
          展开并审阅（{{ draft.section_actions[section.id].pending_block_ids.length }}）
        </button>
      </div>
      <template v-if="!folded.has(section.id)">
        <div
          v-for="{
            block,
            label,
            extra,
            firstExtra,
            dept,
            firstInDept,
            isError,
            question,
            issue,
            ruleDetail,
          } in section.rows"
          :key="block.block_id"
          :ref="(el) => target(block.block_id, el)"
          :data-block-id="block.block_id"
          :data-review-status="block.review_status || undefined"
          tabindex="-1"
          class="sentence"
          :class="[
            `sentence--${sentenceTone(block, isError)}`,
            {
              'sentence--routine-ai': isRoutineAiPending(block, isError),
              'has-warning': sentenceTone(block, isError) === 'danger' || sentenceTone(block, isError) === 'warning',
            },
          ]"
        >
          <div
            v-if="firstExtra && (sectionBlockedReason('7:extra') || sectionPendingCount('7:extra') > 0)"
            class="group-confirm-bar"
          >
            <span
              v-if="sectionBlockedReason('7:extra')"
              class="mq-status mq-status--danger section-blocker-cue"
              data-testid="mdt-section-blocker"
              data-section="7:extra"
            >
              {{ sectionBlockedReason('7:extra') }}
            </span>
            <span
              v-else-if="sectionPendingCount('7:extra') > 0"
              class="mq-status sentence-chip--pending section-ai-cue"
              data-testid="mdt-section-ai-cue"
              data-section="7:extra"
            >
              AI 归纳 · 补充提示待审阅 {{ sectionPendingCount('7:extra') }} 句
            </span>
            <button
              v-if="!readonly && draft.section_actions?.['7:extra']?.can_confirm"
              type="button"
              class="mq-btn section-confirm-btn"
              data-testid="mdt-section-confirm"
              data-section="7:extra"
              :disabled="busy"
              @click="emit('confirm-section', '7:extra')"
            >
              审阅确认补充提示（{{ draft.section_actions['7:extra'].pending_block_ids.length }}）
            </button>
          </div>
          <div
            v-if="firstInDept && dept && (sectionBlockedReason('8:dept:' + dept) || sectionPendingCount('8:dept:' + dept) > 0)"
            class="group-confirm-bar"
          >
            <span
              v-if="sectionBlockedReason('8:dept:' + dept)"
              class="mq-status mq-status--danger section-blocker-cue"
              data-testid="mdt-section-blocker"
              :data-section="'8:dept:' + dept"
            >
              {{ sectionBlockedReason('8:dept:' + dept) }}
            </span>
            <span
              v-else-if="sectionPendingCount('8:dept:' + dept) > 0"
              class="mq-status sentence-chip--pending section-ai-cue"
              data-testid="mdt-section-ai-cue"
              :data-section="'8:dept:' + dept"
            >
              AI 归纳 · {{ dept }}待审阅 {{ sectionPendingCount('8:dept:' + dept) }} 句
            </span>
            <button
              v-if="!readonly && draft.section_actions?.['8:dept:' + dept]?.can_confirm"
              type="button"
              class="mq-btn section-confirm-btn"
              data-testid="mdt-section-confirm"
              :data-section="'8:dept:' + dept"
              :disabled="busy"
              @click="emit('confirm-section', '8:dept:' + dept)"
            >
              审阅确认 {{ dept }}（{{ draft.section_actions['8:dept:' + dept].pending_block_ids.length }}）
            </button>
          </div>
          <a-button
            v-if="isError === false || hiddenRows.has(block.block_id)"
            type="link"
            :aria-expanded="!hiddenRows.has(block.block_id)"
            @click="toggle(hiddenRows, block.block_id)"
          >
            {{ collapsedHintLabel(block, extra) }} ·
            {{ hiddenRows.has(block.block_id) ? '展开' : '收起' }}
          </a-button>
          <template v-if="!hiddenRows.has(block.block_id)">
            <div
              v-if="question && issue"
              class="mq-soft question"
            >
              <div class="question-head">
                <strong>问题 {{ issue.point_index }} · {{ question.text }}</strong>
                <div class="question-head-actions">
                  <span
                    v-if="sectionBlockedReason('7:issue:' + issue.point_index)"
                    class="mq-status mq-status--danger section-blocker-cue"
                    data-testid="mdt-section-blocker"
                    :data-section="'7:issue:' + issue.point_index"
                  >
                    {{ sectionBlockedReason('7:issue:' + issue.point_index) }}
                  </span>
                  <span
                    v-else-if="sectionPendingCount('7:issue:' + issue.point_index) > 0"
                    class="mq-status sentence-chip--pending section-ai-cue"
                    data-testid="mdt-section-ai-cue"
                    :data-section="'7:issue:' + issue.point_index"
                  >
                    AI 归纳 · 待审阅 {{ sectionPendingCount('7:issue:' + issue.point_index) }} 句
                  </span>
                  <button
                    v-if="
                      !readonly &&
                        draft.section_actions?.['7:issue:' + issue.point_index]?.can_confirm
                    "
                    type="button"
                    class="mq-btn section-confirm-btn"
                    data-testid="mdt-section-confirm"
                    :data-section="'7:issue:' + issue.point_index"
                    :disabled="busy"
                    @click="emit('confirm-section', '7:issue:' + issue.point_index)"
                  >
                    审阅确认本题（{{
                      draft.section_actions['7:issue:' + issue.point_index].pending_block_ids.length
                    }}）
                  </button>
                </div>
              </div>
              <div>
                <span class="mq-status">{{ origins[question.origin] }}</span>
                应答科室 · {{ issue.ask_departments.join('、') || '未指定' }}
              </div>
            </div>
            <h4 v-if="ruleDetail">
              {{ ruleDetail.name }}
            </h4>
            <div class="sentence-meta">
              <strong
                v-if="label"
                class="sentence-label"
              >{{ label }}</strong>
              <span
                v-if="isError"
                class="mq-status mq-status--danger"
              >疑为记录错误 · {{ block.acknowledged ? '已阅' : '未阅' }}</span>
              <span
                v-if="block.source && block.source !== block.text"
                class="mq-status sentence-chip"
              >{{ block.source }}</span>
              <span
                v-if="block.provenance && provenanceLabels[block.provenance]"
                class="mq-status provenance-tag sentence-chip"
                :data-provenance="block.provenance"
              >{{ provenanceLabels[block.provenance] }}</span>
              <span
                v-else-if="block.inferred"
                class="mq-status sentence-chip"
              >AI 归纳</span>
              <span
                v-if="shouldShowReviewStatusTag(block, isError)"
                class="mq-status review-status-tag"
                :class="{
                  'mq-status--danger': block.review_status === 'hard_conflict',
                  'mq-status--warning': block.review_status === 'evidence_stale',
                  'mq-status--success': block.review_status === 'approved',
                  'sentence-chip--pending': block.review_status === 'pending_review',
                }"
                :data-review-status="block.review_status"
              >{{ reviewStatusLabels[block.review_status!] }}</span>
              <span
                v-else-if="!block.review_status && doctorStatus[block.verification_status]"
                class="mq-status mq-status--success"
              >{{ doctorStatus[block.verification_status] }}</span>
            </div>
            <p class="sentence-text">
              <span :class="{ 'mq-status': block.text === '病历未见' }">{{ block.text }}</span>
            </p>
            <p
              v-for="(line, index) in timelineLines(ruleDetail)"
              :key="index"
              class="drug-event"
            >
              {{ line }}
            </p>
            <small v-if="isError">疑错值不作为证据，标记已阅不会改变这一限制。</small>
            <div
              v-if="shouldShowReasons(block, isError)"
              class="reasons"
              :class="`reasons--${sentenceTone(block, isError)}`"
              :title="block.verification_notes.join('；')"
            >
              <div class="actions">
                <span
                  v-for="code in block.verification_issues"
                  :key="code"
                  class="issue"
                >
                  <span
                    class="mq-status"
                    :class="{
                      'mq-status--danger': code === 'directive_unverified',
                      'mq-status--warning':
                        code === 'citation_unverified' || code === 'number_unverified',
                      'sentence-chip--pending': code === 'wording_unverified',
                    }"
                  >{{ mdtIssueLabels[code] || '待确认' }}</span>
                  <a-button
                    v-if="canConfirm(block, code)"
                    type="link"
                    :disabled="busy"
                    @click="emit('confirm', block, code)"
                  >
                    确认无误
                  </a-button>
                </span>
              </div>
              <p
                v-for="note in block.verification_notes"
                :key="note"
                class="reason-note"
              >
                {{ note }}
              </p>
            </div>
            <p
              v-for="(hintText, index) in criticHintsByBlock.get(block.block_id) || []"
              :key="'critic-' + index"
              class="critic-hint"
              data-testid="mdt-critic-hint"
            >
              辅助审校提示（仅供参考）：{{ hintText }}
            </p>
            <div class="actions sentence-actions">
              <a-button
                v-if="canEvidence && references(block).length"
                type="link"
                :disabled="busy"
                @click="emit('evidence', references(block))"
              >
                <MqIcon
                  name="doc"
                  :size="15"
                />查看原文
              </a-button>
              <template v-if="!readonly">
                <a-button
                  type="text"
                  :disabled="busy"
                  @click="emit('edit', block)"
                >
                  修改此句
                </a-button>
                <button
                  v-if="isError && !block.acknowledged && block.alert"
                  class="mq-btn"
                  type="button"
                  :disabled="busy"
                  @click="emit('acknowledge', block.alert)"
                >
                  标记已阅
                </button>
                <template v-if="extra">
                  <button
                    v-if="draft.permissions?.can_regenerate"
                    class="mq-btn"
                    type="button"
                    :disabled="busy"
                    @click="emit('adopt', block)"
                  >
                    采纳并返回设置
                  </button>
                  <a-button
                    type="text"
                    :disabled="busy"
                    @click="hiddenRows.add(block.block_id)"
                  >
                    收起提示
                  </a-button>
                </template>
              </template>
            </div>
          </template>
        </div>

        <div
          v-if="section.id === '3' && examRows.length"
          class="records"
        >
          <h4>
            检查报告 <small>原始记录 · {{ examRows.length }} 条</small>
          </h4>
          <div
            role="region"
            aria-label="检查报告"
            class="exam-card-list"
          >
            <article
              v-for="row in examRows"
              :key="row.id"
              class="exam-card"
              :data-evidence-context="`${row.examName}（${row.reportTime}）：${row.conclusion}`"
            >
              <div class="exam-card-head">
                <div class="exam-card-title">
                  <strong>{{ row.examName }}</strong>
                  <span class="exam-card-time mq-mono">{{ row.reportTime }}</span>
                </div>
                <a-button
                  v-if="canEvidence"
                  type="link"
                  :disabled="busy"
                  @click="emit('evidence', [row.id])"
                >
                  <MqIcon
                    name="doc"
                    :size="15"
                  />查看原文
                </a-button>
              </div>
              <p class="exam-card-conclusion">
                {{ row.conclusion }}
              </p>
            </article>
          </div>
        </div>

        <div
          v-if="section.id === '3' && labRows.length"
          class="records"
        >
          <h4>
            检验趋势 <small>原始记录 · {{ labRows.length }} 条</small>
          </h4>
          <div
            tabindex="0"
            role="region"
            aria-label="检验趋势"
            class="table-scroll"
          >
            <table class="mq-table lab-table">
              <thead>
                <tr>
                  <th scope="col">
                    检验项目
                  </th>
                  <th scope="col">
                    报告时间
                  </th>
                  <th scope="col">
                    结果
                  </th>
                  <th scope="col">
                    参考范围
                  </th>
                  <th
                    v-if="canEvidence"
                    scope="col"
                  >
                    来源
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in labRows"
                  :key="row.id"
                  :class="row.flag"
                  :data-evidence-context="`${row.itemName}（${row.reportTime}）：${row.value} ${row.unit}`"
                >
                  <td class="col-item-name">
                    {{ row.itemName }}
                  </td>
                  <td class="col-time mq-mono">
                    {{ row.reportTime }}
                  </td>
                  <td class="col-result">
                    <span class="lab-value">{{ row.value }}</span>
                    <span
                      v-if="row.unit"
                      class="lab-unit"
                    >{{ row.unit }}</span>
                    <span
                      v-if="row.abnormalIndicator && row.abnormalIndicator !== 'N'"
                      class="lab-flag"
                      :class="row.flag"
                    >{{ flagSymbol(row.abnormalIndicator) }}{{ row.abnormalIndicator }}</span>
                  </td>
                  <td class="col-ref">
                    {{ row.referenceRange }}
                  </td>
                  <td
                    v-if="canEvidence"
                    class="col-action"
                  >
                    <a-button
                      type="link"
                      :disabled="busy"
                      @click="emit('evidence', [row.id])"
                    >
                      <MqIcon
                        name="doc"
                        :size="15"
                      />查看原文
                    </a-button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div
          v-if="section.id === '5' && orderRows.length"
          class="records"
        >
          <h4>
            在用长期医嘱 <small>原始记录 · {{ orderRows.length }} 条</small>
          </h4>
          <div
            tabindex="0"
            role="region"
            aria-label="在用长期医嘱"
            class="table-scroll"
          >
            <table class="mq-table order-table">
              <thead>
                <tr>
                  <th scope="col">
                    药品
                  </th>
                  <th scope="col">
                    用法用量
                  </th>
                  <th scope="col">
                    开立时间
                  </th>
                  <th
                    v-if="canEvidence"
                    scope="col"
                  >
                    来源
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in orderRows"
                  :key="row.id"
                  :data-evidence-context="`${row.drugName}（${row.dosage}）`"
                >
                  <td class="col-item-name">
                    {{ row.drugName }}
                  </td>
                  <td class="col-dosage">
                    {{ row.dosage }}
                  </td>
                  <td class="col-time mq-mono">
                    {{ row.prescribedAt }}
                  </td>
                  <td
                    v-if="canEvidence"
                    class="col-action"
                  >
                    <a-button
                      type="link"
                      :disabled="busy"
                      @click="emit('evidence', [row.id])"
                    >
                      <MqIcon
                        name="doc"
                        :size="15"
                      />查看原文
                    </a-button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <aside
          v-if="section.id === '7a' && excludedRules.length"
          class="mq-soft exclusions"
          aria-label="用药规则排除说明"
        >
          <a-button
            type="link"
            :aria-expanded="showExcluded"
            @click="showExcluded = !showExcluded"
          >
            {{ showExcluded ? '收起' : '展开' }}程序排除项 · {{ excludedRules.length }} 条
          </a-button>
          <small>仅供审核，不计入正文</small>
          <template v-if="showExcluded">
            <div
              v-for="item in excludedRules"
              :key="item.rule_id"
            >
              <h4>{{ item.name }}</h4>
              <p>{{ item.excluded_reason }}</p>
              <p
                v-for="(line, index) in timelineLines(item)"
                :key="index"
                class="drug-event"
              >
                {{ line }}
              </p>
              <a-button
                v-if="canEvidence"
                type="link"
                :disabled="busy"
                @click="emit('evidence', [item.rule_id])"
              >
                <MqIcon
                  name="doc"
                  :size="15"
                />查看原文
              </a-button>
            </div>
          </template>
        </aside>
        <template v-else-if="section.id === '8' && emptyGroups.length">
          <p
            v-for="group in emptyGroups"
            :key="group.dept"
          >
            {{ group.dept }} · {{ group.empty_reason || '未列出专科要点' }}
          </p>
        </template>
        <div
          v-else-if="section.id === '9'"
          class="gaps"
        >
          <h4>质控缺口</h4>
          <p
            v-for="gap in content.gaps.qc"
            :key="gap"
          >
            {{ gap }}
          </p>
          <small v-if="!content.gaps.qc.length">本稿未列出质控缺口。</small>
          <h4>科室清单未见项</h4>
          <p
            v-for="gap in content.gaps.department_checklist"
            :key="gap"
          >
            {{ gap }}
          </p>
          <small v-if="!content.gaps.department_checklist.length">本稿未列出清单缺项。</small>
          <h4 v-if="content.warnings.length">
            取材与成稿提示
          </h4>
          <p
            v-for="warning in content.warnings"
            :key="warning"
            class="warning"
          >
            {{ warning }}
          </p>
        </div>
        <small
          v-else-if="!section.rows.length && !sectionHasStructuredData(section.id)"
        >本稿未列出相关条目。</small>
      </template>
    </section>
  </article>
</template>

<style scoped>
.material-body {
  min-width: 0;
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  line-height: 1.75;
  overflow-wrap: anywhere;
}

.chapter {
  min-width: 0;
  padding-block: 10px;
}

.chapter + .chapter {
  border-top: 1px solid var(--mq-border);
}

h3,
p {
  margin: 0;
}

.chapter-head {
  display: flex;
  align-items: center;
  gap: 12px;
}

.chapter-head h3 {
  flex: 1;
  min-width: 0;
}

.section-confirm-btn {
  flex-shrink: 0;
}

.section-ai-cue,
.section-blocker-cue {
  flex-shrink: 0;
}

.question-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.group-confirm-bar,
.question-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.critic-hint {
  margin-top: 6px;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
}

.chapter-toggle {
  scroll-margin-top: 68px;
  display: flex;
  align-items: center;
  width: 100%;
  min-height: 40px;
  padding: 0;
  border: none;
  background: none;
  color: var(--mq-text-primary);
  font-size: var(--mq-font-16);
  font-weight: 600;
  cursor: pointer;
}

.chapter-number {
  min-width: 2em;
  text-align: left;
  color: var(--mq-brand-600);
  font-family: var(--mq-font-mono);
}

small {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  font-weight: 400;
}

.chapter-toggle small {
  margin-left: auto;
}

.sentence {
  margin-block: 8px;
  padding: 10px 14px;
  border: 1px solid var(--mq-border);
  border-inline-start: 3px solid transparent;
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  transition: border-color 140ms ease, background-color 140ms ease;
}

.sentence--ok {
  border-color: transparent;
  background: transparent;
  padding-inline: 10px;
}

.sentence--pending {
  border-color: var(--mq-border);
  border-inline-start-color: var(--mq-brand-400);
  background: var(--mq-bg-surface);
}

.sentence--routine-ai {
  border-color: transparent;
  border-inline-start-color: var(--mq-brand-200);
  background: transparent;
  padding-inline: 10px;
}

.sentence--warning {
  border-color: var(--mq-warning-border);
  border-inline-start-color: var(--mq-warning-icon);
  background: var(--mq-warning-bg);
}

.sentence--danger {
  border-color: var(--mq-danger-border);
  border-inline-start-color: var(--mq-danger-icon);
  background: var(--mq-danger-bg);
}

.sentence-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 4px;
}

.sentence-label {
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
  margin-inline-end: 2px;
}

.sentence-chip {
  background: var(--mq-neutral-bg);
  color: var(--mq-neutral-text);
  border-color: transparent;
}

.sentence-chip--pending {
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
  border-color: var(--mq-info-border);
}

.sentence-text {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  line-height: 1.75;
  white-space: pre-wrap;
}

.sentence:focus,
.chapter-toggle:focus,
.table-scroll:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 2px;
}

.exclusions {
  padding: 8px 12px;
}

.drug-event {
  padding-inline-start: 10px;
  border-inline-start: 2px solid var(--mq-border);
  margin-top: 4px;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  font-variant-numeric: tabular-nums;
}

.chapter-toggle:hover small {
  color: var(--mq-brand-600);
}

.question {
  padding: 10px 14px;
  margin-bottom: 10px;
}

.question div {
  margin-top: 4px;
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
}

.reasons {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--mq-border);
  font-size: var(--mq-font-12);
}

.reasons--pending {
  color: var(--mq-text-secondary);
}

.reasons--warning {
  color: var(--mq-warning-text);
}

.reasons--danger {
  color: var(--mq-danger-text);
}

.reason-note {
  margin-top: 2px;
  line-height: 1.55;
}

.warning {
  margin-top: 6px;
  color: var(--mq-warning-text);
  font-size: var(--mq-font-13);
}

.actions,
.issue {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
}

.sentence-actions {
  margin-top: 4px;
}

.material-body :deep(.ant-btn) {
  display: inline-flex;
  align-items: center;
  min-height: 30px;
  gap: 4px;
  padding-inline: 4px;
  font-size: var(--mq-font-13);
}

.records,
.gaps {
  min-width: 0;
  margin-top: 12px;
  padding-inline: 4px;
}

h4 {
  margin: 10px 0 8px;
  font-size: var(--mq-font-14);
  font-weight: 600;
  color: var(--mq-text-primary);
}

h4 small {
  margin-left: 8px;
}

.exam-card-list {
  display: grid;
  gap: 10px;
}

.exam-card {
  padding: 12px 16px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  display: grid;
  gap: 6px;
}

.exam-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.exam-card-title {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.exam-card-title strong {
  font-size: var(--mq-font-14);
  color: var(--mq-text-primary);
}

.exam-card-time {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  font-variant-numeric: tabular-nums;
}

.exam-card-conclusion {
  font-size: var(--mq-font-14);
  color: var(--mq-text-primary);
  line-height: 1.7;
  white-space: pre-wrap;
}

.table-scroll {
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  font-variant-numeric: tabular-nums;
}

.mq-table {
  width: 100%;
  border-collapse: collapse;
}

.mq-table th,
.mq-table td {
  padding: 9px 9px;
  text-align: left;
  vertical-align: middle;
  border-bottom: 1px solid var(--mq-border);
}

.mq-table tbody tr:last-child td {
  border-bottom: 0;
}

.mq-table th {
  font-size: var(--mq-font-12);
  font-weight: 600;
  color: var(--mq-text-secondary);
  background: var(--mq-table-header-bg);
  white-space: nowrap;
}

.mq-table tbody tr:hover {
  background: var(--mq-table-row-hover-bg);
}

.col-item-name {
  font-weight: 600;
  color: var(--mq-text-primary);
  min-width: 84px;
  max-width: 180px;
  white-space: normal;
  word-break: break-word;
}

.col-time {
  white-space: nowrap;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.col-result {
  min-width: 100px;
  white-space: normal;
  font-variant-numeric: tabular-nums;
}

.lab-value {
  font-weight: 700;
  font-size: var(--mq-font-14);
}

.lab-unit {
  margin-left: 4px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.lab-flag {
  display: inline-flex;
  align-items: center;
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: var(--mq-radius-tag);
  font-size: var(--mq-font-12);
  font-weight: 600;
  white-space: nowrap;
  background: var(--mq-neutral-bg);
  color: var(--mq-neutral-text);
}

.lab-flag.is-high {
  background: var(--mq-danger-bg);
  color: var(--mq-danger-text);
}

.lab-flag.is-low {
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
}

.col-ref {
  min-width: 72px;
  max-width: 150px;
  white-space: normal;
  word-break: break-word;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.col-dosage {
  color: var(--mq-text-primary);
}

.col-action {
  white-space: nowrap;
  width: 1%;
}

.lab-table tr.is-high .lab-value {
  color: var(--mq-danger-text);
}

.lab-table tr.is-low .lab-value {
  color: var(--mq-info-text);
}

@media (max-width: 900px) {
  .material-body {
    padding: 12px 16px;
  }
  .records,
  .gaps {
    padding-inline: 0;
  }
}
</style>
