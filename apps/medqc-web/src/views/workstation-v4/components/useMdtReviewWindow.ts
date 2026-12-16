import { nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { clinicalSourceForRequest, MDT_PATH, onClinicalSourceChange } from '@/utils/clinical-source'
import type { PanoramaCaseRef } from '@/services/mdt-material-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'

export interface MdtRegeneration {
  materialId: string
  revision: number
  hintId: string
}

export function mdtCaseKey(patient?: PanoramaCaseRef) {
  return patient && buildCaseRecordKey(patient.institute_id, patient.patient_id, patient.visit_id)
}

export const MDT_HANDOFF_CHANNEL = 'medqc:mdt-handoff'

const PENDING_BROADCAST_TTL_MS = 60_000

function nextSessionId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `mdt-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function openBroadcastChannel() {
  return typeof BroadcastChannel === 'function' ? new BroadcastChannel(MDT_HANDOFF_CHANNEL) : null
}

// 保留三个宿主原有的病例、页签、抽屉和滚动位置。三键只经同源窗口握手传递，
// 不写入 URL 或浏览器存储。优先 window.opener 直连；在 Electron/嵌入式 WebView
// 屏蔽 opener 或 window.open 返回值时，降级到同源内存 BroadcastChannel 握手。
// 刷新子窗口时重新核对宿主，关闭宿主或切换病例/来源即撤销关联。
export function useMdtReviewWindow(patient: () => PanoramaCaseRef | undefined) {
  const mdtOpen = ref(false)
  const windowError = ref('')
  const regeneration = shallowRef<MdtRegeneration>()
  let trigger: HTMLElement | null = null
  let child: Window | null = null
  let channel: BroadcastChannel | null = null
  let channelConnected = false
  let pendingTimer: ReturnType<typeof setTimeout> | undefined
  let materialId = ''
  let sessionId = ''
  let source: string | undefined

  function closeChannel() {
    clearTimeout(pendingTimer)
    pendingTimer = undefined
    if (channel) {
      channel.onmessage = null
      channel.close()
      channel = null
    }
    channelConnected = false
  }

  function disconnect() {
    child?.postMessage({ type: 'mdt:disconnect', materialId }, location.origin)
    if (channel && materialId && sessionId) {
      channel.postMessage({ type: 'mdt:disconnect', materialId, sessionId })
    }
    child = null
    closeChannel()
    materialId = ''
    sessionId = ''
    source = undefined
    mdtOpen.value = false
    regeneration.value = undefined
    windowError.value = ''
  }

  function setup(event: MouseEvent) {
    trigger = event.currentTarget as HTMLElement
    regeneration.value = undefined
    windowError.value = ''
    mdtOpen.value = true
  }

  // 仅在用户主动关闭设置或从审核页返回时复位，打开新窗口或切换病例时不抢焦点。
  function restoreTrigger() {
    void nextTick(() => {
      if (!mdtOpen.value && trigger?.isConnected) trigger.focus({ preventScroll: true })
    })
  }

  function closeSetup() {
    mdtOpen.value = false
    restoreTrigger()
  }

  function handleBack(data: { revision?: unknown; hintId?: unknown; caseKey?: unknown }, reply: () => void) {
    const current = patient()
    if (!current || data.caseKey !== mdtCaseKey(current)) return
    const currentMaterialId = materialId
    reply()
    child = null
    closeChannel()
    materialId = ''
    sessionId = ''
    source = undefined
    window.focus()
    if (Number.isInteger(data.revision) && typeof data.hintId === 'string') {
      regeneration.value = {
        materialId: currentMaterialId,
        revision: data.revision as number,
        hintId: data.hintId,
      }
      mdtOpen.value = true
    } else {
      restoreTrigger()
    }
  }

  function bindBroadcastChannel() {
    const bc = openBroadcastChannel()
    if (!bc) return
    channel = bc
    channelConnected = false
    pendingTimer = setTimeout(() => {
      if (!channelConnected) closeChannel()
    }, PENDING_BROADCAST_TTL_MS)
    bc.onmessage = ({ data }: MessageEvent) => {
      if (!materialId || !sessionId || data?.materialId !== materialId) return
      if (data.type !== 'mdt:ready' && data.type !== 'mdt:back') return
      if (data.type === 'mdt:back' && data.sessionId !== sessionId) return
      const current = patient()
      if (!current || source !== clinicalSourceForRequest(MDT_PATH) || data.source !== source) {
        disconnect()
        return
      }
      if (data.type === 'mdt:ready') {
        clearTimeout(pendingTimer)
        pendingTimer = undefined
        channelConnected = true
        mdtOpen.value = false
        windowError.value = ''
        bc.postMessage({
          type: 'mdt:case',
          materialId,
          sessionId,
          source,
          caseRef: { ...current },
        })
        return
      }
      handleBack(data, () => {
        bc.postMessage({ type: 'mdt:returned', materialId, sessionId })
      })
    }
  }

  function review(id: string) {
    const nextSource = clinicalSourceForRequest(MDT_PATH)
    if (!mdtCaseKey(patient()) || !nextSource || !/^[\w-]+$/u.test(id)) {
      windowError.value = '病例或来源已变更，请重新进入病历。'
      return
    }
    const tab = window.open(
      '/workstation-v5/mdt-materials/' + id + '?source_id=' + nextSource,
      '_blank',
    )
    if (!tab) {
      // 既保留弹窗拦截提示，又为嵌入式 WebView（打开了页签但屏蔽 window.open 返回值）预留同源内存回退。
      closeChannel()
      child = null
      materialId = id
      sessionId = nextSessionId()
      source = nextSource
      bindBroadcastChannel()
      windowError.value = '审核页未打开，请允许本站弹出窗口后重试。'
      return
    }
    disconnect()
    materialId = id
    sessionId = nextSessionId()
    source = nextSource
    child = tab
    bindBroadcastChannel()
  }

  function receive({ origin, source: sender, data }: MessageEvent) {
    if (!child || origin !== location.origin || sender !== child || data?.materialId !== materialId)
      return
    const current = patient()
    if (!current || source !== clinicalSourceForRequest(MDT_PATH) || data.source !== source) {
      disconnect()
      return
    }
    if (data.type === 'mdt:ready') {
      // 直连 opener 通道畅通时关闭多余的 BroadcastChannel 回退监听。
      closeChannel()
      child.postMessage({ type: 'mdt:case', materialId, source, caseRef: { ...current } }, origin)
      return
    }
    if (data.type !== 'mdt:back') return
    handleBack(data, () => {
      child?.postMessage({ type: 'mdt:returned', materialId }, origin)
    })
  }

  watch(() => mdtCaseKey(patient()), disconnect, { flush: 'sync' })
  function checkSource() {
    if ((child || channel) && source !== clinicalSourceForRequest(MDT_PATH)) disconnect()
  }
  const unsubscribe = onClinicalSourceChange(checkSource)
  onMounted(() => {
    window.addEventListener('popstate', checkSource)
    window.addEventListener('message', receive)
    window.addEventListener('pagehide', disconnect)
  })
  onBeforeUnmount(() => {
    unsubscribe()
    window.removeEventListener('popstate', checkSource)
    disconnect()
    window.removeEventListener('message', receive)
    window.removeEventListener('pagehide', disconnect)
  })

  return { mdtOpen, regeneration, windowError, setup, closeSetup, review }
}
