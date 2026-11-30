import {
  recommendationEvidenceForSingleRecord,
  type SingleRecordQcEvidence,
  type SingleRecordQcResultItem,
} from '../single-record-result-model'
import { isDischarge080102Rule } from '../dischargePrescriptionDisplay'

export type EmrDemoIssueStatus =
  | 'open'
  | 'appealing'
  | 'appeal_approved'
  | 'appeal_rejected'
  | 'rectified'

export type EmrDemoIssueFilter = 'all' | 'open' | 'appealing' | 'closed'

export type EmrDemoTabKey = 'issues' | 'progress' | 'notifications'

export type EmrDemoTimelineActor = 'doctor' | 'qc_reviewer'

export type EmrDemoTimelineAction =
  | 'appeal_submit'
  | 'appeal_approve'
  | 'appeal_reject'
  | 'rectify_submit'
  | 'withdraw'

export interface EmrDemoTimelineEvent {
  id: string
  actor: EmrDemoTimelineActor
  action: EmrDemoTimelineAction
  detail: string
  createdAt: string
}

export interface EmrDemoIssueRecordState {
  status: EmrDemoIssueStatus
  appealReason?: string
  appealReviewComment?: string
  rectifyNote?: string
  timeline: EmrDemoTimelineEvent[]
}

export type EmrDemoNotificationKind =
  | 'qc_result'
  | 'appeal_rejected'
  | 'appeal_approved'
  | 'urge'

export interface EmrDemoNotification {
  id: string
  kind: EmrDemoNotificationKind
  ruleId?: string
  title: string
  body: string
  createdAt: string
  read: boolean
}

export interface EmrDemoPersistedTimelineEvent {
  id: string
  actor: EmrDemoTimelineActor
  action: EmrDemoTimelineAction
  createdAt: string
}

export interface EmrDemoPersistedIssueState {
  status: EmrDemoIssueStatus
  timeline: EmrDemoPersistedTimelineEvent[]
}

export interface EmrDemoPersistedNotification {
  id: string
  kind: EmrDemoNotificationKind
  ruleId?: string
  createdAt: string
  read: boolean
}

export interface EmrDemoPersistedState {
  version: 1
  updatedAt: string
  issues: Record<string, EmrDemoPersistedIssueState>
  notifications: EmrDemoPersistedNotification[]
}

export interface EmrDemoIssueView {
  ruleId: string
  title: string
  sourceDocument: string
  conclusion: string
  suggestion: string
  isDischargeMedicationRule: boolean
  evidences: SingleRecordQcEvidence[]
  rawItem: SingleRecordQcResultItem
  status: EmrDemoIssueStatus
  appealReason: string
  appealReviewComment: string
  rectifyNote: string
  timeline: EmrDemoTimelineEvent[]
}

export interface EmrDemoMetrics {
  totalIssues: number
  openCount: number
  appealingCount: number
  closedCount: number
  unreadCount: number
  attentionCount: number
}

export interface EmrDemoToastPayload {
  id: string
  kind: EmrDemoNotificationKind
  title: string
  body: string
  ruleId?: string
}

export interface EmrDemoActionResult {
  ok: boolean
  message?: string
  ruleId?: string
  toast?: EmrDemoToastPayload
}

const EXAM_LAB_COURSE_EVIDENCE_TYPES = new Set([
  'first_course_record',
  'daily_course_record',
  'senior_course_record',
  'rescue_record',
])

const EXAM_LAB_RULE_IDS = new Set([
  'LX0609-06-01-04',
  'LX0609-06-01-05',
  'LX0609-06-03-03',
  'LX0609-06-03-04',
])

export function displayEvidenceForEmrDemo(
  item: Pick<SingleRecordQcResultItem, 'rule_id' | 'status' | 'customer_display_facts' | 'evidence'>,
): SingleRecordQcEvidence[] {
  const evidence = recommendationEvidenceForSingleRecord(item)
  if (item.status !== 'non_compliant' || !EXAM_LAB_RULE_IDS.has(item.rule_id)) {
    return evidence
  }
  return evidence.filter((entry) => !EXAM_LAB_COURSE_EVIDENCE_TYPES.has(entry.source_type || ''))
}

export function isEmrDemoDischargeRule(item: Pick<SingleRecordQcResultItem, 'rule_id'>): boolean {
  return isDischarge080102Rule(item.rule_id)
}

export const EMR_DEMO_QUICK_APPEAL_REASONS = [
  '患者院外自备药，未在院内开具',
  '临床病情特殊，已与上级医师沟通确认',
  '病历文书口径理解存在差异，请复核',
] as const

export const EMR_DEMO_DEFAULT_RECTIFY_NOTE = '已在病历文书中核对并补充修订相关记录。'
