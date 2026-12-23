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
  position: absolute;
  left: 24px;
  right: 24px;
  bottom: 16px;
  max-width: 780px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 8px 7px 10px;
  background: #ffffff;
  border-radius: 12px;
  box-shadow:
    0 0 0 1px rgba(17, 24, 39, 0.14),
    0 10px 30px rgba(17, 24, 39, 0.1);
  z-index: 15;
}
.v2-cmd__scope {
  flex-shrink: 0;
  height: 28px;
  font-size: 12px;
  font-weight: 500;
  color: #0a6cff;
  background: rgba(10, 108, 255, 0.08);
  border: 0;
  border-radius: 6px;
  padding: 0 8px;
  cursor: pointer;
}
.v2-cmd__input {
  flex: 1;
  min-width: 0;
  height: 30px;
  border: 0;
  outline: none;
  font-size: 13.5px;
  color: #1b1f24;
  background: transparent;
}
.v2-cmd__input::placeholder {
  color: #8a93a1;
}
.v2-cmd__send {
  flex-shrink: 0;
  height: 30px;
  padding: 0 14px;
  border: 0;
  border-radius: 7px;
  background: #0a6cff;
  color: #ffffff;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease;
}
.v2-cmd__send:hover:not(:disabled) {
  background: #085fe0;
}
.v2-cmd__send:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
</style>
