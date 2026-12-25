import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { computed, reactive, ref } from 'vue'

import RecordPoolPreviewPanel from '../components/workbench/RecordPoolPreviewPanel.vue'
import type { WorkbenchRow } from '../components/workbench/BatchTablePanel.vue'

const controllerState = reactive({
  itemLoading: false,
  poolLoading: false,
  records: [] as Array<{ id: string; match_status?: string }>,
  total: 0,
  currentScopeDescription:
    '当前列表展示的是去重后的真实病历池，共 25 份病历；本页 15 份中已关联 15 份，可按全量或选定 LX0609 质控点发起验证。',
  tableEmptyText: '当前筛选条件下没有样本。可以放宽覆盖类型、匹配状态或关闭“仅首批”后重新查询。',
})

vi.mock('../customer-sample-validation/useCustomerSampleValidationController', () => ({
  useCustomerSampleValidationController: () => {
    const emptyRef = ref(false)
    const emptyArr = ref([])
    const emptyNull = ref(null)
    const emptyStr = ref('')
    const noop = () => undefined
    return {
      initialConfigLoading: emptyRef,
      activeCopyDiffContext: emptyNull,
      activeRecord: emptyNull,
      addEditableCopyDocument: noop,
      addEditableCopyOrderDocument: noop,
      allLuxianRuleIds: emptyArr,
      backlogBucketCardClass: () => '',
      backlogBucketTagClass: () => '',
      batchJobDetail: emptyNull,
      batchJobDebugLoading: emptyRef,
      batchJobDebugSnapshot: emptyNull,
      batchJobLoading: emptyRef,
      batchResultOpen: emptyRef,
      bundleStatusHint: () => '',
      bundleStatusLabel: () => '',
      cancelBatchJobLoading: emptyRef,
      clearLuxianRuleScope: noop,
      clearSelectedRecords: noop,
      closeBatchDrawer: noop,
      closeCustomerSampleGuide: noop,
      closeEditableCopyDrawer: noop,
      closeLuxianAggregateDrawer: noop,
      closeRecordResultComparison: noop,
      Compass: { template: '<span />' },
      confirmCancelBatchJob: noop,
      confirmDeletePool: noop,
      coverageLabel: () => '',
      coverageOptions: [],
      currentCustomerSampleGuideStep: ref({ title: '', description: '' }),
      currentQcTask: emptyNull,
      currentQcTaskLoading: emptyRef,
      currentScopeDescription: computed(() => controllerState.currentScopeDescription),
      CUSTOMER_TEST_POOL_ID: 'customer-test',
      customerSampleGuideOpen: emptyRef,
      customerSampleGuideStepIndex: ref(0),
      customerSampleGuideSteps: [],
      customerSampleGuideTargetClass: () => '',
      CustomerSampleQcTaskStatusBar: { template: '<div />' },
      customerSampleTourCardStyle: ref({}),
      deletingPoolIds: ref(new Set<string>()),
      detailOpen: emptyRef,
      dismissSyncStatusBar: noop,
      editableCopyActiveDocument: emptyNull,
      editableCopyDiffSummary: emptyNull,
      editableCopyDocumentFilter: emptyStr,
      editableCopyDocumentGroups: emptyArr,
      editableCopyDocumentQuery: emptyStr,
      editableCopyDraft: emptyNull,
      editableCopyEnabledDocumentCount: ref(0),
      editableCopyFilteredDocuments: emptyArr,
      editableCopyIsDeepCloneMode: emptyRef,
      editableCopyLoading: emptyRef,
      editableCopyNewDocumentType: emptyStr,
      editableCopyOpen: emptyRef,
      editableCopyOrderTypeFilter: ref('long'),
      editableCopyOrderFilters: ref({}),
      editableCopyOrderRows: emptyArr,
      editableCopyScopedOrderRows: emptyArr,
      editableCopyReadonly: emptyRef,
      editableCopySaveAndRunLoading: emptyRef,
      editableCopySaving: emptyRef,
      editableCopySavingMessage: emptyStr,
      editableCopySourceRecord: emptyNull,
      editableCopyVisibleOrderRows: emptyArr,
      exactReviewAcceptance: emptyNull,
      exactReviewBacklogBuckets: emptyArr,
      exactReviewError: emptyStr,
      exactReviewLoading: emptyRef,
      exactReviewReasonTags: emptyArr,
      exactReviewStatusCards: emptyArr,
      expandedLuxianRuleFamilyKeys: emptyArr,
      fetchBatchJobDebugSnapshot: noop,
      FilePlus2: { template: '<span />' },
      filters: ref({
        query: '',
        coverageType: undefined,
        matchStatus: undefined,
        includeInBatch: false,
      }),
      formatEditableCopyDocumentMeta: () => '',
      formatEditableCopyOrderGroupMeta: () => '',
      getBatchJobStatusTagClass: () => '',
      getBatchJobStatusText: () => '',
      goToCustomerSampleGuideStep: noop,
      goToNextCustomerSampleGuideStep: noop,
      goToPreviousCustomerSampleGuideStep: noop,
      handleCancelBatchJob: noop,
      handleDownloadTemplate: noop,
      handleExportBatchReport: noop,
      handleExportCurrentTask: noop,
      handleFilterChange: noop,
      handleHospitalizationSync: noop,
      handleImportFileSelect: noop,
      handleImportPool: noop,
      handleInternalDiagnosticChange: noop,
      handleLuxianScopeToggle: noop,
      handleMoreActionKey: noop,
      handlePoolChange: noop,
      handlePoolManagementSearch: noop,
      handleRetrySync: noop,
      handleReviewBatchResult: noop,
      handleReviewCurrentTask: noop,
      handleRuleSetChange: noop,
      handleRunPool: noop,
      handleSearchRecords: noop,
      handleSyncPoolRecords: noop,
      History: { template: '<span />' },
      hospitalizationPreviewMetrics: emptyArr,
      hospitalizationScopeNeedsDischargeRange: emptyRef,
      hospitalizationScopeOptions: [],
      hospitalizationSyncCanSubmit: emptyRef,
      hospitalizationSyncDepartmentOptions: [],
      hospitalizationSyncForm: ref({}),
      hospitalizationSyncModalOpen: emptyRef,
      hospitalizationSyncOkText: ref('确定'),
      hospitalizationSyncPreview: emptyNull,
      hospitalizationSyncPreviewError: emptyStr,
      hospitalizationSyncPreviewLoading: emptyRef,
      hospitalizationSyncSubmitting: emptyRef,
      importFileList: emptyArr,
      importForm: ref({}),
      importingPool: emptyRef,
      importModalOpen: emptyRef,
      importWorkflow: emptyNull,
      importWorkflowSteps: emptyArr,
      InboxOutlined: { template: '<span />' },
      internalDiagnosticExpanded: emptyRef,
      internalDiagnosticKeys: emptyArr,
      isAllLuxianRulesSelected: emptyRef,
      isEditableCopyDocumentGroupExpanded: () => false,
      isEditableCopyDocumentModified: () => false,
      isEditableOrderDocument: () => false,
      isLastCustomerSampleGuideStep: emptyRef,
      isLuxian0609Mode: emptyRef,
      isLuxianScopeExpanded: emptyRef,
      isSyncedOnlyValidationMode: emptyRef,
      itemColumns: [],
      itemLoading: computed(() => controllerState.itemLoading),
      loadManagedPools: noop,
      loadRecords: noop,
      luxianAggregateActionText: () => '',
      luxianAggregateErrorMessage: emptyStr,
      luxianAggregateHeadline: emptyStr,
      luxianAggregateItemPriorityClass: () => '',
      luxianAggregateLoading: emptyRef,
      luxianAggregateOpen: emptyRef,
      luxianAggregateResultOverview: ref({
        nonCompliant: 0,
        review: 0,
        dataGap: 0,
        notApplicable: 0,
      }),
      luxianAggregateResultSummary: () => '',
      luxianAggregateSortedJobs: emptyArr,
      luxianAggregateStatusChips: () => [],
      luxianRuleFamilies: emptyArr,
      LuxianRuleScopePanel: { template: '<div />' },
      luxianScopeHelperText: emptyStr,
      luxianScopeModeText: emptyStr,
      mainRuleSets: emptyArr,
      managedPools: emptyArr,
      matchLoading: emptyRef,
      matchStatusHint: () => '',
      matchStatusLabel: () => '',
      matchStatusOptions: [],
      openBatchJob: noop,
      openCurrentTaskResult: noop,
      openCustomerSampleGuide: noop,
      openLuxianAggregateChildJob: noop,
      openPatientDoctorWorkstation: noop,
      openPoolManagement: noop,
      openSyncDetailDrawer: noop,
      openTaskHistoryPage: noop,
      openTestRecordDrawer: noop,
      paginationConfig: computed(() => ({
        current: 1,
        pageSize: 15,
        total: controllerState.total,
      })),
      parallelOptions: [],
      poolDeletionDisabled: () => false,
      poolJobStatusLabel: () => '',
      poolLoading: computed(() => controllerState.poolLoading),
      poolManagementLoading: emptyRef,
      poolManagementOpen: emptyRef,
      poolManagementPagination: ref({ total: 0 }),
      poolManagementQuery: emptyStr,
      poolOptions: emptyArr,
      QCRecordResultComparisonDrawer: { template: '<div />' },
      QCReviewDrawer: { template: '<div />' },
      ReadonlyMedicalDocumentContent: { template: '<div />' },
      recordResultComparisonFocus: emptyNull,
      recordResultComparisonOpen: emptyRef,
      records: computed(() => controllerState.records),
      recordsLoadError: emptyStr,
      recordScopeHint: () => '',
      refreshHospitalizationScopePreview: noop,
      refreshLuxianAggregateJobs: noop,
      removeEditableCopyDocument: noop,
      resetFilters: noop,
      resetImportForm: noop,
      resolveEditableOrderTypeLabel: () => '',
      resolveRecordResultFocus: noop,
      reviewBatchJobLoadingId: emptyStr,
      reviewDrawerRecord: emptyNull,
      reviewDrawerVisible: emptyRef,
      rowSelection: ref({}),
      ruleSetCardClass: () => '',
      ruleSetDirectoryFallbackActive: emptyRef,
      ruleSetScopeLabel: () => '全量',
      runButtonDisabled: ref(true),
      runButtonText: ref('请先选择病历'),
      runLoading: emptyRef,
      runOptions: ref({ maxParallelRecords: 4 }),
      runPoolMatch: noop,
      saveEditableCopy: noop,
      scrollToLuxianScope: noop,
      selectEditableCopyDocument: noop,
      selectEditableCopyOrderGroup: noop,
      selectedLuxianCustomerRuleIds: emptyArr,
      selectedLuxianFamilyCount: ref(0),
      selectedPool: emptyNull,
      selectedPoolId: ref('pool-1'),
      selectedRecordStats: ref({ selectedCount: 0, runnableCount: 0, blockedCount: 0 }),
      selectedRuleSet: emptyNull,
      selectedRuleSetCoverageChips: emptyArr,
      selectedRuleSetRuleCountText: ref('0'),
      selectedRunScopeSummary: emptyStr,
      selectLuxianRuleFamily: noop,
      SemanticRulesBatchResultDrawer: { template: '<div />' },
      Settings2: { template: '<span />' },
      showSyncStatusBar: emptyRef,
      startSyntheticCaseFromGuide: noop,
      summarizeRecordScope: () => '',
      summaryCards: ref([
        { label: '样本总数', value: 25 },
        { label: '已匹配病历', value: 25 },
      ]),
      syncCustomerStepText: emptyStr,
      syncDetailDrawerOpen: emptyRef,
      syncHospitalizationSummary: emptyStr,
      syncJobDetail: emptyNull,
      syncJobStatusColor: emptyStr,
      syncJobStatusText: emptyStr,
      syncLoading: emptyRef,
      syncProgress: ref(0),
      syncRecordProgress: emptyStr,
      syncResolvedStats: emptyNull,
      syncResultNotice: emptyStr,
      syncStatusBar: ref({}),
      tableEmptyText: computed(() => controllerState.tableEmptyText),
      testRecordDocumentTypeOptions: [],
      toggleAllLuxianRuleFamilies: noop,
      toggleEditableCopyDocumentGroup: noop,
      toggleInternalDiagnostic: noop,
      toggleLuxianRule: noop,
      toggleLuxianRuleFamilyExpanded: noop,
      Trash2: { template: '<span />' },
      workflowSteps: emptyArr,
    }
  },
}))

import CustomerSampleValidationView from '../CustomerSampleValidationView.vue'

function makeRow(overrides: Partial<WorkbenchRow> = {}): WorkbenchRow {
  return {
    id: 'V-1001',
    recordKey: '["H1","P1","V-1001"]',
    instituteId: 'H1',
    patientId: 'P1',
    visitId: 'V-1001',
    patientName: '张建国',
    patientSex: '男',
    patientAge: 62,
    department: '心血管内科',
    stageStatus: '待质控',
    riskReason: '—',
    admissionDate: '2026-11-10',
    dischargeDate: '2026-11-18',
    hospitalizationStatus: 'discharged',
    updatedAt: '2026-11-18',
    isDemo: false,
    ...overrides,
  }
}

function createRouterPlugin(push: ReturnType<typeof vi.fn>) {
  return {
    install(app: { config: { globalProperties: Record<string, unknown> } }) {
      app.config.globalProperties.$router = { push }
      app.config.globalProperties.$route = { fullPath: '/workstation-v5/worklist' }
    },
  }
}

describe('RecordPoolPreviewPanel 底部 2+1 按钮布局', () => {
  it('同时存在医生工作台、查看病历与质控此病历时启用 2+1 布局，保持顺序、testid 与交互事件', async () => {
    const push = vi.fn()
    const wrapper = mount(RecordPoolPreviewPanel, {
      props: {
        row: makeRow(),
        allowRunQc: true,
        qcLoading: false,
      },
      global: {
        plugins: [createRouterPlugin(push)],
      },
    })

    const footer = wrapper.get('.pool-preview__actions')
    expect(footer.classes()).toContain('pool-preview__actions--two-plus-one')

    const buttons = footer.findAll('button')
    expect(buttons.map((b) => b.attributes('data-testid'))).toEqual([
      'record-pool-preview-open',
      'record-pool-preview-workstation',
      'record-pool-preview-qc',
    ])
    expect(buttons[2].classes()).toContain('pool-preview__action--primary')

    await wrapper.get('[data-testid="record-pool-preview-open"]').trigger('click')
    expect(wrapper.emitted('open-record')).toEqual([['["H1","P1","V-1001"]']])

    await wrapper.get('[data-testid="record-pool-preview-workstation"]').trigger('click')
    expect(push).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-testid="record-pool-preview-qc"]').trigger('click')
    expect(wrapper.emitted('run-qc')).toEqual([['["H1","P1","V-1001"]']])

    await wrapper.setProps({ qcLoading: true })
    const qcBtn = wrapper.get('[data-testid="record-pool-preview-qc"]')
    expect(qcBtn.attributes('disabled')).toBeDefined()
    expect(qcBtn.attributes('aria-busy')).toBe('true')
    expect(qcBtn.text()).toContain('创建中…')

    wrapper.unmount()
  })

  it('仅有 1–2 个按钮时不启用 2+1 堆叠类，自然撑满无空列', () => {
    const push = vi.fn()
    // 场景 A：allowRunQc = false，剩 查看病历 + 医生工作台
    const twoSecondary = mount(RecordPoolPreviewPanel, {
      props: { row: makeRow(), allowRunQc: false },
      global: { plugins: [createRouterPlugin(push)] },
    })
    expect(twoSecondary.get('.pool-preview__actions').classes()).not.toContain(
      'pool-preview__actions--two-plus-one',
    )
    expect(twoSecondary.findAll('.pool-preview__actions button')).toHaveLength(2)
    twoSecondary.unmount()

    // 场景 B：缺少 instituteId（不可跳转医生工作台），剩 查看病历 + 质控此病历
    const noWorkstation = mount(RecordPoolPreviewPanel, {
      props: { row: makeRow({ instituteId: undefined }), allowRunQc: true },
      global: { plugins: [createRouterPlugin(push)] },
    })
    expect(noWorkstation.get('.pool-preview__actions').classes()).not.toContain(
      'pool-preview__actions--two-plus-one',
    )
    expect(noWorkstation.findAll('.pool-preview__actions button')).toHaveLength(2)
    noWorkstation.unmount()

    // 场景 C：仅剩 查看病历 1 个按钮
    const singleBtn = mount(RecordPoolPreviewPanel, {
      props: { row: makeRow({ instituteId: undefined }), allowRunQc: false },
      global: { plugins: [createRouterPlugin(push)] },
    })
    expect(singleBtn.get('.pool-preview__actions').classes()).not.toContain(
      'pool-preview__actions--two-plus-one',
    )
    expect(singleBtn.findAll('.pool-preview__actions button')).toHaveLength(1)
    singleBtn.unmount()
  })
})

describe('CustomerSampleValidationView 病历池说明收敛与 loading 不叠加空态', () => {
  function mountCustomerSampleView() {
    return mount(CustomerSampleValidationView, {
      global: {
        stubs: {
          'a-button': { template: '<button><slot /></button>' },
          'a-dropdown': { template: '<div><slot /></div>' },
          'a-select': true,
          'a-input': true,
          'a-input-search': true,
          'a-switch': true,
          'a-spin': { template: '<div><slot /></div>' },
          'a-collapse': true,
          'a-collapse-panel': true,
          'a-modal': true,
          'a-drawer': true,
          'a-textarea': true,
          'a-table': {
            name: 'ATableStub',
            props: ['loading', 'dataSource'],
            template:
              '<div data-testid="customer-table-stub" :data-loading="String(Boolean(loading))"><slot name="emptyText" /></div>',
          },
          Empty: {
            name: 'Empty',
            props: ['description'],
            template: '<div data-testid="customer-table-empty">{{ description }}</div>',
          },
          MedicalOrderFilterBar: true,
          HospitalLoading: true,
          RecordViewCloseIcon: true,
          ReadonlyMedicalRecordHeader: true,
        },
      },
    })
  }

  it('loading 态不渲染空态提示文案，加载完成后才显示空态并展示精简说明', async () => {
    controllerState.itemLoading = true
    controllerState.poolLoading = false
    controllerState.records = []
    controllerState.total = 0

    const wrapper = mountCustomerSampleView()

    // loading 态：只渲染占位容器，绝不渲染空态文案
    expect(wrapper.get('[data-testid="customer-table-stub"]').attributes('data-loading')).toBe(
      'true',
    )
    expect(wrapper.find('[data-testid="customer-sample-table-loading-placeholder"]').exists()).toBe(
      true,
    )
    expect(wrapper.find('.ant-empty').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('当前筛选条件下没有样本')

    // 取消加载且无数据时，才显示空态文案
    controllerState.itemLoading = false
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.ant-empty').exists()).toBe(true)
    expect(wrapper.get('.ant-empty-description').text()).toContain('当前筛选条件下没有样本')

    // 有数据时，头部展示精简非截断说明（不再渲染重复副标题），并保留完整 title
    controllerState.records = Array.from({ length: 15 }, (_, idx) => ({
      id: `R-${idx}`,
      match_status: 'matched',
    }))
    controllerState.total = 25
    await wrapper.vm.$nextTick()

    const scopeSummary = wrapper.get('[data-testid="customer-sample-scope-summary"]')
    expect(scopeSummary.text()).toBe(
      '共 25 份病历；本页 15 份中已关联 15 份，可按全量或选定 LX0609 质控点发起验证。',
    )
    expect(scopeSummary.attributes('title')).toBe(scopeSummary.text())
    expect(wrapper.text()).not.toContain('搜索、筛选并勾选病历后发起当前模式的质控任务。')

    wrapper.unmount()
  })
})
