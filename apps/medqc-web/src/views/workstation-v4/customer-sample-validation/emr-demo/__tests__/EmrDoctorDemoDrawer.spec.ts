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
    'documentOnly',
    'showLocationFeedback',
    'feedbackAvailable',
    'sourceView',
    'lazyResultDocuments',
    'jobId',
    'recordRef',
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
        'data-lazy': String(Boolean(props.lazyResultDocuments)),
        'data-feedback-available': String(Boolean(props.feedbackAvailable)),
        'data-show-location-feedback': String(Boolean(props.showLocationFeedback)),
      })
  },
})

const DrawerStub = defineComponent({
  name: 'ADrawer',
  props: ['open'],
  setup(props, { slots }) {
    return () => (props.open ? h('div', { class: 'a-drawer-stub' }, slots.default?.()) : null)
  },
})

import EmrDoctorDemoDrawer from '../EmrDoctorDemoDrawer.vue'
import QCRecordResultComparisonDrawer from '../../QCRecordResultComparisonDrawer.vue'

const FOCUS = {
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

function makeReadyPayload(
  overrides: Partial<SingleRecordQcResultPayload> = {},
): SingleRecordQcResultPayload {
  return {
    schema_version: 'lx0609-single-record-result-v1',
    state: 'ready',
    reason_code: 'ok',
    record_ref: 'rec_0123456789abcdef01234567',
    job_id: 'job-emr-demo-1',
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

describe('EmrDoctorDemoDrawer', () => {
  beforeEach(() => {
    window.localStorage.clear()
    vi.clearAllMocks()
  })

  afterEach(() => {
    window.localStorage.clear()
  })

  it('mounts with preloaded result, hides internal rule codes, forwards locate hooks, and runs appeal -> reject -> toast闭环', async () => {
    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: {
        open: true,
        focus: FOCUS,
        preloadedResult: makeReadyPayload(),
        preloadedRecordRef: 'rec_0123456789abcdef01234567',
      },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()

    // 自动注册局部助手，屏蔽全局“问数”悬浮入口
    expect(hasLocalAssistant.value).toBe(true)
    expect(mockGetLatestRecordResult).not.toHaveBeenCalled()

    const wb = wrapper.get('[data-testid="workbench-stub"]')
    expect(wb.attributes('data-source-view')).toBe('saved')
    expect(wb.attributes('data-lazy')).toBe('true')
    expect(wb.attributes('data-feedback-available')).toBe('false')
    expect(wb.attributes('data-show-location-feedback')).toBe('true')

    // 仅展示 2 条 non_compliant，且不暴露内部 LX0609 编码
    const cards = wrapper.findAll('[data-testid="emr-issue-card"]')
    expect(cards).toHaveLength(2)
    expect(wrapper.text()).not.toContain('LX0609-08-01-02')
    expect(wrapper.text()).toContain('出院带药与处方一致性')

    // 出院带药双按钮与普通规则定位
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

    // 通过顶栏演示控台模拟质控端驳回 -> 弹出气泡 + 未读数增加 + 状态回到待处理
    await wrapper.get('[data-testid="emr-demo-console-toggle"]').trigger('click')
    await wrapper.get('[data-testid="emr-demo-action-reject"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="emr-floating-toast"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="emr-metric-open"]').text()).toBe('2')
    expect(wrapper.get('[data-testid="emr-metric-unread"]').text()).toBe('2')

    // 点击气泡立即处理 -> 切到消息提醒并定位问题
    await wrapper.get('[data-testid="emr-floating-toast-open"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="emr-floating-toast"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="emr-notification-item"]').length).toBeGreaterThanOrEqual(2)

    // 关闭抽屉后释放局部助手占用
    await wrapper.setProps({ open: false })
    await nextTick()
    expect(hasLocalAssistant.value).toBe(false)
    wrapper.unmount()
  })

  it('keeps EMR documents readable on technical_error, passes previous as second arg, and validates read_only previous_valid before showing history banner', async () => {
    mockGetLatestRecordResult
      .mockResolvedValueOnce({
        success: true,
        data: {
          schema_version: 'lx0609-single-record-result-v1',
          state: 'technical_error',
          reason_code: 'capture_failed',
          failure_stage: 'material_capture',
          record_ref: 'rec_0123456789abcdef01234567',
          job_id: 'job-failed-1',
          expected_rule_count: 33,
          result_rule_count: 0,
          is_complete: false,
          items: [],
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: makeReadyPayload({
          job_id: 'job-prev-valid',
          result_view: 'previous_valid',
          read_only: true,
        }),
      })

    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: { open: true, focus: FOCUS },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()

    // 失败时仍以 current 模式保留左侧病历可读，不把整个 EMR 替换为报错页
    const wb = wrapper.get('[data-testid="workbench-stub"]')
    expect(wb.attributes('data-source-view')).toBe('current')
    expect(wb.attributes('data-lazy')).toBe('false')
    expect(wrapper.find('[data-testid="emr-state-technical-error"]').exists()).toBe(true)

    // 点击切换上一次有效结果 -> 必须通过第二个实参传递 previous_valid 与 anchorJobId
    await wrapper.get('[data-testid="emr-load-previous-valid"]').trigger('click')
    await flushPromises()

    expect(mockGetLatestRecordResult).toHaveBeenNthCalledWith(
      2,
      {
        instituteId: FOCUS.instituteId,
        patientId: FOCUS.patientId,
        visitId: FOCUS.visitId,
      },
      {
        resultView: 'previous_valid',
        anchorJobId: 'job-failed-1',
      },
    )
    expect(wrapper.find('[data-testid="emr-previous-valid-banner"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="emr-issue-card"]')).toHaveLength(2)
    expect(wrapper.get('[data-testid="workbench-stub"]').attributes('data-source-view')).toBe('saved')
    wrapper.unmount()
  })

  it('refuses to show history banner when previous_valid response fails version/read_only validation', async () => {
    mockGetLatestRecordResult
      .mockResolvedValueOnce({
        success: true,
        data: {
          schema_version: 'lx0609-single-record-result-v1',
          state: 'technical_error',
          reason_code: 'capture_failed',
          failure_stage: 'material_capture',
          record_ref: 'rec_0123456789abcdef01234567',
          job_id: 'job-failed-1',
          expected_rule_count: 33,
          result_rule_count: 0,
          is_complete: false,
          items: [],
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: makeReadyPayload({
          job_id: 'job-failed-1',
          result_view: 'latest',
          read_only: false,
        }),
      })

    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: { open: true, focus: FOCUS },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()
    await wrapper.get('[data-testid="emr-load-previous-valid"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="emr-previous-valid-banner"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-state-technical-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('历史结果版本无法确认')
    expect(wrapper.get('[data-testid="workbench-stub"]').attributes('data-source-view')).toBe('current')
    wrapper.unmount()
  })

  it('rejects previous_valid response with invalid or missing record_ref without falling back to focus.recordRef', async () => {
    for (const badRef of ['invalid-ref-format', '']) {
      vi.clearAllMocks()
      mockGetLatestRecordResult
        .mockResolvedValueOnce({
          success: true,
          data: {
            schema_version: 'lx0609-single-record-result-v1',
            state: 'technical_error',
            reason_code: 'capture_failed',
            failure_stage: 'material_capture',
            record_ref: 'rec_0123456789abcdef01234567',
            job_id: 'job-failed-1',
            expected_rule_count: 33,
            result_rule_count: 0,
            is_complete: false,
            items: [],
          },
        })
        .mockResolvedValueOnce({
          success: true,
          data: makeReadyPayload({
            job_id: 'job-prev-valid',
            result_view: 'previous_valid',
            read_only: true,
            record_ref: badRef,
          }),
        })

      const wrapper = mount(EmrDoctorDemoDrawer, {
        props: { open: true, focus: FOCUS },
        global: {
          stubs: {
            'a-drawer': DrawerStub,
            QCRecordCompareWorkbench: WorkbenchStub,
            HospitalLoading: true,
          },
        },
      })
      await flushPromises()
      await wrapper.get('[data-testid="emr-load-previous-valid"]').trigger('click')
      await flushPromises()

      expect(wrapper.find('[data-testid="emr-previous-valid-banner"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="emr-state-technical-error"]').exists()).toBe(true)
      expect(wrapper.get('[data-testid="emr-previous-lookup-notice"]').text()).toContain(
        '缺少有效的服务端授权引用',
      )
      const wb = wrapper.get('[data-testid="workbench-stub"]')
      expect(wb.attributes('data-source-view')).toBe('current')
      expect(wb.attributes('data-job-id')).toBe('')
      expect(wb.attributes('data-record-ref')).toBe('')
      wrapper.unmount()
    }
  })

  it('preserves latest technical_error status when previous_valid lookup returns 404', async () => {
    mockGetLatestRecordResult
      .mockResolvedValueOnce({
        success: true,
        data: {
          schema_version: 'lx0609-single-record-result-v1',
          state: 'technical_error',
          reason_code: 'capture_failed',
          failure_stage: 'material_capture',
          record_ref: 'rec_0123456789abcdef01234567',
          job_id: 'job-failed-1',
          expected_rule_count: 33,
          result_rule_count: 0,
          is_complete: false,
          items: [],
        },
      })
      .mockResolvedValueOnce({
        success: false,
        status: 404,
        message: 'Not Found',
      })

    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: { open: true, focus: FOCUS },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()
    await wrapper.get('[data-testid="emr-load-previous-valid"]').trigger('click')
    await flushPromises()

    // 不可把已知的最近取材失败覆盖成“尚未执行质控”
    expect(wrapper.find('[data-testid="emr-state-not-found"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-state-technical-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('病历资料准备失败')
    expect(wrapper.get('[data-testid="emr-previous-lookup-notice"]').text()).toContain(
      '暂无可查看的历史结果',
    )
    wrapper.unmount()
  })

  it('clears Case A jobId and authorizedRecordRef while Case B result is still loading so identities never mix', async () => {
    let resolveCaseB: ((value: unknown) => void) | undefined
    mockGetLatestRecordResult.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCaseB = resolve
        }),
    )

    const focusA = {
      ...FOCUS,
      visitId: 'VISIT-A',
      patientId: 'PAT-A',
      recordRef: 'rec_aaaaaaaaaaaaaaaaaaaaaaaa',
    }
    const focusB = {
      ...FOCUS,
      visitId: 'VISIT-B',
      patientId: 'PAT-B',
      recordRef: 'rec_bbbbbbbbbbbbbbbbbbbbbbbb',
    }

    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: {
        open: true,
        focus: focusA,
        preloadedResult: makeReadyPayload({
          job_id: 'job-A',
          record_ref: 'rec_aaaaaaaaaaaaaaaaaaaaaaaa',
        }),
        preloadedRecordRef: 'rec_aaaaaaaaaaaaaaaaaaaaaaaa',
      },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()

    const wbA = wrapper.get('[data-testid="workbench-stub"]')
    expect(wbA.attributes('data-visit-id')).toBe('VISIT-A')
    expect(wbA.attributes('data-job-id')).toBe('job-A')
    expect(wbA.attributes('data-record-ref')).toBe('rec_aaaaaaaaaaaaaaaaaaaaaaaa')

    // 关闭 A 再打开 B（B 请求保持挂起）
    await wrapper.setProps({ open: false, preloadedResult: null, preloadedRecordRef: '' })
    await nextTick()
    await wrapper.setProps({
      open: true,
      focus: focusB,
      preloadedResult: null,
      preloadedRecordRef: '',
    })
    await nextTick()

    // 等待 B 响应期间绝不可出现“B 的 visitId + A 的 jobId/recordRef”错配下传
    expect(wrapper.find('[data-testid="workbench-stub"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="emr-state-loading"]').exists()).toBe(true)

    // B 响应返回后，文书组件只收到 B 的完整三键 + B 的任务与授权引用
    resolveCaseB?.({
      success: true,
      data: makeReadyPayload({
        job_id: 'job-B',
        record_ref: 'rec_bbbbbbbbbbbbbbbbbbbbbbbb',
      }),
    })
    await flushPromises()

    const wbB = wrapper.get('[data-testid="workbench-stub"]')
    expect(wbB.attributes('data-visit-id')).toBe('VISIT-B')
    expect(wbB.attributes('data-job-id')).toBe('job-B')
    expect(wbB.attributes('data-record-ref')).toBe('rec_bbbbbbbbbbbbbbbbbbbbbbbb')
    expect(wbB.attributes('data-source-view')).toBe('saved')
    wrapper.unmount()
  })

  it('renders not_found guide cleanly while loading current EMR documents', async () => {
    mockGetLatestRecordResult.mockResolvedValueOnce({
      success: true,
      data: {
        schema_version: 'lx0609-single-record-result-v1',
        state: 'not_found',
        reason_code: 'not_found',
        record_ref: '',
        job_id: '',
        expected_rule_count: 0,
        result_rule_count: 0,
        is_complete: false,
        items: [],
      },
    })

    const wrapper = mount(EmrDoctorDemoDrawer, {
      props: { open: true, focus: FOCUS },
      global: {
        stubs: {
          'a-drawer': DrawerStub,
          QCRecordCompareWorkbench: WorkbenchStub,
          HospitalLoading: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="emr-state-not-found"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="workbench-stub"]').attributes('data-source-view')).toBe('current')
    wrapper.unmount()
  })
})

describe('QCRecordResultComparisonDrawer EMR demo opt-in guard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockGetLatestRecordResult.mockResolvedValue({
      success: true,
      data: makeReadyPayload(),
    })
  })

  it('hides EMR demo entry by default and emits open-emr-demo only when showEmrDemoEntry is true', async () => {
    const baseStubs = {
      'a-drawer': defineComponent({
        props: ['open'],
        setup(props, { slots }) {
          return () =>
            props.open
              ? h('div', [h('div', slots.title?.()), h('div', slots.default?.())])
              : null
        },
      }),
      'a-result': true,
      QCRecordCompareWorkbench: WorkbenchStub,
      MedicalRecordContextBanner: true,
      QcDiagnosticExport: true,
      HospitalLoading: true,
      RecordViewCloseIcon: true,
    }

    const defaultWrapper = mount(QCRecordResultComparisonDrawer, {
      props: { open: true, focus: FOCUS, loadJobMetadata: false },
      global: { stubs: baseStubs },
    })
    await flushPromises()
    expect(defaultWrapper.find('[data-testid="comparison-open-emr-demo"]').exists()).toBe(false)
    defaultWrapper.unmount()

    const optInWrapper = mount(QCRecordResultComparisonDrawer, {
      props: { open: true, focus: FOCUS, loadJobMetadata: false, showEmrDemoEntry: true },
      global: { stubs: baseStubs },
    })
    await flushPromises()
    const btn = optInWrapper.find('[data-testid="comparison-open-emr-demo"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    const emitted = optInWrapper.emitted('open-emr-demo')
    expect(emitted).toHaveLength(1)
    expect(emitted?.[0]?.[0]).toMatchObject({
      focus: FOCUS,
      authorizedRecordRef: 'rec_0123456789abcdef01234567',
    })
    optInWrapper.unmount()
  })
})
