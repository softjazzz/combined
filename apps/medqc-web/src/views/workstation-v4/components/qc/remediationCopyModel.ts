import type {
  Luxian0609RemediationCopyPayload,
  RemediationCopyCandidate,
  RemediationCopyConfirmField,
  RemediationCopyGroup,
  RemediationCopyMode,
} from '@/services/luxian-remediation-copy-service'

export const DEFAULT_CLIPBOARD_NOTICE =
  '已复制到剪贴板，请核对后在病历系统中粘贴书写；复制不会写回病历或自动标记已整改'

export const DEFAULT_SNIPPET_ONLY_NOTICE =
  '仅提供已核实资料片段，不能替代完整医疗文书书写；请结合本次诊疗实际核对补充。'

export const GROUP_A_RULE_IDS = [
  'LX0609-01-01-02',
  'LX0609-06-01-04',
  'LX0609-06-02-02',
  'LX0609-06-02-03',
  'LX0609-06-03-03',
  'LX0609-08-01-02',
] as const

export const GROUP_B_RULE_IDS = [
  'LX0609-01-02-02',
  'LX0609-03-01-05',
  'LX0609-05-01-03',
  'LX0609-05-02-01',
  'LX0609-06-01-01',
  'LX0609-06-01-02',
  'LX0609-06-01-05',
  'LX0609-06-03-04',
  'LX0609-06-04-02',
  'LX0609-08-01-04',
  'LX0609-08-02-02',
  'LX0609-12-01-01',
] as const

export const GROUP_C_RULE_IDS = [
  'LX0609-04-01-01',
  'LX0609-04-05-03',
  'LX0609-10-02-02',
  'LX0609-10-03-01',
  'LX0609-06-04-01',
  'LX0609-12-01-02',
] as const

export const GROUP_D_RULE_IDS = [
  'LX0609-01-01-01',
  'LX0609-01-02-01',
  'LX0609-04-02-01',
  'LX0609-09-01-01',
  'LX0609-08-01-01',
  'LX0609-02-01-01',
  'LX0609-02-01-02',
  'LX0609-02-01-03',
  'LX0609-02-01-04',
  'LX0609-02-01-05',
  'LX0609-08-02-01',
  'LX0609-10-01-01',
  'LX0609-10-02-01',
  'LX0609-05-01-04',
  'LX0609-05-01-06',
  'LX0609-10-04-01',
  'LX0609-06-01-03',
  'LX0609-06-03-02',
  'LX0609-06-02-01',
  'LX0609-06-03-05',
  'LX0609-06-03-06',
  'LX0609-09-01-02',
  'LX0609-08-01-05',
  'LX0609-04-04-03',
  'LX0609-03-01-01',
  'LX0609-03-01-04',
  'LX0609-04-01-03',
  'LX0609-04-01-04',
  'LX0609-04-01-05',
  'LX0609-04-05-01',
  'LX0609-04-05-02',
] as const

// 暂时停用的死亡相关规则编号保留于此以便恢复启用
export const PAUSED_REMEDIATION_COPY_RULE_IDS = [
  'LX0609-04-02-08',
  'LX0609-04-02-06',
  'LX0609-09-02-01',
  'LX0609-04-02-09',
] as const

export const LX0609_REMEDIATION_COPY_RULE_IDS = [
  ...GROUP_A_RULE_IDS,
  ...GROUP_B_RULE_IDS,
  ...GROUP_C_RULE_IDS,
  ...GROUP_D_RULE_IDS,
] as const

const RULE_GROUP_MAP = new Map<string, RemediationCopyGroup>([
  ...GROUP_A_RULE_IDS.map((id) => [id, 'A'] as const),
  ...GROUP_B_RULE_IDS.map((id) => [id, 'B'] as const),
  ...GROUP_C_RULE_IDS.map((id) => [id, 'C'] as const),
  ...GROUP_D_RULE_IDS.map((id) => [id, 'D'] as const),
])

export function normalizeLuxianRuleId(ruleId?: string): string {
  const raw = String(ruleId || '')
    .trim()
    .toUpperCase()
  if (!raw) return ''
  if (/^\d{2}-\d{2}-\d{2}$/.test(raw)) return `LX0609-${raw}`
  return raw
}

export function isRemediationCopyRule(ruleId?: string): boolean {
  return RULE_GROUP_MAP.has(normalizeLuxianRuleId(ruleId))
}

export function resolveRemediationCopyRuleGroup(ruleId?: string): RemediationCopyGroup {
  return RULE_GROUP_MAP.get(normalizeLuxianRuleId(ruleId)) || ''
}

export function normalizeRemediationStatus(status?: string): string {
  const normalized = String(status || '')
    .trim()
    .toLowerCase()
  if (normalized === 'confirmed_issue') return 'non_compliant'
  return normalized
}

export function isRemediationCopyEligibleStatus(status?: string): boolean {
  const normalized = normalizeRemediationStatus(status)
  return normalized === 'non_compliant' || normalized === 'data_gap'
}

export function defaultCopyButtonLabelForMode(mode?: RemediationCopyMode | string): string {
  if (mode === 'copy_supplement') return '复制补写文字'
  if (mode === 'verify_then_copy') return '核对后复制'
  if (mode === 'copy_verified_facts') return '复制已核实资料'
  return ''
}

export function modeBadgeLabel(mode?: RemediationCopyMode | string): string {
  if (mode === 'copy_supplement') return '可复制补写文字'
  if (mode === 'verify_then_copy') return '需医师核对确认后复制'
  if (mode === 'copy_verified_facts') return '仅复制已核实资料片段'
  if (mode === 'guidance_only') return '仅展示核对指引'
  if (mode === 'data_gap_verify') return '数据不足'
  return ''
}

const BLOCKED_REASON_LABELS: Record<string, string> = {
  feature_disabled: '质控结果修改建议与一键复制功能当前已关闭。',
  status_data_gap: '当前状态为数据不足，请先核对缺失资料，不提供复制补写。',
  historical_material_snapshot_missing:
    '该历史任务未保留当时的冻结病历资料，为避免误引用后续新增病历，当前仅提供修改指引，暂不提供复制文字。',
  conflicting_facts: '检测到不同文书记录存在时间或事实冲突，请先核对原始文书，暂不提供一键复制。',
  conflicting_death_time:
    '检测到不同文书中的死亡时间存在冲突，请先核对抢救记录与死亡讨论等原始文书，暂不提供一键复制。',
  authoritative_death_time_missing:
    '当前缺少无冲突的权威死亡时间依据，请先核对原始文书后再书写，暂不提供一键复制。',
  no_new_material:
    '未发现有明确证据支撑的新增病情变化或诊疗依据，请重新评估本次病程记录，暂不提供复制文字。',
  no_new_evidence_backed_changes:
    '未发现有明确证据支撑的新增病情变化或诊疗依据，请重新评估本次病程记录，暂不提供复制文字。',
  order_only_without_execution:
    '当前仅有医嘱记录，未找到实际执行或操作记录，仅可查看医嘱指引，暂不生成操作或转科经过。',
  order_only_no_execution_proof:
    '当前仅有医嘱记录，未找到实际执行或操作证明，仅可查看医嘱指引，暂不生成操作过程。',
  no_verifiable_opinion:
    '评估时间窗内未找到可核实的上级医师明确意见，请先核对原始查房与病程记录，不生成默认结论。',
  no_verifiable_senior_opinion_in_window:
    '评估时间窗内未找到可核实的上级医师明确意见，请先核对原始查房与病程记录，不生成默认结论。',
  unauthorized_material_access:
    '当前账号暂无权限读取该病历底层原文资料，仅展示基础核对指引。',
  material_read_unauthorized:
    '当前账号暂无权限读取该病历底层原文资料，仅展示基础核对指引。',
  missing_required_facts: '当前已核实资料不足以拼装可靠复制内容，请先查看依据并按实际诊疗补写。',
  insufficient_verified_evidence:
    '当前已核实资料不足以拼装可靠复制内容，请先查看依据并按实际诊疗补写。',
  chief_complaint_requires_clinical_rewrite:
    '当前主诉需要医师结合现病史与第一诊断进行临床精简或调整，系统不会原样复制不合格主诉或虚构症状时长，请参考上方依据手工修改。',
  guidance_only_rule: '本条规则仅提供核对指引，不提供一键复制。',
}

export function resolveCopyBlockedMessage(reason?: string): string {
  const normalized = String(reason || '').trim()
  if (!normalized) return ''
  if (/\p{Script=Han}/u.test(normalized)) return normalized
  return BLOCKED_REASON_LABELS[normalized] || '当前证据条件未满足，仅提供修改指引，暂不支持一键复制。'
}

export interface RemediationCopyInteractiveState {
  selectedCandidateIds: string[]
  fieldValues: Record<string, string>
  fieldReasons: Record<string, string>
}

export interface AssembledRemediationCopyResult {
  ready: boolean
  text: string
  missingRequirements: string[]
}

export function createInitialInteractiveState(
  payload: Luxian0609RemediationCopyPayload,
): RemediationCopyInteractiveState {
  const candidates = Array.isArray(payload.candidates) ? payload.candidates : []
  let selectedCandidateIds = candidates
    .filter((candidate) => Boolean(candidate.selected_by_default))
    .map((candidate) => candidate.id)

  if (payload.selection_mode === 'single' && selectedCandidateIds.length > 1) {
    selectedCandidateIds = [selectedCandidateIds[0]!]
  }

  const fieldValues: Record<string, string> = {}
  const fieldReasons: Record<string, string> = {}
  for (const field of Array.isArray(payload.confirm_fields) ? payload.confirm_fields : []) {
    fieldValues[field.key] = String(field.default_value || '')
    fieldReasons[field.key] = ''
  }

  return {
    selectedCandidateIds,
    fieldValues,
    fieldReasons,
  }
}

function formatConfirmFieldValue(
  field: RemediationCopyConfirmField,
  rawValue: string,
  rawReason: string,
): string {
  const value = rawValue.trim()
  const reason = rawReason.trim()
  if (!value) return ''
  if (field.kind === 'opinion_status' || field.kind === 'select') {
    const matched = (field.options || []).find((opt) => opt.value === value)
    const optionLabel = matched ? matched.label : value
    if (field.reason_required_when && value === field.reason_required_when) {
      if (reason) return `未采纳（原因：${reason}）`
      return optionLabel
    }
    return optionLabel
  }
  return value
}

function selectedCandidatesInOrder(
  payload: Luxian0609RemediationCopyPayload,
  selectedCandidateIds: string[],
): RemediationCopyCandidate[] {
  const selectedSet = new Set(selectedCandidateIds)
  const candidates = Array.isArray(payload.candidates) ? payload.candidates : []
  const picked = candidates.filter((candidate) => selectedSet.has(candidate.id))
  if (payload.selection_mode === 'single') {
    return picked.slice(0, 1)
  }
  return picked
}

export function assembleRemediationCopyText(
  payload: Luxian0609RemediationCopyPayload,
  state: RemediationCopyInteractiveState,
): AssembledRemediationCopyResult {
  const normalizedStatus = normalizeRemediationStatus(payload.status)
  if (!payload.enabled || !payload.available) {
    return { ready: false, text: '', missingRequirements: [] }
  }
  if (normalizedStatus !== 'non_compliant') {
    return { ready: false, text: '', missingRequirements: [] }
  }
  if (
    payload.mode !== 'copy_supplement' &&
    payload.mode !== 'verify_then_copy' &&
    payload.mode !== 'copy_verified_facts'
  ) {
    return { ready: false, text: '', missingRequirements: [] }
  }
  if (!payload.can_copy) {
    const blocked = resolveCopyBlockedMessage(payload.copy_blocked_reason)
    return {
      ready: false,
      text: '',
      missingRequirements: blocked ? [blocked] : ['当前暂不支持一键复制'],
    }
  }

  const missingRequirements: string[] = []
  const candidates = Array.isArray(payload.candidates) ? payload.candidates : []
  const requiresCandidateSelection =
    candidates.length > 0 && payload.selection_mode && payload.selection_mode !== 'none'
  const pickedCandidates = requiresCandidateSelection
    ? selectedCandidatesInOrder(payload, state.selectedCandidateIds)
    : candidates

  if (requiresCandidateSelection && pickedCandidates.length === 0) {
    missingRequirements.push('请至少选择 1 项待复制条目')
  }

  const confirmFields = Array.isArray(payload.confirm_fields) ? payload.confirm_fields : []
  const formattedFields: Record<string, string> = {}

  for (const field of confirmFields) {
    const rawValue = String(state.fieldValues[field.key] || '')
    const rawReason = String(state.fieldReasons[field.key] || '')
    const trimmedValue = rawValue.trim()
    const trimmedReason = rawReason.trim()

    if (field.required !== false && !trimmedValue) {
      missingRequirements.push(`请先确认或填写「${field.label}」`)
    } else if (
      field.kind === 'opinion_status' &&
      field.reason_required_when &&
      trimmedValue === field.reason_required_when &&
      !trimmedReason
    ) {
      missingRequirements.push(`请填写「${field.label}」的未采纳原因`)
    }

    formattedFields[field.key] = formatConfirmFieldValue(field, rawValue, rawReason)
  }

  const template = payload.copy_template || null
  const kind = template?.kind || (candidates.length ? 'candidate_join' : 'static')
  const prefix = template?.prefix || ''
  const suffix = template?.suffix || ''
  const separator = template?.separator ?? '；'
  const baseText = (template?.base_text || '').trim()
  const rawTemplate = (template?.template || '').trim()

  const candidateFragments = pickedCandidates
    .map((candidate) => String(candidate.copy_fragment || candidate.summary || candidate.label || '').trim())
    .filter(Boolean)
  const joinedCandidates = candidateFragments.join(separator)

  let body = ''

  if (kind === 'static') {
    body = rawTemplate || baseText
  } else if (kind === 'candidate_join') {
    if (rawTemplate) {
      body = rawTemplate.replace(/\{candidates\}/g, joinedCandidates)
      for (const field of confirmFields) {
        const token = new RegExp(`\\{${escapeRegExp(field.key)}\\}`, 'g')
        body = body.replace(token, formattedFields[field.key] || '')
      }
    } else {
      body = [baseText, joinedCandidates].filter(Boolean).join(separator)
    }
  } else if (kind === 'opinion_list') {
    const lineSeparator = template?.separator ?? '\n'
    const lines = confirmFields
      .map((field) => {
        const statusText = formattedFields[field.key]
        if (!statusText) return ''
        const title = (field.source_text || field.label || '').trim()
        return title ? `${title}：${statusText}` : statusText
      })
      .filter(Boolean)
    body = [baseText, lines.join(lineSeparator)].filter(Boolean).join(lineSeparator)
  } else {
    // field_assembly or custom deterministic assembly
    if (rawTemplate) {
      body = rawTemplate.replace(/\{candidates\}/g, joinedCandidates)
      for (const field of confirmFields) {
        const token = new RegExp(`\\{${escapeRegExp(field.key)}\\}`, 'g')
        body = body.replace(token, formattedFields[field.key] || '')
      }
      // 清除未填占位符，避免出现未替换花括号
      body = body.replace(/\{[a-zA-Z0-9_.-]+\}/g, '').trim()
    } else {
      const segments: string[] = []
      if (baseText) segments.push(baseText)
      if (joinedCandidates) segments.push(joinedCandidates)
      for (const field of confirmFields) {
        const val = formattedFields[field.key]
        if (val) {
          segments.push(`${field.label}：${val}`)
        }
      }
      body = segments.join(separator)
    }
  }

  const trimmedBody = body.trim()
  const fullText = trimmedBody ? `${prefix}${trimmedBody}${suffix}`.trim() : ''

  return {
    ready: missingRequirements.length === 0 && fullText.length > 0,
    text: fullText,
    missingRequirements,
  }
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

export async function copyRemediationTextToClipboard(text: string): Promise<boolean> {
  const normalized = String(text || '').trim()
  if (!normalized) return false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(normalized)
      return true
    }
  } catch {
    // Clipboard API 受浏览器权限或非安全上下文限制时回退到 execCommand。
  }

  try {
    if (typeof document === 'undefined') return false
    const textarea = document.createElement('textarea')
    textarea.value = normalized
    textarea.setAttribute('readonly', 'true')
    textarea.style.position = 'fixed'
    textarea.style.left = '-9999px'
    document.body.appendChild(textarea)
    textarea.select()
    const copied = document.execCommand('copy')
    document.body.removeChild(textarea)
    return Boolean(copied)
  } catch {
    return false
  }
}
