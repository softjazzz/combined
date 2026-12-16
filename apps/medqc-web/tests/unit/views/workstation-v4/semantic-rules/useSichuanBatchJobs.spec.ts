import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import type {
  SichuanBatchJob,
  SichuanBatchJobDebugSnapshot,
} from '@/views/workstation-v4/semantic-rules/types'

const {
  cancelSichuanWorkspaceBatchJobMock,
  exportSichuanWorkspaceBatchJobMock,
  getSichuanWorkspaceBatchJobMock,
  getSichuanWorkspaceBatchJobDebugSnapshotMock,
  listSichuanWorkspaceBatchJobsMock,
  messageErrorMock,
  messageInfoMock,
  messageSuccessMock,
  notificationErrorMock,
} = vi.hoisted(() => ({
  cancelSichuanWorkspaceBatchJobMock: vi.fn(),
  exportSichuanWorkspaceBatchJobMock: vi.fn(),
  getSichuanWorkspaceBatchJobMock: vi.fn(),
  getSichuanWorkspaceBatchJobDebugSnapshotMock: vi.fn(),
  listSichuanWorkspaceBatchJobsMock: vi.fn(),
  messageErrorMock: vi.fn(),
  messageInfoMock: vi.fn(),
  messageSuccessMock: vi.fn(),
  notificationErrorMock: vi.fn(),
}))

vi.mock('ant-design-vue', () => ({
  message: {
    success: messageSuccessMock,
    error: messageErrorMock,
    info: messageInfoMock,
    warning: vi.fn(),
  },
  notification: {
    success: vi.fn(),
    error: notificationErrorMock,
    warning: vi.fn(),
  },
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  cancelSichuanWorkspaceBatchJob: cancelSichuanWorkspaceBatchJobMock,
  exportSichuanWorkspaceBatchJob: exportSichuanWorkspaceBatchJobMock,
  getSichuanWorkspaceBatchJob: getSichuanWorkspaceBatchJobMock,
  getSichuanWorkspaceBatchJobDebugSnapshot: getSichuanWorkspaceBatchJobDebugSnapshotMock,
  listSichuanWorkspaceBatchJobs: listSichuanWorkspaceBatchJobsMock,
}))

import { useSichuanBatchJobs } from '@/views/workstation-v4/semantic-rules/composables/useSichuanBatchJobs'

describe('useSichuanBatchJobs', () => {
  const baseJob: SichuanBatchJob = {
    id: 'job-1',
    rule_code: 'SC-001',
    rule_name: '入院记录检查',
    scope: 'final',
    status: 'running',
    summary: {
      total_records: 10,
      success_count: 7,
      failed_count: 3,
      issue_records: 2,
      compliant_records: 8,
      total_tokens: 1200,
      total_processing_time: 35,
      executor_breakdown: {
        program: 4,
        llm: 6,
      },
      cache_breakdown: {
        hit: 2,
        miss: 8,
      },
      current_rule: {
        rule_job_id: 'rule-job-1',
        rule_code: 'SC-001',
        rule_name: '入院记录检查',
        progress: {
          completed: 3,
        },
      },
    },
    rule_results: [],
  }

  const debugSnapshot: SichuanBatchJobDebugSnapshot = {
    job_id: 'job-1',
    status: 'running',
    scope: 'final',
    execution_mode: 'batch',
    rule_count: 1,
    filtered_rule_count: 1,
    summary: baseJob.summary,
    current_rule: {
      rule_job_id: 'rule-job-1',
      rule_code: 'SC-001',
      rule_name: '入院记录检查',
      progress: {
        completed: 3,
        current_stage: 'llm',
      },
    },
    rules: [
      {
        rule_job_id: 'rule-job-1',
        rule_code: 'SC-001',
        rule_name: '入院记录检查',
        status: 'running',
        progress: {
          completed: 3,
        },
        debug: {
          trace_id: 'trace-1',
          cache_key: 'cache-key-1',
        },
      },
    ],
    recent_items: [],
    recent_failed_records: [],
  }

  const batchJobResponse = {
    success: true,
    data: baseJob,
  }

  const debugResponse = {
    success: true,
    data: debugSnapshot,
  }

  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    getSichuanWorkspaceBatchJobMock.mockResolvedValue(batchJobResponse)
    getSichuanWorkspaceBatchJobDebugSnapshotMock.mockResolvedValue(debugResponse)
    listSichuanWorkspaceBatchJobsMock.mockResolvedValue({
      success: true,
      data: {
        items: [baseJob],
        total: 1,
        page: 1,
        page_size: 5,
      },
    })
    cancelSichuanWorkspaceBatchJobMock.mockResolvedValue(batchJobResponse)
    exportSichuanWorkspaceBatchJobMock.mockResolvedValue({
      success: true,
      data: new Blob(['ok']),
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('fetchBatchJobDetail 开启 debug 快照时应同步拉取任务详情与调试快照', async () => {
    const { fetchBatchJobDetail, batchJobDetail, batchJobDebugSnapshot } = useSichuanBatchJobs()

    const result = await fetchBatchJobDetail('job-1', { includeDebugSnapshot: true })

    expect(getSichuanWorkspaceBatchJobMock).toHaveBeenCalledWith('job-1')
    expect(getSichuanWorkspaceBatchJobDebugSnapshotMock).toHaveBeenCalledWith('job-1', {
      rule_job_id: undefined,
      item_limit: undefined,
    })
    expect(result).toEqual(baseJob)
    expect(batchJobDetail.value).toEqual(baseJob)
    expect(batchJobDebugSnapshot.value).toEqual(debugSnapshot)
  })

  it('无业务补跑架构下不再暴露 executeRetryBatchJob 或 retryingBatchJobId', () => {
    const state = useSichuanBatchJobs() as Record<string, unknown>
    expect(state.executeRetryBatchJob).toBeUndefined()
    expect(state.retryingBatchJobId).toBeUndefined()
  })

  it('resetBatchJobs 应清理详情、调试快照并停止轮询', () => {
    const clearIntervalSpy = vi.spyOn(window, 'clearInterval').mockImplementation(() => {})
    const fakeTimer = {} as ReturnType<typeof window.setInterval>
    const setIntervalSpy = vi.spyOn(window, 'setInterval').mockReturnValue(fakeTimer)

    const { batchJobDetail, batchJobDebugSnapshot, startBatchJobPolling, resetBatchJobs } =
      useSichuanBatchJobs()

    batchJobDetail.value = baseJob
    batchJobDebugSnapshot.value = debugSnapshot

    startBatchJobPolling('job-1')
    resetBatchJobs()

    expect(setIntervalSpy).toHaveBeenCalledWith(expect.any(Function), 3000)
    expect(clearIntervalSpy).toHaveBeenCalledWith(fakeTimer)
    expect(batchJobDetail.value).toBeNull()
    expect(batchJobDebugSnapshot.value).toBeNull()
  })

  it('上一轮详情请求未完成时不应叠加新的轮询请求', async () => {
    const fakeTimer = {} as ReturnType<typeof window.setInterval>
    let pollCallback: (() => Promise<void>) | undefined
    vi.spyOn(window, 'setInterval').mockImplementation((callback) => {
      pollCallback = callback as () => Promise<void>
      return fakeTimer
    })
    let resolveDetail: ((value: typeof batchJobResponse) => void) | undefined
    getSichuanWorkspaceBatchJobMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveDetail = resolve
        }),
    )

    const { startBatchJobPolling } = useSichuanBatchJobs()
    startBatchJobPolling('job-1')
    const firstTick = pollCallback?.()
    const overlappingTick = pollCallback?.()

    expect(getSichuanWorkspaceBatchJobMock).toHaveBeenCalledTimes(1)
    resolveDetail?.(batchJobResponse)
    await Promise.all([firstTick, overlappingTick])
  })

  it('failed 终态立即停止轮询（即使携带遗留 automatic_failed_rule_retry）', async () => {
    const clearIntervalSpy = vi.spyOn(window, 'clearInterval').mockImplementation(() => {})
    const fakeTimer = {} as ReturnType<typeof window.setInterval>
    let pollCallback: (() => Promise<void>) | undefined
    vi.spyOn(window, 'setInterval').mockImplementation((callback) => {
      pollCallback = callback as () => Promise<void>
      return fakeTimer
    })
    const retryQueuedJob: SichuanBatchJob = {
      ...baseJob,
      status: 'failed',
      summary: {
        ...baseJob.summary!,
        execution_status: 'partial_failed',
        automatic_failed_rule_retry: { status: 'queued', should_retry: true },
      },
    }
    getSichuanWorkspaceBatchJobMock.mockResolvedValue({ success: true, data: retryQueuedJob })

    const { prependBatchJob, startBatchJobPolling } = useSichuanBatchJobs()
    prependBatchJob(baseJob)
    startBatchJobPolling('job-1')
    await pollCallback?.()

    expect(clearIntervalSpy).toHaveBeenCalledWith(fakeTimer)
  })

  it('loadBatchJobs 合并 compact=True 列表项时不得将已加载的 items/failed_records/rule_results 覆写为空数组', async () => {
    const detailedJob: SichuanBatchJob = {
      ...baseJob,
      status: 'running',
      items: [
        {
          rule_id: 'LX0609-01-01-01',
          rule_code: 'LX0609-01-01-01',
          rule_name: '入院记录时限检查',
          record_ref: 'rec_aaaaaaaaaaaaaaaaaaaaaaaa',
          status: 'non_compliant',
          is_compliant: false,
          findings: '超期',
          evidence: '',
          suggestion: '补充记录',
          confidence: 0.9,
        },
      ],
      failed_records: [
        {
          rule_id: 'LX0609-02-01-01',
          record_ref: 'rec_bbbbbbbbbbbbbbbbbbbbbbbb',
          error: 'timeout',
        },
      ],
      rule_results: [
        {
          id: 'rr-1',
          rule_code: 'SC-001',
          rule_name: '入院记录检查',
          status: 'completed',
          items: [],
        },
      ],
    }
    const compactListJob: SichuanBatchJob = {
      ...baseJob,
      status: 'completed',
      items: [],
      failed_records: [],
      rule_results: [],
    }
    listSichuanWorkspaceBatchJobsMock.mockResolvedValue({
      success: true,
      data: {
        items: [compactListJob],
        total: 1,
        page: 1,
        page_size: 5,
      },
    })

    const { batchJobDetail, loadBatchJobs } = useSichuanBatchJobs()
    batchJobDetail.value = detailedJob

    await loadBatchJobs()

    expect(batchJobDetail.value?.status).toBe('completed')
    expect(batchJobDetail.value?.items).toEqual(detailedJob.items)
    expect(batchJobDetail.value?.failed_records).toEqual(detailedJob.failed_records)
    expect(batchJobDetail.value?.rule_results).toEqual(detailedJob.rule_results)
  })
})
