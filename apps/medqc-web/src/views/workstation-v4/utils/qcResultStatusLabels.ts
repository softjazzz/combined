// 规则结果的统一七态默认文案，任务阶段和执行错误仍使用各自的文案。
export const QC_RESULT_STATUS_LABELS = {
  compliant: '合规',
  non_compliant: '确定问题',
  not_applicable: '不适用',
  data_gap: '数据不足',
  uncertain: '需人工复核',
  manual_review: '需人工复核',
  evaluation_pending: '暂未到评价时点',
  technical_error: '技术异常',
} as const

export const SEVEN_STATE_STATUS_LABELS = {
  S01: '合规',
  S02: '不合规',
  S03: '不适用',
  S04: '数据不足',
  S05: '需人工复核',
  S06: '暂未到评价时点',
  S07: '技术异常',
} as const
