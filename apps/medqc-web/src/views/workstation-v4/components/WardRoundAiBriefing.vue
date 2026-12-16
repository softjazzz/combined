<template>
  <section
    class="ai-briefing"
    aria-label="AI 查房前要点"
  >
    <header class="ai-header">
      <div class="ai-title-row">
        <h3>AI 查房前要点</h3>
        <span
          v-if="!loading && briefing?.status === 'ready'"
          class="mq-status ai-badge"
        >
          已溯源验真 · {{ briefing.source_count ?? 0 }} 条增量材料
        </span>
        <span
          v-if="!loading && briefing?.status === 'ready' && modeBadge"
          class="mq-status"
          :class="briefing.thinking_mode === 'deep' ? 'ai-mode--deep' : 'ai-mode--fast'"
        >
          {{ modeBadge }}
        </span>
        <span
          v-if="loading"
          class="sub"
          role="status"
        >
          正在综合阅读病历与检查变化，下方确定性事实已可先行核对…
        </span>
      </div>
      <div
        v-if="loading || (briefing && briefing.status !== 'empty')"
        class="ai-actions"
      >
        <div
          class="ai-mode-group"
          role="group"
          aria-label="AI 思考模式"
        >
          <button
            v-for="opt in modeOptions"
            :key="opt.value"
            type="button"
            class="ai-mode-btn"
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

    <p
      v-if="!loading && fallbackNotice"
      class="sub ai-fallback"
      role="status"
    >
      {{ fallbackNotice }}
    </p>

    <div
      v-if="briefing?.status === 'ready'"
      class="ai-grid"
    >
      <div class="ai-col">
        <section
          v-if="briefing.round_focus?.length"
          aria-label="本次查房重点"
          class="ai-block"
        >
          <h4>本次查房重点</h4>
          <article
            v-for="(item, idx) in briefing.round_focus"
            :key="idx"
            class="ai-item"
            :class="{ 'ai-item--critical': item.pinned_critical }"
          >
            <div class="ai-item-head">
              <strong>{{ item.title }}</strong>
              <span
                v-if="item.pinned_critical"
                class="mq-status ai-critical-tag"
              >危急置顶</span>
            </div>
            <p v-if="item.reason">
              {{ item.reason }}
            </p>
            <div class="ai-sources">
              <button
                v-for="(src, sIdx) in item.sources"
                :key="sIdx"
                type="button"
                class="ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </section>

        <section
          v-if="briefing.clinical_changes?.length"
          aria-label="核心病情变化"
          class="ai-block"
        >
          <h4>核心病情变化</h4>
          <article
            v-for="(item, idx) in briefing.clinical_changes"
            :key="idx"
            class="ai-item"
          >
            <p>{{ item.summary }}</p>
            <div class="ai-sources">
              <button
                v-for="(src, sIdx) in item.sources"
                :key="sIdx"
                type="button"
                class="ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </section>
      </div>

      <div class="ai-col">
        <section
          v-if="briefing.bedside_questions?.length"
          aria-label="AI 个性化床旁追问"
          class="ai-block"
        >
          <h4>个性化床旁追问</h4>
          <article
            v-for="(item, idx) in briefing.bedside_questions"
            :key="idx"
            class="ai-item"
          >
            <strong>{{ item.question }}</strong>
            <p
              v-if="item.target"
              class="sub"
            >
              核对目的：{{ item.target }}
            </p>
            <div class="ai-sources">
              <button
                v-for="(src, sIdx) in item.sources"
                :key="sIdx"
                type="button"
                class="ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </section>

        <section
          v-if="briefing.plan_followup?.length"
          aria-label="上次计划落实"
          class="ai-block"
        >
          <h4>上次计划与会诊落实</h4>
          <article
            v-for="(item, idx) in briefing.plan_followup"
            :key="idx"
            class="ai-item"
          >
            <div class="ai-item-head">
              <strong>{{ item.plan }}</strong>
              <span
                class="mq-status"
                :class="planStatusClass(item.status)"
              >{{ item.status }}</span>
            </div>
            <p v-if="item.detail">
              {{ item.detail }}
            </p>
            <div class="ai-sources">
              <button
                v-for="(src, sIdx) in item.sources"
                :key="sIdx"
                type="button"
                class="ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </section>

        <section
          v-if="briefing.unresolved_issues?.length"
          aria-label="待核对与未解决问题"
          class="ai-block"
        >
          <h4>未解决与待核对问题</h4>
          <article
            v-for="(item, idx) in briefing.unresolved_issues"
            :key="idx"
            class="ai-item"
          >
            <p>{{ item.issue }}</p>
            <div class="ai-sources">
              <button
                v-for="(src, sIdx) in item.sources"
                :key="sIdx"
                type="button"
                class="ai-src-btn"
                :disabled="!src.document_id"
                @click="src.document_id && $emit('open', src.document_id)"
              >
                {{ srcLabel(src) }}
              </button>
            </div>
          </article>
        </section>
      </div>
    </div>

    <p
      v-if="briefing?.status === 'ready'"
      class="sub ai-foot"
    >
      AI 综合提炼每条均已校验原文出处，临床决策请结合床旁查体与原始记录核实。
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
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

const modeBadge = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready' || !b.thinking_mode) return ''
  if (b.thinking_mode === 'deep') {
    return b.thinking_reason ? `深度思考 · ${b.thinking_reason}` : '深度思考'
  }
  return b.fallback_from_deep ? '快速模式（深度超时回退）' : '快速模式'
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
  if (status === '已见落实线索') return 'ai-status--ok'
  if (status === '仅见开立医嘱，待核实执行') return 'ai-status--warn'
  return ''
}
</script>

<style scoped>
.ai-briefing {
  margin-top: 14px;
  padding: 14px 16px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-subtle, var(--mq-bg-muted));
}
.ai-header,
.ai-title-row,
.ai-actions,
.ai-item-head,
.ai-sources {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.ai-header {
  justify-content: space-between;
  margin-bottom: 10px;
}
h3,
h4,
p {
  margin: 0;
}
h3 {
  font-size: 16px;
}
h4 {
  font-size: 14px;
  color: var(--mq-brand-700);
  margin-bottom: 6px;
}
.ai-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
.ai-block + .ai-block {
  margin-top: 12px;
}
.ai-item {
  padding: 8px 10px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-surface, #fff);
  border: 1px solid var(--mq-border);
}
.ai-item + .ai-item {
  margin-top: 8px;
}
.ai-item--critical {
  border-color: var(--mq-danger-text);
}
.ai-item p {
  margin-top: 4px;
  font-size: 13px;
}
.ai-sources {
  margin-top: 6px;
  gap: 6px;
}
.ai-src-btn {
  padding: 2px 8px;
  font-size: 12px;
  border: 1px solid var(--mq-border);
  border-radius: 999px;
  background: transparent;
  color: var(--mq-brand-700);
  cursor: pointer;
}
.ai-src-btn:disabled {
  opacity: 0.5;
  cursor: default;
}
.ai-critical-tag {
  color: var(--mq-danger-text);
  background: var(--mq-danger-bg);
}
.ai-status--warn {
  color: var(--mq-warning-text);
  background: var(--mq-warning-bg);
}
.ai-mode--deep {
  color: var(--mq-brand-700);
}
.ai-mode-group {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  background: var(--mq-surface, #fff);
}
.ai-mode-btn {
  padding: 2px 8px;
  font-size: 12px;
  border: none;
  border-radius: calc(var(--mq-radius-control) - 2px);
  background: transparent;
  color: var(--mq-text-secondary);
  cursor: pointer;
}
.ai-mode-btn.is-active {
  background: var(--mq-brand-700);
  color: #fff;
  font-weight: 600;
}
.ai-foot,
.ai-fallback {
  margin-top: 8px;
  font-size: 12px;
  color: var(--mq-text-secondary);
}
@media (max-width: 900px) {
  .ai-grid {
    grid-template-columns: 1fr;
  }
}
</style>
