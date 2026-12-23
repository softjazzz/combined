<script lang="ts">
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'

type Content = MdtDraft['content_json']

type Row = {
  block: MdtBlock
  label?: string
  question?: Content['discussion_points'][number]
  issue?: Content['issues'][number]
  extra?: boolean
  dept?: string
  groupTag?: 'fact' | 'ai' | 'question'
}

const rows = (blocks: MdtBlock[] | undefined): Row[] => (blocks || []).map((block) => ({ block }))

// 新版六部分业务结构，同时兼容历史九章节已保存材料。
export function mdtSections(draft: MdtDraft) {
  const d = draft.content_json
  const sections: Array<{ id: string; title: string; rows: Row[] }> = [
    {
      id: '1',
      title: '患者基本情况',
      rows: [],
    },
    {
      id: '2',
      title: 'AI 病情摘要',
      rows: [{ block: d.title, label: '核心概况' }, ...rows(d.summary)],
    },
    {
      id: '3',
      title: 'AI 诊疗经过',
      rows: [
        ...rows(d.course),
        ...(d.treatment || []).map((block) => ({
          block,
          label: '治疗经过',
          groupTag: 'ai' as const,
        })),
      ],
    },
    {
      id: '4',
      title: '当前主要问题及 MDT 讨论重点',
      rows: [
        ...(d.issues || []).flatMap((issue) => [
          {
            block: issue.conflict,
            label: '问题分析与分歧',
            issue,
            question: d.discussion_points?.[issue.point_index - 1],
            groupTag: 'ai' as const,
          },
          ...(issue.evidence || []).map((block, i) => ({
            block,
            label: '病历依据 ' + (i + 1),
            groupTag: 'fact' as const,
          })),
        ]),
        ...(d.key_findings || []).map((block) => ({
          block,
          label: '关键检验与检查摘录',
          groupTag: 'fact' as const,
        })),
        ...(d.extra_hints || []).map((block) => ({
          block,
          extra: true,
          label: 'AI 补充待讨论问题',
          groupTag: 'question' as const,
        })),
        ...(d.dept_focus || []).flatMap((group) =>
          (group.items || []).map((block) => ({
            block,
            dept: group.dept,
            label: group.dept + ' · ' + block.check,
            groupTag: 'question' as const,
          })),
        ),
      ],
    },
    {
      id: '5',
      title: '原始临床资料',
      rows: [],
    },
    {
      id: '6',
      title: 'MDT 讨论意见',
      rows: [],
    },
  ]
  return sections.map((section) => ({ ...section, blocks: section.rows.map((row) => row.block) }))
}
</script>

<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch, type ComponentPublicInstance } from 'vue'
import { Button as AButton } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import { MDT_LAB_PAGE_SIZE } from '../utils/workstationListPagination'

export type RawPanelKey =
  | 'diagnoses'
  | 'labs'
  | 'exams'
  | 'surgeries'
  | 'orders'
  | 'consults'
  | 'highlights'
  | 'gaps'

const props = defineProps<{
  draft: MdtDraft
  readonly: boolean
  busy: boolean
  canEvidence: boolean
  conflict?: boolean
  opinionText?: string
  canCopySection?: boolean
}>()
const emit = defineEmits<{
  edit: [block: MdtBlock]
  'update:opinion-text': [text: string]
  'save-opinion': [text: string]
  evidence: [factIds: string[]]
  adopt: [block: MdtBlock]
  'copy-section': [sectionId: string, heading: string]
}>()

const content = computed(() => props.draft.content_json)
const sections = computed(() => mdtSections(props.draft))
const origins = { ai: '来自补充建议', consultation: '来自会诊申请', doctor: '医生拟题' }
const emptyGroups = computed(() =>
  (content.value.dept_focus || []).filter((group) => !group.items?.length),
)

const folded = reactive(new Set<string>())
// 第五部分原始临床资料默认折叠（尤其检验大表默认折叠，避免 Case-4 等 471 行大表首屏挂载卡顿并淹没 AI 摘要）。
const expandedRaw = reactive(new Set<RawPanelKey>())
const labFilterMode = ref<'all' | 'abnormal'>('all')
const labSpecimenFilter = ref<string>('all')
const labPage = ref(1)
const localOpinionText = ref('')
const opinionText = computed({
  get: () => (props.opinionText !== undefined ? props.opinionText : localOpinionText.value),
  set: (val: string) => {
    localOpinionText.value = val
    emit('update:opinion-text', val)
  },
})

watch(
  () => [props.draft.material_id, props.draft.status, props.draft.content_json.mdt_opinion?.text],
  ([matId, status, val], oldVal) => {
    const nextText = typeof val === 'string' ? val : ''
    if (!oldVal || matId !== oldVal[0]) {
      folded.clear()
      expandedRaw.clear()
      labFilterMode.value = 'all'
      labSpecimenFilter.value = 'all'
      labPage.value = 1
      localOpinionText.value = nextText
      return
    }
    if (status !== 'draft' || val !== oldVal[2]) {
      localOpinionText.value = nextText
    }
  },
  { immediate: true },
)

watch([labFilterMode, labSpecimenFilter], () => {
  labPage.value = 1
})

function toggle(set: Set<string>, id: string) {
  if (set.has(id)) set.delete(id)
  else set.add(id)
}

function toggleRaw(key: RawPanelKey) {
  if (expandedRaw.has(key)) expandedRaw.delete(key)
  else expandedRaw.add(key)
}

const articleEl = ref<HTMLElement>()
const targets = new Map<string, HTMLElement>()
function target(key: string, element: Element | ComponentPublicInstance | null) {
  if (element instanceof HTMLElement) targets.set(key, element)
  else targets.delete(key)
}

async function focusSection(sectionId: string, blockId?: string, rawPanel?: RawPanelKey) {
  folded.delete(sectionId)
  if (sectionId === '5' && rawPanel) {
    expandedRaw.add(rawPanel)
  }
  await nextTick()
  const key = rawPanel ? `raw-${rawPanel}` : blockId || sectionId
  const element = targets.get(key) || targets.get(sectionId)
  element?.focus({ preventScroll: true })
  element?.scrollIntoView?.({ block: blockId || rawPanel ? 'center' : 'start' })
}

function getChapterElements(): HTMLElement[] {
  if (!articleEl.value) return []
  return Array.from(articleEl.value.querySelectorAll<HTMLElement>('.chapter[data-section]'))
}

defineExpose({ focusSection, getChapterElements })

function references(block: MdtBlock) {
  return [block.alert, block.rule, ...(block.fact_ids || [])].filter((id): id is string => !!id)
}

// 严格复用结构化报告异常标志映射，绝不基于检验结果自由文本（如“未检出”“未见异常”“阳性”）做正则推断。
const STRUCTURED_HIGH_FLAGS = new Set(['H', 'HH', 'HI', 'HIGH', '↑', '↑↑', '偏高', '高', '阳性', '弱阳性', '异常', 'A', 'AA', 'POS', 'POSITIVE', 'CRIT', '危急', '危急值', '+', '++', '+++', '++++'])
const STRUCTURED_LOW_FLAGS = new Set(['L', 'LL', 'LO', 'LOW', '↓', '↓↓', '偏低', '低'])
const STRUCTURED_ABNORMAL_FLAGS = new Set([...STRUCTURED_HIGH_FLAGS, ...STRUCTURED_LOW_FLAGS])

function normalizeFlag(flag?: string) {
  return (flag || '').trim().toUpperCase()
}

function flagClass(flag?: string) {
  const ind = normalizeFlag(flag)
  if (STRUCTURED_HIGH_FLAGS.has(ind)) return 'is-high'
  if (STRUCTURED_LOW_FLAGS.has(ind)) return 'is-low'
  return ''
}

function flagSymbol(flag?: string) {
  const ind = normalizeFlag(flag)
  if (['H', 'HH', 'HI', 'HIGH', '偏高'].includes(ind)) return '↑ '
  if (['L', 'LL', 'LO', 'LOW', '偏低'].includes(ind)) return '↓ '
  return ''
}

function isAbnormalRow(row: Content['labs'][number]) {
  const ind = normalizeFlag(row.abnormal_indicator)
  return Boolean(ind) && STRUCTURED_ABNORMAL_FLAGS.has(ind)
}

const patientInfo = computed(() => content.value.patient_info)
const rawDiagnoses = computed(() => content.value.raw_diagnoses || [])
const legacyDiagnoses = computed(() => content.value.diagnoses || [])

const examRows = computed(() =>
  (content.value.exams || []).map((row) => ({
    id: row.fact_id,
    examName: row.exam_name || '未命名检查',
    kindLabel: row.source_table === 'pathology_exam_report' ? '病理报告' : '检查报告',
    reportTime: formatPaddedQcTaskDateTime(row.report_time),
    conclusion: row.conclusion || '—',
  })),
)

const allLabRows = computed(() =>
  (content.value.labs || []).map((row) => ({
    id: row.fact_id,
    itemName: row.item_name || row.item_code || '—',
    specimen:
      row.specimen_status === 'conflict'
        ? '来源冲突（待核）'
        : (row.specimen || '').trim() || '未注明',
    reportTime: formatPaddedQcTaskDateTime(row.report_time),
    value: row.value || '—',
    unit: row.unit || '',
    abnormalIndicator: row.abnormal_indicator || '',
    abnormal: isAbnormalRow(row),
    flag: flagClass(row.abnormal_indicator),
    referenceRange: row.reference_range || '—',
  })),
)

const abnormalLabCount = computed(() => allLabRows.value.filter((r) => r.abnormal).length)
const labSpecimens = computed(() => {
  const set = new Set<string>()
  for (const row of allLabRows.value) {
    set.add(row.specimen)
  }
  return Array.from(set)
})

const filteredLabRows = computed(() =>
  allLabRows.value.filter((row) => {
    if (labFilterMode.value === 'abnormal' && !row.abnormal) return false
    if (labSpecimenFilter.value !== 'all' && row.specimen !== labSpecimenFilter.value) return false
    return true
  }),
)

const labTotalPages = computed(() => Math.max(1, Math.ceil(filteredLabRows.value.length / MDT_LAB_PAGE_SIZE)))
const pagedLabRows = computed(() => {
  const start = (labPage.value - 1) * MDT_LAB_PAGE_SIZE
  return filteredLabRows.value.slice(start, start + MDT_LAB_PAGE_SIZE)
})

const orderRows = computed(() =>
  (content.value.orders || []).map((row) => ({
    id: row.fact_id,
    drugName: row.drug_name || '—',
    dosage:
      [[row.dose, row.unit].filter(Boolean).join(' '), row.route, row.frequency]
        .filter(Boolean)
        .join(' · ') || '—',
    prescribedAt: formatPaddedQcTaskDateTime(row.prescribed_datetime),
  })),
)

const stoppedOrderRows = computed(() =>
  (content.value.stopped_orders || []).map((row) => ({
    id: row.fact_id,
    drugName: row.drug_name || '—',
    prescribedAt: formatPaddedQcTaskDateTime(row.prescribed_datetime),
    stoppedAt: formatPaddedQcTaskDateTime(row.stopped_at),
  })),
)

const ordersStopInfoAvailable = computed(
  () => (content.value as unknown as Record<string, unknown>).orders_stop_info_available !== false,
)

const rawConsultations = computed(() => content.value.raw_consultations || [])
const surgeries = computed(() => content.value.surgeries || [])

const availabilityItems = computed(() => {
  const avail = content.value.source_availability || {}
  const labels: Array<{ key: string; name: string }> = [
    { key: 'lab', name: '检验报告' },
    { key: 'exam', name: '影像/病理报告' },
    { key: 'drug_order', name: '长期医嘱' },
  ]
  const statusMap: Record<string, { text: string; tone: string }> = {
    available: { text: '已获取', tone: 'ok' },
    empty: { text: '截止前无记录', tone: 'empty' },
    missing: { text: '来源未接入', tone: 'missing' },
  }
  return labels
    .filter(({ key }) => key in avail)
    .map(({ key, name }) => ({
      key,
      name,
      ...(statusMap[avail[key]] || { text: '未知', tone: 'empty' }),
    }))
})

const consultStatusLabel: Record<string, string> = {
  official_opinion: '正式会诊意见',
  request_only: '会诊申请（未见正式回复）',
  unstructured_record: '会诊记录（未分栏意见）',
}

const opinionDirty = computed(
  () => opinionText.value.trim() !== (content.value.mdt_opinion?.text ?? '').trim(),
)

const opinionEditable = computed(
  () =>
    !props.readonly ||
    Boolean(
      props.conflict &&
        props.draft.status === 'draft' &&
        !props.draft.history_only &&
        !props.draft.pending_director &&
        props.draft.permissions.can_edit,
    ),
)

function saveOpinion() {
  if (props.readonly || props.busy || props.conflict) return
  emit('save-opinion', opinionText.value)
}

function canCopySectionId(sectionId: string): boolean {
  return Boolean(props.canCopySection && sectionId !== '5')
}
</script>

<template>
  <article
    ref="articleEl"
    class="mq-card mq-card--padded material-body mdt-clinical-paper"
    aria-label="MDT 讨论材料正文"
  >
    <header class="paper-masthead">
      <h2 class="paper-title">
        多学科会诊（MDT）讨论单
      </h2>
      <div class="paper-subtitle">
        {{ content.title.text }}
      </div>
    </header>
    <template
      v-for="section in sections"
      :key="section.id"
    >
      <div
        v-if="section.id === '5'"
        class="mdt-tier-divider"
        data-testid="mdt-tier-divider"
      >
        <span>以下为程序直出原始临床资料附表与医生讨论意见</span>
        <span>0 编辑按钮 · 同源可溯</span>
      </div>
      <section
        class="chapter"
        :class="{
          'chapter--readonly-tier': section.id === '5',
          'chapter--opinion-tier': section.id === '6',
        }"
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
              <span class="chapter-number">0{{ section.id }}</span>
              {{ section.title }}
              <small>{{ folded.has(section.id) ? '展开' : '收起' }}</small>
            </button>
          </h3>
          <button
            v-if="canCopySectionId(section.id)"
            type="button"
            class="chapter-copy-btn"
            :data-testid="`mdt-copy-section-${section.id}`"
            @click="emit('copy-section', section.id, `0${section.id} ${section.title}`)"
          >
            复制本节
          </button>
        </div>

      <template v-if="!folded.has(section.id)">
        <!-- 第一部分：患者基本情况（程序直出） -->
        <div
          v-if="section.id === '1'"
          class="basic-info-panel"
          data-testid="mdt-patient-basic-info"
        >
          <dl class="basic-meta-grid">
            <div class="basic-meta-item">
              <dt>就诊科室</dt>
              <dd>{{ patientInfo?.department || '未注明' }}</dd>
            </div>
            <div
              v-if="patientInfo?.sex || patientInfo?.age"
              class="basic-meta-item"
            >
              <dt>性别 / 年龄</dt>
              <dd>{{ [patientInfo?.sex, patientInfo?.age].filter(Boolean).join(' · ') }}</dd>
            </div>
            <div
              v-if="patientInfo?.admission_time"
              class="basic-meta-item"
            >
              <dt>入院时间</dt>
              <dd class="mq-mono">
                {{ formatPaddedQcTaskDateTime(patientInfo.admission_time) }}
              </dd>
            </div>
            <div
              v-if="patientInfo?.discharge_time"
              class="basic-meta-item"
            >
              <dt>出院时间</dt>
              <dd class="mq-mono">
                {{ formatPaddedQcTaskDateTime(patientInfo.discharge_time) }}
              </dd>
            </div>
            <div
              v-if="patientInfo?.hospital_days"
              class="basic-meta-item"
            >
              <dt>住院天数</dt>
              <dd>{{ patientInfo.hospital_days }} 天</dd>
            </div>
            <div class="basic-meta-item">
              <dt>拟邀 MDT 科室</dt>
              <dd>{{ content.departments.join('、') || '未指定' }}</dd>
            </div>
          </dl>

          <div class="basic-dx-box">
            <h4>
              原始诊断记录 <small>程序直接读取，按原始来源与诊断类型展示</small>
            </h4>
            <div
              v-if="rawDiagnoses.length"
              class="table-scroll"
            >
              <table class="mq-table">
                <thead>
                  <tr>
                    <th scope="col">
                      诊断类型
                    </th>
                    <th scope="col">
                      原始诊断名称
                    </th>
                    <th scope="col">
                      来源
                    </th>
                    <th scope="col">
                      编码
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="(dx, idx) in rawDiagnoses"
                    :key="idx"
                  >
                    <td class="col-time">
                      {{ dx.diagnosis_type || '临床诊断' }}
                      <span
                        v-if="dx.is_main"
                        class="mq-status sentence-chip"
                      >主诊</span>
                    </td>
                    <td class="col-item-name">
                      {{ dx.diagnosis_name }}
                    </td>
                    <td class="col-ref">
                      {{ dx.diagnosis_source || '—' }}
                    </td>
                    <td class="col-time mq-mono">
                      {{ dx.diagnosis_code || '—' }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div
              v-else-if="legacyDiagnoses.length"
              class="legacy-dx-list"
            >
              <p class="mq-field__hint">
                本例未读取到独立结构化诊断表，以下为病历文书原始诊断摘录（不自动将鉴别诊断升级为确诊）：
              </p>
              <div
                v-for="block in legacyDiagnoses"
                :key="block.block_id"
                :data-block-id="block.block_id"
                class="sentence"
              >
                <p class="sentence-text">
                  {{ block.text }}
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
                  <a-button
                    v-if="!readonly"
                    type="text"
                    :disabled="busy"
                    @click="emit('edit', block)"
                  >
                    修改此句
                  </a-button>
                </div>
              </div>
            </div>
            <p
              v-else
              class="mq-field__hint"
            >
              本例截止时点暂无结构化原始诊断记录，请结合原始入院/病程文书核对。
            </p>
          </div>
        </div>

        <!-- 第二、三、四部分：AI 病情摘要 / AI 诊疗经过 / 当前主要问题及 MDT 讨论重点 -->
        <template v-else-if="section.id === '2' || section.id === '3' || section.id === '4'">
          <div
            v-for="{ block, label, extra, question, issue, groupTag } in section.rows"
            :key="block.block_id"
            :ref="(el) => target(block.block_id, el)"
            :data-block-id="block.block_id"
            tabindex="-1"
            class="sentence"
            :class="{ 'sentence--edited': block.edited_by_doctor || block.provenance === 'doctor' }"
          >
            <div
              v-if="question && issue"
              class="mq-soft question"
            >
              <div class="question-head">
                <strong>讨论问题 {{ issue.point_index }} · {{ question.text }}</strong>
              </div>
              <div>
                <span class="mq-status">{{ origins[question.origin] }}</span>
                拟请应答科室 · {{ issue.ask_departments.join('、') || '未指定' }}
              </div>
            </div>

            <div class="sentence-meta">
              <strong
                v-if="label"
                class="sentence-label"
              >{{ label }}</strong>
              <span
                v-if="groupTag === 'fact'"
                class="mq-status sentence-chip"
              >病历事实</span>
              <span
                v-else-if="groupTag === 'ai'"
                class="mq-status sentence-chip"
              >AI 分析</span>
              <span
                v-else-if="groupTag === 'question'"
                class="mq-status sentence-chip"
              >待讨论</span>
              <span
                v-if="block.edited_by_doctor || block.provenance === 'doctor'"
                class="mq-status sentence-chip"
              >医生已修改</span>
            </div>

            <p class="sentence-text">
              {{ block.text }}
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
                  v-if="extra && draft.permissions?.can_regenerate"
                  class="mq-btn"
                  type="button"
                  :disabled="busy"
                  @click="emit('adopt', block)"
                >
                  采纳并返回设置
                </button>
              </template>
            </div>
          </div>

          <template v-if="section.id === '4' && emptyGroups.length">
            <p
              v-for="group in emptyGroups"
              :key="group.dept"
              class="mq-field__hint"
            >
              {{ group.dept }} · {{ group.empty_reason || '相关证据见原始临床资料' }}
            </p>
          </template>
          <small v-if="!section.rows.length">本部分暂无内容。</small>
        </template>

        <!-- 第五部分：原始临床资料（程序直出、分类折叠、大表分页） -->
        <div
          v-else-if="section.id === '5'"
          class="raw-clinical-section"
          data-testid="mdt-raw-clinical-section"
        >
          <div
            v-if="availabilityItems.length"
            class="availability-bar"
          >
            <span class="availability-title">原始来源状态：</span>
            <span
              v-for="item in availabilityItems"
              :key="item.key"
              class="mq-status availability-chip"
              :class="`availability-chip--${item.tone}`"
            >
              {{ item.name }} · {{ item.text }}
            </span>
          </div>

          <!-- 5.1 检验结果与趋势（默认折叠 + 异常/标本筛选 + 分页，避免 471 行大表卡顿） -->
          <div
            :ref="(el) => target('raw-labs', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-labs"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('labs')"
              @click="toggleRaw('labs')"
            >
              <strong>检验结果与趋势</strong>
              <span class="raw-group-meta">
                共 {{ allLabRows.length }} 条（异常 {{ abnormalLabCount }} 条）
                <template v-if="!allLabRows.length && content.source_availability?.lab === 'missing'">
                  · 来源未接入
                </template>
              </span>
              <small>{{ expandedRaw.has('labs') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('labs')"
              class="raw-group-body"
            >
              <template v-if="allLabRows.length">
                <div class="lab-toolbar">
                  <div class="lab-filter-group">
                    <button
                      type="button"
                      class="mq-btn lab-filter-btn"
                      :class="{ 'is-active': labFilterMode === 'all' }"
                      @click="labFilterMode = 'all'"
                    >
                      全部（{{ allLabRows.length }}）
                    </button>
                    <button
                      type="button"
                      class="mq-btn lab-filter-btn"
                      :class="{ 'is-active': labFilterMode === 'abnormal' }"
                      @click="labFilterMode = 'abnormal'"
                    >
                      仅异常（{{ abnormalLabCount }}）
                    </button>
                  </div>
                  <label class="lab-specimen-select">
                    <span>标本：</span>
                    <select
                      v-model="labSpecimenFilter"
                      aria-label="按标本筛选检验结果"
                    >
                      <option value="all">全部标本（{{ labSpecimens.length }}）</option>
                      <option
                        v-for="spec in labSpecimens"
                        :key="spec"
                        :value="spec"
                      >
                        {{ spec }}
                      </option>
                    </select>
                  </label>
                  <span class="lab-page-info mq-mono">
                    当前 {{ filteredLabRows.length }} 条 · 第 {{ labPage }}/{{ labTotalPages }} 页
                  </span>
                </div>
                <div
                  tabindex="0"
                  role="region"
                  aria-label="检验结果与趋势"
                  class="table-scroll"
                >
                  <table class="mq-table lab-table">
                    <thead>
                      <tr>
                        <th scope="col">
                          标本
                        </th>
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
                        v-for="row in pagedLabRows"
                        :key="row.id"
                        :class="row.flag"
                        :data-evidence-context="`${row.itemName}[${row.specimen}]（${row.reportTime}）：${row.value} ${row.unit}`"
                      >
                        <td class="col-specimen">
                          <span
                            class="mq-status sentence-chip"
                            :class="{ 'sentence-chip--conflict': row.specimen === '来源冲突（待核）' }"
                          >{{ row.specimen }}</span>
                        </td>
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
                <div
                  v-if="labTotalPages > 1"
                  class="lab-pagination"
                >
                  <button
                    type="button"
                    class="mq-btn"
                    :disabled="labPage <= 1"
                    @click="labPage--"
                  >
                    上一页
                  </button>
                  <span class="mq-mono">第 {{ labPage }} / {{ labTotalPages }} 页（每页 {{ MDT_LAB_PAGE_SIZE }} 条，完整保留全部 {{ filteredLabRows.length }} 条）</span>
                  <button
                    type="button"
                    class="mq-btn"
                    :disabled="labPage >= labTotalPages"
                    @click="labPage++"
                  >
                    下一页
                  </button>
                </div>
              </template>
              <p
                v-else
                class="mq-field__hint"
              >
                {{ content.source_availability?.lab === 'missing' ? '检验报告结构化来源未接入，不代表患者未做检验。' : '截止时点前未见检验报告记录。' }}
              </p>
            </div>
          </div>

          <!-- 5.2 影像与病理报告 -->
          <div
            :ref="(el) => target('raw-exams', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-exams"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('exams')"
              @click="toggleRaw('exams')"
            >
              <strong>影像与病理检查报告</strong>
              <span class="raw-group-meta">共 {{ examRows.length }} 份</span>
              <small>{{ expandedRaw.has('exams') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('exams')"
              class="raw-group-body"
            >
              <div
                v-if="examRows.length"
                role="region"
                aria-label="影像与病理检查报告"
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
                      <span class="mq-status sentence-chip">{{ row.kindLabel }}</span>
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
              <p
                v-else
                class="mq-field__hint"
              >
                {{ content.source_availability?.exam === 'missing' ? '检查报告结构化来源未接入，不代表患者未做检查。' : '截止时点前未见影像或病理报告记录。' }}
              </p>
            </div>
          </div>

          <!-- 5.3 手术与操作记录 -->
          <div
            :ref="(el) => target('raw-surgeries', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-surgeries"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('surgeries')"
              @click="toggleRaw('surgeries')"
            >
              <strong>手术与操作记录</strong>
              <span class="raw-group-meta">共 {{ surgeries.length }} 份</span>
              <small>{{ expandedRaw.has('surgeries') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('surgeries')"
              class="raw-group-body"
            >
              <div
                v-if="surgeries.length"
                class="exam-card-list"
              >
                <article
                  v-for="item in surgeries"
                  :key="item.document_id + item.time"
                  class="exam-card"
                >
                  <div class="exam-card-head">
                    <div class="exam-card-title">
                      <strong>{{ item.title }}</strong>
                      <span class="exam-card-time mq-mono">{{ formatPaddedQcTaskDateTime(item.time) }}</span>
                    </div>
                    <a-button
                      v-if="canEvidence && (item.doc_ref || item.fact_ids?.length)"
                      type="link"
                      :disabled="busy"
                      @click="emit('evidence', item.doc_ref ? [item.doc_ref] : (item.fact_ids || []))"
                    >
                      <MqIcon
                        name="doc"
                        :size="15"
                      />查看完整原文
                    </a-button>
                  </div>
                  <p class="exam-card-conclusion">
                    {{ item.excerpt }}<span
                      v-if="item.truncated"
                      class="mq-field__hint"
                    >（摘要，点击上方查看完整原文）</span>
                  </p>
                </article>
              </div>
              <p
                v-else
                class="mq-field__hint"
              >
                截止时点前未见独立手术/操作文书记录。
              </p>
            </div>
          </div>

          <!-- 5.4 重要用药及原始医嘱（在用 + 已停） -->
          <div
            :ref="(el) => target('raw-orders', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-orders"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('orders')"
              @click="toggleRaw('orders')"
            >
              <strong>重要用药及原始医嘱</strong>
              <span class="raw-group-meta">
                {{
                  ordersStopInfoAvailable
                    ? `在用 ${orderRows.length} 条 · 已停 ${stoppedOrderRows.length} 条`
                    : `已开立 ${orderRows.length} 条（缺停嘱同步，是否仍在用待核）`
                }}
              </span>
              <small>{{ expandedRaw.has('orders') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('orders')"
              class="raw-group-body"
            >
              <template v-if="orderRows.length">
                <h4>
                  {{
                    ordersStopInfoAvailable
                      ? '在用长期医嘱（截止时点有效）'
                      : '长期医嘱（截止前开立记录，源表未同步停嘱时间，是否仍在用待核）'
                  }}
                </h4>
                <div class="table-scroll">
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
              </template>
              <template v-if="stoppedOrderRows.length">
                <h4>已停长期医嘱（截止时点前已停用）</h4>
                <div class="table-scroll">
                  <table class="mq-table order-table">
                    <thead>
                      <tr>
                        <th scope="col">
                          药品
                        </th>
                        <th scope="col">
                          开立时间
                        </th>
                        <th scope="col">
                          停嘱时间
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="row in stoppedOrderRows"
                        :key="row.id"
                      >
                        <td class="col-item-name">
                          {{ row.drugName }}
                        </td>
                        <td class="col-time mq-mono">
                          {{ row.prescribedAt }}
                        </td>
                        <td class="col-time mq-mono">
                          {{ row.stoppedAt }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </template>
              <p
                v-if="!orderRows.length && !stoppedOrderRows.length"
                class="mq-field__hint"
              >
                {{ content.source_availability?.drug_order === 'missing' ? '长期医嘱来源未接入，不代表患者未用药。' : '截止时点前未见长期用药医嘱记录。' }}
              </p>
            </div>
          </div>

          <!-- 5.5 既往会诊记录及正式意见 -->
          <div
            :ref="(el) => target('raw-consults', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-consults"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('consults')"
              @click="toggleRaw('consults')"
            >
              <strong>既往会诊记录及正式意见</strong>
              <span class="raw-group-meta">
                共 {{ rawConsultations.length || (content.prior_consults || []).length }} 条
              </span>
              <small>{{ expandedRaw.has('consults') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('consults')"
              class="raw-group-body"
            >
              <div
                v-if="rawConsultations.length"
                class="exam-card-list"
              >
                <article
                  v-for="item in rawConsultations"
                  :key="item.document_id + item.time"
                  class="exam-card"
                >
                  <div class="exam-card-head">
                    <div class="exam-card-title">
                      <span class="mq-status sentence-chip">{{ consultStatusLabel[item.status] || '会诊记录' }}</span>
                      <strong>{{ item.department }}</strong>
                      <span class="exam-card-time mq-mono">{{ formatPaddedQcTaskDateTime(item.time) }}</span>
                    </div>
                    <a-button
                      v-if="canEvidence && (item.doc_ref || item.fact_ids?.length)"
                      type="link"
                      :disabled="busy"
                      @click="emit('evidence', item.doc_ref ? [item.doc_ref] : (item.fact_ids || []))"
                    >
                      <MqIcon
                        name="doc"
                        :size="15"
                      />查看原文
                    </a-button>
                  </div>
                  <p class="exam-card-conclusion">
                    {{ item.opinion || item.excerpt }}
                  </p>
                </article>
              </div>
              <template v-else-if="content.prior_consults?.length">
                <div
                  v-for="block in content.prior_consults"
                  :key="block.block_id"
                  :data-block-id="block.block_id"
                  class="sentence"
                >
                  <p class="sentence-text">
                    {{ block.text }}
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
                    <a-button
                      v-if="!readonly"
                      type="text"
                      :disabled="busy"
                      @click="emit('edit', block)"
                    >
                      修改此句
                    </a-button>
                  </div>
                </div>
              </template>
              <p
                v-else
                class="mq-field__hint"
              >
                截止时点前未见既往会诊记录。
              </p>
            </div>
          </div>

          <!-- 5.6 资料完整性与系统提示（仅展示程序级缺口与来源提示，不再混入 AI 自由归纳） -->
          <div
            v-if="
              content.gaps?.qc?.length ||
                content.gaps?.department_checklist?.length ||
                content.warnings?.length
            "
            :ref="(el) => target('raw-gaps', el)"
            tabindex="-1"
            class="raw-group"
            data-testid="mdt-raw-gaps"
          >
            <button
              type="button"
              class="raw-group-toggle"
              :aria-expanded="expandedRaw.has('gaps')"
              @click="toggleRaw('gaps')"
            >
              <strong>资料完整性与系统提示</strong>
              <span class="raw-group-meta">
                提示 {{ (content.gaps?.qc?.length || 0) + (content.gaps?.department_checklist?.length || 0) + (content.warnings?.length || 0) }} 项
              </span>
              <small>{{ expandedRaw.has('gaps') ? '收起' : '展开查看' }}</small>
            </button>
            <div
              v-if="expandedRaw.has('gaps')"
              class="raw-group-body"
            >
              <div
                v-if="content.gaps?.qc?.length || content.gaps?.department_checklist?.length || content.warnings?.length"
                class="gaps"
              >
                <template v-if="content.warnings?.length">
                  <h4>系统与取材完整性提示</h4>
                  <p
                    v-for="warning in content.warnings"
                    :key="warning"
                    class="warning"
                  >
                    {{ warning }}
                  </p>
                </template>
                <template v-if="content.gaps?.qc?.length">
                  <h4>质控资料提示</h4>
                  <p
                    v-for="gap in content.gaps.qc"
                    :key="gap"
                  >
                    {{ gap }}
                  </p>
                </template>
                <template v-if="content.gaps?.department_checklist?.length">
                  <h4>来源与专科资料未见项（不代表未行该项检查）</h4>
                  <p
                    v-for="gap in content.gaps.department_checklist"
                    :key="gap"
                  >
                    {{ gap }}
                  </p>
                </template>
              </div>
            </div>
          </div>
        </div>

        <!-- 第六部分：MDT 讨论意见（医生填写，AI 不代填最终决议） -->
        <div
          v-else-if="section.id === '6'"
          class="opinion-section"
          data-testid="mdt-opinion-section"
        >
          <p class="mq-field__hint">
            最终诊疗与多学科讨论意见由临床医生结合原始资料与现场讨论结果填写，AI 不代填最终决议。
          </p>
          <template v-if="opinionEditable">
            <textarea
              v-model="opinionText"
              class="mq-input opinion-textarea"
              data-testid="mdt-opinion-input"
              aria-label="MDT 讨论意见"
              rows="5"
              placeholder="请填写本次 MDT 讨论结论、各科主要意见及下一步诊疗计划…"
              :disabled="busy || !!conflict"
            />
            <div class="opinion-actions">
              <button
                type="button"
                class="mq-btn mq-btn--primary"
                data-testid="mdt-opinion-save"
                :disabled="busy || !!conflict || !opinionDirty"
                @click="saveOpinion"
              >
                {{ busy ? '正在保存…' : '保存讨论意见' }}
              </button>
              <span
                v-if="!opinionDirty && opinionText.trim()"
                class="mq-field__hint"
              >已保存至本版草稿</span>
            </div>
          </template>
          <div
            v-else
            class="mq-soft opinion-readonly"
            data-testid="mdt-opinion-readonly"
          >
            {{ (content.mdt_opinion?.text ?? '').trim() || '本版签署时未填写额外 MDT 讨论意见。' }}
          </div>
        </div>
      </template>
      </section>
    </template>
  </article>
</template>

<style scoped>
.material-body {
  min-width: 0;
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  line-height: 1.8;
  overflow-wrap: anywhere;
}

.mdt-clinical-paper {
  max-width: 780px;
  width: 100%;
  margin: 0 auto;
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  box-shadow: var(--mq-workbench-shadow);
  padding: 32px 44px 40px;
}

.paper-masthead {
  text-align: center;
  padding-bottom: 14px;
  margin-bottom: 6px;
  border-bottom: 1.5px solid var(--mq-text-primary);
}

.paper-title {
  margin: 0;
  font-family: "Songti SC", "Noto Serif SC", "Source Han Serif SC", "SimSun", serif;
  font-size: 20px;
  font-weight: 700;
  letter-spacing: 0.2em;
  padding-left: 0.2em;
  color: var(--mq-text-primary);
}

.paper-subtitle {
  margin-top: 6px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.mdt-tier-divider {
  margin: 18px 0 4px;
  border-top: 2px double var(--mq-text-primary);
  padding-top: 6px;
  font-size: var(--mq-font-12);
  letter-spacing: 0.06em;
  color: var(--mq-text-tertiary);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.chapter {
  min-width: 0;
  padding-block: 12px;
}

.chapter + .chapter {
  border-top: 1px solid var(--mq-border);
}

.chapter--readonly-tier {
  border-top: 0 !important;
  padding-top: 6px;
}

.chapter-copy-btn {
  flex-shrink: 0;
  border: 0;
  background: var(--mq-brand-50);
  color: var(--mq-brand-600);
  border-radius: var(--mq-radius-tag);
  padding: 2px 8px;
  font-size: var(--mq-font-12);
  font-weight: 500;
  cursor: pointer;
}

.chapter-copy-btn:hover {
  background: var(--mq-brand-tint-10);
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
  min-width: 2.2em;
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

.basic-info-panel {
  display: grid;
  gap: 14px;
  margin-top: 8px;
}

.basic-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(168px, 1fr));
  gap: 10px;
  margin: 0;
}

.basic-meta-item {
  padding: 8px 10px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-page);
}

.basic-meta-item dt {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}

.basic-meta-item dd {
  margin: 3px 0 0;
  font-weight: 600;
  font-size: var(--mq-font-13);
  color: var(--mq-text-primary);
}

.basic-dx-box {
  display: grid;
  gap: 8px;
}

.sentence {
  margin-block: 4px;
  padding: 6px 10px;
  margin-inline: -10px;
  border: 1px solid transparent;
  border-radius: var(--mq-radius-control);
  background: transparent;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.sentence:hover,
.sentence:focus-within {
  background: var(--mq-bg-page);
  border-color: var(--mq-border);
}

.sentence--edited {
  border-left: 2.5px solid var(--mq-brand-600);
  padding-left: 10px;
}

.sentence-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 2px;
}

.sentence-label {
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
  margin-inline-end: 2px;
}

.sentence-chip {
  background: var(--mq-neutral-bg);
  color: var(--mq-text-secondary);
  border-color: transparent;
  font-size: var(--mq-font-12);
  white-space: nowrap;
}

.sentence-chip--conflict {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
  font-weight: 600;
}

.sentence-text {
  color: var(--mq-text-primary);
  font-family: "Songti SC", "Noto Serif SC", "Source Han Serif SC", "SimSun", serif;
  font-size: 15px;
  line-height: 1.9;
  white-space: pre-wrap;
}

.sentence:focus,
.chapter-toggle:focus,
.raw-group:focus,
.table-scroll:focus-visible {
  outline: 2px solid var(--mq-brand-600);
  outline-offset: 2px;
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

.actions {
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

.raw-clinical-section {
  display: grid;
  gap: 10px;
  margin-top: 8px;
}

.availability-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  padding: 8px 12px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-page);
  font-size: var(--mq-font-12);
}

.availability-title {
  color: var(--mq-text-secondary);
  font-weight: 600;
}

.availability-chip--ok {
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
  border-color: var(--mq-border);
}

.availability-chip--empty {
  background: var(--mq-neutral-bg);
  color: var(--mq-text-secondary);
}

.availability-chip--missing {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
  border-color: var(--mq-warning-border);
}

.raw-group {
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  overflow: hidden;
}

.raw-group-toggle {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 42px;
  padding: 8px 14px;
  border: 0;
  background: var(--mq-bg-page);
  color: var(--mq-text-primary);
  font: inherit;
  cursor: pointer;
  text-align: left;
}

.raw-group-meta {
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
  font-variant-numeric: tabular-nums;
}

.raw-group-toggle small {
  margin-left: auto;
  color: var(--mq-brand-700);
}

.raw-group-body {
  padding: 12px 14px;
  display: grid;
  gap: 10px;
  border-top: 1px solid var(--mq-border);
}

.lab-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.lab-filter-group {
  display: flex;
  align-items: center;
  gap: 6px;
}

.lab-filter-btn {
  min-height: 30px;
  padding: 4px 10px;
  font-size: var(--mq-font-12);
}

.lab-filter-btn.is-active {
  border-color: var(--mq-brand-600);
  background: var(--mq-brand-50);
  color: var(--mq-brand-700);
  font-weight: 600;
}

.lab-specimen-select {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.lab-specimen-select select {
  padding: 4px 8px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
  font: inherit;
}

.lab-page-info {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}

.lab-pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.opinion-section {
  display: grid;
  gap: 10px;
  margin-top: 8px;
}

.opinion-textarea {
  width: 100%;
  min-height: 104px;
  resize: vertical;
  background: var(--mq-bg-page);
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  padding: 10px 12px;
  font-family: "Songti SC", "Noto Serif SC", "Source Han Serif SC", "SimSun", serif;
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--mq-text-primary);
}

.opinion-textarea:focus {
  background: var(--mq-bg-surface);
  border-color: var(--mq-brand-600);
  box-shadow: 0 0 0 3px var(--mq-brand-50);
  outline: none;
}

.opinion-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.opinion-readonly {
  padding: 12px 14px;
  white-space: pre-wrap;
  background: var(--mq-bg-page);
  border-left: 3px solid var(--mq-success-text);
  border-radius: var(--mq-radius-control);
  font-family: "Songti SC", "Noto Serif SC", "Source Han Serif SC", "SimSun", serif;
  font-size: 15px;
  line-height: 1.9;
  color: var(--mq-text-primary);
}

.warning {
  margin-top: 6px;
  color: var(--mq-warning-text);
  font-size: var(--mq-font-13);
}

.gaps {
  display: grid;
  gap: 4px;
}

h4 {
  margin: 8px 0 4px;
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
  gap: 8px;
  flex-wrap: wrap;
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

.col-specimen {
  white-space: nowrap;
}

.col-item-name {
  font-weight: 600;
  color: var(--mq-text-primary);
  min-width: 84px;
  max-width: 200px;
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
</style>
