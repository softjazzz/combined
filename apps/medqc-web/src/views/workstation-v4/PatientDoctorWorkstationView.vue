<template>
  <div
    class="v2-fullscreen-shell"
    data-testid="patient-doctor-workstation-page"
    :data-identity-state="identityState"
  >
    <!-- 顶部 54px 患者栏（仅展示经服务端授权核验且与三键一致的权威身份，绝不信任 URL 展示参数） -->
    <header class="v2-patient-bar" data-testid="workstation-patient-bar">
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
        <strong data-testid="patient-bar-name">{{ displayName }}</strong>
        <span data-testid="patient-bar-summary">{{ whoSummary }}</span>
      </div>

      <div v-if="identityState === 'ready'" class="v2-facts" data-testid="patient-bar-dates">
        <span v-if="admissionShort"
          >入院 <b>{{ admissionShort }}</b></span
        >
        <span v-if="dischargeShort"
          >出院 <b>{{ dischargeShort }}</b></span
        >
        <span v-if="stayDays > 0"
          >住院 <b>{{ stayDays }} 天</b></span
        >
      </div>

      <span
        v-if="identityState === 'ready' && modeLabel"
        class="v2-mode-pill"
        data-testid="patient-bar-mode"
        title="未完成院内实时同步验证前须明确标注当前数据模式"
      >
        {{ modeLabel }}
      </span>

      <div class="v2-patient-bar__right">
        <button
          v-if="activeTab === 'discharge' && identityState === 'ready'"
          type="button"
          class="v2-top-btn"
          :disabled="dischargeStatus.refreshing"
          data-testid="fullscreen-refresh-btn"
          @click="dischargeRef?.refreshMaterialCoverage?.()"
        >
          {{ dischargeStatus.refreshing ? '读取中…' : '重新读取资料' }}
        </button>
        <button
          v-else-if="activeTab === 'mdt' && identityState === 'ready'"
          type="button"
          class="v2-top-btn"
          :disabled="mdtStatus.refreshing"
          data-testid="fullscreen-mdt-refresh-btn"
          @click="mdtRef?.refreshMaterialCoverage?.()"
        >
          {{ mdtStatus.refreshing ? '读取中…' : '重新读取资料' }}
        </button>
        <template v-else-if="activeTab === 'ward-round' && identityState === 'ready'">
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
      :discharge-badge="identityState === 'ready' ? dischargeStatus.badge : null"
      :show-mdt-tab="mdtStatus.available"
      :mdt-badge="identityState === 'ready' ? mdtStatus.badge : null"
      :ward-round-badge="identityState === 'ready' ? wardRoundStatus.badge : null"
      :ward-round-loaded="identityState === 'ready' && wardRoundStatus.loaded"
      :deadline="identityState === 'ready' ? dischargeStatus.deadline : ''"
      :document-count="identityBlocked ? 0 : documents.length"
      @select-tab="handleSelectTab"
    />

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
          <button type="button" class="v2-top-btn v2-top-btn--primary" @click="handleBack">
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
          <strong>{{
            identityState === 'unauthorized' ? '无权访问当前病例' : '患者身份核验冲突，已阻止访问'
          }}</strong>
          <p>{{ identityError || '未能核实当前住院三键的授权身份，已停止展示病历与执行操作。' }}</p>
          <button type="button" class="v2-top-btn v2-top-btn--primary" @click="handleBack">
            返回患者列表
          </button>
        </div>
      </div>

      <template v-else>
        <div v-show="activeTab === 'discharge'" class="v2-pane-fill">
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
          v-if="mdtMounted && identityState === 'ready'"
          v-show="activeTab === 'mdt'"
          class="v2-pane-fill"
        >
          <MdtWorkstationTab
            ref="mdtRef"
            :key="mdtMountKey"
            :case-key="mdtCaseKey"
            :identity="identity"
            :active="activeTab === 'mdt'"
            @status-change="handleMdtStatus"
          />
        </div>

        <div
          v-if="wardRoundMounted && identityState === 'ready'"
          v-show="activeTab === 'ward-round'"
          :key="`ward-${caseKey}`"
          class="v2-ward-round-stage"
          data-testid="workstation-ward-round-stage"
        >
          <div
            v-if="showWardRoundFacts"
            class="v2-ward-round-rail"
          >
            <PatientFactsRail
              mode="ward-round"
              :department="authorizedIdentity?.department || ''"
              :admission-dx-text="wardRoundAdmissionDx"
              :discharge-dx-text="wardRoundDischargeDx"
              :discharge-dx-locked="wardRoundDischargeDxLocked"
              :discharge-dx-empty-text="wardRoundDischargeDxEmptyText"
              :coverage="wardRoundStatus.coverage"
              :loading-coverage="wardRoundStatus.refreshing"
              :can-refresh="!wardRoundStatus.refreshing"
              :lab-trends="wardRoundStatus.labTrends"
              :loading-lab-trends="wardRoundStatus.refreshing"
              :can-insert-trend="false"
              :can-review="false"
              @refresh-cdm="wardRoundRef?.reload?.()"
              @open-lab-tab="showAllLabTrendsModal = true"
            />
          </div>
          <div class="v2-ward-round-main">
            <WardRoundPanel
              ref="wardRoundRef"
              :key="caseKey"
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
          v-if="activeTab === 'panorama' && identityState === 'ready'"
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
          v-else-if="activeTab === 'documents' && identityState === 'ready'"
          class="v2-pane-fill v2-pane-docs"
        >
          <HospitalLoading v-if="docsLoading" label="正在读取病历文书" fill />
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
          v-else-if="
            activeTab !== 'discharge' &&
            !(activeTab === 'mdt' && identityState === 'ready') &&
            !(activeTab === 'ward-round' && identityState === 'ready')
          "
          class="v2-invalid-box"
          data-testid="workstation-subtab-waiting"
        >
          <div class="v2-invalid-card">
            <strong>{{
              identityState === 'loading' ? '正在核验当前病例身份…' : '患者身份未核实'
            }}</strong>
            <p>
              {{
                identityState === 'loading'
                  ? '完成授权病例身份核验后将自动展示当前住院文书与诊疗视图。'
                  : identityError || '患者资料加载失败，未能核实当前住院身份，已暂停展示子视图。'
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
              <button type="button" class="v2-top-btn" @click="handleBack">返回患者列表</button>
            </div>
          </div>
        </div>
      </template>
    </main>

    <!-- 全部检验趋势查看弹窗（由左栏“查看全部 N 项趋势”触发，统一消费权威公共检验趋势） -->
    <div
      v-if="showAllLabTrendsModal && identityState === 'ready' && wardRoundStatus.labTrends?.items?.length"
      class="v2-lab-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="全部检验趋势"
      data-testid="ward-round-all-lab-trends-modal"
      @click.self="showAllLabTrendsModal = false"
    >
      <div class="v2-lab-modal">
        <header class="v2-lab-modal__head">
          <div>
            <h3 class="v2-lab-modal__title">
              全部检验趋势（{{ wardRoundStatus.labTrends.items.length }} 项）
            </h3>
            <p class="v2-lab-modal__sub">
              统一按（项目归一、标本、单位）严格分序列计算；标本冲突与缺可比条件仅展示原值
            </p>
          </div>
          <button
            type="button"
            class="v2-top-btn"
            data-testid="close-all-lab-trends-btn"
            @click="showAllLabTrendsModal = false"
          >
            关闭
          </button>
        </header>
        <div class="v2-lab-modal__body">
          <div
            v-if="wardRoundStatus.labTrends.unmerged_notes?.length"
            class="v2-lab-modal__notes"
          >
            <div
              v-for="(note, nIdx) in wardRoundStatus.labTrends.unmerged_notes"
              :key="nIdx"
            >
              {{ note }}
            </div>
          </div>
          <table class="v2-lab-modal__table">
            <thead>
              <tr>
                <th>检验项目</th>
                <th>数值变化</th>
                <th>参考状态</th>
                <th>临床方向</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in wardRoundStatus.labTrends.items"
                :key="item.trend_key"
              >
                <td>
                  <strong>{{ item.canonical_name }}</strong>
                  <span
                    v-if="item.specimen"
                    class="v2-lab-modal__spec"
                    :class="{ 'v2-lab-modal__spec--conflict': item.specimen.includes('冲突') }"
                  >{{ item.specimen }}</span>
                  <div
                    v-if="item.warnings?.length"
                    class="v2-lab-modal__warn"
                  >
                    {{ item.warnings.join('；') }}
                  </div>
                </td>
                <td>{{ item.numeric_change }}</td>
                <td>{{ item.reference_shift || '-' }}</td>
                <td :class="modalTrendDirClass(item.clinical_direction)">
                  {{ item.clinical_direction || '-' }}
                </td>
                <td>
                  <button
                    v-if="item.source_document_ids?.length"
                    type="button"
                    class="v2-top-btn"
                    @click="openTrendSourceDocument(item.source_document_ids[item.source_document_ids.length - 1])"
                  >
                    查看原文
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import type { AuthorizedPatientIdentity } from '@/services/discharge-records'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import { onClinicalSourceChange } from '@/utils/clinical-source'
import type { EditableMedicalRecordDocument } from './customer-sample-validation/types'
import QCRecordCompareWorkbench from './semantic-rules/components/QCRecordCompareWorkbench.vue'
import DischargeRecordPanel, {
  type PanelIdentityStatePayload,
} from './components/DischargeRecordPanel.vue'
import WardRoundPanel from './components/WardRoundPanel.vue'
import PatientPanoramaPanel from './components/PatientPanoramaPanel.vue'
import PatientFactsRail from './components/discharge-workstation/PatientFactsRail.vue'
import WorkstationDocBar, { type WorkstationDocTab } from './components/discharge-workstation/WorkstationDocBar.vue'
import MdtWorkstationTab, { type MdtTabStatusPayload } from './components/mdt-workstation/MdtWorkstationTab.vue'
import type { LabTrendsResult, MaterialCoverage } from '@/services/discharge-records'
import type { RoundDiagnosesSummary, WardRoundWorkstationStatus } from '@/services/ward-round-service'
import { buildCaseRecordKey } from './utils/caseRecordKey'
import {
  buildSanitizedWorkstationQuery,
  hasLegacyPatientQueryParams,
  sanitizeWorkstationReturnPath,
} from './utils/doctorWorkstationRoute'
import { resolveAdmissionIdentifierDisplay } from './utils/patientAdmissionIdentifier'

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
const mdtCaseKey = computed(() =>
  buildCaseRecordKey(identity.value.institute_id, identity.value.patient_id, identity.value.visit_id),
)
const clinicalSourceEpoch = ref(0)
const mdtMountKey = computed(() => `${mdtCaseKey.value}#src:${clinicalSourceEpoch.value}`)

// 唯一权威患者身份状态：仅来源于服务端经三键核权后的响应，绝不读取 URL 中的 name/sex/age/department/admission/discharge
const identityState = ref<'loading' | 'ready' | 'mismatch' | 'unauthorized' | 'error'>('loading')
const authorizedIdentity = ref<AuthorizedPatientIdentity | null>(null)
const identityError = ref('')
const identityBlocked = computed(
  () =>
    !hasValidIdentity.value ||
    identityState.value === 'mismatch' ||
    identityState.value === 'unauthorized',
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
  if (identityState.value !== 'ready' || !authorizedIdentity.value) {
    if (identityState.value === 'unauthorized' || identityState.value === 'mismatch') {
      return ''
    }
    return resolveAdmissionIdentifierDisplay({ visitId: identity.value.visit_id })?.text || ''
  }
  const auth = authorizedIdentity.value
  const ageStr = auth.age ? (/^\d+(?:\.\d+)?$/.test(auth.age) ? `${auth.age}岁` : auth.age) : ''
  const admissionIdLabel =
    resolveAdmissionIdentifierDisplay({
      inpatNo: auth.inpat_no,
      visitId: auth.visit_id,
    })?.text || ''
  return [auth.sex, ageStr, auth.department || '未提供科室', admissionIdLabel]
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
  if (t === 'ward-round' || t === 'mdt' || t === 'panorama' || t === 'documents') return t
  return 'discharge'
})

const activeTab = ref<WorkstationDocTab>(initialTab.value)
const mdtMounted = ref(initialTab.value === 'mdt')
const wardRoundMounted = ref(initialTab.value === 'ward-round')
const showWardRoundFacts = ref(true)
const showAllLabTrendsModal = ref(false)
const documents = ref<EditableMedicalRecordDocument[]>([])
const docsLoading = ref(false)
const dischargeRef = ref<{
  refreshMaterialCoverage?: () => Promise<void>
  bootstrapWorkstation?: () => Promise<void>
} | null>(null)
const mdtRef = ref<{ refreshMaterialCoverage?: () => Promise<void> } | null>(null)
const wardRoundRef = ref<{ reload?: () => Promise<void> } | null>(null)
const workbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)
const pendingDoc = ref<PanoramaOpenDocumentPayload | null>(null)

const mdtStatus = reactive<MdtTabStatusPayload>({
  available: true,
  badge: null,
  refreshing: false,
})

function handleMdtStatus(payload: MdtTabStatusPayload & { caseKey?: string }) {
  // 丢弃来自上一病例或旧挂载实例的迟到 MDT 状态回报
  if (payload.caseKey && payload.caseKey !== mdtCaseKey.value) return
  mdtStatus.available = payload.available
  mdtStatus.badge = payload.badge
  mdtStatus.refreshing = payload.refreshing
  if (!payload.available && activeTab.value === 'mdt') {
    activeTab.value = 'discharge'
  }
}

const wardRoundCaseKey = computed(() =>
  buildCaseRecordKey(identity.value.institute_id, identity.value.patient_id, identity.value.visit_id),
)

const wardRoundStatus = reactive<{
  loaded: boolean
  mode?: 'live' | 'discharged' | 'replay'
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  refreshing: boolean
  coverage: MaterialCoverage | null
  labTrends: LabTrendsResult | null
  diagnoses: RoundDiagnosesSummary | null
}>({
  loaded: false,
  mode: undefined,
  badge: null,
  refreshing: false,
  coverage: null,
  labTrends: null,
  diagnoses: null,
})

function handleWardRoundStatus(payload: WardRoundWorkstationStatus) {
  if (payload.caseKey && payload.caseKey !== wardRoundCaseKey.value) return
  wardRoundStatus.loaded = payload.loaded
  wardRoundStatus.mode = payload.mode
  wardRoundStatus.badge = payload.badge
  wardRoundStatus.refreshing = payload.refreshing
  wardRoundStatus.coverage = payload.coverage
  wardRoundStatus.labTrends = payload.labTrends
  wardRoundStatus.diagnoses = payload.diagnoses
}

const wardRoundAdmissionDx = computed(() => {
  if (wardRoundStatus.diagnoses) return wardRoundStatus.diagnoses.admission_dx || ''
  if (wardRoundStatus.mode === 'replay') return ''
  return dischargeStatus.admissionDxText
})

const wardRoundDischargeDx = computed(() => {
  // 历史回放严禁提前展示后续出院诊断
  if (wardRoundStatus.mode === 'replay' || wardRoundStatus.diagnoses?.discharge_dx_hidden_for_replay) return ''
  if (wardRoundStatus.diagnoses) return wardRoundStatus.diagnoses.discharge_dx || ''
  if (wardRoundStatus.mode === 'live') return ''
  return dischargeStatus.dischargeDxText
})

const wardRoundDischargeDxLocked = computed(() => {
  if (wardRoundStatus.mode === 'replay' || wardRoundStatus.diagnoses?.discharge_dx_hidden_for_replay) return false
  if (wardRoundStatus.diagnoses) return Boolean(wardRoundStatus.diagnoses.discharge_dx_locked)
  return Boolean(dischargeStatus.dischargeDxLocked)
})

const wardRoundDischargeDxEmptyText = computed(() => {
  if (wardRoundStatus.mode === 'replay' || wardRoundStatus.diagnoses?.discharge_dx_hidden_for_replay) {
    return '历史回放不展示截点之后形成的出院诊断'
  }
  if (wardRoundStatus.mode === 'live') {
    return '在院期间尚未形成正式出院诊断'
  }
  return '尚未获取结构化出院诊断'
})

function modalTrendDirClass(dir?: string): string {
  const text = dir || ''
  if (text.includes('正常') || text.includes('改善') || text.includes('回落')) return 'v2-lab-modal__dir--good'
  if (text.includes('加重') || text.includes('持续异常') || text.includes('新发异常')) return 'v2-lab-modal__dir--danger'
  return ''
}

function openTrendSourceDocument(documentId: string) {
  showAllLabTrendsModal.value = false
  void handleOpenDocument({ documentId })
}

watch(activeTab, (tab) => {
  if (tab === 'ward-round') wardRoundMounted.value = true
  if (tab === 'mdt') mdtMounted.value = true
})
const dischargeStatus = reactive<{
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  deadline: string
  mode?: 'inpatient' | 'replay'
  refreshing: boolean
  admissionDxText: string
  dischargeDxText: string
  dischargeDxLocked: boolean
}>({
  badge: null,
  deadline: '',
  mode: undefined,
  refreshing: false,
  admissionDxText: '',
  dischargeDxText: '',
  dischargeDxLocked: false,
})

const modeLabel = computed(() => {
  const mode = dischargeStatus.mode || authorizedIdentity.value?.mode
  if (mode === 'replay') return '已同步病例 · 回放模式'
  if (mode === 'inpatient') return '在院拟出院'
  return ''
})

function handleSelectTab(tab: WorkstationDocTab) {
  if (identityBlocked.value) return
  if (tab === 'mdt') {
    if (!mdtStatus.available) return
    mdtMounted.value = true
  }
  activeTab.value = tab
}

let offClinicalSource: (() => void) | undefined
onMounted(() => {
  offClinicalSource = onClinicalSourceChange(() => {
    clinicalSourceEpoch.value += 1
    mdtMounted.value = activeTab.value === 'mdt'
    mdtStatus.available = true
    mdtStatus.badge = null
    mdtStatus.refreshing = false
  })
})
onBeforeUnmount(() => {
  offClinicalSource?.()
})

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
      return
    }
  }
  identityState.value = payload.status
  authorizedIdentity.value = payload.status === 'ready' ? payload.identity : null
  identityError.value = payload.error || ''
}

function handleDischargeStatus(payload: {
  caseKey: string
  badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
  deadline: string
  mode?: 'inpatient' | 'replay'
  refreshing: boolean
  admissionDxText?: string
  dischargeDxText?: string
  dischargeDxLocked?: boolean
}) {
  if (payload.caseKey !== caseKey.value) return
  dischargeStatus.badge = payload.badge
  dischargeStatus.deadline = payload.deadline
  dischargeStatus.mode = payload.mode
  dischargeStatus.refreshing = payload.refreshing
  if (payload.admissionDxText !== undefined) dischargeStatus.admissionDxText = payload.admissionDxText
  if (payload.dischargeDxText !== undefined) dischargeStatus.dischargeDxText = payload.dischargeDxText
  if (payload.dischargeDxLocked !== undefined) dischargeStatus.dischargeDxLocked = payload.dischargeDxLocked
}

async function handleOpenDocument(payload: PanoramaOpenDocumentPayload) {
  if (identityBlocked.value) return
  pendingDoc.value = payload
  activeTab.value = 'documents'
  await nextTick()
  if (!docsLoading.value && workbenchRef.value?.focusDocumentById) {
    const focused = await workbenchRef.value.focusDocumentById(
      payload.documentId,
      payload.documentType,
    )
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
    dischargeStatus.badge = null
    dischargeStatus.deadline = ''
    dischargeStatus.mode = undefined
    dischargeStatus.refreshing = false
    dischargeStatus.admissionDxText = ''
    dischargeStatus.dischargeDxText = ''
    dischargeStatus.dischargeDxLocked = false
    activeTab.value = initialTab.value
    mdtMounted.value = initialTab.value === 'mdt'
    mdtStatus.available = true
    mdtStatus.badge = null
    mdtStatus.refreshing = false
    wardRoundMounted.value = initialTab.value === 'ward-round'
    showWardRoundFacts.value = true
    showAllLabTrendsModal.value = false
    wardRoundStatus.loaded = false
    wardRoundStatus.mode = undefined
    wardRoundStatus.badge = null
    wardRoundStatus.refreshing = false
    wardRoundStatus.coverage = null
    wardRoundStatus.labTrends = null
    wardRoundStatus.diagnoses = null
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
      const retVisit =
        typeof returnedRecord.visit_id === 'string' ? returnedRecord.visit_id.trim() : ''
      const retPat =
        typeof returnedRecord.patient_id === 'string' ? returnedRecord.patient_id.trim() : ''
      const retInst =
        typeof returnedRecord.institute_id === 'string' ? returnedRecord.institute_id.trim() : ''
      if (
        (retVisit && retVisit !== reqVisit) ||
        (retPat && retPat !== reqPat) ||
        (retInst && retInst !== reqInst)
      ) {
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

<style scoped src="./styles/patient-doctor-workstation.css"></style>
