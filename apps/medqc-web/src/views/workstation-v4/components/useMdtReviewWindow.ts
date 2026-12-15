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

// 保留三个宿主原有的病例、页签、抽屉和滚动位置。三键只经同源窗口握手传递，
// 不写入 URL 或浏览器存储。刷新子窗口时重新核对宿主，关闭宿主即撤销关联。
export function useMdtReviewWindow(patient: () => PanoramaCaseRef | undefined) {
  const mdtOpen = ref(false)
  const windowError = ref('')
  const regeneration = shallowRef<MdtRegeneration>()
  let trigger: HTMLElement | null = null
  let child: Window | null = null
  let materialId = ''
  let source: string | undefined

  function disconnect() {
    child?.postMessage({ type: 'mdt:disconnect', materialId }, location.origin)
    child = null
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
      windowError.value = '审核页未打开，请允许本站弹出窗口后重试。'
      return
    }
    disconnect()
    materialId = id
    source = nextSource
    child = tab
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
      child.postMessage({ type: 'mdt:case', materialId, source, caseRef: { ...current } }, origin)
      return
    }
    if (data.type !== 'mdt:back' || data.caseKey !== mdtCaseKey(current)) return
    child.postMessage({ type: 'mdt:returned', materialId }, origin)
    child = null
    window.focus()
    if (Number.isInteger(data.revision) && typeof data.hintId === 'string') {
      regeneration.value = { materialId, revision: data.revision, hintId: data.hintId }
      mdtOpen.value = true
    } else {
      restoreTrigger()
    }
  }

  watch(() => mdtCaseKey(patient()), disconnect, { flush: 'sync' })
  function checkSource() {
    if (child && source !== clinicalSourceForRequest(MDT_PATH)) disconnect()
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
