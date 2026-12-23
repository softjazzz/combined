/**
 * 临床白纸式病历阅读器 — 连续无换行（LF=0）正文结构化分节映射工具
 *
 * 设计约束：
 * 1. 仅负责只读展示映射，不参与任何质控判定逻辑，绝不改写或截断原始正文；
 * 2. 严格保留精确字符偏移 [contentStart, contentEnd) 与 [bodyStart, bodyEnd)，
 *    确保结构化阅读与原始内容切换时证据高亮坐标 100% 一致；
 * 3. 保守触发：仅在结构边界识别到至少 2 个规范临床栏目标题时才拆分为结构化分节，
 *    避免误拆普通叙述正文或编号子项（如“病例特点”内部 1./2./3./4.）；
 * 4. 任何位于已识别栏目之外的前导/尾部片段均完整保留（unclassified），零字符丢失。
 */

export interface ClinicalPaperSectionSlice {
  key: string
  label: string
  /** 栏目起始偏移（含标题） */
  contentStart: number
  /** 栏目正文起始偏移（去除标题与分隔冒号后） */
  bodyStart: number
  /** 栏目正文结束偏移（不含） */
  bodyEnd: number
  text: string
  /** 是否为未归类原文保留区 */
  unclassified?: boolean
  /** 是否通过无总标题体格检查生命体征边界识别 */
  inferredBoundary?: boolean
}

interface HeadingSpec {
  key: string
  label: string
  /** 允许标题汉字之间存在东华 Caché 常见的内部空白（如“主  诉”“病 例 特 点”） */
  pattern: string
}

const CANONICAL_HEADINGS: HeadingSpec[] = [
  { key: 'chief_complaint', label: '主诉', pattern: '主\\s*诉' },
  { key: 'present_illness', label: '现病史', pattern: '现\\s*病\\s*史' },
  { key: 'past_history', label: '既往史', pattern: '既\\s*往\\s*史' },
  { key: 'personal_history', label: '个人史', pattern: '个\\s*人\\s*史' },
  { key: 'marriage_history', label: '婚育史', pattern: '婚\\s*育\\s*史' },
  { key: 'menstrual_history', label: '月经史', pattern: '月\\s*经\\s*史' },
  { key: 'family_history', label: '家族史', pattern: '家\\s*族\\s*史' },
  { key: 'physical_exam', label: '体格检查', pattern: '体\\s*格\\s*检\\s*查' },
  { key: 'specialist_exam', label: '专科情况', pattern: '专\\s*科\\s*情\\s*况' },
  { key: 'auxiliary_exam', label: '辅助检查', pattern: '辅\\s*助\\s*检\\s*查' },
  { key: 'preliminary_diagnosis', label: '初步诊断', pattern: '初\\s*步\\s*诊\\s*断' },
  { key: 'revised_diagnosis', label: '修正诊断', pattern: '修\\s*正\\s*诊\\s*断' },
  { key: 'confirmed_diagnosis', label: '确定诊断', pattern: '确\\s*定\\s*诊\\s*断' },
  { key: 'case_characteristic', label: '病例特点', pattern: '病\\s*例\\s*特\\s*点' },
  { key: 'tentative_diagnosis', label: '拟诊讨论', pattern: '拟\\s*诊\\s*讨\\s*论' },
  { key: 'diagnosis_basis', label: '诊断依据', pattern: '诊\\s*断\\s*依\\s*据' },
  { key: 'differential_diagnosis', label: '鉴别诊断', pattern: '鉴\\s*别\\s*诊\\s*断' },
  { key: 'treatment_plan', label: '诊疗计划', pattern: '诊\\s*疗\\s*计\\s*划' },
  { key: 'admission_condition', label: '入院情况', pattern: '入\\s*院\\s*情\\s*况' },
  { key: 'admission_diagnosis', label: '入院诊断', pattern: '入\\s*院\\s*诊\\s*断' },
  { key: 'treatment_course', label: '诊疗经过', pattern: '诊\\s*疗\\s*经\\s*过' },
  { key: 'discharge_diagnosis', label: '出院诊断', pattern: '出\\s*院\\s*诊\\s*断' },
  { key: 'discharge_condition', label: '出院情况', pattern: '出\\s*院\\s*情\\s*况' },
  { key: 'discharge_orders', label: '出院医嘱', pattern: '出\\s*院\\s*医\\s*嘱' },
  { key: 'preop_diagnosis', label: '术前诊断', pattern: '术\\s*前\\s*诊\\s*断' },
  { key: 'postop_diagnosis', label: '术后诊断', pattern: '术\\s*后\\s*诊\\s*断' },
  { key: 'planned_operation', label: '拟施手术', pattern: '拟\\s*施\\s*手\\s*术' },
  { key: 'operation_course', label: '手术经过', pattern: '手\\s*术\\s*经\\s*过' },
  { key: 'consultation_purpose', label: '会诊目的', pattern: '会\\s*诊\\s*目\\s*的' },
  { key: 'consultation_opinion', label: '会诊意见', pattern: '会\\s*诊\\s*意\\s*见' },
  { key: 'rescue_course', label: '抢救经过', pattern: '抢\\s*救\\s*经\\s*过' },
  { key: 'death_cause', label: '死亡原因', pattern: '死\\s*亡\\s*原\\s*因' },
]

const HEADING_MAP = new Map(CANONICAL_HEADINGS.map((h) => [h.label, h]))

const COMBINED_HEADING_REGEX = new RegExp(
  `(${CANONICAL_HEADINGS.map((h) => h.pattern).join('|')})([ \\t]*[：:]+[ \\t]*)`,
  'gu',
)

/** 引号/括号嵌套检查：正文引号或括号内部提及的栏目名不作为结构分节边界 */
function isInsideQuotesOrBrackets(text: string, index: number): boolean {
  let cnQuoteDepth = 0
  let parenDepth = 0
  let bracketDepth = 0
  let asciiDoubleQuotes = 0
  for (let i = 0; i < index; i += 1) {
    const ch = text[i]
    if (ch === '“') cnQuoteDepth += 1
    else if (ch === '”' && cnQuoteDepth > 0) cnQuoteDepth -= 1
    else if (ch === '（' || ch === '(') parenDepth += 1
    else if ((ch === '）' || ch === ')') && parenDepth > 0) parenDepth -= 1
    else if (ch === '【' || ch === '[') bracketDepth += 1
    else if ((ch === '】' || ch === ']') && bracketDepth > 0) bracketDepth -= 1
    else if (ch === '"') asciiDoubleQuotes += 1
  }
  return cnQuoteDepth > 0 || parenDepth > 0 || bracketDepth > 0 || asciiDoubleQuotes % 2 === 1
}

/** 编号子项保护：如“病例特点”内部的 “3. 体格检查：”“4. 辅助检查：”不得被拆成顶层栏目 */
function isPrecededByNumberedSubItem(text: string, index: number): boolean {
  const prefix = text.slice(Math.max(0, index - 8), index)
  return /(?:^|[\s。；;])\d{1,2}[.、．]\s*$/u.test(prefix)
}

/** 结构边界判定：文首、换行后、中文句末标点后或空白后才允许作为栏目起点 */
function isAtStructuralBoundary(text: string, index: number): boolean {
  if (index === 0) return true
  const prev = text[index - 1] || ''
  if (/[\r\n\s。；;！？!?\]]/u.test(prev)) return true
  return false
}

/**
 * 识别东华 Caché 入院记录中常见“无总标题的体格检查段”（紧接在既往史/个人史/婚育史/家族史后，
 * 直接以 `T 38.4℃` 或 `T:36.5℃` 生命体征开头）。
 */
function findUnlabeledPhysicalExamOffset(
  text: string,
  start: number,
  end: number,
): number {
  const slice = text.slice(start, end)
  const match = slice.match(/(?:^|[\s。；;])(T\s*[：:]?\s*\d{2}(?:\.\d)?\s*[℃°C]\s*[,，、\s]+P\s*[：:]?\s*\d{2,3})/u)
  if (!match || match.index === undefined) return -1
  const leadLen = match[0].length - (match[1]?.length || 0)
  return start + match.index + leadLen
}

/**
 * 将连续无换行或纯文本临床文书映射为不改写原文的结构化分节。
 * 若未识别到至少 2 个可靠临床栏目标题，返回空数组（交由调用方保持原样纯文本展示）。
 */
export function parseContinuousClinicalSections(rawText: string): ClinicalPaperSectionSlice[] {
  const text = String(rawText || '')
  if (!text.trim()) return []

  const hits: Array<{
    key: string
    label: string
    contentStart: number
    bodyStart: number
  }> = []

  COMBINED_HEADING_REGEX.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = COMBINED_HEADING_REGEX.exec(text)) !== null) {
    const startIdx = match.index
    const rawHeading = (match[1] || '').replace(/\s+/gu, '')
    const spec = HEADING_MAP.get(rawHeading)
    if (!spec) continue
    if (!isAtStructuralBoundary(text, startIdx)) continue
    if (isInsideQuotesOrBrackets(text, startIdx)) continue
    if (isPrecededByNumberedSubItem(text, startIdx)) continue

    hits.push({
      key: spec.key,
      label: spec.label,
      contentStart: startIdx,
      bodyStart: startIdx + match[0].length,
    })
  }

  if (hits.length < 2) return []

  const slices: ClinicalPaperSectionSlice[] = []
  const keyCounter = new Map<string, number>()
  const nextUniqueKey = (base: string) => {
    const count = (keyCounter.get(base) || 0) + 1
    keyCounter.set(base, count)
    return count === 1 ? base : `${base}_${count}`
  }

  // 1. 保留首栏之前的任何未归类前导正文（零字符丢失）
  const firstStart = hits[0]!.contentStart
  if (firstStart > 0 && text.slice(0, firstStart).trim()) {
    slices.push({
      key: nextUniqueKey('unclassified_prefix'),
      label: '未归类原文',
      contentStart: 0,
      bodyStart: 0,
      bodyEnd: firstStart,
      text: text.slice(0, firstStart),
      unclassified: true,
    })
  }

  const hasExplicitPhysicalExam = hits.some((h) => h.key === 'physical_exam')

  for (let i = 0; i < hits.length; i += 1) {
    const current = hits[i]!
    const nextStart = i + 1 < hits.length ? hits[i + 1]!.contentStart : text.length

    // 检查是否存在东华 Caché 常见的无总标题体格检查段
    if (
      !hasExplicitPhysicalExam &&
      ['past_history', 'personal_history', 'marriage_history', 'menstrual_history', 'family_history'].includes(
        current.key,
      )
    ) {
      const vitalsOffset = findUnlabeledPhysicalExamOffset(text, current.bodyStart, nextStart)
      if (vitalsOffset > current.bodyStart) {
        slices.push({
          key: nextUniqueKey(current.key),
          label: current.label,
          contentStart: current.contentStart,
          bodyStart: current.bodyStart,
          bodyEnd: vitalsOffset,
          text: text.slice(current.bodyStart, vitalsOffset),
        })
        slices.push({
          key: nextUniqueKey('physical_exam'),
          label: '体格检查',
          contentStart: vitalsOffset,
          bodyStart: vitalsOffset,
          bodyEnd: nextStart,
          text: text.slice(vitalsOffset, nextStart),
          inferredBoundary: true,
        })
        continue
      }
    }

    slices.push({
      key: nextUniqueKey(current.key),
      label: current.label,
      contentStart: current.contentStart,
      bodyStart: current.bodyStart,
      bodyEnd: nextStart,
      text: text.slice(current.bodyStart, nextStart),
    })
  }

  return slices
}

/**
 * 统计原始文本的换行与制表符特征，用于“原始内容”只读模式元信息展示。
 */
export function inspectRawTextLayoutMetrics(rawText: string): {
  totalChars: number
  lfCount: number
  crCount: number
  tabCount: number
  isSingleLine: boolean
} {
  const text = String(rawText || '')
  const lfCount = (text.match(/\n/gu) || []).length
  const crCount = (text.match(/\r/gu) || []).length
  const tabCount = (text.match(/\t/gu) || []).length
  return {
    totalChars: text.length,
    lfCount,
    crCount,
    tabCount,
    isSingleLine: text.length > 0 && lfCount === 0 && crCount === 0,
  }
}

/**
 * 将全局证据区间 [range.start, range.end) 精准切分到单个栏目正文 [sliceStart, sliceEnd) 中。
 */
export function sliceTextWithEvidenceRange(
  text: string,
  sliceStart: number,
  sliceEnd: number,
  range: { start: number; end: number } | null,
): { before: string; match: string; after: string } {
  if (!range || range.end <= sliceStart || range.start >= sliceEnd) {
    return { before: text, match: '', after: '' }
  }
  const localStart = Math.max(0, range.start - sliceStart)
  const localEnd = Math.min(text.length, range.end - sliceStart)
  if (localEnd <= localStart) {
    return { before: text, match: '', after: '' }
  }
  return {
    before: text.slice(0, localStart),
    match: text.slice(localStart, localEnd),
    after: text.slice(localEnd),
  }
}
