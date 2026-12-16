import { mount, flushPromises } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import WorkstationLayout from '../WorkstationLayout.vue'

const mockRoute = reactive<{
  path: string
  query: Record<string, unknown>
  meta: Record<string, unknown>
}>({
  path: '/workstation-v5/doctor-workbench',
  query: {},
  meta: { title: '医生工作台' },
})

vi.mock('vue-router', () => ({
  useRoute: () => mockRoute,
  useRouter: () => ({
    beforeEach: () => () => {},
    afterEach: () => () => {},
    onError: () => () => {},
    resolve: () => ({ meta: {} }),
    push: vi.fn(),
  }),
  RouterLink: { props: ['to'], template: '<a><slot /></a>' },
  RouterView: { template: '<div data-testid="router-view-stub" />' },
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    user: { id: 'doc-1', username: 'doc', display_name: '合成医生', is_demo_account: false },
    userRoles: ['doctor'],
    isAuthenticated: true,
    signOut: vi.fn(),
  }),
}))

vi.mock('@/services/apiService', () => ({
  ApiService: { isAuthenticated: () => false, get: vi.fn() },
}))

vi.mock('@/api/clinicalSources', () => ({
  ensureClinicalSourceModeInitialized: vi.fn(),
}))

function createMatchMediaMock(initialMatches: boolean) {
  let matches = initialMatches
  const listeners = new Set<(e: MediaQueryListEvent) => void>()
  const mql = {
    get matches() {
      return matches
    },
    media: '(max-width: 1279px)',
    addEventListener: (_type: string, cb: (e: MediaQueryListEvent) => void) => listeners.add(cb),
    removeEventListener: (_type: string, cb: (e: MediaQueryListEvent) => void) => listeners.delete(cb),
    trigger(nextMatches: boolean) {
      matches = nextMatches
      for (const cb of listeners) cb({ matches: nextMatches } as MediaQueryListEvent)
    },
  }
  vi.stubGlobal('matchMedia', vi.fn(() => mql))
  return mql
}

function mountLayout() {
  return mount(WorkstationLayout, {
    global: {
      stubs: {
        ConfigProvider: { template: '<div><slot /></div>' },
        RuntimeBuildStatus: true,
        MqIcon: true,
        MqIconTile: true,
        HospitalLoading: true,
        GlobalAssistantHost: true,
        WorkstationConfirmDialog: true,
        'router-view': { template: '<div />' },
        RouterLink: { template: '<a><slot /></a>' },
        'a-tooltip': { template: '<div><slot /></div>' },
        'a-dropdown': { template: '<div><slot /><slot name="overlay" /></div>' },
        'a-popover': { template: '<div><slot /><slot name="content" /></div>' },
        'a-menu': { template: '<div><slot /></div>' },
        'a-menu-item': { template: '<div><slot /></div>' },
        'a-menu-divider': { template: '<hr />' },
      },
    },
  })
}

describe('WorkstationLayout 沉浸式侧栏折叠状态机', () => {
  beforeEach(() => {
    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('宽屏展开进入 MDT 自动折叠，返回常规页自动恢复展开', async () => {
    createMatchMediaMock(false)
    const w = mountLayout()
    await flushPromises()
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/mdt-materials/M1'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')
    w.unmount()
  })

  it('宽屏手动折叠后进入 MDT 再返回，保留用户折叠偏好', async () => {
    createMatchMediaMock(false)
    const w = mountLayout()
    await flushPromises()
    await w.get('.ws-sider__toggle').trigger('click')
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/mdt-materials/M1'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')
    w.unmount()
  })

  it('独立窗口直接打开 MDT（宽屏），返回常规页时恢复展开而非误锁折叠', async () => {
    createMatchMediaMock(false)
    mockRoute.path = '/workstation-v5/mdt-materials/M1'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    const w = mountLayout()
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')
    w.unmount()
  })

  it('MDT 审核中手动展开侧栏不污染常规页偏好，再次进入 MDT 仍自动折叠', async () => {
    createMatchMediaMock(false)
    const w = mountLayout()
    await flushPromises()

    mockRoute.path = '/workstation-v5/mdt-materials/M1'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    await w.get('.ws-sider__toggle').trigger('click')
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')

    mockRoute.path = '/workstation-v5/mdt-materials/M2'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')
    w.unmount()
  })

  it('MDT 审核中跨越 1280px 响应式断点，窄屏离开保持折叠、宽屏离开恢复展开', async () => {
    const mql = createMatchMediaMock(false)
    mockRoute.path = '/workstation-v5/mdt-materials/M1'
    mockRoute.meta = { title: 'MDT 材料审核', collapseSider: true }
    const w = mountLayout()
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    mql.trigger(true)
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    // 窄屏离开 MDT 仍保持折叠
    mockRoute.path = '/workstation-v5/doctor-workbench'
    mockRoute.meta = { title: '医生工作台' }
    await flushPromises()
    expect(w.get('.ws-shell').classes()).toContain('ws-shell--collapsed')

    // 恢复宽屏后自动展开
    mql.trigger(false)
    await flushPromises()
    expect(w.get('.ws-shell').classes()).not.toContain('ws-shell--collapsed')
    w.unmount()
  })
})
