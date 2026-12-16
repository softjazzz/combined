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

defineExpose({ focusSection })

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

// 原始表保持逐行对应，展示报告给出的单位、范围和异常标志，不推算临床结论。
const tables = computed(() => {
  const { labs, exams, orders } = content.value
  return [
    {
      section: '3',
      title: '检查报告',
      columns: ['报告时间', '项目', '检查结论'],
      rows: exams.map((row) => ({
        id: row.fact_id,
        flag: '',
        cells: [formatPaddedQcTaskDateTime(row.report_time), row.exam_name, row.conclusion],
      })),
    },
    {
      section: '3',
      title: '检验趋势',
      columns: ['报告时间', '项目', '结果', '单位', '异常标志', '参考范围'],
      rows: labs.map((row) => ({
        id: row.fact_id,
        flag: flagClass(row.abnormal_indicator),
        cells: [
          formatPaddedQcTaskDateTime(row.report_time),
          row.item_name || row.item_code,
          row.value,
          row.unit,
          row.abnormal_indicator,
          row.reference_range,
        ],
      })),
    },
    {
      section: '5',
      title: '在用长期医嘱',
      columns: ['开立时间', '药品', '剂量', '单位', '途径', '频次'],
      rows: orders.map((row) => ({
        id: row.fact_id,
        flag: '',
        cells: [
          formatPaddedQcTaskDateTime(row.prescribed_datetime),
          row.drug_name,
          row.dose,
          row.unit,
          row.route,
          row.frequency,
        ],
      })),
    },
  ].filter((table) => table.rows.length)
})
</script>

<template>
  <article
    class="mq-card mq-card--padded material-body"
    aria-label="讨论材料正文"
  >
    <section
      v-for="section in sections"
      :key="section.id"
      class="chapter"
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
          tabindex="-1"
          class="sentence"
          :class="{
            'has-warning': block.verification_issues?.length || (isError && !block.acknowledged),
          }"
        >
          <div
            v-if="firstExtra && !readonly && draft.section_actions?.['7:extra']?.can_confirm"
            class="group-confirm-bar"
          >
            <button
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
            v-if="firstInDept && dept && !readonly && draft.section_actions?.['8:dept:' + dept]?.can_confirm"
            class="group-confirm-bar"
          >
            <button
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
            {{ extra ? '已忽略的 AI 提示' : '真实病情变化' }} ·
            {{ hiddenRows.has(block.block_id) ? '展开' : '收起' }}
          </a-button>
          <template v-if="!hiddenRows.has(block.block_id)">
            <div
              v-if="question && issue"
              class="mq-soft question"
            >
              <div class="question-head">
                <strong>问题 {{ issue.point_index }} · {{ question.text }}</strong>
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
              <div>
                <span class="mq-status">{{ origins[question.origin] }}</span>
                应答科室 · {{ issue.ask_departments.join('、') || '未指定' }}
              </div>
            </div>
            <h4 v-if="ruleDetail">
              {{ ruleDetail.name }}
            </h4>
            <p>
              <strong v-if="label">{{ label }}</strong>
              <span
                v-if="isError"
                class="mq-status mq-status--warning"
              >疑为记录错误 · {{ block.acknowledged ? '已阅' : '未阅' }}</span>
              <span
                v-if="block.source && block.source !== block.text"
                class="mq-status"
              >{{
                block.source
              }}</span>
              <span
                v-if="block.provenance && provenanceLabels[block.provenance]"
                class="mq-status provenance-tag"
                :data-provenance="block.provenance"
              >{{ provenanceLabels[block.provenance] }}</span>
              <span
                v-else-if="block.inferred"
                class="mq-status"
              >AI 归纳</span>
              <span
                v-if="block.review_status && reviewStatusLabels[block.review_status]"
                class="mq-status review-status-tag"
                :class="{
                  'mq-status--warning':
                    block.review_status === 'hard_conflict' ||
                    block.review_status === 'evidence_stale',
                }"
                :data-review-status="block.review_status"
              >{{ reviewStatusLabels[block.review_status] }}</span>
              <span
                v-else-if="doctorStatus[block.verification_status]"
                class="mq-status"
              >{{
                doctorStatus[block.verification_status]
              }}</span>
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
              v-if="block.verification_issues?.length"
              class="reasons"
              :title="block.verification_notes.join('；')"
            >
              <p
              v-for="(hintText, index) in criticHintsByBlock.get(block.block_id) || []"
              :key="'critic-' + index"
              class="critic-hint"
              data-testid="mdt-critic-hint"
            >
              辅助审校提示（仅供参考）：{{ hintText }}
            </p>
            <div class="actions">
                <span
                  v-for="code in block.verification_issues"
                  :key="code"
                  class="issue"
                >
                  <span class="mq-status mq-status--warning">{{
                    mdtIssueLabels[code] || '待确认'
                  }}</span>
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
            <div class="actions">
              <a-button
                v-if="canEvidence && references(block).length"
                type="link"
                :disabled="busy"
                @click="emit('evidence', references(block))"
              >
                <MqIcon
                  name="doc"
                  :size="16"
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
                    忽略
                  </a-button>
                </template>
              </template>
            </div>
          </template>
        </div>
        <div
          v-for="table in tables.filter((item) => item.section === section.id)"
          :key="table.title"
          class="records"
        >
          <h4>
            {{ table.title }} <small>原始记录 · {{ table.rows.length }} 条</small>
          </h4>
          <div
            tabindex="0"
            role="region"
            :aria-label="table.title"
            class="table-scroll"
          >
            <table class="mq-table">
              <thead>
                <tr>
                  <th
                    v-for="column in table.columns"
                    :key="column"
                    scope="col"
                  >
                    {{ column }}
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
                  v-for="row in table.rows"
                  :key="row.id"
                  :class="row.flag"
                >
                  <td
                    v-for="(cell, index) in row.cells"
                    :key="index"
                  >
                    {{ cell === '' || cell == null ? '—' : cell }}
                  </td>
                  <td v-if="canEvidence">
                    <a-button
                      type="link"
                      :disabled="busy"
                      @click="emit('evidence', [row.id])"
                    >
                      <MqIcon
                        name="doc"
                        :size="16"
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
                  :size="16"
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
          v-else-if="!section.rows.length && !tables.some((item) => item.section === section.id)"
        >本稿未列出相关条目。</small>
      </template>
    </section>
  </article>
</template>

<style scoped>
.material-body {
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  line-height: 1.8;
  overflow-wrap: anywhere;
}

.chapter {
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
  min-height: 42px;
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
  margin-block: 4px;
  padding: 8px 12px;
  border-inline-start: 3px solid transparent;
  border-radius: var(--mq-radius-control);
}

.has-warning {
  border-inline-start-color: var(--mq-warning-icon);
  background: var(--mq-warning-bg);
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

p strong,
.mq-status {
  margin-inline-end: 8px;
}
p {
  white-space: pre-wrap;
}
.reasons,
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
  gap: 4px 12px;
}

.material-body :deep(.ant-btn) {
  display: inline-flex;
  align-items: center;
  min-height: 36px;
  gap: 4px;
  padding-inline: 4px;
  font-size: var(--mq-font-13);
}

.records,
.gaps {
  padding-inline: 12px;
}
h4 {
  margin: 10px 0 6px;
  font-size: var(--mq-font-14);
  font-weight: 600;
}

h4 small {
  margin-left: 8px;
}

.table-scroll {
  max-width: 100%;
  overflow-x: auto;
  font-variant-numeric: tabular-nums;
}

.mq-table th,
.mq-table td {
  padding: 6px 8px;
  white-space: nowrap;
}

.mq-table td:nth-child(2),
.mq-table td:nth-child(3) {
  min-width: 5em;
  white-space: normal;
}

.is-high td:is(:nth-child(3), :nth-child(5)) {
  color: var(--mq-danger-text);
  font-weight: 600;
}
.is-low td:is(:nth-child(3), :nth-child(5)) {
  color: var(--mq-info-text);
  font-weight: 600;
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
