<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import type { MdtDraft, PanoramaCaseRef } from '@/services/mdt-material-service'
import { clinicalSourceForRequest, MDT_PATH } from '@/utils/clinical-source'
import { mdtCaseKey, MDT_HANDOFF_CHANNEL } from './components/useMdtReviewWindow'
import MdtMaterialView from './MdtMaterialView.vue'

const props = defineProps<{ materialId: string }>()
const host = window.opener as Window | null
const hasOpener = Boolean(host && !host.closed)
const caseRef = shallowRef<PanoramaCaseRef>()
const waiting = ref(hasOpener)
const source = clinicalSourceForRequest(MDT_PATH)
let timer: ReturnType<typeof setTimeout> | undefined
let channel: BroadcastChannel | null = null
let broadcastAwaiting = false
let boundSessionId = ''

function closeChannel() {
  if (channel) {
    channel.onmessage = null
    channel.close()
    channel = null
  }
  broadcastAwaiting = false
  boundSessionId = ''
}

function deny() {
  caseRef.value = undefined
  waiting.value = false
  clearTimeout(timer)
  timer = undefined
  closeChannel()
}

function acceptCase(data: { source?: unknown; caseRef?: PanoramaCaseRef }) {
  if (
    source &&
    source === data.source &&
    source === clinicalSourceForRequest(MDT_PATH) &&
    mdtCaseKey(data.caseRef)
  ) {
    caseRef.value = data.caseRef
    return true
  }
  return false
}

function receive({ origin, source: sender, data }: MessageEvent) {
  if (
    !host ||
    origin !== location.origin ||
    sender !== host ||
    data?.materialId !== props.materialId
  )
    return
  if (data.type === 'mdt:disconnect') deny()
  if (data.type === 'mdt:returned') {
    deny()
    window.close()
  }
  if (data.type !== 'mdt:case' || !waiting.value) return
  waiting.value = false
  clearTimeout(timer)
  timer = undefined
  if (!acceptCase(data)) {
    caseRef.value = undefined
  }
}

function receiveBroadcast({ data }: MessageEvent) {
  if (!channel || data?.materialId !== props.materialId) return
  if (data.type === 'mdt:disconnect') {
    if (!boundSessionId || data.sessionId === boundSessionId) deny()
    return
  }
  if (data.type === 'mdt:returned') {
    if (boundSessionId && data.sessionId === boundSessionId) {
      deny()
      window.close()
    }
    return
  }
  if (data.type !== 'mdt:case' || !broadcastAwaiting || typeof data.sessionId !== 'string' || !data.sessionId)
    return
  broadcastAwaiting = false
  clearTimeout(timer)
  timer = undefined
  if (acceptCase(data)) {
    boundSessionId = data.sessionId
  } else {
    deny()
  }
}

function back(draft?: MdtDraft, hintId?: string) {
  if (!caseRef.value || source !== clinicalSourceForRequest(MDT_PATH)) {
    deny()
    return
  }
  if (host && !host.closed) {
    host.postMessage(
      {
        type: 'mdt:back',
        materialId: props.materialId,
        source,
        caseKey: mdtCaseKey(caseRef.value),
        revision: draft?.revision,
        hintId,
      },
      location.origin,
    )
    host.focus()
    return
  }
  if (channel && boundSessionId) {
    channel.postMessage({
      type: 'mdt:back',
      materialId: props.materialId,
      sessionId: boundSessionId,
      source,
      caseKey: mdtCaseKey(caseRef.value),
      revision: draft?.revision,
      hintId,
    })
    return
  }
  deny()
}

onMounted(() => {
  if (host && !host.closed) {
    window.addEventListener('message', receive)
    timer = setTimeout(deny, 3000)
    host.postMessage({ type: 'mdt:ready', materialId: props.materialId, source }, location.origin)
    return
  }
  if (typeof BroadcastChannel !== 'function' || !source) return
  channel = new BroadcastChannel(MDT_HANDOFF_CHANNEL)
  broadcastAwaiting = true
  channel.onmessage = receiveBroadcast
  timer = setTimeout(deny, 3000)
  channel.postMessage({ type: 'mdt:ready', materialId: props.materialId, source })
})
onBeforeUnmount(() => {
  clearTimeout(timer)
  window.removeEventListener('message', receive)
  closeChannel()
})
</script>

<template>
  <MdtMaterialView
    v-if="caseRef"
    :case-ref="caseRef"
    :material-id="materialId"
    @back="back()"
    @regenerate="back"
  />
  <div
    v-else
    class="mq-card"
    role="status"
  >
    {{ waiting ? '正在核对速读病例…' : '无权访问此材料，请从病历速读重新进入。' }}
  </div>
</template>
