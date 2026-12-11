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

  it('P1/P2 回归：独立报告保持各自目录节点、文书键与正文隔离，同报告多明细保持单节点且保留全部明细', async () => {
    const apiResponse = {
      data: {
        documents: [
          {
            id: '2026-12-01 10:30:00::脑动脉CTA',
            doc_id: '2026-12-01 10:30:00::脑动脉CTA',
            doc_key: 'exam_item_report::2026-12-01 10:30:00::脑动脉CTA',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: '2026-12-01 10:30:00::脑动脉CTA',
            document_title: '脑动脉CTA',
            doc_name: '脑动脉CTA',
            label: '脑动脉CTA',
            record_time: '2026-12-01 10:30:00',
            sort_time: '2026-12-01 10:30:00',
            has_content: true,
            content: '报告时间：2026-12-01 10:30:00\n检查项目：CTA\n检查所见：脑动脉合成所见。',
          },
          {
            id: '2026-12-01 10:30:00::肾动脉CTA',
            doc_id: '2026-12-01 10:30:00::肾动脉CTA',
            doc_key: 'exam_item_report::2026-12-01 10:30:00::肾动脉CTA',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: '2026-12-01 10:30:00::肾动脉CTA',
            document_title: '肾动脉CTA',
            doc_name: '肾动脉CTA',
            label: '肾动脉CTA',
            record_time: '2026-12-01 10:30:00',
            sort_time: '2026-12-01 10:30:00',
            has_content: true,
            content: '报告时间：2026-12-01 10:30:00\n检查项目：CTA\n检查所见：肾动脉合成所见。',
          },
          {
            id: 'RPT_HEAD',
            doc_id: 'RPT_HEAD',
            doc_key: 'exam_item_report::RPT_HEAD',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'RPT_HEAD',
            document_title: '头颅 CT 报告',
            doc_name: '头颅 CT 报告',
            label: '头颅 CT 报告',
            record_time: '2026-12-02 09:00:00',
            sort_time: '2026-12-02 09:00:00',
            has_content: true,
            content: '报告时间：2026-12-02 09:00:00\n检查项目：头颅 CT\n检查所见：头颅独立报告所见。',
          },
          {
            id: 'RPT_CHEST',
            doc_id: 'RPT_CHEST',
            doc_key: 'exam_item_report::RPT_CHEST',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'RPT_CHEST',
            document_title: '胸部 CT 报告',
            doc_name: '胸部 CT 报告',
            label: '胸部 CT 报告',
            record_time: '2026-12-02 09:00:00',
            sort_time: '2026-12-02 09:00:00',
            has_content: true,
            content: '报告时间：2026-12-02 09:00:00\n检查项目：胸部 CT\n检查所见：胸部独立报告所见。',
          },
          {
            id: 'SYN_MULTI_1',
            doc_id: 'SYN_MULTI_1',
            doc_key: 'exam_item_report::SYN_MULTI_1',
            doc_type: 'exam_item_report',
            type: 'exam_item_report',
            source_table: 'exam_item_report',
            document_id: 'SYN_MULTI_1',
            document_title: '胸部CT平扫等2项',
            doc_name: '胸部CT平扫等2项',
            label: '胸部CT平扫等2项',
            record_time: '2026-12-03 10:00:00',
            sort_time: '2026-12-03 10:00:00',
            has_content: true,
            content:
              '报告时间：2026-12-03 10:00:00\n检查项目：胸部CT平扫\n检查所见：明细一胸部所见。\n检查项目：上腹部CT平扫\n检查所见：明细二上腹所见。',
          },
        ],
      },
    }

    const normalized = normalizeEditableDocumentsResponse(apiResponse)
    expect(new Set(normalized.documents.map((doc) => doc.key)).size).toBe(5)

    const wrapper = mount(Workbench, {
      props: {
        providedDocuments: normalized.documents,
        sourceView: 'current',
        documentOnly: true,
        issues: [],
        visitId: 'SYN_VISIT_P1_P2',
      },
    })
    await flushPromises()

    const buttons = wrapper.findAll('button.record-document-item')
    expect(buttons).toHaveLength(5)
    expect(buttons.map((btn) => btn.get('strong').text().trim())).toEqual([
      '脑动脉CTA',
      '肾动脉CTA',
      '头颅 CT 报告',
      '胸部 CT 报告',
      '胸部CT平扫等2项',
    ])

    // 逐一点开 P1 两份报告：各自只含本报告所见
    await buttons[0].trigger('click')
    await flushPromises()
    expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe('脑动脉CTA')
    expect(wrapper.get('.record-content-column').text()).toContain('脑动脉合成所见')
    expect(wrapper.get('.record-content-column').text()).not.toContain('肾动脉合成所见')

    await buttons[1].trigger('click')
    await flushPromises()
    expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe('肾动脉CTA')
    expect(wrapper.get('.record-content-column').text()).toContain('肾动脉合成所见')
    expect(wrapper.get('.record-content-column').text()).not.toContain('脑动脉合成所见')

    // 逐一点开 P2 两份报告：各自只含本报告所见
    await buttons[2].trigger('click')
    await flushPromises()
    expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe('头颅 CT 报告')
    expect(wrapper.get('.record-content-column').text()).toContain('头颅独立报告所见')
    expect(wrapper.get('.record-content-column').text()).not.toContain('胸部独立报告所见')

    await buttons[3].trigger('click')
    await flushPromises()
    expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe('胸部 CT 报告')
    expect(wrapper.get('.record-content-column').text()).toContain('胸部独立报告所见')
    expect(wrapper.get('.record-content-column').text()).not.toContain('头颅独立报告所见')

    // 同报告多明细保持单节点且保留全部明细所见
    await buttons[4].trigger('click')
    await flushPromises()
    expect(wrapper.get('.record-content-toolbar strong').text().trim()).toBe('胸部CT平扫等2项')
    expect(wrapper.get('.record-content-column').text()).toContain('明细一胸部所见')
    expect(wrapper.get('.record-content-column').text()).toContain('明细二上腹所见')

    wrapper.unmount()
  })
})
