import { computed, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildEditableCopyDiffOps,
  buildPristineEditableDocumentIndex,
  formatEditableCopyDocumentMeta,
  resolveEditableDocumentInsertTable,
  resolveEditableDocumentSourceId,
  resolveEditableDocumentSourceTable,
} from '../editableCopyPresentation'
import { useCustomerSampleEditableCopyController } from '../useCustomerSampleEditableCopyController'
import { CUSTOMER_TEST_POOL_ID } from '../recordPresentation'
import type {
  EditableMedicalRecordDocument,
  ManualSamplePool,
  ManualSamplePoolRecord,
  ManualSampleValidationMode,
} from '../types'

const {
  message,
  Modal,
  loadCurrentMedicalRecord,
  createManualTestMedicalRecord,
  getEditableMedicalRecordDocuments,
  runManualSamplePool,
} = vi.hoisted(() => ({
  message: {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
  },
  Modal: {
    confirm: vi.fn(),
  },
  loadCurrentMedicalRecord: vi.fn(),
  createManualTestMedicalRecord: vi.fn(),
  getEditableMedicalRecordDocuments: vi.fn(),
  runManualSamplePool: vi.fn(),
}))

vi.mock('ant-design-vue', () => ({ message, Modal }))
vi.mock('@/services/current-medical-record', () => ({ loadCurrentMedicalRecord }))
vi.mock('@/services/manual-case-sample-service', () => ({
  createManualTestMedicalRecord,
  getEditableMedicalRecordDocuments,
  runManualSamplePool,
}))

function buildDoc(
  overrides: Partial<EditableMedicalRecordDocument> = {},
): EditableMedicalRecordDocument {
  return {
    key: 'admission-1',
    source_table: 'admission_record',
    source_document_id: 'DOC-ADM-1',
    document_type: 'admission_record',
    title: '入院记录',
    record_time: '2026-06-18 09:00:00',
    submit_time: '2026-06-18 09:10:00',
    content: '主诉：腹痛3天。',
    doctor_name: '陈医师',
    enabled: true,
    ...overrides,
  }
}

function buildRecord(overrides: Partial<ManualSamplePoolRecord> = {}): ManualSamplePoolRecord {
  return {
    id: 'rec-real-1',
    matched_institute_id: 'HOSP-01',
    matched_patient_id: 'PAT-1001',
    matched_visit_id: 'VIS-2001',
    patient_name: '张三',
    patient_sex: '男',
    patient_age: 58,
    mr_no: 'MR-2001',
    department: '普通外科',
    admission_time: '2026-06-18 07:02:00',
    discharge_time: '2026-06-26 08:31:00',
    match_status: 'matched',
    sync_status: 'synced',
    bundle_status: 'ready',
    coverage_types: ['llm_intrinsic'],
    candidate_rule_ids: ['LX0609-01-01-01'],
    document_scope_labels: [],
    issue_count: 1,
    issue_preview: [],
    issue_preview_text: '',
    sample_item_ids: ['item-real-1'],
    sample_items: [],
    ...overrides,
  }
}

function createController(options?: { poolId?: string }) {
  const poolId = options?.poolId ?? 'pool-real-1'
  const testPool: ManualSamplePool = {
    id: CUSTOMER_TEST_POOL_ID,
    name: '客户自建测试病历',
    source_file: '',
    source_sheet: '',
    scene: 'customer',
    created_by: 'tester',
    total_items: 1,
    llm_intrinsic_items: 0,
    programmatic_items: 0,
    unsupported_items: 0,
    matched_items: 1,
    ambiguous_items: 0,
    unmatched_items: 0,
    ready_items: 1,
  }
  const sourcePool: ManualSamplePool = {
    ...testPool,
    id: poolId,
    name: poolId === CUSTOMER_TEST_POOL_ID ? '客户自建测试病历' : '泸县真实样本池',
  }
  const pools = ref<ManualSamplePool[]>(
    poolId === CUSTOMER_TEST_POOL_ID ? [testPool] : [sourcePool, testPool],
  )
  const selectedPoolId = ref<string | undefined>(poolId)
  const selectedPool = ref<ManualSamplePool | undefined>(sourcePool)
  const selectedValidationMode = ref<ManualSampleValidationMode>('customer')
  const selectedRuleSetPayloadKey = computed(() => 'luxian_0609_qc_v1')
  const isLuxian0609Mode = computed(() => true)
  const selectedLuxianCustomerRuleIds = ref<string[]>(['LX0609-04-02-01'])

  const controller = useCustomerSampleEditableCopyController({
    selectedPool,
    selectedPoolId,
    pools,
    selectedValidationMode,
    selectedRuleSetPayloadKey,
    isLuxian0609Mode,
    selectedLuxianCustomerRuleIds,
    normalizeLuxianRuleIds: (ids) => [...ids],
    loadPools: vi.fn(async () => undefined),
    loadRecords: vi.fn(async () => undefined),
    openBatchJob: vi.fn(async () => undefined),
    loadLatestSyncJob: vi.fn(async () => undefined),
    restoreCurrentQcTaskForSelectedPool: vi.fn(async () => undefined),
    onPoolSwitched: vi.fn(async () => undefined),
  })

  return { controller, selectedPoolId }
}

describe('buildEditableCopyDiffOps', () => {
  it('returns empty diff_ops for a 0-diff fidelity clone and ignores equivalent datetime formatting', () => {
    const pristineDocs = [
      buildDoc({
        key: 'adm-1',
        source_table: 'admission_record',
        source_document_id: 'DOC-1',
        record_time: '2026-06-18 09:00:00',
      }),
      buildDoc({
        key: 'surg-1',
        source_table: 'surgery_record',
        source_document_id: 'DOC-2',
        document_type: 'surgery_record',
        title: '手术记录',
        record_time: '2026-06-20T14:30:00+08:00',
        content: '行腹腔镜胆囊切除术。',
      }),
    ]
    const pristineIndex = buildPristineEditableDocumentIndex(pristineDocs)
    const unchangedDraft = [
      { ...pristineDocs[0], record_time: '2026-06-18T09:00:00+08:00' },
      { ...pristineDocs[1] },
    ]

    const result = buildEditableCopyDiffOps(pristineIndex, unchangedDraft)
    expect(result.ops).toEqual([])
    expect(result.summary.deletedCount).toBe(0)
    expect(result.summary.updatedCount).toBe(0)
    expect(result.summary.insertedCount).toBe(0)
    expect(result.summary.totalChanges).toBe(0)
    expect(result.summary.modifiedKeys.size).toBe(0)
  })

  it('tracks delete (disabled or removed), minimal update patch, and insert with mapped CDM table', () => {
    const admission = buildDoc({
      key: 'adm-1',
      source_table: 'admission_record',
      source_document_id: 'DOC-ADM-1',
      title: '入院记录',
      record_time: '2026-06-18 09:00:00',
      content: '原入院记录正文',
    })
    const surgery = buildDoc({
      key: 'surg-1',
      source_table: 'surgery_record',
      source_document_id: 'DOC-SURG-1',
      document_type: 'surgery_record',
      title: '手术记录',
      record_time: '2026-06-20 10:00:00',
      content: '原手术记录正文',
    })
    const consultation = buildDoc({
      key: 'consult-1',
      source_table: 'consultation_record',
      source_document_id: 'DOC-CONS-1',
      document_type: 'consultation_record',
      title: '会诊记录',
      record_time: '2026-06-19 11:00:00',
      content: '原会诊记录正文',
    })
    const pristineIndex = buildPristineEditableDocumentIndex([admission, surgery, consultation])

    const draft: EditableMedicalRecordDocument[] = [
      // Modified content + record_time only (title untouched)
      {
        ...admission,
        record_time: '2026-06-19 15:00:00',
        content: '修改后的入院记录正文',
      },
      // Disabled -> delete (even if content was edited before disabling)
      {
        ...surgery,
        content: '删除前的临时草稿修改',
        enabled: false,
      },
      // Consultation completely removed from array -> delete
      // Newly added exam report -> insert into exam_item_report
      {
        key: 'new-exam-1',
        document_type: 'exam_report',
        title: '腹部CT检查报告',
        record_time: '2026-06-20T16:20',
        content: '影像所见：胆囊结石。',
        doctor_name: '王影像',
        enabled: true,
        is_new: true,
      },
      // Newly added blank/disabled doc -> ignored
      {
        key: 'new-ignored-1',
        document_type: 'daily_course_record',
        title: '空白病程',
        record_time: '2026-06-20T17:00',
        content: '   ',
        enabled: true,
        is_new: true,
      },
    ]

    const result = buildEditableCopyDiffOps(pristineIndex, draft)
    expect(result.invalidRecordTimeDoc).toBeUndefined()
    expect(result.summary.deletedCount).toBe(2)
    expect(result.summary.updatedCount).toBe(1)
    expect(result.summary.insertedCount).toBe(1)
    expect(result.summary.totalChanges).toBe(4)
    expect(result.summary.modifiedKeys.has('adm-1')).toBe(true)

    expect(result.ops).toEqual([
      {
        op: 'delete',
        table: 'surgery_record',
        source_document_id: 'DOC-SURG-1',
        document_title: '手术记录',
      },
      {
        op: 'delete',
        table: 'consultation_record',
        source_document_id: 'DOC-CONS-1',
        document_title: '会诊记录',
      },
      {
        op: 'update',
        table: 'admission_record',
        source_document_id: 'DOC-ADM-1',
        document_title: '入院记录',
        patch: {
          record_content: '修改后的入院记录正文',
          record_time: '2026-06-19T15:00:00+08:00',
        },
      },
      {
        op: 'insert',
        table: 'exam_item_report',
        row: {
          document_title: '腹部CT检查报告',
          record_content: '影像所见：胆囊结石。',
          record_time: '2026-06-20T16:20:00+08:00',
          submitter: '王影像',
        },
      },
    ])
  })

  it('supports title-only update, clearing record_time to null, fallback document_type/document_id, and deduplication', () => {
    const doc = buildDoc({
      key: 'course-1',
      source_table: undefined,
      source_document_id: undefined,
      document_id: 'FALLBACK-ID-1',
      document_type: 'daily_course_record',
      title: '日常病程记录',
      record_time: '2026-06-19 08:30:00',
      content: '病情稳定。',
    })
    expect(resolveEditableDocumentSourceTable(doc)).toBe('daily_course_record')
    expect(resolveEditableDocumentSourceId(doc)).toBe('FALLBACK-ID-1')
    expect(resolveEditableDocumentInsertTable({ document_type: 'medical_order' })).toBe(
      'inpat_nondrug_order',
    )
    expect(resolveEditableDocumentInsertTable({ document_type: 'lab_report' })).toBe(
      'labtest_item_report',
    )

    // Duplicate (table, source_document_id) should be deduplicated
    const duplicate = { ...doc, key: 'course-1-dup' }
    const pristineIndex = buildPristineEditableDocumentIndex([doc, duplicate])
    expect(pristineIndex.snapshots).toHaveLength(1)

    const updatedDraft = [
      {
        ...doc,
        title: '术后第一天病程记录',
        record_time: '',
      },
    ]
    const result = buildEditableCopyDiffOps(pristineIndex, updatedDraft)
    expect(result.ops).toEqual([
      {
        op: 'update',
        table: 'daily_course_record',
        source_document_id: 'FALLBACK-ID-1',
        document_title: '术后第一天病程记录',
        patch: {
          document_title: '术后第一天病程记录',
          record_time: null,
        },
      },
    ])
    expect(formatEditableCopyDocumentMeta(updatedDraft[0], { modified: true })).toContain('已修改')
  })

  it('flags invalid modified record_time for save validation', () => {
    const doc = buildDoc({ key: 'adm-1', record_time: '2026-06-18 09:00:00' })
    const pristineIndex = buildPristineEditableDocumentIndex([doc])
    const result = buildEditableCopyDiffOps(pristineIndex, [{ ...doc, record_time: 'not-a-date' }])
    expect(result.invalidRecordTimeDoc?.key).toBe('adm-1')
    expect(result.summary.updatedCount).toBe(1)
  })
})

describe('useCustomerSampleEditableCopyController deep_clone_diff integration', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getEditableMedicalRecordDocuments.mockResolvedValue({
      success: true,
      data: {
        documents: [
          buildDoc({
            key: 'adm-1',
            source_table: 'admission_record',
            source_document_id: 'DOC-ADM-1',
            title: '入院记录',
            record_time: '2026-06-18 09:00:00',
            content: '入院记录原文。',
          }),
          buildDoc({
            key: 'surg-1',
            source_table: 'surgery_record',
            source_document_id: 'DOC-SURG-1',
            document_type: 'surgery_record',
            title: '手术记录',
            record_time: '2026-06-20 10:00:00',
            content: '手术记录原文。',
          }),
        ],
      },
    })
    createManualTestMedicalRecord.mockResolvedValue({
      success: true,
      data: {
        visit_id: 'CUSTOMER_TEST_DEEP_1',
        mr_no: 'CUSTOMER_TEST_DEEP_1',
        patient_id: 'PAT_DEEP_1',
        inserted_tables: { admission_record: 1 },
        bundle_status: 'ready',
        clone_mode: 'deep_clone_diff',
        tables_copied_count: 18,
        rows_copied_count: 342,
        diff_receipt: [],
        item: {
          id: 'sample-deep-1',
          matched_institute_id: 'CUSTOMER_TEST',
          matched_patient_id: 'PAT_DEEP_1',
          matched_visit_id: 'CUSTOMER_TEST_DEEP_1',
        },
      },
    })
    runManualSamplePool.mockResolvedValue({
      success: true,
      data: { job_id: 'job-deep-1' },
    })
  })

  it('submits clone_mode=deep_clone_diff with diff_ops=[] for 0-diff fidelity clone and displays saving status', async () => {
    const { controller } = createController()
    let savingMessageDuringSave = ''
    createManualTestMedicalRecord.mockImplementationOnce(async () => {
      savingMessageDuringSave = controller.editableCopySavingMessage.value
      return {
        success: true,
        data: {
          visit_id: 'CUSTOMER_TEST_DEEP_0DIFF',
          mr_no: 'CUSTOMER_TEST_DEEP_0DIFF',
          patient_id: 'PAT_DEEP_0DIFF',
          inserted_tables: {},
          bundle_status: 'ready',
          clone_mode: 'deep_clone_diff',
          tables_copied_count: 22,
          rows_copied_count: 510,
          diff_receipt: [],
          item: {
            id: 'sample-deep-0diff',
            matched_institute_id: 'CUSTOMER_TEST',
            matched_patient_id: 'PAT_DEEP_0DIFF',
            matched_visit_id: 'CUSTOMER_TEST_DEEP_0DIFF',
          },
        },
      }
    })

    await controller.openEditableCopyDrawer(buildRecord())
    expect(controller.editableCopyIsDeepCloneMode.value).toBe(true)
    expect(controller.editableCopyDiffSummary.value.totalChanges).toBe(0)

    await controller.saveEditableCopy({ runAfterSave: false })
    expect(savingMessageDuringSave).toContain('整表深拷贝')
    expect(savingMessageDuringSave).toContain('Bundle')
    expect(createManualTestMedicalRecord).toHaveBeenCalledTimes(1)
    const payload = createManualTestMedicalRecord.mock.calls[0][0]
    expect(payload.clone_mode).toBe('deep_clone_diff')
    expect(payload.diff_ops).toEqual([])
    expect(message.success).toHaveBeenCalledWith('编辑副本已保存（整表深拷贝 22 张表 / 510 行）')
  })

  it('allows deleting all visible editable docs in deep_clone_diff mode and submits exact delete diff_ops', async () => {
    const { controller } = createController()
    await controller.openEditableCopyDrawer(buildRecord())

    const docs = controller.editableCopyDraft.value!.documents
    controller.removeEditableCopyDocument(docs[0])
    controller.removeEditableCopyDocument(docs[1])

    expect(controller.editableCopyDiffSummary.value.deletedCount).toBe(2)
    expect(controller.editableCopyEnabledDocumentCount.value).toBe(0)

    await controller.saveEditableCopy({ runAfterSave: false })
    expect(createManualTestMedicalRecord).toHaveBeenCalledTimes(1)
    const payload = createManualTestMedicalRecord.mock.calls[0][0]
    expect(payload.clone_mode).toBe('deep_clone_diff')
    expect(payload.documents).toEqual([])
    expect(payload.diff_ops).toEqual([
      {
        op: 'delete',
        table: 'admission_record',
        source_document_id: 'DOC-ADM-1',
        document_title: '入院记录',
      },
      {
        op: 'delete',
        table: 'surgery_record',
        source_document_id: 'DOC-SURG-1',
        document_title: '手术记录',
      },
    ])
  })

  it('falls back to legacy_flat when cloning from CUSTOMER_TEST pool or when source docs lack source_document_id', async () => {
    // Case 1: Record from CUSTOMER_TEST pool -> legacy_flat
    const { controller: ctController } = createController({ poolId: CUSTOMER_TEST_POOL_ID })
    await ctController.openEditableCopyDrawer(
      buildRecord({ matched_institute_id: 'CUSTOMER_TEST' }),
    )
    expect(ctController.editableCopyIsDeepCloneMode.value).toBe(false)
    await ctController.saveEditableCopy({ runAfterSave: false })
    const ctPayload = createManualTestMedicalRecord.mock.calls[0][0]
    expect(ctPayload.clone_mode).toBeUndefined()
    expect(ctPayload.diff_ops).toBeUndefined()

    // Case 2: Source docs have no source_document_id -> legacy_flat
    vi.clearAllMocks()
    getEditableMedicalRecordDocuments.mockResolvedValueOnce({
      success: true,
      data: {
        documents: [
          {
            key: 'legacy-1',
            document_type: 'admission_record',
            title: '入院记录',
            record_time: '2026-06-18 09:00:00',
            content: '旧格式文书。',
            enabled: true,
          },
        ],
      },
    })
    const { controller: legacyController } = createController()
    await legacyController.openEditableCopyDrawer(buildRecord())
    expect(legacyController.editableCopyIsDeepCloneMode.value).toBe(false)
    await legacyController.saveEditableCopy({ runAfterSave: false })
    const legacyPayload = createManualTestMedicalRecord.mock.calls[0][0]
    expect(legacyPayload.clone_mode).toBeUndefined()
    expect(legacyPayload.diff_ops).toBeUndefined()
  })

  it('sends documents: [] in deep_clone_diff mode and tracks submit_time patches', async () => {
    const { controller } = createController()
    await controller.openEditableCopyDrawer(buildRecord())
    expect(controller.editableCopyIsDeepCloneMode.value).toBe(true)

    const admDoc = controller.editableCopyDraft.value!.documents[0]
    admDoc.submit_time = '2026-06-19 10:30:00'

    await controller.saveEditableCopy({ runAfterSave: false })
    expect(createManualTestMedicalRecord).toHaveBeenCalledTimes(1)
    const payload = createManualTestMedicalRecord.mock.calls[0][0]
    expect(payload.clone_mode).toBe('deep_clone_diff')
    expect(payload.documents).toEqual([])
    expect(payload.diff_ops).toEqual([
      {
        op: 'update',
        table: 'admission_record',
        source_document_id: 'DOC-ADM-1',
        document_title: '入院记录',
        patch: {
          submit_time: '2026-06-19T10:30:00+08:00',
        },
      },
    ])
  })
})
