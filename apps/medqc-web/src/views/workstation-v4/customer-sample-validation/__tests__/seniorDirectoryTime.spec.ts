import { mount, flushPromises } from '@vue/test-utils'
import Workbench from '../../semantic-rules/components/QCRecordCompareWorkbench.vue'
import { describe, expect, it } from 'vitest'
import { formatSeniorClock, seniorDirectoryClock } from '../medicalDocumentDisplay'

describe('当前病历池的查房时间', () => {
  it('将 Clinical 跨日时间显示为北京时间', () => {
    expect(seniorDirectoryClock({ directory_time: '2026-11-22T16:35:00Z', directory_time_source: 'clinical' }, '2026-11-17 09:00:00'))
      .toEqual({ directory_time: '2026-11-23 00:35:00', directory_time_source: 'clinical' })
  })
  it('旧接口保留提交、明确回退的更新时钟，其他记录时间不标为 Clinical', () => {
    expect(seniorDirectoryClock({}, '2026-11-17 09:00:00').directory_time_source).toBe('submit')
    expect(seniorDirectoryClock({ record_time_source: 'fallback_display_time', sort_time: '2026-11-17 10:00:00' }, '').directory_time_source).toBe('update')
    expect(seniorDirectoryClock({ record_time: '2026-12-01' }, '').directory_time_source).toBe('missing')
    expect(formatSeniorClock('not-time')).toBe('')
  })
})

it('实际病历池目录和详情按来源显示，保留两份同日文书', async () => {
  const base = {
    document_type: 'senior_course_record', title: '上级医师查房记录', content: '合成查房正文',
    enabled: true, has_content: true, content_loaded: true, submit_time: '2026-11-17 09:00:00',
  }
  const documents = [
    { ...base, key: 'B', directory_time_source: 'clinical' as const, directory_time: '2026-11-23 10:00:00' },
    { ...base, key: 'C', directory_time_source: 'submit' as const, directory_time: base.submit_time },
    { ...base, key: 'A', directory_time_source: 'clinical' as const, directory_time: '2026-11-23 10:00:00' },
  ]
  const wrapper = mount(Workbench, {
    props: { providedDocuments: documents, sourceView: 'current', documentOnly: true, issues: [], visitId: 'V-SYN' },
  })
  await flushPromises()
  await wrapper.get('input[type=search]').setValue('合成查房正文')
  const items = wrapper.findAll('button.record-document-item')
  expect(items).toHaveLength(3)
  expect(items[0].text()).toMatch(/提交时间.*11月17日/u)
  expect(items[1].text()).toMatch(/记录时间（Clinical）.*11月23日/u)
  await items[1].trigger('click')
  expect(wrapper.get('.record-document-select select').element).toHaveProperty('value', 'A')
  const toolbar = wrapper.get('.record-content-toolbar').text()
  expect(toolbar).toContain('记录时间（Clinical）2026-11-23 10:00:00')
  expect(toolbar).toContain('提交时间2026-11-17 09:00:00')
  wrapper.unmount()
})
