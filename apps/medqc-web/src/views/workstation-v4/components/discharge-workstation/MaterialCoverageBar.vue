<template>
  <section
    class="coverage-bar mq-inset"
    aria-label="病历材料覆盖与刷新状态"
    data-testid="material-coverage-bar"
  >
    <div class="coverage-bar__top">
      <div class="coverage-bar__context">
        <span
          v-if="mode"
          class="mq-status mq-status--info"
          data-testid="coverage-mode-tag"
        >
          {{ mode === 'replay' ? '已出院回放' : '在院拟出院' }}
        </span>
        <span class="context-item">{{ department || '科室未提供' }}</span>
        <span class="context-item">入院 {{ admission || '未取得' }}</span>
        <span class="context-item">
          出院 {{ discharge || '尚未登记' }}
          <template v-if="dischargeSource">({{ dischargeSource }})</template>
        </span>
        <span
          v-if="coverage?.refreshed_at"
          class="context-time"
          data-testid="coverage-refreshed-at"
        >
          最近查询 {{ coverage.refreshed_at }}（仅供参考，不代表院内实时齐全）
        </span>
      </div>

      <div class="coverage-bar__actions">
        <Button
          size="small"
          :loading="loading"
          :disabled="!canRefresh || loading"
          data-testid="refresh-cdm-btn"
          @click="emit('refresh-cdm')"
        >
          重新读取现有资料
        </Button>
        <Button
          size="small"
          :disabled="loading"
          data-testid="his-live-sync-btn"
          @click="handleHisSyncClick"
        >
          从院内系统更新（待现场验证）
        </Button>
      </div>
    </div>

    <div
      v-if="hisSimNotice"
      class="coverage-banner coverage-banner--info"
      role="status"
      data-testid="his-sync-sim-notice"
    >
      <span>{{ hisSimNotice }}</span>
      <button
        type="button"
        class="banner-close"
        @click="hisSimNotice = ''"
      >
        知道了
      </button>
    </div>

    <div
      v-if="diffNotice"
      class="coverage-banner coverage-banner--warn"
      role="status"
      data-testid="material-diff-banner"
    >
      <span>{{ diffNotice }}</span>
      <button
        type="button"
        class="banner-close"
        data-testid="dismiss-diff-btn"
        @click="emit('dismiss-diff')"
      >
        关闭提醒
      </button>
    </div>

    <details
      v-if="coverage?.sources?.length"
      class="coverage-details"
      :open="hasWarningSource"
      data-testid="coverage-sources-fold"
    >
      <summary class="coverage-details__summary">
        <span>分来源材料覆盖核查（{{ coverage.sources.length }} 类）</span>
        <span class="coverage-summary-pills">
          <span
            v-for="src in coverage.sources"
            :key="src.source_key"
            :class="['mq-status', statusClass(src.status)]"
            :data-source-key="src.source_key"
            :data-source-status="src.status"
          >
            {{ src.label }} · {{ src.status_label || defaultStatusLabel(src.status) }}
          </span>
        </span>
      </summary>

      <div class="coverage-grid">
        <div
          v-for="src in coverage.sources"
          :key="src.source_key"
          class="coverage-cell mq-soft"
          :data-testid="`coverage-source-${src.source_key}`"
        >
          <div class="coverage-cell__head">
            <strong>{{ src.label }}</strong>
            <span :class="['mq-status', statusClass(src.status)]">
              {{ src.status_label || defaultStatusLabel(src.status) }}
            </span>
          </div>
          <div class="coverage-cell__meta">
            <span v-if="typeof src.count === 'number'">共 {{ src.count }} 条</span>
            <span v-if="src.latest_time">最新 {{ src.latest_time }}</span>
          </div>
          <p
            v-if="src.basis"
            class="coverage-cell__basis"
          >
            {{ src.basis }}
          </p>
        </div>
      </div>

      <p
        v-if="coverage.inpatient_mode_notice"
        class="coverage-note"
        data-testid="coverage-inpatient-notice"
      >
        {{ coverage.inpatient_mode_notice }}
      </p>
      <div
        v-if="coverage.summary_warnings?.length"
        class="coverage-warnings"
        data-testid="coverage-summary-warnings"
      >
        <p
          v-for="warn in coverage.summary_warnings"
          :key="warn"
        >
          {{ warn }}
        </p>
      </div>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from 'ant-design-vue'
import type { MaterialCoverage, MaterialSourceStatus } from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    coverage?: MaterialCoverage | null
    mode?: 'inpatient' | 'replay'
    department?: string
    admission?: string
    discharge?: string
    dischargeSource?: string
    loading?: boolean
    diffNotice?: string
    canRefresh?: boolean
  }>(),
  {
    coverage: null,
    mode: undefined,
    department: '',
    admission: '',
    discharge: '',
    dischargeSource: '',
    loading: false,
    diffNotice: '',
    canRefresh: true,
  },
)

const emit = defineEmits<{
  'refresh-cdm': []
  'trigger-his-sync': []
  'dismiss-diff': []
}>()

const hisSimNotice = ref('')

const hasWarningSource = computed(() =>
  Boolean(
    props.coverage?.sources?.some(
      (s) =>
        s.status === 'query_failed' ||
        s.status === 'unauthorized' ||
        s.status === 'pending_report' ||
        s.status === 'unknown_coverage',
    ),
  ),
)

const STATUS_META: Record<MaterialSourceStatus, { cls: string; label: string }> = {
  available: { cls: 'mq-status--success', label: '已获取' },
  empty_confirmed: { cls: 'mq-status--info', label: '确认无记录' },
  pending_report: { cls: 'mq-status--warning', label: '已送检待回报' },
  unknown_coverage: { cls: 'mq-status--warning', label: '覆盖未知' },
  not_integrated: { cls: '', label: '未接入' },
  query_failed: { cls: 'mq-status--danger', label: '查询失败' },
  unauthorized: { cls: 'mq-status--danger', label: '无访问权限' },
}

function statusClass(status: MaterialSourceStatus) {
  return STATUS_META[status]?.cls ?? ''
}

function defaultStatusLabel(status: MaterialSourceStatus) {
  return STATUS_META[status]?.label ?? status
}

function handleHisSyncClick() {
  hisSimNotice.value =
    props.coverage?.his_live_sync?.label ||
    '从院内系统更新（待现场同步验证，当前仅模拟状态）：尚未接通院内实时同步接口，请以「重新读取现有资料」结果并结合 HIS 原系统核实。'
  emit('trigger-his-sync')
}
</script>

<style scoped>
.coverage-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
  max-width: 100%;
  min-width: 0;
  box-sizing: border-box;
  padding: 10px 14px;
  border-radius: 12px;
  border: 1px solid var(--mq-border);
  background: var(--mq-bg-surface);
  flex-shrink: 0;
}
.coverage-bar__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  min-width: 0;
}
.coverage-bar__context {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  min-width: 0;
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
}
.context-item {
  white-space: nowrap;
}
.context-time {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}
.coverage-bar__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  max-width: 100%;
  min-width: 0;
}
.coverage-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 10px;
  border-radius: 8px;
  font-size: var(--mq-font-12);
}
.coverage-banner--info {
  background: var(--mq-info-bg);
  border: 1px solid var(--mq-info-border);
  color: var(--mq-info-text);
}
.coverage-banner--warn {
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
}
.banner-close {
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  font-size: var(--mq-font-12);
  text-decoration: underline;
  white-space: nowrap;
}
.coverage-details {
  border-top: 1px solid var(--mq-border);
  padding-top: 6px;
}
.coverage-details__summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 10px;
  cursor: pointer;
  list-style: none;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}
.coverage-details__summary::-webkit-details-marker {
  display: none;
}
.coverage-summary-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.coverage-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 8px;
  margin-top: 8px;
}
.coverage-cell {
  padding: 8px 10px;
  border-radius: 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.coverage-cell__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: var(--mq-font-12);
}
.coverage-cell__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 11px;
  color: var(--mq-text-tertiary);
  font-family: var(--mq-font-mono);
}
.coverage-cell__basis {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
  line-height: 1.45;
}
.coverage-note {
  margin: 8px 0 0;
  font-size: var(--mq-font-12);
  color: var(--mq-info-text);
}
.coverage-warnings {
  margin-top: 6px;
  padding: 6px 10px;
  border-radius: 8px;
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
}
.coverage-warnings p {
  margin: 2px 0;
}
</style>
