import { defineComponent, h, reactive } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type {
  BatchJobRecordIdentity,
  BatchJobRecordResultPayload,
} from '@/services/sichuan-rule-workspace-service'
import type { SichuanBatchIssueItem, SichuanBatchJob } from '@/views/workstation-v4/semantic-rules/types'

const mocks = vi.hoisted(() => ({
  auth: {
    isAuthenticated: true,
    user: {
      id: 'qc-manager-syn',
      institute_id: 'SYN-HOSP',
      department: '质控科',
      is_active: true,
      is_demo_account: false,
      roles: ['qc_manager'],
    },
    userRoles: ['qc_manager'],
    initialize: vi.fn(),
  },
  getBatchJob: vi.fn(),
  getNotificationQcResult: vi.fn(),
  getBatchJobDebugSnapshot: vi.fn(),
  getRecordIdentities: vi.fn(),
  getRecordResult: vi.fn(),
  exportBatchJob: vi.fn(),
  reviewBatchJob: vi.fn(),
  getResultTrace: vi.fn(),
  evaluateRule: vi.fn(),
}))

vi.mock('@/stores/auth', () => ({ useAuthStore: () => mocks.auth }))
vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  getSichuanWorkspaceBatchJob: mocks.getBatchJob,
  getNotificationQcResult: mocks.getNotificationQcResult,
  getSichuanWorkspaceBatchJobDebugSnapshot: mocks.getBatchJobDebugSnapshot,
  getSichuanWorkspaceBatchJobRecordIdentities: mocks.getRecordIdentities,
  getSichuanWorkspaceBatchJobRecordResult: mocks.getRecordResult,
  exportSichuanWorkspaceBatchJob: mocks.exportBatchJob,
  reviewSichuanWorkspaceBatchJob: mocks.reviewBatchJob,
  getSichuanWorkspaceBatchJobResultTrace: mocks.getResultTrace,
  evaluateSichuanRuleForVisit: mocks.evaluateRule,
}))

import realAppRouter from '@/router'

function recordRefOf(seq: number): string {
  return `rec_syn_${String(seq).padStart(2, '0')}`
}

function buildSyntheticIdentities(total = 94): BatchJobRecordIdentity[] {
  return Array.from({ length: total }, (_, idx) => {
    const seq = idx + 1
    return {
      record_ref: recordRefOf(seq),
      sequence: seq,
      inpatient_no: `SYN${String(10000 + seq)}`,
      department: seq % 2 === 0 ? '合成内科' : '合成外科',
      doctor: `合成医师${seq}`,
      admission_date: '2026-11-01',
      discharge_date: '2026-11-08',
    }
  })
}

function buildSynthetic25IssuesAcross21Records(): SichuanBatchIssueItem[] {
  // 25 条确定问题分布在 21 份病例中（前 4 份各 2 条，第 5-21 份各 1 条），其余 73 份病例零确定问题。
  const items: SichuanBatchIssueItem[] = []
  for (let seq = 1; seq <= 21; seq += 1) {
    const count = seq <= 4 ? 2 : 1
    for (let k = 1; k <= count; k += 1) {
      const ruleCode = k === 1 ? 'LX0609-01-01-01' : 'LX0609-08-01-05'
      items.push({
        rule_id: ruleCode,
        rule_code: ruleCode,
        rule_name: k === 1 ? '入院记录24小时内完成' : '出院记录诊疗经过完整',
        record_ref: recordRefOf(seq),
        status: 'non_compliant',
        canonical_status: 'non_compliant',
        result_status: 'non_compliant',
        is_compliant: false,
        conclusion: `合成确定问题-${seq}-${k}`,
        findings: `合成确定问题-${seq}-${k}`,
        suggestion: '请核对并补充病历记录',
      })
    }
  }
  return items
}

function buildSynthetic22FailuresAcross20PartialRecords() {
  // 94 份病例：1..74 完整（各 83 项），75..92 各缺 1 项（18 份），93..94 各缺 2 项（2 份），合计 22 项未完成。
  const failures: Array<Record<string, unknown>> = []
  for (let seq = 75; seq <= 92; seq += 1) {
    failures.push({
      record_ref: recordRefOf(seq),
      rule_id: 'LX0609-08-02-02',
      status: 'technical_error',
      reason_code: 'model_invalid_output',
      error_category: 'model_output',
      error_phase: 'evaluate_document',
      retryable: false,
    })
  }
  for (const seq of [93, 94]) {
    failures.push(
      {
        record_ref: recordRefOf(seq),
        rule_id: 'LX0609-08-02-02',
        status: 'technical_error',
        reason_code: 'model_invalid_output',
        error_category: 'model_output',
        error_phase: 'evaluate_document',
        retryable: false,
      },
      {
        record_ref: recordRefOf(seq),
        rule_id: 'LX0609-08-02-01',
        status: 'technical_error',
        reason_code: 'model_transport_error',
        error_category: 'model_connection',
        error_phase: 'evaluate_document',
        retryable: true,
      },
    )
  }
  return failures
}

function buildSyntheticCaseResult(
  jobId: string,
  recordRef: string,
  options: {
    enabledCount: number
    pausedCount: number
    confirmedIssues: number
    failedRules: Array<{
      rule_id: string
      reason_code: string
      error_category: string
      error_phase: string
      retryable: boolean
    }>
  },
): BatchJobRecordResultPayload {
  const items: SichuanBatchIssueItem[] = []
  for (let i = 1; i <= options.enabledCount; i += 1) {
    const isIssue = i <= options.confirmedIssues
    const status = isIssue ? 'non_compliant' : i <= options.confirmedIssues + 10 ? 'compliant' : 'data_gap'
    const ruleId = `LX0609-${String(Math.floor((i - 1) / 10) + 1).padStart(2, '0')}-01-${String(((i - 1) % 10) + 1).padStart(2, '0')}`
    items.push({
      rule_id: ruleId,
      rule_code: ruleId,
      rule_name: `合成启用规则-${i}`,
      record_ref: recordRef,
      status,
      canonical_status: status,
      result_status: status,
      is_compliant: status === 'compliant',
      conclusion: isIssue ? `合成问题-${i}` : status === 'compliant' ? `合成合规-${i}` : `合成待核-${i}`,
      findings: isIssue ? `合成问题-${i}` : status === 'compliant' ? `合成合规-${i}` : `合成待核-${i}`,
    })
  }
  for (let p = 1; p <= options.pausedCount; p += 1) {
    const ruleId = `LX0609-12-09-${String(p).padStart(2, '0')}`
    items.push({
      rule_id: ruleId,
      rule_code: ruleId,
      rule_name: `合成暂停占位-${p}`,
      record_ref: recordRef,
      status: 'not_executed',
      canonical_status: 'not_executed',
      result_status: 'not_executed',
      is_compliant: false,
      conclusion: '规则暂未启用',
      findings: '规则暂未启用',
    })
  }
  const totalSaved = options.enabledCount + options.pausedCount
  const failedRuleIds = options.failedRules.map((item) => item.rule_id)
  return {
    schema_version: 'lx0609-single-record-result-v1',
    state: 'ready',
    data_origin: failedRuleIds.length === 0 ? 'canonical_result_envelope' : 'saved_partial_task',
    record_ref: recordRef,
    job_id: jobId,
    rule_set_key: 'luxian_0609_qc_v1',
    items,
    expected_rule_count: 83,
    execution_rule_count: 52,
    result_rule_count: totalSaved,
    completed_rule_count: totalSaved,
    executable_result_count: options.enabledCount,
    paused_placeholder_count: options.pausedCount,
    confirmed_issue_count: options.confirmedIssues,
    is_complete: failedRuleIds.length === 0,
    execution_status: failedRuleIds.length === 0 ? 'completed' : 'partial_failed',
    missing_rule_ids: failedRuleIds,
    failed_rule_ids: failedRuleIds,
    failed_rule_count: failedRuleIds.length,
    failed_rules: options.failedRules,
  }
}

function buildPartial94Job(jobId: string): SichuanBatchJob {
  const items = buildSynthetic25IssuesAcross21Records()
  const failedRecords = buildSynthetic22FailuresAcross20PartialRecords()
  return {
    id: jobId,
    draft_id: 'luxian_0609_qc_v1',
    rule_code: 'LX0609',
    rule_name: '泸县0609质控点验证 v1',
    rule_set_key: 'luxian_0609_qc_v1',
    rule_set_name: '泸县0609质控点验证 v1',
    scene: 'final',
    scope: 'final',
    status: 'failed',
    total_records: 94,
    success_count: 74,
    failed_count: 20,
    customer_rule_count: 83,
    execution_rule_count: 52,
    issue_records: 21,
    compliant_records: 0,
    total_tokens: 0,
    total_processing_time: 120,
    created_at: '2026-12-10T01:00:00Z',
    finished_at: '2026-12-10T01:20:00Z',
    items,
    failed_records: failedRecords as SichuanBatchJob['failed_records'],
    summary: {
      total_records: 94,
      success_count: 74,
      failed_count: 20,
      issue_records: 21,
      compliant_records: 0,
      total_tokens: 0,
      total_processing_time: 120,
      execution_status: 'partial_failed',
      complete_record_count: 74,
      partial_record_count: 20,
      customer_rule_count: 83,
      execution_rule_count: 52,
      executable_result_count: 4866,
      completed_rule_count: 7780,
      failed_rule_count: 22,
      confirmed_issue_count: 25,
      progress: { processed_records: 94, total_records: 94 },
      automatic_failed_rule_retry: {
        status: 'exhausted',
        should_retry: false,
        completed_attempts: 2,
        max_attempts: 2,
        remaining_failure_count: 22,
      },
    },
  }
}

async function mountRealQcTaskRoute(fullPath: string) {
  // 直接复用正式路由表中的 WorkstationV5QcTaskDetail 路由定义（path + component + props + meta）
  const resolved = realAppRouter.resolve(fullPath)
  const taskRecord = resolved.matched.find((record) => record.name === 'WorkstationV5QcTaskDetail')
  expect(taskRecord).toBeDefined()
  expect(taskRecord?.props).toEqual({ default: { entryMode: 'task' } })

  const memoryRouter = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/workstation-v5/qc-task',
        name: taskRecord!.name,
        component: taskRecord!.components!.default,
        props: taskRecord!.props.default,
        meta: taskRecord!.meta,
      },
      { path: '/workstation-v5/:pathMatch(.*)*', component: defineComponent({ template: '<div />' }) },
    ],
  })

  await memoryRouter.push(fullPath)
  await memoryRouter.isReady()

  const wrapper = mount(
    defineComponent({
      name: 'RealRouteHost',
      setup: () => () => h(RouterView),
    }),
    {
      global: {
        plugins: [memoryRouter],
        stubs: {
          'a-drawer': {
            props: ['open'],
            template: '<div v-if="open" data-testid="real-drawer-host"><slot /></div>',
          },
          'a-button': { template: '<button type="button"><slot /></button>' },
          'a-dropdown': { template: '<div><slot /></div>' },
          'a-menu': { template: '<div><slot /></div>' },
          'a-menu-item': { template: '<div><slot /></div>' },
          'a-tag': { template: '<span><slot /></span>' },
          'a-result': {
            props: ['title', 'subTitle'],
            template: '<div data-testid="route-error">{{ title }} {{ subTitle }}<slot name="extra" /></div>',
          },
          'a-empty': { template: '<div><slot /></div>' },
          'a-modal': true,
          'a-collapse': true,
          'a-collapse-panel': true,
          'a-table': true,
          'a-input': true,
          'a-select': true,
          'a-switch': true,
          'a-radio-group': true,
          'a-radio-button': true,
          'a-pagination': true,
          'a-progress': true,
          'a-spin': true,
          QcRemediationCopyToggle: true,
          HospitalLoading: true,
        },
      },
    },
  )

  await flushPromises()
  return { wrapper, router: memoryRouter }
}

beforeEach(() => {
  vi.resetAllMocks()
  mocks.auth = reactive({
    isAuthenticated: true,
    user: {
      id: 'qc-manager-syn',
      institute_id: 'SYN-HOSP',
      department: '质控科',
      is_active: true,
      is_demo_account: false,
      roles: ['qc_manager'],
    },
    userRoles: ['qc_manager'],
    initialize: vi.fn(),
  })
  mocks.getBatchJobDebugSnapshot.mockResolvedValue({ success: true, data: null })
})

describe('真实路由 /workstation-v5/qc-task 历史批量任务部分完成与病例读回回归', () => {
  it('94 份部分完成任务展示权威计数并支持点击读回 83/82/81 项三类病例（含零确定问题完整病例）', async () => {
    const jobId = 'syn-job-94-partial'
    const identities = buildSyntheticIdentities(94)
    const job = buildPartial94Job(jobId)

    const caseResultsByRef: Record<string, BatchJobRecordResultPayload> = {
      [recordRefOf(1)]: buildSyntheticCaseResult(jobId, recordRefOf(1), {
        enabledCount: 52,
        pausedCount: 31,
        confirmedIssues: 2,
        failedRules: [],
      }),
      // 第 30 份：零确定问题、完整 83 项（52 正式启用 + 31 暂停占位），不在 25 条问题投影中
      [recordRefOf(30)]: buildSyntheticCaseResult(jobId, recordRefOf(30), {
        enabledCount: 52,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [],
      }),
      // 第 75 份：零确定问题、缺 1 项（82 项已保存：51 正式启用 + 31 暂停占位）
      [recordRefOf(75)]: buildSyntheticCaseResult(jobId, recordRefOf(75), {
        enabledCount: 51,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [
          {
            rule_id: 'LX0609-08-02-02',
            reason_code: 'model_invalid_output',
            error_category: 'model_output',
            error_phase: 'evaluate_document',
            retryable: false,
          },
        ],
      }),
      // 第 93 份：零确定问题、缺 2 项（81 项已保存：50 正式启用 + 31 暂停占位）
      [recordRefOf(93)]: buildSyntheticCaseResult(jobId, recordRefOf(93), {
        enabledCount: 50,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [
          {
            rule_id: 'LX0609-08-02-02',
            reason_code: 'model_invalid_output',
            error_category: 'model_output',
            error_phase: 'evaluate_document',
            retryable: false,
          },
          {
            rule_id: 'LX0609-08-02-01',
            reason_code: 'model_transport_error',
            error_category: 'model_connection',
            error_phase: 'evaluate_document',
            retryable: true,
          },
        ],
      }),
    }

    mocks.getBatchJob.mockResolvedValue({ success: true, data: job })
    mocks.getRecordIdentities.mockResolvedValue({ success: true, data: { items: identities } })
    mocks.getRecordResult.mockImplementation(async (reqJobId: string, reqRecordRef: string) => {
      // 模拟真实异步网络延迟，验证首次点击未缓存病例不会在首个 GET 返回前触发二次请求
      await new Promise((resolve) => setTimeout(resolve, 10))
      const payload = caseResultsByRef[reqRecordRef]
      if (!payload || reqJobId !== jobId) {
        return { success: false, message: '未找到本轮病例结果' }
      }
      return { success: true, data: payload }
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    await new Promise((resolve) => setTimeout(resolve, 25))
    await flushPromises()

    expect(mocks.getBatchJob).toHaveBeenCalledWith(jobId)
    expect(mocks.getRecordIdentities).toHaveBeenCalledWith(jobId)

    // 1. 同一页权威摘要、标题、概览徽标与计数校验
    const pageText = wrapper.text()
    expect(pageText).toContain('质控部分完成')
    expect(pageText).toContain('已处理 94/94 份')
    expect(pageText).toContain('74 份结果齐全')
    expect(pageText).toContain('20 份部分完成')
    expect(pageText).toContain('正式启用 52 条规则')
    expect(pageText).toContain('应返回 4,888 个规则项')
    expect(pageText).toContain('正式启用规则已返回 4,866 项')
    expect(pageText).toContain('22 项未完成')
    expect(pageText).toContain('确定问题 25 条')
    expect(pageText).not.toContain('已保存 25 条结果')
    expect(pageText).not.toContain('任务未完成，已保存的结果保留')
    expect(wrapper.find('.result-review-status-chip').text()).toBe('质控部分完成')
    expect(wrapper.find('.result-review-status-chip').text()).not.toContain('执行失败')
    expect(wrapper.get('[data-testid="batch-task-failure"] h3').text()).toBe('质控部分完成')
    expect(wrapper.get('[data-testid="batch-result-metrics"]').text()).toContain('确定问题25条')
    expect(wrapper.get('[data-testid="partial-failure-notice"]').text()).toContain('4,866 项')
    expect(wrapper.get('[data-testid="partial-failure-notice"]').text()).not.toContain('7780')

    // 2. 切换“全部 94”，验证零确定问题病例不被 25 条问题投影挡住
    expect(wrapper.get('[data-testid="record-review-scope-issues"]').text()).toContain('有问题 21')
    expect(wrapper.get('[data-testid="record-review-scope-all"]').text()).toContain('全部 94')
    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()

    // 2a. 点开第 30 份：零确定问题、83 项完整病例（断言首次点击只发一次 GET）
    await wrapper.get('[data-testid="record-review-record-30"]').trigger('click')
    await new Promise((resolve) => setTimeout(resolve, 25))
    await flushPromises()
    expect(
      mocks.getRecordResult.mock.calls.filter(([, ref]) => ref === recordRefOf(30)),
    ).toHaveLength(1)
    expect(mocks.getRecordResult).toHaveBeenCalledWith(jobId, recordRefOf(30))
    const summary30 = wrapper.get('[data-testid="record-review-job-record-summary"]')
    expect(summary30.attributes('data-job-id')).toBe(jobId)
    expect(summary30.attributes('data-record-ref')).toBe(recordRefOf(30))
    expect(wrapper.get('[data-testid="record-review-completeness-badge"]').text()).toBe('结果齐全')
    expect(summary30.text()).toContain('已保存 83/83 项')
    expect(summary30.text()).toContain('正式启用 52/52 项')
    expect(summary30.text()).toContain('暂停占位 31 项')
    expect(summary30.text()).toContain('未完成 0 项')
    expect(summary30.text()).toContain('确定问题 0 条')
    expect(wrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="record-review-tab-compliant"]').text()).toContain('合格 10')
    expect(wrapper.get('[data-testid="record-review-tab-data_gap"]').text()).toContain('需补资料 42')
    expect(wrapper.get('[data-testid="record-review-tab-paused"]').text()).toContain('暂停占位 31')
    expect(wrapper.find('[data-testid="record-review-tab-pending"]').exists()).toBe(false)
    await wrapper.get('[data-testid="record-review-tab-paused"]').trigger('click')
    expect(wrapper.findAll('.record-review__item')).toHaveLength(31)
    expect(wrapper.text()).not.toContain('未完成判定 31')

    // 2b. 点开第 75 份：零确定问题、82 项且缺 1 条的部分完成病例（首次点击只发一次 GET）
    await wrapper.get('[data-testid="record-review-record-75"]').trigger('click')
    await new Promise((resolve) => setTimeout(resolve, 25))
    await flushPromises()
    expect(
      mocks.getRecordResult.mock.calls.filter(([, ref]) => ref === recordRefOf(75)),
    ).toHaveLength(1)
    expect(mocks.getRecordResult).toHaveBeenCalledWith(jobId, recordRefOf(75))
    const summary75 = wrapper.get('[data-testid="record-review-job-record-summary"]')
    expect(summary75.attributes('data-job-id')).toBe(jobId)
    expect(summary75.attributes('data-record-ref')).toBe(recordRefOf(75))
    expect(wrapper.get('[data-testid="record-review-completeness-badge"]').text()).toBe('部分完成')
    expect(summary75.text()).toContain('已保存 82/83 项')
    expect(summary75.text()).toContain('正式启用 51/52 项')
    expect(summary75.text()).toContain('暂停占位 31 项')
    expect(summary75.text()).toContain('未完成 1 项')
    const failed75 = wrapper.get('[data-testid="record-review-failed-rules"]')
    expect(failed75.text()).toContain('LX0609-08-02-02')
    expect(failed75.text()).toContain('模型响应不符合合同')
    expect(failed75.text()).toContain('model_invalid_output')

    // 2c. 点开第 93 份：零确定问题、81 项且缺 2 条的部分完成病例（首次点击只发一次 GET）
    await wrapper.get('[data-testid="record-review-record-93"]').trigger('click')
    await new Promise((resolve) => setTimeout(resolve, 25))
    await flushPromises()
    expect(
      mocks.getRecordResult.mock.calls.filter(([, ref]) => ref === recordRefOf(93)),
    ).toHaveLength(1)
    expect(mocks.getRecordResult).toHaveBeenCalledWith(jobId, recordRefOf(93))
    const summary93 = wrapper.get('[data-testid="record-review-job-record-summary"]')
    expect(summary93.attributes('data-job-id')).toBe(jobId)
    expect(summary93.attributes('data-record-ref')).toBe(recordRefOf(93))
    expect(wrapper.get('[data-testid="record-review-completeness-badge"]').text()).toBe('部分完成')
    expect(summary93.text()).toContain('已保存 81/83 项')
    expect(summary93.text()).toContain('正式启用 50/52 项')
    expect(summary93.text()).toContain('暂停占位 31 项')
    expect(summary93.text()).toContain('未完成 2 项')
    const failed93 = wrapper.get('[data-testid="record-review-failed-rules"]')
    expect(failed93.text()).toContain('未完成规则（2 项）')
    expect(failed93.text()).toContain('LX0609-08-02-02')
    expect(failed93.text()).toContain('model_invalid_output')
    expect(failed93.text()).toContain('LX0609-08-02-01')
    expect(failed93.text()).toContain('模型连接失败')
    expect(failed93.text()).toContain('model_transport_error')

    wrapper.unmount()
  }, 20_000)

  it('医生点开部分完成病例时只显示确定问题，不能看到诊断细节或把空结果当合规', async () => {
    mocks.auth.user.roles = ['doctor']
    mocks.auth.userRoles = ['doctor']
    const jobId = 'syn-job-94-doctor'
    mocks.getBatchJob.mockResolvedValue({ success: true, data: buildPartial94Job(jobId) })
    mocks.getRecordIdentities.mockResolvedValue({ success: true, data: { items: buildSyntheticIdentities(94) } })
    mocks.getRecordResult.mockImplementation(async (reqJobId: string, reqRecordRef: string) => ({
      success: true,
      data: {
        ...buildSyntheticCaseResult(reqJobId, reqRecordRef, {
          enabledCount: 50,
          pausedCount: 31,
          confirmedIssues: 0,
          failedRules: [],
        }),
        is_complete: false,
        execution_status: 'partial_failed',
        failed_rule_count: 2,
        failed_rule_ids: ['LX0609-08-02-02', 'LX0609-08-02-01'],
        items: [],
      },
    }))
    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="record-review-record-93"]').trigger('click')
    await flushPromises()
    expect(mocks.getRecordResult).toHaveBeenCalledWith(jobId, recordRefOf(93))
    expect(wrapper.text()).toContain('本次结果暂不可查看')
    expect(wrapper.text()).not.toMatch(/失败|模型|补跑|占位|已保存|正式启用|客户质控点：|待核实|全部通过|全部合规|未完成|本次未发现已确认的质控问题/u)
    expect(wrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
    wrapper.unmount()
  }, 20_000)

  it('对照：演示受限账号（仅展示确定问题）也能看到全部 94 份入口并读回零确定问题完整病例', async () => {
    mocks.auth.user = {
      id: 'demo-manager',
      institute_id: 'SYN-HOSP',
      department: '质控科',
      is_active: true,
      is_demo_account: true,
      roles: ['qc_manager'],
    }
    const jobId = 'syn-job-94-demo'
    const identities = buildSyntheticIdentities(94)
    const job = buildPartial94Job(jobId)
    job.failed_records = []
    mocks.getBatchJob.mockResolvedValue({ success: true, data: job })
    mocks.getRecordIdentities.mockResolvedValue({ success: true, data: { items: identities } })
    mocks.getRecordResult.mockImplementation(async (reqJobId: string, reqRecordRef: string) => ({
      success: true,
      data:
        reqRecordRef === recordRefOf(93)
          ? {
              ...buildSyntheticCaseResult(reqJobId, reqRecordRef, {
                enabledCount: 50,
                pausedCount: 31,
                confirmedIssues: 0,
                failedRules: [],
              }),
              is_complete: false,
              execution_status: 'partial_failed',
              failed_rule_count: 2,
              failed_rule_ids: [],
              failed_rules: [],
              missing_rule_ids: [],
              items: [],
            }
          : {
              ...buildSyntheticCaseResult(reqJobId, reqRecordRef, {
                enabledCount: 52,
                pausedCount: 31,
                confirmedIssues: 0,
                failedRules: [],
              }),
              items: [],
            },
    }))

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    expect(wrapper.find('.result-review-status-chip').text()).toBe('质控部分完成')
    expect(wrapper.text()).not.toContain('已保存 25 条结果')
    expect(wrapper.get('[data-testid="record-review-scope-all"]').text()).toContain('全部 94')
    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="record-review-record-30"]').trigger('click')
    await flushPromises()

    expect(mocks.getRecordResult).toHaveBeenCalledWith(jobId, recordRefOf(30))
    expect(wrapper.get('[data-testid="record-review-completeness-badge"]').text()).toBe('结果齐全')
    expect(wrapper.get('[data-testid="record-review-job-record-summary"]').text()).toContain('已保存 83/83 项')
    expect(wrapper.text()).toContain('本次未发现已确认的质控问题')
    expect(wrapper.text()).not.toContain('全部通过')

    // 演示账号查看缺 2 项病例：保留授权计数“未完成 2 项”，但不展示逐规则诊断明细
    await wrapper.get('[data-testid="record-review-record-93"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="record-review-job-record-summary"]').text()).toContain('未完成 2 项')
    expect(wrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
    wrapper.unmount()
  }, 20_000)

  it('对照：混批中单份病例全部规则失败或存在重复冲突时，不显示部分完成或结果齐全', async () => {
    const jobId = 'syn-job-mixed-edge-cases'
    const job = buildPartial94Job(jobId)
    mocks.getBatchJob.mockResolvedValue({ success: true, data: job })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(94) },
    })
    mocks.getRecordResult.mockImplementation(async (reqJobId: string, reqRecordRef: string) => {
      if (reqRecordRef === recordRefOf(80)) {
        // 整批部分完成，但该病例全部正式启用规则均失败（零有效结果）
        return {
          success: true,
          data: {
            state: 'ready',
            data_origin: 'saved_partial_task',
            job_id: reqJobId,
            record_ref: reqRecordRef,
            items: [],
            expected_rule_count: 83,
            execution_rule_count: 52,
            result_rule_count: 31,
            completed_rule_count: 31,
            executable_result_count: 0,
            paused_placeholder_count: 31,
            confirmed_issue_count: 0,
            is_complete: false,
            execution_status: 'failed',
            failed_rule_count: 52,
            failed_rule_ids: ['LX0609-08-02-02'],
            failed_rules: [
              {
                rule_id: 'LX0609-08-02-02',
                reason_code: 'model_timeout',
                error_category: 'model_timeout',
              },
            ],
          },
        }
      }
      if (reqRecordRef === recordRefOf(81)) {
        // 重复冲突规则校验失败，绝不能标为结果齐全
        return {
          success: true,
          data: {
            state: 'technical_error',
            reason_code: 'canonical_result_envelope_invalid',
            data_origin: 'canonical_result_envelope',
            job_id: reqJobId,
            record_ref: reqRecordRef,
            items: [],
            expected_rule_count: 83,
            execution_rule_count: 52,
            result_rule_count: 0,
            completed_rule_count: 0,
            executable_result_count: 0,
            paused_placeholder_count: 0,
            confirmed_issue_count: 0,
            is_complete: false,
            execution_status: 'failed',
            conflicting_rule_ids: ['LX0609-01-01-01'],
            failed_rule_count: 0,
            failed_rules: [],
          },
        }
      }
      if (reqRecordRef === recordRefOf(82)) {
        // 历史冻结规则范围缺失/损坏，展示受控“无法核验本轮规则范围”
        return {
          success: true,
          data: {
            state: 'technical_error',
            reason_code: 'saved_record_scope_invalid',
            data_origin: 'canonical_result_envelope',
            job_id: reqJobId,
            record_ref: reqRecordRef,
            items: [],
            expected_rule_count: 0,
            execution_rule_count: 0,
            result_rule_count: 0,
            completed_rule_count: 0,
            executable_result_count: 0,
            paused_placeholder_count: 0,
            confirmed_issue_count: 0,
            is_complete: false,
            execution_status: 'failed',
            failed_rule_count: 0,
            failed_rules: [],
          },
        }
      }
      return {
        success: true,
        data: buildSyntheticCaseResult(reqJobId, reqRecordRef, {
          enabledCount: 52,
          pausedCount: 31,
          confirmedIssues: 1,
          failedRules: [],
        }),
      }
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    expect(wrapper.find('.result-review-status-chip').text()).toBe('质控部分完成')

    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()

    // 全部规则失败的病例：显示“未形成有效结果”，不显示“部分完成”
    await wrapper.get('[data-testid="record-review-record-80"]').trigger('click')
    await flushPromises()
    const badge80 = wrapper.get('[data-testid="record-review-completeness-badge"]')
    expect(badge80.text()).toBe('未形成有效结果')
    expect(badge80.text()).not.toBe('部分完成')
    expect(badge80.classes()).toContain('mq-status--danger')

    // 重复冲突规则病例：显示“结果异常，待核验”，绝不标为“结果齐全”
    await wrapper.get('[data-testid="record-review-record-81"]').trigger('click')
    await flushPromises()
    const badge81 = wrapper.get('[data-testid="record-review-completeness-badge"]')
    expect(badge81.text()).toBe('结果异常，待核验')
    expect(badge81.text()).not.toBe('结果齐全')
    expect(badge81.classes()).toContain('mq-status--danger')

    // 冻结规则范围缺失/损坏病例：显示“无法核验本轮规则范围”，绝不标为“结果齐全”
    await wrapper.get('[data-testid="record-review-record-82"]').trigger('click')
    await flushPromises()
    const badge82 = wrapper.get('[data-testid="record-review-completeness-badge"]')
    expect(badge82.text()).toBe('无法核验本轮规则范围')
    expect(badge82.text()).not.toBe('结果齐全')
    expect(badge82.classes()).toContain('mq-status--danger')

    wrapper.unmount()
  }, 20_000)

  it('对照：仅有暂停占位且 executable_result_count=0 时仍显示执行失败', async () => {
    const jobId = 'syn-job-paused-only'
    mocks.getBatchJob.mockResolvedValue({
      success: true,
      data: {
        id: jobId,
        rule_code: 'LX0609',
        rule_name: '泸县0609质控点验证 v1',
        rule_set_key: 'luxian_0609_qc_v1',
        status: 'failed',
        total_records: 1,
        has_results: true,
        items: [],
        failed_records: Array.from({ length: 52 }, (_, i) => ({
          record_ref: recordRefOf(1),
          rule_id: `LX0609-01-01-${String((i % 9) + 1).padStart(2, '0')}`,
          reason_code: 'model_timeout',
          error_category: 'model_timeout',
        })),
        summary: {
          total_records: 1,
          success_count: 0,
          failed_count: 1,
          issue_records: 0,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 10,
          execution_status: 'partial_failed',
          complete_record_count: 0,
          partial_record_count: 1,
          customer_rule_count: 83,
          execution_rule_count: 52,
          executable_result_count: 0,
          completed_rule_count: 31,
          failed_rule_count: 52,
          confirmed_issue_count: 0,
        },
      },
    })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(1) },
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    expect(wrapper.find('.result-review-status-chip').text()).toBe('执行失败')
    expect(wrapper.get('[data-testid="batch-task-failure"] h3').text()).toBe('任务执行失败')
    expect(wrapper.text()).toContain('正式启用规则已返回 0 项，尚无有效结果')
    expect(wrapper.text()).not.toContain('质控部分完成')
    expect(wrapper.text()).not.toContain('已保留 31 项有效结果')
    wrapper.unmount()
  }, 20_000)

  it('对照：整批成功仍显示已完成，不展示失败摘要', async () => {
    const jobId = 'syn-job-completed'
    mocks.getBatchJob.mockResolvedValue({
      success: true,
      data: {
        id: jobId,
        rule_code: 'LX0609',
        rule_name: '泸县0609质控点验证 v1',
        rule_set_key: 'luxian_0609_qc_v1',
        status: 'completed',
        total_records: 2,
        success_count: 2,
        failed_count: 0,
        customer_rule_count: 83,
        execution_rule_count: 52,
        items: [],
        summary: {
          total_records: 2,
          success_count: 2,
          failed_count: 0,
          issue_records: 0,
          compliant_records: 2,
          total_tokens: 0,
          total_processing_time: 12,
          execution_status: 'completed',
          complete_record_count: 2,
          partial_record_count: 0,
          executable_result_count: 104,
          completed_rule_count: 166,
          failed_rule_count: 0,
          confirmed_issue_count: 0,
        },
      },
    })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(2) },
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    expect(wrapper.find('.result-review-status-chip').text()).toBe('已完成')
    expect(wrapper.find('[data-testid="batch-task-failure"]').exists()).toBe(false)
    wrapper.unmount()
  }, 20_000)

  it('对照：旧摘要缺逐病例分类和可执行项计数时仅展示可证实数字，不用 items.length 推算总结果', async () => {
    const jobId = 'syn-job-legacy-partial'
    mocks.getBatchJob.mockResolvedValue({
      success: true,
      data: {
        id: jobId,
        rule_code: 'LX0609',
        rule_name: '泸县0609质控点验证 v1',
        rule_set_key: 'luxian_0609_qc_v1',
        status: 'failed',
        total_records: 10,
        items: buildSynthetic25IssuesAcross21Records().slice(0, 3),
        failed_records: [
          {
            record_ref: recordRefOf(10),
            rule_id: 'LX0609-08-02-02',
            reason_code: 'model_timeout',
            error_category: 'model_timeout',
          },
        ],
        summary: {
          total_records: 10,
          success_count: 9,
          failed_count: 1,
          issue_records: 2,
          compliant_records: 0,
          total_tokens: 0,
          total_processing_time: 30,
          execution_status: 'partial_failed',
          completed_rule_count: 829,
          failed_rule_count: 1,
        },
      },
    })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(10) },
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    expect(wrapper.find('.result-review-status-chip').text()).toBe('质控部分完成')
    expect(wrapper.text()).toContain('共 10 份病历')
    expect(wrapper.text()).toContain('已保存 829 条规则记录')
    expect(wrapper.text()).toContain('1 项未完成')
    expect(wrapper.text()).not.toContain('已保存 3 条结果')
    expect(wrapper.text()).not.toContain('结果齐全')
    wrapper.unmount()
  }, 20_000)

  it('拒绝静默展示其他轮次或错配病例的读回响应', async () => {
    const jobId = 'syn-job-94-mismatch'
    mocks.getBatchJob.mockResolvedValue({ success: true, data: buildPartial94Job(jobId) })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(94) },
    })
    mocks.getRecordResult.mockResolvedValue({
      success: true,
      data: buildSyntheticCaseResult('other-newer-job', recordRefOf(30), {
        enabledCount: 52,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [],
      }),
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="record-review-record-30"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="record-review-job-record-summary"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="record-review-job-record-error"]').text()).toContain('不一致')
    wrapper.unmount()
  }, 20_000)

  it.each(['queued', 'running'] as const)(
    '对照：遗留自动补跑 %s 元数据不再误判为自动补跑中，统一显示质控部分完成',
    async (retryStatus) => {
      const jobId = `syn-job-auto-retry-${retryStatus}`
      const job = buildPartial94Job(jobId)
      job.summary = {
        ...job.summary!,
        automatic_failed_rule_retry: {
          status: retryStatus,
          should_retry: true,
          completed_attempts: 0,
          max_attempts: 2,
          remaining_failure_count: 22,
        },
      }
      mocks.getBatchJob.mockResolvedValue({ success: true, data: job })
      mocks.getRecordIdentities.mockResolvedValue({
        success: true,
        data: { items: buildSyntheticIdentities(94) },
      })

      const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
      expect(wrapper.find('.result-review-status-chip').text()).toBe('质控部分完成')
      expect(wrapper.get('[data-testid="batch-task-failure"] h3').text()).toBe('质控部分完成')
      expect(wrapper.text()).not.toContain('自动补跑中')
      expect(wrapper.text()).not.toContain('任务执行失败')
      expect(wrapper.text()).not.toContain('执行失败')
      wrapper.unmount()
    },
    20_000,
  )

  it('快切 A -> B -> A 且 B 先返回时，B 的结束不得提前清掉 A 的加载提示', async () => {
    const jobId = 'syn-job-fast-switch-aba'
    const job = buildPartial94Job(jobId)
    mocks.getBatchJob.mockResolvedValue({ success: true, data: job })
    mocks.getRecordIdentities.mockResolvedValue({
      success: true,
      data: { items: buildSyntheticIdentities(94) },
    })

    let resolveA!: (value: { success: boolean; data: BatchJobRecordResultPayload }) => void
    let resolveB!: (value: { success: boolean; data: BatchJobRecordResultPayload }) => void
    const promiseA = new Promise<{ success: boolean; data: BatchJobRecordResultPayload }>((r) => {
      resolveA = r
    })
    const promiseB = new Promise<{ success: boolean; data: BatchJobRecordResultPayload }>((r) => {
      resolveB = r
    })

    mocks.getRecordResult.mockImplementation(async (reqJobId: string, reqRecordRef: string) => {
      if (reqRecordRef === recordRefOf(30)) return promiseA
      if (reqRecordRef === recordRefOf(75)) return promiseB
      return {
        success: true,
        data: buildSyntheticCaseResult(reqJobId, reqRecordRef, {
          enabledCount: 52,
          pausedCount: 31,
          confirmedIssues: 1,
          failedRules: [],
        }),
      }
    })

    const { wrapper } = await mountRealQcTaskRoute(`/workstation-v5/qc-task?job_id=${jobId}`)
    await wrapper.get('[data-testid="record-review-scope-all"]').trigger('click')
    await flushPromises()

    // 1. 点击 A（seq 30），进入加载态
    await wrapper.get('[data-testid="record-review-record-30"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').exists()).toBe(true)

    // 2. 点击 B（seq 75），保持加载态
    await wrapper.get('[data-testid="record-review-record-75"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').exists()).toBe(true)

    // 3. 迅速切回 A（seq 30）：复用在途请求（不发第二次 GET），仍处于加载态
    await wrapper.get('[data-testid="record-review-record-30"]').trigger('click')
    await flushPromises()
    expect(
      mocks.getRecordResult.mock.calls.filter(([, ref]) => ref === recordRefOf(30)),
    ).toHaveLength(1)
    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').exists()).toBe(true)

    // 4. B 先于 A 返回：A 的加载提示必须保留，不能被 B 的 finally 提前清掉
    resolveB({
      success: true,
      data: buildSyntheticCaseResult(jobId, recordRefOf(75), {
        enabledCount: 51,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [
          {
            rule_id: 'LX0609-08-02-02',
            reason_code: 'model_invalid_output',
            error_category: 'model_output',
            error_phase: 'evaluate_document',
            retryable: false,
          },
        ],
      }),
    })
    await flushPromises()
    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="record-review-job-record-summary"]').exists()).toBe(false)

    // 5. A 返回后：加载提示消失，正确展示 A 的本轮完整摘要
    resolveA({
      success: true,
      data: buildSyntheticCaseResult(jobId, recordRefOf(30), {
        enabledCount: 52,
        pausedCount: 31,
        confirmedIssues: 0,
        failedRules: [],
      }),
    })
    await flushPromises()
    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').exists()).toBe(false)
    const summaryA = wrapper.get('[data-testid="record-review-job-record-summary"]')
    expect(summaryA.attributes('data-record-ref')).toBe(recordRefOf(30))
    expect(wrapper.get('[data-testid="record-review-completeness-badge"]').text()).toBe('结果齐全')
    wrapper.unmount()
  }, 20_000)
})
