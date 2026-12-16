<template>
  <section
    class="wr-ai-section"
    aria-label="AI 查房前要点"
  >
    <header class="mq-card wr-ai-bar">
      <div class="wr-ai-bar__left">
        <span
          class="wr-ai-bar__icon"
          aria-hidden="true"
        >
          <MqIcon
            name="ai_brief"
            :size="16"
          />
        </span>
        <h3 class="wr-ai-bar__title">
          AI 查房前要点
        </h3>
        <span
          v-if="!loading && briefing?.status === 'ready' && modeBadge"
          class="mq-status"
          :class="briefing.thinking_mode === 'deep' ? 'mq-status--info' : ''"
        >
          {{ modeBadge }}
        </span>
        <span
          v-if="!loading && briefing?.status === 'ready'"
          class="wr-ai-bar__sub"
        >
          已溯源验真 · {{ briefing.source_count ?? 0 }} 条增量材料
        </span>
      </div>
      <div
        v-if="loading || (briefing && briefing.status !== 'empty')"
        class="wr-ai-bar__actions"
      >
        <div
          class="wr-mode-seg"
          role="group"
          aria-label="AI 思考模式"
        >
          <button
            v-for="opt in modeOptions"
            :key="opt.value"
            type="button"
            class="wr-mode-seg__btn"
            :class="{ 'is-active': selectedMode === opt.value }"
            :aria-pressed="selectedMode === opt.value"
            :title="opt.hint"
            @click="onSelectMode(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
        <button
          v-if="!loading && briefing && briefing.status !== 'empty'"
          type="button"
          class="mq-btn"
          @click="$emit('refresh')"
        >
          重新提炼
        </button>
      </div>
    </header>

    <div
      v-if="loading"
      class="mq-card wr-ai-loading"
      role="status"
    >
      <span
        class="wr-ai-spinner"
        aria-hidden="true"
      />
      <span>正在综合阅读病历与检验检查变化，下方原始事实已可先行核对…</span>
    </div>

    <p
      v-if="!loading && fallbackNotice"
      class="wr-notice-strip wr-notice-strip--warning"
      role="status"
    >
      {{ fallbackNotice }}
    </p>

    <template v-if="briefing?.status === 'ready'">
      <section
        v-if="briefing.round_focus?.length"
        aria-label="本次查房重点"
        class="wr-focus-block"
      >
        <div class="wr-block-heading">
          <h4>本次查房重点</h4>
          <span>按临床优先级排序 · Top {{ briefing.round_focus.length }}</span>
        </div>
        <div class="wr-focus-grid">
          <article
            v-for="(item, idx) in briefing.round_focus"
            :key="idx"
            class="mq-card wr-focus-card"
            :class="{ 'wr-focus-card--critical': item.pinned_critical }"
          >
            <div class="wr-focus-card__top">
              <span class="wr-focus-num">重点 {{ String(idx + 1).padStart(2, '0') }}</span>
              <span
                v-if="item.pinned_critical"
                class="mq-status mq-status--danger"
              >危急置顶</span>
            </div>
            <h5 class="wr-focus-card__title">
              {{ item.title }}
            </h5>
            <p
              v-if="item.reason"
              class="wr-focus-card__desc"
            >
              {{ item.reason }}
            </p>
            <div
              v-if="item.sources?.length"
              class="wr-ai-sources"
            >
              <button
                v-for="(src, sIdx) in item.sources.slice(0, 4)"
                :key="sIdx"
                type="button"
                class="wr-src-pill ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </div>
      </section>

      <div
        v-if="hasDetailCards"
        class="wr-cards-grid"
      >
        <section
          v-if="briefing.bedside_questions?.length"
          aria-label="AI 个性化床旁追问"
          class="mq-card wr-struct-card"
        >
          <div class="wr-struct-card__head">
            <div class="wr-struct-card__title-wrap">
              <span
                class="wr-struct-card__dot"
                aria-hidden="true"
              />
              <h4 class="wr-struct-card__title">
                床旁追问
              </h4>
            </div>
            <span class="wr-struct-card__count">{{ briefing.bedside_questions.length }} 项</span>
          </div>
          <div class="wr-struct-list">
            <article
              v-for="(item, idx) in briefing.bedside_questions"
              :key="idx"
              class="mq-inset wr-struct-item"
            >
              <div class="wr-struct-item__title">
                {{ item.question }}
              </div>
              <p
                v-if="item.target"
                class="wr-struct-item__sub"
              >
                核对目的：{{ item.target }}
              </p>
              <div
                v-if="item.sources?.length"
                class="wr-ai-sources"
              >
                <button
                  v-for="(src, sIdx) in item.sources.slice(0, 3)"
                  :key="sIdx"
                  type="button"
                  class="wr-src-pill ai-src-btn"
                  :disabled="!src.document_id"
                  @click="src.document_id && $emit('open', src.document_id)"
                >
                  {{ srcLabel(src) }}
                </button>
              </div>
            </article>
          </div>
        </section>

        <section
          v-if="briefing.clinical_changes?.length"
          aria-label="核心病情变化"
          class="mq-card wr-struct-card"
        >
          <div class="wr-struct-card__head">
            <div class="wr-struct-card__title-wrap">
              <span
                class="wr-struct-card__dot wr-struct-card__dot--info"
                aria-hidden="true"
              />
              <h4 class="wr-struct-card__title">
                核心病情变化
              </h4>
            </div>
            <span class="wr-struct-card__count">{{ briefing.clinical_changes.length }} 项</span>
          </div>
          <div class="wr-struct-list">
            <article
              v-for="(item, idx) in briefing.clinical_changes"
              :key="idx"
              class="mq-inset wr-struct-item"
            >
              <div class="wr-struct-item__text">
                {{ item.summary }}
              </div>
              <div
                v-if="item.sources?.length"
                class="wr-ai-sources"
              >
                <button
                  v-for="(src, sIdx) in item.sources.slice(0, 3)"
                  :key="sIdx"
                  type="button"
                  class="wr-src-pill ai-src-btn"
                  :disabled="!src.document_id"
                  @click="src.document_id && $emit('open', src.document_id)"
                >
                  {{ srcLabel(src) }}
                </button>
              </div>
            </article>
          </div>
        </section>

        <section
          v-if="briefing.plan_followup?.length"
          aria-label="上次计划落实"
          class="mq-card wr-struct-card"
        >
          <div class="wr-struct-card__head">
            <div class="wr-struct-card__title-wrap">
              <span
                class="wr-struct-card__dot wr-struct-card__dot--success"
                aria-hidden="true"
              />
              <h4 class="wr-struct-card__title">
                上次计划与会诊落实
              </h4>
            </div>
            <span class="wr-struct-card__count">{{ briefing.plan_followup.length }} 项</span>
          </div>
          <div class="wr-struct-list">
            <article
              v-for="(item, idx) in briefing.plan_followup"
              :key="idx"
              class="mq-inset wr-struct-item"
            >
              <div class="wr-struct-item__head">
                <strong class="wr-struct-item__title">{{ item.plan }}</strong>
                <span
                  class="mq-status"
                  :class="planStatusClass(item.status)"
                >{{ item.status }}</span>
              </div>
              <p
                v-if="item.detail"
                class="wr-struct-item__sub"
              >
                {{ item.detail }}
              </p>
              <div
                v-if="item.sources?.length"
                class="wr-ai-sources"
              >
                <button
                  v-for="(src, sIdx) in item.sources.slice(0, 3)"
                  :key="sIdx"
                  type="button"
                  class="wr-src-pill ai-src-btn"
                  :disabled="!src.document_id"
                  @click="src.document_id && $emit('open', src.document_id)"
                >
                  {{ srcLabel(src) }}
                </button>
              </div>
            </article>
          </div>
        </section>

        <section
          v-if="briefing.unresolved_issues?.length"
          aria-label="待核对与未解决问题"
          class="mq-card wr-struct-card"
        >
          <div class="wr-struct-card__head">
            <div class="wr-struct-card__title-wrap">
              <span
                class="wr-struct-card__dot wr-struct-card__dot--warning"
                aria-hidden="true"
              />
              <h4 class="wr-struct-card__title">
                未解决与待核对
              </h4>
            </div>
            <span class="wr-struct-card__count">{{ briefing.unresolved_issues.length }} 项</span>
          </div>
          <div class="wr-struct-list">
            <article
              v-for="(item, idx) in briefing.unresolved_issues"
              :key="idx"
              class="mq-inset wr-struct-item"
            >
              <div class="wr-struct-item__text">
                {{ item.issue }}
              </div>
              <div
                v-if="item.sources?.length"
                class="wr-ai-sources"
              >
                <button
                  v-for="(src, sIdx) in item.sources.slice(0, 3)"
                  :key="sIdx"
                  type="button"
                  class="wr-src-pill ai-src-btn"
                  :disabled="!src.document_id"
                  @click="src.document_id && $emit('open', src.document_id)"
                >
                  {{ srcLabel(src) }}
                </button>
              </div>
            </article>
          </div>
        </section>
      </div>

      <p class="wr-ai-foot">
        每条结论均已校验原文出处，点击蓝色出处胶囊可直接定位原始病历核实。
      </p>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { AiBriefingMode, RoundAiBriefing, RoundSource } from '@/services/ward-round-service'

const props = withDefaults(
  defineProps<{
    briefing?: RoundAiBriefing
    loading: boolean
    selectedMode?: AiBriefingMode
  }>(),
  {
    briefing: undefined,
    selectedMode: 'auto',
  },
)

const emit = defineEmits<{
  open: [documentId: string]
  refresh: []
  'change-mode': [mode: AiBriefingMode]
}>()

const modeOptions: { value: AiBriefingMode; label: string; hint: string }[] = [
  { value: 'auto', label: '智能', hint: '重症、危急或多源复杂病例自动开启深度思考，其余走快速模式' },
  { value: 'deep', label: '深度', hint: '开启深度思考，临床综合推理更细致（约 20 秒）' },
  { value: 'fast', label: '快速', hint: '关闭深度思考，快速生成查房要点（约 6 秒）' },
]

function onSelectMode(mode: AiBriefingMode) {
  if (mode === props.selectedMode) return
  emit('change-mode', mode)
}

const hasDetailCards = computed(() => {
  const b = props.briefing
  if (!b) return false
  return Boolean(
    b.bedside_questions?.length ||
      b.clinical_changes?.length ||
      b.plan_followup?.length ||
      b.unresolved_issues?.length,
  )
})

const modeBadge = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready' || !b.thinking_mode) return ''
  if (b.thinking_mode === 'deep') {
    return b.thinking_reason ? `深度思考 · ${b.thinking_reason}` : '深度思考'
  }
  return b.fallback_from_deep ? '快速模式（已回退）' : '快速模式'
})

const fallbackNotice = computed(() => {
  if (!props.briefing || props.briefing.status === 'ready') return ''
  switch (props.briefing.status) {
    case 'empty':
      return '窗口内暂无可供 AI 提炼的增量病历材料。'
    case 'unavailable':
      return 'AI 查房提炼暂未启用，下方确定性查房底板可正常使用。'
    case 'busy':
      return 'AI 提炼队列繁忙，可稍后点击“重新提炼”，下方确定性底板不受影响。'
    case 'stale':
      return '查房资料已更新，请刷新后重新生成 AI 要点。'
    default:
      return 'AI 提炼本次未能完成，已自动保留下方确定性底板，可点击“重新提炼”重试。'
  }
})

function srcLabel(src: RoundSource): string {
  const base = src.label || src.title
  const shortTime = src.time ? src.time.slice(5, 16).replace('T', ' ') : ''
  return shortTime ? `${base} · ${shortTime}` : base
}

function planStatusClass(status: string): string {
  if (status === '已见落实线索') return 'mq-status--success'
  if (status === '仅见开立医嘱，待核实执行' || status === '未见落实记录') return 'mq-status--warning'
  return ''
}
</script>

<style scoped src="../styles/ward-round.css"></style>
