<template>
  <Drawer
    v-if="record"
    open
    root-class-name="current-medical-record-drawer"
    width="min(1400px, 100vw)"
    :body-style="{ display: 'flex', flexDirection: 'column', minHeight: 0, overflow: 'hidden', padding: showLoading ? 0 : '16px 0 0' }"
    @close="emit('close')"
  >
    <template #closeIcon>
      <RecordViewCloseIcon label="关闭病历" />
    </template>
    <template #title>
      <div class="current-medical-record-drawer__title-bar">
        <ReadonlyMedicalRecordHeader :context="recordContext" />
        <template v-if="canOpenPanorama">
          <button
            v-if="canOpenFullscreenWorkstation"
            class="mq-btn current-medical-record-drawer__brief-btn"
            type="button"
            data-testid="drawer-open-workstation"
            @click="openFullscreenWorkstation"
          >
            全屏工作台
          </button>
          <button
            v-if="activeDrawerTab === 'documents' && recordKey"
            class="mq-btn current-medical-record-drawer__brief-btn"
            type="button"
            data-testid="drawer-tab-discharge"
            @click="openedDischarge = true; activeDrawerTab = 'discharge'"
          >
            <MqIcon name="doc" :size="16" />
            出院记录起草
          </button>
          <button
            v-if="activeDrawerTab === 'documents'"
            type="button"
            class="mq-btn current-medical-record-drawer__brief-btn"
            data-testid="drawer-tab-ward-round"
            @click="activeDrawerTab = 'ward-round'"
          >
            <MqIcon name="running" :size="16" />
            查房要点
          </button>
          <button
            v-if="activeDrawerTab === 'documents'"
            type="button"
            class="mq-btn mq-btn--primary current-medical-record-drawer__brief-btn"
            data-testid="drawer-tab-panorama"
            @click="activeDrawerTab = 'panorama'"
          >
            <MqIcon name="ai_brief" :size="16" />
            AI 速读
          </button>
          <button
            v-else
            type="button"
            class="mq-btn current-medical-record-drawer__brief-btn"
            data-testid="drawer-tab-documents"
            @click="activeDrawerTab = 'documents'"
          >
            <MqIcon name="back" :size="16" />
            返回文书对比
          </button>
        </template>
      </div>
    </template>
    <DischargeRecordPanel
      v-if="openedDischarge && canOpenPanorama && recordKey"
      v-show="activeDrawerTab === 'discharge'"
      :key="recordKey"
      :identity="{ institute_id: record.instituteId || '', patient_id: record.patientId || '', visit_id: record.visitId || '' }"
      :documents="documents"
      :patient-meta="{
        name: record.name || undefined,
        sex: record.sex || undefined,
        age: record.age || undefined,
        visitId: record.visitId || undefined,
        department: record.department || undefined,
        admission: record.admissionDate || undefined,
        discharge: record.dischargeDate || undefined,
      }"
      auto-bootstrap
      @open-document="handleOpenPanoramaDocument"
    />
    <div
      v-if="activeDrawerTab === 'ward-round' && canOpenPanorama && record"
      class="current-medical-record-drawer__panorama"
    >
      <WardRoundPanel
        :visit-id="record.visitId"
        :institute-id="record.instituteId"
        :patient-id="record.patientId"
        @open-document="handleOpenPanoramaDocument"
      />
    </div>
    <div
      v-else-if="activeDrawerTab === 'panorama' && canOpenPanorama && record"
      class="current-medical-record-drawer__panorama"
    >
      <PatientPanoramaPanel
        :visit-id="record.visitId || ''"
        :institute-id="record.instituteId"
        :patient-id="record.patientId"
        @open-document="handleOpenPanoramaDocument"
      />
    </div>
    <template v-else-if="activeDrawerTab === 'documents'">
      <HospitalLoading v-if="showLoading" label="正在读取病历文书" fill />
      <div v-else-if="loadError" class="current-medical-record-drawer__error">
        <Alert
          type="error"
          class="current-medical-record-drawer__alert"
          show-icon
          :message="loadError"
        >
          <template #action>
            <Button
              size="small"
              data-testid="retry-current-medical-record"
              @click="retryLoad"
            >
              重试
            </Button>
          </template>
        </Alert>
      </div>
      <QCRecordCompareWorkbench
        v-else
        ref="workbenchRef"
        :provided-documents="documents"
        :key="recordKey"
        :visit-id="record.visitId || ''"
        :institute-id="record.instituteId"
        :patient-id="record.patientId"
        :admission-time="record.admissionDate"
        :discharge-time="record.dischargeDate"
        :issues="[]"
        :feedback-available="false"
        source-view="current"
        document-only
        hide-panorama-toggle
        fill-available-height
      />
    </template>
  </Drawer>
</template>

<script setup lang="ts">
import { Alert, Button, Drawer, message } from 'ant-design-vue'
import { computed, inject, nextTick, ref, watch } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import { useMinimumLoading } from '@/composables/useMinimumLoading'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import {
  canActiveUserViewPatientPanorama,
  type PanoramaOpenDocumentPayload,
} from '@/services/patient-panorama-service'
import type { EditableMedicalRecordDocument } from '../customer-sample-validation/types'
import QCRecordCompareWorkbench from '../semantic-rules/components/QCRecordCompareWorkbench.vue'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import DischargeRecordPanel from './DischargeRecordPanel.vue'
import PatientPanoramaPanel from './PatientPanoramaPanel.vue'
import WardRoundPanel from './WardRoundPanel.vue'
import RecordViewCloseIcon from './RecordViewCloseIcon.vue'
import ReadonlyMedicalRecordHeader from './ReadonlyMedicalRecordHeader.vue'
import type { PatientRecord } from '../types'

const props = withDefaults(
  defineProps<{
    record: PatientRecord | null
    /** 打开时的初始视图；无速读权限或缺就诊号时回退到文书 */
    initialTab?: 'documents' | 'panorama'
  }>(),
  { initialTab: 'documents' },
)
const emit = defineEmits<{ close: [] }>()
const documents = ref<EditableMedicalRecordDocument[]>([])
const loading = ref(false)
const showLoading = useMinimumLoading(() => loading.value, () => Boolean(props.record))
const loadError = ref('')
const loadAttempt = ref(0)
const openedDischarge = ref(false)
const activeDrawerTab = ref<'documents' | 'panorama' | 'discharge' | 'ward-round'>('documents')
const workbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)
const pendingPanoramaDoc = ref<PanoramaOpenDocumentPayload | null>(null)

const router = inject(routerKey, null)
const route = inject(routeLocationKey, null)

const canOpenPanorama = computed(
  () => Boolean(props.record?.visitId) && canActiveUserViewPatientPanorama(),
)
const canOpenFullscreenWorkstation = computed(
  () => Boolean(router && props.record?.instituteId && props.record?.patientId && props.record?.visitId),
)

function openFullscreenWorkstation() {
  const record = props.record
  if (!router || !record?.instituteId || !record?.patientId || !record?.visitId) return
  emit('close')
  void router.push({
    name: 'WorkstationV5PatientWorkstation',
    query: {
      institute_id: record.instituteId,
      patient_id: record.patientId,
      visit_id: record.visitId,
      name: record.name || '',
      sex: record.sex || '',
      age: record.age != null ? String(record.age) : '',
      department: record.department || '',
      admission: record.admissionDate || '',
      discharge: record.dischargeDate || '',
      tab: activeDrawerTab.value === 'ward-round'
        ? 'ward-round'
        : activeDrawerTab.value === 'panorama'
          ? 'panorama'
          : 'discharge',
      from: route?.fullPath || '/workstation-v5/worklist',
    },
  })
}

async function handleOpenPanoramaDocument(payload: PanoramaOpenDocumentPayload) {
  if (activeDrawerTab.value === 'ward-round') {
    const matches = documents.value.filter((doc) =>
      [doc.document_id, doc.source_document_id, doc.key].includes(payload.documentId)
      || doc.source_document_aliases?.some((alias) => alias.source_document_id === payload.documentId),
    )
    if (loading.value || matches.length !== 1) {
      message.warning(loading.value ? '原文仍在加载，请稍后重试。' : '无法唯一定位这条原文，请按来源时间核对。')
      return
    }
  }
  pendingPanoramaDoc.value = payload
  activeDrawerTab.value = 'documents'
  await nextTick()
  if (!loading.value && workbenchRef.value?.focusDocumentById) {
    const focused = await workbenchRef.value.focusDocumentById(
      payload.documentId,
      payload.documentType,
    )
    if (focused) pendingPanoramaDoc.value = null
  }
}

function retryLoad() {
  loadAttempt.value += 1
}
const recordKey = computed(() => {
  const record = props.record
  return buildCaseRecordKey(record?.instituteId, record?.patientId, record?.visitId)
})
const recordContext = computed(() => {
  const record = props.record
  if (!record) return null
  return {
    label: [record.name || '当前病历', record.department, record.visitId].filter(Boolean).join(' · '),
    patientName: record.name,
    patientSex: record.sex,
    patientAge: record.age,
    admissionTime: record.admissionDate,
    dischargeTime: record.dischargeDate,
  }
})

watch(
  [() => props.record, loadAttempt],
  async ([record], _, onCleanup) => {
    let active = true
    onCleanup(() => { active = false })
    openedDischarge.value = false
    documents.value = []
    loadError.value = ''
    loading.value = false
    activeDrawerTab.value =
      props.initialTab === 'panorama' && canOpenPanorama.value ? 'panorama' : 'documents'
    pendingPanoramaDoc.value = null
    if (!record) return
    if (!record.visitId || !recordKey.value) {
      loadError.value = '无法确认当前病历身份，已停止读取病历文书'
      return
    }
    loading.value = true
    const result = await loadCurrentMedicalRecord(record.visitId, record, true)
    if (!active) return
    loading.value = false
    if (result.success && result.data) {
      documents.value = result.data.documents
      if (pendingPanoramaDoc.value && activeDrawerTab.value === 'documents') {
        await nextTick()
        const target = pendingPanoramaDoc.value
        pendingPanoramaDoc.value = null
        await workbenchRef.value?.focusDocumentById?.(target.documentId, target.documentType)
      }
    } else {
      loadError.value = result.message || '读取病历文书失败'
    }
  },
  { immediate: true },
)
</script>

<style scoped>
.current-medical-record-drawer__title-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  min-width: 0;
}

.current-medical-record-drawer__brief-btn {
  flex-shrink: 0;
  height: 36px;
  gap: 6px;
}

.current-medical-record-drawer__panorama {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
}

.current-medical-record-drawer__error {
  padding: 4px 20px 20px;
}

.current-medical-record-drawer__alert {
  border-radius: 14px;
  border-color: rgba(224, 38, 58, 0.22);
  background: rgba(255, 255, 255, 0.88);
}

:global(.current-medical-record-drawer .ant-drawer-content) {
  background: var(--mq-bg-mesh);
}

:global(.current-medical-record-drawer .ant-drawer-header) {
  padding: 16px 20px;
  border-bottom-color: var(--mq-glass-border);
  background: var(--mq-glass-bg);
}

:global(.current-medical-record-drawer .ant-drawer-title) {
  min-width: 0;
}

:global(.current-medical-record-drawer .ant-drawer-close) {
  order: 1;
  flex: 0 0 38px;
  align-self: flex-start;
  margin: 0;
  margin-inline-start: 12px;
}
</style>
