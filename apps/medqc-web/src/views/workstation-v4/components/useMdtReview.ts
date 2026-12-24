import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import {
  archiveMdt,
  getMdtComparison,
  getMdtDraft,
  getMdtEvidence,
  MdtPrepareError,
  patchMdtBlock,
  reviewMdt,
  type MdtBlock,
  type MdtBlockAction,
  type MdtComparison,
  type MdtDraft,
  type MdtEvidence,
  type PanoramaCaseRef,
} from '@/services/mdt-material-service'
import { clinicalSourceForRequest, MDT_PATH, onClinicalSourceChange } from '@/utils/clinical-source'
import { buildCaseRecordKey } from '../utils/caseRecordKey'

type Input = { caseRef: PanoramaCaseRef; materialId: string }
type Dialog = 'edit' | 'delete' | 'sign' | 'archive' | 'evidence'
type ReadState<T> = { loading?: boolean; error?: string; data?: T }
type EvidenceState = ReadState<MdtEvidence[]> & {
  incomplete?: boolean
  requestedCount?: number
  missingCount?: number
}
const denied = '无权访问此材料。'
const MDT_OPINION_BLOCK_ID = 'b-opinion-1'

export function useMdtReview(props: Input) {
  const draft = shallowRef<MdtDraft>()
  const loading = ref(false)
  const failure = ref('')
  const busy = ref(false)
  const conflict = ref(false)
  const error = ref('')
  const dialog = ref<Dialog>()
  const editing = shallowRef<MdtBlock>()
  const input = ref('')
  const opinionText = ref('')
  const evidence = shallowRef<EvidenceState>()
  const comparison = shallowRef<ReadState<MdtComparison>>()
  let source: string | undefined
  let generation = 0
  let factIds: string[] = []
  let opinionSyncKey = ''

  const editable = computed(() =>
    Boolean(
      draft.value?.review_enabled &&
        !draft.value.history_only &&
        draft.value.status === 'draft' &&
        !draft.value.pending_director &&
        draft.value.permissions.can_edit &&
        !conflict.value,
    ),
  )
  // 已取消逐句待确认与疑错未阅签署阻断，仅保留权限、版本冲突、来源过时与整篇结构阻断。
  const signReason = computed(() => {
    const d = draft.value
    if (d?.history_only) return '历史材料只读，不能修改或签署。'
    if (!d || d.status !== 'draft') return '本版已锁定。'
    if (conflict.value) return '材料版本已变化，请重新加载。'
    if (d.blockers?.length) return d.blockers.join(' ')
    if (!d.review_enabled || !d.permissions.can_review)
      return d.pending_director ? '待另一位有权限的科主任复签。' : '当前账号无签署权限。'
    return ''
  })
  const canArchive = computed(
    () =>
      draft.value?.status === 'reviewed' &&
      draft.value.review_enabled &&
      !draft.value.history_only &&
      draft.value.permissions.can_archive &&
      !conflict.value,
  )
  const canEvidence = computed(() =>
    Boolean(
      draft.value &&
        !draft.value.history_only &&
        !draft.value.source_outdated &&
        draft.value.permissions.can_evidence !== false,
    ),
  )
  const canCompare = computed(
    () =>
      canEvidence.value && draft.value?.mode === 'replay' && draft.value.permissions?.can_compare,
  )
  const canRegenerate = computed(() =>
    Boolean(draft.value && !draft.value.history_only && draft.value.permissions.can_regenerate),
  )
  const canDelete = computed(
    () =>
      editable.value &&
      !!editing.value &&
      !!draft.value?.block_actions[editing.value.block_id]?.can_delete,
  )
  const serverOpinionText = computed(() => (draft.value?.content_json.mdt_opinion?.text ?? '').trim())
  const opinionDirty = computed(() => opinionText.value.trim() !== serverOpinionText.value)
  // 未保存离开保护独立于版本冲突状态，避免 409 锁定时因 editable=false 绕过保护而丢失医生本地意见。
  const hasUnsavedOpinion = computed(() =>
    Boolean(
      draft.value?.review_enabled &&
        !draft.value.history_only &&
        draft.value.status === 'draft' &&
        !draft.value.pending_director &&
        draft.value.permissions.can_edit &&
        opinionDirty.value,
    ),
  )

  function syncOpinionFromDraft(
    next?: MdtDraft,
    options?: { force?: boolean; preserveLocal?: boolean },
  ) {
    if (!next) {
      opinionSyncKey = ''
      opinionText.value = ''
      return
    }
    const nextMaterialKey = `${next.material_id}:${next.status}`
    const sameEditableMaterial = opinionSyncKey === nextMaterialKey && next.status === 'draft'
    if (options?.preserveLocal && sameEditableMaterial && !options?.force) {
      return
    }
    if (options?.force || opinionSyncKey !== nextMaterialKey || next.status !== 'draft') {
      opinionSyncKey = nextMaterialKey
      opinionText.value = next.content_json.mdt_opinion?.text ?? ''
    }
  }

  function setOpinionText(text: string) {
    opinionText.value = text
  }

  function close() {
    dialog.value = undefined
    editing.value = undefined
    input.value = ''
    evidence.value = undefined
    factIds = []
    error.value = ''
  }

  function clear(message = '') {
    generation++
    draft.value = undefined
    comparison.value = undefined
    conflict.value = false
    loading.value = false
    busy.value = false
    failure.value = message
    opinionSyncKey = ''
    opinionText.value = ''
    close()
  }

  function current(ticket = generation) {
    if (ticket !== generation) return false
    if (source === clinicalSourceForRequest(MDT_PATH)) return true
    clear('临床来源已变更，请重新进入病历。')
    return false
  }

  function forbidden(e: unknown, clearOnNotFound = true) {
    if (
      e instanceof MdtPrepareError &&
      ([401, 403].includes(e.status ?? 0) ||
        (clearOnNotFound && e.status === 404 && e.code !== 'mdt_item_missing'))
    ) {
      clear(denied)
      return true
    }
    return false
  }

  async function load() {
    clear()
    const ticket = generation
    source = clinicalSourceForRequest(MDT_PATH)
    loading.value = true
    try {
      const result = await getMdtDraft(props.caseRef, props.materialId)
      if (!current(ticket)) return
      if (result.material_id !== props.materialId) {
        clear(denied)
        return
      }
      if (!result.review_enabled) {
        clear('材料审核尚未开放，请返回速读。')
        return
      }
      draft.value = result
      syncOpinionFromDraft(result, { force: true })
    } catch (e) {
      if (current(ticket) && !forbidden(e))
        failure.value =
          e instanceof MdtPrepareError && e.status === 404 ? denied : '读取材料失败，请重试。'
    } finally {
      if (ticket === generation) loading.value = false
    }
  }

  watch(
    [
      () => props.materialId,
      () =>
        buildCaseRecordKey(
          props.caseRef.institute_id,
          props.caseRef.patient_id,
          props.caseRef.visit_id,
        ),
    ],
    load,
    { immediate: true },
  )
  function checkSource() {
    current()
  }
  let offSource: (() => void) | undefined
  onMounted(() => {
    offSource = onClinicalSourceChange(checkSource)
    window.addEventListener('popstate', checkSource)
    window.addEventListener('focus', checkSource)
  })
  onBeforeUnmount(() => {
    offSource?.()
    window.removeEventListener('popstate', checkSource)
    window.removeEventListener('focus', checkSource)
    clear()
  })

  async function submit(
    request: (d: MdtDraft) => Promise<MdtDraft>,
    forceOpinionSync = false,
  ): Promise<boolean> {
    const d = draft.value
    if (!d || d.history_only || busy.value || conflict.value || !current()) return false
    const ticket = generation
    busy.value = true
    error.value = ''
    try {
      const result = await request(d)
      if (!current(ticket)) return false
      if (result.material_id !== d.material_id || !result.review_enabled) {
        clear(denied)
        return false
      }
      const preserveLocal = !forceOpinionSync && opinionDirty.value
      draft.value = result
      syncOpinionFromDraft(result, { force: forceOpinionSync, preserveLocal })
      comparison.value = undefined
      close()
      return true
    } catch (e) {
      if (!current(ticket) || forbidden(e)) return false
      if (e instanceof MdtPrepareError && e.status === 409) conflict.value = true
      else error.value = '操作未完成，请核对后重试。'
      return false
    } finally {
      if (ticket === generation) busy.value = false
    }
  }

  function edit(block: MdtBlock) {
    if (!editable.value || busy.value || !current()) return
    error.value = ''
    editing.value = block
    input.value = block.text
    dialog.value = 'edit'
  }

  function patch(block: MdtBlock, action: MdtBlockAction) {
    if (!editable.value) return
    const rules = draft.value?.block_actions[block.block_id]
    if (action.action === 'delete' && !rules?.can_delete) return
    return submit((d) =>
      patchMdtBlock(props.caseRef, d.material_id, d.revision, block.block_id, action),
    )
  }

  function saveOpinion(text = opinionText.value): Promise<boolean> {
    if (!editable.value) return Promise.resolve(false)
    opinionText.value = text
    return submit(
      (d) =>
        patchMdtBlock(props.caseRef, d.material_id, d.revision, MDT_OPINION_BLOCK_ID, {
          action: 'edit',
          text: text.trim(),
        }),
      true,
    )
  }

  async function signWithAutoSaveOpinion() {
    const initial = draft.value
    if (!initial || initial.history_only || busy.value || conflict.value || signReason.value || !current()) {
      return
    }
    const ticket = generation
    busy.value = true
    error.value = ''
    let active = initial
    let savedOpinionNow = false
    try {
      const pendingText = opinionText.value.trim()
      const currentServerText = (active.content_json.mdt_opinion?.text ?? '').trim()
      if (pendingText !== currentServerText) {
        const saved = await patchMdtBlock(
          props.caseRef,
          active.material_id,
          active.revision,
          MDT_OPINION_BLOCK_ID,
          { action: 'edit', text: pendingText },
        )
        if (!current(ticket)) return
        if (saved.material_id !== active.material_id || !saved.review_enabled) {
          clear(denied)
          return
        }
        active = saved
        draft.value = saved
        syncOpinionFromDraft(saved, { force: true })
        savedOpinionNow = true
      }
      const signed = await reviewMdt(props.caseRef, active.material_id, active.revision)
      if (!current(ticket)) return
      if (signed.material_id !== active.material_id || !signed.review_enabled) {
        clear(denied)
        return
      }
      draft.value = signed
      syncOpinionFromDraft(signed, { force: true })
      comparison.value = undefined
      close()
    } catch (e) {
      if (!current(ticket) || forbidden(e)) return
      if (e instanceof MdtPrepareError && e.status === 409) {
        conflict.value = true
      } else {
        error.value = savedOpinionNow
          ? '讨论意见已保存，但整篇签署未完成，请核对后重试。'
          : '讨论意见保存失败，整篇签署已中止，请核对后重试。'
      }
    } finally {
      if (ticket === generation) busy.value = false
    }
  }

  function commit() {
    if (dialog.value === 'sign' && !signReason.value) return signWithAutoSaveOpinion()
    if (dialog.value === 'archive' && canArchive.value)
      return submit((d) => archiveMdt(props.caseRef, d.material_id, d.revision))
    if (!editing.value) return
    if (dialog.value === 'delete' && canDelete.value)
      return patch(editing.value, { action: 'delete' })
    if (dialog.value === 'edit' && input.value.trim())
      return patch(editing.value, { action: 'edit', text: input.value.trim() })
    return undefined
  }

  async function readEvidence(ids = factIds) {
    if (!canEvidence.value || !ids.length || !current()) return
    factIds = ids
    dialog.value = 'evidence'
    const request = (evidence.value = { loading: true })
    try {
      const result = await getMdtEvidence(props.caseRef, props.materialId, ids)
      if (evidence.value === request && current()) {
        const returnedItems = Array.isArray(result?.items) ? result.items : []
        evidence.value = {
          data: returnedItems,
          incomplete: Boolean(result?.incomplete),
          requestedCount: result?.requestedCount ?? ids.length,
          missingCount: result?.missingCount ?? 0,
        }
      }
    } catch (e) {
      if (evidence.value === request && current() && !forbidden(e))
        evidence.value =
          e instanceof MdtPrepareError && e.status === 404 ? {} : { error: '原文读取失败。' }
    }
  }

  async function readComparison(open: boolean) {
    if (!open) {
      comparison.value = undefined
      return
    }
    if (!canCompare.value || !current()) return
    const request = (comparison.value = { loading: true })
    try {
      const result = await getMdtComparison(props.caseRef, props.materialId)
      if (comparison.value === request && current()) comparison.value = { data: result }
    } catch (e) {
      if (
        comparison.value === request &&
        current() &&
        !forbidden(e, e instanceof MdtPrepareError && e.code === 'mdt_material_unavailable')
      )
        comparison.value =
          e instanceof MdtPrepareError && e.status === 404 ? {} : { error: '会诊意见读取失败。' }
    }
  }

  return {
    current,
    forbidden,
    draft,
    loading,
    failure,
    busy,
    conflict,
    error,
    dialog,
    editing,
    input,
    opinionText,
    opinionDirty,
    hasUnsavedOpinion,
    evidence,
    comparison,
    editable,
    signReason,
    canArchive,
    canEvidence,
    canCompare,
    canRegenerate,
    canDelete,
    close,
    load,
    edit,
    setOpinionText,
    saveOpinion,
    commit,
    readEvidence,
    readComparison,
  }
}
