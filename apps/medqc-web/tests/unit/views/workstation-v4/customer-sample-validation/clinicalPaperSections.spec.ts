import { describe, expect, it } from 'vitest'
import {
  inspectRawTextLayoutMetrics,
  parseContinuousClinicalSections,
  sliceTextWithEvidenceRange,
} from '@/views/workstation-v4/customer-sample-validation/clinicalPaperSections'

describe('clinicalPaperSections', () => {
  it('能将东华 Caché 连续无换行入院记录（含内部空白与无总标题体格检查）无损映射为结构化分节', () => {
    const raw =
      '主  诉 :反复咳嗽、咳黄脓痰伴发热6天，加重伴气促2天。' +
      '现病史 :患者6天前受凉后出现咳嗽，伴发热，最高体温38.8℃。' +
      '既往史 :既往有高血压病史10年，否认糖尿病史。' +
      '个人史 :生于本地，否认吸烟饮酒史。 ' +
      'T 38.4℃，P 96次/分，R 22次/分，BP 134/82mmHg。神志清楚，双肺呼吸音粗。' +
      '辅助检查 :2026-06-01 血常规WBC 13.4×10^9/L。' +
      '初步诊断 :1.社区获得性肺炎 2.高血压2级。'

    const metrics = inspectRawTextLayoutMetrics(raw)
    expect(metrics.isSingleLine).toBe(true)
    expect(metrics.lfCount).toBe(0)
    expect(metrics.crCount).toBe(0)

    const sections = parseContinuousClinicalSections(raw)
    expect(sections.map((s) => s.label)).toEqual([
      '主诉',
      '现病史',
      '既往史',
      '个人史',
      '体格检查',
      '辅助检查',
      '初步诊断',
    ])
    expect(sections[0]!.text).toContain('反复咳嗽')
    expect(sections[4]!.inferredBoundary).toBe(true)
    expect(sections[4]!.text.startsWith('T 38.4℃')).toBe(true)

    // 校验偏移映射与原文精确一致
    for (const sec of sections) {
      expect(raw.slice(sec.bodyStart, sec.bodyEnd)).toBe(sec.text)
    }
  })

  it('保留首次病程病例特点内部的 1./2./3./4. 编号子项，不将其误拆为独立顶层栏目', () => {
    const raw =
      '病 例 特 点 ：:1. 老年女性，68岁。 2. 患者6天前受凉后出现咳嗽。 3. 体格检查：T 38.4℃，R 22次/分。 4. 辅助检查：WBC 13.4×10^9/L。' +
      '拟诊讨论 :考虑社区获得性肺炎。' +
      '鉴别诊断 :需与肺结核鉴别。' +
      '诊疗计划 :1.完善痰培养；2.抗感染治疗。'

    const sections = parseContinuousClinicalSections(raw)
    expect(sections.map((s) => s.label)).toEqual(['病例特点', '拟诊讨论', '鉴别诊断', '诊疗计划'])
    expect(sections[0]!.text).toContain('3. 体格检查：T 38.4℃')
    expect(sections[0]!.text).toContain('4. 辅助检查：WBC 13.4×10^9/L')
  })

  it('忽略引号或括号内部提及的栏目名称，并完整保留首栏之前的前导未归类原文', () => {
    const raw =
      '前导说明：本院转入摘要。' +
      '入院情况 :患者因“主诉：反复咳嗽”收治入院（详见外院“现病史：3月前起病”记录）。' +
      '诊疗经过 :入院后予抗感染及对症支持治疗。'

    const sections = parseContinuousClinicalSections(raw)
    expect(sections.map((s) => s.label)).toEqual(['未归类原文', '入院情况', '诊疗经过'])
    expect(sections[0]!.unclassified).toBe(true)
    expect(sections[0]!.text).toBe('前导说明：本院转入摘要。')
    expect(sections[1]!.text).toContain('“主诉：反复咳嗽”')
    expect(sections[1]!.text).toContain('“现病史：3月前起病”')
  })

  it('普通无栏目日常病程或少于2个栏目标题的短文本保持不拆分', () => {
    expect(parseContinuousClinicalSections('患者今日病情稳定，继续原治疗方案。')).toEqual([])
    expect(
      parseContinuousClinicalSections(
        '2026-07-10 首次查房记录：\n主任医师查房：同意今日出院。\n2026-07-12 复核：\n同意出院。',
      ),
    ).toEqual([])
  })

  it('sliceTextWithEvidenceRange 在相同引文出现两次时只精准高亮目标偏移区间', () => {
    const raw = '现病史 :患者发热。诊疗经过 :患者发热。'
    const sections = parseContinuousClinicalSections(raw)
    const secondSec = sections[1]!
    const targetStart = raw.indexOf('患者发热', secondSec.bodyStart)
    const targetEnd = targetStart + '患者发热'.length

    const firstSlice = sliceTextWithEvidenceRange(
      sections[0]!.text,
      sections[0]!.bodyStart,
      sections[0]!.bodyEnd,
      { start: targetStart, end: targetEnd },
    )
    const secondSlice = sliceTextWithEvidenceRange(
      secondSec.text,
      secondSec.bodyStart,
      secondSec.bodyEnd,
      { start: targetStart, end: targetEnd },
    )
    expect(firstSlice.match).toBe('')
    expect(secondSlice.match).toBe('患者发热')
  })
})
