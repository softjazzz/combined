import { computed, getCurrentInstance, inject, onScopeDispose, provide, watch, type InjectionKey, type Ref } from 'vue'
import { type Pinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'
import type { WardDailyNoteType, WardCaseRef } from '@/services/ward-assistant-service'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'

interface PendingNoteInput {
  supplement: string
  seniorName: string
  seniorOpinion: string
  selectedIds: string[]
  catalogVersion: string
}

// 仅保留本页尚未提交的输入，不把病历写入浏览器存储或全局 store。
function createWardNoteSession(sourceRevision: Readonly<Ref<number | undefined>>) {
  const pinia: Pinia | undefined = getCurrentInstance()?.appContext.config.globalProperties.$pinia
  const auth = pinia ? useAuthStore(pinia) : null
  const actor = computed(() => {
    const id = String(auth?.user?.id ?? '').trim()
    return id && id !== 'unknown' ? id : auth?.user?.email?.trim() || ''
  })
  const pending = new Map<string, PendingNoteInput>()
  const clear = () => pending.clear()
  watch([actor, sourceRevision], clear, { flush: 'sync' })
  onScopeDispose(clear)
  function keyFor(patient: WardCaseRef, source: string, date: string, type: WardDailyNoteType) {
    const key = buildCaseRecordKey(patient.institute_id, patient.patient_id, patient.visit_id)
    if (!actor.value || !key || !source || !date) return ''
    return JSON.stringify([actor.value, source, key, date, type])
  }
  return { actor, pending, keyFor }
}

const sessionKey: InjectionKey<ReturnType<typeof createWardNoteSession>> = Symbol('ward-note-session')

export function provideWardNoteSession(sourceRevision: Readonly<Ref<number>>) {
  const session = createWardNoteSession(sourceRevision)
  provide(sessionKey, session)
  return session.actor
}

export function useWardNoteSession(sourceRevision: Readonly<Ref<number | undefined>>) {
  return inject(sessionKey, () => createWardNoteSession(sourceRevision), true)
}
