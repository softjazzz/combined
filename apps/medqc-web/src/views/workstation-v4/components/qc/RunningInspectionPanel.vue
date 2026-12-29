<template>
  <section
    class="inspection"
    aria-label="运行质控预检"
  >
    <div
      class="inspection-head"
      role="status"
    >
      <strong>在院核验</strong>
      <span
        v-if="error"
        class="mq-status mq-status--warning"
      >{{ error }}</span>
      <span
        v-else-if="inspection"
        class="mq-status"
        :class="inspection.formal ? 'mq-status--success' : 'mq-status--info'"
      >
        {{ messages[inspection.status] }}
      </span>
      <span v-else>{{ busy ? '正在核验所选住院记录…' : '核对住院状态和当前可检查的项目' }}</span>
      <button
        type="button"
        class="mq-btn"
        :disabled="busy"
        @click="inspect()"
      >
        {{ inspection || error ? '重新核验' : '核验所选' }}
      </button>
    </div>
    <template v-if="inspection?.checks.length">
      <div class="inspection-head">
        <span>资料截至 {{ localTime(inspection.as_of) }} · 仅供试评，不计入正式评分</span>
        <button
          v-if="inspection.status === 'HIGH' && inspection.as_of && readyCount"
          type="button"
          class="mq-btn mq-btn--primary"
          :disabled="busy"
          @click="inspect(inspection.as_of)"
        >
          {{ busy ? '正在试评…' : `试评 ${readyCount} 项` }}
        </button>
      </div>
      <ul>
        <li
          v-for="item in inspection.checks"
          :key="item.rule_id"
        >
          <span>{{ item.title }}</span>
          <span>{{ item.due ? '期限 ' + localTime(item.due) : '' }}</span>
          <strong :class="{ issue: item.code === 'S02' }">{{ item.label || phases[item.phase] }}</strong>
        </li>
      </ul>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { inspectRunningRecord, type RunningInspection } from '@/services/sichuan-rule-workspace-service'
import type { SelectedQcRecordRef } from './QcRunSelectedControl.vue'

const props = defineProps<{ sourceId: string; record: SelectedQcRecordRef }>()
const emit = defineEmits<{ formal: [value: boolean | null] }>()
const messages = {
  VERIFIED: '在院状态已核实，可发起正式质控',
  UNVERIFIED: '尚未核实在院状态，暂不能正式质控',
  BLOCKED: '有出院线索或状态冲突，请先核实',
  HIGH: '推定在院，仅供试评',
  POSSIBLE: '疑似在院，待核实',
  NEW: '新入院待完善，仅显示时限参考',
  LEAVING: '疑似离院，已暂停检查',
  OUT: '已出院，请到终末质控查看',
  CONFLICT: '身份或状态存在冲突，已暂停检查',
}
const phases = {
  ready: '可试评', need_document: '缺少核验依据', need_clock: '入院时刻待核实',
  need_coverage: '资料完整性待核实', not_due: '未到期', evaluated: '待核实',
}
const localTime = (s?: string) => s?.slice(0, 16).replace('T', ' ') || '时间待核实'
const inspection = ref<RunningInspection>()
const readyCount = computed(() => inspection.value?.checks.filter(item => item.phase === 'ready').length)
const error = ref('')
const busy = ref(false)
let epoch = 0
function reset() {
  epoch++
  inspection.value = undefined
  busy.value = false
  error.value = ''
  emit('formal', null)
}
watch([
  () => props.sourceId, () => props.record.institute_id,
  () => props.record.patient_id, () => props.record.visit_id,
], reset, { flush: 'sync' })
onBeforeUnmount(reset)
async function inspect(snapshot?: string) {
  if (busy.value) return
  const run = ++epoch
  busy.value = true
  error.value = ''
  emit('formal', false)
  try {
    const response = await inspectRunningRecord(props.sourceId, props.record, snapshot)
    if (run !== epoch) return
    if (!response.success || !response.data) {
      inspection.value = undefined
      error.value = response.status === 409 ? '资料已变化，请重新核验' : '暂时无法核验，请重试'
      return
    }
    inspection.value = response.data
    emit('formal', response.data.formal === true)
  } catch {
    if (run === epoch) {
      inspection.value = undefined
      error.value = '暂时无法核验，请重试'
    }
  } finally {
    if (run === epoch) busy.value = false
  }
}
</script>

<style scoped>
.inspection {
  padding: 12px 0;
  color: var(--mq-text-secondary, #475569);
  font-size: 14px;
}
.inspection-head, li {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 16px;
}
.inspection-head + .inspection-head { margin-top: 8px; }
button { margin-left: auto; }
ul { padding: 0; margin: 8px 0 0; }
li { padding: 8px 0; border-top: 1px solid var(--mq-border, #e2e8f0); }
li span:first-child { flex: 1 1 280px; }
li strong { min-width: 8em; text-align: right; }
.issue { color: var(--mq-danger, #b42318); }
</style>
