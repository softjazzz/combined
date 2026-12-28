<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { Modal as AModal, Select as ASelect } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import {
  getMdtDraft,
  MdtPrepareError,
  prepareMdt,
  type AnchorType,
  type MdtInputs,
  type MdtMode,
  type PanoramaCaseRef,
  type PreparedCase,
  type PrepareRequest,
} from '@/services/mdt-material-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import { getClinicalDemoSourceFingerprint } from '@/utils/clinical-demo-ward'
import {
  clinicalSourceForRequest,
  MDT_PREPARE_PATH,
  onClinicalSourceChange,
} from '@/utils/clinical-source'
import { useMdtGeneration, type MdtQuestion } from './useMdtGeneration'
import MdtTaskPanel from './MdtTaskPanel.vue'
import type { MdtRegeneration } from './useMdtReviewWindow'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'

const props = defineProps<{
  open: boolean
  caseRef: PanoramaCaseRef
  regeneration?: MdtRegeneration
  windowError?: string
  initialDiscussionPoints?: readonly string[]
}>()
const emit = defineEmits<{ 'update:open': [open: boolean]; review: [id: string] }>()

type Calendar = Pick<
  PreparedCase,
  'admission_time' | 'discharge_time' | 'anchors' | 'default_anchor_record_id'
>
type EventRecord = Calendar['anchors'][number]
type Scope = Omit<PrepareRequest, keyof PanoramaCaseRef>
const modeLabels: Record<MdtMode, string> = {
  live: '在院实时',
  replay: '出院回放',
  post_discharge: '出院后复盘',
}
const eventLabels: Record<AnchorType, string> = {
  consultation: '会诊',
  presurg_discussion: '术前讨论',
  diffcase_discussion: '疑难病例讨论',
  manual: '手动选择',
}
const sourceLabels = { lab: '检验', exam: '检查', drug_order: '医嘱' }
const availabilityLabels = { available: '可用', empty: '时段内无记录', missing: '缺表' }

const calendar = shallowRef<Calendar>()
const prepared = shallowRef<PreparedCase>()
const historyOnly = ref(false)
const loading = ref(false)
const blockedReason = ref('')
const failure = ref('')
const regenerationNotice = ref('')
const mode = ref<MdtMode>('live')
const activeEvent = shallowRef<EventRecord>()
const cutoff = ref('')
const deptDropdownOpen = ref(false)
function onDeptKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && deptDropdownOpen.value) {
    event.stopPropagation()
    deptDropdownOpen.value = false
  }
}
const liveLimit = ref('')
const questions = ref<MdtQuestion[]>([])
const confirmed = ref(false)
const recheck = ref(false)
const departments = ref<string[]>([])
const length = ref<MdtInputs['length']>('standard')
const scene = ref<MdtInputs['scene']>('internal')
const questionsEl = ref<HTMLElement>()
const recentEl = ref<HTMLDetailsElement>()
const closeButton = ref<HTMLButtonElement>()
let requestVersion = 0
let questionId = 0
let lastScope: Scope = {}
let initialSource: string | undefined
const {
  enabled,
  inputError,
  offers,
  adoptedDepts,
  suggesting,
  submitting,
  suggestionHint,
  submitHint,
  listError,
  listLoading,
  nextBefore,
  versions,
  selection,
  discardOffers,
  resetGeneration,
  suggest,
  canAdopt,
  adopt,
  undoDepartment,
  refreshVersions,
  showVersion,
  canSubmit,
  submit,
} = useMdtGeneration({
  caseRef: () => props.caseRef,
  prepared,
  historyOnly,
  switchToHistory,
  historyChanged,
  questions,
  departments,
  length,
  scene,
  confirmed,
  newKey: () => ++questionId,
  sourceUnchanged,
  handleError,
})

const caseKey = computed(() => {
  const { institute_id, patient_id, visit_id } = props.caseRef
  return buildCaseRecordKey(institute_id, patient_id, visit_id)
})
const modes = computed<MdtMode[]>(() =>
  calendar.value?.discharge_time ? ['replay', 'post_discharge'] : ['live'],
)
const latest = computed(() =>
  mode.value === 'live'
    ? liveLimit.value
    : activeEvent.value?.record_time || calendar.value?.discharge_time || '',
)

// 保留服务端返回的院区时间和偏移，不转换到浏览器所在时区。
function localValue(iso: string) {
  return iso
    .replace(/(Z|[+-]\d{2}:\d{2})$/, '')
    .slice(0, 19)
    .replace(' ', 'T')
}

function displayDate(iso: string) {
  const date = localValue(iso).replace('T', ' ')
  return date.endsWith(':00') && date.length === 19 ? date.slice(0, 16) : date
}

const proposedTime = computed(() => {
  const offset = latest.value.match(/(Z|[+-]\d{2}:\d{2})$/)?.[0]
  const value = cutoff.value
  return value && offset ? (value.length === 16 ? value + ':00' : value) + offset : ''
})
const timeError = computed(() => {
  if (!calendar.value) return ''
  const instant = Date.parse(proposedTime.value)
  const min = Date.parse(calendar.value.admission_time)
  const max = Date.parse(latest.value)
  if (!cutoff.value) return '请选择住院期间的截止时间。'
  if (![instant, min, max].every(Number.isFinite)) return '缺少准确的院区时间，无法确定取材范围。'
  if (instant < min || instant > max) return '截止时间须在入院时间与所选时点之间。'
  return ''
})
const allFilled = computed(
  () => questions.value.length > 0 && questions.value.every((item) => item.text.trim()),
)
const counts = computed(() => {
  const stats = prepared.value?.estimated_counts
  if (!stats) return []
  return [
    ['精读文书', stats.intensive_docs, '份'],
    ['略读文书', stats.light_docs, '份'],
    ['检验趋势', stats.lab_items, '项'],
    ['检验记录', stats.lab_rows, '条'],
    ['检查报告', stats.exam_reports, '份'],
    ['资料缺口', stats.gaps, '项'],
  ]
})

function reset() {
  ++requestVersion
  resetGeneration()
  historyOnly.value = false
  calendar.value = prepared.value = activeEvent.value = undefined
  cutoff.value = liveLimit.value = failure.value = ''
  loading.value = confirmed.value = recheck.value = false
  blockedReason.value = regenerationNotice.value = ''
  departments.value = []
  const seeded = (props.initialDiscussionPoints ?? [])
    .map((text) => text.trim())
    .filter(Boolean)
    .slice(0, 5)
  questions.value = seeded.length
    ? seeded.map((text) => ({ key: ++questionId, text }))
    : [{ key: ++questionId, text: '' }]
  length.value = 'standard'
  scene.value = 'internal'
  lastScope = {}
}

function switchToHistory() {
  // 包括重新生成、修改时点和在途列表返回停用时，先清空原稿及所有取材状态。
  reset()
  historyOnly.value = true
  // 直接打开历史时没有问题输入框，切换中原控件也可能被移除。
  void nextTick(() => {
    if (props.open && historyOnly.value) closeButton.value?.focus({ preventScroll: true })
  })
}

function historyChanged() {
  reset()
  blockedReason.value = 'MDT 材料访问范围已变化，请重新打开。'
}

function focusVersion(index: number) {
  void nextTick(() => {
    recentEl.value?.querySelectorAll<HTMLButtonElement>('[data-version] button')[index]?.focus()
  })
}

async function loadEarlier() {
  const version = requestVersion
  const count = versions.value.length
  await refreshVersions()
  if (version === requestVersion && historyOnly.value && count < versions.value.length)
    focusVersion(count)
}

function backToList() {
  const id = selection.value?.material_id
  showVersion()
  if (historyOnly.value) focusVersion(versions.value.findIndex((item) => item.material_id === id))
}

function openHistory() {
  switchToHistory()
  void refreshVersions()
}

function invalidateRange() {
  regenerationNotice.value = ''
  ++requestVersion
  resetGeneration()
  loading.value = false
  failure.value = ''
  prepared.value = undefined
  departments.value = []
  confirmed.value = false
  if (!questions.value.length) questions.value.push({ key: ++questionId, text: '' })
  recheck.value = questions.value.some((item) => item.text.trim())
}

function currentMdtSourceKey(): string | undefined {
  const demoFp = getClinicalDemoSourceFingerprint()
  return demoFp || clinicalSourceForRequest(MDT_PREPARE_PATH)
}

function sourceUnchanged() {
  if (initialSource === currentMdtSourceKey()) return true
  reset()
  blockedReason.value = '临床来源已变更，请重新进入病历。'
  return false
}

async function prepare(scope: Scope) {
  if (!sourceUnchanged()) return
  invalidateRange()
  const version = requestVersion
  lastScope = scope
  loading.value = true
  try {
    const result = await prepareMdt({ ...props.caseRef, ...scope })
    if (version !== requestVersion || !sourceUnchanged()) return
    if (result.history_only === true) {
      openHistory()
      return
    }
    const { admission_time, discharge_time, anchors, default_anchor_record_id, selected } = result
    calendar.value = { admission_time, discharge_time, anchors, default_anchor_record_id }
    mode.value = selected.mode
    activeEvent.value = anchors.find(
      (item) =>
        item.anchor_record_id === selected.anchor?.anchor_record_id &&
        item.anchor_type === selected.anchor?.anchor_type,
    )
    if (selected.mode === 'live' && (!scope.cutoff_time || !liveLimit.value))
      liveLimit.value = selected.cutoff_time
    cutoff.value = localValue(selected.cutoff_time)
    prepared.value = result
    departments.value = [...result.default_departments]
    if (enabled.value) void refreshVersions()
    return result
  } catch (error) {
    if (version !== requestVersion || !sourceUnchanged()) return
    if (!handleError(error)) {
      failure.value =
        error instanceof MdtPrepareError ? error.message : '读取病例资料失败，请重试。'
    }
  } finally {
    if (version === requestVersion) loading.value = false
  }
  return undefined
}

function handleError(error: unknown): boolean {
  if (!(error instanceof MdtPrepareError)) return false
  if (error.outdated && prepared.value) {
    const { mode, cutoff_time, anchor } = prepared.value.selected
    void prepare({ mode, cutoff_time, ...(anchor || {}) })
    submitHint.value = '取材已变化，请重新核对资料和讨论点。'
    return true
  }
  if (error.status && [401, 403, 404, 409].includes(error.status)) {
    reset()
    blockedReason.value = error.status === 403 ? '无权访问此材料' : error.message
    return true
  }
  return false
}

// 审核页仅传材料、修订号和提示标识。重新验权并按原版取材，不接受跨窗口传来的正文。
async function initialize() {
  const request = props.regeneration
  if (!request) {
    await prepare({})
    return
  }
  const version = ++requestVersion
  loading.value = true
  try {
    const draft = await getMdtDraft(props.caseRef, request.materialId)
    if (version !== requestVersion || !sourceUnchanged()) return
    if (draft.material_id === request.materialId && draft.history_only) {
      openHistory()
      return
    }
    if (
      draft.material_id !== request.materialId ||
      !draft.review_enabled ||
      !draft.permissions.can_regenerate
    ) {
      blockedReason.value = '此材料已无法重新生成，请重新查看最近任务。'
      return
    }
    if (draft.revision !== request.revision) {
      blockedReason.value = '材料已更新，请重新打开审核页。'
      return
    }
    const { mode, cutoff_time, anchor, content_json: content } = draft
    const result = await prepare({ mode, cutoff_time, ...anchor })
    if (!result || prepared.value !== result || !enabled.value) return
    const selected = result.selected
    const stale =
      draft.source_outdated ||
      selected.mode !== mode ||
      Date.parse(selected.cutoff_time) !== Date.parse(cutoff_time) ||
      selected.anchor?.anchor_type !== anchor?.anchor_type ||
      selected.anchor?.anchor_record_id !== anchor?.anchor_record_id
    questions.value = content.discussion_points
      .filter((item) => !stale || item.origin === 'doctor')
      .map((item) => ({
        key: ++questionId,
        text: item.text,
        aiOriginal: item.origin === 'ai' ? item.ai_original || item.text : undefined,
        requestId: item.origin === 'consultation' ? 'prior' : undefined,
      }))
    if (!stale) departments.value = [...content.departments]
    length.value = draft.length
    scene.value = draft.scene
    confirmed.value = false
    recheck.value = stale
    regenerationNotice.value = stale
      ? '取材已变化，仅保留手填讨论点，请核对后生成新版本。'
      : '请核对讨论点并重新确认。生成新版本不会更改原稿。'
    if (!stale && request.hintId) {
      const hint = content.extra_hints.find((item) => item.block_id === request.hintId)
      if (!hint || questions.value.length >= 5) {
        regenerationNotice.value = '未能添加提示，请检查提示是否有效或讨论点是否已满 5 条。'
      } else {
        questions.value.push({ key: ++questionId, text: hint.text, aiOriginal: hint.text })
        focusQuestion(questions.value.length - 1)
      }
    }
    if (!questions.value.length) addQuestion()
  } catch (error) {
    if (version === requestVersion && sourceUnchanged() && !handleError(error)) {
      failure.value = '无法读取原版讨论点，请重试。'
    }
  } finally {
    if (version === requestVersion) loading.value = false
  }
}

function review(id: string) {
  if (!submitting.value && sourceUnchanged()) emit('review', id)
}

watch(
  [() => props.open, caseKey, () => props.regeneration],
  ([open, key]) => {
    reset()
    if (!open) return
    initialSource = currentMdtSourceKey()
    if (key) void initialize()
    else failure.value = '缺少完整的病例标识，请重新打开病例。'
  },
  { immediate: true },
)
const unsubscribe = onClinicalSourceChange(sourceUnchanged)
onBeforeUnmount(() => {
  unsubscribe()
  ++requestVersion
})

function chooseEvent(event?: EventRecord) {
  if (
    mode.value === 'replay' &&
    event === activeEvent.value &&
    prepared.value &&
    (!event || cutoff.value === localValue(event.record_time))
  )
    return
  mode.value = 'replay'
  activeEvent.value = event
  cutoff.value = event ? localValue(event.record_time) : ''
  if (event) applyTime()
  else invalidateRange()
}

function chooseMode(next: MdtMode) {
  if (next === mode.value) return
  if (next === 'replay') {
    chooseEvent(
      calendar.value?.anchors.find(
        (item) =>
          item.anchor_type === 'consultation' &&
          item.anchor_record_id === calendar.value?.default_anchor_record_id,
      ),
    )
  } else {
    mode.value = next
    activeEvent.value = undefined
    cutoff.value = localValue(latest.value)
    void prepare({ mode: next })
  }
}

function applyTime() {
  if (timeError.value) {
    invalidateRange()
    return
  }
  const scope: Scope = { mode: mode.value, cutoff_time: proposedTime.value }
  if (mode.value === 'replay') {
    scope.anchor_type = activeEvent.value?.anchor_type || 'manual'
    scope.anchor_record_id = activeEvent.value?.anchor_record_id ?? null
  }
  void prepare(scope)
}

function focusQuestion(index: number) {
  void nextTick(() => questionsEl.value?.querySelectorAll('textarea')[index]?.focus())
}

function addQuestion(candidate?: PreparedCase['consultation_requests'][number]) {
  discardOffers()
  const blank = questions.value.findIndex((item) => !item.text.trim())
  const index = candidate && blank >= 0 ? blank : questions.value.length
  if (index >= 5) return
  questions.value[index] = {
    key: ++questionId,
    text: candidate?.purpose ?? '',
    requestId: candidate?.record_id,
  }
  confirmed.value = false
  focusQuestion(index)
}

function editQuestion() {
  confirmed.value = false
  submitHint.value = ''
  discardOffers()
}

function removeQuestion(index: number) {
  discardOffers()
  questions.value.splice(index, 1)
  if (!questions.value.length) addQuestion()
  else focusQuestion(Math.min(index, questions.value.length - 1))
  confirmed.value = false
}

function undoQuestion(index: number) {
  const previous = questions.value[index].previous
  if (!previous) return removeQuestion(index)
  questions.value[index] = previous
  discardOffers()
  confirmed.value = false
}
</script>

<template>
  <a-modal
    :open="open"
    wrap-class-name="mq-modal mdt-setup-modal"
    :width="selection ? 'min(760px, 92vw)' : 'min(1120px, 95vw)'"
    centered
    :closable="false"
    :footer="null"
    :keyboard="!deptDropdownOpen"
    :mask-closable="false"
    destroy-on-close
    @cancel="
      deptDropdownOpen = false;
      emit('update:open', false)
    "
  >
    <template #title>
      <div class="mdt-heading">
        <MqIconTile
          name="doc"
          tone="brand"
          :size="40"
        />
        <div>
          <h2 class="mq-card__title">
            {{ historyOnly ? 'MDT 历史材料' : calendar && !selection ? '生成 MDT 讨论材料' : 'MDT 讨论材料' }}
          </h2>
          <p
            v-if="historyOnly"
            class="mq-card__desc"
            role="status"
          >
            就诊号 {{ caseRef.visit_id }} · 当前仅可查看已授权的历史材料。
          </p>
          <p
            v-else-if="calendar"
            class="mq-card__desc"
          >
            就诊号 {{ caseRef.visit_id }}
            <template v-if="prepared?.department">
              · {{ prepared.department }}
            </template>
            · {{ displayDate(calendar.admission_time) }} 入院
            {{
              calendar.discharge_time
                ? '至 ' + displayDate(calendar.discharge_time) + ' 出院'
                : ' · 在院'
            }}
          </p>
        </div>
        <button
          ref="closeButton"
          type="button"
          class="mq-btn mdt-square"
          aria-label="关闭"
          @click="emit('update:open', false)"
        >
          <MqIcon name="close" />
        </button>
      </div>
    </template>
    <p
      v-if="windowError"
      class="mdt-warning"
      role="alert"
    >
      {{ windowError }}
    </p>
    <div
      v-if="blockedReason"
      class="mq-soft mdt-notice"
      role="alert"
    >
      {{ blockedReason }}
    </div>
    <MdtTaskPanel
      v-else-if="selection"
      :selection="selection"
      :history-only="historyOnly"
      :case-ref="caseRef"
      :source-unchanged="sourceUnchanged"
      :handle-error="handleError"
      @close="emit('update:open', false)"
      @back="backToList"
      @history="openHistory"
      @review="review"
    />
    <div
      v-else
      class="mdt-body"
      :class="{ 'mdt-task': historyOnly }"
      :aria-busy="loading || listLoading"
    >
      <div
        v-if="!calendar && !historyOnly"
        class="mq-soft mdt-notice"
        role="status"
      >
        {{ loading ? '正在准备病例资料…' : failure }}
        <button
          v-if="failure && caseKey"
          type="button"
          class="mq-btn"
          @click="initialize"
        >
          重试
        </button>
      </div>
      <template v-else>
        <div
          class="mdt-form"
          :inert="submitting"
        >
          <p
            v-if="historyOnly && !versions.length && !listError && !nextBefore"
            class="mq-soft mdt-notice"
            role="status"
          >
            {{ listLoading ? '正在读取历史材料…' : '暂无可查看的历史材料。' }}
          </p>
          <details
            v-if="versions.length || listError || nextBefore"
            ref="recentEl"
            class="mq-soft mdt-recent"
            :open="historyOnly"
          >
            <summary>{{ historyOnly ? '历史材料' : '最近任务' }} · {{ versions.length }} 个版本</summary>
            <div
              v-if="listError"
              class="mdt-row"
              role="alert"
            >
              {{ listError
              }}<button
                class="mq-btn"
                type="button"
                @click="loadEarlier"
              >
                重新读取
              </button>
            </div>
            <div
              v-for="item in versions"
              :key="item.material_id"
              class="mdt-row"
              :data-version="item.version"
            >
              <span>第 {{ item.version }} 版 · {{ modeLabels[item.mode] }} · 截至
                {{ formatPaddedQcTaskDateTime(item.cutoff_time) }}
                <template v-if="item.review_enabled && item.status === 'draft'">
                  · {{ item.pending_director ? '待二审' : '草稿待审核' }}
                </template>
                <template v-else-if="item.status === 'reviewed'"> · 已审核</template>
                <template v-else-if="item.status === 'archived'"> · 已归档</template>
              </span>
              <button
                v-if="
                  item.review_enabled && ['draft', 'reviewed', 'archived'].includes(item.status)
                "
                class="mq-btn"
                type="button"
                @click="review(item.material_id)"
              >
                {{ !historyOnly && item.status === 'draft' ? '进入审核' : '查看材料' }}
              </button>
              <button
                v-else
                class="mq-btn"
                type="button"
                @click="showVersion(item)"
              >
                {{
                  item.status === 'generating'
                    ? '查看进度'
                    : item.status === 'draft'
                      ? '查看草稿'
                      : '查看失败原因'
                }}
              </button>
            </div>
            <div
              v-if="historyOnly && nextBefore && !listError"
              class="mdt-row"
            >
              <button
                class="mq-btn"
                type="button"
                :disabled="listLoading"
                @click="loadEarlier"
              >
                {{ listLoading ? '正在读取历史材料…' : '加载更早版本' }}
              </button>
            </div>
          </details>
          <section
            v-if="calendar"
            class="mdt-block"
          >
            <div class="mdt-row">
              <h3>取材范围</h3>
              <div
                class="mq-segmented"
                role="group"
                aria-label="生成模式"
              >
                <button
                  v-for="choice in modes"
                  :key="choice"
                  type="button"
                  class="mq-segmented__item"
                  :class="{ 'is-active': choice === mode }"
                  :aria-pressed="choice === mode"
                  @click="chooseMode(choice)"
                >
                  {{ modeLabels[choice] }}
                </button>
              </div>
            </div>
            <p
              v-if="calendar.discharge_time && !calendar.default_anchor_record_id"
              class="mdt-warning"
            >
              未找到默认会诊时点。可按出院时间复盘，或在回放中手动选择时间。
            </p>
            <template v-if="mode === 'replay'">
              <div
                class="mdt-timeline"
                role="group"
                aria-label="会诊时间轴"
              >
                <button
                  v-for="event in calendar.anchors"
                  :key="event.anchor_type + event.anchor_record_id"
                  type="button"
                  class="mq-inset"
                  :aria-pressed="event === activeEvent"
                  @click="chooseEvent(event)"
                >
                  <time class="mq-mono">{{ displayDate(event.record_time) }}</time>
                  <strong>{{
                    event.department && event.department !== '多学科会诊'
                      ? event.department
                      : '科室未注明'
                  }}</strong>
                  <span>{{
                    event.anchor_type === 'consultation' && event.is_mdt
                      ? '多学科会诊'
                      : eventLabels[event.anchor_type]
                  }}</span>
                </button>
                <button
                  type="button"
                  class="mq-inset"
                  :aria-pressed="!activeEvent"
                  @click="chooseEvent()"
                >
                  <MqIcon name="history" />
                  <strong>手动选择</strong>
                  <span>住院期间</span>
                </button>
              </div>
            </template>
            <div
              v-if="mode === 'post_discharge'"
              class="mq-soft mdt-notice"
            >
              <strong>出院后复盘材料</strong> · 截至出院时刻 {{ displayDate(latest) }}
            </div>
            <div
              v-else
              class="mdt-time"
            >
              <label class="mq-field">
                <span class="mq-field__label">截止时间 · 院区时间</span>
                <input
                  v-model="cutoff"
                  class="mq-input"
                  type="datetime-local"
                  step="1"
                  :min="localValue(calendar.admission_time)"
                  :max="localValue(latest)"
                  @input="invalidateRange"
                  @keydown.enter.prevent="!prepared && !loading && applyTime()"
                >
              </label>
              <button
                type="button"
                class="mq-btn"
                :disabled="!!timeError || !!prepared || loading"
                @click="applyTime"
              >
                应用时间
              </button>
            </div>
            <p
              v-if="timeError"
              role="alert"
              class="mdt-warning"
            >
              {{ timeError }}
            </p>
            <p class="mq-field__hint">
              仅使用截止时间之前已可见的资料。<template v-if="mode === 'replay'">
                排除所选记录及该时点前 24 小时内的会诊。{{
                  activeEvent ? '调早截止时间不改变所选记录。' : '手动选择的时间即为回放时点。'
                }}
              </template><template v-else-if="mode === 'live'">
                可向前调整，保留此前的普通会诊。
              </template>
            </p>
          </section>
          <section
            v-if="calendar"
            ref="questionsEl"
            class="mdt-block"
          >
            <div class="mdt-row">
              <h3>讨论点 <span class="mq-field__required">*</span> <small>1–5 条</small></h3>
              <button
                type="button"
                class="mq-btn"
                :disabled="!enabled || !!inputError || suggesting || submitting"
                @click="suggest"
              >
                {{ suggesting ? '读取建议中…' : 'AI 补充建议' }}
              </button>
            </div>
            <p
              v-if="regenerationNotice"
              role="status"
              class="mq-soft mdt-notice"
            >
              {{ regenerationNotice }}
            </p>
            <p
              v-if="suggestionHint"
              role="status"
              class="mq-field__hint"
            >
              {{ suggestionHint }}
            </p>
            <div
              v-for="offer in offers"
              :key="offer.kind + offer.target + offer.text"
              class="mq-soft mdt-offer mdt-block"
            >
              <strong>{{ offer.kind }}
                {{
                  offer.target ? ' · ' + questions.find((q) => q.key === offer.target)?.text : ''
                }}</strong>
              <p>{{ offer.text }}</p>
              <small v-if="offer.reason">{{ offer.reason }}</small>
              <small>来源 · {{ offer.sources.join('、') }}</small>
              <textarea
                v-if="offer.editing"
                v-model="offer.edited"
                class="mq-input"
                aria-label="修改建议"
                rows="2"
              />
              <div class="mdt-row">
                <button
                  type="button"
                  class="mq-btn"
                  @click="offers = offers.filter((o) => o !== offer)"
                >
                  忽略
                </button>
                <button
                  v-if="!offer.editing"
                  type="button"
                  class="mq-btn"
                  @click="offer.editing = true"
                >
                  修改后采纳
                </button>
                <button
                  type="button"
                  class="mq-btn mq-btn--primary"
                  :disabled="!canAdopt(offer)"
                  @click="adopt(offer)"
                >
                  {{ offer.editing ? '确认采纳' : '采纳' }}
                </button>
              </div>
            </div>
            <p
              v-if="prepared?.prefill_reason"
              class="mq-field__hint"
            >
              {{ prepared.prefill_reason }} 请手动填写。
            </p>
            <div
              v-for="request in prepared?.consultation_requests"
              :key="request.record_id"
              class="mq-soft mdt-notice"
            >
              <div>
                <small>会诊申请 · {{ displayDate(request.request_time) }}</small>
                <p>{{ request.purpose }}</p>
              </div>
              <button
                class="mq-btn"
                type="button"
                :disabled="
                  (questions.length >= 5 && allFilled) ||
                    questions.some((item) => item.requestId === request.record_id)
                "
                @click="addQuestion(request)"
              >
                加入讨论点
              </button>
            </div>
            <div
              v-for="(question, index) in questions"
              :key="question.key"
              class="mdt-question"
            >
              <span class="mq-mono">0{{ index + 1 }}</span>
              <div>
                <small v-if="question.requestId">来自会诊申请</small>
                <div
                  v-if="question.aiOriginal"
                  class="mdt-row"
                >
                  <small>已采纳 AI 建议</small>
                  <button
                    class="mq-btn"
                    type="button"
                    @click="undoQuestion(index)"
                  >
                    撤回采纳
                  </button>
                </div>
                <textarea
                  v-model="question.text"
                  class="mq-input"
                  :aria-label="'讨论点 ' + (index + 1)"
                  rows="2"
                  placeholder="请写下希望与各科讨论的问题"
                  @input="editQuestion"
                />
              </div>
              <button
                type="button"
                class="mq-btn mdt-square"
                :aria-label="'删除讨论点 ' + (index + 1)"
                :disabled="questions.length === 1 && !question.text"
                @click="removeQuestion(index)"
              >
                <MqIcon name="remove" />
              </button>
            </div>
            <div class="mdt-row">
              <button
                type="button"
                class="mq-btn"
                :disabled="questions.length >= 5"
                @click="addQuestion()"
              >
                <MqIcon
                  name="add"
                  :size="16"
                />添加讨论点
              </button>
              <label
                class="mdt-confirm"
                :class="{ 'mdt-warning': recheck && !confirmed }"
              >
                <input
                  v-model="confirmed"
                  type="checkbox"
                  :disabled="!allFilled || !prepared || !!inputError || suggesting"
                >
                {{ recheck && !confirmed ? '范围已变，请重新确认' : '已核对以上讨论点' }}
              </label>
            </div>
          </section>
          <section
            v-if="calendar"
            class="mdt-block"
          >
            <h3>拟请科室</h3>
            <a-select
              :key="prepared?.source_content_hash"
              v-model:value="departments"
              mode="tags"
              aria-label="拟请科室"
              placeholder="可多选，输入科室名称后按回车添加"
              :options="prepared?.default_departments.map((value) => ({ value, label: value }))"
              :disabled="!prepared"
              :token-separators="['、', '，', ',']"
              @dropdown-visible-change="(open: boolean) => (deptDropdownOpen = open)"
              @keydown="onDeptKeydown"
              @change="adoptedDepts = adoptedDepts.filter((d) => departments.includes(d))"
            />
            <div
              v-for="dept in adoptedDepts"
              :key="dept"
              class="mdt-row"
            >
              <small>AI 建议 · {{ dept }}</small>
              <button
                class="mq-btn"
                type="button"
                @click="undoDepartment(dept)"
              >
                撤回科室
              </button>
            </div>
            <div class="mdt-options">
              <label class="mq-field">
                <span class="mq-field__label">篇幅</span>
                <select
                  v-model="length"
                  class="mq-input"
                >
                  <option value="standard">标准版 · 约 2500 字</option>
                  <option value="brief">精简版 · 约 1200–1500 字</option>
                </select>
              </label>
              <label class="mq-field">
                <span class="mq-field__label">使用场景</span>
                <select
                  v-model="scene"
                  class="mq-input"
                >
                  <option value="internal">院内 MDT</option>
                  <option value="external">院外 MDT</option>
                  <option value="remote">远程 MDT</option>
                </select>
              </label>
            </div>
          </section>
        </div>

        <aside
          v-if="calendar"
          class="mq-soft mdt-clues"
          aria-live="polite"
        >
          <p
            v-if="loading"
            role="status"
          >
            正在准备所选范围的资料…
          </p>
          <div
            v-else-if="failure"
            class="mdt-row"
            role="alert"
          >
            {{ failure }}
            <button
              type="button"
              class="mq-btn"
              @click="prepare(lastScope)"
            >
              重试
            </button>
          </div>
          <p v-else-if="!prepared">
            请先选择并应用截止时间。
          </p>
          <template v-else>
            <div class="mdt-block">
              <h3>资料来源</h3>
              <div class="mdt-sources">
                <span
                  v-for="(label, key) in sourceLabels"
                  :key="key"
                  class="mq-status"
                  :class="
                    prepared.availability[key] === 'available'
                      ? 'mq-status--success'
                      : 'mq-status--warning'
                  "
                >{{ label }} · {{ availabilityLabels[prepared.availability[key]] }}</span>
              </div>
              <p
                v-for="warning in prepared.warnings"
                :key="warning"
                class="mdt-warning"
              >
                {{ warning }}
              </p>
              <p
                v-for="gap in prepared.gaps.qc"
                :key="gap"
              >
                质控缺口 · {{ gap }}
              </p>
              <p
                v-for="gap in prepared.gaps.department_checklist"
                :key="gap"
              >
                科室清单 · {{ gap }}
              </p>
            </div>
            <section
              class="mdt-block"
              aria-label="生成计划"
            >
              <h3>生成计划 <small>预计取材</small></h3>
              <div class="mq-inset mdt-counts">
                <div
                  v-for="[label, count, unit] in counts"
                  :key="label"
                >
                  <small>{{ label }}</small>
                  <span><b>{{ count }}</b> {{ unit }}</span>
                </div>
              </div>
            </section>
            <div
              v-if="prepared.nominations?.anomalies?.length || prepared.nominations?.rules?.length"
              class="mdt-block"
            >
              <h3>需核对的线索</h3>
              <p
                v-for="a in prepared.nominations?.anomalies"
                :key="'a' + a.id"
              >
                异常候选 · {{ a.text }}
              </p>
              <p
                v-for="r in prepared.nominations?.rules"
                :key="'r' + r.id"
              >
                用药风险候选 · {{ r.text }}
              </p>
            </div>
            <div class="mdt-block mdt-clue-section">
              <div class="mdt-row">
                <h3>病历线索</h3>
                <small>线索取自病历 · {{ prepared.clues.length }} 条</small>
              </div>
              <div class="mdt-clue-scroll">
                <div
                  v-for="(clue, index) in prepared.clues"
                  :key="index"
                  class="mdt-clue"
                >
                  <small>{{ clue.source }}
                    {{ clue.available_at ? ' · ' + displayDate(clue.available_at) : '' }}</small>
                  <p>{{ clue.text }}</p>
                </div>
                <p v-if="!prepared.clues.length">
                  所选范围内暂无可核实线索。
                </p>
              </div>
            </div>
          </template>
        </aside>
      </template>
    </div>
    <footer
      v-if="calendar && !selection"
      class="mdt-footer"
    >
      <p
        v-if="inputError || submitHint"
        class="mdt-warning"
        role="alert"
      >
        {{ inputError || submitHint }}
      </p>
      <p
        v-else-if="!enabled"
        class="mq-field__hint"
      >
        {{ prepared ? '当前仅开放取材准备。关闭后不保留设置。' : '请先核对取材范围。' }}
      </p>
      <p
        v-else
        class="mq-field__hint"
      >
        {{ !confirmed ? '请填写并确认 1–5 条讨论点。' : '生成的草稿须经医生审核。' }}
      </p>
      <div class="mdt-row">
        <button
          class="mq-btn"
          type="button"
          @click="emit('update:open', false)"
        >
          取消
        </button>
        <button
          class="mq-btn mq-btn--primary"
          type="button"
          :disabled="!canSubmit"
          @click="submit"
        >
          {{ submitting ? '提交中…' : regeneration ? '生成新版本' : '生成材料' }}
        </button>
      </div>
    </footer>
  </a-modal>
</template>

<style src="../styles/mdt-material.css"></style>
