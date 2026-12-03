import { computed, reactive } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { clearLuxian0609RemediationCopyCache } from '@/services/luxian-remediation-copy-cache'
import {
  getLuxian0609RemediationCopySettings,
  updateLuxian0609RemediationCopySettings,
  type Luxian0609RemediationCopySettings,
} from '@/services/luxian-remediation-copy-service'

interface RemediationCopySettingState {
  enabled: boolean
  canManage: boolean
  source: 'file' | 'environment' | string
  revision: number
  updatedAt: string | null
  updatedBy: string | null
  loaded: boolean
  loading: boolean
  saving: boolean
  error: string
  identityKey: string
}

const state = reactive<RemediationCopySettingState>({
  enabled: false,
  canManage: false,
  source: 'environment',
  revision: 0,
  updatedAt: null,
  updatedBy: null,
  loaded: false,
  loading: false,
  saving: false,
  error: '',
  identityKey: '',
})

let inflightLoad: Promise<boolean> | null = null
let requestGeneration = 0

function currentAuthIdentity(): string {
  try {
    const auth = useAuthStore()
    return JSON.stringify([
      auth.user?.id || '',
      Array.isArray(auth.userRoles) ? [...auth.userRoles].sort() : [],
      auth.user?.is_demo_account === true,
    ])
  } catch {
    return ''
  }
}

function applySettings(data: Luxian0609RemediationCopySettings, identityKey: string) {
  const nextEnabled = Boolean(data.enabled)
  const nextRevision = typeof data.revision === 'number' ? data.revision : 0
  if (state.loaded && (state.enabled !== nextEnabled || state.revision !== nextRevision)) {
    clearLuxian0609RemediationCopyCache()
  }
  state.enabled = nextEnabled
  state.canManage = Boolean(data.can_manage)
  state.source = data.source || 'environment'
  state.revision = nextRevision
  state.updatedAt = data.updated_at ?? null
  state.updatedBy = data.updated_by ?? null
  state.loaded = true
  state.error = ''
  state.identityKey = identityKey
}

async function load(force = false): Promise<boolean> {
  const identityKey = currentAuthIdentity()
  if (state.identityKey && identityKey !== state.identityKey) {
    // 账号或角色切换后立即清空旧状态与只读响应缓存，避免跨账号污染。
    clearLuxian0609RemediationCopyCache()
    requestGeneration += 1
    inflightLoad = null
    state.loaded = false
    state.canManage = false
    state.enabled = false
    state.error = ''
    state.identityKey = identityKey
  }
  if (!force && state.loaded && state.identityKey === identityKey) {
    return state.enabled
  }
  if (!force && inflightLoad) {
    return inflightLoad
  }
  const gen = ++requestGeneration
  state.loading = true
  state.error = ''
  const task = (async () => {
    try {
      const result = await getLuxian0609RemediationCopySettings()
      if (gen !== requestGeneration) return state.enabled
      if (result.success && result.data) {
        applySettings(result.data, identityKey)
        return state.enabled
      }
      state.loaded = true
      state.identityKey = identityKey
      state.error = result.message || '读取功能开关状态失败'
      return state.enabled
    } catch {
      if (gen !== requestGeneration) return state.enabled
      state.loaded = true
      state.identityKey = identityKey
      state.error = '读取功能开关状态失败'
      return state.enabled
    } finally {
      if (gen === requestGeneration) {
        state.loading = false
        inflightLoad = null
      }
    }
  })()
  inflightLoad = task
  return task
}

async function setEnabled(next: boolean): Promise<{ success: boolean; message?: string }> {
  if (state.saving) {
    return { success: false, message: '正在保存开关状态，请稍候' }
  }
  if (!state.canManage) {
    return { success: false, message: '当前账号无权修改此功能开关' }
  }
  const identityKey = currentAuthIdentity()
  const gen = ++requestGeneration
  state.saving = true
  state.error = ''
  try {
    const result = await updateLuxian0609RemediationCopySettings({
      enabled: next,
      expected_revision: state.revision,
    })
    if (gen !== requestGeneration) {
      return { success: false, message: '账号状态已变化，请重试' }
    }
    if (result.success && result.data) {
      applySettings(result.data, identityKey)
      return { success: true }
    }
    if (result.status === 409) {
      await load(true)
      const msg = result.message || '配置已被其他管理员更新，已自动刷新最新状态'
      state.error = msg
      return { success: false, message: msg }
    }
    const msg = result.message || '保存开关状态失败，请稍后重试'
    state.error = msg
    return { success: false, message: msg }
  } catch {
    if (gen !== requestGeneration) {
      return { success: false, message: '账号状态已变化，请重试' }
    }
    const msg = '保存开关状态失败，请稍后重试'
    state.error = msg
    return { success: false, message: msg }
  } finally {
    if (gen === requestGeneration) {
      state.saving = false
    }
  }
}

export function resetRemediationCopySettingForTests() {
  clearLuxian0609RemediationCopyCache()
  requestGeneration += 1
  inflightLoad = null
  state.enabled = false
  state.canManage = false
  state.source = 'environment'
  state.revision = 0
  state.updatedAt = null
  state.updatedBy = null
  state.loaded = false
  state.loading = false
  state.saving = false
  state.error = ''
  state.identityKey = ''
}

export function setRemediationCopySettingStateForTests(
  partial: Partial<Omit<RemediationCopySettingState, 'identityKey'>>,
) {
  Object.assign(state, partial)
  if (partial.loaded === undefined) {
    state.loaded = true
  }
  state.identityKey = currentAuthIdentity()
}

export function useRemediationCopySetting() {
  return {
    enabled: computed(() => state.enabled),
    canManage: computed(() => state.canManage),
    source: computed(() => state.source),
    revision: computed(() => state.revision),
    updatedAt: computed(() => state.updatedAt),
    updatedBy: computed(() => state.updatedBy),
    loaded: computed(() => state.loaded),
    loading: computed(() => state.loading),
    saving: computed(() => state.saving),
    error: computed(() => state.error),
    load,
    setEnabled,
  }
}
