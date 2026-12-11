import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import { normalizeEditableDocumentsResponse } from '../../../../services/manual-case-sample-service'
import DetailSidebar from '../../components/DetailSidebar.vue'
import Workbench from '../../semantic-rules/components/QCRecordCompareWorkbench.vue'
import { buildFallbackTreeFromDocs, resolveDocDisplayTitle } from '../../utils/documentDisplay'

describe('病历池检查报告目录与详情标题渲染', () => {
  it('覆盖四类合成检查报告：具名报告、同日两份不同检查、多明细汇总与空白回退', async () => {
    const apiResponse = {
      data: {
        documents: [
          {
            id: 'SYN_EXAM_1',
            doc_id: 'SYN_EXAM_1',
            doc_key: 'exam_item_report::SYN_EXAM_1',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'SYN_EXAM_1',
            document_title: '经皮动静脉造影术(检查)',
            doc_name: '经皮动静脉造影术(检查)',
            label: '经皮动静脉造影术(检查)',
            record_time: '2026-12-01 10:30:00',
            sort_time: '2026-12-01 10:30:00',
            has_content: true,
            content: '报告时间：2026-12-01 10:30:00\n检查项目：经皮动静脉造影术(检查)\n检查所见：合成造影所见。',
          },
          {
            id: 'SYN_EXAM_2',
            doc_id: 'SYN_EXAM_2',
            doc_key: 'exam_item_report::SYN_EXAM_2',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'SYN_EXAM_2',
            document_title: '腰椎MRI平扫',
            doc_name: '腰椎MRI平扫',
            label: '腰椎MRI平扫',
            record_time: '2026-12-01 10:30:00',
            sort_time: '2026-12-01 10:30:00',
            has_content: true,
            content: '报告时间：2026-12-01 10:30:00\n检查项目：腰椎MRI平扫\n检查所见：合成MRI所见。',
          },
          {
            id: 'SYN_EXAM_3',
            doc_id: 'SYN_EXAM_3',
            doc_key: 'exam_item_report::SYN_EXAM_3',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'SYN_EXAM_3',
            document_title: '胸部CT平扫等2项',
            doc_name: '胸部CT平扫等2项',
            label: '胸部CT平扫等2项',
            record_time: '2026-12-02 09:00:00',
            sort_time: '2026-12-02 09:00:00',
            has_content: true,
            content: '报告时间：2026-12-02 09:00:00\n检查项目：胸部CT平扫\n检查所见：合成多明细所见。',
          },
          {
            id: 'SYN_EXAM_4',
            doc_id: 'SYN_EXAM_4',
            doc_key: 'exam_item_report::SYN_EXAM_4',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'SYN_EXAM_4',
            document_title: '检查报告',
            doc_name: '检查报告',
            label: '检查报告',
            record_time: '2026-12-03 08:15:00',
            sort_time: '2026-12-03 08:15:00',
            has_content: true,
            content: '报告时间：2026-12-03 08:15:00\n检查所见：合成空白名称所见。',
          },
        ],
      },
    }

    const normalized = normalizeEditableDocumentsResponse(apiResponse)
    expect(normalized.documents.map((doc) => doc.document_type)).toEqual([
      'exam_item_report',
      'exam_item_report',
      'exam_item_report',
      'exam_item_report',
    ])

    // 1) 病历池抽屉实际使用的目录与详情组件（QCRecordCompareWorkbench + ReadonlyMedicalDocumentDirectory）
    const wrapper = mount(Workbench, {
      props: {
        providedDocuments: normalized.documents,
        sourceView: 'current',
        documentOnly: true,
        issues: [],
        visitId: 'SYN_VISIT_01',
      },
    })
    await flushPromises()

    const directoryButtons = wrapper.findAll('button.record-document-item')
    expect(directoryButtons).toHaveLength(4)
    const directoryTitles = directoryButtons.map((btn) => btn.get('strong').text().trim())
    expect(directoryTitles).toEqual([
      '经皮动静脉造影术(检查)',
      '腰椎MRI平扫',
      '胸部CT平扫等2项',
      '检查报告',
    ])

    // 逐份点击目录项，核对详情标题栏与正文均正确且未串组、未被“病案首页/检查报告”覆盖
    const expectedDetails = [
      { title: '经皮动静脉造影术(检查)', snippet: '合成造影所见' },
      { title: '腰椎MRI平扫', snippet: '合成MRI所见' },
      { title: '胸部CT平扫等2项', snippet: '合成多明细所见' },
      { title: '检查报告', snippet: '合成空白名称所见' },
    ]
    for (const [index, expected] of expectedDetails.entries()) {
      await directoryButtons[index].trigger('click')
      await flushPromises()
      expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe(expected.title)
      expect(wrapper.text()).toContain(expected.snippet)
    }
    wrapper.unmount()

    // 2) 工作台侧边栏目录树（DetailSidebar + buildFallbackTreeFromDocs + resolveDocDisplayTitle）
    const docsForSidebar = apiResponse.data.documents.map((item) => ({
      ...item,
      length: item.content.length,
    }))
    const fallbackTree = buildFallbackTreeFromDocs(docsForSidebar)
    const examGroup = fallbackTree.find((group) => group.key === 'exam_lab')
    expect(examGroup?.children.map((node) => node.title)).toEqual([
      '经皮动静脉造影术(检查)',
      '腰椎MRI平扫',
      '胸部CT平扫等2项',
      '检查报告',
    ])
    expect(resolveDocDisplayTitle(docsForSidebar[0])).toBe('经皮动静脉造影术(检查)')
    expect(resolveDocDisplayTitle(docsForSidebar[1])).toBe('腰椎MRI平扫')

    const sidebarWrapper = mount(DetailSidebar, {
      props: {
        record: { id: 'SYN_VISIT_01', visitId: 'SYN_VISIT_01', name: '合成患者' } as any,
        documents: docsForSidebar as any,
        documentsTree: fallbackTree,
        documentsLoading: false,
        activeDocType: 'exam_item_report::SYN_EXAM_1',
      },
    })
    await flushPromises()
    const sidebarText = sidebarWrapper.text()
    expect(sidebarText).toContain('经皮动静脉造影术(检查)')
    expect(sidebarText).toContain('腰椎MRI平扫')
    expect(sidebarText).toContain('胸部CT平扫等2项')
    expect(sidebarText).toContain('检查报告')
    sidebarWrapper.unmount()
  })
})
