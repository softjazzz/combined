<template>
  <section
    class="discharge"
    aria-label="出院记录起草"
    @copy="guardCopy"
    @cut="guardCopy"
  >
    <header class="toolbar">
      <strong>标准出院记录</strong>
      <span
        v-if="draft"
        class="mq-status mq-status--info"
      >
        {{ draft.mode === 'replay' ? '已出院回放' : '在院拟出院' }}
      </span>
      <span v-if="draft">
        {{ draft.method }}
        <template v-if="draft.generation"> · {{ (draft.generation.elapsed_ms / 1000).toFixed(1) }} 秒</template>
      </span>
      <span class="spacer" />
      <Button
        v-if="draft"
        :disabled="busy"
        :loading="regenerating"
        @click="confirmReset = true"
      >
        重新生成
      </Button>
      <template v-if="output">
        <Button @click="copyText">
          复制纯文本
        </Button>
        <Button @click="downloadReviewed(output, 'docx')">
          Word
        </Button>
        <Button @click="downloadReviewed(output, 'pdf')">
          PDF
        </Button>
      </template>
    </header>
    <div class="notice">
      AI 辅助生成，仅供参考，须经主管医师审核确认。仅在本次病历窗口保留，关闭后清空。
    </div>
    <Alert
      v-if="error"
      type="error"
      :message="error"
      show-icon
    />
    <div
      v-if="!draft"
      class="empty"
    >
      <Spin v-if="busy" />
      <strong>{{ busy ? '正在核对登记、文书和出院处方…' : '从本次住院材料起草' }}</strong>
      <p>自动识别在院与已出院场景，排除原出院记录。死亡及特殊模板请另行书写。</p>
      <label class="model-choice">
        起草模型
        <select
          v-model="model"
          :disabled="busy"
        >
          <option
            v-for="item in modelOptions"
            :key="item.value"
            :value="item.value"
          >
            {{ item.label }}
          </option>
        </select>
      </label>
      <span
        v-if="model"
        class="notice"
      >千问仅处理脱敏词和占位符，诊断、日期、医嘱和带药由本地取材。</span>
      <Button
        v-if="!busy"
        type="primary"
        @click="generate"
      >
        {{ error ? '重试' : '生成草稿' }}
      </Button>
    </div>
    <div
      v-else
      class="workspace"
    >
      <main
        ref="paper"
        class="paper mq-card"
      >
        <div class="dates">
          <span>{{ draft.department || '科室未提供' }}</span>
          <span>入院 {{ draft.admission || '未取得' }}</span>
          <span>出院 {{ draft.discharge || '尚未登记' }} {{ draft.discharge_source }}</span>
        </div>
        <section
          v-for="field in draft.fields"
          :key="field.key"
          class="field"
          :data-section="field.key"
          :class="{ active: current?.key === field.key }"
          @focusin="current = field"
        >
          <div class="field-head">
            <strong>{{ field.title }}</strong>
            <span
              v-if="field.key === 'medication' && !field.locked"
              class="changed"
            >{{ medicationLabel }}</span>
            <span
              v-else-if="values[field.key] !== field.text"
              class="changed"
            >人工编辑</span>
            <span
              v-else-if="field.ai_written"
              class="mq-status mq-status--info"
            >AI 改写 · 请核对原句</span>
            <span
              v-else-if="!field.text"
              class="changed"
            >{{ field.key === 'discharge_dx' && draft.mode === 'inpatient' ? '待医生核定' : '需补录' }}</span>
            <button
              class="source"
              type="button"
              @click="focus(field)"
            >
              {{ field.source || (field.evidence.length ? field.evidence.length + ' 条依据' : '核对来源') }}
            </button>
          </div>
          <p
            v-if="field.locked"
            class="text"
          >
            {{ field.text }}
          </p>
          <p
            v-else-if="field.key === 'medication'"
            class="changed"
          >
            {{ decision === 'none' ? '无出院带药（医生已明确选择）' : '暂未取得可用处方，请在自检区核实' }}
            <button
              class="source"
              type="button"
              @click="switchTab('check', true)"
            >
              查看带药核对项
            </button>
          </p>
          <Input.TextArea
            v-else
            :value="values[field.key]"
            :aria-label="field.title"
            :disabled="busy || !draft.can_review"
            :maxlength="20000"
            :auto-size="{ minRows: 2, maxRows: 14 }"
            placeholder="未提取到明确依据，请核对后补录"
            @update:value="edit(field.key, $event)"
          />
        </section>
      </main>
      <aside
        ref="sidebar"
        class="review mq-card"
      >
        <div class="tab-bar">
          <div class="mq-segmented">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': view === tab.key }"
              @click="switchTab(tab.key)"
            >
              {{ tab.label }}{{ tab.key === 'check' && problems.length ? ' · ' + problems.length : '' }}
            </button>
          </div>
        </div>
        <div
          v-if="view === 'check'"
          class="checks"
        >
          <h3>{{ output ? '已审核' : '审核前核对' }}</h3>
          <template v-if="draft.verification">
            <section class="review-item">
              <strong>出院带药</strong>
              <template v-if="draft.verification.prescription === 'available'">
                <p>有效处方已锁定，请核对以下明细。</p>
                <p class="text rx-lines">
                  {{ values.medication }}
                </p>
                <Checkbox
                  :checked="decision === 'verify'"
                  :disabled="busy || !draft.can_review"
                  @change="setDecision(decision === 'verify' ? 'pending' : 'verify')"
                >
                  已核实药名、剂量及单位、途径和频次
                </Checkbox>
              </template>
              <template v-else-if="draft.verification.prescription === 'empty'">
                <p class="changed">
                  未见处方行。尚未取得处方时请保留待核实状态。
                </p>
                <Checkbox
                  :disabled="busy || !draft.can_review"
                  :checked="decision === 'none'"
                  @change="setDecision(decision === 'none' ? 'pending' : 'none')"
                >
                  经核实，本次无出院带药
                </Checkbox>
                <Input.TextArea
                  v-if="decision === 'none'"
                  :value="reason"
                  :disabled="busy"
                  :maxlength="300"
                  aria-label="无带药核实依据"
                  placeholder="填写核实依据，例如所查文书及结论"
                  @update:value="setReason"
                />
              </template>
              <p
                v-else
                class="changed"
              >
                处方来源或时间待核实，请重新取材。当前不能确认无带药。
              </p>
            </section>
            <section class="review-item">
              <strong>出院决定 · 病程线索</strong>
              <p v-if="!draft.verification.opinions.length">
                未找到可定位原句，请查阅原始病程。
              </p>
              <details
                v-for="(opinion, i) in draft.verification.opinions"
                :key="i"
                :open="i === 0"
              >
                <summary>{{ opinion.suggested ? 'AI 提示 · ' : '' }}{{ opinion.title }} {{ opinion.time }}</summary>
                <p class="text">
                  {{ opinion.quote }}
                </p>
                <p
                  v-if="opinion.timing !== 'within'"
                  class="changed"
                >
                  {{ opinion.timing === 'late' ? '文书版本晚于取材时间' : '文书版本时点未核实' }}
                </p>
              </details>
              <p>请核实决定人和前提条件。患方申请不能代替上级医师意见。</p>
            </section>
            <section
              v-if="draft.verification.diagnoses.length"
              class="review-item"
            >
              <strong>入院诊断对照</strong>
              <div
                v-for="candidate in draft.verification.diagnoses"
                :key="candidate.title + candidate.document_id"
              >
                <span :class="{ changed: candidate.differs }">
                  {{ candidate.title }} · {{ candidate.differs ? '与生成稿有差异' : '与生成稿一致' }}
                </span>
                <p class="text">
                  {{ candidate.text }}
                </p>
                <Button
                  v-if="draft.can_review && !admissionLocked && values.admission_dx !== candidate.text"
                  size="small"
                  :disabled="busy"
                  @click="edit('admission_dx', candidate.text)"
                >
                  采用此来源
                </Button>
              </div>
            </section>
          </template>
          <section
            v-if="checked && !problems.length && !pendingDiagnosis"
            ref="taskList"
            class="review-item"
          >
            <strong>请逐项确认 · {{ acknowledged.length }}/{{ Object.keys(checked.tasks).length }}</strong>
            <div
              v-for="(text, key) in checked.tasks"
              :key="key"
              class="review-task"
            >
              <Checkbox
                :checked="acknowledged.includes(key)"
                :disabled="busy"
                @change="toggleTask(key)"
              >
                {{ text }}
              </Checkbox>
            </div>
          </section>
          <div class="index">
            <button
              v-for="field in draft.fields"
              :key="field.key"
              type="button"
              @click="locate(field)"
            >
              <strong>{{ field.title }}</strong>
              <span :class="{ changed: !values[field.key]?.trim() }">
                {{ fieldStatus(field) }}
              </span>
            </button>
          </div>
          <p v-if="draft.deadline">
            按出院后 24 小时计算，原文书完成期限为 {{ draft.deadline }}。
          </p>
          <p
            v-if="pendingDiagnosis"
            class="changed"
          >
            在院拟稿 · 出院诊断待核定，请核对病程依据并填写后再审核。
          </p>
          <div
            v-if="problems.length"
            ref="problemList"
            role="alert"
            class="problem"
          >
            <strong>暂不能导出</strong>
            <p
              v-for="item in problems"
              :key="item"
            >
              {{ item }}
            </p>
          </div>
          <p
            v-if="draft.oncology"
            class="changed"
          >
            请核实肿瘤后续诊疗计划、治疗安排、复诊时间和随访要求。
          </p>
          <p
            v-for="item in draft.warnings"
            :key="item"
            class="changed"
          >
            {{ item }}
          </p>
          <template v-if="!output && !edited">
            <p
              v-for="reminder in reminders"
              :key="reminder"
              class="changed"
            >
              {{ reminder }}
            </p>
          </template>
          <p>请逐栏核对诊断顺序、诊疗措施、病情变化和转归，确认手术、抢救、输血、病理、危急值及转科等事件无遗漏。</p>
          <p>请核对末次查房、出院意见、带药四要素和复诊安排。正式文书完成时限请以院内系统为准。</p>
        </div>
        <template v-else-if="view === 'original'">
          <h3>原出院记录 · 仅供对照</h3>
          <p v-if="!originals.length">
            当前病历未返回原出院记录正文。
          </p>
          <p
            v-for="doc in originals"
            :key="doc.key"
            class="text"
          >
            {{ doc.content }}
          </p>
        </template>
        <template v-else-if="current">
          <h3>{{ current.title }} · 生成依据</h3>
          <p
            v-if="values[current.key] !== current.text"
            class="changed"
          >
            已人工编辑，原始依据仅对应生成版本。
          </p>
          <p
            v-if="current.source"
            class="text"
          >
            {{ current.source }}{{ '\n' }}{{ current.text }}
          </p>
          <p v-else-if="!current.evidence.length">
            缺少明确来源，请返回文书对比核实。
          </p>
          <article
            v-for="(fact, index) in current.evidence"
            :key="index"
          >
            <strong>{{ fact.event || fact.title }}</strong>
            <div>{{ fact.time }}</div>
            <p>{{ fact.quote }}</p>
            <details v-if="sourceText(fact)">
              <summary>查看文书上下文</summary>
              <p class="text">
                {{ sourceText(fact) }}
              </p>
            </details>
          </article>
        </template>
      </aside>
    </div>
    <footer
      v-if="draft"
      class="toolbar"
    >
      <span v-if="!draft.can_review">只读预览 · 仅本人名下病历的主管医生可审核导出</span>
      <span
        v-else-if="output"
        class="mq-status mq-status--success"
      >本稿已审核，修改后须重新确认</span>
      <template v-else>
        <Button
          v-if="!checked || problems.length || pendingDiagnosis"
          type="primary"
          :loading="busy"
          @click="runCheck"
        >
          运行自检
        </Button>
        <Checkbox
          v-else
          v-model:checked="confirmed"
          :disabled="busy || !allChecked"
        >
          我已逐栏核实原始材料、人工修改及全部提示，确认本稿内容
        </Checkbox>
        <span class="spacer" />
        <Button
          v-if="checked && !problems.length && !pendingDiagnosis"
          type="primary"
          :loading="busy"
          :disabled="!confirmed || !allChecked"
          @click="review"
        >
          审核并准备导出
        </Button>
      </template>
    </footer>
    <Modal
      v-model:open="confirmReset"
      title="重新生成出院记录"
      wrap-class-name="mq-modal"
      ok-text="重新生成"
      cancel-text="保留当前稿"
      @ok="generate"
    >
      <p class="mq-soft">
        成功后将替换当前稿，并清空本次编辑和审核结果。生成失败保留当前稿。
      </p>
      <label class="model-choice">
        起草模型
        <select
          v-model="model"
          :disabled="busy"
        >
          <option
            v-for="item in modelOptions"
            :key="item.value"
            :value="item.value"
          >
            {{ item.label }}
          </option>
        </select>
      </label>
    </Modal>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { Alert, Button, Checkbox, Input, message, Modal, Spin } from 'ant-design-vue'
import { extractApiErrorMessageFromError } from '@/utils/api-envelope'
import {
  checkDraft, downloadReviewed, generateDraft, reviewDraft, type CheckRequest, type CheckResult,
  type DischargeCase, type DischargeDraft, type DischargeModel,
  type DraftField, type Evidence, type ReviewOutput,
} from '@/services/discharge-records'
import type { EditableMedicalRecordDocument } from '../customer-sample-validation/types'

const props = defineProps<{ identity: DischargeCase; documents: EditableMedicalRecordDocument[] }>()
const draft = ref<DischargeDraft>()
const modelOptions: { value: DischargeModel | ''; label: string }[] = [
  { value: '', label: '按系统配置' },
  { value: 'qwen4-35b-a3b', label: 'Qwen4 35B A3B' },
  { value: 'qwen3.8-flash', label: 'Qwen3.8 Flash' },
]
const model = ref<DischargeModel | ''>('')
const regenerating = ref(false)
const values = ref<Record<string, string>>({})
const output = ref<ReviewOutput>()
const current = ref<DraftField>()
const confirmed = ref(false)
const checked = ref<CheckResult>()
const decision = ref<CheckRequest['medication_decision']>('pending')
const reason = ref('')
const acknowledged = ref<string[]>([])
const taskList = ref<HTMLElement>()
const problemList = ref<HTMLElement>()
const admissionLocked = computed(() => draft.value?.fields.find(f => f.key === 'admission_dx')?.locked)
const busy = ref(false)
const error = ref('')
const issues = ref<string[]>([])
const confirmReset = ref(false)
const view = ref('check')
const paper = ref<HTMLElement>()
const sidebar = ref<HTMLElement>()
const medicationLabel = computed(() => {
  if (draft.value?.verification?.prescription === 'unavailable') return '需重新取材'
  if (decision.value === 'none') return reason.value.trim() ? '已确认无带药' : '需填写核实依据'
  return '待核实'
})

function fieldStatus(field: DraftField) {
  if (field.key === 'medication' && !field.locked) return medicationLabel.value
  if (!values.value[field.key]?.trim()) return '需补录'
  if (values.value[field.key] !== field.text) return '人工编辑'
  return field.source || field.evidence.length + ' 条依据'
}
const edited = computed(() => draft.value?.fields.some(field => field.text !== values.value[field.key]))
const reminders = computed(() => draft.value?.reminders?.filter(text => !text.endsWith('缺失或含占位符')) || [])
const controller = new AbortController()
onBeforeUnmount(() => controller.abort())
const tabs = computed(() => [
  { key: 'check', label: '自检' }, { key: 'source', label: '依据' },
  ...(draft.value?.mode === 'replay' ? [{ key: 'original', label: '原件对照' }] : []),
])
const originals = computed(() => props.documents.filter(d => d.document_type === 'discharge_record' && d.content))
const pendingDiagnosis = computed(() => checked.value?.pending?.includes('discharge_dx') ||
  (draft.value?.mode === 'inpatient' && draft.value.fields.some(field =>
    field.key === 'discharge_dx' && !field.locked && !values.value.discharge_dx?.trim())))
const problems = computed(() => {
  const data = draft.value
  if (!data) return []
  const messages = new Set([...data.blockers, ...issues.value])
  for (const field of data.fields) {
    if (values.value[field.key]?.trim()) continue
    if (field.key === 'discharge_dx' && pendingDiagnosis.value) continue
    const missing = field.title + '缺失或含占位符'
    if (field.key === 'medication' && !field.locked) {
      // 具体处方阻断项已包含缺失原因，不再重复展示空栏提示。
      if (data.verification?.prescription === 'unavailable' && data.blockers.length) {
        messages.delete(missing)
        messages.delete('暂未取得可核验处方，不能确认无带药')
        continue
      }
      if (messages.has('请先查证处方，确无带药时须明确选择并填写核实依据')) {
        messages.delete(missing)
        continue
      }
    }
    if (!messages.has(missing)) messages.add(field.title + '未填写')
  }
  return [...messages]
})

const allChecked = computed(() => checked.value && !problems.value.length && !pendingDiagnosis.value &&
  Object.keys(checked.value.tasks).every(k => acknowledged.value.includes(k)))

function sourceText(fact: Evidence) {
  return props.documents.find(d => d.document_type === fact.document_type &&
    (d.document_id === fact.document_id || d.source_document_id === fact.document_id) &&
    d.content?.includes(fact.quote))?.content
}

function locate(field: DraftField) {
  const target = Array.from(paper.value?.querySelectorAll<HTMLElement>('[data-section]') || [])
    .find(element => element.dataset.section === field.key)
  target?.scrollIntoView({ block: 'nearest' })
  focus(field)
}

function switchTab(tab: string, reveal = false) {
  view.value = tab
  if (sidebar.value) sidebar.value.scrollTop = 0
  if (reveal) sidebar.value?.scrollIntoView?.({ block: 'nearest' })
}

function focus(field: DraftField) {
  current.value = field
  switchTab('source', true)
}

function resetReview() {
  checked.value = undefined
  acknowledged.value = []
  confirmed.value = false
  output.value = undefined
  issues.value = []
  error.value = ''
}

function edit(key: string, text: string) {
  if (busy.value) return
  setDecision('pending')
  values.value[key] = text
}

function setDecision(next: CheckRequest['medication_decision']) {
  if (busy.value || !draft.value?.can_review) return
  resetReview()
  decision.value = next
  reason.value = ''
  if (draft.value.verification?.prescription === 'empty') {
    values.value.medication = next === 'none' ? '无出院带药' : ''
  }
}

function setReason(value: string) {
  resetReview()
  reason.value = value
}

function toggleTask(key: string) {
  confirmed.value = false
  output.value = undefined
  acknowledged.value = acknowledged.value.includes(key)
    ? acknowledged.value.filter(item => item !== key)
    : [...acknowledged.value, key]
}

function request(): CheckRequest {
  return { ...props.identity, version: draft.value!.version, values: { ...values.value },
    medication_decision: decision.value, none_reason: reason.value }
}

async function runCheck() {
  if (!draft.value?.can_review || busy.value) return
  resetReview()
  view.value = 'check'
  busy.value = true
  try {
    const result = await checkDraft(request(), controller.signal)
    checked.value = result
    issues.value = result.issues
    await nextTick()
    const target = problems.value.length ? problemList.value : taskList.value
    target?.scrollIntoView?.({ block: 'nearest' })
  } catch (e) {
    error.value = extractApiErrorMessageFromError(e, '自检失败，请重新核实材料')
  } finally {
    busy.value = false
  }
}

async function generate() {
  if (busy.value) return
  confirmReset.value = false
  error.value = ''
  regenerating.value = Boolean(draft.value)
  busy.value = true
  try {
    const result = await generateDraft(props.identity, controller.signal, model.value || undefined)
    if (controller.signal.aborted) return
    decision.value = 'pending'
    reason.value = ''
    resetReview()
    view.value = 'check'
    values.value = Object.fromEntries(result.fields.map(f => [f.key, f.text]))
    current.value = result.fields.find(f => f.key === 'course')
    draft.value = result
  } catch (e) {
    error.value = extractApiErrorMessageFromError(e, '生成失败，请重试') + (draft.value ? '（已保留当前稿）' : '')
  } finally {
    regenerating.value = false
    busy.value = false
  }
}

async function review() {
  if (!draft.value?.can_review || busy.value || !allChecked.value || !confirmed.value || !checked.value) return
  busy.value = true
  view.value = 'check'
  try {
    const result = await reviewDraft(request(), checked.value.check_id, [...acknowledged.value], controller.signal)
    resetReview()
    issues.value = result.issues
    output.value = result.output
  } catch (e) {
    resetReview()
    error.value = extractApiErrorMessageFromError(e, '审核失败，请核对当前病历')
  } finally {
    busy.value = false
  }
}

function guardCopy(event: ClipboardEvent) {
  if (!output.value) event.preventDefault()
}

async function copyText() {
  if (!output.value) return
  try {
    await navigator.clipboard.writeText(output.value.text)
    message.success('已复制审核稿')
  } catch {
    message.warning('无法访问剪贴板，请下载审核稿')
  }
}
</script>

<style scoped>
.discharge { display: flex; flex: 1; flex-direction: column; min-height: 0; gap: 12px; padding: 0 20px 16px; color: var(--mq-text-primary); }
.toolbar, .field-head, .dates { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px; }
.toolbar > strong { font-size: 18px; }
.spacer { flex: 1; }
.notice, .dates, article div, .toolbar > span { color: var(--mq-text-secondary); font-size: 13px; }
.empty { display: grid; flex: 1; gap: 16px; justify-items: center; align-content: center; }
.model-choice { display: inline-flex; align-items: center; gap: 12px; }
.model-choice select { background: var(--mq-glass-bg-strong); color: var(--mq-text-primary); min-height: 36px; min-width: 190px; padding: 0 10px; border: 1px solid var(--mq-border); border-radius: 8px; }
.empty strong { font-size: 20px; }
.workspace { display: grid; grid-template-columns: minmax(0, 1.85fr) minmax(315px, 1fr); gap: 16px; min-height: 0; flex: 1; }
.paper, .review { padding: 20px; overflow: auto; line-height: 1.7; overflow-wrap: anywhere; }
.field, article { border-top: 1px solid var(--mq-border); padding: 12px 0; }
.dates, .field-head { margin-bottom: 8px; }
.active strong, .source, summary { color: var(--mq-brand-600); }
.source, summary { cursor: pointer; min-height: 36px; }
.source { background: transparent; font-size: 13px; margin-left: auto; border: 0; }
.review h3 { font-size: 16px; margin: 6px 0 12px; }
.tab-bar { position: sticky; top: -20px; z-index: 2; background: var(--mq-glass-bg-strong); margin: -20px -20px 0; padding: 14px 20px 10px; backdrop-filter: var(--mq-glass-blur); }
.rx-lines { max-height: 9em; overflow: auto; padding: 8px; background: var(--mq-bg-muted); border-radius: 8px; }
.review-item, .problem { scroll-margin-top: 68px; }
.text { white-space: pre-wrap; margin-bottom: 4px; }
.changed { color: var(--mq-warning-text); }
.review-item { padding: 12px 0; border-top: 1px solid var(--mq-border); }
.review-item p, .review-item textarea, .review-task { margin: 6px 0; }
.review-item details { margin-top: 6px; }
.index { margin-bottom: 16px; }
.index button { width: 100%; border: 0; border-bottom: 1px solid var(--mq-border); background: transparent; min-height: 38px; display: flex; align-items: center; justify-content: space-between; cursor: pointer; color: var(--mq-text-secondary); font-size: 13px; }
.index button:hover { color: var(--mq-brand-600); background: var(--mq-brand-tint-6); }
.problem { background: var(--mq-danger-bg); color: var(--mq-danger-text); border-radius: 12px; padding: 12px; margin-bottom: 12px; }
.problem p { margin: 4px 0 0; }
@media (max-width: 1180px) {
  .workspace { grid-template-columns: minmax(0, 1.45fr) minmax(320px, 1fr); gap: 12px; }
}
@media (max-width: 900px) {
  .workspace { display: block; overflow: auto; }
  .paper, .review { overflow: visible; }
  .review { margin-top: 12px; }
  .tab-bar { top: 0; }
  .discharge { padding-inline: 12px; }
}
</style>
