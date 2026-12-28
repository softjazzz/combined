<template>
  <section
    class="wa-dynamics"
    aria-label="患者窗口新动态"
    data-testid="wa-case-dynamics-pane"
  >
    <div
      v-if="loading"
      class="wa-empty-box"
      role="status"
      data-testid="wa-dynamics-loading"
    >
      正在读取该患者时间窗内新动态…
    </div>

    <div
      v-else-if="error"
      class="wa-banner wa-banner--danger"
      role="alert"
      data-testid="wa-dynamics-error"
    >
      <MqIcon
        name="tech_error"
        :size="16"
      />
      <span class="wa-banner__msg">{{ error }}</span>
      <button
        type="button"
        class="mq-btn wa-btn-xs"
        @click="loadDynamics()"
      >
        重试
      </button>
    </div>

    <template v-else-if="dynamics">
      <div
        v-if="dynamics.signal_status === 'unavailable'"
        class="wa-banner wa-banner--danger"
        role="alert"
        data-testid="wa-dynamics-unavailable"
      >
        <MqIcon
          name="tech_error"
          :size="16"
        />
        <span>临床数据读取失败，当前无法确认是否存在新报告、会诊或危急值，绝不视为“无异常”。</span>
      </div>

      <div
        v-else-if="dynamics.signal_status === 'partial'"
        class="wa-banner wa-banner--warning"
        role="status"
        data-testid="wa-dynamics-partial"
      >
        <MqIcon
          name="pending"
          :size="16"
        />
        <span>
          部分临床来源暂不可用（{{ missingSourceLabels.join('、') || '部分来源' }}），下方仅展示已联通来源的新动态，不可视为全部变化。
        </span>
      </div>

      <div class="wa-note-toolbar">
        <span class="wa-desc">主显临床发生/报告时间 · 同步更新时间单独标示（防迟到同步漏看）</span>
        <span class="wa-desc">当前窗口：{{ windowLabel }}</span>
      </div>

      <div
        v-if="dynamics.items.length"
        class="mq-inset"
        data-testid="wa-dynamics-list"
      >
        <article
          v-for="item in dynamics.items"
          :key="item.dynamic_id"
          class="wa-dyn-row"
          :data-testid="`wa-dyn-item-${item.dynamic_id}`"
        >
          <div>
            <div class="wa-num">
              <strong>{{ formatWardShortTime(item.clinical_time) || '时间未标' }}</strong>
            </div>
            <div
              v-if="item.sync_time"
              class="wa-desc wa-num"
            >
              {{ item.is_late_sync ? '迟到同步 ' : '同步 ' }}{{ formatWardShortTime(item.sync_time) }}
            </div>
          </div>

          <div>
            <div class="wa-dyn-tags">
              <span
                class="mq-status"
                :class="severityClass(item.severity)"
              >
                {{ item.category_label }}
              </span>
              <span
                v-if="item.is_late_sync"
                class="mq-status mq-status--warning"
                data-testid="wa-dyn-late-sync-badge"
              >
                迟到同步
              </span>
              <span
                v-if="item.is_revised"
                class="mq-status mq-status--info"
                data-testid="wa-dyn-revised-badge"
              >
                报告修订
              </span>
            </div>
            <div>{{ item.title }}</div>
            <div
              v-if="item.summary && item.summary !== item.title"
              class="wa-desc"
            >
              {{ item.summary }}
            </div>
          </div>

          <button
            v-if="item.document_id"
            type="button"
            class="mq-btn wa-btn-ghost wa-btn-xs"
            @click="$emit('open-document', { documentId: item.document_id, documentType: item.table })"
          >
            查看原文
          </button>
        </article>
      </div>

      <div
        v-else
        class="mq-soft wa-empty-box"
        data-testid="wa-dynamics-empty"
      >
        <span v-if="dynamics.signal_status === 'ok'">
          全部临床来源已核对，当前时间窗内无新增报告、会诊或危急值。
        </span>
        <span v-else>
          已联通来源在此窗口内无新增；缺失来源状态未知，不显示“无异常”。
        </span>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import {
  fetchWardCaseDynamics,
  formatWardShortTime,
  WardAssistantApiError,
  type WardCaseDynamicItem,
  type WardCaseDynamicsResponse,
  type WardCaseRef,
  type WardWindowKind,
} from '@/services/ward-assistant-service'

const props = defineProps<{
  caseRef: WardCaseRef
  windowKind: WardWindowKind
  sourceRevision?: number
}>()

defineEmits<{
  'open-document': [payload: PanoramaOpenDocumentPayload]
}>()

const loading = ref(false)
const error = ref('')
const dynamics = shallowRef<WardCaseDynamicsResponse | null>(null)

let controller: AbortController | null = null
let requestSeq = 0

const windowLabel = computed(() => {
  if (props.windowKind === '24h') return '近 24 小时'
  if (props.windowKind === '48h') return '近 48 小时'
  if (props.windowKind === 'custom') return '自定义时间窗'
  return '自上次查看'
})

const missingSourceLabels = computed(() => {
  const data = dynamics.value
  if (!data) return []
  const fromStatus = (data.source_status || [])
    .filter((s) => s.status !== 'ok')
    .map((s) => s.label || s.source)
  if (fromStatus.length) return fromStatus
  return data.unavailable_sources || []
})

function severityClass(severity: WardCaseDynamicItem['severity']): string {
  if (severity === 'danger') return 'mq-status--danger'
  if (severity === 'warning') return 'mq-status--warning'
  if (severity === 'info') return 'mq-status--info'
  return ''
}

async function loadDynamics() {
  const { institute_id, patient_id, visit_id } = props.caseRef
  if (!institute_id || !patient_id || !visit_id) return
  const seq = ++requestSeq
  controller?.abort()
  const localController = new AbortController()
  controller = localController
  loading.value = true
  error.value = ''
  dynamics.value = null
  try {
    const result = await fetchWardCaseDynamics(
      { institute_id, patient_id, visit_id },
      { window: props.windowKind, signal: localController.signal },
    )
    if (seq !== requestSeq || localController.signal.aborted) return
    dynamics.value = result
  } catch (err) {
    if (seq !== requestSeq || localController.signal.aborted) return
    error.value = err instanceof WardAssistantApiError ? err.message : '读取患者新动态失败，请稍后重试'
  } finally {
    if (seq === requestSeq) {
      loading.value = false
    }
  }
}

watch(
  () => `${props.caseRef.institute_id}||${props.caseRef.patient_id}||${props.caseRef.visit_id}||${props.windowKind}||${props.sourceRevision ?? 0}`,
  () => {
    void loadDynamics()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  requestSeq += 1
  controller?.abort()
})
</script>

<style scoped src="../../styles/ward-assistant.css"></style>
