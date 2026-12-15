import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import router from '@/router'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import MdtMaterialRoute from '../../MdtMaterialRoute.vue'
import MdtMaterialView from '../../MdtMaterialView.vue'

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
