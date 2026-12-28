<template>
  <section
    v-if="visible"
    class="demo-ward-bar wa-no-print"
    role="region"
    aria-label="临床演示病区控制栏"
    data-testid="clinical-demo-ward-bar"
  >
    <div class="demo-ward-bar__row">
      <div class="demo-ward-bar__brand">
        <span
          class="demo-ward-badge"
          data-testid="demo-ward-persistent-badge"
        >
          {{ bannerText || '演示数据·仅供体验' }}
        </span>
        <div
          class="mq-segmented mq-segmented--sm"
          role="group"
          aria-label="演示数据源模式"
        >
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': demoMode === 'standard' }"
            :disabled="busy"
            data-testid="demo-ward-mode-standard"
            @click="emit('switch-mode', 'standard')"
          >
            标准演示
          </button>
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': demoMode === 'historical' }"
            :disabled="busy"
            data-testid="demo-ward-mode-historical"
            @click="emit('switch-mode', 'historical')"
          >
            历史病历演示
          </button>
        </div>
      </div>

      <div class="demo-ward-bar__controls">
        <label class="demo-ward-field">
          <span class="demo-ward-field__label">演示病区</span>
          <select
            class="demo-ward-select"
            :value="wardId"
            :disabled="busy || activeWards.length === 0"
            data-testid="demo-ward-select"
            @change="handleWardChange"
          >
            <option
              v-for="w in activeWards"
              :key="w.ward_id"
              :value="w.ward_id"
            >
              {{ w.ward_name }}（{{ w.case_count }}例）
            </option>
          </select>
        </label>

        <label class="demo-ward-field">
          <span class="demo-ward-field__label">演示时钟</span>
          <input
            type="datetime-local"
            class="demo-ward-clock-input"
            :value="clockInputValue"
            :min="clockMinInput"
            :max="clockMaxInput"
            :disabled="busy || !activeWard"
            data-testid="demo-ward-clock-input"
            @change="handleClockInputChange"
          >
        </label>

        <button
          type="button"
          class="mq-btn mq-btn--primary wa-btn-xs"
          :disabled="busy || !activeWard || atMaxBound"
          data-testid="demo-ward-advance-day-btn"
          @click="emit('advance-day', 1)"
        >
          进入下一天 (+1天)
        </button>

        <button
          type="button"
          class="mq-btn wa-btn-xs"
          :disabled="busy || !activeWard || Boolean(sourceError)"
          data-testid="demo-ward-reset-btn"
          @click="emit('reset')"
        >
          重置演示场景
        </button>

        <button
          type="button"
          class="mq-btn wa-btn-xs demo-ward-exit-btn"
          :disabled="busy"
          data-testid="demo-ward-exit-btn"
          @click="emit('exit-official')"
        >
          返回正式业务
        </button>
      </div>
    </div>

    <div
      v-if="activeMilestone || activeWard"
      class="demo-ward-bar__meta"
      data-testid="demo-ward-milestone-strip"
    >
      <span
        v-if="activeMilestone"
        class="demo-ward-milestone__tag"
      >{{ activeMilestone.day_label }}</span>
      <span class="demo-ward-milestone__desc">
        {{ activeMilestone?.summary || activeWard?.description }}
      </span>
      <span class="demo-ward-milestone__guard">
        演示时钟之后的未来报告/病程/出院信息已严格隔离，不会污染正式质控与生产数据
      </span>
    </div>

    <div
      v-if="sourceError"
      class="demo-ward-bar__alert"
      role="alert"
      data-testid="demo-ward-source-error"
    >
      <span>{{ sourceError }}</span>
      <div class="demo-ward-bar__alert-actions">
        <button
          type="button"
          class="mq-btn wa-btn-xs"
          :disabled="busy"
          data-testid="demo-ward-fallback-standard-btn"
          @click="emit('switch-mode', 'standard')"
        >
          改用标准演示
        </button>
        <button
          type="button"
          class="mq-btn wa-btn-xs"
          :disabled="busy"
          @click="emit('exit-official')"
        >
          返回正式业务
        </button>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type {
  DemoTimelineMilestone,
  DemoWardSummary,
} from '@/services/clinical-demo-ward-service'
import type { ClinicalDemoMode } from '@/utils/clinical-demo-ward'

const props = withDefaults(
  defineProps<{
    visible: boolean
    bannerText?: string
    demoMode: ClinicalDemoMode
    wardId: string
    demoClock: string
    standardWards: DemoWardSummary[]
    historicalWards: DemoWardSummary[]
    activeMilestone?: DemoTimelineMilestone | null
    sourceError?: string
    busy?: boolean
  }>(),
  {
    bannerText: '演示数据·仅供体验',
    activeMilestone: null,
    sourceError: '',
    busy: false,
  },
)

const emit = defineEmits<{
  (e: 'switch-mode', mode: 'standard' | 'historical'): void
  (e: 'change-ward', wardId: string): void
  (e: 'change-clock', clockIso: string): void
  (e: 'advance-day', days: number): void
  (e: 'reset'): void
  (e: 'exit-official'): void
}>()

const activeWards = computed(() =>
  props.demoMode === 'historical' ? props.historicalWards : props.standardWards,
)

const activeWard = computed(
  () => activeWards.value.find((w) => w.ward_id === props.wardId) ?? activeWards.value[0] ?? null,
)

function toDatetimeLocalValue(iso: string | undefined): string {
  if (!iso) return ''
  return iso.trim().replace(' ', 'T').slice(0, 16)
}

const clockInputValue = computed(() => toDatetimeLocalValue(props.demoClock))
const clockMinInput = computed(() => toDatetimeLocalValue(activeWard.value?.min_demo_clock))
const clockMaxInput = computed(() => toDatetimeLocalValue(activeWard.value?.max_demo_clock))
const atMaxBound = computed(() => {
  if (!props.demoClock || !activeWard.value?.max_demo_clock) return false
  return toDatetimeLocalValue(props.demoClock) >= toDatetimeLocalValue(activeWard.value.max_demo_clock)
})

function handleWardChange(event: Event) {
  const nextId = String((event.target as HTMLSelectElement).value || '').trim()
  if (nextId && nextId !== props.wardId) {
    emit('change-ward', nextId)
  }
}

function handleClockInputChange(event: Event) {
  const raw = String((event.target as HTMLInputElement).value || '').trim()
  if (!raw) return
  const normalized = raw.length === 16 ? `${raw}:00` : raw
  if (normalized !== props.demoClock) {
    emit('change-clock', normalized)
  }
}
</script>

<style scoped>
.demo-ward-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 14px;
  margin-bottom: 12px;
  border-radius: var(--mq-radius-card);
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  box-shadow: var(--mq-shadow-sm);
}

.demo-ward-bar__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.demo-ward-bar__brand {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.demo-ward-badge {
  display: inline-flex;
  align-items: center;
  padding: 3px 10px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
  font-weight: 700;
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.demo-ward-bar__controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.demo-ward-field {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--mq-font-12);
  color: var(--mq-warning-text);
}

.demo-ward-field__label {
  font-weight: 600;
  white-space: nowrap;
}

.demo-ward-select,
.demo-ward-clock-input {
  height: 30px;
  padding: 0 8px;
  border-radius: var(--mq-radius-tag);
  border: 1px solid var(--mq-warning-border);
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
  font-size: var(--mq-font-12);
  font-variant-numeric: tabular-nums;
}

.demo-ward-exit-btn {
  border-color: var(--mq-border);
  background: var(--mq-bg-surface);
  color: var(--mq-text-secondary);
}

.demo-ward-bar__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px dashed var(--mq-warning-border);
  font-size: var(--mq-font-12);
  color: var(--mq-warning-text);
}

.demo-ward-milestone__tag {
  padding: 1px 8px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
  font-weight: 600;
}

.demo-ward-milestone__desc {
  color: var(--mq-text-primary);
}

.demo-ward-milestone__guard {
  margin-left: auto;
  color: var(--mq-warning-text);
  opacity: 0.85;
}

.demo-ward-bar__alert {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-danger-bg);
  border: 1px solid var(--mq-danger-border);
  color: var(--mq-danger-text);
  font-size: var(--mq-font-12);
  font-weight: 500;
}

.demo-ward-bar__alert-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}
</style>
