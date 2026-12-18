import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import {
  acknowledgeMdtAlert,
  archiveMdt,
  confirmMdtSection,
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
  const evidence = shallowRef<EvidenceState>()
  const comparison = shallowRef<ReadState<MdtComparison>>()
  let source: string | undefined
  let generation = 0
  let factIds: string[] = []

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
  const signReason = computed(() => {
    const d = draft.value
    if (d?.history_only) return '历史材料只读，不能修改或签署。'
    if (!d || d.status !== 'draft') return '本版已锁定。'
    if (conflict.value) return '材料版本已变化，请重新加载。'
    if (d.blockers?.length) return d.blockers.join(' ')
    if (d.stats_json.pending_count || d.stats_json.unread_alerts)
      return '请先核对全部待确认句，并逐条阅读疑错异常。'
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

  // 写操作串行执行。任何一项提交均以提交前的版本为准，只用服务端复验后的整稿替换。
  async function submit(request: (d: MdtDraft) => Promise<MdtDraft>) {
    const d = draft.value
    if (!d || d.history_only || busy.value || conflict.value || !current()) return
    const ticket = generation
    busy.value = true
    error.value = ''
    try {
      const result = await request(d)
      if (!current(ticket)) return
      if (result.material_id !== d.material_id || !result.review_enabled) {
        clear(denied)
        return
      }
      draft.value = result
      comparison.value = undefined
      close()
    } catch (e) {
      if (!current(ticket) || forbidden(e)) return
      if (e instanceof MdtPrepareError && e.status === 409) conflict.value = true
      else error.value = '操作未完成，请核对后重试。'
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
    if (
      action.action === 'confirm' &&
      (block.verification_issues.includes('directive_unverified') ||
        !rules?.confirmable_issues.includes(action.issue))
    )
      return
    if (action.action === 'delete' && !rules?.can_delete) return
    return submit((d) =>
      patchMdtBlock(props.caseRef, d.material_id, d.revision, block.block_id, action),
    )
  }
  function confirmIssue(block: MdtBlock, issue: string) {
    return patch(block, { action: 'confirm', issue })
  }
  function acknowledge(id: string) {
    if (editable.value && id)
      return submit((d) => acknowledgeMdtAlert(props.caseRef, d.material_id, d.revision, id))
    return undefined
  }
  function confirmSection(sectionId: string) {
    if (!editable.value || !sectionId) return undefined
    const action = draft.value?.section_actions?.[sectionId]
    if (!action?.can_confirm || !action.pending_block_ids.length) return undefined
    return submit((d) =>
      confirmMdtSection(
        props.caseRef,
        d.material_id,
        d.revision,
        sectionId,
        action.pending_block_ids,
      ),
    )
  }
  function commit() {
    if (dialog.value === 'sign' && !signReason.value)
      return submit((d) => reviewMdt(props.caseRef, d.material_id, d.revision))
    if (dialog.value === 'archive' && canArchive.value)
      return submit((d) => archiveMdt(props.caseRef, d.material_id, d.revision))
    if (!editing.value) return
    if (dialog.value === 'delete' && canDelete.value)
      return patch(editing.value, { action: 'delete' })
    if (dialog.value === 'edit' && input.value.trim())
      return patch(editing.value, { action: 'edit', text: input.value.trim() })
    return undefined
  }

  // 原文与回放分别按需读取，关闭即释放。引用对象同时作为请求令牌，防止重开时迟到回填。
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
    evidence,
    comparison,
    editable,
    signReason,
    canArchive,
    canRegenerate,
    canEvidence,
    canCompare,
    canDelete,
    close,
    load,
    edit,
    confirmIssue,
    confirmSection,
    acknowledge,
    commit,
    readEvidence,
    readComparison,
  }
}
