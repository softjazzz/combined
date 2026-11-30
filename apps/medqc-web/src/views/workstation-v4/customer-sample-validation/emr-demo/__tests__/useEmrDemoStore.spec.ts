import { describe, expect, it } from 'vitest'
import { ref } from 'vue'
import type { SingleRecordQcResultItem } from '../../single-record-result-model'
import {
  EMR_DEMO_MAX_PERSISTED_RECORDS,
  EMR_DEMO_STORAGE_PREFIX,
  buildEmrDemoStorageKey,
  useEmrDemoStore,
} from '../useEmrDemoStore'

function createMemoryStorage(): Storage {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    clear() {
      map.clear()
    },
    getItem(key: string) {
      return map.has(key) ? map.get(key)! : null
    },
    key(index: number) {
      return Array.from(map.keys())[index] ?? null
    },
    removeItem(key: string) {
      map.delete(key)
    },
    setItem(key: string, value: string) {
      map.set(key, value)
    },
  }
}

function makeItem(overrides: Partial<SingleRecordQcResultItem> = {}): SingleRecordQcResultItem {
  return {
    rule_id: 'LX0609-08-01-02',
    rule_name: '出院带药与处方一致性',
    source_document: '出院记录',
    status: 'non_compliant',
    conclusion: '出院记录与出院带药处方规格不一致',
    suggestion: '请核对实际发药规格',
    evidence: [
      {
        source_ref: 'src_0123456789abcdef01234567',
        source_type: 'discharge_record',
        source_label: '出院记录',
      },
    ],
    ...overrides,
  }
}

describe('useEmrDemoStore', () => {
  const validRecordRef = 'rec_0123456789abcdef01234567'

  it('filters to non_compliant items only and initializes one unread qc_result notification', () => {
    const storage = createMemoryStorage()
    const store = useEmrDemoStore({
      jobId: 'job-1',
      authorizedRecordRef: validRecordRef,
      items: [
        makeItem({ rule_id: 'LX0609-08-01-02', status: 'non_compliant' }),
        makeItem({ rule_id: 'LX0609-01-01-01', status: 'compliant' }),
        makeItem({ rule_id: 'LX0609-02-01-01', status: 'technical_error' }),
        makeItem({ rule_id: 'LX0609-02-01-02', status: 'data_gap' }),
      ],
      storage,
    })

    expect(store.issues.value.map((i) => i.ruleId)).toEqual(['LX0609-08-01-02'])
    expect(store.metrics.value).toEqual({
      totalIssues: 1,
      openCount: 1,
      appealingCount: 0,
      closedCount: 0,
      unreadCount: 1,
      attentionCount: 2,
    })
    expect(store.notifications.value).toHaveLength(1)
    expect(store.notifications.value[0].kind).toBe('qc_result')
  })

  it('supports full appeal -> reject -> re-appeal -> approve, rectify, withdraw, and reset lifecycle', () => {
    const storage = createMemoryStorage()
    const store = useEmrDemoStore({
      jobId: 'job-2',
      authorizedRecordRef: validRecordRef,
      items: [
        makeItem({ rule_id: 'LX0609-08-01-02' }),
        makeItem({ rule_id: 'LX0609-02-01-03', rule_name: '过敏史记录完整', source_document: '入院记录' }),
      ],
      storage,
    })

    // 申诉理由过短被拒绝
    expect(store.submitAppeal('LX0609-08-01-02', '太短').ok).toBe(false)

    // 正常发起申诉
    expect(store.submitAppeal('LX0609-08-01-02', '患者院外自备药，未在院内开具').ok).toBe(true)
    expect(store.issues.value[0].status).toBe('appealing')
    expect(store.metrics.value.appealingCount).toBe(1)

    // 模拟质控端驳回申诉 -> 计回待处理 + 产生未读驳回通知
    const rejectResult = store.simulateQcReject()
    expect(rejectResult.ok).toBe(true)
    expect(rejectResult.toast?.kind).toBe('appeal_rejected')
    expect(store.issues.value[0].status).toBe('appeal_rejected')
    expect(store.metrics.value.openCount).toBe(2)
    expect(store.notifications.value[0].kind).toBe('appeal_rejected')
    expect(store.notifications.value[0].read).toBe(false)

    // 再次申诉并模拟质控端审批通过
    expect(store.submitAppeal('LX0609-08-01-02', '已补充院外自备药说明并经上级医师签字').ok).toBe(true)
    const approveResult = store.simulateQcApprove()
    expect(approveResult.ok).toBe(true)
    expect(approveResult.toast?.kind).toBe('appeal_approved')
    expect(store.issues.value[0].status).toBe('appeal_approved')

    // 第二条标记已整改 -> 撤回 -> 再重置
    expect(store.submitRectification('LX0609-02-01-03', '已在入院记录补录青霉素过敏史').ok).toBe(true)
    expect(store.issues.value[1].status).toBe('rectified')
    expect(store.metrics.value.closedCount).toBe(2)

    expect(store.withdrawAction('LX0609-02-01-03').ok).toBe(true)
    expect(store.issues.value[1].status).toBe('open')

    store.markAllNotificationsRead()
    expect(store.metrics.value.unreadCount).toBe(0)

    store.resetDemoState()
    expect(store.issues.value.every((i) => i.status === 'open')).toBe(true)
    expect(store.notifications.value).toHaveLength(1)
  })

  it('persists strictly by allowlisted controlled fields without writing any free-text appeal/rectify input or PHI to localStorage', () => {
    expect(buildEmrDemoStorageKey('job-1', 'ZY20260418001')).toBeNull()
    expect(buildEmrDemoStorageKey('', validRecordRef)).toBeNull()
    expect(buildEmrDemoStorageKey('job-1', validRecordRef)).toBe(
      `${EMR_DEMO_STORAGE_PREFIX}job-1:${validRecordRef}`,
    )

    const appealMarker = 'SYNTH_APPEAL_FREE_TEXT_MARKER_991'
    const rectifyMarker = 'SYNTH_RECTIFY_FREE_TEXT_MARKER_882'
    const storage = createMemoryStorage()
    const storeA = useEmrDemoStore({
      jobId: 'job-persist',
      authorizedRecordRef: validRecordRef,
      items: [
        makeItem({ rule_id: 'LX0609-08-01-02' }),
        makeItem({ rule_id: 'LX0609-02-01-03', rule_name: '过敏史记录完整', source_document: '入院记录' }),
      ],
      storage,
    })
    storeA.submitAppeal('LX0609-08-01-02', appealMarker)
    storeA.submitRectification('LX0609-02-01-03', rectifyMarker)

    // 当前会话内存仍保留手填文本供即时展示
    expect(storeA.issues.value[0].appealReason).toBe(appealMarker)
    expect(storeA.issues.value[1].rectifyNote).toBe(rectifyMarker)

    // localStorage 仅允许落盘受控字段，绝不得包含手填自由文本或患者标识
    const raw = storage.getItem(`${EMR_DEMO_STORAGE_PREFIX}job-persist:${validRecordRef}`)
    expect(raw).toBeTruthy()
    expect(raw).not.toContain(appealMarker)
    expect(raw).not.toContain(rectifyMarker)
    expect(raw).not.toContain('appealReason')
    expect(raw).not.toContain('rectifyNote')
    expect(raw).not.toContain('appealReviewComment')
    expect(raw).not.toContain('"detail"')
    expect(raw).not.toContain('"title"')
    expect(raw).not.toContain('"body"')
    expect(raw).not.toContain('patientName')
    expect(raw).not.toContain('visitId')

    // 同 jobId + recordRef 恢复受控状态与固定动作描述
    const storeRehydrated = useEmrDemoStore({
      jobId: 'job-persist',
      authorizedRecordRef: validRecordRef,
      items: [
        makeItem({ rule_id: 'LX0609-08-01-02' }),
        makeItem({ rule_id: 'LX0609-02-01-03', rule_name: '过敏史记录完整', source_document: '入院记录' }),
      ],
      storage,
    })
    expect(storeRehydrated.issues.value[0].status).toBe('appealing')
    expect(storeRehydrated.issues.value[0].appealReason).toBe('')
    expect(storeRehydrated.issues.value[0].timeline[0].action).toBe('appeal_submit')
    expect(storeRehydrated.issues.value[0].timeline[0].detail).not.toContain(appealMarker)
    expect(storeRehydrated.issues.value[1].status).toBe('rectified')

    // 切换不同 jobId 后完全隔离
    const jobIdRef = ref('job-persist')
    const switchedStore = useEmrDemoStore({
      jobId: jobIdRef,
      authorizedRecordRef: validRecordRef,
      items: [makeItem()],
      storage,
    })
    expect(switchedStore.issues.value[0].status).toBe('appealing')
    jobIdRef.value = 'job-next'
    expect(switchedStore.issues.value[0].status).toBe('open')
  })

  it('does not reopen rectified or appeal_approved issues when simulateQcReject is triggered', () => {
    const storage = createMemoryStorage()
    const store = useEmrDemoStore({
      jobId: 'job-closed-guard',
      authorizedRecordRef: validRecordRef,
      items: [makeItem({ rule_id: 'LX0609-08-01-02' })],
      storage,
    })

    // 唯一问题已标记整改
    expect(store.submitRectification('LX0609-08-01-02', '已完成修改').ok).toBe(true)
    const notifCountBefore = store.notifications.value.length

    const rejectRectified = store.simulateQcReject()
    expect(rejectRectified.ok).toBe(false)
    expect(store.issues.value[0].status).toBe('rectified')
    expect(store.notifications.value).toHaveLength(notifCountBefore)

    // 指定已闭环 ruleId 同样拒绝
    expect(store.simulateQcReject('LX0609-08-01-02').ok).toBe(false)
    expect(store.issues.value[0].status).toBe('rectified')

    // 撤回 -> 申诉 -> 通过 -> 再次点击驳回也必须拒绝并保留申诉通过态
    store.withdrawAction('LX0609-08-01-02')
    store.submitAppeal('LX0609-08-01-02', '临床确有特殊情况说明')
    expect(store.simulateQcApprove().ok).toBe(true)
    expect(store.issues.value[0].status).toBe('appeal_approved')

    const rejectApproved = store.simulateQcReject()
    expect(rejectApproved.ok).toBe(false)
    expect(store.issues.value[0].status).toBe('appeal_approved')
  })

  it('scrubs legacy free-text fields from localStorage on hydration while keeping status and timeline', () => {
    const storage = createMemoryStorage()
    const key = `${EMR_DEMO_STORAGE_PREFIX}job-legacy:${validRecordRef}`
    const legacyAppealText = 'LEGACY_FREE_TEXT_PATIENT_HINT_777'
    const legacyNotifBody = 'LEGACY_NOTIF_BODY_888'
    storage.setItem(
      key,
      JSON.stringify({
        version: 1,
        updatedAt: '2026-11-29T10:00:00.000Z',
        issues: {
          'LX0609-08-01-02': {
            status: 'appealing',
            appealReason: legacyAppealText,
            rectifyNote: 'LEGACY_RECTIFY_NOTE',
            timeline: [
              {
                id: 'ev-legacy-1',
                actor: 'doctor',
                action: 'appeal_submit',
                detail: legacyAppealText,
                createdAt: '2026-11-29T10:00:00.000Z',
              },
            ],
          },
        },
        notifications: [
          {
            id: 'ntf-legacy-1',
            kind: 'appeal_rejected',
            ruleId: 'LX0609-08-01-02',
            title: 'LEGACY_TITLE',
            body: legacyNotifBody,
            createdAt: '2026-11-29T10:01:00.000Z',
            read: false,
          },
        ],
      }),
    )

    const store = useEmrDemoStore({
      jobId: 'job-legacy',
      authorizedRecordRef: validRecordRef,
      items: [makeItem({ rule_id: 'LX0609-08-01-02' })],
      storage,
    })

    // 状态与受控时间线完整保留
    expect(store.issues.value[0].status).toBe('appealing')
    expect(store.issues.value[0].timeline).toHaveLength(1)
    expect(store.issues.value[0].timeline[0].action).toBe('appeal_submit')
    expect(store.notifications.value).toHaveLength(1)
    expect(store.notifications.value[0].kind).toBe('appeal_rejected')

    // 原 localStorage 项已被白名单结构覆盖写回，不再残留旧自由文本
    const rewritten = storage.getItem(key)
    expect(rewritten).toBeTruthy()
    expect(rewritten).not.toContain(legacyAppealText)
    expect(rewritten).not.toContain(legacyNotifBody)
    expect(rewritten).not.toContain('appealReason')
    expect(rewritten).not.toContain('rectifyNote')
    expect(rewritten).not.toContain('"detail"')
    expect(rewritten).not.toContain('"title"')
    expect(rewritten).not.toContain('"body"')
  })

  it('falls back cleanly to memory when storage throws and prunes beyond 30 entries', () => {
    const brokenStorage = {
      get length() {
        return 0
      },
      clear() {},
      getItem() {
        throw new Error('denied')
      },
      key() {
        return null
      },
      removeItem() {
        throw new Error('denied')
      },
      setItem() {
        throw new Error('quota exceeded')
      },
    } as Storage

    const memStore = useEmrDemoStore({
      jobId: 'job-broken',
      authorizedRecordRef: validRecordRef,
      items: [makeItem()],
      storage: brokenStorage,
    })
    expect(memStore.submitRectification('LX0609-08-01-02', '内存态正常流转').ok).toBe(true)
    expect(memStore.issues.value[0].status).toBe('rectified')

    // 预填 30 条旧记录，再写入 1 条，总数应保持 <= 30 且保留最新一条
    const storage = createMemoryStorage()
    for (let i = 0; i < EMR_DEMO_MAX_PERSISTED_RECORDS; i += 1) {
      const hex = i.toString(16).padStart(24, '0')
      storage.setItem(
        `${EMR_DEMO_STORAGE_PREFIX}old-job-${i}:rec_${hex}`,
        JSON.stringify({
          version: 1,
          updatedAt: `2026-01-${String((i % 28) + 1).padStart(2, '0')}T00:00:00.000Z`,
          issues: {},
          notifications: [],
        }),
      )
    }
    const freshStore = useEmrDemoStore({
      jobId: 'new-job',
      authorizedRecordRef: validRecordRef,
      items: [makeItem()],
      storage,
      now: () => new Date('2026-11-30T12:00:00.000Z'),
    })
    freshStore.submitRectification('LX0609-08-01-02')
    expect(storage.length).toBeLessThanOrEqual(EMR_DEMO_MAX_PERSISTED_RECORDS)
    expect(storage.getItem(`${EMR_DEMO_STORAGE_PREFIX}new-job:${validRecordRef}`)).toBeTruthy()
  })
})
