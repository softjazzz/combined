<template>
  <section
    class="wr-shell"
    aria-label="查房要点"
  >
    <header
      class="wr-toolbar"
      :class="{ 'wr-toolbar--embedded': embeddedInWorkstation }"
    >
      <div class="wr-toolbar__left">
        <div
          v-if="!embeddedInWorkstation"
          class="wr-toolbar__title-row"
        >
          <h2 class="wr-title">
            查房要点
          </h2>
          <span
            v-if="brief?.mode === 'replay'"
            class="wr-tag wr-tag--blue"
          >
            查房前回放
          </span>
          <span
            v-else-if="brief?.mode === 'discharged'"
            class="wr-tag wr-tag--neutral"
          >
            截至出院<template v-if="brief.day"> · 住院 {{ brief.day }} 天</template>
          </span>
          <span
            v-else-if="brief?.day"
            class="wr-tag wr-tag--neutral"
          >
            住院第 {{ brief.day }} 天
          </span>
          <span
            v-if="brief && brief.mode !== 'live'"
            class="wr-tag wr-tag--neutral"
          >
            只读
          </span>
        </div>
        <p
          v-if="brief"
          class="wr-toolbar__meta"
        >
          <span
            v-if="embeddedInWorkstation && brief.mode === 'replay'"
            class="wr-tag wr-tag--blue"
          >
            查房前回放
          </span>
          <span>{{ brief.anchor }} · {{ formatWardRoundTime(brief.start) }} 至 {{ formatWardRoundTime(brief.end) }}</span>
          <template v-if="aiBriefing?.generated_at">
            <span class="wr-toolbar__sep">|</span>
            <span>AI 生成 {{ formatWardRoundShortTime(aiBriefing.generated_at) }}</span>
          </template>
          <template v-if="target">
            <span class="wr-toolbar__sep">|</span>
            <span>按已知可见时间回放，已排除本次查房及后续记录。</span>
          </template>
        </p>
      </div>
      <div class="wr-controls">
        <select
          v-model="windowKey"
          aria-label="查房时间范围"
          class="wr-select"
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
          class="wr-select"
        >
          <option value="">
            当前病历
          </option>
          <option
            v-for="date in rounds"
            :key="date"
            :value="date"
          >
            回放至 {{ formatWardRoundReplayTime(date, rounds) }} 前
          </option>
        </select>
        <button
          v-if="!embeddedInWorkstation"
          type="button"
          class="wr-btn"
          :disabled="loading"
          @click="load"
        >
          重新读取资料
        </button>
        <button
          v-if="brief"
          type="button"
          class="wr-btn wr-btn--primary"
          @click="copyBrief"
        >
          复制脱敏摘要
        </button>
      </div>
    </header>

    <p
      v-if="copyNotice"
      class="wr-alert wr-alert--info"
      role="status"
    >
      {{ copyNotice }}
    </p>

    <div
      v-if="loading"
      class="wr-ai-loading"
      role="status"
    >
      <span
        class="wr-ai-spinner"
        aria-hidden="true"
      />
      <span>正在读取查房记录和新增报告…</span>
    </div>

    <p
      v-else-if="error"
      role="alert"
      class="wr-alert wr-alert--warning"
    >
      {{ error }}
    </p>

    <template v-else-if="brief">
      <div
        v-for="(item, index) in critical"
        :key="index"
        class="wr-alert wr-alert--danger"
      >
        <strong>{{ item.kind }}</strong>
        <span>{{ item.text }}</span>
        <RoundSources
          :fact="item"
          @open="open"
        />
      </div>

      <p
        v-if="!target && rounds.length && brief.day && brief.day > 60 && !changes.length"
        class="wr-alert wr-alert--info"
      >
        当前为较早归档病历，可在右上角选择历史查房时间点回放当天查房前要点。
      </p>

      <details
        v-if="coverageSources.length || brief.gaps.length"
        class="wr-integrity"
        :open="gapsOpen"
        data-testid="ward-round-coverage-panel"
        @toggle="onToggleGaps"
      >
        <summary class="wr-integrity__summary">
          <div class="wr-integrity__lead">
            <strong v-if="coverageSources.length">
              资料覆盖 · {{ coverageAvailableCount }}/{{ coverageSources.length }} 类已获取<template v-if="coverageAlertCount"> · {{ coverageAlertCount }} 类待核实</template>
            </strong>
            <strong v-else>资料范围有限 · {{ brief.gaps.length }} 项待核实</strong>
            <span class="wr-integrity__hint">缺失不代表无异常，部分分析结果可能受限</span>
          </div>
          <span class="wr-integrity__toggle">{{ gapsOpen ? '收起详情 ▴' : '查看详情 ▾' }}</span>
        </summary>
        <div class="wr-integrity__body">
          <template v-if="coverageSources.length">
            <p
              v-if="brief.material_coverage?.inpatient_mode_notice"
              class="wr-cov-mode"
            >
              {{ brief.material_coverage.inpatient_mode_notice }}
            </p>
            <table class="wr-gap-table">
              <thead>
                <tr>
                  <th>资料来源</th>
                  <th>覆盖状态</th>
                  <th>最新时点 / 说明</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="src in coverageSources"
                  :key="src.source_key"
                  :data-testid="`wr-coverage-${src.source_key}`"
                >
                  <td>{{ src.label }}</td>
                  <td>
                    <span
                      class="mq-status wr-tag"
                      :class="coverageStatusClass(src.status)"
                    >{{ src.status_label }}<template v-if="src.status === 'available' && src.count > 0">（{{ src.count }}）</template></span>
                  </td>
                  <td>
                    <span v-if="src.latest_time">{{ formatWardRoundShortTime(src.latest_time) }} · </span>{{ src.basis }}
                  </td>
                </tr>
              </tbody>
            </table>
            <div class="wr-cov-actions">
              <button
                type="button"
                class="wr-btn wr-btn--sm"
                :disabled="loading"
                @click="load"
              >
                重新读取现有资料
              </button>
              <button
                type="button"
                class="wr-btn wr-btn--sm"
                data-testid="wr-his-live-sync-btn"
                @click="triggerHisLiveSyncNotice"
              >
                从院内系统更新
              </button>
            </div>
            <p
              v-if="hisSyncNotice"
              class="wr-cov-sim-notice"
              role="status"
              data-testid="wr-his-sync-notice"
            >
              {{ hisSyncNotice }}
            </p>
          </template>
          <table
            v-if="brief.gaps.length"
            class="wr-gap-table"
          >
            <thead>
              <tr>
                <th>核实项说明</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="gap in brief.gaps"
                :key="gap"
              >
                <td>{{ gap }}</td>
                <td><span class="wr-tag wr-tag--warn">待核实</span></td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>

      <WardRoundAiBriefing
        v-if="aiLoading || aiBriefing"
        :briefing="aiBriefing"
        :loading="aiLoading"
        :selected-mode="aiMode"
        :readonly="brief.mode !== 'live'"
        :meta-items="metaItems"
        @open="open"
        @refresh="reloadAiBriefing(true)"
        @change-mode="setAiMode"
        @check-progress="handleBedsideCheckProgress"
      />

      <details
        class="wr-raw-card"
        :open="rawExpanded"
        @toggle="onToggleRaw"
      >
        <summary class="wr-raw-summary">
          <div class="wr-raw-summary__left">
            <span class="wr-raw-summary__title">原始病历事实与主题核对</span>
            <span class="wr-raw-summary__meta">
              新增变化 {{ changes.length }} 条 · 上次交代 {{ brief.tasks.length }} 项
              <template v-if="brief.review?.topics.length">
                · 临床主题 {{ brief.review.topics.length }} 项
              </template>
            </span>
          </div>
          <span class="wr-raw-summary__chevron">{{ rawExpanded ? '收起' : '展开核对' }}</span>
        </summary>

        <div class="wr-raw-body">
          <WardRoundTopics
            v-if="brief.review && (brief.review.topics.length || brief.review.checks?.length || brief.review.availability || brief.review.continuing?.length)"
            :key="brief.version"
            :review="brief.review"
            @open="open"
          />

          <div class="wr-raw-layout">
            <section class="changes wr-raw-col">
              <section
                v-if="brief.bedside?.length"
                aria-label="窗口内床旁观察"
                class="wr-aside-block"
              >
                <h3 class="wr-section-title">
                  床旁观察 <small>窗口内文书摘录</small>
                </h3>
                <article
                  v-for="(item, index) in brief.bedside"
                  :key="index"
                  class="wr-fact-item"
                >
                  <span class="wr-kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span>
                  {{ item.text }}
                  <RoundSources
                    :fact="item"
                    @open="open"
                  />
                </article>
              </section>

              <header class="wr-section-bar">
                <h3 class="wr-section-title">
                  关键变化 <small>{{ changes.length }}</small>
                </h3>
                <select
                  v-model="kind"
                  aria-label="筛选变化"
                  class="wr-select"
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
                class="wr-sub"
              >
                当前范围没有可展示的变化，请核对资料范围或切换时间窗。
              </p>

              <article
                v-for="(item, index) in visible"
                :key="index"
                class="wr-fact-item"
              >
                <div class="wr-row-head">
                  <span class="wr-kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span>
                  <strong>{{ item.text }}</strong>
                  <span
                    v-if="item.flag"
                    class="wr-tag wr-tag--neutral"
                  >原标识 {{ item.flag }}</span>
                </div>
                <p
                  v-if="item.previous || item.reference"
                  class="wr-sub"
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
                type="button"
                class="wr-btn wr-btn--sm"
                @click="limit += 12"
              >
                继续查看 · 剩余 {{ filtered.length - limit }} 条
              </button>
            </section>

            <aside class="wr-raw-aside">
              <div class="mq-segmented mq-segmented--sm">
                <button
                  v-for="view in views"
                  :key="view"
                  type="button"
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
                class="wr-aside-block"
              >
                <template v-if="part === 'tasks'">
                  <h3 class="wr-section-title">
                    上次查房与近期会诊 <small>{{ brief.tasks.length }}</small>
                  </h3>
                  <p
                    v-if="!brief.tasks.length"
                    class="wr-sub"
                  >
                    未提取到明确计划，请核对原文。
                  </p>
                  <article
                    v-for="(item, index) in brief.tasks"
                    :key="index"
                    class="wr-fact-item"
                  >
                    <strong>{{ item.text }}</strong>
                    <p class="wr-sub">
                      {{ item.state }}
                    </p>
                    <RoundSources
                      :fact="item"
                      @open="open"
                    />
                  </article>
                </template>
                <template v-else>
                  <h3 class="wr-section-title">
                    床旁待核实
                    <small v-if="focus?.questions.length">{{ selectionLabel }}</small>
                  </h3>
                  <p
                    v-if="!focus?.questions.length"
                    class="wr-sub"
                    role="status"
                  >
                    {{ focusMessage }}
                  </p>
                  <article
                    v-for="(item, index) in focus?.questions"
                    :key="index"
                    class="wr-fact-item"
                  >
                    <strong>{{ item.question }}</strong>
                    <p>{{ item.evidence.text }}</p>
                    <p
                      v-if="item.evidence.context_note"
                      class="wr-sub context-note"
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
                    class="overflow-hint wr-overflow-hint"
                    :class="{ 'wr-overflow-hint--critical': (focus?.remaining_critical_count ?? 0) > 0 }"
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
                      class="wr-btn wr-btn--sm"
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
                class="wr-history"
              >
                <h3 class="wr-section-title">
                  上次查房背景 <small>{{ formatWardRoundTime(brief.history[0].sources[0].time) }}</small>
                </h3>
                <p class="wr-sub">
                  以下为上次记录，需床旁复核当前状态。
                </p>
                <article
                  v-for="(item, index) in brief.history"
                  :key="index"
                  class="wr-fact-item"
                >
                  <span class="wr-kind">{{ item.background_only ? '历史背景 · ' : '' }}{{ item.kind }}</span>
                  {{ item.text }}
                </article>
                <RoundSources
                  :fact="brief.history[0]"
                  @open="open"
                />
              </section>

              <details
                v-if="brief.reminders.length"
                class="wr-timing"
              >
                <summary>首次查房时限 · {{ brief.reminders.length }} 项</summary>
                <p
                  v-for="line in brief.reminders"
                  :key="line"
                >
                  {{ line }}
                </p>
                <p class="wr-sub">
                  依据院内 LX0609 首查规则，仅供核对文书。
                </p>
              </details>

              <p class="wr-footnote">
                仅供查房准备，需核对原始记录。同名记录不能证明计划已完成。
              </p>
            </aside>
          </div>
        </div>
      </details>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { isAxiosError } from 'axios'
import {
  buildRoundCopy,
  formatWardRoundReplayTime,
  formatWardRoundShortTime,
  formatWardRoundTime,
  loadAiBriefing,
  loadRound,
  loadFocus,
  type AiBriefingMode,
  type RoundAiBriefing,
  type RoundBrief,
  type RoundFocus,
  type RoundWindow,
  type WardRoundWorkstationStatus,
} from '@/services/ward-round-service'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import RoundSources from './WardRoundSources.vue'
import WardRoundAiBriefing from './WardRoundAiBriefing.vue'
import WardRoundTopics from './WardRoundTopics.vue'

export type { WardRoundWorkstationStatus }

const props = defineProps<{
  visitId?: string
  instituteId?: string
  patientId?: string
  embeddedInWorkstation?: boolean
}>()
const emit = defineEmits<{
  'open-document': [payload: PanoramaOpenDocumentPayload]
  'status-change': [payload: WardRoundWorkstationStatus]
}>()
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
const rawUserToggled = ref<boolean | null>(null)
const gapsOpen = ref(false)
const kind = ref('')
const limit = ref(8)
const critical = computed(() => brief.value?.facts.filter((f) => f.kind === '危急值') ?? [])
const changes = computed(() => brief.value?.facts.filter((f) => f.kind !== '危急值') ?? [])
const categories = computed(() => [...new Set(changes.value.map((f) => f.kind))])
const filtered = computed(() => changes.value.filter((f) => !kind.value || f.kind === kind.value))
const visible = computed(() => filtered.value.slice(0, limit.value))
const selectionLabel = computed(() => '本地确定性排序')
const rawExpanded = computed(() => {
  if (rawUserToggled.value !== null) return rawUserToggled.value
  return aiBriefing.value?.status !== 'ready'
})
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
let loadSeq = 0
let aiSeq = 0
const copyNotice = ref('')
const hisSyncNotice = ref('')
const coverageSources = computed(() => brief.value?.material_coverage?.sources ?? [])
const coverageAvailableCount = computed(
  () => coverageSources.value.filter((src) => src.status === 'available').length,
)
const coverageAlertCount = computed(
  () => coverageSources.value.filter((src) => src.status !== 'available' && src.status !== 'empty_confirmed').length,
)
const metaItems = computed(() => {
  const b = brief.value
  if (!b) return []
  const ai = aiBriefing.value
  const modeText =
    ai?.thinking_mode === 'deep' ? '深度分析' : ai?.thinking_mode === 'fast' ? '快速分析' : '—'
  return [
    { label: '查房窗口', value: `${formatWardRoundTime(b.start)} 至 ${formatWardRoundTime(b.end)}`, wide: true },
    { label: '住院', value: b.day ? `第 ${b.day} 天` : '—' },
    { label: '分析', value: modeText },
    { label: '起点', value: b.anchor || '—', wide: true },
    { label: '原文来源', value: `${ai?.citations?.length ?? 0} 条` },
    {
      label: '覆盖',
      value: coverageSources.value.length
        ? `${coverageAvailableCount.value}/${coverageSources.value.length} 类`
        : '—',
    },
  ]
})

function coverageStatusClass(status: string): string {
  if (status === 'available') return 'wr-tag--success'
  if (status === 'query_failed' || status === 'unauthorized') return 'wr-tag--danger'
  if (status === 'pending_report' || status === 'unknown_coverage') return 'wr-tag--warn'
  return 'wr-tag--neutral'
}

function triggerHisLiveSyncNotice() {
  hisSyncNotice.value =
    brief.value?.material_coverage?.his_live_sync?.label ||
    '从院内系统更新（待现场同步验证，当前仅模拟状态；当前已展示 CDM 最近读取快照）'
}

const caseKey = computed(() =>
  buildCaseRecordKey(props.instituteId, props.patientId, props.visitId),
)

function activeScopeKey(): string {
  return `${caseKey.value}::${windowKey.value}::${target.value}`
}

const bedsideCheckProgress = ref<{
  totalActions: number
  checkedActions: number
  pendingActions: number
}>({
  totalActions: 0,
  checkedActions: 0,
  pendingActions: 0,
})

function handleBedsideCheckProgress(payload: {
  totalActions: number
  checkedActions: number
  pendingActions: number
}) {
  bedsideCheckProgress.value = { ...payload }
}

const workstationBadge = computed<{ label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null>(() => {
  const b = brief.value
  if (!b) return null
  const critCount = b.status_summary?.critical_count ?? critical.value.length
  if (critCount > 0) return { label: `危急 ${critCount}`, tone: 'red' }
  const ai = aiBriefing.value
  if (ai?.status === 'ready') {
    if (b.mode === 'live' && bedsideCheckProgress.value.totalActions > 0) {
      if (bedsideCheckProgress.value.pendingActions > 0) {
        return { label: `待核 ${bedsideCheckProgress.value.pendingActions}`, tone: 'blue' }
      }
      return { label: '已核清', tone: 'green' }
    }
    const probCount = (ai.clinical_problems?.length ?? 0) || (ai.round_focus?.length ?? 0)
    if (probCount > 0) return { label: `${probCount} 个问题`, tone: 'blue' }
  }
  if (b.mode === 'replay') return { label: '回放', tone: 'neutral' }
  const changeCount = b.status_summary?.change_count ?? changes.value.length
  if (changeCount > 0) return { label: `${changeCount} 项变化`, tone: 'blue' }
  return null
})

watch(
  [caseKey, workstationBadge, loading, brief],
  () => {
    emit('status-change', {
      caseKey: caseKey.value,
      loaded: Boolean(brief.value),
      mode: brief.value?.mode,
      badge: workstationBadge.value,
      refreshing: loading.value,
      coverage: brief.value?.material_coverage ?? null,
      labTrends: brief.value?.lab_trends ?? null,
      diagnoses: brief.value?.diagnoses ?? null,
    })
  },
  { immediate: true },
)
function onToggleRaw(event: Event) {
  rawUserToggled.value = Boolean((event.target as HTMLDetailsElement | null)?.open)
}
function onToggleGaps(event: Event) {
  gapsOpen.value = Boolean((event.target as HTMLDetailsElement | null)?.open)
}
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
function open(documentId: string) {
  emit('open-document', { documentId })
}
function showAllFacts() {
  rawUserToggled.value = true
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
  const reqSeq = ++aiSeq
  const reqScope = activeScopeKey()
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
    if (
      !signal.aborted &&
      reqSeq === aiSeq &&
      reqScope === activeScopeKey() &&
      brief.value?.version === currentBrief.version
    ) {
      aiBriefing.value = generated
    }
  } catch (cause) {
    if (signal.aborted || reqSeq !== aiSeq || reqScope !== activeScopeKey()) return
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
    if (!signal.aborted && reqSeq === aiSeq && reqScope === activeScopeKey()) aiLoading.value = false
  }
}

async function load() {
  controller?.abort()
  aiController?.abort()
  controller = new AbortController()
  const { signal } = controller
  const reqSeq = ++loadSeq
  aiSeq += 1
  const reqScope = activeScopeKey()
  copyNotice.value = ''
  hisSyncNotice.value = ''
  error.value = ''
  brief.value = undefined
  focus.value = undefined
  aiBriefing.value = undefined
  aiLoading.value = false
  bedsideCheckProgress.value = { totalActions: 0, checkedActions: 0, pendingActions: 0 }
  rawUserToggled.value = null
  gapsOpen.value = false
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
    if (signal.aborted || reqSeq !== loadSeq || reqScope !== activeScopeKey()) return
    brief.value = result
    if (!request.replay_at) rounds.value = Array.from(new Set(result.round_times))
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
    if (!signal.aborted && reqSeq === loadSeq && reqScope === activeScopeKey()) focus.value = generated
  } catch (cause) {
    if (signal.aborted || reqSeq !== loadSeq || reqScope !== activeScopeKey()) return
    const status = isAxiosError(cause) ? cause.response?.status : undefined
    if (!brief.value || status === 403 || status === 401) {
      brief.value = undefined
      error.value = status === 403 ? '无权读取此病例。' : '无法加载查房资料，请刷新或切换时间范围。'
    } else {
      focus.value = { status: status === 409 ? 'stale' : 'failed', questions: [] }
    }
  } finally {
    if (!signal.aborted && reqSeq === loadSeq && reqScope === activeScopeKey()) loading.value = false
  }
}
watch(kind, () => {
  limit.value = 8
})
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
defineExpose({ reload: load })
</script>

<style scoped src="../styles/ward-round.css"></style>
