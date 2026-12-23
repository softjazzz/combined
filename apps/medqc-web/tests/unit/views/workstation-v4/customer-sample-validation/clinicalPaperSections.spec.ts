import { describe, expect, it } from 'vitest'
import {
  buildSectionEvidenceHighlights,
  inspectRawTextLayoutMetrics,
  parseContinuousClinicalSections,
  reconstructRawFromClinicalSlices,
  sliceTextWithEvidenceRange,
  verifyClinicalSlicesLossless,
} from '@/views/workstation-v4/customer-sample-validation/clinicalPaperSections'

describe('clinicalPaperSections 永久回归集', () => {
  it('1/2/3/4. 精确高亮仅标题、标题与正文混合、跨两栏及跨三栏证据，且原文无损还原', () => {
    const raw = '主  诉：头痛。现病史：发热。既往史：无。'
    const slices = parseContinuousClinicalSections(raw)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(reconstructRawFromClinicalSlices(slices)).toBe(raw)
    expect(slices.map((s) => s.label)).toEqual(['主诉', '现病史', '既往史'])

    const checkQuote = (quote: string) => {
      const start = raw.indexOf(quote)
      expect(start).toBeGreaterThanOrEqual(0)
      const end = start + quote.length
      const joined = slices
        .map((s) => buildSectionEvidenceHighlights(s, 0, { start, end }).matchedText)
        .join('')
      expect(joined).toBe(quote)
    }

    checkQuote('发热') // 仅正文
    checkQuote('现病史') // 仅标题
    checkQuote('主  诉') // 内部空格标题
    checkQuote('现病史：发热') // 标题 + 分隔符 + 正文
    checkQuote('头痛。现病史：发热') // 跨两栏（正文 + 标题 + 分隔符 + 正文）
    checkQuote('主  诉：头痛。现病史：发热。既往史：无。') // 跨三栏全覆盖
  })

  it('5/6. 兼容内部空白标题、双冒号及全角半角分隔符，并完整无损还原', () => {
    const raw =
      '主  诉 ：:反复咳嗽6天。现 病 史: 患者受凉后发热。既 往 史： 无特殊。辅 助 检 查::血常规正常。'
    const slices = parseContinuousClinicalSections(raw)
    expect(slices.map((s) => s.label)).toEqual(['主诉', '现病史', '既往史', '辅助检查'])
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(slices[0]!.rawHeading).toBe('主  诉')
    expect(slices[0]!.rawSeparator).toBe(' ：:')

    const q = '主  诉 ：:反复咳嗽'
    const s = raw.indexOf(q)
    const hl = buildSectionEvidenceHighlights(slices[0]!, 0, { start: s, end: s + q.length })
    expect(hl.headingParts.match).toBe('主  诉')
    expect(hl.separatorParts.match).toBe(' ：:')
    expect(hl.bodyParts.match).toBe('反复咳嗽')
    expect(hl.matchedText).toBe(q)
  })

  it('7. 重复正文精确偏移定位：仅高亮目标偏移对应的第二处，不误亮第一处', () => {
    const raw = '现病史 :患者发热38.8℃。诊疗经过 :患者发热38.8℃。出院情况 :体温正常。'
    const slices = parseContinuousClinicalSections(raw)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    const secondStart = raw.indexOf('患者发热38.8℃', slices[1]!.bodyStart)
    const range = { start: secondStart, end: secondStart + '患者发热38.8℃'.length }

    expect(buildSectionEvidenceHighlights(slices[0]!, 0, range).matchedText).toBe('')
    expect(buildSectionEvidenceHighlights(slices[1]!, 0, range).matchedText).toBe('患者发热38.8℃')
    expect(buildSectionEvidenceHighlights(slices[2]!, 0, range).matchedText).toBe('')
  })

  it('8. 未归类前导原文完整保留并支持证据精确高亮', () => {
    const raw =
      '前导摘要：急诊转入，病历号已脱敏。入院情况 :患者咳嗽6天。诊疗经过 :予抗感染治疗。'
    const slices = parseContinuousClinicalSections(raw)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(slices[0]!.label).toBe('未归类原文')
    expect(slices[0]!.unclassified).toBe(true)
    expect(slices[0]!.rawHeading).toBe('')

    const q = '急诊转入'
    const start = raw.indexOf(q)
    const hl = buildSectionEvidenceHighlights(slices[0]!, 0, { start, end: start + q.length })
    expect(hl.headingParts.match).toBe('')
    expect(hl.bodyParts.match).toBe('急诊转入')
  })

  it('16. 现场反例1：正确识别“本病例特点”栏目并保留原始标题与正文偏移', () => {
    const raw = '本病例特点：咳嗽。诊断依据：发热。鉴别诊断：待查。诊疗计划：观察。'
    const slices = parseContinuousClinicalSections(raw)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(slices.map((s) => s.label)).toEqual(['病例特点', '诊断依据', '鉴别诊断', '诊疗计划'])
    expect(slices[0]!.unclassified).toBeFalsy()
    expect(slices[0]!.rawHeading).toBe('本病例特点')
    expect(slices[0]!.text).toBe('咳嗽。')

    // 证据落在“本病例特点”标题上也能完整高亮
    const hl = buildSectionEvidenceHighlights(slices[0]!, 0, { start: 0, end: 5 })
    expect(hl.headingParts.match).toBe('本病例特点')
  })

  it('17. 现场反例2：病例特点内全形态编号子项（紧接冒号、无空格、顿号、全角点、括号、修饰词）不被误拆', () => {
    const cases = [
      '病例特点：1. 体格检查：正常。诊疗计划：观察。',
      '病例特点：1.体格检查：正常。2. 辅助检查：WBC正常。诊疗计划：观察。',
      '本病例特点：1. 老年女性。2、辅助检查：CT正常。3、体格检查：双肺清。4．院内辅助检查：CRP正常。鉴别诊断：待排。',
      '病例特点：（1）体格检查：生命体征平稳。（2）辅助检查：心电图正常。诊疗计划：随访。',
      '病例特点：(1) 体格检查：腹软。①辅助检查：正常。诊疗计划：继续观察。',
    ]

    for (const raw of cases) {
      const slices = parseContinuousClinicalSections(raw)
      expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
      expect(slices.map((s) => s.label)).not.toContain('体格检查')
      expect(slices.map((s) => s.label)).not.toContain('辅助检查')
      expect(slices[0]!.label).toBe('病例特点')
    }
  })

  it('18. 现场反例3：中英文括号、引号、嵌套括号及病史叙述中的生命体征均不误拆为独立体格检查', () => {
    const protectedCases = [
      '主诉：头痛。家族史：无（曾测 T 38℃ P 80）。',
      '主诉：发热。既往史：无(曾测 T 38.2℃, P 88次/分)。辅助检查：正常。',
      '主诉：咳嗽。个人史：否认吸烟（外院记录（急诊测 T 37.9℃ P 90））。辅助检查：正常。',
      '主诉：咳嗽。既往史：患者诉“曾测 T 38.5℃, P 92次/分”。辅助检查：正常。',
      '主诉：咳嗽。既往史：外院"T 38.1℃ P 86"。辅助检查：正常。',
      '主诉：咳嗽。家族史：无特殊，院外曾测 T 38.0℃, P 84次/分。辅助检查：正常。',
      '主诉：咳嗽。既往史：曾记“体格检查：无异常”，否认外伤史。辅助检查：正常。',
    ]

    for (const raw of protectedCases) {
      const slices = parseContinuousClinicalSections(raw)
      expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
      expect(slices.map((s) => s.label)).not.toContain('体格检查')
    }
  })

  it('19. 合法的无体格检查总标题现场排版可正确识别，且推断标题绝不参与原文高亮', () => {
    const raw =
      '主  诉 :反复咳嗽6天。现病史 :6天前受凉起病。个人史 :生于本地，否认吸烟饮酒史。 ' +
      'T 38.4℃，P 96次/分，R 22次/分，BP 134/82mmHg。神志清楚，双肺呼吸音粗。' +
      '辅助检查 :血常规WBC 13.4×10^9/L。初步诊断 :1.社区获得性肺炎。'

    const metrics = inspectRawTextLayoutMetrics(raw)
    expect(metrics.isSingleLine).toBe(true)
    expect(metrics.lfCount).toBe(0)

    const slices = parseContinuousClinicalSections(raw)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(slices.map((s) => s.label)).toEqual([
      '主诉',
      '现病史',
      '个人史',
      '体格检查',
      '辅助检查',
      '初步诊断',
    ])
    const pe = slices[3]!
    expect(pe.inferredBoundary).toBe(true)
    expect(pe.rawHeading).toBe('')

    // 即使证据覆盖体格检查正文起点，推断标题本身不会被高亮
    const q = 'T 38.4℃，P 96次/分'
    const start = raw.indexOf(q)
    const hl = buildSectionEvidenceHighlights(pe, 0, { start, end: start + q.length })
    expect(hl.headingParts.match).toBe('')
    expect(hl.bodyParts.match).toBe(q)
  })

  it('20/21/22. 长篇连续无换行、含前导空白、换行及特殊 Unicode 字符偏移完全无损还原', () => {
    const longBody = '患者6天前受凉后出现咳嗽、咳黄脓痰，体温波动37.8℃～39.2℃，SpO₂ 94%（未吸氧），CRP 86.5mg/L。'.repeat(12)
    const raw = `  主  诉：咳嗽伴发热6天。\n现病史：${longBody}既往史：否认糖尿病（HbA1c 5.4%）。辅助检查：胸部CT示右下肺斑片影（2.6×2.1cm）。初步诊断：1.社区获得性肺炎；2.高血压2级。`
    const slices = parseContinuousClinicalSections(raw)
    expect(slices.length).toBe(5)
    expect(verifyClinicalSlicesLossless(raw, slices)).toBe(true)
    expect(reconstructRawFromClinicalSlices(slices)).toBe(raw)

    // 校验特殊符号 SpO₂、℃、× 附近的精准切片
    const target = 'SpO₂ 94%（未吸氧），CRP 86.5mg/L。'
    const idx = raw.lastIndexOf(target)
    const hit = sliceTextWithEvidenceRange(
      slices[1]!.text,
      slices[1]!.bodyStart,
      slices[1]!.bodyEnd,
      { start: idx, end: idx + target.length },
    )
    expect(hit.match).toBe(target)
  })

  it('普通无栏目日常病程或少于2个栏目标题的短文本保持不拆分', () => {
    expect(parseContinuousClinicalSections('患者今日病情稳定，继续原治疗方案。')).toEqual([])
    expect(
      parseContinuousClinicalSections(
        '2026-07-10 首次查房记录：\n主任医师查房：同意今日出院。\n2026-07-12 复核：\n同意出院。',
      ),
    ).toEqual([])
  })
})
