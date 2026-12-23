<template>
  <div
    class="v2-fullscreen-shell"
    data-testid="patient-doctor-workstation-page"
  >
    <!-- 顶部 54px 患者栏 -->
    <header class="v2-patient-bar">
      <button
        type="button"
        class="v2-back-btn"
        data-testid="workstation-back-btn"
        @click="handleBack"
      >
        ← 返回
      </button>

      <div class="v2-avatar">
        {{ avatarInitial }}
      </div>

      <div class="v2-who">
        <strong>{{ displayName }}</strong>
        <span>{{ whoSummary }}</span>
      </div>

      <div class="v2-facts">
        <span v-if="admissionShort">入院 <b>{{ admissionShort }}</b></span>
        <span v-if="dischargeShort">出院 <b>{{ dischargeShort }}</b></span>
        <span v-if="stayDays > 0">住院 <b>{{ stayDays }} 天</b></span>
      </div>

      <span
        v-if="modeLabel"
        class="v2-mode-pill"
        title="未完成院内实时同步验证前须明确标注当前数据模式"
      >
        {{ modeLabel }}
      </span>

      <div class="v2-patient-bar__right">
        <button
          v-if="activeTab === 'discharge'"
          type="button"
          class="v2-top-btn"
          :disabled="dischargeStatus.refreshing"
          data-testid="fullscreen-refresh-btn"
          @click="dischargeRef?.refreshMaterialCoverage?.()"
        >
          {{ dischargeStatus.refreshing ? '读取中…' : '重新读取资料' }}
        </button>
        <template v-else-if="activeTab === 'ward-round'">
          <button
            type="button"
            class="v2-top-btn"
            data-testid="ward-round-facts-toggle"
            @click="showWardRoundFacts = !showWardRoundFacts"
          >
            {{ showWardRoundFacts ? '收起患者资料' : '患者资料' }}
          </button>
          <button
            type="button"
            class="v2-top-btn"
            :disabled="wardRoundStatus.refreshing"
            data-testid="ward-round-refresh-btn"
            @click="wardRoundRef?.reload?.()"
          >
            {{ wardRoundStatus.refreshing ? '读取中…' : '重新读取资料' }}
          </button>
        </template>
      </div>
    </header>

    <!-- 42px 多文书状态条 -->
    <WorkstationDocBar
      :active-tab="activeTab"
      :discharge-badge="dischargeStatus.badge"
      :ward-round-badge="wardRoundStatus.badge"
      :deadline="dischargeStatus.deadline"
      :document-count="documents.length"
      @select-tab="activeTab = $event"
    />

    <!-- 主内容区 -->
    <main class="v2-main-area">
      <div
        v-if="!hasValidIdentity"
        class="v2-invalid-box"
      >
        <div class="v2-invalid-card">
          <strong>缺少患者住院标识</strong>
          <p>无法确认当前病历的院区、患者与住院三键，请从患者列表重新进入。</p>
          <button
            type="button"
            class="v2-top-btn v2-top-btn--primary"
            @click="handleBack"
          >
            返回患者列表
          </button>
        </div>
      </div>

      <template v-else>
        <div
          v-show="activeTab === 'discharge'"
          class="v2-pane-fill"
        >
          <DischargeRecordPanel
            ref="dischargeRef"
            :key="caseKey"
            :identity="identity"
            :documents="documents"
            :patient-meta="patientMeta"
            auto-bootstrap
            @open-document="handleOpenDocument"
            @status-change="handleDischargeStatus"
          />
        </div>

        <div
          v-if="wardRoundMounted"
          v-show="activeTab === 'ward-round'"
          class="v2-ward-round-stage"
          data-testid="workstation-ward-round-stage"
        >
          <div
            v-if="showWardRoundFacts"
            class="v2-ward-round-rail"
          >
            <PatientFactsRail
              :department="patientMeta.department || ''"
              :coverage="wardRoundStatus.coverage"
              :loading-coverage="wardRoundStatus.refreshing"
              :can-refresh="!wardRoundStatus.refreshing"
              :lab-trends="wardRoundStatus.labTrends"
              :loading-lab-trends="wardRoundStatus.refreshing"
              :can-insert-trend="false"
              :can-review="false"
              @refresh-cdm="wardRoundRef?.reload?.()"
            />
          </div>
          <div class="v2-ward-round-main">
            <WardRoundPanel
              ref="wardRoundRef"
              :visit-id="identity.visit_id"
              :institute-id="identity.institute_id"
              :patient-id="identity.patient_id"
              embedded-in-workstation
              @open-document="handleOpenDocument"
              @status-change="handleWardRoundStatus"
            />
          </div>
        </div>

        <div
          v-if="activeTab === 'panorama'"
          class="v2-pane-scroll"
        >
          <PatientPanoramaPanel
            :visit-id="identity.visit_id"
            :institute-id="identity.institute_id"
            :patient-id="identity.patient_id"
            @open-document="handleOpenDocument"
          />
        </div>

        <div
          v-else-if="activeTab === 'documents'"
          class="v2-pane-fill v2-pane-docs"
        >
          <HospitalLoading
            v-if="docsLoading"
            label="正在读取病历文书"
            fill
          />
          <QCRecordCompareWorkbench
            v-else
            ref="workbenchRef"
            :key="caseKey"
            :provided-documents="documents"
            :visit-id="identity.visit_id"
            :institute-id="identity.institute_id"
            :patient-id="identity.patient_id"
            :admission-time="patientMeta.admission"
            :discharge-time="patientMeta.discharge"
            :issues="[]"
            :feedback-available="false"
            source-view="current"
            document-only
            hide-panorama-toggle
            fill-available-height
          />
        </div>
      </template>
    </main>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import type { EditableMedicalRecordDocument } from './customer-sample-validation/types'
import QCRecordCompareWorkbench from './semantic-rules/components/QCRecordCompareWorkbench.vue'
import DischargeRecordPanel from './components/DischargeRecordPanel.vue'
import WardRoundPanel, { type WardRoundWorkstationStatus } from './components/WardRoundPanel.vue'
import PatientPanoramaPanel from './components/PatientPanoramaPanel.vue'
import PatientFactsRail from './components/discharge-workstation/PatientFactsRail.vue'
import WorkstationDocBar, { type WorkstationDocTab } from './components/discharge-workstation/WorkstationDocBar.vue'
import type { PaperPatientMeta } from './components/discharge-workstation/DischargePaper.vue'
import type { LabTrendsResult, MaterialCoverage } from '@/services/discharge-records'

const route = useRoute()
const router = useRouter()

function queryString(key: string): string {
  const val = route.query[key]
  if (typeof val === 'string') return val.trim()
  if (Array.isArray(val) && typeof val[0] === 'string') return val[0].trim()
  return ''
}

const identity = computed(() => ({
  institute_id: queryString('institute_id'),
  patient_id: queryString('patient_id'),
  visit_id: queryString('visit_id'),
}))

const hasValidIdentity = computed(() =>
  Boolean(identity.value.institute_id && identity.value.patient_id && identity.value.visit_id),
)

const caseKey = computed(
  () => `${identity.value.institute_id}::${identity.value.patient_id}::${identity.value.visit_id}`,
)

const patientMeta = computed<PaperPatientMeta>(() => ({
  name: queryString('name') || undefined,
  sex: queryString('sex') || undefined,
  age: queryString('age') || undefined,
  visitId: identity.value.visit_id || undefined,
  department: queryString('department') || undefined,
  admission: queryString('admission') || undefined,
  discharge: queryString('discharge') || undefined,
}))

const displayName = computed(() => patientMeta.value.name || '住院患者')
const avatarInitial = computed(() => (displayName.value || '患').slice(0, 1))
const whoSummary = computed(() => {
  const ageStr = patientMeta.value.age ? `${String(patientMeta.value.age).replace(/岁$/, '')}岁` : ''
  return [
    patientMeta.value.sex,
    ageStr,
    patientMeta.value.department,
    identity.value.visit_id ? `住院号 ${identity.value.visit_id}` : '',
  ]
    .filter(Boolean)
    .join(' · ')
})

function formatShortTime(raw?: string) {
  if (!raw) return ''
  const m = raw.trim().match(/^\d{4}-(\d{2}-\d{2})[T ](\d{2}:\d{2})/)
  if (m) return `${m[1]} ${m[2]}`
  const d = raw.trim().match(/^\d{4}-(\d{2}-\d{2})/)
  return d ? d[1] : raw
}

const admissionShort = computed(() => formatShortTime(patientMeta.value.admission))
const dischargeShort = computed(() => formatShortTime(patientMeta.value.discharge))
const stayDays = computed(() => {
  const a = patientMeta.value.admission || ''
  const d = patientMeta.value.discharge || ''
  if (!a || !d) return 0
  const t1 = Date.parse(a.replace(' ', 'T'))
  const t2 = Date.parse(d.replace(' ', 'T'))
  if (!Number.isFinite(t1) || !Number.isFinite(t2) || t2 < t1) return 0
  return Math.max(1, Math.round((t2 - t1) / 86400000))
})

const initialTab = computed<WorkstationDocTab>(() => {
  const t = queryString('tab')
  if (t === 'ward-round' || t === 'panorama' || t === 'documents') return t
  return 'discharge'
})

const activeTab = ref<WorkstationDocTab>(initialTab.value)
const wardRoundMounted = ref(initialTab.value === 'ward-round')
const showWardRoundFacts = ref(true)
const documents = ref<EditableMedicalRecordDocument[]>([])
const docsLoading = ref(false)
const dischargeRef = ref<{ refreshMaterialCoverage?: () => Promise<void> } | null>(null)
const wardRoundRef = ref<{ reload?: () => Promise<void> } | null>(null)
const workbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)
const pendingDoc = ref<PanoramaOpenDocumentPayload | null>(null)

const wardRoundStatus = reactive<{
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  refreshing: boolean
  coverage: MaterialCoverage | null
  labTrends: LabTrendsResult | null
}>({
  badge: null,
  refreshing: false,
  coverage: null,
  labTrends: null,
})

function handleWardRoundStatus(payload: WardRoundWorkstationStatus) {
  wardRoundStatus.badge = payload.badge
  wardRoundStatus.refreshing = payload.refreshing
  wardRoundStatus.coverage = payload.coverage
  wardRoundStatus.labTrends = payload.labTrends
}

watch(activeTab, (tab) => {
  if (tab === 'ward-round') wardRoundMounted.value = true
})

const dischargeStatus = reactive<{
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  deadline: string
  mode?: 'inpatient' | 'replay'
  refreshing: boolean
}>({
  badge: null,
  deadline: '',
  mode: undefined,
  refreshing: false,
})

const modeLabel = computed(() => {
  if (dischargeStatus.mode === 'replay') return '已同步病例 · 回放模式'
  if (dischargeStatus.mode === 'inpatient') return '在院拟出院'
  return ''
})

function handleDischargeStatus(payload: {
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  deadline: string
  mode?: 'inpatient' | 'replay'
  refreshing: boolean
}) {
  dischargeStatus.badge = payload.badge
  dischargeStatus.deadline = payload.deadline
  dischargeStatus.mode = payload.mode
  dischargeStatus.refreshing = payload.refreshing
}

async function handleOpenDocument(payload: PanoramaOpenDocumentPayload) {
  pendingDoc.value = payload
  activeTab.value = 'documents'
  await nextTick()
  if (!docsLoading.value && workbenchRef.value?.focusDocumentById) {
    const focused = await workbenchRef.value.focusDocumentById(payload.documentId, payload.documentType)
    if (focused) pendingDoc.value = null
  }
}

function handleBack() {
  const from = queryString('from')
  if (from && from.startsWith('/')) {
    void router.push(from)
    return
  }
  if (window.history.length > 1) {
    router.back()
    return
  }
  void router.push('/workstation-v5/worklist')
}

watch(
  caseKey,
  async (_, __, onCleanup) => {
    let active = true
    onCleanup(() => {
      active = false
    })
    activeTab.value = initialTab.value
    wardRoundMounted.value = initialTab.value === 'ward-round'
    showWardRoundFacts.value = true
    wardRoundStatus.badge = null
    wardRoundStatus.refreshing = false
    wardRoundStatus.coverage = null
    wardRoundStatus.labTrends = null
    documents.value = []
    pendingDoc.value = null
    if (!hasValidIdentity.value) return
    docsLoading.value = true
    const result = await loadCurrentMedicalRecord(
      identity.value.visit_id,
      {
        patientId: identity.value.patient_id,
        instituteId: identity.value.institute_id,
      },
      true,
    )
    if (!active) return
    docsLoading.value = false
    if (result.success && result.data) {
      documents.value = result.data.documents
      if (pendingDoc.value && activeTab.value === 'documents') {
        await nextTick()
        const target = pendingDoc.value
        pendingDoc.value = null
        await workbenchRef.value?.focusDocumentById?.(target.documentId, target.documentType)
      }
    }
  },
  { immediate: true },
)
</script>

<style scoped>
.v2-fullscreen-shell {
  height: 100vh;
  width: 100vw;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: #f2f3f5;
  color: #1b1f24;
  font-family: var(--mq-font-family, "PingFang SC", "Microsoft YaHei UI", system-ui, sans-serif);
}
.v2-patient-bar {
  height: 54px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 0 20px;
  background: #ffffff;
  border-bottom: 1px solid rgba(17, 24, 39, 0.06);
  min-width: 0;
}
.v2-back-btn {
  height: 30px;
  padding: 0 10px;
  border: 0;
  border-radius: 7px;
  background: #f7f8fa;
  color: #4a5260;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, color 0.15s ease;
}
.v2-back-btn:hover {
  background: #eef0f4;
  color: #1b1f24;
}
.v2-avatar {
  width: 32px;
  height: 32px;
  border-radius: 50%;
  background: #e7ebf1;
  display: grid;
  place-items: center;
  font-weight: 600;
  font-size: 14px;
  color: #4a5260;
  flex-shrink: 0;
}
.v2-who {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.v2-who strong {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: #1b1f24;
}
.v2-who span {
  font-size: 13px;
  color: #4a5260;
}
.v2-facts {
  display: flex;
  align-items: center;
  gap: 16px;
  padding-left: 16px;
  border-left: 1px solid rgba(17, 24, 39, 0.08);
  font-size: 12px;
  color: #8a93a1;
  white-space: nowrap;
}
.v2-facts b {
  color: #1b1f24;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  margin-left: 3px;
}
.v2-mode-pill {
  font-size: 12px;
  color: #4a5260;
  background: #f7f8fa;
  border-radius: 6px;
  padding: 3px 8px;
  white-space: nowrap;
}
.v2-patient-bar__right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.v2-top-btn {
  height: 28px;
  padding: 0 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: #4a5260;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
}
.v2-top-btn:hover:not(:disabled) {
  background: #f2f3f5;
  color: #1b1f24;
}
.v2-top-btn--primary {
  background: #0a6cff;
  color: #ffffff;
  height: 34px;
  padding: 0 16px;
}
.v2-top-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.v2-main-area {
  flex: 1 1 0;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.v2-pane-fill {
  flex: 1 1 0;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.v2-pane-scroll {
  flex: 1 1 0;
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 20px 24px;
  background: #f2f3f5;
}
.v2-ward-round-stage {
  flex: 1 1 0;
  min-width: 0;
  min-height: 0;
  display: flex;
  overflow: hidden;
  background: #f2f3f5;
}
.v2-ward-round-rail {
  flex: none;
  width: 280px;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.v2-ward-round-rail > * {
  flex: 1 1 0;
  min-height: 0;
}
.v2-ward-round-main {
  flex: 1 1 0;
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 20px 24px;
}
.v2-pane-docs {
  background: #ffffff;
}
.v2-invalid-box {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}
.v2-invalid-card {
  max-width: 420px;
  padding: 28px 32px;
  border-radius: 14px;
  background: #ffffff;
  text-align: center;
  box-shadow:
    0 0 0 1px rgba(17, 24, 39, 0.06),
    0 8px 24px rgba(17, 24, 39, 0.06);
}
.v2-invalid-card strong {
  display: block;
  font-size: 16px;
  margin-bottom: 8px;
}
.v2-invalid-card p {
  margin: 0 0 16px;
  font-size: 13px;
  color: #4a5260;
}
</style>
