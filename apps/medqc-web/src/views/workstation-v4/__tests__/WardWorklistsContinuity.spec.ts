import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import {
  fetchMorningWorklist,
  fetchSbarWorklist,
  updateWardHandoverOrder,
  type WardCaseRef,
  type WardRosterPatient,
  type WardSbarWorklistResponse,
} from '@/services/ward-assistant-service'
import WardWorklistsPane, { type WorklistTabKind } from '../components/ai-clinical-doc/WardWorklistsPane.vue'

vi.mock('@/services/ward-assistant-service', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/ward-assistant-service')>(),
  fetchSbarWorklist: vi.fn(),
  fetchMorningWorklist: vi.fn(),
  updateWardHandoverOrder: vi.fn(),
}))

function patient(id: string, order = 1000): WardRosterPatient {
  return {
    institute_id: 'demo', patient_id: 'P-' + id, visit_id: id, bed_no: id, name: '示例' + id,
    department: '普外科', sex: '', age: null, diagnosis: '', admission_days: 3, post_op_days: null,
    is_starred: false, is_priority: false, personal_memo: '', shift_handover_note: '',
    shift_included: order !== 1000, shift_sort_order: order, last_viewed_at: null,
    has_unread: false, new_report_count: 0, new_consultation_count: 0, new_critical_count: 0,
    late_sync_count: 0, latest_clinical_time: null, latest_sync_time: null, open_todo_count: 0,
  }
}

const a = patient('12', 30)
const b = patient('05')
const c = patient('09', 40)
const patients = [a, b, c]
function list(...items: WardRosterPatient[]): WardSbarWorklistResponse {
  return {
    title: '交班', generated_at: '', signal_status: 'ok', unavailable_sources: [], plain_text: '',
    items: items.map((p) => ({ ...p, situation: '', background: '', assessment: '', recommendation: '' })),
  }
}

function mountRequest(target: WardCaseRef, revision = 1) {
  return mount(WardWorklistsPane, {
    props: {
      patients, windowKind: 'since_last', activeList: 'sbar', sourceRevision: 1,
      pendingHandover: { patient: target, sourceRevision: revision },
    },
  })
}

describe('从管床速览进入交班', () => {
  it('先按完整名单追加当前住院，既有顺序不变，重复加入不会取消或重复写入', async () => {
    vi.mocked(fetchSbarWorklist).mockResolvedValueOnce(list(a, c)).mockResolvedValue(list(a, c, patient('05', 50)))
    vi.mocked(updateWardHandoverOrder).mockResolvedValue({ updated: 1 })
    const wrapper = mountRequest(b)
    await flushPromises()
    expect(updateWardHandoverOrder).toHaveBeenCalledWith([{
      institute_id: 'demo', patient_id: 'P-05', visit_id: '05', shift_included: true, shift_sort_order: 50,
    }])
    expect(wrapper.findAll('.wa-sbar-card').map((row) => row.attributes('data-testid')))
      .toEqual(['wa-sbar-card-12', 'wa-sbar-card-09', 'wa-sbar-card-05'])
    await wrapper.setProps({ pendingHandover: { patient: b, sourceRevision: 1 } })
    await flushPromises()
    expect(updateWardHandoverOrder).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('handover-consumed')).toHaveLength(2)
    wrapper.unmount()
  })

  it('已在默认星标名单时明确选入，保留其他默认床并保持原顺序', async () => {
    vi.mocked(fetchSbarWorklist).mockResolvedValueOnce(list(patient('09'), b)).mockResolvedValue(list(patient('09', 10), patient('05', 20)))
    const wrapper = mountRequest(b)
    await flushPromises()
    expect(updateWardHandoverOrder).toHaveBeenCalledWith([
      expect.objectContaining({ visit_id: '09', shift_included: true, shift_sort_order: 10 }),
      expect.objectContaining({ visit_id: '05', shift_included: true, shift_sort_order: 20 }),
    ])
    wrapper.unmount()
  })

  it('来源切换、同床不同患者、读取失败均不得误写名单', async () => {
    vi.mocked(fetchSbarWorklist).mockResolvedValue(list(a))
    const stale = mountRequest(b, 0)
    await flushPromises()
    stale.unmount()
    const mismatch = mountRequest({ ...b, patient_id: 'P-X' })
    await flushPromises()
    expect(mismatch.emitted('notify')?.[0]?.[0]).toContain('重新选择')
    mismatch.unmount()
    vi.mocked(fetchSbarWorklist).mockRejectedValueOnce(new Error('读取失败'))
    const failure = mountRequest(b)
    await flushPromises()
    expect(failure.get('[data-testid="wa-sbar-pick-05"] input').attributes('disabled')).toBeDefined()
    failure.unmount()
    expect(updateWardHandoverOrder).not.toHaveBeenCalled()
  })

  it('退出清单再进入保持子页和未保存的交班建议，切源清除', async () => {
    vi.mocked(fetchSbarWorklist).mockResolvedValue(list(a))
    const parent = defineComponent({
      components: { WardWorklistsPane },
      setup: () => ({
        patients, visible: ref(true), revision: ref(1),
        tab: ref<WorklistTabKind>('morning'), drafts: ref<Record<string, string>>({}),
      }),
      template: `<WardWorklistsPane v-if="visible" v-model:active-list="tab" v-model:draft-notes="drafts"
        :source-revision="revision" :patients="patients" window-kind="since_last" />`,
    })
    const wrapper = mount(parent)
    await flushPromises()
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()
    const field = () => wrapper.get<HTMLTextAreaElement>('[data-testid="wa-sbar-r-12"]')
    await field().setValue('手写草稿')
    wrapper.vm.visible = false
    await flushPromises()
    wrapper.vm.visible = true
    await flushPromises()
    expect(fetchMorningWorklist).toHaveBeenCalledTimes(1)
    expect(field().element.value).toBe('手写草稿')
    wrapper.vm.revision = 2
    await flushPromises()
    expect(field().element.value).toBe('')
    wrapper.unmount()
  })
})
