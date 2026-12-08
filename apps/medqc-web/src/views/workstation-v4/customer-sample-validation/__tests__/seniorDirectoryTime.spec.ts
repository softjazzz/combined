import { mount, flushPromises } from '@vue/test-utils'
import Workbench from '../../semantic-rules/components/QCRecordCompareWorkbench.vue'
import { describe, expect, it } from 'vitest'
import {
  formatSeniorClock,
  resolveMedicalDocumentTime,
  resolveMedicalDocumentTimeLabel,
  seniorDirectoryClock,
} from '../medicalDocumentDisplay'
import { normalizeEditableDocumentsResponse } from '../../../../services/manual-case-sample-service'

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
  it('区分后端已核验缺时间与后端未参与补充的查房文书', () => {
    const normalized = normalizeEditableDocumentsResponse(
      {
        documents: [
          {
            doc_key: 'doc-unverified',
            doc_type: 'senior_course_record',
            title: '上级医师查房记录',
            record_time: '2026-11-23 10:00:00',
            content: '合成未补充正文',
          },
          {
            doc_key: 'doc-unverified-submit',
            doc_type: 'senior_course_record',
            title: '上级医师查房记录',
            submit_time: '2026-11-23 11:00:00',
            content: '合成仅提交时间正文',
          },
          {
            doc_key: 'doc-verified-missing',
            doc_type: 'senior_course_record',
            title: '上级医师查房记录',
            record_time: '2026-11-23 10:00:00',
            directory_time: null,
            directory_time_source: 'missing',
            content: '合成已核验缺时间正文',
          },
        ],
      },
      { seniorDirectory: true },
    )
    const [unverified, unverifiedSubmit, verifiedMissing] = normalized.documents
    expect(unverified.directory_time_source).toBeUndefined()
    expect(resolveMedicalDocumentTime(unverified)).toBe('2026-11-23 10:00:00')
    expect(resolveMedicalDocumentTimeLabel(unverified)).toBe('记录时间')

    expect(unverifiedSubmit.directory_time_source).toBeUndefined()
    expect(resolveMedicalDocumentTime(unverifiedSubmit)).toBe('2026-11-23 11:00:00')
    expect(resolveMedicalDocumentTimeLabel(unverifiedSubmit)).toBe('提交时间')

    expect(verifiedMissing.directory_time_source).toBe('missing')
    expect(resolveMedicalDocumentTime(verifiedMissing)).toBe('')
    expect(resolveMedicalDocumentTimeLabel(verifiedMissing)).toBe('时间未提供')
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
