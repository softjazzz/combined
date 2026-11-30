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
import { matchDischargePrescriptionRows } from '../dischargePrescriptionDisplay'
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

  it('forbids auto-highlighting when target specification conflicts with prescription row (5mg vs 100mg)', () => {
    const result = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-SPEC-1',
          items: [
            {
              item_key: 'RX-SPEC-1::1',
              prescription_id: 'RX-SPEC-1',
              drug_name: '合成药（100mg）',
              specification: '100mg×10片',
              single_dose_display: '100 mg',
              route: '口服',
              frequency: 'Qd',
            },
          ],
        },
      ],
      ['合成药（5mg）'],
    )
    expect(result.mode).toBe('none')
    expect(result.focusedItemKey).toBe('')
    expect(result.matchedItemKeys).toEqual([])

    // 同规格（5mg）则正常唯一匹配
    const exactResult = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-SPEC-2',
          items: [
            {
              item_key: 'RX-SPEC-2::1',
              prescription_id: 'RX-SPEC-2',
              drug_name: '合成药',
              specification: '5mg×14片',
              single_dose_display: '5 mg',
              route: '口服',
              frequency: 'Qd',
            },
          ],
        },
      ],
      ['合成药（5mg）'],
    )
    expect(exactResult.mode).toBe('unique')
    expect(exactResult.focusedItemKey).toBe('RX-SPEC-2::1')
  })

  it('scopes discharge record quote matching strictly to discharge_order section instead of earlier course text', async () => {
    const courseText = '住院期间曾予瑞巴派特0.1 一天三次治疗，症状好转。'
    const orderText = '1.瑞巴派特0.1 一天三次；2.螺内酯20mng 一天一次。'
    const fullContent = `诊疗经过：${courseText}\n出院医嘱：${orderText}`
    const docWithDuplicateQuote: EditableMedicalRecordDocument = {
      key: 'dis-scoped-1',
      source_document_id: 'dis-scoped-1',
      source_ref: 'src_dis_scoped_1',
      document_type: 'discharge_record',
      source_table: 'discharge_record',
      title: '出院记录',
      has_content: true,
      content_loaded: true,
      content: fullContent,
      sections: [
        {
          key: 'treatment_course',
          label: '诊疗经过',
          text: courseText,
          source_field: 'treatment_course',
        },
        {
          key: 'discharge_order',
          label: '出院医嘱',
          text: orderText,
          source_field: 'discharge_order',
        },
      ],
    }

    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: [docWithDuplicateQuote] },
    })

    const item: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      source_document: '出院记录',
      status: 'non_compliant',
      conclusion: '剂量单位不规范',
      customer_display_facts: {
        verification_kind: 'discharge_medication_completeness_check',
        medication_count: 2,
        medication_issues: [
          {
            drug_name: '瑞巴派特',
            quote: '瑞巴派特0.1 一天三次',
          },
        ],
      },
      evidence: [
        {
          source_ref: 'src_dis_scoped_1',
          source_type: 'discharge_record',
          source_label: '出院记录',
          field_path: 'discharge_order',
        },
      ],
    }

    const wrapper = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-scoped-1',
      singleRecordItems: [item],
    })
    await flushPromises()

    await wrapper.find('[data-testid="discharge-080102-view-discharge-record"]').trigger('click')
    await flushPromises()

    const courseSection = wrapper.find('[data-section-key="treatment_course"]')
    const orderSection = wrapper.find('[data-section-key="discharge_order"]')
    expect(courseSection.find('mark').exists()).toBe(false)
    expect(orderSection.find('mark').exists()).toBe(true)
    expect(orderSection.find('mark').text()).toContain('瑞巴派特0.1 一天三次')
  })

  it('refuses current-document fallback and refuses substituting another discharge record in historical mode', async () => {
    // 场景 A：历史单文书加载返回 historical_material_snapshot_not_retained，禁止回退 source_view=current
    const summaryOnlyDocs: EditableMedicalRecordDocument[] = [
      {
        key: 'dis-hist-1',
        source_document_id: 'dis-hist-1',
        source_ref: 'src_dis_hist_1',
        document_type: 'discharge_record',
        source_table: 'discharge_record',
        title: '出院记录',
        execution_domain: 'discharge',
        has_content: true,
        content_loaded: false,
        content: '',
      },
    ]
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: summaryOnlyDocs },
    })
    mockGetDocument.mockResolvedValue({
      success: false,
      status: 409,
      errorCode: 'historical_material_snapshot_not_retained',
      message: 'historical_material_snapshot_not_retained',
    })

    const item: SingleRecordQcResultItem = {
      rule_id: 'LX0609-08-01-02',
      rule_name: '出院带药不详细',
      source_document: '出院记录',
      status: 'non_compliant',
      conclusion: '处方7种、漏写1种',
      evidence: [
        {
          source_ref: 'src_dis_hist_1',
          source_type: 'discharge_record',
          source_label: '出院记录',
          field_path: 'discharge_order',
        },
      ],
    }

    const wrapper = mountWorkbench({
      sourceView: 'saved',
      lazyResultDocuments: true,
      jobId: 'job-hist-strict',
      recordRef: 'rec-hist-strict',
      singleRecordItems: [item],
    })
    await flushPromises()
    mockGetDocument.mockClear()

    await wrapper.find('[data-testid="discharge-080102-view-discharge-record"]').trigger('click')
    await flushPromises()

    // 严禁发起 source_view='current' 或 fallback_to_current=true 的请求
    expect(mockGetDocument).toHaveBeenCalledTimes(1)
    const callOptions = mockGetDocument.mock.calls[0]?.[2] as Record<string, unknown>
    expect(callOptions?.fallback_to_current).toBeUndefined()
    expect(callOptions?.source_view).toBeUndefined()
    expect(wrapper.find('[data-testid="discharge-record-not-retained"]').text()).toContain(
      '本次质控未保存可查看的出院记录原文',
    )

    // 场景 B：证据显式指明 source_document_id 但目录中不匹配时，禁止用目录里唯一的另一份出院记录代替
    mockGetDocument.mockClear()
    const wrapperMismatch = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-id-mismatch',
      activeIssueKey: 'issue-080102-mismatch',
      providedDocuments: [
        {
          key: 'dis-other',
          source_document_id: 'dis-other',
          source_ref: 'src_dis_other',
          document_type: 'discharge_record',
          source_table: 'discharge_record',
          title: '另一份出院记录',
          has_content: true,
          content_loaded: true,
          content: '出院医嘱：不应被误替展示。',
        },
      ],
      issues: [
        {
          key: 'issue-080102-mismatch',
          rule_code: 'LX0609-08-01-02',
          rule_name: '出院带药不详细',
          status: 'non_compliant',
          status_text: '不合规',
          result_kind_text: '确定问题',
          conclusion: '漏写速效救心丸',
          evidences: [
            {
              key: 'ev-missing-id',
              source_document_id: 'dis-expected-missing',
              source_document_type: 'discharge_record',
              source_table: 'discharge_record',
              quote: '',
            },
          ],
        },
      ],
    })
    await flushPromises()

    await wrapperMismatch.find('button.record-result-item').trigger('click')
    await flushPromises()
    await wrapperMismatch
      .find('[data-testid="discharge-080102-view-discharge-record"]')
      .trigger('click')
    await flushPromises()
    expect(wrapperMismatch.find('.record-location-chip').classes()).toContain('is-missing')
  })

  it('renders items_missing and incomplete banners distinctly without falling back to empty message', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions
      .mockResolvedValueOnce({
        success: true,
        data: {
          availability_status: 'items_missing',
          material_source: 'current',
          is_truncated: false,
          message: '存在有效出院带药处方表头，但未查到可用处方明细',
          prescriptions: [
            {
              prescription_id: 'RX-HDR-ONLY',
              order_status: '完成',
              items: [],
            },
          ],
          total_prescriptions: 1,
          total_items: 0,
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: {
          availability_status: 'incomplete',
          material_source: 'current',
          is_truncated: true,
          message: '出院带药处方记录超出单次读取上限，当前展示可能不完整',
          prescriptions: [
            {
              prescription_id: 'RX-TRUNC-1',
              order_status: '完成',
              items: [
                {
                  item_key: 'RX-TRUNC-1::1',
                  prescription_id: 'RX-TRUNC-1',
                  drug_name: '速效救心丸',
                  specification: '40mg×200粒',
                  single_dose_display: '6丸',
                  route: '舌下含服',
                  frequency: '必要时',
                },
              ],
            },
          ],
          total_prescriptions: 1,
          total_items: 1,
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
    expect(wrapper.find('[data-testid="discharge-prescription-items-missing"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="discharge-prescription-empty"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('RX-HDR-ONLY')

    // 重载得到截断态
    await wrapper.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()
    // 强制重新打开触发第 2 次响应
    const wrapper2 = mountWorkbench({
      documentOnly: true,
      sourceView: 'current',
    })
    await flushPromises()
    await wrapper2.find('[data-testid="record-document-group-toggle-order"]').trigger('click')
    await wrapper2.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()
    expect(wrapper2.find('[data-testid="discharge-prescription-incomplete-banner"]').exists()).toBe(
      true,
    )
  })

  it('prevents single dose from masking a specification conflict (spec 10mg vs target 5mg with dose 5mg)', () => {
    const result = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-DOSE-MASK-1',
          items: [
            {
              item_key: 'RX-DOSE-MASK-1::1',
              prescription_id: 'RX-DOSE-MASK-1',
              drug_name: '合成药',
              specification: '10 mg/片',
              single_dose_display: '5 mg',
              route: '口服',
              frequency: 'Qd',
            },
          ],
        },
      ],
      ['合成药（5 mg）'],
    )
    expect(result.mode).toBe('none')
    expect(result.focusedItemKey).toBe('')
    expect(result.matchedItemKeys).toEqual([])
  })

  it('never falls back to same-id admission record on discharge source_ref mismatch and clears previous content', async () => {
    const sameIdDocs: EditableMedicalRecordDocument[] = [
      {
        key: 'adm-same-1',
        source_document_id: 'DOC-SAME-1',
        source_ref: 'src_adm_same_1',
        document_type: 'admission_record',
        source_table: 'admission_record',
        title: '入院记录',
        has_content: true,
        content_loaded: true,
        content: '入院记录正文：绝不可在出院记录失配时保留或误选。',
      },
      {
        key: 'dis-same-1',
        source_document_id: 'DOC-SAME-1',
        source_ref: 'src_dis_same_1',
        document_type: 'discharge_record',
        source_table: 'discharge_record',
        title: '出院记录',
        has_content: true,
        content_loaded: true,
        content: '出院医嘱：1.阿司匹林肠溶片 100mg Qd。',
        sections: [
          {
            key: 'discharge_order',
            label: '出院医嘱',
            text: '1.阿司匹林肠溶片 100mg Qd。',
            source_field: 'discharge_order',
          },
        ],
      },
    ]

    // 1. 显式 source_ref 失配，即使 source_document_id 与入院/出院同号，也必须停止定位并清空上一份入院记录正文
    const wrapperRefMismatch = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-same-id-mismatch',
      providedDocuments: sameIdDocs,
      issues: [
        {
          key: 'issue-ref-mismatch',
          rule_code: 'LX0609-08-01-02',
          rule_name: '出院带药不详细',
          status: 'non_compliant',
          status_text: '不合规',
          result_kind_text: '确定问题',
          conclusion: '漏写速效救心丸',
          evidences: [
            {
              key: 'ev-ref-mismatch',
              source_ref: 'src_dis_nonexistent',
              source_document_id: 'DOC-SAME-1',
              source_document_type: 'discharge_record',
              source_table: 'discharge_record',
              quote: '',
            },
          ],
        },
      ],
    })
    await flushPromises()
    expect(wrapperRefMismatch.find('.record-content-toolbar strong').text()).toBe('入院记录')

    await wrapperRefMismatch.find('button.record-result-item').trigger('click')
    await flushPromises()
    await wrapperRefMismatch
      .find('[data-testid="discharge-080102-view-discharge-record"]')
      .trigger('click')
    await flushPromises()

    expect(wrapperRefMismatch.find('[data-testid="discharge-record-missing"]').exists()).toBe(true)
    expect(wrapperRefMismatch.text()).not.toContain('入院记录正文：绝不可在出院记录失配时保留或误选')

    // 2. 仅有文书号 source_document_id 时，必须在出院记录中唯一命中，绝不选同号入院记录
    const wrapperDocIdOnly = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-same-id-only',
      providedDocuments: sameIdDocs,
      issues: [
        {
          key: 'issue-docid-only',
          rule_code: 'LX0609-08-01-02',
          rule_name: '出院带药不详细',
          status: 'non_compliant',
          status_text: '不合规',
          result_kind_text: '确定问题',
          conclusion: '漏写速效救心丸',
          evidences: [
            {
              key: 'ev-docid-only',
              source_document_id: 'DOC-SAME-1',
              source_document_type: 'discharge_record',
              source_table: 'discharge_record',
              quote: '',
            },
          ],
        },
      ],
    })
    await flushPromises()
    await wrapperDocIdOnly.find('button.record-result-item').trigger('click')
    await flushPromises()
    await wrapperDocIdOnly
      .find('[data-testid="discharge-080102-view-discharge-record"]')
      .trigger('click')
    await flushPromises()

    expect(wrapperDocIdOnly.find('.record-content-toolbar strong').text()).toBe('出院记录')
    expect(wrapperDocIdOnly.text()).toContain('阿司匹林肠溶片')
  })

  it('renders validity_unverifiable state and preserves empty-item prescription header alongside valid prescription', async () => {
    mockGetDocuments.mockResolvedValue({
      success: true,
      data: { documents: makeCase237203Documents() },
    })
    mockGetPrescriptions
      .mockResolvedValueOnce({
        success: true,
        data: {
          availability_status: 'validity_unverifiable',
          material_source: 'current',
          is_truncated: false,
          message: '无法核实处方有效性',
          prescriptions: [],
          total_prescriptions: 0,
          total_items: 0,
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: {
          availability_status: 'available',
          material_source: 'current',
          is_truncated: false,
          message: '',
          prescriptions: [
            {
              prescription_id: 'RX-A',
              order_status: '完成',
              items_missing: false,
              items: [
                {
                  item_key: 'RX-A::1',
                  prescription_id: 'RX-A',
                  drug_name: '阿司匹林肠溶片',
                  specification: '100mg×30片',
                  single_dose_display: '100 mg',
                  route: '口服',
                  frequency: 'Qd',
                },
              ],
            },
            {
              prescription_id: 'RX-B',
              order_status: '完成',
              items_missing: true,
              items: [],
            },
          ],
          total_prescriptions: 2,
          total_items: 1,
        },
      })

    const w1 = mountWorkbench({ documentOnly: true, sourceView: 'current' })
    await flushPromises()
    await w1.find('[data-testid="record-document-group-toggle-order"]').trigger('click')
    await w1.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()
    expect(w1.find('[data-testid="discharge-prescription-validity-unverifiable"]').text()).toContain(
      '无法核实处方有效性',
    )

    const w2 = mountWorkbench({ documentOnly: true, sourceView: 'current' })
    await flushPromises()
    await w2.find('[data-testid="record-document-group-toggle-order"]').trigger('click')
    await w2.find('[data-testid="record-document-discharge-prescription"]').trigger('click')
    await flushPromises()
    const groups = w2.findAll('[data-testid="discharge-prescription-group"]')
    expect(groups).toHaveLength(2)
    expect(groups[0].text()).toContain('RX-A')
    expect(groups[1].text()).toContain('RX-B')
    expect(groups[1].find('[data-testid="discharge-prescription-group-empty"]').text()).toContain(
      '该处方未查到药品明细',
    )
  })

  it('rejects structured spec conflict even when drug names are identical, and keeps spec-missing drug as manual candidate despite differing single dose', () => {
    // 1. 目标与药名均写“合成药（5 mg）”，但结构化规格栏写“10 mg/片” -> 严禁判唯一匹配或高亮
    const conflictEvenSameName = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-CONFLICT-SAME-NAME',
          items: [
            {
              item_key: 'RX-CONFLICT-SAME-NAME::1',
              prescription_id: 'RX-CONFLICT-SAME-NAME',
              drug_name: '合成药（5 mg）',
              specification: '10 mg/片',
              single_dose_display: '5 mg',
              route: '口服',
              frequency: 'Qd',
            },
          ],
        },
      ],
      ['合成药（5 mg）'],
    )
    expect(conflictEvenSameName.mode).toBe('none')
    expect(conflictEvenSameName.focusedItemKey).toBe('')

    // 2. 规格未提供、单次剂量 2.5 mg（如服半片）-> 保留同名候选供人工核对，不因单次剂量排除，也不自动高亮
    const missingSpecHalfTablet = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-HALF-TAB',
          items: [
            {
              item_key: 'RX-HALF-TAB::1',
              prescription_id: 'RX-HALF-TAB',
              drug_name: '合成药',
              specification: '',
              single_dose_display: '2.5 mg',
              route: '口服',
              frequency: 'Qd',
            },
          ],
        },
      ],
      ['合成药（5 mg）'],
    )
    expect(missingSpecHalfTablet.mode).toBe('candidates')
    expect(missingSpecHalfTablet.focusedItemKey).toBe('')
    expect(missingSpecHalfTablet.candidateItems).toHaveLength(1)
    expect(missingSpecHalfTablet.candidateItems[0].itemKey).toBe('RX-HALF-TAB::1')

    // 3. 互补规格：目标“合成药（40mg×200粒）”，药名写“合成药（40mg）”，规格栏完整写“40mg×200粒” -> 唯一命中
    const complementarySpec = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-COMPLEMENT-1',
          items: [
            {
              item_key: 'RX-COMPLEMENT-1::1',
              prescription_id: 'RX-COMPLEMENT-1',
              drug_name: '合成药（40mg）',
              specification: '40mg×200粒',
              single_dose_display: '6丸',
              route: '舌下含服',
              frequency: '必要时',
            },
          ],
        },
      ],
      ['合成药（40mg×200粒）'],
    )
    expect(complementarySpec.mode).toBe('unique')
    expect(complementarySpec.focusedItemKey).toBe('RX-COMPLEMENT-1::1')

    // 4. 包装数量明确冲突（目标 40mg×200粒 vs 规格栏 40mg×60粒）-> 仍然排除
    const countConflict = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-COUNT-CONFLICT',
          items: [
            {
              item_key: 'RX-COUNT-CONFLICT::1',
              prescription_id: 'RX-COUNT-CONFLICT',
              drug_name: '合成药（40mg）',
              specification: '40mg×60粒',
              single_dose_display: '6丸',
              route: '舌下含服',
              frequency: '必要时',
            },
          ],
        },
      ],
      ['合成药（40mg×200粒）'],
    )
    expect(countConflict.mode).toBe('none')
    expect(countConflict.focusedItemKey).toBe('')

    // 5. 通用名写 40mg、商品名写 80mg、规格栏写 200粒 -> 名称字段间规格矛盾，保留候选供人工核对并取消自动高亮
    const genericVsBrandConflict = matchDischargePrescriptionRows(
      [
        {
          prescription_id: 'RX-NAME-CONFLICT',
          items: [
            {
              item_key: 'RX-NAME-CONFLICT::1',
              prescription_id: 'RX-NAME-CONFLICT',
              drug_name: '合成药（40mg）',
              generic_name: '合成药（40mg）',
              brand_name: '合成药（80mg）',
              specification: '200粒',
              single_dose_display: '6丸',
              route: '舌下含服',
              frequency: '必要时',
            },
          ],
        },
      ],
      ['合成药（40mg×200粒）'],
    )
    expect(genericVsBrandConflict.mode).toBe('candidates')
    expect(genericVsBrandConflict.focusedItemKey).toBe('')
    expect(genericVsBrandConflict.candidateItems).toHaveLength(1)
    expect(genericVsBrandConflict.candidateItems[0].itemKey).toBe('RX-NAME-CONFLICT::1')
  })

  it('clears stale dischargeRecordMissingNotice when subsequent evidence navigation succeeds', async () => {
    const docs: EditableMedicalRecordDocument[] = [
      {
        key: 'adm-seq-1',
        source_document_id: 'adm-seq-1',
        source_ref: 'src_adm_seq_1',
        document_type: 'admission_record',
        source_table: 'admission_record',
        title: '入院记录',
        has_content: true,
        content_loaded: true,
        content: '入院记录关键正文：胸闷胸痛三天。',
      },
      {
        key: 'dis-seq-1',
        source_document_id: 'dis-seq-1',
        source_ref: 'src_dis_seq_1',
        document_type: 'discharge_record',
        source_table: 'discharge_record',
        title: '出院记录',
        has_content: true,
        content_loaded: true,
        content: '出院医嘱：1.阿司匹林肠溶片 100mg Qd。',
      },
    ]

    const wrapper = mountWorkbench({
      sourceView: 'saved',
      jobId: 'job-seq-clear',
      providedDocuments: docs,
      issues: [
        {
          key: 'issue-080102-missing',
          rule_code: 'LX0609-08-01-02',
          rule_name: '出院带药不详细',
          status: 'non_compliant',
          status_text: '不合规',
          result_kind_text: '确定问题',
          conclusion: '漏写速效救心丸',
          evidences: [
            {
              key: 'ev-dis-missing',
              source_ref: 'src_dis_not_found',
              source_document_type: 'discharge_record',
              source_table: 'discharge_record',
              quote: '',
            },
            {
              key: 'ev-adm-valid',
              source_ref: 'src_adm_seq_1',
              source_document_type: 'admission_record',
              source_table: 'admission_record',
              quote: '胸闷胸痛三天',
            },
          ],
        },
      ],
    })
    await flushPromises()

    await wrapper.find('button.record-result-item').trigger('click')
    await flushPromises()

    // 第一步：点失配的「查看出院记录原文」-> 出现缺失提示
    await wrapper.find('[data-testid="discharge-080102-view-discharge-record"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="discharge-record-missing"]').exists()).toBe(true)

    // 第二步：再点另一条有明确原文的通用证据 -> 必须清除缺失提示并展示对应正文
    const admEvidenceBtn = wrapper
      .findAll('.record-evidence-button')
      .find((btn) => btn.text().includes('入院记录'))
    expect(admEvidenceBtn).toBeTruthy()
    await admEvidenceBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="discharge-record-missing"]').exists()).toBe(false)
    expect(wrapper.find('.record-content-toolbar strong').text()).toBe('入院记录')
    expect(wrapper.text()).toContain('胸闷胸痛三天')
  })
})
