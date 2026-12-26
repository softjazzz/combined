<template>
  <div
    class="v2-fullscreen-shell"
    data-testid="patient-doctor-workstation-page"
    :data-identity-state="identityState"
  >
    <!-- V7.1 52px 单行半透明玻璃顶栏（仅展示服务端授权核验的权威身份，融合多视图分段切换） -->
    <header
      class="v2-patient-bar"
      data-testid="workstation-patient-bar"
    >
      <div class="v2-patient-bar__left">
        <button
          type="button"
          class="v2-back-btn"
          data-testid="workstation-back-btn"
          @click="handleBack"
        >
          ← 返回
        </button>

        <span
          class="v2-bar-sep"
          aria-hidden="true"
        />

        <span class="v2-page-title">{{ pageTitle }}</span>

        <div class="v2-patient-chip">
          <div class="v2-avatar">
            {{ avatarInitial }}
          </div>
          <div class="v2-who">
            <strong data-testid="patient-bar-name">{{ displayName }}</strong>
            <span data-testid="patient-bar-summary">{{ whoSummary }}</span>
          </div>
          <div
            v-if="identityState === 'ready' && (admissionShort || dischargeShort || stayDays > 0)"
            class="v2-facts"
            data-testid="patient-bar-dates"
          >
            <span v-if="admissionShort">入 <b>{{ admissionShort }}</b></span>
            <span v-if="dischargeShort">出 <b>{{ dischargeShort }}</b></span>
            <span v-if="stayDays > 0"><b>{{ stayDays }} 天</b></span>
          </div>
          <span
            v-if="identityState === 'ready' && modeLabel"
            class="v2-mode-pill"
            data-testid="patient-bar-mode"
            title="未完成院内实时同步验证前须明确标注当前数据模式"
          >
            {{ modeLabel }}
          </span>
        </div>
      </div>

      <div class="v2-patient-bar__right">
        <WorkstationDocBar
          :active-tab="activeTab"
          :discharge-badge="identityState === 'ready' ? dischargeStatus.badge : null"
          :deadline="identityState === 'ready' ? dischargeStatus.deadline : ''"
          :document-count="identityBlocked ? 0 : documents.length"
          @select-tab="handleSelectTab"
        />
      </div>
    </header>

    <!-- 主内容区 -->
    <main class="v2-main-area">
      <div
        v-if="!hasValidIdentity"
        class="v2-invalid-box"
        data-testid="workstation-invalid-identity"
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

      <div
        v-else-if="identityState === 'mismatch' || identityState === 'unauthorized'"
        class="v2-invalid-box"
        data-testid="workstation-identity-blocked"
      >
        <div class="v2-invalid-card">
          <strong>{{ identityState === 'unauthorized' ? '无权访问当前病例' : '患者身份核验冲突，已阻止访问' }}</strong>
          <p>{{ identityError || '未能核实当前住院三键的授权身份，已停止展示病历与执行操作。' }}</p>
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
            strict-authoritative-identity
            auto-bootstrap
            @open-document="handleOpenDocument"
            @identity-state="handleIdentityState"
            @status-change="handleDischargeStatus"
          />
        </div>

        <div
          v-if="activeTab === 'ward-round' && canRenderSiblingTabs"
          class="v2-pane-fill"
        >
          <WardRoundPanel
            :key="caseKey"
            :visit-id="identity.visit_id"
            :institute-id="identity.institute_id"
            :patient-id="identity.patient_id"
            @open-document="handleOpenDocument"
          />
        </div>

        <div
          v-else-if="activeTab === 'panorama' && canRenderSiblingTabs"
          class="v2-pane-scroll"
        >
          <PatientPanoramaPanel
            :key="caseKey"
            :visit-id="identity.visit_id"
            :institute-id="identity.institute_id"
            :patient-id="identity.patient_id"
            @open-document="handleOpenDocument"
          />
        </div>

        <div
          v-else-if="activeTab === 'documents' && canRenderSiblingTabs"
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
            :admission-time="authorizedIdentity?.admission || undefined"
            :discharge-time="authorizedIdentity?.discharge || undefined"
            :issues="[]"
            :feedback-available="false"
            source-view="current"
            document-only
            hide-panorama-toggle
            fill-available-height
          />
        </div>

        <div
          v-else-if="activeTab !== 'discharge'"
          class="v2-invalid-box"
          data-testid="workstation-subtab-waiting"
        >
          <div class="v2-invalid-card">
            <strong>{{ identityState === 'loading' ? '正在核验当前病例身份…' : '患者身份未核实' }}</strong>
            <p>
              {{
                identityState === 'loading'
                  ? '完成授权病例身份核验后将自动展示当前住院文书与诊疗视图。'
                  : (identityError || '患者资料加载失败，未能核实当前住院身份，已暂停展示子视图。')
              }}
            </p>
            <div class="v2-invalid-actions">
              <button
                v-if="identityState === 'error'"
                type="button"
                class="v2-top-btn v2-top-btn--primary"
                data-testid="workstation-retry-identity-btn"
                @click="dischargeRef?.bootstrapWorkstation?.()"
              >
                重新核验
              </button>
              <button
                type="button"
                class="v2-top-btn"
                @click="handleBack"
              >
                返回患者列表
              </button>
            </div>
          </div>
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
import type { AuthorizedPatientIdentity } from '@/services/discharge-records'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import type { EditableMedicalRecordDocument } from './customer-sample-validation/types'
import QCRecordCompareWorkbench from './semantic-rules/components/QCRecordCompareWorkbench.vue'
import DischargeRecordPanel, { type PanelIdentityStatePayload } from './components/DischargeRecordPanel.vue'
import WardRoundPanel from './components/WardRoundPanel.vue'
import PatientPanoramaPanel from './components/PatientPanoramaPanel.vue'
import WorkstationDocBar, { type WorkstationDocTab } from './components/discharge-workstation/WorkstationDocBar.vue'
import {
  buildSanitizedWorkstationQuery,
  hasLegacyPatientQueryParams,
  sanitizeWorkstationReturnPath,
} from './utils/doctorWorkstationRoute'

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

// 唯一权威患者身份状态：仅来源于服务端经三键核权后的响应，绝不读取 URL 中的 name/sex/age/department/admission/discharge
const identityState = ref<'loading' | 'ready' | 'mismatch' | 'unauthorized' | 'error'>('loading')
const authorizedIdentity = ref<AuthorizedPatientIdentity | null>(null)
const identityError = ref('')
const identityErrorStatus = ref<number | null>(null)
const identityBlocked = computed(
  () => !hasValidIdentity.value || identityState.value === 'mismatch' || identityState.value === 'unauthorized',
)
// 仅出院草稿准备发生 503/409/瞬态材料失败且已具合法三键时，允许切往由各自接口独立服务端鉴权核验三键的兄弟视图，避免锁死整个医生工作台
const canRenderSiblingTabs = computed(
  () =>
    hasValidIdentity.value &&
    !identityBlocked.value &&
    (identityState.value === 'ready' ||
      (identityState.value === 'error' &&
        identityErrorStatus.value !== 401 &&
        identityErrorStatus.value !== 403)),
)

const displayName = computed(() => {
  if (!hasValidIdentity.value) return '缺少住院标识'
  if (identityState.value === 'loading') return '正在核验身份…'
  if (identityState.value === 'unauthorized') return '无权访问'
  if (identityState.value === 'mismatch') return '身份核验冲突'
  if (identityState.value === 'error') return '资料加载失败'
  return authorizedIdentity.value?.name || '未提供姓名'
})

const avatarInitial = computed(() => {
  if (identityState.value !== 'ready') return '核'
  return (authorizedIdentity.value?.name || '患').slice(0, 1)
})

const whoSummary = computed(() => {
  const visitLabel = identity.value.visit_id ? `住院号 ${identity.value.visit_id}` : ''
  if (identityState.value !== 'ready' || !authorizedIdentity.value) {
    return visitLabel
  }
  const auth = authorizedIdentity.value
  const ageStr = auth.age ? (/^\d+(?:\.\d+)?$/.test(auth.age) ? `${auth.age}岁` : auth.age) : ''
  return [
    auth.sex,
    ageStr,
    auth.department || '未提供科室',
    visitLabel,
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

const admissionShort = computed(() => formatShortTime(authorizedIdentity.value?.admission))
const dischargeShort = computed(() => formatShortTime(authorizedIdentity.value?.discharge))
const stayDays = computed(() => {
  const auth = authorizedIdentity.value
  if (!auth) return 0
  if (typeof auth.stay_days === 'number' && auth.stay_days > 0) return auth.stay_days
  const a = auth.admission || ''
  const d = auth.discharge || ''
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
const documents = ref<EditableMedicalRecordDocument[]>([])
const docsLoading = ref(false)
const dischargeRef = ref<{
  refreshMaterialCoverage?: () => Promise<void>
  bootstrapWorkstation?: () => Promise<void>
} | null>(null)
const workbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)
const pendingDoc = ref<PanoramaOpenDocumentPayload | null>(null)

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
  const mode = dischargeStatus.mode || authorizedIdentity.value?.mode
  if (mode === 'replay') return '已同步 · 回放'
  if (mode === 'inpatient') return '在院拟出院'
  return ''
})

const pageTitle = computed(() => {
  const map: Record<WorkstationDocTab, string> = {
    discharge: '出院记录生成',
    'ward-round': '查房要点',
    panorama: '患者全景',
    documents: '原始病历',
  }
  return map[activeTab.value] || '医生工作台'
})

function handleSelectTab(tab: WorkstationDocTab) {
  if (identityBlocked.value) return
  activeTab.value = tab
}

function handleIdentityState(payload: PanelIdentityStatePayload) {
  // 严格按当前 caseKey 隔离，丢弃上一患者的迟到状态回报
  if (payload.caseKey !== caseKey.value) return
  if (payload.identity) {
    const matchesCurrent =
      payload.identity.institute_id === identity.value.institute_id &&
      payload.identity.patient_id === identity.value.patient_id &&
      payload.identity.visit_id === identity.value.visit_id
    if (!matchesCurrent) {
      authorizedIdentity.value = null
      identityState.value = 'mismatch'
      identityError.value = '服务端返回的患者住院身份与当前请求三键不一致，已阻止展示。'
      identityErrorStatus.value = null
      return
    }
  }
  identityState.value = payload.status
  authorizedIdentity.value = payload.status === 'ready' ? payload.identity : null
  identityError.value = payload.error || ''
  identityErrorStatus.value =
    payload.status === 'error' && typeof payload.errorStatus === 'number'
      ? payload.errorStatus
      : null
}

function handleDischargeStatus(payload: {
  caseKey: string
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  deadline: string
  mode?: 'inpatient' | 'replay'
  refreshing: boolean
}) {
  if (payload.caseKey !== caseKey.value) return
  dischargeStatus.badge = payload.badge
  dischargeStatus.deadline = payload.deadline
  dischargeStatus.mode = payload.mode
  dischargeStatus.refreshing = payload.refreshing
}

async function handleOpenDocument(payload: PanoramaOpenDocumentPayload) {
  if (identityBlocked.value) return
  pendingDoc.value = payload
  activeTab.value = 'documents'
  await nextTick()
  if (!docsLoading.value && workbenchRef.value?.focusDocumentById) {
    const focused = await workbenchRef.value.focusDocumentById(payload.documentId, payload.documentType)
    if (focused) pendingDoc.value = null
  }
}

function handleBack() {
  const safeFrom = sanitizeWorkstationReturnPath(queryString('from'))
  if (safeFrom) {
    void router.push(safeFrom)
    return
  }
  if (window.history.length > 1 && typeof router?.back === 'function') {
    router.back()
    return
  }
  if (typeof router?.push === 'function') {
    void router.push('/workstation-v5/worklist')
  }
}

// 兼容历史带展示参数的旧链接：忽略参数并就地清理地址栏（不新增历史记录）
watch(
  () => route.query,
  (query) => {
    if (hasLegacyPatientQueryParams(query) && typeof router?.replace === 'function') {
      void router.replace({
        name: 'WorkstationV5PatientWorkstation',
        query: buildSanitizedWorkstationQuery(query),
      })
    }
  },
  { immediate: true },
)

watch(
  caseKey,
  async (_, __, onCleanup) => {
    let active = true
    onCleanup(() => {
      active = false
    })
    // 切换病例时立即清空上一病例的身份、文书与状态，防止跨病例闪现或串写
    authorizedIdentity.value = null
    identityState.value = hasValidIdentity.value ? 'loading' : 'error'
    identityError.value = ''
    identityErrorStatus.value = null
    dischargeStatus.badge = null
    dischargeStatus.deadline = ''
    dischargeStatus.mode = undefined
    dischargeStatus.refreshing = false
    activeTab.value = initialTab.value
    documents.value = []
    pendingDoc.value = null
    if (!hasValidIdentity.value) return
    const reqInst = identity.value.institute_id
    const reqPat = identity.value.patient_id
    const reqVisit = identity.value.visit_id
    docsLoading.value = true
    const result = await loadCurrentMedicalRecord(
      reqVisit,
      {
        patientId: reqPat,
        instituteId: reqInst,
      },
      true,
    )
    if (!active) return
    docsLoading.value = false
    if (result.success && result.data) {
      const returnedRecord = result.data as unknown as Record<string, unknown>
      const retVisit = typeof returnedRecord.visit_id === 'string' ? returnedRecord.visit_id.trim() : ''
      const retPat = typeof returnedRecord.patient_id === 'string' ? returnedRecord.patient_id.trim() : ''
      const retInst = typeof returnedRecord.institute_id === 'string' ? returnedRecord.institute_id.trim() : ''
      if ((retVisit && retVisit !== reqVisit) || (retPat && retPat !== reqPat) || (retInst && retInst !== reqInst)) {
        documents.value = []
        return
      }
      documents.value = Array.isArray(result.data.documents) ? result.data.documents : []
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
  height: 100dvh;
  width: 100%;
  max-width: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--mq-bg-mesh, linear-gradient(135deg, #f3f7fe 0%, #f6f8fc 52%, #eef4fc 100%));
  color: var(--mq-text-primary, #0f172a);
  font-family: var(--mq-font-family, 'PingFang SC', 'Microsoft YaHei UI', system-ui, sans-serif);
}
.v2-patient-bar {
  height: 52px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 0 14px;
  background: rgba(255, 255, 255, 0.78);
  backdrop-filter: blur(20px) saturate(160%);
  -webkit-backdrop-filter: blur(20px) saturate(160%);
  border-bottom: 1px solid rgba(15, 23, 42, 0.08);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.9),
    0 4px 14px rgba(15, 23, 42, 0.03);
  min-width: 0;
  z-index: 20;
}
.v2-patient-bar__left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1 1 0;
  overflow: hidden;
}
.v2-bar-sep {
  width: 1px;
  height: 16px;
  background: rgba(15, 23, 42, 0.1);
  flex-shrink: 0;
}
.v2-page-title {
  font-size: 14.5px;
  font-weight: 700;
  color: var(--mq-text-primary, #0f172a);
  letter-spacing: -0.01em;
  white-space: nowrap;
  flex-shrink: 0;
}
.v2-back-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 30px;
  padding: 0 11px;
  border-radius: 999px;
  border: 1px solid rgba(15, 23, 42, 0.1);
  background: rgba(255, 255, 255, 0.85);
  color: var(--mq-text-secondary, #475569);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  flex-shrink: 0;
  transition: all 0.15s ease;
}
.v2-back-btn:hover {
  background: #ffffff;
  color: var(--mq-brand-600, #0a6cff);
  border-color: rgba(10, 108, 255, 0.28);
}
.v2-patient-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
  height: 32px;
  padding: 0 10px 0 4px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(15, 23, 42, 0.08);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.9);
  overflow: hidden;
}
.v2-avatar {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: rgba(10, 108, 255, 0.12);
  color: var(--mq-brand-600, #0a6cff);
  display: grid;
  place-items: center;
  font-weight: 700;
  font-size: 12px;
  flex-shrink: 0;
}
.v2-who {
  display: flex;
  align-items: baseline;
  gap: 7px;
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
}
.v2-who strong {
  font-size: 13px;
  font-weight: 700;
  color: var(--mq-text-primary, #0f172a);
  white-space: nowrap;
  flex-shrink: 0;
}
.v2-who span {
  font-size: 12px;
  color: var(--mq-text-secondary, #475569);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.v2-facts {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding-left: 8px;
  border-left: 1px solid rgba(15, 23, 42, 0.08);
  font-size: 11.5px;
  color: var(--mq-text-tertiary, #64748b);
  white-space: nowrap;
  flex-shrink: 0;
}
.v2-facts b {
  color: var(--mq-text-primary, #0f172a);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.v2-mode-pill {
  font-size: 11px;
  font-weight: 500;
  color: var(--mq-brand-700, #0052d4);
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid rgba(10, 108, 255, 0.16);
  background: rgba(10, 108, 255, 0.07);
  white-space: nowrap;
  flex-shrink: 0;
}
.v2-patient-bar__right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.v2-top-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid rgba(15, 23, 42, 0.11);
  background: rgba(255, 255, 255, 0.88);
  color: var(--mq-text-primary, #0f172a);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: all 0.15s ease;
}
.v2-top-btn:hover:not(:disabled) {
  background: #ffffff;
  border-color: rgba(10, 108, 255, 0.35);
  color: var(--mq-brand-600, #0a6cff);
}
.v2-top-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.v2-top-btn--primary {
  background: var(--mq-brand-600, #0a6cff);
  border-color: var(--mq-brand-600, #0a6cff);
  color: #ffffff;
  box-shadow: 0 4px 12px rgba(10, 108, 255, 0.22);
}
.v2-top-btn--primary:hover:not(:disabled) {
  background: var(--mq-brand-700, #0052d4);
  color: #ffffff;
}
.v2-main-area {
  flex: 1 1 0;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.v2-pane-fill {
  flex: 1 1 0;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.v2-pane-docs {
  background: rgba(255, 255, 255, 0.72);
  padding: 12px 14px;
}
.v2-pane-scroll {
  flex: 1 1 0;
  min-height: 0;
  min-width: 0;
  overflow-y: auto;
  padding: 14px 16px 24px;
  background: transparent;
}
.v2-invalid-box {
  flex: 1;
  display: grid;
  place-items: center;
  padding: 24px;
}
.v2-invalid-card {
  width: 100%;
  max-width: min(440px, calc(100% - 32px));
  box-sizing: border-box;
  padding: 28px 32px;
  border-radius: 16px;
  background: var(--mq-glass-fill, rgba(255, 255, 255, 0.82));
  backdrop-filter: blur(22px) saturate(160%);
  border: 1px solid var(--mq-glass-rim, rgba(255, 255, 255, 0.92));
  box-shadow: var(--mq-glass-shadow, 0 12px 32px rgba(15, 23, 42, 0.08));
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}
.v2-invalid-card strong {
  font-size: 16px;
  color: var(--mq-text-primary, #0f172a);
}
.v2-invalid-card p {
  width: 100%;
  margin: 0;
  font-size: 13px;
  color: var(--mq-text-secondary, #475569);
  line-height: 1.65;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.v2-invalid-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 6px;
}

@media (max-width: 1360px) {
  .v2-facts {
    display: none;
  }
}
@media (max-width: 1100px) {
  .v2-fullscreen-shell {
    height: auto;
    min-height: 100vh;
    overflow-y: auto;
  }
  .v2-patient-bar {
    height: auto;
    flex-wrap: wrap;
    padding: 8px 12px;
  }
  .v2-main-area,
  .v2-pane-fill {
    overflow: visible;
    height: auto;
  }
}
</style>
