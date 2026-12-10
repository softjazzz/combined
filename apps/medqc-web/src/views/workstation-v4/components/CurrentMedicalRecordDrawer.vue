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
        <div
          v-if="canOpenPanorama"
          class="current-medical-record-drawer__mode-switch"
          role="tablist"
          aria-label="病历查看模式"
        >
          <button
            type="button"
            role="tab"
            class="current-medical-record-drawer__mode-btn"
            :class="{ 'is-active': activeDrawerTab === 'documents' }"
            :aria-selected="activeDrawerTab === 'documents'"
            data-testid="drawer-tab-documents"
            @click="activeDrawerTab = 'documents'"
          >
            文书原文对比
          </button>
          <button
            type="button"
            role="tab"
            class="current-medical-record-drawer__mode-btn"
            :class="{ 'is-active': activeDrawerTab === 'panorama' }"
            :aria-selected="activeDrawerTab === 'panorama'"
            data-testid="drawer-tab-panorama"
            @click="activeDrawerTab = 'panorama'"
          >
            AI 速读
          </button>
        </div>
      </div>
    </template>
    <div
      v-if="activeDrawerTab === 'panorama' && canOpenPanorama && record"
      class="current-medical-record-drawer__panorama"
    >
      <PatientPanoramaPanel
        :visit-id="record.visitId || ''"
        :institute-id="record.instituteId"
        :patient-id="record.patientId"
        @open-document="handleOpenPanoramaDocument"
      />
    </div>
    <template v-else>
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
import { Alert, Button, Drawer } from 'ant-design-vue'
import { computed, nextTick, ref, watch } from 'vue'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { useMinimumLoading } from '@/composables/useMinimumLoading'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import {
  canActiveUserViewPatientPanorama,
  type PanoramaOpenDocumentPayload,
} from '@/services/patient-panorama-service'
import type { EditableMedicalRecordDocument } from '../customer-sample-validation/types'
import QCRecordCompareWorkbench from '../semantic-rules/components/QCRecordCompareWorkbench.vue'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import PatientPanoramaPanel from './PatientPanoramaPanel.vue'
import RecordViewCloseIcon from './RecordViewCloseIcon.vue'
import ReadonlyMedicalRecordHeader from './ReadonlyMedicalRecordHeader.vue'
import type { PatientRecord } from '../types'

const props = defineProps<{ record: PatientRecord | null }>()
const emit = defineEmits<{ close: [] }>()
const documents = ref<EditableMedicalRecordDocument[]>([])
const loading = ref(false)
const showLoading = useMinimumLoading(() => loading.value, () => Boolean(props.record))
const loadError = ref('')
const loadAttempt = ref(0)
const activeDrawerTab = ref<'documents' | 'panorama'>('documents')
const workbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)
const pendingPanoramaDoc = ref<PanoramaOpenDocumentPayload | null>(null)

const canOpenPanorama = computed(
  () => Boolean(props.record?.visitId) && canActiveUserViewPatientPanorama(),
)

async function handleOpenPanoramaDocument(payload: PanoramaOpenDocumentPayload) {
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
    documents.value = []
    loadError.value = ''
    loading.value = false
    activeDrawerTab.value = 'documents'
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

.current-medical-record-drawer__mode-switch {
  display: inline-flex;
  align-items: center;
  padding: 3px;
  border-radius: 12px;
  background: rgba(118, 128, 160, 0.12);
  gap: 2px;
  flex-shrink: 0;
}

.current-medical-record-drawer__mode-btn {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--mq-text-secondary);
  font-size: 13px;
  font-weight: 600;
  padding: 5px 13px;
  border-radius: 9px;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.current-medical-record-drawer__mode-btn.is-active {
  background: #ffffff;
  color: var(--mq-text-primary);
  box-shadow: 0 1px 4px rgba(15, 23, 42, 0.1);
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
