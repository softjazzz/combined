import { computed, ref, watch, type MaybeRefOrGetter, toValue } from 'vue'
import {
  displayQcRuleName,
  type SingleRecordQcResultItem,
} from '../single-record-result-model'
import {
  EMR_DEMO_DEFAULT_RECTIFY_NOTE,
  displayEvidenceForEmrDemo,
  isEmrDemoDischargeRule,
  type EmrDemoActionResult,
  type EmrDemoIssueRecordState,
  type EmrDemoIssueStatus,
  type EmrDemoIssueView,
  type EmrDemoMetrics,
  type EmrDemoNotification,
  type EmrDemoNotificationKind,
  type EmrDemoPersistedIssueState,
  type EmrDemoPersistedNotification,
  type EmrDemoPersistedState,
  type EmrDemoTimelineAction,
  type EmrDemoTimelineActor,
  type EmrDemoToastPayload,
} from './emrDemoTypes'

export const EMR_DEMO_STORAGE_PREFIX = 'medqc:emr-demo:v1:'
export const EMR_DEMO_MAX_PERSISTED_RECORDS = 30
const SAFE_RECORD_REF_RE = /^rec_[0-9a-f]{24}$/i
const VALID_STATUSES = new Set<EmrDemoIssueStatus>([
  'open',
  'appealing',
  'appeal_approved',
  'appeal_rejected',
  'rectified',
])
const VALID_NOTIFICATION_KINDS = new Set([
  'qc_result',
  'appeal_rejected',
  'appeal_approved',
  'urge',
])

export interface UseEmrDemoStoreOptions {
  jobId: MaybeRefOrGetter<string | undefined>
  authorizedRecordRef: MaybeRefOrGetter<string | undefined>
  items: MaybeRefOrGetter<SingleRecordQcResultItem[]>
  storage?: Storage | null
  now?: () => Date
}

function defaultStorage(): Storage | null {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null
  } catch {
    return null
  }
}

export function buildEmrDemoStorageKey(jobId?: string, authorizedRecordRef?: string): string | null {
  const cleanJobId = String(jobId || '').trim()
  const cleanRecordRef = String(authorizedRecordRef || '').trim()
  // 严禁回退使用住院号（visitId）作为 localStorage 键名，避免落盘 PHI。
  if (!cleanJobId || !SAFE_RECORD_REF_RE.test(cleanRecordRef)) {
    return null
  }
  return `${EMR_DEMO_STORAGE_PREFIX}${cleanJobId}:${cleanRecordRef}`
}

function emptyIssueState(): EmrDemoIssueRecordState {
  return {
    status: 'open',
    timeline: [],
  }
}

const VALID_TIMELINE_ACTIONS = new Set<EmrDemoTimelineAction>([
  'appeal_submit',
  'appeal_approve',
  'appeal_reject',
  'rectify_submit',
  'withdraw',
])

const CONTROLLED_TIMELINE_DETAIL: Record<EmrDemoTimelineAction, string> = {
  appeal_submit: '已提交演示申诉（自由说明仅保留在当前会话）',
  appeal_approve: '质控端（模拟）已审批通过本次申诉',
  appeal_reject: '质控端（模拟）已驳回本次申诉，请核对修订后重新确认',
  rectify_submit: '已标记完成整改（自由说明仅保留在当前会话）',
  withdraw: '已撤回处理，问题恢复为待处理状态',
}

function buildControlledNotificationCopy(
  kind: EmrDemoNotificationKind,
  issue?: Pick<SingleRecordQcResultItem, 'rule_id' | 'rule_name' | 'source_document'>,
  issueCount = 0,
): { title: string; body: string } {
  const ruleTitle = issue ? displayQcRuleName(issue.rule_name, issue.rule_id) : ''
  const sourceDoc = String(issue?.source_document || '').trim() || '综合病历'
  if (kind === 'appeal_rejected') {
    return {
      title: ruleTitle ? `申诉已驳回：${ruleTitle}` : '申诉已驳回',
      body: '经核查病历与客观诊疗记录仍存在不一致，请据实补充修订后重新确认。',
    }
  }
  if (kind === 'appeal_approved') {
    return {
      title: ruleTitle ? `申诉已通过：${ruleTitle}` : '申诉已通过',
      body: '核实临床实际情况与病历记录相符，同意本次申诉并闭环。',
    }
  }
  if (kind === 'urge') {
    return {
      title: issue ? `质控催办：${sourceDoc}` : '质控复核提醒',
      body: ruleTitle
        ? `病历即将进入终末归档，请尽快核对「${ruleTitle}」并完成整改或申诉说明。`
        : '病历即将进入终末归档，请确认全部质控项均已完成核查。',
    }
  }
  return {
    title: issueCount > 0 ? `病历质控完成：检出 ${issueCount} 项待核查问题` : '病历质控已完成',
    body: '请在归档前核对对应病历原文，完成整改说明或发起申诉。',
  }
}

const ALLOWED_ISSUE_PERSIST_KEYS = new Set(['status', 'timeline'])
const ALLOWED_TIMELINE_PERSIST_KEYS = new Set(['id', 'actor', 'action', 'createdAt'])
const ALLOWED_NOTIFICATION_PERSIST_KEYS = new Set(['id', 'kind', 'ruleId', 'createdAt', 'read'])

function hasExtraKeys(obj: Record<string, unknown>, allowed: Set<string>): boolean {
  return Object.keys(obj).some((key) => !allowed.has(key))
}

function sanitizePersistedState(
  raw: unknown,
): { state: EmrDemoPersistedState; hadLegacyFields: boolean } | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const record = raw as Record<string, unknown>
  if (record.version !== 1) return null

  let hadLegacyFields = false

  // 严格白名单反序列化：绝不信任或恢复落盘的自由文本字段；发现旧版多余字段时标记写回清理。
  const issues: Record<string, EmrDemoPersistedIssueState> = {}
  const rawIssues = record.issues
  if (rawIssues && typeof rawIssues === 'object' && !Array.isArray(rawIssues)) {
    for (const [ruleId, entry] of Object.entries(rawIssues as Record<string, unknown>)) {
      if (!ruleId.trim() || !entry || typeof entry !== 'object' || Array.isArray(entry)) {
        hadLegacyFields = true
        continue
      }
      const item = entry as Record<string, unknown>
      if (hasExtraKeys(item, ALLOWED_ISSUE_PERSIST_KEYS)) {
        hadLegacyFields = true
      }
      const status = String(item.status || 'open') as EmrDemoIssueStatus
      if (!VALID_STATUSES.has(status)) {
        hadLegacyFields = true
        continue
      }
      const timeline = Array.isArray(item.timeline)
        ? item.timeline
            .filter((ev): ev is Record<string, unknown> => {
              const validObj = Boolean(ev && typeof ev === 'object' && !Array.isArray(ev))
              if (!validObj) hadLegacyFields = true
              return validObj
            })
            .map((ev) => {
              if (hasExtraKeys(ev, ALLOWED_TIMELINE_PERSIST_KEYS)) {
                hadLegacyFields = true
              }
              const action = String(ev.action || '') as EmrDemoTimelineAction
              return {
                id: String(ev.id || '').trim(),
                actor: (ev.actor === 'qc_reviewer' ? 'qc_reviewer' : 'doctor') as EmrDemoTimelineActor,
                action,
                createdAt: String(ev.createdAt || ''),
              }
            })
            .filter((ev) => {
              const keep = Boolean(ev.id) && VALID_TIMELINE_ACTIONS.has(ev.action)
              if (!keep) hadLegacyFields = true
              return keep
            })
        : []
      issues[ruleId] = {
        status,
        timeline,
      }
    }
  }

  const notifications: EmrDemoPersistedNotification[] = []
  if (Array.isArray(record.notifications)) {
    for (const entry of record.notifications) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
        hadLegacyFields = true
        continue
      }
      const item = entry as Record<string, unknown>
      if (hasExtraKeys(item, ALLOWED_NOTIFICATION_PERSIST_KEYS)) {
        hadLegacyFields = true
      }
      const kind = String(item.kind || '')
      if (!VALID_NOTIFICATION_KINDS.has(kind)) {
        hadLegacyFields = true
        continue
      }
      const id = String(item.id || '').trim()
      if (!id) {
        hadLegacyFields = true
        continue
      }
      notifications.push({
        id,
        kind: kind as EmrDemoNotificationKind,
        ...(typeof item.ruleId === 'string' && item.ruleId.trim()
          ? { ruleId: item.ruleId.trim() }
          : {}),
        createdAt: String(item.createdAt || ''),
        read: Boolean(item.read),
      })
    }
  }

  return {
    hadLegacyFields,
    state: {
      version: 1,
      updatedAt: typeof record.updatedAt === 'string' ? record.updatedAt : new Date().toISOString(),
      issues,
      notifications,
    },
  }
}

function pruneOldEntries(storage: Storage, currentKey: string) {
  try {
    const entries: Array<{ key: string; updatedAt: string }> = []
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index)
      if (!key || !key.startsWith(EMR_DEMO_STORAGE_PREFIX)) continue
      let updatedAt = ''
      try {
        const parsed = JSON.parse(storage.getItem(key) || 'null') as { updatedAt?: string } | null
        updatedAt = typeof parsed?.updatedAt === 'string' ? parsed.updatedAt : ''
      } catch {
        updatedAt = ''
      }
      entries.push({ key, updatedAt })
    }
    if (entries.length <= EMR_DEMO_MAX_PERSISTED_RECORDS) return
    entries.sort((left, right) => left.updatedAt.localeCompare(right.updatedAt))
    let excess = entries.length - EMR_DEMO_MAX_PERSISTED_RECORDS
    for (const entry of entries) {
      if (excess <= 0) break
      if (entry.key === currentKey) continue
      storage.removeItem(entry.key)
      excess -= 1
    }
  } catch {
    // 忽略受限环境配额或遍历异常，保证主流程不中断。
  }
}

export function useEmrDemoStore(options: UseEmrDemoStoreOptions) {
  const storage = options.storage === undefined ? defaultStorage() : options.storage
  const nowFn = options.now || (() => new Date())
  let eventCounter = 0

  const issueStateMap = ref<Record<string, EmrDemoIssueRecordState>>({})
  const notifications = ref<EmrDemoNotification[]>([])

  const nonCompliantItems = computed(() => {
    const list = toValue(options.items) || []
    return list.filter((item) => item.status === 'non_compliant')
  })

  const storageKey = computed(() =>
    buildEmrDemoStorageKey(toValue(options.jobId), toValue(options.authorizedRecordRef)),
  )

  function nextId(prefix: string): string {
    eventCounter += 1
    return `${prefix}-${nowFn().getTime()}-${eventCounter}`
  }

  function buildInitialNotifications(count: number, firstRuleId?: string): EmrDemoNotification[] {
    const timestamp = nowFn().toISOString()
    if (count > 0) {
      return [
        {
          id: 'ntf-init-qc-issues',
          kind: 'qc_result',
          ...(firstRuleId ? { ruleId: firstRuleId } : {}),
          title: `病历质控完成：检出 ${count} 项待核查问题`,
          body: '请在归档前核对对应病历原文，完成整改说明或发起申诉。',
          createdAt: timestamp,
          read: false,
        },
      ]
    }
    return []
  }

  function buildPersistedPayload(): EmrDemoPersistedState {
    // 严格按字段白名单落盘：仅持久化状态、动作类型、时间戳与已读标记，绝不写入任何手填申诉/整改自由文本。
    const persistedIssues: Record<string, EmrDemoPersistedIssueState> = {}
    for (const [ruleId, entry] of Object.entries(issueStateMap.value)) {
      persistedIssues[ruleId] = {
        status: entry.status,
        timeline: (entry.timeline || []).map((ev) => ({
          id: ev.id,
          actor: ev.actor,
          action: ev.action,
          createdAt: ev.createdAt,
        })),
      }
    }
    const persistedNotifications: EmrDemoPersistedNotification[] = notifications.value.map((n) => ({
      id: n.id,
      kind: n.kind,
      ...(n.ruleId ? { ruleId: n.ruleId } : {}),
      createdAt: n.createdAt,
      read: n.read,
    }))
    return {
      version: 1,
      updatedAt: nowFn().toISOString(),
      issues: persistedIssues,
      notifications: persistedNotifications,
    }
  }

  function persistCurrentState() {
    const key = storageKey.value
    if (!key || !storage) return
    const payload = buildPersistedPayload()
    try {
      storage.setItem(key, JSON.stringify(payload))
      pruneOldEntries(storage, key)
    } catch {
      // 隐私模式或配额不足时静默降级为内存态。
    }
  }

  function hydrateState() {
    const items = nonCompliantItems.value
    const itemByRuleId = new Map(items.map((item) => [item.rule_id, item]))
    const key = storageKey.value
    if (key && storage) {
      try {
        const raw = storage.getItem(key)
        if (raw) {
          const sanitized = sanitizePersistedState(JSON.parse(raw))
          if (sanitized) {
            const { state: parsed, hadLegacyFields } = sanitized
            const restoredIssues: Record<string, EmrDemoIssueRecordState> = {}
            for (const [ruleId, entry] of Object.entries(parsed.issues)) {
              restoredIssues[ruleId] = {
                status: entry.status,
                timeline: entry.timeline.map((ev) => ({
                  ...ev,
                  detail: CONTROLLED_TIMELINE_DETAIL[ev.action],
                })),
              }
            }
            issueStateMap.value = restoredIssues
            notifications.value = parsed.notifications.map((n) => {
              const copy = buildControlledNotificationCopy(
                n.kind,
                n.ruleId ? itemByRuleId.get(n.ruleId) : undefined,
                items.length,
              )
              return {
                id: n.id,
                kind: n.kind,
                ...(n.ruleId ? { ruleId: n.ruleId } : {}),
                title: copy.title,
                body: copy.body,
                createdAt: n.createdAt,
                read: n.read,
              }
            })
            if (hadLegacyFields) {
              // 检测到旧版自由文本字段时，立即用白名单过滤后的安全结构写回原键，清除残留自由文本。
              try {
                storage.setItem(key, JSON.stringify(parsed))
              } catch {
                // ignore quota/privacy errors
              }
            }
            return
          }
          storage.removeItem(key)
        }
      } catch {
        try {
          storage.removeItem(key)
        } catch {
          // ignore
        }
      }
    }
    issueStateMap.value = {}
    notifications.value = buildInitialNotifications(items.length, items[0]?.rule_id)
  }

  watch(
    [
      () => String(toValue(options.jobId) || '').trim(),
      () => String(toValue(options.authorizedRecordRef) || '').trim(),
      () => nonCompliantItems.value.map((item) => item.rule_id).join('|'),
    ],
    () => {
      hydrateState()
    },
    { immediate: true, flush: 'sync' },
  )

  const issues = computed<EmrDemoIssueView[]>(() =>
    nonCompliantItems.value.map((item) => {
      const saved = issueStateMap.value[item.rule_id] || emptyIssueState()
      return {
        ruleId: item.rule_id,
        title: displayQcRuleName(item.rule_name, item.rule_id),
        sourceDocument: String(item.source_document || '').trim() || '综合病历',
        conclusion:
          String(item.conclusion || item.detail || '').trim() || '请核对对应病历文书内容',
        suggestion: String(item.suggestion || '').trim(),
        isDischargeMedicationRule: isEmrDemoDischargeRule(item),
        evidences: displayEvidenceForEmrDemo(item),
        rawItem: item,
        status: saved.status,
        appealReason: saved.appealReason || '',
        appealReviewComment: saved.appealReviewComment || '',
        rectifyNote: saved.rectifyNote || '',
        timeline: saved.timeline || [],
      }
    }),
  )

  const metrics = computed<EmrDemoMetrics>(() => {
    let openCount = 0
    let appealingCount = 0
    let closedCount = 0
    for (const issue of issues.value) {
      if (issue.status === 'open' || issue.status === 'appeal_rejected') openCount += 1
      else if (issue.status === 'appealing') appealingCount += 1
      else if (issue.status === 'rectified' || issue.status === 'appeal_approved') closedCount += 1
    }
    const unreadCount = notifications.value.filter((item) => !item.read).length
    return {
      totalIssues: issues.value.length,
      openCount,
      appealingCount,
      closedCount,
      unreadCount,
      attentionCount: openCount + unreadCount,
    }
  })

  function ensureMutableIssueState(ruleId: string): EmrDemoIssueRecordState {
    const existing = issueStateMap.value[ruleId]
    if (existing) return existing
    const created = emptyIssueState()
    issueStateMap.value = {
      ...issueStateMap.value,
      [ruleId]: created,
    }
    return created
  }

  function updateIssueState(
    ruleId: string,
    updater: (current: EmrDemoIssueRecordState) => EmrDemoIssueRecordState,
  ) {
    const current = ensureMutableIssueState(ruleId)
    issueStateMap.value = {
      ...issueStateMap.value,
      [ruleId]: updater({
        ...current,
        timeline: [...current.timeline],
      }),
    }
    persistCurrentState()
  }

  function pushNotification(
    input: Omit<EmrDemoNotification, 'id' | 'createdAt' | 'read'>,
  ): EmrDemoToastPayload {
    const id = nextId('ntf')
    const createdAt = nowFn().toISOString()
    const record: EmrDemoNotification = {
      id,
      createdAt,
      read: false,
      ...input,
    }
    notifications.value = [record, ...notifications.value]
    persistCurrentState()
    return {
      id,
      kind: record.kind,
      title: record.title,
      body: record.body,
      ruleId: record.ruleId,
    }
  }

  function findIssue(ruleId?: string): EmrDemoIssueView | undefined {
    if (!ruleId) return undefined
    return issues.value.find((item) => item.ruleId === ruleId)
  }

  function submitAppeal(ruleId: string, rawReason: string): EmrDemoActionResult {
    const issue = findIssue(ruleId)
    if (!issue) return { ok: false, message: '未找到对应质控问题' }
    const reason = String(rawReason || '').trim()
    if (reason.length < 4) {
      return { ok: false, message: '请填写至少 4 个字的申诉理由' }
    }
    const clippedReason = reason.slice(0, 500)
    updateIssueState(ruleId, (current) => ({
      ...current,
      status: 'appealing',
      appealReason: clippedReason,
      appealReviewComment: '',
      timeline: [
        {
          id: nextId('ev'),
          actor: 'doctor',
          action: 'appeal_submit',
          detail: clippedReason,
          createdAt: nowFn().toISOString(),
        },
        ...current.timeline,
      ],
    }))
    return { ok: true, ruleId }
  }

  function submitRectification(ruleId: string, rawNote?: string): EmrDemoActionResult {
    const issue = findIssue(ruleId)
    if (!issue) return { ok: false, message: '未找到对应质控问题' }
    const note = (String(rawNote || '').trim() || EMR_DEMO_DEFAULT_RECTIFY_NOTE).slice(0, 500)
    updateIssueState(ruleId, (current) => ({
      ...current,
      status: 'rectified',
      rectifyNote: note,
      timeline: [
        {
          id: nextId('ev'),
          actor: 'doctor',
          action: 'rectify_submit',
          detail: note,
          createdAt: nowFn().toISOString(),
        },
        ...current.timeline,
      ],
    }))
    return { ok: true, ruleId }
  }

  function withdrawAction(ruleId: string): EmrDemoActionResult {
    const issue = findIssue(ruleId)
    if (!issue) return { ok: false, message: '未找到对应质控问题' }
    updateIssueState(ruleId, (current) => ({
      ...current,
      status: 'open',
      timeline: [
        {
          id: nextId('ev'),
          actor: 'doctor',
          action: 'withdraw',
          detail: '已撤回处理，问题恢复为待处理状态',
          createdAt: nowFn().toISOString(),
        },
        ...current.timeline,
      ],
    }))
    return { ok: true, ruleId }
  }

  function simulateQcApprove(ruleId?: string, rawComment?: string): EmrDemoActionResult {
    const target =
      (ruleId ? findIssue(ruleId) : undefined) ||
      issues.value.find((item) => item.status === 'appealing')
    if (!target || target.status !== 'appealing') {
      return { ok: false, message: '当前没有待审批的申诉，请先对某条问题发起申诉' }
    }
    const comment = (
      String(rawComment || '').trim() ||
      '核实临床实际情况与病历记录相符，同意本次申诉并闭环。'
    ).slice(0, 500)
    updateIssueState(target.ruleId, (current) => ({
      ...current,
      status: 'appeal_approved',
      appealReviewComment: comment,
      timeline: [
        {
          id: nextId('ev'),
          actor: 'qc_reviewer',
          action: 'appeal_approve',
          detail: comment,
          createdAt: nowFn().toISOString(),
        },
        ...current.timeline,
      ],
    }))
    const toast = pushNotification({
      kind: 'appeal_approved',
      ruleId: target.ruleId,
      title: `申诉已通过：${target.title}`,
      body: comment,
    })
    return { ok: true, ruleId: target.ruleId, toast }
  }

  function simulateQcReject(ruleId?: string, rawComment?: string): EmrDemoActionResult {
    const allowedRejectStatuses = new Set<EmrDemoIssueStatus>(['appealing', 'open'])
    const target = ruleId
      ? findIssue(ruleId)
      : issues.value.find((item) => item.status === 'appealing') ||
        issues.value.find((item) => item.status === 'open')
    if (!target || !allowedRejectStatuses.has(target.status)) {
      return { ok: false, message: '当前没有可模拟驳回的申诉或待处理问题' }
    }
    const comment = (
      String(rawComment || '').trim() ||
      '经核查病历与客观诊疗记录仍存在不一致，请据实补充修订后重新确认。'
    ).slice(0, 500)
    updateIssueState(target.ruleId, (current) => ({
      ...current,
      status: 'appeal_rejected',
      appealReviewComment: comment,
      timeline: [
        {
          id: nextId('ev'),
          actor: 'qc_reviewer',
          action: 'appeal_reject',
          detail: comment,
          createdAt: nowFn().toISOString(),
        },
        ...current.timeline,
      ],
    }))
    const toast = pushNotification({
      kind: 'appeal_rejected',
      ruleId: target.ruleId,
      title: `申诉已驳回：${target.title}`,
      body: comment,
    })
    return { ok: true, ruleId: target.ruleId, toast }
  }

  function simulateQcUrge(ruleId?: string, rawContent?: string): EmrDemoActionResult {
    const target =
      (ruleId ? findIssue(ruleId) : undefined) ||
      issues.value.find((item) => item.status === 'open' || item.status === 'appeal_rejected') ||
      issues.value[0]
    const title = target ? `质控催办：${target.sourceDocument}` : '质控复核提醒'
    const body = (
      String(rawContent || '').trim() ||
      (target
        ? `病历即将进入终末归档，请尽快核对「${target.title}」并完成整改或申诉说明。`
        : '病历即将进入终末归档，请确认全部质控项均已完成核查。')
    ).slice(0, 500)
    const toast = pushNotification({
      kind: 'urge',
      ...(target ? { ruleId: target.ruleId } : {}),
      title,
      body,
    })
    return { ok: true, ruleId: target?.ruleId, toast }
  }

  function markNotificationRead(notificationId: string) {
    let changed = false
    notifications.value = notifications.value.map((item) => {
      if (item.id === notificationId && !item.read) {
        changed = true
        return { ...item, read: true }
      }
      return item
    })
    if (changed) persistCurrentState()
  }

  function markAllNotificationsRead() {
    if (!notifications.value.some((item) => !item.read)) return
    notifications.value = notifications.value.map((item) => ({ ...item, read: true }))
    persistCurrentState()
  }

  function resetDemoState() {
    const key = storageKey.value
    if (key && storage) {
      try {
        storage.removeItem(key)
      } catch {
        // ignore
      }
    }
    const items = nonCompliantItems.value
    issueStateMap.value = {}
    notifications.value = buildInitialNotifications(items.length, items[0]?.rule_id)
  }

  return {
    storageKey,
    issues,
    metrics,
    notifications,
    submitAppeal,
    submitRectification,
    withdrawAction,
    simulateQcApprove,
    simulateQcReject,
    simulateQcUrge,
    markNotificationRead,
    markAllNotificationsRead,
    resetDemoState,
  }
}
