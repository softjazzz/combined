<template>
  <a-drawer
    :open="Boolean(jobId)"
    title="同步任务详情"
    width="min(720px, 100vw)"
    @close="emit('close')"
  >
    <a-alert
      v-if="error"
      type="error"
      :message="error"
      show-icon
    />
    <a-button
      :loading="loading"
      @click="load"
    >
      刷新详情
    </a-button>
    <template v-if="job && presented">
      <p class="sync-detail-id mq-mono">
        任务 {{ job.job_id }}
      </p>
      <p>日期 {{ job.request?.start_date || '未返回' }} 至 {{ job.request?.end_date || '未返回' }} · 计划版本 {{ job.request?.plan_version ?? '未返回' }}</p>
      <dl
        class="sync-detail-dimensions"
        data-testid="sync-detail-dimensions"
      >
        <div class="sync-detail-dimension">
          <dt>同步任务执行状态</dt>
          <dd>
            <span
              :class="statusPillClass(presented.execution.tone)"
              data-testid="sync-detail-execution-status"
            >{{ presented.execution.label }}</span>
            <span class="sync-detail-meta">{{ presented.execution.unitSummaryText }}</span>
            <span
              v-if="presented.execution.progressText"
              class="sync-detail-meta"
            >{{ presented.execution.progressText }}</span>
          </dd>
        </div>
        <div class="sync-detail-dimension">
          <dt>数据完整性状态</dt>
          <dd>
            <span
              :class="statusPillClass(presented.completeness.tone)"
              data-testid="sync-detail-completeness-status"
            >{{ presented.completeness.label }}</span>
            <span class="sync-detail-meta">{{ presented.completeness.detail }}</span>
          </dd>
        </div>
        <div class="sync-detail-dimension">
          <dt>病历质控状态</dt>
          <dd>
            <span
              :class="statusPillClass(presented.qc.tone)"
              data-testid="sync-detail-qc-status"
            >{{ presented.qc.label }}</span>
            <span class="sync-detail-meta">{{ presented.qc.detail }}</span>
          </dd>
        </div>
      </dl>
      <p class="mq-card__desc sync-detail-note">
        {{ presented.unifiedNote }}
      </p>
      <p
        v-if="presented.zeroRowsNote"
        class="sync-detail-zero-note"
      >
        {{ presented.zeroRowsNote }}
      </p>
      <a-empty
        v-if="!job.units?.length"
        description="服务未返回日期单元"
      />
      <ul
        v-else
        class="sync-units"
      >
        <li
          v-for="(unit, index) in job.units"
          :key="unit.unit_id || index"
        >
          <div class="sync-unit-head">
            <strong>{{ unit.source_date || '日期未返回' }} · {{ unit.interface_name || '来源未返回' }}</strong>
            <span :class="statusPillClass(unitStatus(unit.status).tone)">{{ unitStatus(unit.status).label }}</span>
          </div>
          <p>{{ phaseLabel(unit.phase) }} · 尝试 {{ unit.execution_attempts ?? '未返回' }} 次</p>
          <p
            v-if="unit.error?.code"
            class="sync-unit-error"
          >
            失败原因 {{ unit.error.code }} · {{ unit.error.location || '位置未返回' }}
          </p>
          <p v-if="unit.result?.counts">
            {{ Object.entries(unit.result.counts).map(([k, v]) => `${k}: ${v}`).join(' · ') }}
          </p>
          <p v-if="unit.phase === 'publish'">
            待发布行数：{{ unit.result?.selected ?? '未返回' }}；实际写入行数：{{ unit.result?.written ?? '未返回' }}
          </p>
        </li>
      </ul>
      <a-button
        v-if="canRetry && ['failed', 'recovery_required'].includes(job.status)"
        :disabled="loading"
        @click="emit('retry', job)"
      >
        重试未完成单元
      </a-button>
    </template>
  </a-drawer>
</template>
<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { dataPipelinesApi, type IndependentSyncJob } from '@/api/dataPipelines'
import {
  presentIndependentSyncJob,
  resolveSyncUnitStatus,
  statusPillClass,
} from './syncStatusPresentation'
const props = defineProps<{ jobId: string | null; canRetry: boolean }>()
const emit = defineEmits<{ close: []; retry: [job: IndependentSyncJob] }>()
function unitStatus(value?: string) {
  return resolveSyncUnitStatus(value)
}
function phaseLabel(value?: string) {
  return value === 'extract' ? '抽取' : value === 'publish' ? '发布' : value || '阶段未返回'
}
const job = ref<IndependentSyncJob | null>(null), loading = ref(false), error = ref('')
const presented = computed(() => (job.value ? presentIndependentSyncJob(job.value) : null))
let epoch = 0
async function load() {
  const id = props.jobId, ticket = ++epoch
  if (!id) return
  loading.value = true
  error.value = ''
  try {
    const value = await dataPipelinesApi.detail(id)
    if (ticket === epoch) job.value = value
  } catch {
    if (ticket === epoch) {
      job.value = null
      error.value = '详情读取失败；未保留上一次成功状态，也未重试任务，请刷新核对。'
    }
  } finally {
    if (ticket === epoch) loading.value = false
  }
}
watch(() => props.jobId, () => { epoch++; job.value = null; error.value = ''; loading.value = false; void load() }, { immediate: true })
onUnmounted(() => { epoch++ })
</script>
<style scoped src="./styles/sync-job-detail.css"></style>
