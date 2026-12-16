import { defineComponent, ref } from 'vue'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { clinicalSourcesApi } from '@/api/clinicalSources'
import router from '@/router'
import { clearAccessToken, setAccessToken } from '@/utils/auth-token'
import { resetClinicalSourceMode } from '@/utils/clinical-source'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import MdtMaterialRoute from '../../MdtMaterialRoute.vue'
import MdtMaterialView from '../../MdtMaterialView.vue'
import { useMdtReviewWindow } from '../useMdtReviewWindow'

vi.mock('../../MdtMaterialView.vue', () => ({
  default: {
    props: ['materialId', 'caseRef'],
    emits: ['back', 'regenerate'],
    template: '<div>合成审核页</div>',
  },
}))
const props = { materialId: 'M-1' }
const source = 'independent_cdm'
const caseRef = { institute_id: 'SYN-I', patient_id: 'SYN-P', visit_id: 'SYN-V' }
enableAutoUnmount(afterEach)
afterEach(() => {
  clearAccessToken()
  resetClinicalSourceMode()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('审核路由使用原工作台登录和角色限制，缺少速读上下文的旧链接不加载材料', () => {
  const route = router.resolve('/workstation-v5/mdt-materials/M-1')
  expect(route.name).toBe('WorkstationV5MdtMaterial')
  expect(route.params.id).toBe('M-1')
  expect(route.meta.requiresAuth).toBe(true)
  expect(route.meta.permission).toEqual(['doctor', 'dept_director'])
  const wrapper = mount(MdtMaterialRoute, { props })
  expect(wrapper.text()).toContain('无权访问此材料')
  expect(wrapper.findComponent(MdtMaterialView).exists()).toBe(false)
})

it('只接受同源原窗口的当前材料，采纳仅回传修订号和提示标识，宿主切换病例立即清空', async () => {
  const host = { postMessage: vi.fn(), focus: vi.fn() }
  vi.stubGlobal('opener', host)
  const wrapper = mount(MdtMaterialRoute, { props })
  expect(host.postMessage).toHaveBeenCalledWith(
    { type: 'mdt:ready', ...props, source },
    location.origin,
  )
  function send(data: object, origin = location.origin) {
    window.dispatchEvent(
      new MessageEvent('message', { source: host as unknown as Window, origin, data }),
    )
    return flushPromises()
  }
  const ready = { type: 'mdt:case', ...props, source, caseRef }
  await send(ready, 'https://invalid.example')
  await send({ ...ready, materialId: 'M-2' })
  expect(wrapper.findComponent(MdtMaterialView).exists()).toBe(false)
  await send(ready)
  const view = wrapper.getComponent(MdtMaterialView)
  expect(view.props('caseRef')).toEqual(caseRef)
  view.vm.$emit('regenerate', { revision: 3, content_json: { private: '不回传' } }, 'h-1')
  expect(host.postMessage).toHaveBeenLastCalledWith(
    {
      type: 'mdt:back',
      ...props,
      source,
      revision: 3,
      hintId: 'h-1',
      caseKey: buildCaseRecordKey(caseRef.institute_id, caseRef.patient_id, caseRef.visit_id),
    },
    location.origin,
  )
  await send({ type: 'mdt:disconnect', ...props })
  await send(ready)
  expect(wrapper.text()).toContain('无权访问此材料')
})

function installFakeBroadcastChannel() {
  const peers = new Map<string, Set<FakeBroadcastChannel>>()
  class FakeBroadcastChannel {
    readonly name: string
    onmessage: ((event: MessageEvent) => void) | null = null
    closed = false
    constructor(name: string) {
      this.name = name
      if (!peers.has(name)) peers.set(name, new Set())
      peers.get(name)!.add(this)
    }
    postMessage(data: unknown) {
      if (this.closed) return
      const payload = structuredClone(data)
      for (const peer of [...(peers.get(this.name) ?? [])]) {
        if (peer !== this && !peer.closed && peer.onmessage) {
          peer.onmessage(new MessageEvent('message', { data: payload }))
        }
      }
    }
    close() {
      this.closed = true
      peers.get(this.name)?.delete(this)
    }
  }
  vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
  return { peers, FakeBroadcastChannel }
}

it('嵌入式 WebView 中 opener 与 window.open 返回值均为空时，通过同源内存 BroadcastChannel 完成握手、返回与断连', async () => {
  const { FakeBroadcastChannel } = installFakeBroadcastChannel()
  vi.stubGlobal('opener', null)
  const openSpy = vi.spyOn(window, 'open').mockReturnValue(null)
  const closeSpy = vi.spyOn(window, 'close').mockImplementation(() => undefined)
  const focusSpy = vi.spyOn(window, 'focus').mockImplementation(() => undefined)
  localStorage.clear()
  sessionStorage.clear()

  const activePatient = ref<typeof caseRef | undefined>(caseRef)
  const HostHarness = defineComponent({
    setup() {
      return useMdtReviewWindow(() => activePatient.value)
    },
    template: '<div />',
  })
  const hostWrapper = mount(HostHarness)
  hostWrapper.vm.review('M-1')
  expect(openSpy).toHaveBeenCalledWith('/workstation-v5/mdt-materials/M-1?source_id=independent_cdm', '_blank')
  expect(hostWrapper.vm.windowError).toContain('弹出窗口')

  // 子页在 window.opener === null 环境下挂载，经同源 BroadcastChannel 自动完成握手并清除宿主弹窗错误。
  const childWrapper = mount(MdtMaterialRoute, { props })
  await flushPromises()
  expect(hostWrapper.vm.windowError).toBe('')
  expect(hostWrapper.vm.mdtOpen).toBe(false)
  const view = childWrapper.getComponent(MdtMaterialView)
  expect(view.props('caseRef')).toEqual(caseRef)

  // 异会话 sessionId 发来的 disconnect 不会误伤当前已绑定的审核页。
  const intruder = new FakeBroadcastChannel('medqc:mdt-handoff')
  intruder.postMessage({ type: 'mdt:disconnect', materialId: 'M-1', sessionId: 'other-session' })
  await flushPromises()
  expect(childWrapper.findComponent(MdtMaterialView).exists()).toBe(true)
  intruder.close()

  // 子页采纳建议并重新生成时，通过 BroadcastChannel 回传 revision/hintId，宿主打开设置并关闭子页。
  view.vm.$emit('regenerate', { revision: 4, content_json: { private: '绝不回传' } }, 'h-bc')
  await flushPromises()
  expect(hostWrapper.vm.regeneration).toEqual({ materialId: 'M-1', revision: 4, hintId: 'h-bc' })
  expect(hostWrapper.vm.mdtOpen).toBe(true)
  expect(focusSpy).toHaveBeenCalled()
  expect(closeSpy).toHaveBeenCalled()
  expect(childWrapper.findComponent(MdtMaterialView).exists()).toBe(false)
  expect(childWrapper.text()).toContain('已返回原病历速读页，可关闭此标签页。')

  // 重新建立会话后，宿主切换病例必须立即广播断连并清空子页。
  hostWrapper.vm.review('M-1')
  const child2 = mount(MdtMaterialRoute, { props })
  await flushPromises()
  expect(child2.findComponent(MdtMaterialView).exists()).toBe(true)
  activePatient.value = { institute_id: 'SYN-I', patient_id: 'SYN-P2', visit_id: 'SYN-V2' }
  await flushPromises()
  expect(child2.findComponent(MdtMaterialView).exists()).toBe(false)
  expect(child2.text()).toContain('无权访问此材料')

  // 全程零本地存储持久化。
  expect(localStorage.length).toBe(0)
  expect(sessionStorage.length).toBe(0)
  openSpy.mockRestore()
  closeSpy.mockRestore()
  focusSpy.mockRestore()
})

it('无宿主回应时 BroadcastChannel 握手超时自动关闭，拒绝迟到的病例注入', async () => {
  vi.useFakeTimers()
  try {
    const { FakeBroadcastChannel } = installFakeBroadcastChannel()
    vi.stubGlobal('opener', null)
    const wrapper = mount(MdtMaterialRoute, { props })
    expect(wrapper.text()).toContain('无权访问此材料')
    vi.advanceTimersByTime(3100)
    const lateHost = new FakeBroadcastChannel('medqc:mdt-handoff')
    lateHost.postMessage({
      type: 'mdt:case',
      materialId: 'M-1',
      sessionId: 'late-session',
      source,
      caseRef,
    })
    await flushPromises()
    expect(wrapper.findComponent(MdtMaterialView).exists()).toBe(false)
    lateHost.close()
  } finally {
    vi.useRealTimers()
  }
})

it('新页签在 legacy_compat 模式初始化完成前挂载，等待临床来源就绪后再用 legacy_pg 发起握手', async () => {
  const prevUrl = window.location.href
  window.history.replaceState(null, '', '/workstation-v5/mdt-materials/M-1?source_id=legacy_pg')
  setAccessToken('demo-token')
  let resolveOptions!: (value: {
    mode: 'legacy_compat'
    default_source: 'legacy_pg'
    sources: { id: 'legacy_pg'; name: string; enabled: boolean }[]
  }) => void
  vi.spyOn(clinicalSourcesApi, 'options').mockImplementation(
    () =>
      new Promise((resolve) => {
        resolveOptions = resolve
      }),
  )
  const host = { postMessage: vi.fn(), focus: vi.fn() }
  vi.stubGlobal('opener', host)
  try {
    const wrapper = mount(MdtMaterialRoute, { props })
    expect(wrapper.text()).toContain('正在核对速读病例')
    expect(host.postMessage).not.toHaveBeenCalled()
    resolveOptions({
      mode: 'legacy_compat',
      default_source: 'legacy_pg',
      sources: [{ id: 'legacy_pg', name: '原库', enabled: true }],
    })
    await flushPromises()
    expect(host.postMessage).toHaveBeenCalledWith(
      { type: 'mdt:ready', ...props, source: 'legacy_pg' },
      location.origin,
    )
    window.dispatchEvent(
      new MessageEvent('message', {
        source: host as unknown as Window,
        origin: location.origin,
        data: { type: 'mdt:case', ...props, source: 'legacy_pg', caseRef },
      }),
    )
    await flushPromises()
    expect(wrapper.getComponent(MdtMaterialView).props('caseRef')).toEqual(caseRef)
  } finally {
    window.history.replaceState(null, '', prevUrl)
  }
})
