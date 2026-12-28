import { computed, ref, type ComputedRef } from 'vue'
import {
  advanceClinicalDemoWardDay,
  extractDemoWardErrorMessage,
  fetchClinicalDemoWardStatus,
  resetClinicalDemoWard,
  updateClinicalDemoWardSession,
  type ClinicalDemoWardStatusResponse,
  type DemoTimelineMilestone,
} from '@/services/clinical-demo-ward-service'
import {
  applyClinicalDemoWardContext,
  clearClinicalDemoWardContext,
  useActiveClinicalDemoWardContext,
  type ClinicalDemoMode,
} from '@/utils/clinical-demo-ward'

export interface UseClinicalDemoWardControllerOptions {
  isWorkspaceActive: ComputedRef<boolean>
  activeInstituteId?: ComputedRef<string>
  returnToHub: () => void
  clearAllSourceCaches: () => void
  clearHubCaches: () => void
  clearCockpitSession: () => void
  loadRosterAndTodos: () => void
  onToast: (message: string) => void
}

function extractHttpStatus(err: unknown): number | null {
  const status = (err as { response?: { status?: unknown } })?.response?.status
  return typeof status === 'number' && Number.isFinite(status) ? status : null
}

export function useClinicalDemoWardController(opts: UseClinicalDemoWardControllerOptions) {
  const activeDemoCtx = useActiveClinicalDemoWardContext()
  const demoWardStatus = ref<ClinicalDemoWardStatusResponse | null>(null)
  const statusReady = ref(false)
  const statusError = ref('')
  const demoWardBusy = ref(false)
  const demoSourceError = ref('')
  const demoPendingMode = ref<ClinicalDemoMode | null>(null)
  let disposed = false

  const demoWardAllowed = computed(() => Boolean(demoWardStatus.value?.allowed))
  const sourceBlocked = computed(() => Boolean(demoSourceError.value))
  const isDemoWardActive = computed(
    () =>
      activeDemoCtx.value.mode === 'standard' ||
      activeDemoCtx.value.mode === 'historical' ||
      Boolean(demoSourceError.value),
  )
  const demoDisplayMode = computed<ClinicalDemoMode>(
    () => demoPendingMode.value ?? activeDemoCtx.value.mode,
  )
  const demoBannerText = computed(() => demoWardStatus.value?.banner_text || '演示数据·仅供体验')
  const demoStandardWards = computed(() => demoWardStatus.value?.standard_wards ?? [])
  const demoHistoricalWards = computed(() => demoWardStatus.value?.historical_source?.wards ?? [])
  const demoActiveMilestone = computed<DemoTimelineMilestone | null>(
    () => demoWardStatus.value?.active_session?.active_milestone ?? null,
  )

  const demoWardBarBindings = computed(() => ({
    visible: demoWardAllowed.value && isDemoWardActive.value,
    bannerText: demoBannerText.value,
    demoMode: demoDisplayMode.value,
    wardId: activeDemoCtx.value.wardId,
    demoClock: activeDemoCtx.value.demoClock,
    standardWards: demoStandardWards.value,
    historicalWards: demoHistoricalWards.value,
    activeMilestone: demoActiveMilestone.value,
    sourceError: demoSourceError.value,
    busy: demoWardBusy.value,
  }))

  function applyDemoStatusResponse(res: ClinicalDemoWardStatusResponse): boolean {
    demoWardStatus.value = res
    demoSourceError.value = ''
    demoPendingMode.value = null
    const active = res.active_session
    if (res.allowed && (active.demo_mode === 'standard' || active.demo_mode === 'historical')) {
      return applyClinicalDemoWardContext({
        mode: active.demo_mode,
        sourceId: active.source_id,
        stateSourceId: active.state_source_id,
        wardId: active.ward_id,
        demoClock: active.demo_clock,
      })
    }
    return clearClinicalDemoWardContext()
  }

  async function initStatus() {
    statusReady.value = false
    statusError.value = ''
    try {
      const res = await fetchClinicalDemoWardStatus()
      if (disposed) return
      const active = res.active_session
      const restoringDemo = Boolean(
        res.allowed && (active.demo_mode === 'standard' || active.demo_mode === 'historical'),
      )
      if (restoringDemo && opts.isWorkspaceActive.value) {
        const inst = String(opts.activeInstituteId?.value || '').trim()
        if (!inst.startsWith('DEMO_')) {
          opts.returnToHub()
        }
      }
      applyDemoStatusResponse(res)
      statusReady.value = true
    } catch (err) {
      if (disposed) return
      const httpStatus = extractHttpStatus(err)
      // 仅在明确无演示权限（401/403）或接口未启用（404）时放行正式模式；网络/5xx 故障必须阻断并提示重试，严禁自动读取正式患者
      if (httpStatus === 401 || httpStatus === 403 || httpStatus === 404) {
        demoWardStatus.value = null
        clearClinicalDemoWardContext()
        statusReady.value = true
        return
      }
      demoWardStatus.value = null
      clearClinicalDemoWardContext()
      opts.clearHubCaches()
      statusError.value = extractDemoWardErrorMessage(
        err,
        '临床演示模式状态核验失败，已阻止自动读取正式患者数据，请重试。',
      )
      statusReady.value = false
    }
  }

  async function handleSwitchDemoMode(mode: 'standard' | 'historical') {
    if (!demoWardAllowed.value || demoWardBusy.value) return
    const hadSourceError = Boolean(demoSourceError.value)
    demoWardBusy.value = true
    demoSourceError.value = ''
    demoPendingMode.value = mode
    try {
      const res = await updateClinicalDemoWardSession({ demo_mode: mode })
      if (disposed) return
      if (opts.isWorkspaceActive.value) opts.returnToHub()
      const changed = applyDemoStatusResponse(res)
      if (!changed && hadSourceError && !opts.isWorkspaceActive.value) {
        opts.loadRosterAndTodos()
      }
      opts.onToast(mode === 'historical' ? '已进入历史病历演示病区' : '已进入标准临床演示病区')
    } catch (err) {
      if (disposed) return
      const errMsg = extractDemoWardErrorMessage(
        err,
        mode === 'historical'
          ? '历史病历演示数据源未配置或不可用，已阻止回退至正式生产库'
          : '切换演示病区失败',
      )
      demoSourceError.value = errMsg
      if (mode === 'historical') {
        // 历史源 503 时保持阻断态并清空旧缓存，严禁后续刷新误读残留的标准或正式数据源
        opts.clearHubCaches()
      }
      opts.onToast(errMsg)
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  async function handleEnterDemoWard() {
    if (!demoWardAllowed.value || demoWardBusy.value) return
    await handleSwitchDemoMode('standard')
  }

  async function handleChangeDemoWard(wardId: string) {
    if (!demoWardAllowed.value || demoWardBusy.value) return
    const mode = activeDemoCtx.value.mode === 'historical' ? 'historical' : 'standard'
    demoWardBusy.value = true
    demoSourceError.value = ''
    try {
      const res = await updateClinicalDemoWardSession({ demo_mode: mode, ward_id: wardId })
      if (disposed) return
      if (opts.isWorkspaceActive.value) opts.returnToHub()
      applyDemoStatusResponse(res)
      opts.onToast('已切换演示病区')
    } catch (err) {
      if (disposed) return
      const errMsg = extractDemoWardErrorMessage(err, '切换演示病区失败')
      demoSourceError.value = errMsg
      opts.onToast(errMsg)
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  async function handleChangeDemoClock(clockIso: string) {
    if (!demoWardAllowed.value || demoWardBusy.value) return
    const mode = activeDemoCtx.value.mode === 'historical' ? 'historical' : 'standard'
    demoWardBusy.value = true
    demoSourceError.value = ''
    try {
      const res = await updateClinicalDemoWardSession({
        demo_mode: mode,
        ward_id: activeDemoCtx.value.wardId || undefined,
        demo_clock: clockIso,
      })
      if (disposed) return
      applyDemoStatusResponse(res)
      opts.onToast(`演示时钟已切换至 ${res.active_session.demo_clock.replace('T', ' ').slice(0, 16)}`)
    } catch (err) {
      if (disposed) return
      opts.onToast(extractDemoWardErrorMessage(err, '调整演示时钟失败'))
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  async function handleAdvanceDemoDay(days = 1) {
    if (!demoWardAllowed.value || demoWardBusy.value) return
    const mode = activeDemoCtx.value.mode === 'historical' ? 'historical' : 'standard'
    demoWardBusy.value = true
    demoSourceError.value = ''
    try {
      const res = await advanceClinicalDemoWardDay({
        days,
        demo_mode: mode,
        ward_id: activeDemoCtx.value.wardId || undefined,
        current_clock: activeDemoCtx.value.demoClock || undefined,
      })
      if (disposed) return
      applyDemoStatusResponse(res)
      const label = res.active_session.active_milestone?.day_label
      opts.onToast(
        label
          ? `已推进至 ${label}（${res.active_session.demo_clock.replace('T', ' ').slice(0, 16)}）`
          : `演示时钟已推进至 ${res.active_session.demo_clock.replace('T', ' ').slice(0, 16)}`,
      )
    } catch (err) {
      if (disposed) return
      opts.onToast(extractDemoWardErrorMessage(err, '推进演示日期失败'))
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  async function handleResetDemoWard() {
    if (!demoWardAllowed.value || demoWardBusy.value || sourceBlocked.value) return
    const mode = activeDemoCtx.value.mode === 'historical' ? 'historical' : 'standard'
    demoWardBusy.value = true
    demoSourceError.value = ''
    try {
      const res = await resetClinicalDemoWard({
        demo_mode: mode,
        ward_id: activeDemoCtx.value.wardId || undefined,
      })
      if (disposed) return
      if (opts.isWorkspaceActive.value) opts.returnToHub()
      opts.clearCockpitSession()
      const changed = applyDemoStatusResponse(res)
      if (!changed) {
        opts.clearAllSourceCaches()
        opts.loadRosterAndTodos()
      }
      opts.onToast('已重置当前演示病区状态与时钟')
    } catch (err) {
      if (disposed) return
      opts.onToast(extractDemoWardErrorMessage(err, '重置演示病区失败'))
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  async function handleExitDemoWard() {
    if (demoWardBusy.value) return
    demoWardBusy.value = true
    demoSourceError.value = ''
    demoPendingMode.value = null
    try {
      const res = await updateClinicalDemoWardSession({ demo_mode: 'official' })
      if (disposed) return
      if (opts.isWorkspaceActive.value) opts.returnToHub()
      const changed = applyDemoStatusResponse(res)
      if (!changed) {
        opts.clearAllSourceCaches()
        opts.loadRosterAndTodos()
      }
      opts.onToast('已返回正式业务模式')
    } catch (err) {
      if (disposed) return
      clearClinicalDemoWardContext()
      if (opts.isWorkspaceActive.value) opts.returnToHub()
      opts.clearAllSourceCaches()
      opts.loadRosterAndTodos()
      opts.onToast(extractDemoWardErrorMessage(err, '已切回正式业务模式'))
    } finally {
      if (!disposed) demoWardBusy.value = false
    }
  }

  function dispose() {
    disposed = true
    clearClinicalDemoWardContext()
  }

  void initStatus()

  return {
    statusReady,
    statusError,
    sourceBlocked,
    demoWardAllowed,
    isDemoWardActive,
    demoWardBusy,
    demoWardBarBindings,
    retryInitStatus: initStatus,
    handleEnterDemoWard,
    handleSwitchDemoMode,
    handleChangeDemoWard,
    handleChangeDemoClock,
    handleAdvanceDemoDay,
    handleResetDemoWard,
    handleExitDemoWard,
    dispose,
  }
}
