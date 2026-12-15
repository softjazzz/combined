import { describe, expect, it } from 'vitest'
import { buildFallbackTreeFromDocs } from '../documentDisplay'

import {
  resolveMedicalDocumentGroup,
  resolveMedicalDocumentTitle,
} from '../medicalDocumentTaxonomy'

describe('resolveMedicalDocumentTitle', () => {
  it.each([
    'CT检查报告',
    '核磁共振检查报告',
    '心电图检查报告',
    '经皮动静脉造影术(检查)',
    '腰椎MRI平扫',
    '头颅MR平扫',
    'CTA',
    '胸部CT平扫等2项',
  ])(
    '文书树保留检查报告的具体项目标题：%s',
    (documentTitle) => {
      expect(
        resolveMedicalDocumentTitle({
          doc_type: 'exam_item_report',
          document_type: 'exam_item_report',
          source_table: 'exam_item_report',
          document_title: documentTitle,
          label: documentTitle,
        }),
      ).toBe(documentTitle)
    },
  )

  it('通用 exam_report 类型标签不覆盖具体检查项目标题', () => {
    expect(
      resolveMedicalDocumentTitle({
        type: 'exam_report',
        doc_type: 'exam_item_report',
        document_title: '经皮动静脉造影术(检查)',
        label: '经皮动静脉造影术(检查)',
      }),
    ).toBe('经皮动静脉造影术(检查)')
  })

  it.each(['检查报告', '', '   ', 'exam_item_report'])(
    '检查报告无具体项目名时回退为“检查报告”：%s',
    (documentTitle) => {
      expect(
        resolveMedicalDocumentTitle({
          doc_type: 'exam_item_report',
          document_type: 'exam_item_report',
          source_table: 'exam_item_report',
          document_title: documentTitle,
        }),
      ).toBe('检查报告')
    },
  )
})

describe('结构化文书类型目录', () => {
  it('侧栏备用目录保留危急值处理专篇，非专篇不因正文提及而改组', () => {
    const daily = { type: 'daily_course_record', label: '日常病程记录', has_content: true, length: 6 }
    const tree = buildFallbackTreeFromDocs([
      { ...daily, document_title: '危急值处理记录', content: '主治医师查房' },
      { ...daily, document_title: '日常病程记录', content: '危急值处理记录已补充' },
    ])
    expect(tree).toMatchObject([{
      key: 'course', count: 2,
      subgroups: [
        { key: 'course.critical', label: '危急值处理记录', count: 1, children: [{ title: '危急值处理记录' }] },
        { key: 'course.other', count: 1 },
      ],
    }])
  })

  it.each([
    ['diagnosis', 'frontpage', '诊断信息'],
    ['rescue_record', 'course.other', '抢救记录'],
    ['summary_record', 'course.other', '阶段小结'],
    ['diffcase_discussion_record', 'consultation', '疑难病例讨论记录'],
    ['presurg_summary', 'surgery', '术前小结'],
    ['postsurg_firstcourse_record', 'surgery', '术后首次病程记录'],
    ['surgery_safecheck_record', 'surgery', '手术安全核查记录单'],
    ['surgery_application', 'surgery', '手术申请单'],
    ['surgery_risk_assessment', 'surgery', '手术风险评估'],
    ['surgery_inventory_record', 'surgery', '手术物品清点记录'],
    ['preane_surveil_record', 'surgery', '麻醉术前访视记录'],
    ['postane_surveil_record', 'surgery', '麻醉术后访视记录'],
    ['anesthesia_consent', 'surgery', '麻醉知情同意书'],
    ['anesthesia_consent_form', 'surgery', '麻醉知情同意书'],
    ['surgery_inform_consent', 'surgery', '手术知情同意书'],
    ['docpat_commu_record', 'surgery', '医患沟通记录'],
    ['bloodtrans_record', 'transfusion', '输血记录'],
    ['mr_bloodtrans', 'transfusion', '输血首页摘要'],
    ['blood_transfusion_consent', 'transfusion', '输血治疗同意书'],
    ['crisis_value_record', 'exam_lab', '危急值记录'],
    ['inpat_bill_item', 'orders', '住院费用/执行明细'],
    ['handoff_record', 'handoff', '交班记录'],
    ['handover_record', 'handoff', '接班记录'],
    ['physician_change_event', 'handoff', '医师变更记录'],
    ['medical_insurance_settlement', 'frontpage', '医保结算'],
    ['medical_insurance_settlement_cost', 'frontpage', '医保结算明细'],
  ])('%s 使用固定业务目录和中文标题', (documentType, expectedGroup, expectedTitle) => {
    const document = { document_type: documentType, source_table: documentType }
    expect(resolveMedicalDocumentGroup(document).key).toBe(expectedGroup)
    expect(resolveMedicalDocumentTitle(document)).toBe(expectedTitle)
  })

  it('结构化类型优先于正文中出现的其他文书关键词', () => {
    expect(
      resolveMedicalDocumentGroup({
        document_type: 'postane_surveil_record',
        content: '患者出院前已完成会诊并继续输血。',
      }).key,
    ).toBe('surgery')
  })

  it.each([
    ['输血知情同意书', 'transfusion'],
    ['麻醉知情同意书', 'surgery'],
    ['手术知情同意书', 'surgery'],
    ['知情同意书', 'other'],
  ])('通用 consent_form 按明确标题“%s”确定目录', (title, expectedGroup) => {
    expect(resolveMedicalDocumentGroup({ document_type: 'consent_form', title }).key).toBe(
      expectedGroup,
    )
  })

  it.each([
    ['rescue_record', '抢救记录', '副主任医师主持抢救'],
    ['summary_record', '阶段小结', '主治医师审核阶段诊疗计划'],
  ])('%s 不因正文出现医师职称被误判成查房记录', (documentType, title, content) => {
    expect(resolveMedicalDocumentGroup({ document_type: documentType, title, content }).key).toBe(
      'course.other',
    )
  })
})


describe('日常病程的查房栏目', () => {
  it.each([
    ['主治医师查房记录', '今日请示副主任医师查房。', 'course.ordinary'],
    ['查房记录', '查房内容：主治医师记录。', 'course.senior'],
    ['主任医师查房记录', '住院医师记录。', 'course.senior'],
  ])('查房专表 %s 加载正文不换组', (title, content, group) => {
    const doc = { document_type: 'senior_course_record', title }
    expect(resolveMedicalDocumentGroup(doc).key).toBe(group)
    expect(resolveMedicalDocumentGroup({ ...doc, content }).key).toBe(group)
  })

  it.each([
    ['日常病程记录（危急值）', '查房内容：今日复查。', '普通查房记录（危急值）'],
    ['日常病程记录(抗生素)', '查房内容：今日复查。', '普通查房记录(抗生素)'],
    ['记录', '记录\n今日查房，患者稳定。', '普通查房记录'],
    ['记录', '记录\n今日查房患者稳定。', '普通查房记录'],
    ['日常病程记录', ':患者今日查房发现变化。', '普通查房记录'],
  ])('摘要和全文归属一致 %s %s', (title, content, summary) => {
    const doc = { document_type: 'daily_course_record', title, content }
    expect(resolveMedicalDocumentGroup(doc).key).toBe('course.ordinary')
    expect(resolveMedicalDocumentTitle(doc)).toBe(summary)
    expect(resolveMedicalDocumentGroup({ document_type: doc.document_type, title: summary }).key).toBe('course.ordinary')
  })

  it.each([
    ['查房内容：请示上级医师，明日复查。', 'course.ordinary', '普通查房记录'],
    [' 2025-01-01 08:01:02\n查房内容:情况稳定', 'course.ordinary', '普通查房记录'],
    ['主治医师查房记录\n复查。', 'course.ordinary', '主治医师查房记录'],
    ['副主任医师查房内容：检查。', 'course.senior', '上级医师查房记录'],
    ['拟请主任医师明日查房。', 'course.other', '日常病程记录'],
    ['病程摘要\n上级医师查房内容：复查。', 'course.other', '日常病程记录'],
    ['查房内容待补充。', 'course.other', '日常病程记录'],
    ['今日查房计划待定。', 'course.other', '日常病程记录'],
    ['昨日记录提及今日查房，待复查。', 'course.other', '日常病程记录'],
  ])('%s', (content, group, title) => {
    const doc = { document_type: 'daily_course_record', title: '日常病程记录', content }
    expect(resolveMedicalDocumentGroup(doc).key).toBe(group)
    expect(resolveMedicalDocumentTitle(doc)).toBe(title)
  })
})
