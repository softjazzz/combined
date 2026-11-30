<template>
  <a-drawer
    :open="open"
    placement="right"
    width="100vw"
    :z-index="1100"
    :closable="false"
    :header-style="{ display: 'none' }"
    :body-style="{ padding: 0, overflow: 'hidden' }"
    root-class-name="emr-demo-drawer"
    @close="emit('close')"
  >
    <div v-if="open" class="emr-demo-shell" data-testid="emr-doctor-demo-shell">
      <!-- 模拟医院 HIS/EMR 顶部工具栏 -->
      <header class="emr-demo-topbar">
        <div class="emr-demo-topbar__left">
          <div class="emr-demo-brand">
            <span class="emr-demo-brand__icon" aria-hidden="true">
              <Stethoscope :size="16" />
            </span>
            <span class="emr-demo-brand__title">
              <span>临床电子病历系统（模拟 EMR）</span>
              <span class="emr-demo-brand__badge">演示视角</span>
            </span>
          </div>

          <span class="emr-demo-divider" aria-hidden="true" />

          <div v-if="focus" class="emr-demo-patient">
            <span class="emr-demo-patient__name">{{ focus.patientName || '患者信息待核实' }}</span>
            <span v-if="patientDemographicText" class="emr-demo-patient__meta">
              {{ patientDemographicText }}
            </span>
            <span v-if="focus.recordId || focus.visitId" class="emr-demo-patient__chip">
              住院号 {{ focus.recordId || focus.visitId }}
            </span>
            <span v-if="stayRangeText" class="emr-demo-patient__meta">{{ stayRangeText }}</span>
          </div>
        </div>

        <div class="emr-demo-topbar__actions">
          <button
            type="button"
            class="emr-demo-console-btn"
            data-testid="emr-demo-console-toggle"
            @click.stop="consoleMenuOpen = !consoleMenuOpen"
          >
            <Play :size="13" aria-hidden="true" />
            <span>演示控台（模拟质控端）</span>
            <ChevronDown :size="13" aria-hidden="true" />
          </button>

          <div
            v-if="consoleMenuOpen"
            class="emr-demo-console-menu"
            data-testid="emr-demo-console-menu"
            @click.stop
          >
            <div class="emr-demo-console-menu__head">
              <strong>单屏演示 · 模拟质控端反馈</strong>
              <span>无需切账号，一键触发红点提醒与闭环流转</span>
            </div>
            <div class="emr-demo-console-menu__list">
              <button
                type="button"
                class="emr-demo-console-item"
                data-testid="emr-demo-action-reject"
                @click="handleConsoleAction('reject')"
              >
                <span class="emr-demo-console-item__dot is-rose">驳</span>
                <span class="emr-demo-console-item__copy">
                  <strong>模拟质控端：驳回申诉</strong>
                  <small>发送驳回通知，悬浮球红点跳动并弹气泡</small>
                </span>
              </button>
              <button
                type="button"
                class="emr-demo-console-item"
                data-testid="emr-demo-action-approve"
                @click="handleConsoleAction('approve')"
              >
                <span class="emr-demo-console-item__dot is-emerald">通</span>
                <span class="emr-demo-console-item__copy">
                  <strong>模拟质控端：审批通过申诉</strong>
                  <small>通过待审申诉并将该问题转为“申诉通过”</small>
                </span>
              </button>
              <button
                type="button"
                class="emr-demo-console-item"
                data-testid="emr-demo-action-urge"
                @click="handleConsoleAction('urge')"
              >
                <span class="emr-demo-console-item__dot is-amber">催</span>
                <span class="emr-demo-console-item__copy">
                  <strong>模拟质控端：下发限期催办</strong>
                  <small>推送未读整改催办提醒到悬浮球</small>
                </span>
              </button>
              <button
                type="button"
                class="emr-demo-console-item"
                data-testid="emr-demo-action-collapse-ping"
                @click="handleConsoleAction('collapse-ping')"
              >
                <span class="emr-demo-console-item__dot is-blue">球</span>
                <span class="emr-demo-console-item__copy">
                  <strong>收起悬浮窗并触发圆球提醒</strong>
                  <small>展示医生写病历时的非打扰提醒形态</small>
                </span>
              </button>
              <div class="emr-demo-console-divider" />
              <button
                type="button"
                class="emr-demo-console-reset"
                data-testid="emr-demo-action-reset"
                @click="handleConsoleAction('reset')"
              >
                <RotateCcw :size="13" aria-hidden="true" />
                <span>重置本病历演示状态</span>
              </button>
            </div>
          </div>

          <button
            type="button"
            class="emr-demo-exit-btn"
            data-testid="emr-demo-exit"
            @click="emit('close')"
          >
            <ArrowLeft :size="13" aria-hidden="true" />
            <span>退出模拟 EMR</span>
          </button>
        </div>
      </header>

      <!-- 模拟 EMR 病历文书工作区（复用 QCRecordCompareWorkbench 纯文书模式） -->
      <main class="emr-demo-workspace" @click="consoleMenuOpen = false">
        <HospitalLoading v-if="loading || !focus?.visitId" label="正在读取当前病历质控结果" fill />
        <QCRecordCompareWorkbench
          v-else
          ref="workbenchRef"
          :visit-id="focus.visitId"
          :institute-id="focus.instituteId"
          :patient-id="focus.patientId"
          :admission-time="focus.admissionTime"
          :discharge-time="focus.dischargeTime"
          :document-only="true"
          :show-location-feedback="true"
          :fill-available-height="true"
          :feedback-available="false"
          :source-view="savedJobId ? 'saved' : 'current'"
          :lazy-result-documents="Boolean(savedJobId)"
          :job-id="savedJobId || undefined"
          :record-ref="savedJobId ? authorizedRecordRef || undefined : undefined"
          :issues="[]"
        />
      </main>

      <!-- 可拖拽贴边悬浮球 + 紧凑悬浮窗 -->
      <EmrQcFloatingWidget
        ref="floatingWidgetRef"
        v-model:open="panelOpen"
        v-model:active-tab="activeTab"
        :issues="demoStore.issues.value"
        :metrics="demoStore.metrics.value"
        :notifications="demoStore.notifications.value"
        :toast="activeToast"
        :result-state="widgetResultState"
        :error-message="loadError"
        :previous-lookup-notice="previousLookupNotice"
        :has-previous-valid="Boolean(previousRequest)"
        :is-previous-valid-view="Boolean(historyView)"
        :expected-rule-count="latestResult?.expected_rule_count || 0"
        @locate-rule="handleLocateRule"
        @locate-evidence="handleLocateEvidence"
        @open-discharge-prescription="handleOpenDischargePrescription"
        @open-discharge-record="handleOpenDischargeRecord"
        @submit-appeal="handleSubmitAppeal"
        @submit-rectification="handleSubmitRectification"
        @withdraw-action="handleWithdrawAction"
        @simulate-approve="handleSimulateApprove"
        @simulate-reject="handleSimulateReject"
        @mark-notification-read="demoStore.markNotificationRead"
        @mark-all-notifications-read="demoStore.markAllNotificationsRead"
        @dismiss-toast="clearToast"
        @open-toast="handleOpenToast"
        @open-demo-console="consoleMenuOpen = true"
        @load-previous-valid="loadPreviousValidResult"
        @return-latest="loadLatestResult()"
      />
    </div>
  </a-drawer>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { ArrowLeft, ChevronDown, Play, RotateCcw, Stethoscope } from 'lucide-vue-next'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { getLatestLuxian0609RecordResult } from '@/services/sichuan-rule-workspace-service'
import { useLocalAssistantRegistration } from '../../composables/useAssistantRegistry'
import QCRecordCompareWorkbench from '../../semantic-rules/components/QCRecordCompareWorkbench.vue'
import type { QCRecordResultFocus } from '../QCRecordResultComparisonDrawer.vue'
import {
  CAPTURE_FAILED_NOTICE,
  previousResultRequest,
  type PreviousResultRequest,
  type SingleRecordQcEvidence,
  type SingleRecordQcResultItem,
  type SingleRecordQcResultPayload,
} from '../single-record-result-model'
import EmrQcFloatingWidget from './EmrQcFloatingWidget.vue'
import type { EmrDemoTabKey, EmrDemoToastPayload } from './emrDemoTypes'
import { useEmrDemoStore } from './useEmrDemoStore'
import './emr-demo.css'

interface WorkbenchExposeHandle {
  locateRuleItem: (item: SingleRecordQcResultItem) => Promise<void>
  locateEvidence: (evidence: SingleRecordQcEvidence) => Promise<void>
  openDischargePrescription: (item: SingleRecordQcResultItem) => Promise<void>
  openDischargeRecord: (item: SingleRecordQcResultItem) => Promise<void>
}

const props = withDefaults(
  defineProps<{
    open: boolean
    focus: QCRecordResultFocus | null
    preloadedResult?: SingleRecordQcResultPayload | null
    preloadedRecordRef?: string
  }>(),
  {
    preloadedResult: null,
    preloadedRecordRef: '',
  },
)

const emit = defineEmits<{
  (event: 'close'): void
}>()

// 模拟 EMR 打开时自动登记局部助手，隐藏全站布局层常驻的“问数”悬浮入口，避免双悬浮球重叠。
useLocalAssistantRegistration(computed(() => props.open))

const workbenchRef = ref<WorkbenchExposeHandle | null>(null)
const floatingWidgetRef = ref<{ resetBallPosition: () => void } | null>(null)

const loading = ref(false)
const loadError = ref('')
const previousLookupNotice = ref('')
const latestResult = ref<SingleRecordQcResultPayload | null>(null)
const authorizedRecordRef = ref('')
const loadedIdentityKey = ref('')
const previousRequest = ref<PreviousResultRequest | undefined>()
const historyView = ref<PreviousResultRequest | undefined>()
const resultMode = ref<'ready' | 'not_found' | 'technical_error'>('not_found')

const SAFE_RECORD_REF_RE = /^rec_[0-9a-f]{24}$/i

const panelOpen = ref(true)
const activeTab = ref<EmrDemoTabKey>('issues')
const consoleMenuOpen = ref(false)
const activeToast = ref<EmrDemoToastPayload | null>(null)

let requestSequence = 0
let toastTimer: ReturnType<typeof setTimeout> | null = null

function identityKeyOf(focus: QCRecordResultFocus | null): string {
  if (!focus?.instituteId || !focus.patientId || !focus.visitId) return ''
  return `${focus.instituteId}|${focus.patientId}|${focus.visitId}`
}

const currentIdentityKey = computed(() => identityKeyOf(props.focus))

const savedJobId = computed(() => {
  if (
    resultMode.value !== 'ready' ||
    !currentIdentityKey.value ||
    loadedIdentityKey.value !== currentIdentityKey.value ||
    !authorizedRecordRef.value
  ) {
    return ''
  }
  return String(latestResult.value?.job_id || '').trim()
})

const widgetResultState = computed<'ready' | 'not_found' | 'technical_error' | 'loading'>(() => {
  if (loading.value) return 'loading'
  return resultMode.value
})

const demoStore = useEmrDemoStore({
  jobId: () => savedJobId.value,
  authorizedRecordRef: () => (savedJobId.value ? authorizedRecordRef.value : ''),
  items: () => (savedJobId.value ? latestResult.value?.items || [] : []),
})

const patientDemographicText = computed(() => {
  const parts: string[] = []
  if (props.focus?.patientSex) parts.push(props.focus.patientSex)
  if (typeof props.focus?.patientAge === 'number' && Number.isFinite(props.focus.patientAge)) {
    parts.push(`${props.focus.patientAge}岁`)
  }
  return parts.join(' · ')
})

const stayRangeText = computed(() => {
  const admit = String(props.focus?.admissionTime || '').trim().slice(0, 10)
  const discharge = String(props.focus?.dischargeTime || '').trim().slice(0, 10)
  if (admit && discharge) return `住院 ${admit} 至 ${discharge}`
  if (admit) return `入院 ${admit}`
  return ''
})

function clearToast() {
  activeToast.value = null
  if (toastTimer) {
    clearTimeout(toastTimer)
    toastTimer = null
  }
}

function showToast(payload?: EmrDemoToastPayload) {
  if (!payload) return
  clearToast()
  activeToast.value = payload
  toastTimer = setTimeout(() => {
    activeToast.value = null
    toastTimer = null
  }, 7000)
}

function resetLoadedState() {
  latestResult.value = null
  authorizedRecordRef.value = ''
  loadedIdentityKey.value = ''
  resultMode.value = 'not_found'
  loadError.value = ''
  previousLookupNotice.value = ''
  previousRequest.value = undefined
  historyView.value = undefined
}

function preserveLatestFailureWithHistoryNotice(
  notice: string,
  keepFallbackButton: boolean,
  fallbackBaseError: string,
) {
  historyView.value = undefined
  latestResult.value = null
  authorizedRecordRef.value = ''
  loadedIdentityKey.value = ''
  resultMode.value = 'technical_error'
  loadError.value = fallbackBaseError || CAPTURE_FAILED_NOTICE
  previousLookupNotice.value = notice
  if (!keepFallbackButton) {
    previousRequest.value = undefined
  }
}

function applyPayload(
  payload: SingleRecordQcResultPayload,
  identityKey: string,
  options: { preloadedRecordRef?: string; previous?: PreviousResultRequest; baseError?: string } = {},
) {
  const { preloadedRecordRef = '', previous, baseError = '' } = options

  if (payload.state === 'technical_error') {
    if (previous) {
      preserveLatestFailureWithHistoryNotice(
        '历史结果版本无法确认，未进入历史文书模式',
        false,
        baseError,
      )
      return
    }
    historyView.value = undefined
    latestResult.value = null
    authorizedRecordRef.value = ''
    loadedIdentityKey.value = ''
    resultMode.value = 'technical_error'
    loadError.value =
      payload.failure_stage === 'material_capture' || payload.failure_stage === 'material_preparation'
        ? CAPTURE_FAILED_NOTICE
        : '最近一次质控执行未完成，请核对任务状态。'
    previousLookupNotice.value = ''
    previousRequest.value = previousResultRequest({ success: true, data: payload })
    return
  }

  if (payload.state !== 'ready') {
    if (previous) {
      preserveLatestFailureWithHistoryNotice('暂无可查看的历史结果', false, baseError)
      return
    }
    historyView.value = undefined
    latestResult.value = null
    authorizedRecordRef.value = ''
    loadedIdentityKey.value = ''
    resultMode.value = 'not_found'
    loadError.value = ''
    previousLookupNotice.value = ''
    previousRequest.value = undefined
    return
  }

  // 与 QCRecordResultComparisonDrawer 保持一致的历史版本校验：未确认只读 previous_valid 绝不亮历史横幅。
  if (
    previous &&
    (payload.result_view !== 'previous_valid' ||
      payload.read_only !== true ||
      !payload.job_id ||
      payload.job_id === previous.anchorJobId ||
      !payload.items?.length)
  ) {
    preserveLatestFailureWithHistoryNotice(
      '历史结果版本无法确认，请返回最近一次重新查看',
      false,
      baseError,
    )
    return
  }

  // 历史结果只接受本次响应返回的合法 rec_<24位十六进制> 引用，绝不回退采用 focus.recordRef。
  const candidateRecordRef = previous
    ? String(payload.record_ref || '').trim()
    : String(payload.record_ref || preloadedRecordRef || '').trim()
  if (!SAFE_RECORD_REF_RE.test(candidateRecordRef)) {
    if (previous) {
      preserveLatestFailureWithHistoryNotice(
        '历史结果缺少有效的服务端授权引用，已停止进入历史文书模式',
        false,
        baseError,
      )
      return
    }
    historyView.value = undefined
    latestResult.value = null
    authorizedRecordRef.value = ''
    loadedIdentityKey.value = ''
    resultMode.value = 'technical_error'
    loadError.value = '该质控任务缺少有效的服务端授权引用，已停止展示'
    previousLookupNotice.value = ''
    previousRequest.value = undefined
    return
  }

  historyView.value = previous
  authorizedRecordRef.value = candidateRecordRef
  loadedIdentityKey.value = identityKey
  latestResult.value = payload
  resultMode.value = 'ready'
  loadError.value = ''
  previousLookupNotice.value = ''
  previousRequest.value = undefined
}

async function loadLatestResult(previous?: PreviousResultRequest) {
  const focus = props.focus
  const identityKey = identityKeyOf(focus)
  const sequence = ++requestSequence
  consoleMenuOpen.value = false
  clearToast()

  const preservedBaseError = previous ? loadError.value : ''
  if (!previous) {
    // 切换病历或加载最新结果前先清空上一病历结果与授权引用，杜绝新旧病例标识混传给文书组件。
    resetLoadedState()
  } else {
    // 查询历史结果时仅清理临时历史状态，保留已知的最新失败说明用于 404/校验失败时回显。
    historyView.value = undefined
    previousLookupNotice.value = ''
    latestResult.value = null
    authorizedRecordRef.value = ''
    loadedIdentityKey.value = ''
  }

  if (!identityKey || !focus) {
    loading.value = false
    return
  }

  if (!previous && props.preloadedResult && props.preloadedResult.state === 'ready') {
    loading.value = false
    applyPayload(props.preloadedResult, identityKey, {
      preloadedRecordRef: props.preloadedRecordRef,
    })
    return
  }

  loading.value = true
  try {
    const identity = {
      instituteId: focus.instituteId,
      patientId: focus.patientId,
      visitId: focus.visitId,
    }
    const response = previous
      ? await getLatestLuxian0609RecordResult(identity, previous)
      : await getLatestLuxian0609RecordResult(identity)
    if (sequence !== requestSequence) return
    if (!previous) previousRequest.value = previousResultRequest(response)
    if (!response.success || !response.data) {
      if (previous) {
        preserveLatestFailureWithHistoryNotice(
          response.status === 404
            ? '暂无可查看的历史结果'
            : response.message || '历史质控结果读取失败，请稍后重试',
          response.status !== 404,
          preservedBaseError,
        )
        return
      }
      historyView.value = undefined
      latestResult.value = null
      authorizedRecordRef.value = ''
      loadedIdentityKey.value = ''
      resultMode.value = response.status === 404 ? 'not_found' : 'technical_error'
      loadError.value = response.message || '读取质控结果失败'
      previousLookupNotice.value = ''
      return
    }
    applyPayload(response.data, identityKey, {
      previous,
      baseError: preservedBaseError,
    })
  } catch {
    if (sequence !== requestSequence) return
    if (previous) {
      preserveLatestFailureWithHistoryNotice(
        '历史质控结果读取失败，请稍后重试',
        true,
        preservedBaseError,
      )
      return
    }
    resetLoadedState()
    resultMode.value = 'technical_error'
    loadError.value = '读取质控结果失败，请稍后重试'
  } finally {
    if (sequence === requestSequence) {
      loading.value = false
    }
  }
}

function loadPreviousValidResult() {
  if (!previousRequest.value) return
  void loadLatestResult(previousRequest.value)
}

watch(
  () => [
    props.open,
    props.focus?.instituteId,
    props.focus?.patientId,
    props.focus?.visitId,
    props.focus?.recordRef,
    props.preloadedResult?.job_id,
  ],
  ([isOpen]) => {
    if (!isOpen) {
      requestSequence += 1
      loading.value = false
      consoleMenuOpen.value = false
      clearToast()
      resetLoadedState()
      return
    }
    panelOpen.value = true
    activeTab.value = 'issues'
    floatingWidgetRef.value?.resetBallPosition()
    void loadLatestResult()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  requestSequence += 1
  clearToast()
})

function handleLocateRule(item: SingleRecordQcResultItem) {
  void workbenchRef.value?.locateRuleItem(item)
}

function handleLocateEvidence(evidence: SingleRecordQcEvidence) {
  void workbenchRef.value?.locateEvidence(evidence)
}

function handleOpenDischargePrescription(item: SingleRecordQcResultItem) {
  void workbenchRef.value?.openDischargePrescription(item)
}

function handleOpenDischargeRecord(item: SingleRecordQcResultItem) {
  void workbenchRef.value?.openDischargeRecord(item)
}

function handleSubmitAppeal(ruleId: string, reason: string) {
  const result = demoStore.submitAppeal(ruleId, reason)
  if (!result.ok && result.message) {
    message.warning(result.message)
    return
  }
  message.success('已提交演示申诉')
}

function handleSubmitRectification(ruleId: string, note: string) {
  const result = demoStore.submitRectification(ruleId, note)
  if (!result.ok && result.message) {
    message.warning(result.message)
    return
  }
  message.success('已标记整改（演示态）')
}

function handleWithdrawAction(ruleId: string) {
  const result = demoStore.withdrawAction(ruleId)
  if (result.ok) {
    message.info('已撤回该条处理记录')
  }
}

function handleSimulateApprove(ruleId?: string) {
  const result = demoStore.simulateQcApprove(ruleId)
  if (!result.ok) {
    message.info(result.message || '当前没有待审批的申诉')
    return
  }
  showToast(result.toast)
}

function handleSimulateReject(ruleId?: string) {
  const result = demoStore.simulateQcReject(ruleId)
  if (!result.ok) {
    message.info(result.message || '当前病历暂无可驳回问题')
    return
  }
  showToast(result.toast)
}

function handleConsoleAction(action: 'reject' | 'approve' | 'urge' | 'collapse-ping' | 'reset') {
  consoleMenuOpen.value = false
  if (action === 'reject') {
    handleSimulateReject()
    return
  }
  if (action === 'approve') {
    handleSimulateApprove()
    return
  }
  if (action === 'urge') {
    const result = demoStore.simulateQcUrge()
    showToast(result.toast)
    return
  }
  if (action === 'collapse-ping') {
    panelOpen.value = false
    const result = demoStore.simulateQcUrge()
    showToast(result.toast)
    return
  }
  clearToast()
  demoStore.resetDemoState()
  message.success('已重置本病历演示状态')
}

function handleOpenToast(toast: EmrDemoToastPayload) {
  clearToast()
  panelOpen.value = true
  activeTab.value = 'notifications'
  if (toast.ruleId) {
    const target = demoStore.issues.value.find((item) => item.ruleId === toast.ruleId)
    if (target) {
      if (target.isDischargeMedicationRule) {
        handleOpenDischargeRecord(target.rawItem)
      } else if (target.evidences.length > 0) {
        handleLocateRule(target.rawItem)
      }
    }
  }
}
</script>
