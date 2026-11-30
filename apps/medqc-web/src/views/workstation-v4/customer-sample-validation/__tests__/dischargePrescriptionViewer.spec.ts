import { flushPromises, mount } from '@vue/test-utils'
import { ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const confirmedResultsOnlyRef = ref(false)
const mockGetDocuments = vi.fn()
const mockGetDocument = vi.fn()
const mockGetPrescriptions = vi.fn()

vi.mock('@/composables/useQcResultVisibility', () => ({
  useQcResultVisibility: () => ({
    confirmedResultsOnly: confirmedResultsOnlyRef,
  }),
}))

vi.mock('@/services/manual-case-sample-service', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/manual-case-sample-service')>()
  return {
    ...actual,
    getEditableMedicalRecordDocuments: (...args: unknown[]) => mockGetDocuments(...args),
    getEditableMedicalRecordDocument: (...args: unknown[]) => mockGetDocument(...args),
    getDischargePrescriptions: (...args: unknown[]) => mockGetPrescriptions(...args),
  }
})

import QCRecordCompareWorkbench from '@/views/workstation-v4/semantic-rules/components/QCRecordCompareWorkbench.vue'
import type { SingleRecordQcResultItem } from '../single-record-result-model'
import type { EditableMedicalRecordDocument } from '../types'

function makeCase237203Documents(): EditableMedicalRecordDocument[] {
  return [
    {
      key: 'adm-237203',
      source_document_id: 'adm-237203',
      source_ref: 'src_adm_237203_00000000000000',
      document_type: 'admission_record',
      source_table: 'admission_record',
      execution_domain: 'admission',
      title: '入院记录',
      record_time: '2026-10-10 09:00:00',
      has_content: true,
      content_loaded: true,
      content: '入院记录正文：急性冠脉综合征。',
      sections: [
        {
          key: 'chief_complaint',
          label: '主诉',
          text: '胸痛3小时。',
          source_field: 'chief_complaint',
        },
      ],
    },
    {
      key: 'dis-237203',
      source_document_id: 'dis-237203',
      source_ref: 'src_dis_237203_00000000000000',
      document_type: 'discharge_record',
      source_table: 'discharge_record',
      execution_domain: 'discharge',
      title: '出院记录',
      record_time: '2026-10-12 10:00:00',
      has_content: true,
      content_loaded: true,
      content:
        '入院情况：胸痛入院。\n出院医嘱\n1.阿司匹林肠溶片 100mg 口服 Qd；\n2.硫酸氢氯吡格雷片 75mg 口服 Qd；\n3.阿托伐他汀钙片 20mg 口服 Qn；\n4.琥珀酸美托洛尔缓释片 47.5mg 口服 Qd；\n5.培哚普利叔丁胺片 4mg 口服 Qd；\n6.单硝酸异山梨酯缓释片 40mg 口服 Qd。',
      sections: [
        {
          key: 'admission_condition',
          label: '入院情况',
          text: '胸痛入院。',
          source_field: 'admission_condition',
        },
        {
          key: 'discharge_order',
          label: '出院医嘱',
          text:
            '1.阿司匹林肠溶片 100mg 口服 Qd；\n' +
            '2.硫酸氢氯吡格雷片 75mg 口服 Qd；\n' +
            '3.阿托伐他汀钙片 20mg 口服 Qn；\n' +
            '4.琥珀酸美托洛尔缓释片 47.5mg 口服 Qd；\n' +
            '5.培哚普利叔丁胺片 4mg 口服 Qd；\n' +
            '6.单硝酸异山梨酯缓释片 40mg 口服 Qd。',
          source_field: 'discharge_order',
        },
      ],
    },
  ]
}

function makeCase237203PrescriptionResult() {
  return {
    availability_status: 'available' as const,
    material_source: 'current',
    message: '',
    total_prescriptions: 1,
    total_items: 7,
    prescriptions: [
      {
        prescription_id: 'RX-237203-01',
        order_type: '出院带药',
        order_status: '完成',
        prescribed_datetime: '2026-10-12 09:30:00',
        prescribed_doctor: '张医生',
        dept_name: '心血管内科',
        items: [
          {
            item_key: 'RX-237203-01::ITEM-1',
            prescription_id: 'RX-237203-01',
            drug_name: '阿司匹林肠溶片',
            specification: '100mg×30片',
            single_dose_display: '100 mg',
            route: '口服',
            frequency: 'Qd',
          },
          {
            item_key: 'RX-237203-01::ITEM-2',
            prescription_id: 'RX-237203-01',
            drug_name: '硫酸氢氯吡格雷片',
            specification: '75mg×7片',
            single_dose_display: '75 mg',
            route: '口服',
            frequency: 'Qd',
          },
          {
            item_key: 'RX-237203-01::ITEM-3',
            prescription_id: 'RX-237203-01',
            drug_name: '阿托伐他汀钙片',
            specification: '20mg×7片',
            single_dose_display: '20 mg',
            route: '口服',
            frequency: 'Qn',
          },
          {
            item_key: 'RX-237203-01::ITEM-4',
            prescription_id: 'RX-237203-01',
            drug_name: '琥珀酸美托洛尔缓释片',
            specification: '47.5mg×7片',
            single_dose_display: '47.5 mg',
            route: '口服',
            frequency: 'Qd',
          },
          {
            item_key: 'RX-237203-01::ITEM-5',
            prescription_id: 'RX-237203-01',
            drug_name: '培哚普利叔丁胺片',
            specification: '4mg×30片',
            single_dose_display: '4 mg',
            route: '口服',
            frequency: 'Qd',
          },
          {
            item_key: 'RX-237203-01::ITEM-6',
            prescription_id: 'RX-237203-01',
            drug_name: '单硝酸异山梨酯缓释片',
            specification: '40mg×24片',
            single_dose_display: '40 mg',
            route: '',
            frequency: '',
          },
          {
            item_key: 'RX-237203-01::ITEM-7',
            prescription_id: 'RX-237203-01',
            drug_name: '速效救心丸',
            specification: '40mg×200粒',
            single_dose_display: '6丸',
            route: '舌下含服',
            frequency: '必要时',
          },
        ],
      },
    ],
  }
}

function mountWorkbench(props: Record<string, unknown>) {
  return mount(QCRecordCompareWorkbench, {
    props: {
      visitId: '237203',
      instituteId: 'H-LX',
      patientId: 'PAT-237203',
      issues: [],
      ...props,
    },
    global: {
      stubs: {
        HospitalLoading: { template: '<div data-testid="hospital-loading-stub"><slot /></div>' },
        MqIcon: true,
        QcResultFeedbackControl: true,
        QcRemediationSuggestion: true,
        CriterionResultBlock: true,
        ConsultationRecommendationSummary: true,
        ExamLabEventResultBlock: true,
        TimelinessResultBlock: true,
        ReadonlyFrontpageContent: true,
        ReadonlyMedicalDocumentContent: true,
      },
    },
  })
}

describe('出院带药处方查看与质控证据对照', () => {
  beforeEach(() => {
    confirmedResultsOnlyRef.value = false
    mockGetDocuments.mockReset()
    mockGetDocument.mockReset()
    mockGetPrescriptions.mockReset()
  })

  it('keeps Admission Record selected by default in 查看病历 and lazy-loads discharge prescriptions on click (Case 237203)', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions.mockResolvedValue({
      success: true,
      data: makeCase237203PrescriptionResult(),
    })

    const wrapper = mountWorkbench({
      documentOnly: true,
      sourceView: 'current',
    })
    await flushPromises()

    // 默认先打开入院记录，未触发处方请求
    expect(wrapper.find('.record-content-toolbar strong').text()).toBe('入院记录')
    expect(mockGetPrescriptions).not.toHaveBeenCalled()

    // 左侧文书目录存在「医嘱与用药」->「出院带药处方」
    const ordersToggle = wrapper.find('[data-testid="record-document-group-toggle-order"]')
    expect(ordersToggle.exists()).toBe(true)
    await ordersToggle.trigger('click')

    const rxEntry = wrapper.find('[data-testid="record-document-discharge-prescription"]')
    expect(rxEntry.exists()).toBe(true)
    expect(rxEntry.text()).toContain('出院带药处方')

    await rxEntry.trigger('click')
    await flushPromises()

    expect(mockGetPrescriptions).toHaveBeenCalledTimes(1)
    expect(mockGetPrescriptions).toHaveBeenCalledWith('237203', {
      institute_id: 'H-LX',
      patient_id: 'PAT-237203',
      visit_id: '237203',
      source_view: 'current',
    })

    const headers = wrapper
      .findAll('.discharge-prescription-table th')
      .map((cell) => cell.text().trim())
    expect(headers).toEqual(['药名', '规格', '单次剂量及单位', '给药途径', '频次'])

    const rows = wrapper.findAll('[data-testid="discharge-prescription-row"]')
    expect(rows).toHaveLength(7)

    // 速效救心丸：包装规格与单次剂量分开展示
    const suxiaoCells = rows[6].findAll('td').map((cell) => cell.text().trim())
    expect(suxiaoCells).toEqual(['速效救心丸', '40mg×200粒', '6丸', '舌下含服', '必要时'])

    // 缺失字段显示“未提供”
    const isosorbideCells = rows[5].findAll('td').map((cell) => cell.text().trim())
    expect(isosorbideCells).toEqual([
      '单硝酸异山梨酯缓释片',
      '40mg×24片',
      '40 mg',
      '未提供',
      '未提供',
    ])
  })

  it('provides both 08-01-02 buttons, highlights unique matching drug without dropping all 7 rows, and locates 出院医嘱 section without fabricating missing drugs', async () => {
    const docs = makeCase237203Documents()
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: {
        documents: docs.map((doc) => ({
          ...doc,
          content: '',
          sections: [],
          has_content: true,
          content_loaded: false,
        })),
      },
    })
    mockGetDocument.mockImplementation((_visitId: string, summary: EditableMedicalRecordDocument) => {
      const full = docs.find((doc) => doc.key === summary.key)
      return Promise.resolve({ success: true, data: full })
    })
    mockGetPrescriptions.mockResolvedValue({
      success: true,
      data: makeCase237203PrescriptionResult(),
    })

    const item080102: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      source_document: '出院记录',
      status: 'non_compliant',
      conclusion: '处方7种、漏写1种（速效救心丸）。',
      customer_display_facts: {
        verification_kind: 'discharge_medication_completeness_check',
        medication_count: 6,
        prescription_medication_count: 7,
        missing_drug_names: ['速效救心丸'],
        required_fields: ['drug_name', 'dose', 'route', 'duration'],
        missing_fields: ['drug_name'],
      },
      evidence: [
        {
          source_ref: 'src_dis_237203_00000000000000',
          source_type: 'discharge_record',
          source_label: '出院记录',
          field_path: 'discharge_order',
        },
      ],
    }

    const wrapper = mountWorkbench({
      sourceView: 'saved',
      lazyResultDocuments: true,
      jobId: 'job-237203',
      recordRef: 'rec-237203',
      singleRecordItems: [item080102],
    })
    await flushPromises()

    const rxBtn = wrapper.find('[data-testid="discharge-080102-view-prescription"]')
    const disBtn = wrapper.find('[data-testid="discharge-080102-view-discharge-record"]')
    expect(rxBtn.exists()).toBe(true)
    expect(disBtn.exists()).toBe(true)

    // 点击「查看处方明细」-> 仅高亮速效救心丸并保留全部7行
    await rxBtn.trigger('click')
    await flushPromises()

    expect(mockGetPrescriptions).toHaveBeenCalledWith('237203', {
      institute_id: 'H-LX',
      patient_id: 'PAT-237203',
      visit_id: '237203',
      source_view: 'saved',
      job_id: 'job-237203',
      record_ref: 'rec-237203',
    })
    const rows = wrapper.findAll('[data-testid="discharge-prescription-row"]')
    expect(rows).toHaveLength(7)
    const focused = rows.filter((row) => row.classes('is-focused-target'))
    expect(focused).toHaveLength(1)
    expect(focused[0].text()).toContain('速效救心丸')

    // 点击「查看出院记录原文」-> 切到出院记录并定位到出院医嘱段，绝不伪造“速效救心丸”
    await disBtn.trigger('click')
    await flushPromises()

    expect(wrapper.find('.record-content-toolbar strong').text()).toBe('出院记录')
    const matchedSection = wrapper.find('.record-content-section.is-evidence-target')
    expect(matchedSection.exists()).toBe(true)
    expect(matchedSection.find('.record-content-section-title').text()).toBe('出院医嘱')
    expect(wrapper.find('.record-content-sections').text()).not.toContain('速效救心丸')
  })

  it('preserves verbatim values on both sides in Case 249588 and supports 0799a98ab medication_issues', async () => {
    const disContent =
      '出院医嘱：1.瑞巴派特0.1 一天三次；2.螺内酯20mng 一天一次；3.雷贝拉唑10mg 每日一次。'
    const docs249588: EditableMedicalRecordDocument[] = [
      {
        key: 'dis-249588',
        source_document_id: 'dis-249588',
        source_ref: 'src_dis_249588',
        document_type: 'discharge_record',
        source_table: 'discharge_record',
        title: '出院记录',
        has_content: true,
        content_loaded: true,
        content: disContent,
        sections: [
          {
            key: 'discharge_order',
            label: '出院医嘱',
            text: disContent,
            source_field: 'discharge_order',
          },
        ],
      },
    ]

    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: docs249588 },
    })
    mockGetPrescriptions.mockResolvedValue({
      success: true,
      data: {
        availability_status: 'available',
        material_source: 'current',
        total_prescriptions: 1,
        total_items: 9,
        prescriptions: [
          {
            prescription_id: 'RX-249588-01',
            order_status: '完成',
            items: [
              {
                item_key: 'RX-249588::1',
                prescription_id: 'RX-249588-01',
                drug_name: '瑞巴派特',
                specification: '0.1 g×24片',
                single_dose_display: '0.1 g',
                route: '口服',
                frequency: '一天三次',
              },
              {
                item_key: 'RX-249588::2',
                prescription_id: 'RX-249588-01',
                drug_name: '螺内酯',
                specification: '20 mg×100片',
                single_dose_display: '20 mg',
                route: '口服',
                frequency: '一天一次',
              },
              ...Array.from({ length: 7 }, (_, i) => ({
                item_key: `RX-249588::extra-${i}`,
                prescription_id: 'RX-249588-01',
                drug_name: `合成药${i + 3}`,
                specification: '10mg',
                single_dose_display: '10 mg',
                route: '口服',
                frequency: 'Qd',
              })),
            ],
          },
        ],
      },
    })

    const item0799Compat: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      source_document: '出院记录',
      status: 'non_compliant',
      conclusion: '存在单次剂量或单位问题。',
      customer_display_facts: {
        verification_kind: 'discharge_medication_completeness_check',
        medication_count: 9,
        required_fields: ['drug_name', 'dose', 'route', 'duration'],
        missing_fields: ['dose'],
        // 兼容未合并的 0799a98ab 输出格式
        medication_issues: [
          {
            drug_name: '瑞巴派特',
            field: 'dose',
            reason: 'unit_missing',
            quote: '瑞巴派特0.1 一天三次',
          },
          {
            drug_name: '螺内酯',
            field: 'dose',
            reason: 'unit_suspect',
            quote: '螺内酯20mng 一天一次',
          },
        ],
      },
      evidence: [
        {
          source_ref: 'src_dis_249588',
          source_type: 'discharge_record',
          source_label: '出院记录',
          field_path: 'discharge_order',
        },
      ],
    }

    const wrapper = mountWorkbench({
      visitId: '249588',
      patientId: 'PAT-249588',
      sourceView: 'saved',
      jobId: 'job-249588',
      singleRecordItems: [item0799Compat],
    })
    await flushPromises()

    await wrapper.find('[data-testid="discharge-080102-view-prescription"]').trigger('click')
    await flushPromises()

    const rxText = wrapper.find('[data-testid="discharge-prescription-list"]').text()
    expect(rxText).toContain('0.1 g')
    expect(rxText).toContain('20 mg')
    // 多药存在问题时展示候选提示，不默认选第一条
    expect(wrapper.findAll('[data-testid="discharge-prescription-candidate-btn"]')).toHaveLength(2)
    expect(wrapper.findAll('[data-testid="discharge-prescription-row"].is-focused-target')).toHaveLength(0)

    await wrapper.find('[data-testid="discharge-080102-view-discharge-record"]').trigger('click')
    await flushPromises()
    const recordText = wrapper.find('.record-content-sections').text()
    expect(recordText).toContain('瑞巴派特0.1 一天三次')
    expect(recordText).toContain('螺内酯20mng 一天一次')
  })

  it('shows exact historical not_retained message without falling back to current prescriptions', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions.mockResolvedValue({
      success: true,
      data: {
        availability_status: 'not_retained',
        material_source: 'historical_snapshot',
        message: '本次质控未保存可查看的处方明细',
        prescriptions: [],
        total_prescriptions: 0,
        total_items: 0,
      },
    })

    const itemHistoricalSummaryOnly: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      status: 'non_compliant',
      conclusion: '处方7种、漏写1种',
      customer_display_facts: {
        verification_kind: 'discharge_medication_completeness_check',
        medication_count: 6,
        required_fields: ['drug_name', 'dose', 'route', 'duration'],
        missing_fields: ['drug_name'],
      },
      evidence: [],
    }

    const wrapper = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-old-summary',
      recordRef: 'rec-old',
      singleRecordItems: [itemHistoricalSummaryOnly],
    })
    await flushPromises()

    await wrapper.find('[data-testid="discharge-080102-view-prescription"]').trigger('click')
    await flushPromises()

    expect(mockGetPrescriptions).toHaveBeenCalledTimes(1)
    expect(mockGetPrescriptions.mock.calls[0][1]).toMatchObject({
      source_view: 'saved',
      job_id: 'job-old-summary',
    })
    const banner = wrapper.find('[data-testid="discharge-prescription-not-retained"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('本次质控未保存可查看的处方明细')
    expect(banner.text()).toContain('处方7种、漏写1种')
  })

  it('shows candidate buttons instead of defaulting to first row when duplicate same-name drugs exist', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions.mockResolvedValue({
      success: true,
      data: {
        availability_status: 'available',
        material_source: 'current',
        total_prescriptions: 1,
        total_items: 2,
        prescriptions: [
          {
            prescription_id: 'RX-DUP-1',
            order_status: '完成',
            items: [
              {
                item_key: 'RX-DUP-1::ITEM-A',
                prescription_id: 'RX-DUP-1',
                drug_name: '速效救心丸',
                specification: '40mg×200粒',
                single_dose_display: '6丸',
                route: '舌下含服',
                frequency: '必要时',
              },
              {
                item_key: 'RX-DUP-1::ITEM-B',
                prescription_id: 'RX-DUP-1',
                drug_name: '速效救心丸',
                specification: '40mg×60粒',
                single_dose_display: '4丸',
                route: '舌下含服',
                frequency: 'Qd',
              },
            ],
          },
        ],
      },
    })

    const itemDup: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      status: 'non_compliant',
      conclusion: '漏写速效救心丸',
      customer_display_facts: {
        verification_kind: 'discharge_medication_completeness_check',
        medication_count: 1,
        prescription_medication_count: 2,
        missing_drug_names: ['速效救心丸'],
        required_fields: ['drug_name', 'dose', 'route', 'duration'],
        missing_fields: ['drug_name'],
      },
      evidence: [],
    }

    const wrapper = mountWorkbench({
      sourceView: 'current',
      singleRecordItems: [itemDup],
    })
    await flushPromises()

    await wrapper.find('[data-testid="discharge-080102-view-prescription"]').trigger('click')
    await flushPromises()

    expect(wrapper.findAll('[data-testid="discharge-prescription-row"].is-focused-target')).toHaveLength(0)
    const candidateBtns = wrapper.findAll('[data-testid="discharge-prescription-candidate-btn"]')
    expect(candidateBtns).toHaveLength(2)

    await candidateBtns[1].trigger('click')
    const focused = wrapper.findAll('[data-testid="discharge-prescription-row"].is-focused-target')
    expect(focused).toHaveLength(1)
    expect(focused[0].text()).toContain('40mg×60粒')
  })

  it('displays empty message and allows reading other documents even when prescription loading fails', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions
      .mockResolvedValueOnce({
        success: false,
        message: '临床数据源暂不可用，请稍后重试。',
      })
      .mockResolvedValueOnce({
        success: true,
        data: {
          availability_status: 'empty',
          material_source: 'current',
          message: '未见出院带药处方',
          prescriptions: [],
          total_prescriptions: 0,
          total_items: 0,
        },
      })

    const wrapper = mountWorkbench({
      documentOnly: true,
      sourceView: 'current',
    })
    await flushPromises()

    await wrapper.find('[data-testid="record-document-group-toggle-order"]').trigger('click')
    await wrapper.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="discharge-prescription-error"]').text()).toContain('临床数据源暂不可用')

    // 切回出院记录仍可正常阅读
    await wrapper.find('[data-testid="record-document-group-toggle-discharge"]').trigger('click')
    const disBtn = wrapper
      .findAll('.record-document-item')
      .find((btn) => btn.text().includes('出院记录'))
    expect(disBtn).toBeTruthy()
    await disBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.record-content-toolbar strong').text()).toBe('出院记录')

    // 重切出处方并重试后得到零处方状态
    await wrapper.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="discharge-prescription-empty"]').text()).toContain('未见出院带药处方')
  })
})
