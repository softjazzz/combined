<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import type { MdtDraft, PanoramaCaseRef } from '@/services/mdt-material-service'
import { clinicalSourceForRequest, MDT_PATH } from '@/utils/clinical-source'
import { mdtCaseKey } from './components/useMdtReviewWindow'
import MdtMaterialView from './MdtMaterialView.vue'

const props = defineProps<{ materialId: string }>()
const host = window.opener as Window | null
const caseRef = shallowRef<PanoramaCaseRef>()
const waiting = ref(Boolean(host && !host.closed))
const source = clinicalSourceForRequest(MDT_PATH)
let timer: ReturnType<typeof setTimeout>

function deny() {
  caseRef.value = undefined
  waiting.value = false
  clearTimeout(timer)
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
  deny()
  if (
    source &&
    source === data.source &&
    source === clinicalSourceForRequest(MDT_PATH) &&
    mdtCaseKey(data.caseRef)
  ) {
    caseRef.value = data.caseRef
  }
}

function back(draft?: MdtDraft, hintId?: string) {
  if (!host || host.closed || !caseRef.value || source !== clinicalSourceForRequest(MDT_PATH)) {
    deny()
    return
  }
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
}

onMounted(() => {
  if (!host || host.closed) return
  window.addEventListener('message', receive)
  timer = setTimeout(deny, 3000)
  host.postMessage({ type: 'mdt:ready', materialId: props.materialId, source }, location.origin)
})
onBeforeUnmount(() => {
  clearTimeout(timer)
  window.removeEventListener('message', receive)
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
