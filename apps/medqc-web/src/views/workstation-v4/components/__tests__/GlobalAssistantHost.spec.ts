import { ref } from 'vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { businessAgentApi } from '@/api/businessAgent'
import GlobalAssistantHost from '../GlobalAssistantHost.vue'

const mockUser = ref<{ id: string } | null>(null)
const mockUserRoles = ref<string[]>([])

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    get user() {
      return mockUser.value
    },
    get userRoles() {
      return mockUserRoles.value
    },
  }),
}))
vi.mock('../BusinessAgentDrawer.vue', () => ({
  default: { template: '<div />' },
}))
vi.mock('../WorkstationAssistPanel.vue', () => ({
  default: { template: '<div data-testid="assist-panel"><slot name="chat" :active="false" /></div>' },
}))

enableAutoUnmount(afterEach)

describe('GlobalAssistantHost', () => {
  beforeEach(() => {
    mockUser.value = null
    mockUserRoles.value = []
    vi.restoreAllMocks()
  })

  it('科室主任等非业务助手授权角色不发起 /qc-agent/business/access 请求', async () => {
    mockUser.value = { id: 'director-1' }
    mockUserRoles.value = ['dept_director']
    const spy = vi.spyOn(businessAgentApi, 'access').mockResolvedValue({
      doctor_cases: [],
      doctor_case_count: 0,
      manager_scopes: [],
    })
    const wrapper = mount(GlobalAssistantHost)
    await flushPromises()
    expect(spy).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="global-assistant-host"]').exists()).toBe(false)
  })

  it('具备业务助手角色资格的账号正常探测授权并展示入口', async () => {
    mockUser.value = { id: 'admin-1' }
    mockUserRoles.value = ['admin']
    const spy = vi.spyOn(businessAgentApi, 'access').mockResolvedValue({
      doctor_cases: [],
      doctor_case_count: 0,
      manager_scopes: [{ institute_id: 'H1', department: '呼吸科' }],
    })
    const wrapper = mount(GlobalAssistantHost)
    await flushPromises()
    expect(spy).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="global-assistant-host"]').exists()).toBe(true)
  })
})
