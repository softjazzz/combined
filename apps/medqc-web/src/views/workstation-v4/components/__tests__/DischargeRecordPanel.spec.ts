import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { Modal } from 'ant-design-vue'
import { clinicalSourceForRequest } from '@/utils/clinical-source'
import DischargeRecordPanel from '../DischargeRecordPanel.vue'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/services/apiService', () => ({ apiClient: { post } }))

const identity = { institute_id: 'test', patient_id: 'synthetic', visit_id: 'visit-1' }
const documents = [{ key: 'end', document_type: 'discharge_record', title: '出院记录', content: '原件独有内容' }]
function open(canReview = true, empty = false, unavailable = false, inpatient = false) {
  post.mockReset()
  post.mockResolvedValueOnce({ data: { success: true, data: {
    mode: inpatient ? 'inpatient' : 'replay', can_review: canReview, version: 'v1', blockers: unavailable ? ['处方不在取材时段'] : [], warnings: [],
    verification: { prescription: unavailable ? 'unavailable' : empty ? 'empty' : 'available', opinions: [], diagnoses: [] },
    fields: [
      ...(inpatient ? [{ key: 'discharge_dx', title: '出院诊断', text: '', locked: false, evidence: [] }] : []),
      { key: 'course', title: '诊疗经过', text: '合成治疗', locked: false, evidence: [
        { quote: '合成治疗', title: '病程摘录', document_id: 'course' },
      ] },
      { key: 'medication', title: '出院带药', text: empty ? '' : '合成药', locked: !empty, source: '有效处方', evidence: [] },
    ],
  } } })
  return mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
}

describe('标准出院记录', () => {
  it.each(['qwen4-35b-a3b', 'qwen3.8-flash'])('仅起草携带 %s，重生成失败保留编辑', async model => {
    const wrapper = open()
    await wrapper.get('.empty select').setValue(model)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[0][1]).toEqual({ ...identity, model })
    await wrapper.get('textarea').setValue('保留这份修改')
    await wrapper.get('.toolbar button').trigger('click')
    post.mockRejectedValueOnce(new Error('调用失败'))
    wrapper.getComponent(Modal).vm.$emit('ok')
    await flushPromises()
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('保留这份修改')
    expect(wrapper.text()).toContain('已保留当前稿')
    wrapper.unmount()
  })

  it('在院待核定诊断与正文错误分开显示，不能绕过自检进入审核', async () => {
    const wrapper = open(true, false, false, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('出院诊断待核定')
    expect(wrapper.text()).not.toContain('出院诊断未填写')
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [], pending: ['discharge_dx'], tasks: {}, check_id: 'c',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('审核并准备导出')
    await wrapper.get('[aria-label="出院诊断"]').setValue('合成诊断')
    expect(wrapper.text()).not.toContain('出院诊断待核定')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    wrapper.unmount()
  })

  it('发出纯三键，原件仅可对照，审核后开放且修改自动失效', async () => {
    const wrapper = open()
    expect(post).not.toHaveBeenCalled()
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/api/v1/discharge-records/generate', identity, expect.anything())
    expect(clinicalSourceForRequest(post.mock.calls[0][0], 'post')).toBe('independent_cdm')
    expect(wrapper.text()).not.toContain('原件独有内容')
    expect(wrapper.text()).not.toContain('复制纯文本')
    expect(wrapper.findAll('textarea')).toHaveLength(1)
    await wrapper.get('.source').trigger('click')
    expect(wrapper.text()).toContain('病程摘录')
    await wrapper.findAll('.mq-segmented__item')[2].trigger('click')
    expect(wrapper.text()).toContain('原件独有内容')
    await wrapper.findAll('.mq-segmented__item')[0].trigger('click')
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: { approval: '核对出院决定' }, check_id: 'c1' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][0]).toBe('/api/v1/discharge-records/check')
    expect(wrapper.get('footer input').attributes('disabled')).toBeDefined()
    await wrapper.get('.review-task input').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], output: { text: '已审核' } } } })
    await wrapper.get('footer input').setValue(true)
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[2][1]).toEqual({
      medication_decision: 'verify', none_reason: '', check_id: 'c1', acknowledged: ['approval'],
      ...identity, confirmed: true, version: 'v1', values: { course: '合成治疗', medication: '合成药' },
    })
    expect(wrapper.text()).toContain('复制纯文本')
    await wrapper.get('textarea').setValue('补充')
    expect(wrapper.text()).not.toContain('复制纯文本')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    expect((wrapper.get('.review-item input').element as HTMLInputElement).checked).toBe(false)
    await wrapper.get('textarea').setValue('')
    expect(wrapper.text()).toContain('诊疗经过未填写')
    wrapper.unmount()
  })

  it('空处方须明确选择无药，改稿后撤销，不能沿用旧核对单', async () => {
    const wrapper = open(true, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂未取得可用处方')
    await wrapper.get('.review-item input').setValue(true)
    await wrapper.get('[aria-label="无带药核实依据"]').setValue('查阅合成病程')
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: { approval: '核对出院决定' }, check_id: 'c2' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][1]).toMatchObject({
      medication_decision: 'none', none_reason: '查阅合成病程', values: { medication: '无出院带药' },
    })
    await wrapper.get('.paper textarea').setValue('病程有更正')
    expect(wrapper.find('.review-task').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂未取得可用处方')
    wrapper.unmount()
  })

  it('编辑正文保留核对区，只有点击依据才切换，核对区直接展示处方', async () => {
    const wrapper = open()
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    await wrapper.get('textarea').trigger('focusin')
    await wrapper.get('textarea').trigger('click')
    expect(wrapper.get('.rx-lines').text()).toBe('合成药')
    await wrapper.get('.source').trigger('click')
    expect(wrapper.text()).toContain('病程摘录')
    wrapper.unmount()
  })

  it('处方不可用时只保留具体阻断原因，不提供无带药选项', async () => {
    const wrapper = open(true, true, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.review-item input').exists()).toBe(false)
    expect(wrapper.text()).toContain('需重新取材')
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['处方不在取材时段', '出院带药缺失或含占位符', '暂未取得可核验处方，不能确认无带药'],
      tasks: {}, check_id: 'check',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.problem p').map(x => x.text())).toEqual(['处方不在取材时段'])
    expect(wrapper.find('footer input').exists()).toBe(false)
    wrapper.unmount()
  })

  it('只读角色不展示确认入口', async () => {
    const wrapper = open(false)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('只读预览')
    expect(wrapper.find('footer button').exists()).toBe(false)
    expect(wrapper.get('textarea').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
