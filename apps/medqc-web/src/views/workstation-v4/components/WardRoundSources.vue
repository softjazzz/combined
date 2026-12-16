<template>
  <div class="sources">
    <template
      v-for="(source, i) in fact.sources"
      :key="i"
    >
      <button
        v-if="source.document_id"
        type="button"
        @click="emit('open', source.document_id)"
      >
        {{ sourceLabel(source, i) }} ·
        {{ formatWardRoundShortTime(source.time) }}
      </button>
      <span v-else>{{ sourceLabel(source, i) }} · {{ formatWardRoundShortTime(source.time) }} ·
        未提供原文编号</span>
    </template>
  </div>
</template>
<script setup lang="ts">
import { formatWardRoundShortTime, type RoundFact, type RoundSource } from '@/services/ward-round-service'

const props = defineProps<{ fact: RoundFact }>()
const emit = defineEmits<{ open: [id: string] }>()

function sourceLabel(source: RoundSource, index: number): string {
  if (source.role === 'previous') return '前值'
  if (source.role === 'narrative') return `此前${source.title || '记录'}`
  if (source.role === 'followup') return `后续${source.title || '记录'}`
  if (source.role === 'current') return source.title
  return index && props.fact.previous ? '前值' : source.title
}
</script>
<style scoped>
.sources {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  margin-top: 5px;
  font-size: 12px;
  color: var(--mq-text-tertiary);
}
button {
  padding: 0;
  border: 0;
  background: none;
  color: var(--mq-brand-700);
  cursor: pointer;
  text-align: left;
}
button:hover {
  text-decoration: underline;
}
</style>
