<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { Modal as AModal, Select as ASelect } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import {
  MdtPrepareError,
  prepareMdt,
  type AnchorType,
  type MdtMode,
  type PanoramaCaseRef,
  type PreparedCase,
  type PrepareRequest,
} from '@/services/mdt-material-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import { clinicalSourceForRequest, MDT_PREPARE_PATH } from '@/utils/clinical-source'

const props = defineProps<{ open: boolean; caseRef: PanoramaCaseRef }>()
const emit = defineEmits<{ 'update:open': [open: boolean] }>()

type Calendar = Pick<
  PreparedCase,
  'admission_time' | 'discharge_time' | 'anchors' | 'default_anchor_record_id'
>
type EventRecord = Calendar['anchors'][number]
type Scope = Omit<PrepareRequest, keyof PanoramaCaseRef>
type Question = { key: number; text: string; requestId?: string }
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
const loading = ref(false)
const blockedReason = ref('')
const failure = ref('')
const mode = ref<MdtMode>('live')
const activeEvent = shallowRef<EventRecord>()
const cutoff = ref('')
const liveLimit = ref('')
const questions = ref<Question[]>([])
const confirmed = ref(false)
const recheck = ref(false)
const departments = ref<string[]>([])
const length = ref('standard')
const scene = ref('internal')
const questionsEl = ref<HTMLElement>()
let requestVersion = 0
let questionId = 0
let lastScope: Scope = {}
let initialSource: string | undefined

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
  calendar.value = prepared.value = activeEvent.value = undefined
  cutoff.value = liveLimit.value = failure.value = ''
  loading.value = confirmed.value = recheck.value = false
  blockedReason.value = ''
  departments.value = []
  questions.value = [{ key: ++questionId, text: '' }]
  length.value = 'standard'
  scene.value = 'internal'
  lastScope = {}
}

function invalidateRange() {
  ++requestVersion
  loading.value = false
  failure.value = ''
  prepared.value = undefined
  departments.value = []
  confirmed.value = false
  questions.value = questions.value.filter((item) => item.requestId === undefined)
  if (!questions.value.length) questions.value.push({ key: ++questionId, text: '' })
  recheck.value = questions.value.some((item) => item.text.trim())
}

function sourceUnchanged() {
  if (initialSource === clinicalSourceForRequest(MDT_PREPARE_PATH)) return true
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
    const { admission_time, discharge_time, anchors, default_anchor_record_id, selected } = result
    calendar.value = { admission_time, discharge_time, anchors, default_anchor_record_id }
    mode.value = selected.mode
    activeEvent.value = anchors.find(
      (item) =>
        item.anchor_record_id === selected.anchor?.anchor_record_id &&
        item.anchor_type === selected.anchor?.anchor_type,
    )
    if (selected.mode === 'live' && !scope.cutoff_time) liveLimit.value = selected.cutoff_time
    cutoff.value = localValue(selected.cutoff_time)
    prepared.value = result
    departments.value = [...result.default_departments]
  } catch (error) {
    if (version !== requestVersion || !sourceUnchanged()) return
    if (
      error instanceof MdtPrepareError &&
      (error.status === 401 || error.status === 403 || error.status === 404 || error.status === 409)
    ) {
      reset()
      blockedReason.value = error.status === 403 ? '无权访问此材料' : error.message
    } else {
      failure.value =
        error instanceof MdtPrepareError ? error.message : '读取病例资料失败，请重试。'
    }
  } finally {
    if (version === requestVersion) loading.value = false
  }
}

watch(
  [() => props.open, caseKey],
  ([open, key]) => {
    reset()
    if (!open) return
    initialSource = clinicalSourceForRequest(MDT_PREPARE_PATH)
    if (key) void prepare({})
    else failure.value = '缺少完整的病例标识，请重新打开病例。'
  },
  { immediate: true },
)
onBeforeUnmount(() => {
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

function removeQuestion(index: number) {
  questions.value.splice(index, 1)
  if (!questions.value.length) addQuestion()
  else focusQuestion(Math.min(index, questions.value.length - 1))
  confirmed.value = false
}
</script>

<template>
  <a-modal
    :open="open"
    wrap-class-name="mq-modal mdt-setup-modal"
    width="min(1120px, 95vw)"
    centered
    :closable="false"
    :footer="null"
    :mask-closable="false"
    destroy-on-close
    @cancel="emit('update:open', false)"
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
            生成 MDT 讨论材料
          </h2>
          <p
            v-if="calendar"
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
          type="button"
          class="mq-btn mdt-square"
          aria-label="关闭"
          @click="emit('update:open', false)"
        >
          <MqIcon name="close" />
        </button>
      </div>
    </template>
    <div
      v-if="blockedReason"
      class="mq-soft mdt-notice"
      role="alert"
    >
      {{ blockedReason }}
    </div>
    <div
      v-else
      class="mdt-body"
      :aria-busy="loading"
    >
      <div
        v-if="!calendar"
        class="mq-soft mdt-notice"
        role="status"
      >
        {{ loading ? '正在准备病例资料…' : failure }}
        <button
          v-if="failure && caseKey"
          type="button"
          class="mq-btn"
          @click="prepare({})"
        >
          重试
        </button>
      </div>
      <template v-else>
        <div class="mdt-form">
          <section class="mdt-block">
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
            ref="questionsEl"
            class="mdt-block"
          >
            <div class="mdt-row">
              <h3>讨论点 <span class="mq-field__required">*</span> <small>1–5 条</small></h3>
              <button
                type="button"
                class="mq-btn"
                disabled
              >
                AI 补充建议
              </button>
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
                <textarea
                  v-model="question.text"
                  class="mq-input"
                  :aria-label="'讨论点 ' + (index + 1)"
                  rows="2"
                  placeholder="请写下希望与各科讨论的问题"
                  @input="confirmed = false"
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
                  :disabled="!allFilled || !prepared"
                >
                {{ recheck && !confirmed ? '范围已变，请重新确认' : '已核对以上讨论点' }}
              </label>
            </div>
          </section>
          <section class="mdt-block">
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
            />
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
                  <option value="external">院外远程</option>
                </select>
              </label>
            </div>
          </section>
        </div>

        <aside
          class="mq-soft mdt-clues"
          aria-live="polite"
        >
          <div class="mdt-row">
            <h3>病历线索</h3>
            <small>未调用模型</small>
          </div>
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
            <div>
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
          </template>
        </aside>
      </template>
    </div>
    <footer
      v-if="calendar"
      class="mdt-footer"
    >
      <p class="mq-field__hint">
        当前可核对取材范围，AI 补充建议和材料生成尚未接入。关闭后不保留设置。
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
          disabled
        >
          生成材料
        </button>
      </div>
    </footer>
  </a-modal>
</template>

<style scoped src="../styles/mdt-material.css"></style>
