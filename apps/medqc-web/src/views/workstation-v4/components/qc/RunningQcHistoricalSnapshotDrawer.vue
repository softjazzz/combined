<template>
  <Drawer
    :open="open"
    placement="right"
    width="min(780px, 100vw)"
    destroy-on-close
    @close="emit('close')"
  >
    <template #title>
      <div
        v-if="record"
        class="running-qc-patient-head"
      >
        <span>
          {{ mode === 'record' ? '历史质控日病历快照' : '历史质控日结果快照' }} ·
          {{ record.patient_name || record.visit_id }}
        </span>
        <span class="mq-mono">（{{ record.inpat_no || record.visit_id }}）</span>
        <span
          v-if="qcDate"
          class="running-qc-pill running-qc-pill--info"
        >
          {{ qcDate }} · 只读
        </span>
      </div>
    </template>

    <div
      class="running-qc-tracking"
      data-testid="running-qc-historical-snapshot-drawer"
    >
      <Alert
        v-if="loadError"
        type="error"
        :message="loadError"
        show-icon
        data-testid="running-qc-historical-snapshot-error"
      />

      <Spin
        :spinning="loading || documentsLoading"
        :tip="mode === 'record' ? '正在读取当日冻结病历原文快照…' : '正在读取当日质控冻结快照…'"
      >
        <template v-if="snapshot">
          <!-- 历史病历快照视图 -->
          <template v-if="mode === 'record'">
            <div
              v-if="snapshot.has_document_snapshot && record"
              class="running-qc-cell-stack"
              data-testid="running-qc-historical-record-ready"
            >
              <div class="running-qc-banner running-qc-banner--info">
                <span class="running-qc-banner__badge">
                  历史病历原文快照 · {{ snapshotDocuments?.qc_date || snapshot.qc_date }} · 只读
                </span>
                <span class="running-qc-banner__body">
                  仅展示截至
                  {{
                    formatRunningQcTimestamp(
                      snapshotDocuments?.evaluation_cutoff || snapshot.evaluation_cutoff,
                    )
                  }}
                  冻结保存的当日病历原文
                  <template v-if="snapshotDocuments?.job_id || snapshot.job_id">
                    （批次 <span class="mq-mono">{{ snapshotDocuments?.job_id || snapshot.job_id }}</span>）
                  </template>
                  <template v-if="snapshotDocuments?.captured_at || snapshot.document_snapshot_captured_at">
                    · 采集于
                    {{
                      formatRunningQcTimestamp(
                        snapshotDocuments?.captured_at || snapshot.document_snapshot_captured_at,
                      )
                    }}
                  </template>
                  ，不会混用当前最新病历。
                </span>
                <button
                  type="button"
                  class="mq-btn"
                  style="margin-inline-start: auto"
                  data-testid="running-qc-open-current-record-explicit"
                  @click="emit('open-current-record')"
                >
                  查看当前最新病历（非 {{ snapshot.qc_date }} 快照）
                </button>
              </div>

              <Alert
                v-if="documentsError"
                type="error"
                :message="documentsError"
                show-icon
                data-testid="running-qc-historical-documents-error"
              />

              <div
                v-else-if="snapshotDocuments && snapshotDocuments.snapshot_available && snapshotDocuments.documents.length > 0"
                class="running-qc-snapshot-doc-list"
                data-testid="running-qc-historical-document-list"
              >
                <article
                  v-for="(doc, idx) in snapshotDocuments.documents"
                  :key="doc.document_id || `${doc.document_type || 'doc'}-${idx}`"
                  class="running-qc-snapshot-doc-card"
                  data-testid="running-qc-historical-document-card"
                >
                  <header class="running-qc-snapshot-doc-card__head">
                    <div class="running-qc-snapshot-doc-card__title-group">
                      <h4 class="running-qc-snapshot-doc-card__title">
                        {{ doc.title || doc.document_type || '历史病历文书' }}
                      </h4>
                      <span
                        v-if="doc.document_type && doc.document_type !== doc.title"
                        class="running-qc-pill"
                      >
                        {{ doc.document_type }}
                      </span>
                    </div>
                    <span class="running-qc-snapshot-doc-card__time">
                      记录时间：{{ formatSnapshotDocTime(doc.record_time) }}
                    </span>
                  </header>
                  <pre
                    class="running-qc-snapshot-doc-card__content"
                    data-testid="running-qc-historical-document-content"
                  >{{ doc.content || '（该文书正文为空）' }}</pre>
                </article>
              </div>

              <div
                v-else-if="!documentsLoading && snapshotDocuments"
                class="running-qc-banner running-qc-banner--warning"
                role="alert"
                data-testid="running-qc-historical-documents-empty"
              >
                <span class="running-qc-banner__badge">原文快照为空</span>
                <span class="running-qc-banner__body">
                  {{
                    snapshotDocuments.document_snapshot_notice ||
                      `所选质控日（${snapshot.qc_date}）历史病历原文快照暂无可读文书，已禁止自动切换当前最新病历。`
                  }}
                </span>
              </div>

              <div style="display: flex; flex-wrap: wrap; gap: var(--mq-space-2)">
                <button
                  v-if="snapshot.snapshot_available"
                  type="button"
                  class="mq-btn"
                  data-testid="running-qc-switch-to-historical-result"
                  @click="emit('switch-mode', 'result')"
                >
                  查看当日质控结果快照
                </button>
              </div>
            </div>
            <div
              v-else
              class="running-qc-cell-stack"
              data-testid="running-qc-historical-record-unavailable"
            >
              <div
                class="running-qc-banner running-qc-banner--warning"
                role="alert"
              >
                <span class="running-qc-banner__badge">当日快照不可回看</span>
                <span class="running-qc-banner__body">
                  {{
                    snapshot.document_snapshot_notice ||
                      `所选质控日（${snapshot.qc_date}）未保存当日病历原文快照，已禁止静默展示当前最新病历。`
                  }}
                </span>
              </div>

              <div class="mq-soft running-qc-modal-summary">
                <p style="margin: 0; color: var(--mq-ink-2); font-size: var(--mq-font-13)">
                  当前正在回看历史质控日 <strong>{{ snapshot.qc_date }}</strong>
                  <template v-if="snapshot.job_id">
                    （批次 <span class="mq-mono">{{ snapshot.job_id }}</span>）
                  </template>
                  。系统不会自动加载当前最新病历，以免与当日质控结论混淆。
                </p>
                <div style="display: flex; flex-wrap: wrap; gap: var(--mq-space-2); margin-top: var(--mq-space-3)">
                  <button
                    type="button"
                    class="mq-btn mq-btn--primary"
                    data-testid="running-qc-open-current-record-explicit"
                    @click="emit('open-current-record')"
                  >
                    查看当前最新病历（非 {{ snapshot.qc_date }} 快照）
                  </button>
                  <button
                    v-if="snapshot.snapshot_available"
                    type="button"
                    class="mq-btn"
                    data-testid="running-qc-switch-to-historical-result"
                    @click="emit('switch-mode', 'result')"
                  >
                    查看当日质控结果快照
                  </button>
                </div>
              </div>
            </div>
          </template>

          <!-- 历史质控结果快照视图 -->
          <template v-else>
            <div
              v-if="!snapshot.snapshot_available"
              class="running-qc-cell-stack"
              data-testid="running-qc-historical-result-unavailable"
            >
              <div
                class="running-qc-banner running-qc-banner--warning"
                role="alert"
              >
                <span class="running-qc-banner__badge">当日快照不可回看</span>
                <span class="running-qc-banner__body">
                  {{
                    snapshot.snapshot_notice ||
                      `所选质控日（${snapshot.qc_date}）缺少可回看的冻结快照，已禁止展示其他日期或最新结果。`
                  }}
                </span>
              </div>

              <div class="mq-soft running-qc-modal-summary">
                <p style="margin: 0; color: var(--mq-ink-2); font-size: var(--mq-font-13)">
                  如确需对照最新质控结果或当前最新病历，请通过下方独立入口主动前往，系统不会将其充当
                  <strong>{{ snapshot.qc_date }}</strong> 的历史结论。
                </p>
                <div style="display: flex; flex-wrap: wrap; gap: var(--mq-space-2); margin-top: var(--mq-space-3)">
                  <button
                    v-if="snapshot.has_document_snapshot"
                    type="button"
                    class="mq-btn mq-btn--primary"
                    data-testid="running-qc-switch-to-historical-record"
                    @click="emit('switch-mode', 'record')"
                  >
                    查看当日病历原文快照
                  </button>
                  <button
                    type="button"
                    class="mq-btn"
                    data-testid="running-qc-open-latest-result-explicit"
                    @click="emit('open-latest-result')"
                  >
                    查看当前最新质控结果（非 {{ snapshot.qc_date }} 快照）
                  </button>
                  <button
                    type="button"
                    class="mq-btn"
                    data-testid="running-qc-open-current-record-explicit"
                    @click="emit('open-current-record')"
                  >
                    查看当前最新病历（非 {{ snapshot.qc_date }} 快照）
                  </button>
                </div>
              </div>
            </div>

            <div
              v-else
              class="running-qc-cell-stack"
              data-testid="running-qc-historical-result-ready"
            >
              <div class="running-qc-banner running-qc-banner--info">
                <span class="running-qc-banner__badge">历史质控日快照 · {{ snapshot.qc_date }}</span>
                <span class="running-qc-banner__body">
                  仅展示截至 {{ formatRunningQcTimestamp(snapshot.evaluation_cutoff) }} 的当日冻结质控结果
                  <template v-if="snapshot.job_id">
                    （批次 <span class="mq-mono">{{ snapshot.job_id }}</span>）
                  </template>
                  ，不含 {{ snapshot.qc_date }} 之后的新增或变化。
                </span>
              </div>

              <div
                v-if="snapshot.snapshot_notice"
                class="running-qc-banner running-qc-banner--warning"
                role="alert"
                data-testid="running-qc-historical-degraded-notice"
              >
                <span class="running-qc-banner__badge">
                  {{ snapshot.result_degraded ? '已降级展示冻结日报事实' : '快照说明' }}
                </span>
                <span class="running-qc-banner__body">{{ snapshot.snapshot_notice }}</span>
              </div>

              <div
                v-if="effectiveVisibilityNotice"
                class="running-qc-banner running-qc-banner--warning"
                role="status"
                data-testid="running-qc-historical-visibility-notice"
              >
                <span class="running-qc-banner__badge">角色可见范围说明</span>
                <span class="running-qc-banner__body">{{ effectiveVisibilityNotice }}</span>
              </div>

              <div class="mq-soft running-qc-tracking__summary">
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">当日确定问题</span>
                  <strong class="running-qc-tracking__stat-value">{{ snapshot.summary.current_issue_count }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">当日新增</span>
                  <strong class="running-qc-tracking__stat-value">{{ snapshot.summary.new_issue_count }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">当日持续</span>
                  <strong class="running-qc-tracking__stat-value">{{ snapshot.summary.persisting_issue_count }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">当日已整改</span>
                  <strong class="running-qc-tracking__stat-value">{{ snapshot.summary.rectified_issue_count }}</strong>
                </div>
                <div
                  v-if="!confirmedResultsOnly"
                  class="running-qc-tracking__stat"
                >
                  <span class="running-qc-tracking__stat-label">暂无法复核</span>
                  <strong class="running-qc-tracking__stat-value">{{ snapshot.summary.unverifiable_issue_count }}</strong>
                </div>
              </div>

              <div
                v-if="snapshot.items.length > 0"
                class="running-qc-tracking__list"
              >
                <article
                  v-for="item in snapshot.items"
                  :key="`${item.rule_id}-${item.business_status_code || item.status || ''}`"
                  class="running-qc-track-card"
                  data-testid="running-qc-historical-rule-item"
                >
                  <div class="running-qc-track-card__head">
                    <div class="running-qc-track-card__title">
                      <span class="mq-mono">{{ item.rule_id }}</span>
                      <span>{{ item.rule_name || item.rule_id }}</span>
                    </div>
                    <div class="running-qc-issue-summary">
                      <span
                        class="running-qc-pill"
                        :class="ruleOutcomeClass(item.business_status_code, item.status)"
                      >
                        {{ ruleOutcomeLabel(item.business_status_code, item.status) }}
                      </span>
                    </div>
                  </div>
                  <p
                    v-if="item.summary_text || item.evidence_excerpt"
                    class="running-qc-track-card__summary"
                  >
                    {{ item.summary_text || item.evidence_excerpt }}
                  </p>
                  <div class="running-qc-track-card__meta">
                    <span v-if="item.source_document">来源文书：{{ item.source_document }}</span>
                    <span v-if="item.first_seen_date">首次发现：{{ item.first_seen_date }}</span>
                  </div>
                </article>
              </div>
              <div
                v-else
                class="mq-soft running-qc-modal-summary"
                data-testid="running-qc-historical-items-empty"
              >
                <p style="margin: 0; color: var(--mq-ink-2); font-size: var(--mq-font-13)">
                  {{
                    effectiveVisibilityNotice
                      ? '当前视角当日暂无可见的已确认问题项（仅展示 S02），请勿据此推定全部医学合规。'
                      : `所选质控日（${snapshot.qc_date}）冻结快照暂无可展示的规则明细条目。`
                  }}
                </p>
              </div>

              <div
                v-if="!snapshot.has_document_snapshot"
                class="running-qc-banner running-qc-banner--warning"
              >
                <span class="running-qc-banner__badge">原文快照提示</span>
                <span class="running-qc-banner__body">
                  {{
                    snapshot.document_snapshot_notice ||
                      `所选质控日（${snapshot.qc_date}）未保存当日病历原文快照。`
                  }}
                </span>
              </div>

              <div style="display: flex; flex-wrap: wrap; gap: var(--mq-space-2)">
                <button
                  v-if="snapshot.has_document_snapshot"
                  type="button"
                  class="mq-btn mq-btn--primary"
                  data-testid="running-qc-switch-to-historical-record"
                  @click="emit('switch-mode', 'record')"
                >
                  查看当日病历原文快照
                </button>
                <button
                  type="button"
                  class="mq-btn"
                  data-testid="running-qc-open-latest-result-explicit"
                  @click="emit('open-latest-result')"
                >
                  查看当前最新质控结果（非 {{ snapshot.qc_date }} 快照）
                </button>
                <button
                  type="button"
                  class="mq-btn"
                  data-testid="running-qc-open-current-record-explicit"
                  @click="emit('open-current-record')"
                >
                  查看当前最新病历（非 {{ snapshot.qc_date }} 快照）
                </button>
              </div>
            </div>
          </template>
        </template>
      </Spin>
    </div>
  </Drawer>
</template>

<script setup lang="ts">
import { Alert, Drawer, Spin } from 'ant-design-vue'
import { computed, ref, watch } from 'vue'
import {
  fetchRunningRecordSnapshotDocuments,
  fetchRunningRecordSnapshotResult,
  formatRunningQcTimestamp,
  type RunningRecordItem,
  type RunningRecordSnapshotDocumentsResponse,
  type RunningRecordSnapshotResultResponse,
} from '@/services/running-qc-service'

const props = withDefaults(
  defineProps<{
    open: boolean
    mode: 'result' | 'record'
    record: RunningRecordItem | null
    qcDate?: string | null
    jobId?: string | null
    sourceId?: string
    confirmedResultsOnly?: boolean
  }>(),
  {
    qcDate: null,
    jobId: null,
    sourceId: '',
    confirmedResultsOnly: false,
  },
)

const emit = defineEmits<{
  close: []
  'switch-mode': [mode: 'result' | 'record']
  'open-batch-snapshot': [payload: RunningRecordSnapshotResultResponse]
  'open-latest-result': []
  'open-current-record': []
}>()

const loading = ref(false)
const loadError = ref('')
const snapshot = ref<RunningRecordSnapshotResultResponse | null>(null)
const documentsLoading = ref(false)
const documentsError = ref('')
const snapshotDocuments = ref<RunningRecordSnapshotDocumentsResponse | null>(null)
let abortController: AbortController | undefined
let loadSeq = 0

const effectiveVisibilityNotice = computed(() => {
  const serverNotice = String(snapshot.value?.visibility_notice || '').trim()
  if (serverNotice) return serverNotice
  if (props.confirmedResultsOnly && (snapshot.value?.items?.length ?? 0) === 0) {
    return '当前视角仅展示已确认问题（S02），无可见项不代表全部医学合规。'
  }
  return ''
})

function formatSnapshotDocTime(value?: string | null): string {
  const raw = String(value || '').trim()
  if (!raw) return '—'
  const formatted = formatRunningQcTimestamp(raw)
  return formatted === '—' ? raw : formatted
}

function resolveSnapshotErrorMessage(
  status: number | undefined,
  serverMessage: string | undefined,
  fallback: string,
): string {
  const msg = String(serverMessage || '').trim()
  if (status === 422) {
    return msg || '所选批次与质控日期不匹配，已拒绝读取历史快照（HTTP 422）。'
  }
  if (status === 503) {
    return msg || '历史快照存储读取异常，请稍后重试（HTTP 503）。'
  }
  return msg || fallback
}

function ruleOutcomeLabel(code?: string, status?: string): string {
  const c = String(code || '').trim().toUpperCase()
  if (c === 'S01') return '符合要求'
  if (c === 'S02') return '确定问题'
  if (c === 'S03') return '不适用'
  if (c === 'S04') return '资料待核'
  if (c === 'S05') return '待人工复核'
  if (c === 'S06') return '未到评价时点'
  if (c === 'S07') return '执行异常'
  const st = String(status || '').trim().toLowerCase()
  if (st === 'compliant') return '符合要求'
  if (st === 'non_compliant') return '确定问题'
  if (st === 'not_applicable') return '不适用'
  if (st === 'data_gap') return '资料待核'
  return c || st || '已冻结'
}

function ruleOutcomeClass(code?: string, status?: string): string {
  const c = String(code || '').trim().toUpperCase()
  const st = String(status || '').trim().toLowerCase()
  if (c === 'S02' || st === 'non_compliant') return 'running-qc-pill--danger'
  if (c === 'S01' || st === 'compliant') return 'running-qc-pill--success'
  if (c === 'S04' || c === 'S05' || c === 'S07' || st === 'data_gap' || st === 'technical_error') {
    return 'running-qc-pill--warning'
  }
  return ''
}

async function loadSnapshotDocuments(seq: number, controller: AbortController) {
  if (!props.record || !props.qcDate) return
  documentsLoading.value = true
  documentsError.value = ''
  snapshotDocuments.value = null
  try {
    // 严格按服务端权威 qc_date 请求历史病历原文快照，绝不盲传可能错配的 job_id，绝不回退 source_view=current
    const docRes = await fetchRunningRecordSnapshotDocuments(
      {
        visit_id: props.record.visit_id,
        institute_id: props.record.institute_id,
        patient_id: props.record.patient_id,
        source_id: props.record.source_id || props.sourceId || undefined,
        qc_date: props.qcDate,
      },
      { signal: controller.signal },
    )
    if (seq !== loadSeq || docRes.aborted) return
    if (!docRes.success || !docRes.data) {
      documentsError.value = resolveSnapshotErrorMessage(
        docRes.status,
        docRes.message,
        '读取当日历史病历原文快照失败',
      )
      return
    }
    snapshotDocuments.value = docRes.data
  } finally {
    if (seq === loadSeq) {
      documentsLoading.value = false
    }
  }
}

async function loadSnapshot() {
  const seq = ++loadSeq
  abortController?.abort()
  snapshot.value = null
  loadError.value = ''
  snapshotDocuments.value = null
  documentsError.value = ''
  documentsLoading.value = false
  if (!props.open || !props.record || !props.qcDate) return
  const controller = new AbortController()
  abortController = controller
  loading.value = true
  try {
    // 历史快照请求仅传服务端权威日期，不盲传可能错配的 job_id
    const res = await fetchRunningRecordSnapshotResult(
      {
        visit_id: props.record.visit_id,
        institute_id: props.record.institute_id,
        patient_id: props.record.patient_id,
        source_id: props.record.source_id || props.sourceId || undefined,
        qc_date: props.qcDate,
      },
      { signal: controller.signal },
    )
    if (seq !== loadSeq || res.aborted) return
    if (!res.success || !res.data) {
      loadError.value = resolveSnapshotErrorMessage(
        res.status,
        res.message,
        '读取当日历史快照失败',
      )
      return
    }
    if (res.data.snapshot_mode === 'read_error') {
      loadError.value =
        res.data.snapshot_notice ||
        res.data.document_snapshot_notice ||
        '历史快照读取异常，请稍后重试。'
      return
    }
    const hasRestrictedEmptyNotice =
      Boolean(res.data.visibility_notice) && (res.data.items?.length ?? 0) === 0
    if (
      props.mode === 'result' &&
      res.data.snapshot_available &&
      res.data.snapshot_mode === 'batch_job_saved' &&
      res.data.result_payload &&
      !hasRestrictedEmptyNotice
    ) {
      emit('open-batch-snapshot', res.data)
      return
    }
    snapshot.value = res.data
    if (props.mode === 'record' && res.data.has_document_snapshot) {
      loading.value = false
      await loadSnapshotDocuments(seq, controller)
    }
  } finally {
    if (seq === loadSeq) {
      loading.value = false
    }
  }
}

watch(
  () => [props.open, props.record?.visit_id, props.record?.patient_id, props.qcDate, props.mode] as const,
  () => {
    if (props.open) {
      void loadSnapshot()
    } else {
      abortController?.abort()
    }
  },
  { immediate: true },
)
</script>

<style scoped src="../../styles/running-qc-workbench.css"></style>
