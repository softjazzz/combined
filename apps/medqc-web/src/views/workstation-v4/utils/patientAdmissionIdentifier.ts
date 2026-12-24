export interface AdmissionIdentifierDisplay {
  kind: 'inpat_no' | 'visit_id'
  label: '住院号' | '就诊标识'
  value: string
  text: string
}

/**
 * 统一格式化 AI 医生工作台顶部身份栏与 A4 病历纸的住院号 / 就诊标识显示语义：
 * - 优先使用服务端授权返回的真实住院号 `inpat_no`（保留原始字符串含前导零，仅去除首尾空白，不做截断）。
 * - 缺失真实住院号（null / undefined / 空串 / 纯空白）时，降级展示经授权确认的 `visit_id`，
 *   明确标注为「就诊标识」，不得将 `visit_id` 冒充真实住院号。
 * - 两个字段均不可用时返回 null，由调用方安全隐藏。
 */
export function resolveAdmissionIdentifierDisplay(input: {
  inpatNo?: string | null
  visitId?: string | null
}): AdmissionIdentifierDisplay | null {
  const rawInpat = typeof input.inpatNo === 'string' ? input.inpatNo.trim() : ''
  if (rawInpat) {
    return {
      kind: 'inpat_no',
      label: '住院号',
      value: rawInpat,
      text: `住院号 ${rawInpat}`,
    }
  }
  const rawVisit = typeof input.visitId === 'string' ? input.visitId.trim() : ''
  if (rawVisit) {
    return {
      kind: 'visit_id',
      label: '就诊标识',
      value: rawVisit,
      text: `就诊标识 ${rawVisit}`,
    }
  }
  return null
}
