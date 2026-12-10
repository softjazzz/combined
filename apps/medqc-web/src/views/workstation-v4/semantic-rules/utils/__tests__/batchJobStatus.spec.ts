import { describe, expect, it } from 'vitest'
import { buildBatchJobPresentation } from '@/views/workstation-v4/customer-sample-validation/batchJobPresentation'
import { buildTaskHistoryRow } from '@/views/workstation-v4/customer-sample-validation/taskHistoryPresentation'
import type { SichuanBatchJob } from '@/views/workstation-v4/semantic-rules/types'
import {
  getBatchJobAutoRetryRecoveredRecordCount,
  getBatchJobPartialCompletionMessage,
  getBatchJobRetryMessage,
  isBatchJobAutoRetryRecovered,
  isBatchJobCancelable,
  isBatchJobFinished,
  isBatchJobPartialCompleted,
  isBatchJobPollingActive,
} from '../batchJobStatus'

describe('isBatchJobCancelable', () => {
  it('running-like statuses can be cancelled', () => {
    expect(isBatchJobCancelable('running')).toBe(true)
    expect(isBatchJobCancelable('queued')).toBe(true)
    expect(isBatchJobCancelable('pending')).toBe(true)
    expect(isBatchJobCancelable('processing')).toBe(true)
  })

  it('finished statuses cannot be cancelled', () => {
    expect(isBatchJobCancelable('completed')).toBe(false)
    expect(isBatchJobCancelable('failed')).toBe(false)
    expect(isBatchJobCancelable('canceled')).toBe(false)
    expect(isBatchJobCancelable()).toBe(false)
  })
})

describe('isBatchJobPollingActive', () => {
  it('keeps polling while a failed pass is queued for automatic retry', () => {
    expect(
      isBatchJobPollingActive({
        status: 'failed',
        summary: {
          automatic_failed_rule_retry: { status: 'queued', should_retry: true },
        },
      }),
    ).toBe(true)
  })

  it('keeps ordinary running jobs active', () => {
    expect(isBatchJobPollingActive({ status: 'running' })).toBe(true)
    expect(isBatchJobPollingActive({ status: 'queued' })).toBe(true)
  })

  it('treats exhausted and ordinary failures as terminal', () => {
    expect(
      isBatchJobPollingActive({
        status: 'failed',
        summary: {
          automatic_failed_rule_retry: { status: 'exhausted', should_retry: false },
        },
      }),
    ).toBe(false)
    expect(isBatchJobPollingActive({ status: 'failed' })).toBe(false)
    expect(isBatchJobPollingActive({ status: 'completed' })).toBe(false)
  })
})

describe('后台终态与自动补跑说明', () => {
  it.each([
    {
      retry: { status: 'planned', should_retry: true },
      polling: false,
      finished: true,
      expected: '补跑计划尚未进入执行队列',
    },
    {
      retry: {
        status: 'enqueue_failed',
        should_retry: false,
        reason_code: 'retry_enqueue_failed',
      },
      polling: false,
      finished: true,
      expected: '自动补跑未能进入执行队列',
    },
    {
      retry: { status: 'queued', should_retry: true },
      polling: true,
      finished: false,
      expected: '已排队等待自动补跑',
    },
    {
      retry: { status: 'running', should_retry: true },
      polling: true,
      finished: false,
      expected: '正在自动补跑失败项',
    },
    {
      retry: {
        status: 'interrupted',
        should_retry: false,
        reason_code: 'retry_execution_interrupted',
      },
      polling: false,
      finished: true,
      expected: '自动补跑已中断，已保存结果保留',
    },
    {
      retry: { status: 'exhausted', should_retry: false },
      polling: false,
      finished: true,
      expected: '自动补跑次数已用尽',
    },
  ])('$retry.status 使用后端已发布的真实队列状态', ({ retry, polling, finished, expected }) => {
    const job = {
      status: 'failed',
      summary: {
        execution_status: 'partial_failed',
        completed_rule_count: 75,
        failed_rule_count: 1,
        automatic_failed_rule_retry: retry,
      },
    }

    expect(isBatchJobPollingActive(job)).toBe(polling)
    expect(isBatchJobFinished(job)).toBe(finished)
    const message = getBatchJobRetryMessage(job)
    expect(message).toContain(expected)
    expect(message).toContain('失败')
    if (
      retry.status === 'planned' ||
      retry.status === 'enqueue_failed' ||
      retry.status === 'interrupted'
    ) {
      expect(message).not.toContain('已排队')
      expect(message).not.toContain('系统将自动重试')
    }
  })

  it.each(['queued', 'running'])('%s 且允许补跑时不视为终态', (status) => {
    const job = {
      status: 'failed',
      summary: { automatic_failed_rule_retry: { status, should_retry: true } },
    }
    expect(isBatchJobFinished(job)).toBe(false)
    expect(getBatchJobRetryMessage(job)).toContain(
      status === 'queued' ? '已排队等待' : '正在自动补跑',
    )
  })

  it.each([
    ['not_retryable', '不适合自动补跑'],
    ['exhausted', '次数已用尽'],
    ['completed', '自动补跑已结束'],
    ['not_applicable', '后台未确认自动补跑计划'],
    ['unexpected', '后台未确认自动补跑计划'],
  ])('%s 按后台状态说明，不承诺重试', (status, expected) => {
    const job = {
      status: 'failed',
      summary: { automatic_failed_rule_retry: { status, should_retry: false } },
    }
    expect(isBatchJobFinished(job)).toBe(true)
    expect(getBatchJobRetryMessage(job)).toContain(expected)
  })

  it('缺失、未知或相互矛盾的元数据不会推断自动补跑', () => {
    for (const retry of [
      undefined,
      { status: 'running' },
      { status: 'queued', should_retry: false },
      { status: 'unexpected', should_retry: true },
    ]) {
      const job = { status: 'failed', summary: { automatic_failed_rule_retry: retry } }
      expect(isBatchJobFinished(job)).toBe(true)
      expect(getBatchJobRetryMessage(job)).toContain(retry === undefined ? '未返回自动补跑计划' : '后台未确认自动补跑计划')
    }
  })

  it('成功或取消不受遗留重试字段影响，未知任务状态不冒充终态', () => {
    for (const status of ['completed', 'canceled', 'cancelled']) {
      const job = {
        status,
        summary: { automatic_failed_rule_retry: { status: 'running', should_retry: true } },
      }
      expect(isBatchJobFinished(job)).toBe(true)
      expect(getBatchJobRetryMessage(job)).toBe('')
    }
    expect(isBatchJobFinished({ status: 'unknown' })).toBe(false)
  })
})

it('取材失败展示根因而不是补跑提示', () => {
  const job = { status: 'failed', summary: { material_failure: {
    code: 'cdm_publication_window_unconfirmed', stage: 'material_capture', message: 'CDM发布范围与取材窗口尚未确认或已过期，未开始执行质控规则。',
  } } }
  expect(getBatchJobRetryMessage(job)).toContain('取材窗口')
  expect(getBatchJobRetryMessage(job)).not.toContain('补跑计划')
})
it('缺失补跑计划只说明没有返回计划', () => {
  expect(getBatchJobRetryMessage({status:'failed',summary:{}})).toBe('任务失败；未返回自动补跑计划，请查看失败原因。')
})

describe('自动补跑后继任务完全恢复的只读展示', () => {
  const recoveredJob: SichuanBatchJob = {
    id: 'job-parent-1',
    draft_id: 'draft-1',
    rule_code: 'LX0609',
    rule_name: '泸县0609质控点验证 v1',
    scene: 'final',
    scope: 'final',
    status: 'failed',
    total_records: 20,
    success_count: 19,
    failed_count: 1,
    issue_records: 0,
    compliant_records: 19,
    total_tokens: 1000,
    total_processing_time: 120,
    created_at: '2026-12-03T06:00:00Z',
    finished_at: '2026-12-03T06:02:00Z',
    summary: {
      total_records: 20,
      success_count: 19,
      failed_count: 1,
      failed_record_count: 1,
      issue_records: 0,
      compliant_records: 19,
      total_tokens: 1000,
      total_processing_time: 120,
      execution_status: 'partial_failed',
      completed_rule_count: 839,
      failed_rule_count: 1,
      customer_rule_count: 42,
      progress: {
        processed_records: 20,
        total_records: 20,
      },
      automatic_failed_rule_retry: {
        status: 'completed',
        should_retry: false,
        completed_attempts: 1,
        max_attempts: 2,
        remaining_failure_count: 0,
        recovered_record_count: 1,
        recovered_rule_count: 1,
        successor_job_id: 'job-auto-retry-1',
        successor_status: 'completed',
      },
    },
  }

  it('准确识别已补跑恢复状态并生成恢复文案', () => {
    expect(isBatchJobAutoRetryRecovered(recoveredJob)).toBe(true)
    expect(getBatchJobAutoRetryRecoveredRecordCount(recoveredJob)).toBe(1)
    expect(isBatchJobPollingActive(recoveredJob)).toBe(false)
    expect(isBatchJobFinished(recoveredJob)).toBe(true)
    expect(getBatchJobRetryMessage(recoveredJob)).toContain('失败项已自动补跑完成')
  })

  it('batchJobPresentation 与 taskHistoryPresentation 均展示为已完成（已补跑）', () => {
    const presentation = buildBatchJobPresentation(recoveredJob)
    expect(presentation.statusLabel).toBe('已完成（已补跑）')
    expect(presentation.statusClass).toBe('is-success')
    expect(presentation.completedRecordCount).toBe(20)
    expect(presentation.recordProgressText).toBe(
      '病历进度：已完成 20 / 20 份（首次成功 19 份，自动补跑恢复 1 份）',
    )
    expect(presentation.phaseText).toContain('失败项已自动补跑完成')

    const historyRow = buildTaskHistoryRow(recoveredJob)
    expect(historyRow.statusLabel).toBe('已完成（已补跑）')
    expect(historyRow.statusTone).toBe('success')
    expect(historyRow.isCompleted).toBe(true)
    expect(historyRow.detailText).toContain('自动补跑完成')
  })
})

describe('医生端部分完成提示语义', () => {
  it('94 份样例按后端逐病例完成数、部分完成数和规则失败数生成统一部分完成说明', () => {
    const partialJob = {
      status: 'failed',
      total_records: 94,
      success_count: 74,
      failed_count: 20,
      summary: {
        total_records: 94,
        success_count: 74,
        failed_count: 20,
        complete_record_count: 74,
        partial_record_count: 20,
        failed_rule_count: 22,
        completed_rule_count: 4866,
        execution_status: 'partial_failed',
      },
    }
    expect(isBatchJobPartialCompleted(partialJob)).toBe(true)
    expect(getBatchJobPartialCompletionMessage(partialJob)).toBe(
      '质控部分完成。74 份结果齐全，20 份部分完成，22 个规则项未完成。可查看已保存结果。',
    )
  })

  it('缺少可靠逐病例分类时优先使用 executable_result_count，旧任务缺字段时兼容已返回规则项', () => {
    const withExecutable = {
      status: 'failed',
      summary: {
        execution_status: 'partial_failed',
        completed_rule_count: 7780,
        executable_result_count: 4866,
        failed_rule_count: 22,
      },
    }
    expect(isBatchJobPartialCompleted(withExecutable)).toBe(true)
    expect(getBatchJobPartialCompletionMessage(withExecutable)).toBe(
      '质控部分完成。已返回 4866 个规则项，22 个规则项未完成。可查看已保存结果。',
    )

    const legacyRuleOnlyPartial = {
      status: 'failed',
      summary: {
        execution_status: 'partial_failed',
        completed_rule_count: 2050,
        failed_rule_count: 2,
      },
    }
    expect(isBatchJobPartialCompleted(legacyRuleOnlyPartial)).toBe(true)
    expect(getBatchJobPartialCompletionMessage(legacyRuleOnlyPartial)).toBe(
      '质控部分完成。已返回 2050 个规则项，2 个规则项未完成。可查看已保存结果。',
    )
  })

  it('仅有暂停占位且正式启用规则全部失败（executable_result_count=0）时不判为部分完成', () => {
    const pausedOnlyJob = {
      status: 'failed',
      has_results: true,
      summary: {
        execution_status: 'partial_failed',
        complete_record_count: 0,
        partial_record_count: 1,
        completed_rule_count: 31,
        failed_rule_count: 52,
        executable_result_count: 0,
      },
    }
    expect(isBatchJobPartialCompleted(pausedOnlyJob)).toBe(false)
    expect(getBatchJobPartialCompletionMessage(pausedOnlyJob)).toBe('')
  })

  it('全批无结果、整批成功、已取消和补跑进行中不误判为部分完成', () => {
    expect(
      isBatchJobPartialCompleted({
        status: 'failed',
        success_count: 0,
        summary: {
          execution_status: 'failed',
          complete_record_count: 0,
          partial_record_count: 0,
          completed_rule_count: 0,
          failed_rule_count: 94,
        },
      }),
    ).toBe(false)
    expect(
      isBatchJobPartialCompleted({
        status: 'failed',
        success_count: 0,
        summary: {
          execution_status: 'partial_failed',
          complete_record_count: 0,
          partial_record_count: 0,
          completed_rule_count: 0,
          result_count: 0,
        },
      }),
    ).toBe(false)
    expect(isBatchJobPartialCompleted({ status: 'completed', summary: { execution_status: 'completed' } })).toBe(false)
    expect(isBatchJobPartialCompleted({ status: 'canceled', summary: { execution_status: 'partial_failed' } })).toBe(false)
    expect(
      isBatchJobPartialCompleted({
        status: 'failed',
        summary: {
          execution_status: 'partial_failed',
          complete_record_count: 74,
          partial_record_count: 20,
          automatic_failed_rule_retry: { status: 'running', should_retry: true },
        },
      }),
    ).toBe(false)
  })
})
