import { computed, ref, toValue, watch, type MaybeRefOrGetter } from 'vue'
import { useAuthStore } from '@/stores/auth'
import {
  getQcResultFeedbackDemo,
  saveQcResultFeedbackDemo,
  type QcResultFeedbackRecord,
  type SaveQcResultFeedbackInput,
} from '@/api/qc-result-feedback-demo'

function clean(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

const LUXIAN_0609_RULE_ID_PATTERN = /^LX0609-\d{2}-\d{2}-\d{2}$/u
const LUXIAN_0609_PREFIX_PATTERN = /^LX0609-/iu

function normalizeFeedbackRuleId(value: unknown): string {
  const ruleId = clean(value)
  if (LUXIAN_0609_PREFIX_PATTERN.test(ruleId) && !LUXIAN_0609_RULE_ID_PATTERN.test(ruleId)) {
    return ''
  }
  return ruleId
}

export function useQcResultFeedback(
  rootJobIdSource: MaybeRefOrGetter<string | undefined>,
  recordRefSource: MaybeRefOrGetter<string | undefined>,
) {
  const feedbackByRule = ref<Record<string, QcResultFeedbackRecord>>({})
  const loading = ref(false)
  const error = ref('')
  const errorByRule = ref<Record<string, string>>({})
  const savingRuleId = ref('')
  const requestGeneration = ref(0)

  // 结果页可能在没有 Pinia 的独立单测中挂载；生产页面始终由认证路由提供 Pinia。
  // 捕获该场景只会关闭反馈入口，不影响原质控结果展示。
  let authStore: ReturnType<typeof useAuthStore> | null = null
  try {
    authStore = useAuthStore()
  } catch {
    authStore = null
  }

  const rootJobId = computed(() => clean(toValue(rootJobIdSource)))
  const recordRef = computed(() => clean(toValue(recordRefSource)))
  const isDemoAccount = computed(
    () =>
      authStore?.user?.is_demo_account === true &&
      String(authStore.user?.id || '').trim() === 'admin-001' &&
      String(authStore.user?.email || '')
        .trim()
        .toLowerCase() === 'admin@medqc.com',
  )
  const missingDemoRecord = ref(false)
  const canQuery = computed(() =>
    Boolean(
      (isDemoAccount.value || authStore?.userRoles?.includes('sync_admin')) &&
        rootJobId.value &&
        recordRef.value,
    ),
  )

  const isEnabled = computed(() => canQuery.value && !missingDemoRecord.value)

  async function load() {
    const generation = ++requestGeneration.value
    feedbackByRule.value = {}
    error.value = ''
    errorByRule.value = {}
    savingRuleId.value = ''
    loading.value = false
    missingDemoRecord.value = false
    if (!canQuery.value) return

    loading.value = true
    try {
      const result = await getQcResultFeedbackDemo({
        rootJobId: rootJobId.value,
        recordRef: recordRef.value,
      })
      if (generation !== requestGeneration.value) return
      // 同步管理员也能打开普通任务。这些结果不属于演示反馈集合。
      if (!result.success && result.status === 404 && !isDemoAccount.value) {
        missingDemoRecord.value = true
        return
      }
      if (!result.success || !result.data) {
        error.value = '反馈暂时无法使用，质控结果仍可正常查看。'
        return
      }
      feedbackByRule.value = Object.fromEntries(
        Object.entries(result.data).filter(([ruleId]) => Boolean(normalizeFeedbackRuleId(ruleId))),
      )
    } catch {
      if (generation !== requestGeneration.value) return
      error.value = '反馈暂时无法使用，质控结果仍可正常查看。'
    } finally {
      if (generation === requestGeneration.value) {
        loading.value = false
      }
    }
  }

  async function save(ruleId: string, input: SaveQcResultFeedbackInput) {
    const normalizedRuleId = normalizeFeedbackRuleId(ruleId)
    if (!isEnabled.value || !normalizedRuleId) {
      return { success: false, message: '当前账号暂不支持结果反馈' }
    }

    const generation = requestGeneration.value
    const targetRootJobId = rootJobId.value
    const targetRecordRef = recordRef.value
    const isCurrentContext = () =>
      generation === requestGeneration.value &&
      rootJobId.value === targetRootJobId &&
      recordRef.value === targetRecordRef

    savingRuleId.value = normalizedRuleId
    const nextErrors = { ...errorByRule.value }
    delete nextErrors[normalizedRuleId]
    errorByRule.value = nextErrors

    try {
      const result = await saveQcResultFeedbackDemo({
        rootJobId: targetRootJobId,
        recordRef: targetRecordRef,
        ruleId: normalizedRuleId,
        input,
      })
      if (!isCurrentContext()) return result
      if (result.success && result.data) {
        const returnedRuleId = normalizeFeedbackRuleId(result.data.rule_id)
        if (returnedRuleId) {
          feedbackByRule.value = {
            ...feedbackByRule.value,
            [returnedRuleId]: result.data,
          }
        }
      } else {
        errorByRule.value = {
          ...errorByRule.value,
          [normalizedRuleId]: '反馈暂时无法保存，质控结果仍可正常查看。',
        }
      }
      return result
    } catch {
      if (isCurrentContext()) {
        errorByRule.value = {
          ...errorByRule.value,
          [normalizedRuleId]: '反馈暂时无法保存，质控结果仍可正常查看。',
        }
      }
      return { success: false, message: '反馈暂时无法保存，质控结果仍可正常查看。' }
    } finally {
      if (isCurrentContext() && savingRuleId.value === normalizedRuleId) {
        savingRuleId.value = ''
      }
    }
  }

  watch(
    [canQuery, rootJobId, recordRef],
    () => {
      void load()
    },
    { immediate: true },
  )

  return {
    feedbackByRule: computed(() => feedbackByRule.value),
    loading: computed(() => loading.value),
    error: computed(() => error.value),
    errorByRule: computed(() => errorByRule.value),
    savingRuleId: computed(() => savingRuleId.value),
    isDemoAccount,
    isEnabled,
    load,
    save,
  }
}
