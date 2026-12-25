<template>
  <div
    class="v2-cmd"
    role="region"
    aria-label="AI 局部改写命令栏"
    data-testid="ai-command-bar"
  >
    <select
      class="v2-cmd__scope"
      :value="targetFieldKey"
      :disabled="busy || revising"
      aria-label="改写目标段落"
      title="点击病历纸任一段落即可切换范围 · V1 每次只改一段"
      data-testid="command-bar-scope"
      @change="emit('update:targetFieldKey', ($event.target as HTMLSelectElement).value as ProseFieldKey)"
    >
      <option
        v-for="opt in PROSE_OPTIONS"
        :key="opt.key"
        :value="opt.key"
      >
        范围：{{ opt.label }}
      </option>
    </select>

    <input
      v-model="instruction"
      type="text"
      class="v2-cmd__input"
      maxlength="500"
      :disabled="busy || revising"
      aria-label="自然语言改写指令"
      data-testid="command-bar-input"
      placeholder="想改哪里，直接说。例如：补充退热时长，更精简"
      @keydown.enter.prevent="submit"
    >

    <button
      type="button"
      class="v2-cmd__send"
      :disabled="busy || revising || !instruction.trim()"
      data-testid="command-bar-submit"
      @click="submit"
    >
      {{ revising ? '改写中…' : '改写' }}
    </button>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import type { ProseFieldKey } from '@/services/discharge-records'

const PROSE_OPTIONS: { key: ProseFieldKey; label: string }[] = [
  { key: 'entry', label: '入院情况' },
  { key: 'course', label: '诊疗经过' },
  { key: 'condition', label: '出院情况' },
  { key: 'advice', label: '出院医嘱' },
]

const props = withDefaults(
  defineProps<{
    targetFieldKey: ProseFieldKey
    busy?: boolean
    revising?: boolean
  }>(),
  {
    busy: false,
    revising: false,
  },
)

const emit = defineEmits<{
  'update:targetFieldKey': [key: ProseFieldKey]
  submit: [payload: { fieldKey: ProseFieldKey; instruction: string }]
}>()

const instruction = ref('')

function submit() {
  const clean = instruction.value.trim()
  if (!clean || props.busy || props.revising) return
  emit('submit', { fieldKey: props.targetFieldKey, instruction: clean })
}

function clear() {
  instruction.value = ''
}

defineExpose({ clear })
</script>

<style scoped>
.v2-cmd {
  position: relative;
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 6px 5px 8px;
  background: rgba(255, 255, 255, 0.92);
  border: 1px solid rgba(15, 23, 42, 0.1);
  border-radius: 999px;
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.95),
    0 2px 10px rgba(15, 23, 42, 0.04);
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}
.v2-cmd:focus-within {
  border-color: rgba(10, 108, 255, 0.42);
  box-shadow:
    0 0 0 3px rgba(10, 108, 255, 0.1),
    0 4px 14px rgba(10, 108, 255, 0.08);
}
.v2-cmd__scope {
  flex-shrink: 0;
  height: 28px;
  font-size: 12px;
  font-weight: 600;
  color: var(--mq-brand-600, #0a6cff);
  background: rgba(10, 108, 255, 0.08);
  border: 1px solid rgba(10, 108, 255, 0.14);
  border-radius: 999px;
  padding: 0 10px;
  cursor: pointer;
}
.v2-cmd__input {
  flex: 1;
  min-width: 0;
  height: 28px;
  border: 0;
  outline: none;
  font-size: 13px;
  color: var(--mq-text-primary, #0f172a);
  background: transparent;
}
.v2-cmd__input::placeholder {
  color: var(--mq-text-tertiary, #64748b);
}
.v2-cmd__send {
  flex-shrink: 0;
  height: 28px;
  padding: 0 15px;
  border: 0;
  border-radius: 999px;
  background: var(--mq-brand-600, #0a6cff);
  color: #ffffff;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  box-shadow: 0 2px 8px rgba(10, 108, 255, 0.24);
  transition: all 0.15s ease;
}
.v2-cmd__send:hover:not(:disabled) {
  background: var(--mq-brand-700, #0052d4);
}
.v2-cmd__send:disabled {
  opacity: 0.4;
  cursor: not-allowed;
  box-shadow: none;
}
</style>
