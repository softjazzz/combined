<template>
  <section
    class="ward mq-card mq-card--padded"
    aria-label="查房要点"
  >
    <header class="toolbar">
      <div>
        <h2>
          查房要点 <small v-if="brief?.day">住院第 {{ brief.day }} 天</small>
        </h2>
        <p
          v-if="brief"
          class="sub"
        >
          {{ brief.anchor }} · {{ time(brief.start) }} 至 {{ time(brief.end) }}
          <span
            v-if="brief.mode !== 'live'"
            class="mq-status mq-status--warning"
          >
            {{ brief.mode === 'replay' ? '查房前回放' : '截至出院' }}
          </span>
        </p>
      </div>
      <div class="controls">
        <select
          v-model="windowKey"
          aria-label="查房时间范围"
          class="mq-input"
        >
          <option value="round">
            自上次查房
          </option>
          <option
            v-for="n in ['24', '48', '72']"
            :key="n"
            :value="n"
          >
            近 {{ n }} 小时
          </option>
        </select>
        <select
          v-if="rounds.length"
          v-model="target"
          aria-label="历史查房回放"
          class="mq-input"
        >
          <option value="">
            当前病历
          </option>
          <option
            v-for="date in rounds"
            :key="date"
            :value="date"
          >
            回放至 {{ time(date) }} 前
          </option>
        </select>
        <button
          class="mq-btn"
          :disabled="loading"
          @click="load"
        >
          刷新
        </button>
        <button
          v-if="brief"
          class="mq-btn"
          @click="copyBrief"
        >
          复制脱敏摘要
        </button>
      </div>
    </header>
    <p
      v-if="copyNotice"
      class="sub"
      role="status"
    >
      {{ copyNotice }}
    </p>
    <p
      v-if="loading"
      role="status"
    >
      正在读取查房记录和新增报告…
    </p>
    <p
      v-else-if="error"
      role="alert"
      class="warn"
    >
      {{ error }}
    </p>
    <template v-else-if="brief">
      <p
        v-if="target"
        class="warn"
      >
        按已知可见时间回放，已排除本次查房及后续记录。缺少历史版本的内容可能不完整。
      </p>
      <details
        v-if="brief.gaps.length"
        class="warn"
      >
        <summary>资料范围有限 · {{ brief.gaps.length }} 项待核实，缺失不代表无异常</summary>
        <p>{{ brief.gaps.join(' · ') }}</p>
      </details>
      <div
        v-for="(item, index) in critical"
        :key="index"
        class="critical"
      >
        <strong>{{ item.kind }}</strong> {{ item.text }}
        <RoundSources
          :fact="item"
          @open="open"
        />
      </div>
      <WardRoundAiBriefing
        v-if="aiLoading || aiBriefing"
        :briefing="aiBriefing"
        :loading="aiLoading"
        :selected-mode="aiMode"
        @open="open"
        @refresh="reloadAiBriefing(true)"
        @change-mode="setAiMode"
      />
      <WardRoundTopics
        v-if="brief.review && (brief.review.topics.length || brief.review.checks?.length || brief.review.availability || brief.review.continuing?.length)"
        :key="brief.version"
        :review="brief.review"
        @open="open"
      />
      <div class="layout">
        <section class="changes">
          <section
            v-if="brief.bedside?.length"
            aria-label="窗口内床旁观察"
            class="observations"
          >
            <h3>床旁观察 <small>窗口内文书摘录</small></h3>
            <article
              v-for="(item, index) in brief.bedside"
              :key="index"
            >
              <span class="kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span> {{ item.text }}
              <RoundSources
                :fact="item"
                @open="open"
              />
            </article>
          </section>
          <header class="bar">
            <h3>
              关键变化 <small>{{ changes.length }}</small>
            </h3>
            <select
              v-model="kind"
              aria-label="筛选变化"
              class="mq-input"
            >
              <option value="">
                全部来源
              </option>
              <option
                v-for="k in categories"
                :key="k"
              >
                {{ k }}
              </option>
            </select>
          </header>
          <p
            v-if="!visible.length"
            class="sub"
          >
            当前范围没有可展示的变化，请核对资料范围或切换时间窗。
          </p>
          <article
            v-for="(item, index) in visible"
            :key="index"
          >
            <div class="row">
              <span class="kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span>
              <strong>{{ item.text }}</strong>
              <span
                v-if="item.flag"
                class="mq-status"
              >原标识 {{ item.flag }}</span>
            </div>
            <p
              v-if="item.previous || item.reference"
              class="sub"
            >
              <span v-if="item.previous">前值 {{ item.previous }} {{ item.unit }} · 变化 {{ item.delta }}
                {{ item.unit }}</span>
              <span v-if="item.reference"> 参考范围 {{ item.reference }}</span>
            </p>
            <RoundSources
              :fact="item"
              @open="open"
            />
          </article>
          <button
            v-if="filtered.length > limit"
            class="mq-btn"
            @click="limit += 12"
          >
            继续查看 · 剩余 {{ filtered.length - limit }} 条
          </button>
        </section>
        <aside>
          <div class="mq-segmented mq-segmented--sm">
            <button
              v-for="view in views"
              :key="view"
              class="mq-segmented__item"
              :class="{ 'is-active': role === view }"
              :aria-pressed="role === view"
              @click="role = view"
            >
              {{ view }}
            </button>
          </div>
          <section
            v-for="part in sections"
            :key="part"
          >
            <template v-if="part === 'tasks'">
              <h3>
                上次查房与近期会诊 <small>{{ brief.tasks.length }}</small>
              </h3>
              <p
                v-if="!brief.tasks.length"
                class="sub"
              >
                未提取到明确计划，请核对原文。
              </p>
              <article
                v-for="(item, index) in brief.tasks"
                :key="index"
              >
                <strong>{{ item.text }}</strong>
                <p class="sub">
                  {{ item.state }}
                </p>
                <RoundSources
                  :fact="item"
                  @open="open"
                />
              </article>
            </template>
            <template v-else>
              <h3>
                床旁待核实
                <small v-if="focus?.questions.length">{{ selectionLabel }}</small>
              </h3>
              <p
                v-if="!focus?.questions.length"
                class="sub"
                role="status"
              >
                {{ focusMessage }}
              </p>
              <article
                v-for="(item, index) in focus?.questions"
                :key="index"
              >
                <strong>{{ item.question }}</strong>
                <p>{{ item.evidence.text }}</p>
                <p
                  v-if="item.evidence.context_note"
                  class="sub context-note"
                >
                  {{ item.evidence.context_note }}
                </p>
                <RoundSources
                  :fact="item.evidence"
                  @open="open"
                />
              </article>
              <div
                v-if="(focus?.remaining_count ?? 0) > 0"
                class="overflow-hint"
                :class="{ 'overflow-hint--critical': (focus?.remaining_critical_count ?? 0) > 0 }"
                role="status"
              >
                <span v-if="(focus?.remaining_critical_count ?? 0) > 0">
                  当前展示 {{ focus?.questions.length ?? 0 }} 条重点，另有 {{ focus?.remaining_count }} 项待核实，其中 {{ focus?.remaining_critical_count }} 项为危急事件。
                </span>
                <span v-else>
                  另有 {{ focus?.remaining_count }} 项待核实，可在左侧事实明细核对。
                </span>
                <button
                  type="button"
                  class="mq-btn"
                  @click="showAllFacts"
                >
                  查看全部
                </button>
              </div>
            </template>
          </section>
          <section
            v-if="brief.history?.length"
            aria-label="上次查房背景"
            class="history"
          >
            <h3>上次查房背景 <small>{{ time(brief.history[0].sources[0].time) }}</small></h3>
            <p class="sub">
              以下为上次记录，需床旁复核当前状态。
            </p>
            <article
              v-for="(item, index) in brief.history"
              :key="index"
            >
              <span class="kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span> {{ item.text }}
            </article>
            <RoundSources
              :fact="brief.history[0]"
              @open="open"
            />
          </section>
          <details
            v-if="brief.reminders.length"
            class="timing"
          >
            <summary>首次查房时限 · {{ brief.reminders.length }} 项</summary>
            <p
              v-for="line in brief.reminders"
              :key="line"
            >
              {{ line }}
            </p>
            <p class="sub">
              依据院内 LX0609 首查规则，仅供核对文书。
            </p>
          </details>
          <p class="sub">
            仅供查房准备，需核对原始记录。同名记录不能证明计划已完成。
          </p>
        </aside>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { isAxiosError } from 'axios'
import {
  buildRoundCopy,
  loadAiBriefing,
  loadRound,
  loadFocus,
  type AiBriefingMode,
  type RoundAiBriefing,
  type RoundBrief,
  type RoundFocus,
  type RoundWindow,
} from '@/services/ward-round-service'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import RoundSources from './WardRoundSources.vue'
import WardRoundAiBriefing from './WardRoundAiBriefing.vue'
import WardRoundTopics from './WardRoundTopics.vue'

const props = defineProps<{ visitId?: string; instituteId?: string; patientId?: string }>()
const emit = defineEmits<{ 'open-document': [payload: PanoramaOpenDocumentPayload] }>()
const views = ['管床医生', '上级查房']
const role = ref(views[0])
const sections = computed(() => (role.value === views[0] ? ['tasks', 'focus'] : ['focus', 'tasks']))
const windowKey = ref<RoundWindow>('round')
const target = ref('')
const rounds = ref<string[]>([])
const loading = ref(false)
const error = ref('')
const brief = ref<RoundBrief>()
const focus = ref<RoundFocus>()
const aiBriefing = ref<RoundAiBriefing>()
const aiLoading = ref(false)
const aiMode = ref<AiBriefingMode>('auto')
const kind = ref('')
const limit = ref(8)
const critical = computed(() => brief.value?.facts.filter((f) => f.kind === '危急值') ?? [])
const changes = computed(() => brief.value?.facts.filter((f) => f.kind !== '危急值') ?? [])
const categories = computed(() => [...new Set(changes.value.map((f) => f.kind))])
const filtered = computed(() => changes.value.filter((f) => !kind.value || f.kind === kind.value))
const visible = computed(() => filtered.value.slice(0, limit.value))
const selectionLabel = computed(() => '本地确定性排序')
const focusMessage = computed(() => {
  if (!focus.value) return '正在整理重点，可先核对左侧事实…'
  switch (focus.value.status) {
    case 'stale':
      return '查房资料已更新，请刷新后查看。'
    case 'empty':
    case 'ready':
      if (brief.value?.review?.checks?.length) return '暂无可提炼的重点，请参考上方床旁追问。'
      if (brief.value?.bedside?.length) return '请先核对窗口内的床旁观察。'
      if (brief.value?.history?.some((item) => !item.reference_only)) {
        return '窗口内暂无可提炼的重点，请对照下方上次查房背景核实。'
      }
      return '暂无可提炼的重点，请以原始记录为准。'
    default:
      return '重点排序暂不可用，仍可核对原始记录。'
  }
})
let controller: AbortController | undefined
let aiController: AbortController | undefined
const copyNotice = ref('')
async function copyBrief() {
  const current = brief.value
  if (!current) return
  try {
    await navigator.clipboard.writeText(buildRoundCopy(current))
    if (brief.value === current) copyNotice.value = '已复制计数及部分检验数值，不含病历原文。'
  } catch {
    if (brief.value === current) copyNotice.value = '当前环境无法写入剪贴板。'
  }
}

function time(value: string) {
  return value.slice(0, 16).replace('T', ' ')
}
function open(documentId: string) {
  emit('open-document', { documentId })
}
function showAllFacts() {
  kind.value = ''
  limit.value = Math.max(limit.value, changes.value.length, 24)
}
function setAiMode(mode: AiBriefingMode) {
  aiMode.value = mode
  if (brief.value) {
    void reloadAiBriefing(false, mode)
  }
}

async function reloadAiBriefing(forceRefresh = false, mode: AiBriefingMode = aiMode.value) {
  const currentBrief = brief.value
  if (!currentBrief) return
  aiController?.abort()
  aiController = new AbortController()
  const { signal } = aiController
  const request = {
    visitId: props.visitId || '',
    patient_id: props.patientId || '',
    institute_id: props.instituteId || '',
    window: windowKey.value,
    replay_at: target.value,
  }
  aiLoading.value = true
  try {
    const generated = await loadAiBriefing(request, currentBrief.version, signal, forceRefresh, mode)
    if (!signal.aborted && brief.value?.version === currentBrief.version) {
      aiBriefing.value = generated
    }
  } catch (cause) {
    if (signal.aborted) return
    const status = isAxiosError(cause) ? cause.response?.status : undefined
    if (brief.value?.version === currentBrief.version) {
      aiBriefing.value = {
        status: status === 409 ? 'stale' : 'failed',
        clinical_changes: [],
        plan_followup: [],
        unresolved_issues: [],
        round_focus: [],
        bedside_questions: [],
      }
    }
  } finally {
    if (!signal.aborted) aiLoading.value = false
  }
}

async function load() {
  controller?.abort()
  aiController?.abort()
  controller = new AbortController()
  const { signal } = controller
  copyNotice.value = ''
  error.value = ''
  brief.value = undefined
  focus.value = undefined
  aiBriefing.value = undefined
  aiLoading.value = false
  kind.value = ''
  limit.value = 8
  const request = {
    visitId: props.visitId || '',
    patient_id: props.patientId || '',
    institute_id: props.instituteId || '',
    window: windowKey.value,
    replay_at: target.value,
  }
  if (!buildCaseRecordKey(request.institute_id, request.patient_id, request.visitId)) {
    error.value = '病例标识不完整，无法读取查房资料。'
    loading.value = false
    return
  }
  loading.value = true
  try {
    const result = await loadRound(request, signal)
    if (signal.aborted) return
    brief.value = result
    if (!request.replay_at) rounds.value = result.round_times
    loading.value = false
    const hasAiInput = Boolean(
      result.tasks.length || result.facts.length || result.bedside?.length || result.history?.length,
    )
    if (!result.tasks.length && !result.facts.length) {
      focus.value = { status: 'empty', questions: [] }
      if (hasAiInput) void reloadAiBriefing(false)
      return
    }
    if (hasAiInput) void reloadAiBriefing(false)
    const generated = await loadFocus(request, result.version, signal)
    if (!signal.aborted) focus.value = generated
  } catch (cause) {
    if (signal.aborted) return
    const status = isAxiosError(cause) ? cause.response?.status : undefined
    if (!brief.value || status === 403 || status === 401) {
      brief.value = undefined
      error.value = status === 403 ? '无权读取此病例。' : '无法加载查房资料，请刷新或切换时间范围。'
    } else {
      focus.value = { status: status === 409 ? 'stale' : 'failed', questions: [] }
    }
  } finally {
    if (!signal.aborted) loading.value = false
  }
}
watch(kind, () => {
  limit.value = 8
})
const caseKey = computed(() =>
  buildCaseRecordKey(props.instituteId, props.patientId, props.visitId),
)
watch(
  caseKey,
  () => {
    rounds.value = []
    target.value = ''
    windowKey.value = 'round'
  },
  { flush: 'sync' },
)
watch([caseKey, windowKey, target], load, { immediate: true })
onBeforeUnmount(() => {
  controller?.abort()
  aiController?.abort()
})
</script>

<style scoped>
.ward {
  color: var(--mq-text-primary);
  font-size: 14px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.toolbar,
.controls,
.bar,
.row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.toolbar,
.bar {
  justify-content: space-between;
}
.toolbar {
  padding-bottom: 14px;
  border-bottom: 1px solid var(--mq-border);
}
.mq-input {
  width: auto;
  max-width: 100%;
  min-height: 32px;
  font-size: 13px;
}
h2,
h3,
p {
  margin: 0;
}
h2 {
  font-size: 20px;
}
h3 {
  font-size: 16px;
}
p {
  margin-block: 5px;
}
small,
.sub {
  font-size: 13px;
  color: var(--mq-text-secondary);
  font-weight: 400;
}
small {
  margin-left: 5px;
}
.layout {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(290px, 1fr);
  gap: 24px;
  margin-top: 18px;
}
aside {
  padding-left: 22px;
  border-left: 1px solid var(--mq-border);
  min-width: 0;
}
.observations {
  margin-bottom: 18px;
}
.history {
  padding-block: 12px;
  border-top: 1px solid var(--mq-border);
}
aside section,
.timing {
  margin-block: 16px;
}
article {
  padding: 12px 0;
  border-bottom: 1px solid var(--mq-border);
}
article:last-child {
  border-bottom: 0;
}
.kind {
  color: var(--mq-brand-700);
  font-size: 13px;
}
summary {
  cursor: pointer;
  font-weight: 500;
}
.warn,
.critical,
.timing {
  margin-top: 12px;
  padding: 10px 14px;
  border-radius: var(--mq-radius-control);
  font-size: 13px;
}
.warn {
  color: var(--mq-warning-text);
  background: var(--mq-warning-bg);
}
.critical {
  color: var(--mq-danger-text);
  background: var(--mq-danger-bg);
}
.timing {
  background: var(--mq-bg-muted);
}
@media (max-width: 900px) {
  .layout {
    display: flex;
    flex-direction: column-reverse;
    gap: 12px;
  }
  aside {
    border: 0;
    padding: 0;
  }
}
</style>
