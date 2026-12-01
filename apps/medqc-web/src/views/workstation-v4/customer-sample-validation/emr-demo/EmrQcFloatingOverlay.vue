<template>
  <EmrQcFloatingWidget
    ref="floatingWidgetRef"
    :open="panelOpen"
    :active-tab="activeTab"
    :console-menu-open="consoleMenuOpen"
    :issues="demoStore.issues.value"
    :metrics="demoStore.metrics.value"
    :notifications="demoStore.notifications.value"
    :toast="activeToast"
    result-state="ready"
    :expected-rule-count="expectedRuleCount"
    @update:open="handleUpdatePanelOpen"
    @update:active-tab="activeTab = $event"
    @toggle-console-menu="consoleMenuOpen = !consoleMenuOpen"
    @close-console-menu="consoleMenuOpen = false"
    @console-action="handleConsoleAction"
    @locate-rule="emit('locate-rule', $event)"
    @locate-evidence="emit('locate-evidence', $event)"
    @open-discharge-prescription="emit('open-discharge-prescription', $event)"
    @open-discharge-record="emit('open-discharge-record', $event)"
    @submit-appeal="handleSubmitAppeal"
    @submit-rectification="handleSubmitRectification"
    @withdraw-action="handleWithdrawAction"
    @simulate-approve="handleSimulateApprove"
    @simulate-reject="handleSimulateReject"
    @mark-notification-read="demoStore.markNotificationRead"
    @mark-all-notifications-read="demoStore.markAllNotificationsRead"
    @open-toast="handleOpenToast"
    @dismiss-toast="clearToast"
  />
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { useLocalAssistantRegistration } from '../../composables/useAssistantRegistry'
import type {
  SingleRecordQcEvidence,
  SingleRecordQcResultItem,
} from '../single-record-result-model'
import EmrQcFloatingWidget from './EmrQcFloatingWidget.vue'
import type { EmrDemoTabKey, EmrDemoToastPayload } from './emrDemoTypes'
import { useEmrDemoStore } from './useEmrDemoStore'

export type EmrDemoConsoleAction = 'reject' | 'approve' | 'urge' | 'collapse-ping' | 'reset'

const props = withDefaults(
  defineProps<{
    open: boolean
    jobId: string
    recordRef: string
    items: SingleRecordQcResultItem[]
    expectedRuleCount?: number
  }>(),
  {
    expectedRuleCount: 0,
  },
)

const emit = defineEmits<{
  (event: 'locate-rule', item: SingleRecordQcResultItem): void
  (event: 'locate-evidence', evidence: SingleRecordQcEvidence): void
  (event: 'open-discharge-prescription', item: SingleRecordQcResultItem): void
  (event: 'open-discharge-record', item: SingleRecordQcResultItem): void
}>()

// 查看病历结果内置质控悬浮球时，自动让布局层的全站悬浮球让位，避免右侧双球叠压。
useLocalAssistantRegistration(computed(() => props.open))

const floatingWidgetRef = ref<InstanceType<typeof EmrQcFloatingWidget> | null>(null)
// 默认收起为贴边悬浮球，点击悬浮球再展开「病案质控助手 · EMR 插件」提醒页面。
const panelOpen = ref(false)
const activeTab = ref<EmrDemoTabKey>('issues')
const consoleMenuOpen = ref(false)
const activeToast = ref<EmrDemoToastPayload | null>(null)
let toastTimer: ReturnType<typeof setTimeout> | null = null

const demoStore = useEmrDemoStore({
  jobId: computed(() => props.jobId),
  authorizedRecordRef: computed(() => props.recordRef),
  items: computed(() => props.items),
})

function clearToast() {
  if (toastTimer) {
    clearTimeout(toastTimer)
    toastTimer = null
  }
  activeToast.value = null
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

function handleUpdatePanelOpen(nextOpen: boolean) {
  panelOpen.value = nextOpen
  if (!nextOpen) {
    consoleMenuOpen.value = false
  }
}

watch(
  () => [props.open, props.jobId, props.recordRef],
  ([isOpen]) => {
    panelOpen.value = false
    activeTab.value = 'issues'
    consoleMenuOpen.value = false
    clearToast()
    if (isOpen) {
      floatingWidgetRef.value?.resetBallPosition()
    }
  },
)

onBeforeUnmount(() => {
  clearToast()
})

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

function handleConsoleAction(action: EmrDemoConsoleAction) {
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
  consoleMenuOpen.value = false
  panelOpen.value = true
  activeTab.value = 'notifications'
  if (toast.ruleId) {
    const target = demoStore.issues.value.find((item) => item.ruleId === toast.ruleId)
    if (target) {
      if (target.isDischargeMedicationRule) {
        emit('open-discharge-record', target.rawItem)
      } else if (target.evidences.length > 0) {
        emit('locate-rule', target.rawItem)
      }
    }
  }
}
</script>
