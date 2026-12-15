import { computed, onBeforeUnmount, ref, shallowRef, type Ref } from 'vue'
import {
  listMdtVersions,
  MdtPrepareError,
  submitMdt,
  suggestMdt,
  type MdtInputs,
  type MdtJobRef,
  type MdtSuggestion,
  type MdtVersion,
  type PanoramaCaseRef,
  type PreparedCase,
} from '@/services/mdt-material-service'

export interface MdtQuestion {
  key: number
  text: string
  requestId?: string
  aiOriginal?: string
  previous?: MdtQuestion
}
export interface MdtOffer extends MdtSuggestion {
  kind: '新增讨论点' | '完善讨论点' | '拟请科室'
  edited: string
  editing: boolean
  target?: number
}
export interface MdtSelection extends MdtJobRef {
  cutoff_time: string
  mode: MdtInputs['mode']
  status?: MdtVersion['status']
}

interface Form {
  caseRef: () => PanoramaCaseRef
  prepared: Ref<PreparedCase | undefined>
  questions: Ref<MdtQuestion[]>
  departments: Ref<string[]>
  scene: Ref<MdtInputs['scene']>
  length: Ref<MdtInputs['length']>
  confirmed: Ref<boolean>
  newKey: () => number
  sourceUnchanged: () => boolean
  handleError: (error: unknown) => boolean
}

// 管理当前病例和取材范围内的候选与任务。每类在途请求用独立序号隔离。
export function useMdtGeneration(form: Form) {
  const { prepared, questions, departments, confirmed } = form
  const enabled = computed(
    () => prepared.value?.generation_enabled === true && Boolean(prepared.value.source_token),
  )
  const inputError = computed(() => {
    if (questions.value.some((q) => q.text.trim().length > 500)) return '讨论点每条最多 500 字。'
    if (
      departments.value.length > 20 ||
      departments.value.some((d) => !d.trim() || d.trim().length > 64)
    )
      return '最多 20 个科室，每个科室名称为 1–64 字。'
    return ''
  })
  const offers = ref<MdtOffer[]>([])
  const adoptedDepts = ref<string[]>([])
  const suggesting = ref(false)
  const submitting = ref(false)
  const suggestionHint = ref('')
  const submitHint = ref('')
  const listError = ref('')
  const versions = shallowRef<MdtVersion[]>([])
  const selection = shallowRef<MdtSelection>()
  let generation = 0
  let suggestionSequence = 0
  let listSequence = 0

  function inputs(): MdtInputs {
    const current = prepared.value
    if (!current?.source_token) throw new MdtPrepareError('请重新载入病例。')
    return {
      ...form.caseRef(),
      ...current.selected,
      source_content_hash: current.source_content_hash,
      source_token: current.source_token,
      discussion_points: questions.value
        .filter((q) => q.text.trim())
        .map((q) => ({
          text: q.text.trim(),
          origin: q.aiOriginal ? 'ai' : q.requestId ? 'consultation' : 'doctor',
          ...(q.aiOriginal ? { ai_original: q.aiOriginal } : {}),
        })),
      departments: [...new Set(departments.value.map((d) => d.trim()).filter(Boolean))],
      length: form.length.value,
      scene: form.scene.value,
    }
  }

  function discardOffers() {
    ++suggestionSequence
    suggesting.value = false
    offers.value = []
    suggestionHint.value = ''
  }

  function resetGeneration() {
    ++generation
    ++listSequence
    discardOffers()
    adoptedDepts.value = []
    submitting.value = false
    submitHint.value = listError.value = ''
    versions.value = []
    selection.value = undefined
    // 回放前调时恢复医生原话，既不保留采纳项，也不把候选改标为手填。
    questions.value = questions.value.flatMap((q) => {
      let original: MdtQuestion | undefined = q
      while (original?.aiOriginal) original = original.previous
      return original && !original.requestId ? [original] : []
    })
  }

  onBeforeUnmount(() => {
    ++generation
    ++suggestionSequence
    ++listSequence
  })

  async function suggest() {
    if (
      !enabled.value ||
      inputError.value ||
      suggesting.value ||
      submitting.value ||
      !form.sourceUnchanged()
    )
      return
    discardOffers()
    confirmed.value = false
    suggesting.value = true
    const seq = suggestionSequence
    const draft = questions.value.filter((q) => q.text.trim())
    try {
      const result = await suggestMdt(inputs())
      if (seq !== suggestionSequence || !form.sourceUnchanged()) return
      const offer = (item: MdtSuggestion, kind: MdtOffer['kind'], target?: number): MdtOffer => ({
        ...item,
        kind,
        target,
        edited: item.text,
        editing: false,
      })
      offers.value = [
        ...result.refinements
          .filter((item) => draft[item.index])
          .map((item) => offer(item, '完善讨论点', draft[item.index].key)),
        ...result.additions.map((item) => offer(item, '新增讨论点')),
        ...result.departments.map((item) => offer(item, '拟请科室')),
      ].filter((item) => item.text.trim() && item.sources?.some((source) => source.trim()))
      if (!offers.value.length) suggestionHint.value = '暂无可核实的补充建议，可继续手填。'
    } catch (error) {
      if (seq === suggestionSequence && form.sourceUnchanged() && !form.handleError(error)) {
        suggestionHint.value = '暂时无法取得补充建议，可手动填写或重试。'
      }
    } finally {
      if (seq === suggestionSequence) suggesting.value = false
    }
  }

  function canAdopt(item: MdtOffer) {
    if (!item.edited.trim() || item.text.trim().length > 500 || item.edited.trim().length > 500)
      return false
    if (item.kind === '拟请科室')
      return (
        departments.value.length < 20 &&
        item.edited.trim().length <= 64 &&
        !departments.value.includes(item.edited.trim())
      )
    if (item.kind === '完善讨论点') return questions.value.some((q) => q.key === item.target)
    return questions.value.length < 5 || questions.value.some((q) => !q.text.trim())
  }

  function adopt(item: MdtOffer) {
    if (!canAdopt(item) || !form.sourceUnchanged()) return
    const text = item.edited.trim()
    if (item.kind === '拟请科室') {
      confirmed.value = false
      departments.value.push(text)
      adoptedDepts.value.push(text)
    } else {
      const index = questions.value.findIndex((q) =>
        item.target === undefined ? !q.text.trim() : q.key === item.target,
      )
      const previous = index < 0 ? undefined : questions.value[index]
      const next = { key: form.newKey(), text, aiOriginal: item.text, previous }
      questions.value[index < 0 ? questions.value.length : index] = next
      confirmed.value = false
    }
    offers.value = offers.value.filter(
      (other) => other !== item && (item.target === undefined || other.target !== item.target),
    )
  }

  function undoDepartment(dept: string) {
    adoptedDepts.value = adoptedDepts.value.filter((d) => d !== dept)
    departments.value = departments.value.filter((d) => d !== dept)
  }

  async function refreshVersions() {
    if (!enabled.value || !form.sourceUnchanged()) return
    const seq = ++listSequence
    listError.value = ''
    try {
      const result = await listMdtVersions(form.caseRef())
      if (seq === listSequence && form.sourceUnchanged()) versions.value = result.materials
    } catch (error) {
      if (seq === listSequence && form.sourceUnchanged() && !form.handleError(error)) {
        versions.value = []
        listError.value = '最近任务暂时无法读取。'
      }
    }
  }

  function showVersion(item?: MdtSelection) {
    if (submitting.value || !form.sourceUnchanged()) return
    selection.value = item
    if (!item) void refreshVersions()
  }

  const canSubmit = computed(
    () =>
      enabled.value &&
      !inputError.value &&
      !suggesting.value &&
      confirmed.value &&
      !submitting.value &&
      questions.value.length > 0 &&
      questions.value.length <= 5 &&
      questions.value.every((q) => q.text.trim()),
  )
  async function submit() {
    if (!canSubmit.value || !form.sourceUnchanged()) return
    const seq = generation
    submitting.value = true
    submitHint.value = ''
    discardOffers()
    try {
      const body = inputs()
      const job = await submitMdt({ ...body, confirmed: true })
      if (seq !== generation || !form.sourceUnchanged()) return
      if (!job.job_id || !job.material_id) throw new Error()
      confirmed.value = false
      selection.value = { ...job, mode: body.mode, cutoff_time: body.cutoff_time }
    } catch (error) {
      if (seq === generation && form.sourceUnchanged() && !form.handleError(error)) {
        confirmed.value = false
        submitHint.value =
          error instanceof MdtPrepareError && error.status === 422
            ? error.message
            : '提交结果未确认，请先核对最近任务。'
        void refreshVersions()
      }
    } finally {
      if (seq === generation) submitting.value = false
    }
  }
  return {
    enabled,
    inputError,
    offers,
    adoptedDepts,
    suggesting,
    submitting,
    suggestionHint,
    submitHint,
    listError,
    versions,
    selection,
    discardOffers,
    resetGeneration,
    suggest,
    canAdopt,
    adopt,
    undoDepartment,
    refreshVersions,
    showVersion,
    canSubmit,
    submit,
  }
}
