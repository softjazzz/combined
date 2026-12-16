export const doctorStatus: Record<string, string> = {
  confirmed_by_doctor: '医生已确认',
  edited_by_doctor: '医生已修改',
}

export const provenanceLabels: Record<string, string> = {
  structured: '原始数据',
  excerpt: '病历摘录',
  ai_summary: 'AI 归纳',
  doctor: '医生编辑',
}

export const reviewStatusLabels: Record<string, string> = {
  data_consistent: '数据一致',
  pending_review: '待医生审阅',
  hard_conflict: '明确冲突',
  approved: '医生已审定',
  evidence_stale: '证据失效',
}

export const criticIssueLabels: Record<string, string> = {
  semantic_conflict: '语义可能冲突',
  time_mismatch: '时间归属待核',
  drug_state_conflict: '用药状态待核',
  directive: '疑似治疗指令',
  unsupported_claim: '依据待补充',
  evidence_incomplete: '证据范围待核',
}
