import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import RunningInspectionPanel from '@/views/workstation-v4/components/qc/RunningInspectionPanel.vue'
import { inspectRunningRecord, type RunningInspection } from '@/services/sichuan-rule-workspace-service'

vi.mock('@/services/sichuan-rule-workspace-service', () => ({ inspectRunningRecord: vi.fn() }))
const inspect = vi.mocked(inspectRunningRecord)
const record = { institute_id: 'D', patient_id: 'P', visit_id: 'V' }
const as_of = '2026-04-10T12:00:00+08:00'
const sample: RunningInspection = {
  formal: false, status: 'HIGH', as_of,
  checks: [
    { rule_id: 'a', title: '主诉', phase: 'ready' },
    { rule_id: 'b', title: '首程', phase: 'need_coverage', due: as_of },
  ],
}
const create = () => mount(RunningInspectionPanel, { props: { record, sourceId: 'independent_cdm' } })
describe('运行试评', () => {
  it('只在主动试评后提交冻结时刻，版本变更清除旧结果', async () => {
    inspect.mockResolvedValueOnce({ success: true, data: sample })
      .mockResolvedValueOnce({ success: false, status: 409 })
    const panel = create()
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.text()).toContain('试评 1 项')
    expect(panel.text()).toContain('资料完整性待核实')
    expect(panel.emitted('formal')?.slice(-1)[0]).toEqual([false])
    await panel.get('.mq-btn--primary').trigger('click')
    await flushPromises()
    expect(inspect).toHaveBeenLastCalledWith('independent_cdm', record, as_of)
    expect(panel.text()).toContain('资料已变化')
    expect(panel.text()).not.toContain('主诉')
  })
  it.each(['source', 'visit'])('忽略切换 %s 后的迟到响应', async key => {
    let resolve!: (value: { success: boolean; data: RunningInspection }) => void
    inspect.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const panel = create()
    await panel.get('button').trigger('click')
    await panel.setProps(key === 'source' ? { sourceId: 'legacy_pg' } : { record: { ...record, visit_id: 'V2' } })
    resolve({ success: true, data: sample })
    await flushPromises()
    expect(panel.text()).not.toContain('主诉')
    expect(panel.emitted('formal')?.slice(-1)[0]).toEqual([null])
  })
  it.each(['LEAVING', 'NEW', 'CONFLICT', 'POSSIBLE', 'OUT'] as const)('%s 不可发起试评', async status => {
    inspect.mockResolvedValueOnce({ success: true, data: { ...sample, status, checks: [] } })
    const panel = create()
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.find('.mq-btn--primary').exists()).toBe(false)
    expect(panel.emitted('formal')?.slice(-1)[0]).toEqual([false])
  })
})
