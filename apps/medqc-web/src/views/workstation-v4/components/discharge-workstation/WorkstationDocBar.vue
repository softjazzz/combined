<template>
  <nav
    class="v2-docbar"
    aria-label="患者文书切换"
    data-testid="workstation-docbar"
  >
    <div
      class="v2-docbar__seg"
      role="tablist"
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
        <span>患者全景 / MDT</span>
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
        <span>原始病历</span>
        <span
          v-if="documentCount > 0"
          class="v2-doc__st"
        >{{ documentCount }}</span>
      </button>
    </div>

    <div
      v-if="deadline"
      class="v2-docbar__deadline"
      :title="`出院记录时限：出院后 24 小时内完成（截止 ${deadline}）`"
      data-testid="docbar-deadline"
    >
      <span class="v2-docbar__deadline-prefix">24h 时限 · </span><b>{{ shortDeadline }}</b>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'

export type WorkstationDocTab = 'discharge' | 'ward-round' | 'panorama' | 'documents'

const props = withDefaults(
  defineProps<{
    activeTab: WorkstationDocTab
    dischargeBadge?: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
    deadline?: string
    documentCount?: number
  }>(),
  {
    dischargeBadge: null,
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
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-shrink: 0;
}
.v2-docbar__seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.055);
  border: 1px solid rgba(15, 23, 42, 0.06);
  box-shadow: inset 0 1px 1px rgba(15, 23, 42, 0.03);
}
.v2-doc {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 11px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--mq-text-secondary, #475569);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: all 0.16s ease;
}
.v2-doc:hover:not(:disabled) {
  color: var(--mq-text-primary, #0f172a);
}
.v2-doc.is-active {
  background: #ffffff;
  color: var(--mq-brand-600, #0a6cff);
  font-weight: 600;
  box-shadow:
    0 1px 3px rgba(15, 23, 42, 0.08),
    0 0 0 1px rgba(10, 108, 255, 0.08);
}
.v2-doc__st {
  font-size: 10.5px;
  font-weight: 600;
  padding: 0 6px;
  line-height: 17px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.06);
  color: var(--mq-text-secondary, #475569);
  font-variant-numeric: tabular-nums;
}
.v2-doc__st.red {
  background: var(--mq-danger-bg, rgba(220, 38, 38, 0.1));
  color: var(--mq-danger, #dc2626);
}
.v2-doc__st.green {
  background: var(--mq-success-bg, rgba(22, 163, 74, 0.1));
  color: var(--mq-success, #15803d);
}
.v2-doc__st.blue {
  background: rgba(10, 108, 255, 0.1);
  color: var(--mq-brand-600, #0a6cff);
}
.v2-docbar__deadline {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(15, 23, 42, 0.08);
  font-size: 11.5px;
  color: var(--mq-text-tertiary, #64748b);
  white-space: nowrap;
}
.v2-docbar__deadline b {
  color: var(--mq-text-primary, #0f172a);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 1380px) {
  .v2-doc {
    padding: 0 9px;
    font-size: 12px;
  }
  .v2-docbar__deadline {
    display: none;
  }
}
</style>
