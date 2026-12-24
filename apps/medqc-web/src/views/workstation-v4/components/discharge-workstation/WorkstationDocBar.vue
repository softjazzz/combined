<template>
  <nav
    class="v2-docbar"
    aria-label="患者文书切换"
    data-testid="workstation-docbar"
  >
    <button
      type="button"
      role="tab"
      class="v2-doc"
      :class="{ 'is-active': activeTab === 'discharge' }"
      :aria-selected="activeTab === 'discharge'"
      data-testid="docbar-tab-discharge"
      @click="emit('select-tab', 'discharge')"
    >
      <span>出院记录</span>
      <span
        v-if="dischargeBadge"
        class="v2-doc__st"
        :class="dischargeBadge.tone"
        data-testid="docbar-discharge-status"
      >
        {{ dischargeBadge.label }}
      </span>
    </button>

    <button
      type="button"
      role="tab"
      class="v2-doc"
      :class="{ 'is-active': activeTab === 'ward-round' }"
      :aria-selected="activeTab === 'ward-round'"
      data-testid="docbar-tab-ward-round"
      @click="emit('select-tab', 'ward-round')"
    >
      <span>查房要点</span>
      <span
        v-if="wardRoundBadge"
        class="v2-doc__st"
        :class="wardRoundBadge.tone"
        data-testid="docbar-ward-round-status"
      >
        {{ wardRoundBadge.label }}
      </span>
      <span
        v-else
        class="v2-doc__st"
        data-testid="docbar-ward-round-status"
      >{{ wardRoundLoaded ? '已接入' : '待读取' }}</span>
    </button>

    <button
      v-if="showMdtTab"
      type="button"
      role="tab"
      class="v2-doc"
      :class="{ 'is-active': activeTab === 'mdt' }"
      :aria-selected="activeTab === 'mdt'"
      data-testid="docbar-tab-mdt"
      @click="emit('select-tab', 'mdt')"
    >
      <span>MDT 讨论材料</span>
      <span
        v-if="mdtBadge"
        class="v2-doc__st"
        :class="mdtBadge.tone"
        data-testid="docbar-mdt-status"
      >
        {{ mdtBadge.label }}
      </span>
    </button>

    <button
      type="button"
      role="tab"
      class="v2-doc"
      :class="{ 'is-active': activeTab === 'panorama' }"
      :aria-selected="activeTab === 'panorama'"
      data-testid="docbar-tab-panorama"
      @click="emit('select-tab', 'panorama')"
    >
      <span>患者全景</span>
      <span class="v2-doc__st">已接入</span>
    </button>

    <button
      type="button"
      role="tab"
      class="v2-doc"
      :class="{ 'is-active': activeTab === 'documents' }"
      :aria-selected="activeTab === 'documents'"
      data-testid="docbar-tab-documents"
      @click="emit('select-tab', 'documents')"
    >
      <span>原始病历文书</span>
      <span
        v-if="documentCount > 0"
        class="v2-doc__st"
      >{{ documentCount }} 份</span>
    </button>

    <span
      class="v2-docbar__sep"
      aria-hidden="true"
    />

    <button
      v-for="item in PLANNED_DOCS"
      :key="item"
      type="button"
      class="v2-doc is-planned"
      disabled
      title="规划中（后续版本接入）"
    >
      <span>{{ item }}</span>
      <span class="v2-doc__st">规划中</span>
    </button>

    <div
      v-if="deadline"
      class="v2-docbar__deadline"
      :title="`出院记录时限：出院后 24 小时内完成（截止 ${deadline}）`"
      data-testid="docbar-deadline"
    >
      <span class="v2-docbar__deadline-prefix">24h 时限 · </span>截止 <b>{{ shortDeadline }}</b>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'

export type WorkstationDocTab = 'discharge' | 'ward-round' | 'mdt' | 'panorama' | 'documents'

const PLANNED_DOCS = ['首次病程', '日常病程', '阶段小结']

const props = withDefaults(
  defineProps<{
    activeTab: WorkstationDocTab
    dischargeBadge?: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
    showMdtTab?: boolean
    mdtBadge?: { label: string; tone: 'red' | 'green' | 'blue' | 'amber' | 'neutral' } | null
    wardRoundBadge?: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
    wardRoundLoaded?: boolean
    deadline?: string
    documentCount?: number
  }>(),
  {
    dischargeBadge: null,
    showMdtTab: true,
    mdtBadge: null,
    wardRoundBadge: null,
    wardRoundLoaded: true,
    deadline: '',
    documentCount: 0,
  },
)

const emit = defineEmits<{
  'select-tab': [tab: WorkstationDocTab]
}>()

const shortDeadline = computed(() => {
  const raw = (props.deadline || '').trim()
  const match = raw.match(/^\d{4}-(\d{2}-\d{2})[T ](\d{2}:\d{2})/)
  return match ? `${match[1]} ${match[2]}` : raw
})
</script>

<style scoped>
.v2-docbar {
  height: 42px;
  flex-shrink: 0;
  display: flex;
  align-items: stretch;
  gap: 2px;
  padding: 0 16px;
  background: #ffffff;
  border-bottom: 1px solid rgba(17, 24, 39, 0.08);
  overflow-x: auto;
  overflow-y: hidden;
  min-width: 0;
}
.v2-doc {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0 12px;
  border: 0;
  background: transparent;
  color: #4a5260;
  font-size: 13px;
  border-bottom: 2px solid transparent;
  white-space: nowrap;
  cursor: pointer;
  transition: color 0.15s ease;
}
.v2-doc:hover:not(:disabled) {
  color: #1b1f24;
}
.v2-doc.is-active {
  color: #1b1f24;
  font-weight: 600;
  border-bottom-color: #0a6cff;
}
.v2-doc__st {
  font-size: 11px;
  font-weight: 500;
  padding: 1px 7px;
  border-radius: 999px;
  background: #f7f8fa;
  color: #8a93a1;
}
.v2-doc__st.red {
  background: #fff1f2;
  color: #c8202f;
}
.v2-doc__st.green {
  background: #eefaf2;
  color: #15803d;
}
.v2-doc__st.blue {
  background: rgba(10, 108, 255, 0.08);
  color: #0a6cff;
}
.v2-doc__st.amber {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
}
.v2-doc.is-planned {
  color: #b9c0cb;
  cursor: default;
}
.v2-doc.is-planned .v2-doc__st {
  background: transparent;
  color: #c0c6cf;
  padding: 0;
}
.v2-docbar__sep {
  width: 1px;
  background: rgba(17, 24, 39, 0.08);
  margin: 10px 6px;
  flex-shrink: 0;
}
.v2-docbar__deadline {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: #8a93a1;
  white-space: nowrap;
  padding-left: 12px;
}
.v2-docbar__deadline b {
  color: #1b1f24;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 1360px) {
  .v2-doc {
    padding: 0 8px;
    font-size: 12.5px;
  }
  .v2-doc.is-planned,
  .v2-docbar__sep {
    display: none;
  }
  .v2-docbar__deadline-prefix {
    display: none;
  }
}
</style>
