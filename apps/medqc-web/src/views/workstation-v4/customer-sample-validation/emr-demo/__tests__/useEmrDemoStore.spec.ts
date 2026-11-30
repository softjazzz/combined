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

  it('persists strictly by jobId + authorizedRecordRef without falling back to visitId or storing PHI', () => {
    expect(buildEmrDemoStorageKey('job-1', 'ZY20260418001')).toBeNull()
    expect(buildEmrDemoStorageKey('', validRecordRef)).toBeNull()
    expect(buildEmrDemoStorageKey('job-1', validRecordRef)).toBe(
      `${EMR_DEMO_STORAGE_PREFIX}job-1:${validRecordRef}`,
    )

    const storage = createMemoryStorage()
    const storeA = useEmrDemoStore({
      jobId: 'job-persist',
      authorizedRecordRef: validRecordRef,
      items: [makeItem()],
      storage,
    })
    storeA.submitAppeal('LX0609-08-01-02', '临床特殊情况说明')

    const raw = storage.getItem(`${EMR_DEMO_STORAGE_PREFIX}job-persist:${validRecordRef}`)
    expect(raw).toBeTruthy()
    expect(raw).not.toContain('patientName')
    expect(raw).not.toContain('visitId')

    // 同 jobId + recordRef 恢复持久化状态
    const storeRehydrated = useEmrDemoStore({
      jobId: 'job-persist',
      authorizedRecordRef: validRecordRef,
      items: [makeItem()],
      storage,
    })
    expect(storeRehydrated.issues.value[0].status).toBe('appealing')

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
