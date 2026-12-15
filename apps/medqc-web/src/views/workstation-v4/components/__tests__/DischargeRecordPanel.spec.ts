import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { clinicalSourceForRequest } from '@/utils/clinical-source'
import DischargeRecordPanel from '../DischargeRecordPanel.vue'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/services/apiService', () => ({ apiClient: { post } }))

const identity = { institute_id: 'test', patient_id: 'synthetic', visit_id: 'visit-1' }
const documents = [{ key: 'end', document_type: 'discharge_record', title: '出院记录', content: '原件独有内容' }]
function open(canReview = true) {
  post.mockResolvedValueOnce({ data: { success: true, data: {
    mode: 'replay', can_review: canReview, version: 'v1', blockers: [], warnings: [],
    fields: [
      { key: 'course', title: '诊疗经过', text: '合成治疗', locked: false, evidence: [
        { quote: '合成治疗', title: '病程摘录', document_id: 'course' },
      ] },
      { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
    ],
  } } })
  return mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
}

describe('标准出院记录', () => {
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
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], output: { text: '已审核' } } } })
    await wrapper.get('input[type=checkbox]').setValue(true)
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][1]).toEqual({
      ...identity, confirmed: true, version: 'v1', values: { course: '合成治疗', medication: '合成药' },
    })
    expect(wrapper.text()).toContain('复制纯文本')
    await wrapper.get('textarea').setValue('补充')
    expect(wrapper.text()).not.toContain('复制纯文本')
    expect(wrapper.get('footer button').attributes('disabled')).toBeDefined()
    await wrapper.get('textarea').setValue('')
    expect(wrapper.get('input[type=checkbox]').attributes('disabled')).toBeDefined()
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
