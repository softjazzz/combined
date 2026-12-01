import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { hasLocalAssistant } from '../../../composables/useAssistantRegistry'
import type { SingleRecordQcResultPayload } from '../../single-record-result-model'

const mockGetLatestRecordResult = vi.fn()
const mockLocateRuleItem = vi.fn().mockResolvedValue(undefined)
const mockLocateEvidence = vi.fn().mockResolvedValue(undefined)
const mockOpenDischargePrescription = vi.fn().mockResolvedValue(undefined)
const mockOpenDischargeRecord = vi.fn().mockResolvedValue(undefined)

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  getLatestLuxian0609RecordResult: (...args: unknown[]) => mockGetLatestRecordResult(...args),
  exportLatestLuxian0609RecordResult: vi.fn(),
  getSichuanWorkspaceBatchJob: vi.fn(),
}))

vi.mock('ant-design-vue', () => ({
  message: {
    success: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
    error: vi.fn(),
  },
}))

const WorkbenchStub = defineComponent({
  name: 'QCRecordCompareWorkbench',
  props: [
    'visitId',
    'sourceView',
    'lazyResultDocuments',
    'jobId',
    'recordRef',
    'feedbackAvailable',
    'presentationMode',
  ],
  setup(props, { expose }) {
    expose({
      locateRuleItem: mockLocateRuleItem,
      locateEvidence: mockLocateEvidence,
      openDischargePrescription: mockOpenDischargePrescription,
      openDischargeRecord: mockOpenDischargeRecord,
    })
    return () =>
      h('div', {
        'data-testid': 'workbench-stub',
        'data-visit-id': props.visitId || '',
        'data-job-id': props.jobId || '',
        'data-record-ref': props.recordRef || '',
        'data-source-view': props.sourceView,
      })
  },
})

const DrawerStub = defineComponent({
  name: 'ADrawer',
  props: ['open'],
  setup(props, { slots }) {
    return () =>
      props.open
        ? h('div', { class: 'a-drawer-stub' }, [
            h('div', { class: 'a-drawer-stub-title' }, slots.title?.()),
            h('div', { class: 'a-drawer-stub-body' }, slots.default?.()),
          ])
        : null
  },
})

import QCRecordResultComparisonDrawer from '../../QCRecordResultComparisonDrawer.vue'

const FOCUS_A = {
  visitId: 'ZY20260418001',
  instituteId: 'inst-1',
  patientId: 'pat-1',
  recordId: 'rec-row-1',
  recordRef: 'rec_0123456789abcdef01234567',
  patientName: '张建国',
  patientSex: '男',
  patientAge: 68,
  admissionTime: '2026-04-18 15:00:00',
  dischargeTime: '2026-04-27 09:40:00',
  label: '张建国 · ZY20260418001',
}

const FOCUS_B = {
  ...FOCUS_A,
  visitId: 'ZY20260418002',
  patientId: 'pat-2',
  recordId: 'rec-row-2',
  recordRef: 'rec_fedcba9876543210fedcba98',
  patientName: '李秀英',
  label: '李秀英 · ZY20260418002',
}

function makeReadyPayload(
  overrides: Partial<SingleRecordQcResultPayload> = {},
): SingleRecordQcResultPayload {
  return {
    schema_version: 'lx0609-single-record-result-v1',
    state: 'ready',
    reason_code: 'ok',
    record_ref: 'rec_0123456789abcdef01234567',
    job_id: 'job-emr-inline-1',
    expected_rule_count: 33,
    result_rule_count: 33,
    is_complete: true,
    items: [
      {
        rule_id: 'LX0609-08-01-02',
        rule_name: '出院带药与处方一致性',
        source_document: '出院记录',
        status: 'non_compliant',
        conclusion: '出院记录带药与处方规格存在差异',
        suggestion: '请核对实际发药规格并修正出院记录',
        evidence: [
          {
            source_ref: 'src_0123456789abcdef01234567',
            source_type: 'discharge_record',
            source_label: '出院记录',
          },
        ],
      },
      {
        rule_id: 'LX0609-02-01-03',
        rule_name: '入院记录药物过敏史完整',
        source_document: '入院记录',
        status: 'non_compliant',
        conclusion: '现病史未明确记录药物过敏史',
        evidence: [
          {
            source_ref: 'src_abcdef0123456789abcdef01',
            source_type: 'admission_record',
            source_label: '入院记录',
          },
        ],
      },
      {
        rule_id: 'LX0609-01-01-01',
        rule_name: '主诉书写规范',
        source_document: '入院记录',
        status: 'compliant',
        conclusion: '符合规范',
      },
    ],
    ...overrides,
  }
}

const baseStubs = {
  'a-drawer': DrawerStub,
  'a-result': true,
  QCRecordCompareWorkbench: WorkbenchStub,
  MedicalRecordContextBanner: true,
  QcDiagnosticExport: true,
  HospitalLoading: true,
  RecordViewCloseIcon: true,
}

async function clickFloatingBall(wrapper: ReturnType<typeof mount>) {
  const ball = wrapper.get('[data-testid="emr-floating-ball"]')
  await ball.trigger('pointerdown', { pointerId: 1, clientX: 1200, clientY: 500 })
  await ball.trigger('pointerup', { pointerId: 1, clientX: 1200, clientY: 500 })
  await nextTick()
}

describe('QCRecordResultComparisonDrawer inline EMR floating widget', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    window.localStorage.clear()
    vi.clearAllMocks()
    mockGetLatestRecordResult.mockResolvedValue({
      success: true,
      data: makeReadyPayload(),
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    window.localStorage.clear()
  })

  async function waitForResultReady() {
    await flushPromises()
    vi.advanceTimersByTime(2100)
    await flushPromises()
    await nextTick()
  }

  it('hides floating ball by default and never renders a separate EMR drawer button', async () => {
    const wrapper = mount(QCRecordResultComparisonDrawer, {
      props: { open: true, focus: FOCUS_A, loadJobMetadata: false },
      global: { stubs: baseStubs },
    })
    await waitForResultReady()

    expect(wrapper.find('[data-testid="comparison-open-emr-demo"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-floating-ball"]').exists()).toBe(false)
    expect(hasLocalAssistant.value).toBe(false)
    wrapper.unmount()
  })

  it('renders a collapsed floating ball directly in the result view, opens the reminder popover on click, and completes locate + appeal + simulated feedback flow', async () => {
    const wrapper = mount(QCRecordResultComparisonDrawer, {
      props: {
        open: true,
        focus: FOCUS_A,
        loadJobMetadata: false,
        showEmrFloatingWidget: true,
      },
      global: { stubs: baseStubs },
    })
    await waitForResultReady()

    // 顶栏不再有跳转专门 EMR 页面的按钮，查看结果页直接呈现悬浮球并屏蔽全站悬浮球
    expect(wrapper.find('[data-testid="comparison-open-emr-demo"]').exists()).toBe(false)
    expect(hasLocalAssistant.value).toBe(true)
    expect(wrapper.find('[data-testid="emr-floating-ball"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="emr-floating-ball-pulse"]').exists()).toBe(false)
    // attentionCount = 待处理 2 + 初始未读质控通知 1 = 3
    expect(wrapper.get('[data-testid="emr-floating-ball-badge"]').text()).toBe('3')

    // 初始默认收起为悬浮球，不遮挡查看病历结果界面
    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(false)

    // 点击悬浮球展开「病案质控助手 · EMR 插件」提醒页面
    await clickFloatingBall(wrapper)
    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(true)
    const panel = wrapper.get('[data-testid="emr-floating-panel"]')

    // 仅展示 2 条确定不合规项，且不暴露内部 LX0609 编码
    const cards = wrapper.findAll('[data-testid="emr-issue-card"]')
    expect(cards).toHaveLength(2)
    expect(panel.text()).not.toContain('LX0609-08-01-02')
    expect(panel.text()).toContain('出院带药与处方一致性')

    // 出院带药双按钮与普通规则定位直接驱动查看结果页的 QCRecordCompareWorkbench
    await wrapper.get('[data-testid="emr-locate-discharge-record"]').trigger('click')
    expect(mockOpenDischargeRecord).toHaveBeenCalledTimes(1)
    await wrapper.get('[data-testid="emr-open-discharge-prescription"]').trigger('click')
    expect(mockOpenDischargePrescription).toHaveBeenCalledTimes(1)
    await wrapper.get('[data-testid="emr-locate-rule"]').trigger('click')
    expect(mockLocateRuleItem).toHaveBeenCalledTimes(1)

    // 发起申诉
    await cards[0].get('[data-testid="emr-open-appeal"]').trigger('click')
    await wrapper.get('[data-testid="emr-inline-form-input"]').setValue('患者院外自备药，未在院内开具')
    await wrapper.get('[data-testid="emr-inline-form-submit"]').trigger('submit')
    await nextTick()
    expect(wrapper.get('[data-testid="emr-metric-appealing"]').text()).toBe('1')

    // 通过底部「模拟质控端反馈」弹出菜单触发驳回 -> 弹旁侧提醒气泡 + 未读加一
    await wrapper.get('[data-testid="emr-demo-console-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="emr-demo-console-menu"]').exists()).toBe(true)
    await wrapper.get('[data-testid="emr-demo-action-reject"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="emr-demo-console-menu"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-floating-toast"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="emr-metric-open"]').text()).toBe('2')
    expect(wrapper.get('[data-testid="emr-metric-unread"]').text()).toBe('2')

    // 点击「收起悬浮窗并触发圆球提醒」-> 浮窗收起、气泡提醒仍在、点击立即处理重新打开提醒页
    await wrapper.get('[data-testid="emr-demo-console-toggle"]').trigger('click')
    await wrapper.get('[data-testid="emr-demo-action-collapse-ping"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-floating-toast"]').exists()).toBe(true)

    await wrapper.get('[data-testid="emr-floating-toast-open"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="emr-floating-toast"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="emr-notification-item"]').length).toBeGreaterThanOrEqual(2)

    // 关闭查看结果抽屉后释放局部助手占用
    await wrapper.setProps({ open: false })
    await nextTick()
    expect(hasLocalAssistant.value).toBe(false)
    wrapper.unmount()
  })

  it('collapses popover cleanly when switching to another record in the result drawer', async () => {
    mockGetLatestRecordResult
      .mockResolvedValueOnce({
        success: true,
        data: makeReadyPayload({
          job_id: 'job-a',
          record_ref: 'rec_0123456789abcdef01234567',
        }),
      })
      .mockResolvedValueOnce({
        success: true,
        data: makeReadyPayload({
          job_id: 'job-b',
          record_ref: 'rec_fedcba9876543210fedcba98',
          items: [
            {
              rule_id: 'LX0609-01-01-01',
              rule_name: '主诉书写规范',
              source_document: '入院记录',
              status: 'compliant',
              conclusion: '符合规范',
            },
          ],
        }),
      })

    const wrapper = mount(QCRecordResultComparisonDrawer, {
      props: {
        open: true,
        focus: FOCUS_A,
        loadJobMetadata: false,
        showEmrFloatingWidget: true,
      },
      global: { stubs: baseStubs },
    })
    await waitForResultReady()

    await clickFloatingBall(wrapper)
    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(true)

    // 切换到另一份无问题病历：浮窗自动收起为绿色洁净悬浮球
    await wrapper.setProps({ focus: FOCUS_B })
    await waitForResultReady()

    expect(wrapper.find('[data-testid="emr-floating-panel"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="emr-floating-ball"]').classes()).toContain('is-clean')
    expect(wrapper.find('[data-testid="emr-floating-ball-badge"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
