import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { Popconfirm } from 'ant-design-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  createJob: vi.fn(),
  getJob: vi.fn(),
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  createSichuanWorkspaceBatchJob: mocks.createJob,
  getSichuanWorkspaceBatchJob: mocks.getJob,
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ user: { id: 'selected-qc-user' } }),
}))

import QcRunSelectedControl from '@/views/workstation-v4/components/qc/QcRunSelectedControl.vue'

const recordRefs = [
  { institute_id: 'H1', patient_id: 'P1', visit_id: 'V1' },
  { institute_id: 'H2', patient_id: 'P2', visit_id: 'V2' },
]

async function clickAndConfirmRunSelected(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('[data-testid="run-selected-qc-trigger"]').trigger('click')
  await flushPromises()
  const popconfirm = wrapper.getComponent(Popconfirm)
  expect(popconfirm.props('open')).toBe(true)
  popconfirm.vm.$emit('confirm')
  await flushPromises()
}

enableAutoUnmount(afterEach)

describe('QcRunSelectedControl', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.sessionStorage.clear()
  })

  afterEach(() => vi.useRealTimers())

  it('CDM页面不会恢复旧源保存的任务进度', async () => {
    window.sessionStorage.setItem('medqc:selected-qc:running', JSON.stringify({ jobId: 'legacy-task', owner: 'selected-qc-user' }))
    const wrapper = mount(QcRunSelectedControl, { props: { carePhase: 'inpatient', sourceId: 'independent_cdm', recordRefs: [] } })
    await flushPromises()
    expect(mocks.getJob).not.toHaveBeenCalled()
    expect(window.sessionStorage.getItem('medqc:selected-qc:running')).toContain('legacy-task')
    wrapper.unmount()
  })

  it('没有勾选病历时禁用质控入口', () => {
    const wrapper = mount(QcRunSelectedControl, {
      props: { carePhase: 'inpatient', recordRefs: [] },
    })

    expect(wrapper.get('[data-testid="run-selected-qc-trigger"]').attributes('disabled')).toBe('')
    expect(wrapper.text()).toContain('质控所选')
  })

  it('点击质控所选后弹出二次确认，点击取消不触发质控任务', async () => {
    const wrapper = mount(QcRunSelectedControl, {
      props: { carePhase: 'discharged', recordRefs: [recordRefs[0]!], selectedCount: 1 },
    })

    await wrapper.get('[data-testid="run-selected-qc-trigger"]').trigger('click')
    await flushPromises()

    const popconfirm = wrapper.getComponent(Popconfirm)
    expect(popconfirm.props('open')).toBe(true)
    expect(popconfirm.props('title')).toBe('将对已勾选的 1 份病历执行质控，是否继续？')
    expect(mocks.createJob).not.toHaveBeenCalled()

    popconfirm.vm.$emit('cancel')
    await flushPromises()

    expect(popconfirm.props('open')).toBe(false)
    expect(mocks.createJob).not.toHaveBeenCalled()
  })

  it('只用勾选病历三坐标创建本地质控任务，不触发资料同步', async () => {
    mocks.createJob.mockResolvedValue({
      success: true,
      data: { id: 'job-1', status: 'queued' },
    })
    mocks.getJob.mockResolvedValue({
      success: true,
      data: { id: 'job-1', status: 'completed' },
    })
    const wrapper = mount(QcRunSelectedControl, {
      props: { carePhase: 'discharged', recordRefs },
    })

    await clickAndConfirmRunSelected(wrapper)
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(mocks.createJob).toHaveBeenCalledWith({
      rule_set_key: 'luxian_0609_qc_v1',
      scope: 'final',
      date_field: 'discharge',
      record_refs: recordRefs,
    })
    expect(mocks.getJob).toHaveBeenCalledWith('job-1')
    expect(wrapper.emitted('completed')).toHaveLength(1)
    expect(wrapper.emitted('results-updated')).toHaveLength(1)
  })

  it.each(['inpatient', 'discharged'] as const)(
    '%s 部分失败后刷新已保存结果，不冒充全部成功',
    async (carePhase) => {
      mocks.createJob.mockResolvedValue({
        success: true,
        data: { id: 'partial', status: 'queued' },
      })
      mocks.getJob.mockResolvedValue({
        success: true,
        data: {
          id: 'partial',
          status: 'failed',
          summary: {
            execution_status: 'partial_failed',
            completed_rule_count: 2050,
            failed_rule_count: 2,
            automatic_failed_rule_retry: { status: 'not_retryable', should_retry: false },
          },
        },
      })
      const wrapper = mount(QcRunSelectedControl, { props: { carePhase, recordRefs } })
      await clickAndConfirmRunSelected(wrapper)
      expect(wrapper.emitted('results-updated')).toHaveLength(1)
      expect(wrapper.emitted('completed')).toBeUndefined()
      expect(wrapper.text()).toContain('质控部分完成')
      expect(wrapper.text()).toContain('已保留 2050 个规则项结果')
      expect(wrapper.text()).toContain('2 个规则项未完成')
      expect(wrapper.text()).not.toContain('任务失败')
      expect(wrapper.find('.qc-run-selected-control__inline-message.is-failed').exists()).toBe(false)
      expect(mocks.createJob).toHaveBeenCalledTimes(1)
    },
  )

  it('94 份部分完成场景不重复弹出红色任务失败提示，正确显示 74/20/22 与可点击入口', async () => {
    mocks.createJob.mockResolvedValue({
      success: true,
      data: { id: 'batch-94', status: 'queued' },
    })
    mocks.getJob.mockResolvedValue({
      success: true,
      data: {
        id: 'batch-94',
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
          completed_rule_count: 4866,
          failed_rule_count: 22,
          execution_status: 'partial_failed',
        },
      },
    })
    const wrapper = mount(QcRunSelectedControl, {
      props: { carePhase: 'discharged', recordRefs, inlineResultViewer: true },
    })
    await clickAndConfirmRunSelected(wrapper)

    expect(wrapper.find('.qc-run-selected-control__inline-message.is-failed').exists()).toBe(false)
    expect(wrapper.text()).toContain('质控部分完成。74 份结果齐全，20 份部分完成，22 个规则项未完成。可查看已保存结果。')
    expect(wrapper.text()).not.toContain('任务失败')
    await wrapper.get('[data-testid="qc-task-detail-link"]').trigger('click')
    expect(wrapper.emitted('view-results')).toHaveLength(1)
  })

  it.each(['queued', 'running'])(
    '失败首轮的自动补跑 %s 时继续轮询，最终只刷新一次',
    async (retryStatus) => {
      vi.useFakeTimers()
      mocks.createJob.mockResolvedValue({ success: true, data: { id: 'retry', status: 'queued' } })
      mocks.getJob
        .mockResolvedValueOnce({
          success: true,
          data: {
            id: 'retry',
            status: 'failed',
            summary: { automatic_failed_rule_retry: { status: retryStatus, should_retry: true } },
          },
        })
        .mockResolvedValueOnce({ success: true, data: { id: 'retry', status: 'completed' } })
      const wrapper = mount(QcRunSelectedControl, { props: { carePhase: 'inpatient', recordRefs } })
      await clickAndConfirmRunSelected(wrapper)
      expect(wrapper.emitted('results-updated')).toBeUndefined()
      expect(wrapper.get('[data-testid="run-selected-qc-trigger"]').attributes('disabled')).toBe('')
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(mocks.getJob).toHaveBeenCalledTimes(2)
      expect(wrapper.emitted('results-updated')).toHaveLength(1)
      expect(wrapper.emitted('completed')).toHaveLength(1)
      await vi.advanceTimersByTimeAsync(6000)
      expect(mocks.getJob).toHaveBeenCalledTimes(2)
    },
  )

  it('取消后的终态也刷新现有结果', async () => {
    mocks.createJob.mockResolvedValue({ success: true, data: { id: 'canceled', status: 'queued' } })
    mocks.getJob.mockResolvedValue({ success: true, data: { id: 'canceled', status: 'canceled' } })
    const wrapper = mount(QcRunSelectedControl, { props: { carePhase: 'discharged', recordRefs } })
    await clickAndConfirmRunSelected(wrapper)
    expect(wrapper.emitted('results-updated')).toHaveLength(1)
    expect(wrapper.emitted('completed')).toBeUndefined()
  })

  it('连续读取失败不当作后台结果已结束，也不刷新临床结果', async () => {
    vi.useFakeTimers()
    mocks.createJob.mockResolvedValue({ success: true, data: { id: 'network', status: 'queued' } })
    mocks.getJob.mockResolvedValue({ success: false, message: '网络不可用' })
    const wrapper = mount(QcRunSelectedControl, { props: { carePhase: 'inpatient', recordRefs } })
    await clickAndConfirmRunSelected(wrapper)
    await vi.advanceTimersByTimeAsync(6000)
    await flushPromises()
    expect(mocks.getJob).toHaveBeenCalledTimes(3)
    expect(wrapper.emitted('results-updated')).toBeUndefined()
    expect(wrapper.emitted('completed')).toBeUndefined()
  })

  it('本地病历未命中时明确提示先同步，不自动扩大质控范围', async () => {
    mocks.createJob.mockResolvedValue({
      success: false,
      message: '当前筛选条件下没有可执行病历',
    })
    const wrapper = mount(QcRunSelectedControl, {
      props: { carePhase: 'inpatient', recordRefs: [recordRefs[0]!] },
    })

    await clickAndConfirmRunSelected(wrapper)
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(mocks.createJob).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('当前筛选条件下没有可执行病历')
    expect(wrapper.text()).toContain('系统设置')
    expect(mocks.getJob).not.toHaveBeenCalled()
  })
})
