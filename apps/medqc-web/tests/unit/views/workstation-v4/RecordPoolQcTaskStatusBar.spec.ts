import { flushPromises, mount } from '@vue/test-utils'
import { Popconfirm } from 'ant-design-vue'
import { ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  cancelSichuanWorkspaceBatchJob: vi.fn(),
  downloadBlob: vi.fn(),
  exportSichuanWorkspaceBatchJob: vi.fn(),
  getSichuanWorkspaceBatchJob: vi.fn(),
  confirmedResultsOnly: false,
  managerCounts: false,
}))

vi.mock('@/composables/useQcResultVisibility', async () => {
  const { ref: vueRef } = await import('vue')
  return {
    useQcResultVisibility: () => ({
      confirmedResultsOnly: vueRef(mocks.confirmedResultsOnly),
      showAuthorizedIncompleteCounts: vueRef(mocks.managerCounts),
    }),
  }
})

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  cancelSichuanWorkspaceBatchJob: mocks.cancelSichuanWorkspaceBatchJob,
  exportSichuanWorkspaceBatchJob: mocks.exportSichuanWorkspaceBatchJob,
  getSichuanWorkspaceBatchJob: mocks.getSichuanWorkspaceBatchJob,
}))

vi.mock('@/views/workstation-v4/customer-sample-validation/batchExport', () => ({
  downloadBlob: mocks.downloadBlob,
  normalizeBatchExportBlob: vi.fn(async (blob: Blob) => blob),
}))

import RecordPoolQcTaskStatusBar from '@/views/workstation-v4/components/workbench/RecordPoolQcTaskStatusBar.vue'
import type { SichuanBatchJob } from '@/views/workstation-v4/semantic-rules/types'

function job(overrides: Partial<SichuanBatchJob> = {}): SichuanBatchJob {
  return {
    id: 'job-1',
    rule_code: 'LX0609',
    rule_name: '泸县0609质控',
    scope: 'all',
    status: 'queued',
    total_records: 4,
    ...overrides,
  }
}

describe('RecordPoolQcTaskStatusBar', () => {
  it('执行态展示状态标签和阶段说明，完成态不保留执行标识', async () => {
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: job({ status: 'running' }), autoPoll: false },
    })
    expect(wrapper.classes()).toContain('is-active')
    expect(wrapper.find('.record-pool-qc-status__live-dot').exists()).toBe(true)
    expect(wrapper.get('.record-pool-qc-status__heading').text()).toContain('执行中')
    expect(wrapper.get('.record-pool-qc-status__phase').text()).not.toBe('')
    await wrapper.setProps({ job: job({ status: 'completed' }) })
    expect(wrapper.find('.record-pool-qc-status__live-dot').exists()).toBe(false)
    expect(wrapper.find('.record-pool-qc-status__phase').exists()).toBe(false)
    wrapper.unmount()
  })

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.confirmedResultsOnly = false
    mocks.managerCounts = false
  })

  it.each([false, true])('三例部分完成不把 93 个暂停占位算作正式结果，医生视图 %s', (doctor) => {
    mocks.confirmedResultsOnly = doctor
    const current = job({
      status: 'failed',
      total_records: 3,
      success_count: 1,
      failed_count: 2,
      customer_rule_count: 83,
      execution_rule_count: 52,
      summary: {
        total_records: 3,
        success_count: 1,
        failed_count: 2,
        issue_records: 0,
        compliant_records: 0,
        total_tokens: 0,
        total_processing_time: 0,
        execution_status: 'partial_failed',
        complete_record_count: 1,
        partial_record_count: 2,
        completed_rule_count: 247,
        customer_rule_count: 83,
        execution_rule_count: 52,
        processed_rule_count: 83,
        executable_result_count: 154,
        failed_rule_count: 2,
        confirmed_issue_count: 0,
        automatic_failed_rule_retry: { status: 'not_retryable', should_retry: false },
      },
    })
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: current, autoPoll: false },
    })
    const text = wrapper.text()
    expect(text).not.toMatch(/247|83|任务失败|未返回自动补跑计划|全部通过/u)
    expect(text).toContain('确定问题 0 条')
    if (doctor) {
      expect(text).toContain('查看已返回结果')
      expect(text).not.toMatch(/154|失败|未完成|补跑|待核/u)
    } else {
      expect(text).toContain('质控部分完成')
      expect(text).toContain('已返回 154 个规则项，2 项未完成')
      expect(text).toContain('正式启用 52 条，应返回 156 项')
      expect(text).toContain('后台判定本次失败不适合自动补跑')
    }
    wrapper.unmount()
  })

  it('completed task downloads the exact batch HTML instead of current filters', async () => {
    const blob = new Blob(['<!doctype html>'], { type: 'text/html' })
    mocks.exportSichuanWorkspaceBatchJob.mockResolvedValue({ success: true, data: blob })
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: job({ status: 'completed', success_count: 4, failed_count: 0 }) },
      global: { stubs: { AProgress: true } },
    })

    await wrapper.get('.record-pool-qc-status__export').trigger('click')
    await flushPromises()

    expect(mocks.exportSichuanWorkspaceBatchJob).toHaveBeenCalledWith({
      job_id: 'job-1',
      format: 'html',
    })
    expect(mocks.downloadBlob).toHaveBeenCalledWith(blob, '本次批量质控结果.html')
  })

  it('polls the created task and shows record, rule and current-stage progress', async () => {
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: true,
      data: job({
        status: 'running',
        success_count: 1,
        failed_count: 0,
        summary: {
          total_records: 4,
          success_count: 1,
          failed_count: 0,
          issue_records: 1,
          compliant_records: 0,
          total_tokens: 120,
          total_processing_time: 5,
          customer_rule_count: 75,
          processed_rule_count: 18,
          current_rule: {
            rule_code: 'LX0609-12-01-02',
            rule_name: '不合理复制病历',
          },
        },
      }),
    })

    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: job() },
      global: {
        stubs: {
          AProgress: true,
        },
      },
    })
    await flushPromises()

    expect(mocks.getSichuanWorkspaceBatchJob).toHaveBeenCalledWith('job-1')
    expect(wrapper.get('[role="status"]').text()).toContain('正在执行质控')
    expect(wrapper.text()).toContain('已处理 1 / 4 份病历')
    expect(wrapper.text()).toContain('当前单份规则进度 18 / 75 个质控点')
    expect(wrapper.text()).toContain('当前：LX0609-12-01-02 不合理复制病历')

    wrapper.unmount()
  })

  it('shows a completed summary without starting another poll', async () => {
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: {
        job: job({
          status: 'completed',
          success_count: 3,
          failed_count: 1,
        }),
      },
      global: {
        stubs: {
          AProgress: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('质控任务已完成')
    expect(wrapper.text()).toContain('成功 3 份')
    expect(wrapper.text()).toContain('失败 1 份')
    expect(mocks.getSichuanWorkspaceBatchJob).not.toHaveBeenCalled()
  })

  it('continues polling through the transient failed state used by automatic retry', async () => {
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: true,
      data: job({ status: 'completed', success_count: 20, failed_count: 0 }),
    })
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: {
        job: job({
          status: 'failed',
          summary: {
            total_records: 20,
            success_count: 19,
            failed_count: 1,
            issue_records: 0,
            compliant_records: 19,
            total_tokens: 0,
            total_processing_time: 0,
            execution_status: 'partial_failed',
            automatic_failed_rule_retry: { status: 'queued', should_retry: true },
          },
        }),
      },
      global: { stubs: { AProgress: true } },
    })

    expect(wrapper.text()).toContain('正在自动补跑失败项')
    await flushPromises()

    expect(mocks.getSichuanWorkspaceBatchJob).toHaveBeenCalledWith('job-1')
    expect(wrapper.text()).toContain('质控任务已完成')
    expect(wrapper.emitted('completed')).toHaveLength(1)
    expect(wrapper.emitted('results-updated')).toHaveLength(1)
    wrapper.unmount()
  })

  it('轮询确认部分失败时通知刷新已保存结果，只发一次终态事件', async () => {
    const terminal = job({
      status: 'failed',
      summary: {
        total_records: 2,
        success_count: 1,
        failed_count: 1,
        issue_records: 0,
        compliant_records: 1,
        total_tokens: 0,
        total_processing_time: 0,
        execution_status: 'partial_failed',
        completed_rule_count: 151,
        failed_rule_count: 1,
        automatic_failed_rule_retry: { status: 'not_retryable', should_retry: false },
      },
    })
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({ success: true, data: terminal })
    const wrapper = mount(RecordPoolQcTaskStatusBar, { props: { job: job({ status: 'running' }) } })
    await flushPromises()
    expect(wrapper.emitted('results-updated')).toHaveLength(1)
    expect(wrapper.emitted('completed')).toBeUndefined()
    expect(wrapper.text()).toContain('质控部分完成')
    expect(wrapper.text()).toContain('可查看已保存结果')
    expect(wrapper.text()).not.toContain('任务失败')
    expect(wrapper.text()).toContain('已返回 151 个规则项')
    expect(wrapper.text()).toContain('1 项未完成')
    expect(wrapper.classes()).not.toContain('is-active')
    wrapper.unmount()
  })

  it('stops polling and leaves the running presentation when completed results fail contract validation', async () => {
    vi.useFakeTimers()
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: false,
      message: '历史质控结果交付合同不完整，无法安全展示',
    })
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: {
        job: job({
          status: 'running',
          total_records: 11,
          summary: {
            total_records: 11,
            success_count: 11,
            failed_count: 0,
            issue_records: 0,
            compliant_records: 11,
            total_tokens: 0,
            total_processing_time: 0,
            progress_percent: 100,
            progress: {
              processed_records: 11,
              total_records: 11,
              active_record_count: 0,
              queued_record_count: 0,
              max_parallel_records: 11,
            },
          },
        }),
        pollIntervalMs: 500,
      },
      global: { stubs: { AProgress: true } },
    })

    await flushPromises()

    expect(wrapper.text()).toContain('质控结果暂不可查看')
    expect(wrapper.text()).toContain('历史质控结果交付合同不完整，无法安全展示')
    expect(wrapper.text()).not.toContain('正在执行质控')

    await vi.advanceTimersByTimeAsync(2000)
    expect(mocks.getSichuanWorkspaceBatchJob).toHaveBeenCalledTimes(1)

    wrapper.unmount()
    vi.useRealTimers()
  })

  it('持续读取失败达到上限后暂停轮询', async () => {
    vi.useFakeTimers()
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: false,
      status: 502,
      message: '上游服务暂不可用',
    })
    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: {
        job: job({ status: 'running' }),
        pollIntervalMs: 500,
      },
      global: { stubs: { AProgress: true } },
    })

    await flushPromises()
    await vi.advanceTimersByTimeAsync(500 * 11)
    await flushPromises()
    expect(mocks.getSichuanWorkspaceBatchJob).toHaveBeenCalledTimes(12)
    expect(wrapper.text()).toContain('已暂停自动刷新')

    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(mocks.getSichuanWorkspaceBatchJob).toHaveBeenCalledTimes(12)

    wrapper.unmount()
    vi.useRealTimers()
  })

  it('shows the real four-stage workflow and projected in-flight rule progress', async () => {
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: true,
      data: job({
        status: 'running',
        total_records: 1,
        summary: {
          total_records: 1,
          success_count: 0,
          failed_count: 0,
          issue_records: 0,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 0,
          rule_count: 49,
          progress: {
            step_key: 'run',
            processed_rule_count: 18,
            rule_count: 49,
            processed_records: 0,
            total_records: 1,
          },
        },
      }),
    })

    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: job({ total_records: 1 }) },
      global: {
        stubs: {
          AProgress: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('已执行 18 / 49 个质控点')
    const stages = wrapper.get('[data-testid="record-pool-qc-task-stages"]')
    expect(stages.text()).toContain('确认质控范围')
    expect(stages.text()).toContain('准备病历资料')
    expect(stages.text()).toContain('执行质控规则')
    expect(stages.text()).toContain('汇总并保存结果')
    expect(stages.find('[data-stage-key="scope"]').classes()).toContain('is-complete')
    expect(stages.find('[data-stage-key="records"]').classes()).toContain('is-complete')
    expect(stages.find('[data-stage-key="rules"]').classes()).toContain('is-active')
    expect(stages.find('[data-stage-key="result"]').classes()).toContain('is-pending')

    wrapper.unmount()
  })

  it('shows honest multi-record concurrency, completed and queued counts', async () => {
    mocks.getSichuanWorkspaceBatchJob.mockResolvedValue({
      success: true,
      data: job({
        status: 'running',
        total_records: 14,
        summary: {
          total_records: 14,
          success_count: 1,
          failed_count: 0,
          issue_records: 0,
          compliant_records: 1,
          total_tokens: 0,
          total_processing_time: 0,
          rule_count: 49,
          progress: {
            step_key: 'run',
            processed_rule_count: 18,
            rule_count: 49,
            processed_records: 1,
            total_records: 14,
            max_parallel_records: 4,
            active_record_count: 4,
            queued_record_count: 9,
          },
        },
      }),
    })

    const wrapper = mount(RecordPoolQcTaskStatusBar, {
      props: { job: job({ total_records: 14 }) },
      global: {
        stubs: {
          AProgress: true,
        },
      },
    })
    await flushPromises()

    const concurrency = wrapper.get('[data-testid="record-pool-qc-concurrency"]')
    expect(concurrency.text()).toContain('并发 4 份')
    expect(concurrency.text()).toContain('执行中 4 份')
    expect(concurrency.text()).toContain('已完成 1 份')
    expect(concurrency.text()).toContain('排队 9 份')
    expect(wrapper.text()).toContain('当前单份规则进度 18 / 49 个质控点')

    wrapper.unmount()
  })
})

it('材料准备失败显示根因与零执行，不显示76条已执行', () => {
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: { autoPoll:false, job:job({status:'failed',total_records:1, summary:{total_records:1,success_count:0,failed_count:1,issue_records:0,compliant_records:0,total_tokens:0,total_processing_time:0,rule_count:76, processed_rule_count:0,failed_rule_count:0, material_failed_record_count:1,
      material_failure:{code:'cdm_publication_window_unconfirmed',stage:'material_capture',message:'CDM发布范围与取材窗口尚未确认，未开始执行该病历的质控规则。'},
      progress:{step_key:'failed',processed_rule_count:0,rule_count:76,processed_records:1,total_records:1}}})},
    global:{stubs:{AProgress:true}},
  })
  expect(wrapper.text()).toContain('取材窗口')
  expect(wrapper.text()).toContain('0 / 76')
  expect(wrapper.text()).not.toContain('已执行 76')
  expect(wrapper.text()).not.toContain('补跑未确认')
  wrapper.unmount()
})

it('失败任务提供明确任务ID入口，不依赖通知ID', () => {
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: { job: job({ id: 'failed-job', status: 'failed' }), autoPoll: false },
    global: {
      stubs: {
        RouterLink: {
          props: ['to'],
          template: '<a :href="typeof to === \'string\' ? to : \'\'"><slot /></a>',
        },
      },
    },
  })
  expect(wrapper.get('[data-testid="qc-task-detail-link"]').attributes('href')).toBe(
    '/workstation-v5/qc-task?job_id=failed-job',
  )
  wrapper.unmount()
})

it('紧凑单行进度条默认折叠详情、0% 显示活态微光类并支持点击展开/收起', async () => {
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: {
      job: job({
        status: 'running',
        total_records: 1,
        summary: {
          total_records: 1,
          success_count: 0,
          failed_count: 0,
          issue_records: 0,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 0,
          progress: {
            step_key: 'run',
            processed_rule_count: 0,
            rule_count: 76,
            processed_records: 0,
            total_records: 1,
          },
        },
      }),
      autoPoll: false,
    },
  })
  const progressBar = wrapper.get('[role="progressbar"]')
  expect(progressBar.classes()).toContain('is-indeterminate')
  const toggle = wrapper.get('[data-testid="record-pool-qc-details-toggle"]')
  const panel = wrapper.get('[data-testid="record-pool-qc-details-panel"]')
  expect(toggle.attributes('aria-expanded')).toBe('false')
  expect((panel.element as HTMLElement).style.display).toBe('none')

  await toggle.trigger('click')
  expect(toggle.attributes('aria-expanded')).toBe('true')
  expect((panel.element as HTMLElement).style.display).toBe('')

  await toggle.trigger('click')
  expect(toggle.attributes('aria-expanded')).toBe('false')
  expect((panel.element as HTMLElement).style.display).toBe('none')
  wrapper.unmount()
})

it('多病历并发仍有执行中病历时，不将已完成单份的 76/76 重复计入导致提前显示 100%', () => {
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: {
      autoPoll: false,
      job: job({
        status: 'running',
        total_records: 2,
        success_count: 1,
        failed_count: 0,
        summary: {
          total_records: 2,
          success_count: 1,
          failed_count: 0,
          issue_records: 1,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 0,
          rule_count: 76,
          progress: {
            step_key: 'run',
            processed_rule_count: 76,
            rule_count: 76,
            processed_records: 1,
            total_records: 2,
            max_parallel_records: 2,
            active_record_count: 1,
            queued_record_count: 0,
          },
        },
      }),
    },
  })

  expect(wrapper.get('[role="progressbar"]').attributes('aria-valuenow')).toBe('50')
  expect(wrapper.text()).toContain('50%')
  expect(wrapper.text()).toContain('已处理 1 / 2 份病历')
  expect(wrapper.text()).not.toContain('处理进度已达 100%')
  expect(wrapper.text()).not.toContain('当前单份规则进度 76 / 76')
  wrapper.unmount()
})

it('执行中/排队中展示停止按钮，确认停止后调用取消接口并切换为已停止状态', async () => {
  const canceledJob = job({
    status: 'canceled',
    success_count: 0,
    failed_count: 0,
  })
  mocks.cancelSichuanWorkspaceBatchJob.mockResolvedValue({
    success: true,
    data: canceledJob,
  })
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: { job: job({ status: 'running' }), autoPoll: false, inlineResultViewer: true },
  })

  expect(wrapper.find('[data-testid="record-pool-qc-cancel-btn"]').exists()).toBe(true)
  expect(wrapper.get('[data-testid="record-pool-qc-cancel-btn"]').text()).toContain('停止')

  await wrapper.findComponent(Popconfirm).vm.$emit('confirm')
  await flushPromises()

  expect(mocks.cancelSichuanWorkspaceBatchJob).toHaveBeenCalledWith('job-1')
  expect(wrapper.text()).toContain('质控任务已停止')
  expect(wrapper.text()).toContain('未完成的病历不会继续执行')
  expect(wrapper.find('[data-testid="record-pool-qc-cancel-btn"]').exists()).toBe(false)
  expect(wrapper.find('[data-testid="record-pool-qc-details-toggle"]').exists()).toBe(false)
  expect(wrapper.find('[data-testid="qc-task-detail-link"]').exists()).toBe(false)
  expect(wrapper.emitted('canceled')).toEqual([[canceledJob]])
  expect(wrapper.emitted('results-updated')).toHaveLength(1)
  wrapper.unmount()
})

it('已停止但已有完成病历时保留查看本次质控结果入口', () => {
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: {
      job: job({ status: 'canceled', total_records: 3, success_count: 1, failed_count: 0 }),
      autoPoll: false,
      inlineResultViewer: true,
    },
  })

  expect(wrapper.find('[data-testid="record-pool-qc-cancel-btn"]').exists()).toBe(false)
  expect(wrapper.find('[data-testid="record-pool-qc-details-toggle"]').exists()).toBe(true)
  expect(wrapper.find('[data-testid="qc-task-detail-link"]').exists()).toBe(true)
  expect(wrapper.text()).toContain('已完成结果已保留，其余不再继续')
  wrapper.unmount()
})

it('94 份部分完成场景统一标题与底部说明为 74/20/22，保留详情与查看本次质控结果入口', async () => {
  mocks.confirmedResultsOnly = true
  mocks.managerCounts = true
  const partialBatch = job({
    id: 'batch-94-partial',
    status: 'failed',
    total_records: 94,
    success_count: 74,
    failed_count: 20,
    summary: {
      total_records: 94,
      success_count: 74,
      failed_count: 20,
      failed_record_count: 20,
      complete_record_count: 74,
      partial_record_count: 20,
      completed_rule_count: 7780,
      executable_result_count: 4866,
      failed_rule_count: 22,
      execution_status: 'partial_failed',
      issue_records: 18,
      compliant_records: 56,
      total_tokens: 10000,
      total_processing_time: 120,
      progress: {
        step_key: 'failed',
        processed_records: 94,
        total_records: 94,
      },
    },
  })
  const wrapper = mount(RecordPoolQcTaskStatusBar, {
    props: { job: partialBatch, autoPoll: false, inlineResultViewer: true },
  })

  expect(wrapper.get('.record-pool-qc-status__heading strong').text()).toBe('质控部分完成')
  expect(wrapper.get('.record-pool-qc-status__refresh-note').text()).toBe(
    '质控部分完成。74 份结果齐全，20 份部分完成，22 个规则项未完成。可查看已保存结果。',
  )
  expect(wrapper.text()).toContain('已返回 4866 个规则项，22 项未完成')
  expect(wrapper.text()).not.toContain('7780')
  expect(wrapper.text()).not.toContain('任务失败')
  expect(wrapper.classes()).toContain('record-pool-qc-status--warning')

  const detailsToggle = wrapper.get('[data-testid="record-pool-qc-details-toggle"]')
  expect(detailsToggle.text()).toContain('详情')
  await detailsToggle.trigger('click')
  expect(detailsToggle.attributes('aria-expanded')).toBe('true')

  const detailLink = wrapper.get('[data-testid="qc-task-detail-link"]')
  expect(detailLink.text()).toBe('查看本次质控结果')
  await detailLink.trigger('click')
  expect(wrapper.emitted('view-results')).toEqual([[partialBatch]])
  wrapper.unmount()
})

it('全批无结果走原有失败提示，整批成功走原有完成提示', () => {
  mocks.confirmedResultsOnly = true
  mocks.managerCounts = true
  const allFailed = mount(RecordPoolQcTaskStatusBar, {
    props: {
      autoPoll: false,
      job: job({
        id: 'batch-all-failed',
        status: 'failed',
        total_records: 94,
        success_count: 0,
        failed_count: 94,
        summary: {
          total_records: 94,
          success_count: 0,
          failed_count: 94,
          failed_record_count: 94,
          complete_record_count: 0,
          partial_record_count: 0,
          completed_rule_count: 0,
          failed_rule_count: 94,
          execution_status: 'failed',
          issue_records: 0,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 10,
        },
      }),
    },
  })
  expect(allFailed.get('.record-pool-qc-status__heading strong').text()).toBe('质控任务执行失败')
  expect(allFailed.get('.record-pool-qc-status__refresh-note').text()).toContain('任务失败')
  expect(allFailed.classes()).toContain('record-pool-qc-status--danger')
  allFailed.unmount()

  const pausedOnlyFailed = mount(RecordPoolQcTaskStatusBar, {
    props: {
      autoPoll: false,
      job: job({
        id: 'batch-paused-only',
        status: 'failed',
        total_records: 1,
        success_count: 0,
        failed_count: 1,
        has_results: true,
        summary: {
          total_records: 1,
          success_count: 0,
          failed_count: 1,
          failed_record_count: 1,
          complete_record_count: 0,
          partial_record_count: 1,
          completed_rule_count: 31,
          failed_rule_count: 52,
          executable_result_count: 0,
          execution_status: 'partial_failed',
          issue_records: 0,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 10,
        },
      }),
    },
  })
  expect(pausedOnlyFailed.get('.record-pool-qc-status__heading strong').text()).toBe('质控任务执行失败')
  expect(pausedOnlyFailed.get('.record-pool-qc-status__refresh-note').text()).toContain('任务失败')
  expect(pausedOnlyFailed.text()).toContain('尚无有效结果，52 项未完成')
  expect(pausedOnlyFailed.text()).not.toContain('31')
  expect(pausedOnlyFailed.text()).not.toContain('1 份部分完成')
  expect(pausedOnlyFailed.text()).not.toContain('可查看已保存结果')
  expect(pausedOnlyFailed.classes()).toContain('record-pool-qc-status--danger')
  pausedOnlyFailed.unmount()

  const allCompleted = mount(RecordPoolQcTaskStatusBar, {
    props: {
      autoPoll: false,
      job: job({
        id: 'batch-all-ok',
        status: 'completed',
        total_records: 94,
        success_count: 94,
        failed_count: 0,
      }),
    },
  })
  expect(allCompleted.get('.record-pool-qc-status__heading strong').text()).toBe('质控任务已完成')
  expect(allCompleted.text()).toContain('成功 94 份')
  expect(allCompleted.classes()).toContain('record-pool-qc-status--success')
  allCompleted.unmount()
})
