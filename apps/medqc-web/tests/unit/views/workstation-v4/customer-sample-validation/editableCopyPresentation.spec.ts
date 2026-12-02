import { describe, expect, it } from 'vitest'
import {
  compareEditableOrderDocumentByTimeDesc,
  extractDeepCloneCopyMeta,
  parseEditableOrderRow,
  resolveSourceSampleRowIdForLookup,
  verifyUniqueSourceBaselineItem,
} from '@/views/workstation-v4/customer-sample-validation/editableCopyPresentation'
import type {
  EditableMedicalRecordDocument,
  ManualSamplePoolItem,
  ManualSamplePoolRecord,
} from '@/views/workstation-v4/customer-sample-validation/types'

function buildOrderDoc(
  overrides: Partial<EditableMedicalRecordDocument> = {},
): EditableMedicalRecordDocument {
  return {
    key: 'order-1',
    document_type: 'medical_order',
    title: '临时医嘱',
    record_time: '2026-06-01 08:30:00',
    content: '生理盐水 100ml ivgtt',
    enabled: true,
    ...overrides,
  }
}

describe('editableCopyPresentation', () => {
  it('医嘱时间按北京时间格式化，不会出现 UTC 8 小时偏移', () => {
    const rowFromOffset = parseEditableOrderRow(
      buildOrderDoc({
        order_start_time: '2026-06-01T08:30:00+08:00',
        order_stop_time: '2026-06-02T14:15:00+08:00',
      }),
    )
    expect(rowFromOffset.startTime).toBe('2026-06-01 08:30:00')
    expect(rowFromOffset.stopTime).toBe('2026-06-02 14:15:00')

    const rowFromUtc = parseEditableOrderRow(
      buildOrderDoc({
        order_start_time: '2026-06-01T00:30:00Z',
      }),
    )
    expect(rowFromUtc.startTime).toBe('2026-06-01 08:30:00')

    const rowFromWallClock = parseEditableOrderRow(
      buildOrderDoc({
        order_start_time: '2026-06-01 08:30:00',
      }),
    )
    expect(rowFromWallClock.startTime).toBe('2026-06-01 08:30:00')
  })

  it('医嘱排序在无时区北京时间与显式 UTC/东八区之间按真实时间倒序排列', () => {
    const earlier = buildOrderDoc({ key: 'earlier', order_start_time: '2026-06-01 09:00:00' })
    const later = buildOrderDoc({ key: 'later', order_start_time: '2026-06-01T02:00:00Z' }) // 10:00 +08:00
    const sorted = [earlier, later].sort(compareEditableOrderDocumentByTimeDesc)
    expect(sorted.map((item) => item.key)).toEqual(['later', 'earlier'])
  })

  it('不会将含“呼吸暂停 / 心搏骤停 / 停经”的临床描述误判为停止医嘱', () => {
    for (const content of [
      '睡眠呼吸暂停监测 qn',
      '心搏骤停抢救后持续心电监护',
      '停经42天，查血HCG及妇科彩超',
      '请填写医嘱名称、剂量、频次、用法、开立时间、停止时间及开立医师。',
    ]) {
      const row = parseEditableOrderRow(buildOrderDoc({ content, is_new: true }))
      expect(row.status).toBe('新开')
    }
  })

  it('显式停止/停用/停嘱/已停的医嘱正确识别为停止状态', () => {
    expect(
      parseEditableOrderRow(buildOrderDoc({ content: '头孢曲松 2g ivgtt qd 停止' })).status,
    ).toBe('停止')
    expect(
      parseEditableOrderRow(buildOrderDoc({ content: '长期医嘱\n停用\n阿司匹林 100mg' })).status,
    ).toBe('停用')
    expect(
      parseEditableOrderRow(buildOrderDoc({ content: '生理盐水 500ml 已停' })).status,
    ).toBe('停止')
    expect(
      parseEditableOrderRow(buildOrderDoc({ content: '吸氧 2L/min 停嘱' })).status,
    ).toBe('停止')
  })

  it('按已保存样本行 ID 唯一定位原卷（含首批样本），拒绝模糊兜底与坐标冲突', () => {
    const copyRecord = {
      id: 'CUSTOMER_TEST::CUSTOMER_PATIENT_1::CUSTOMER_TEST_1',
      matched_institute_id: 'CUSTOMER_TEST',
      matched_patient_id: 'CUSTOMER_PATIENT_1',
      matched_visit_id: 'CUSTOMER_TEST_1',
      patient_name: '脱敏患者_0001',
      mr_no: 'CUSTOMER_TEST_1',
      department: '普外科',
      match_status: 'matched',
      sync_status: 'synced',
      bundle_status: 'ready',
      coverage_types: ['llm_intrinsic'],
      candidate_rule_ids: [],
      issue_count: 1,
      issue_preview: [],
      sample_item_ids: ['ct-copy-1'],
      sample_items: [
        {
          id: 'ct-copy-1',
          raw_payload: {
            clone_mode: 'deep_clone_diff',
            tables_copied_count: 12,
            rows_copied_count: 48,
            diff_receipt: [{ op: 'delete', table: 'anesthesia_record', affected_rows: 1 }],
            source_record: {
              source_pool_id: 'pool-dup',
              source_pool_name: '验证样本池',
              source_record_id: 'H1::PAT-B::V-DUP-001',
              source_item_ids: ['row-patient-b'],
              source_institute_id: 'H1',
              source_visit_id: 'V-DUP-001',
            },
          },
        },
      ],
    } as unknown as ManualSamplePoolRecord

    const meta = extractDeepCloneCopyMeta(copyRecord)
    expect(meta).not.toBeNull()
    expect(meta?.sourceItemIds).toEqual(['row-patient-b'])
    expect(resolveSourceSampleRowIdForLookup(meta!)).toBe('row-patient-b')

    // 1) 唯一命中首批样本行且坐标一致 -> 允许定位原卷
    const batch1Item = {
      id: 'row-patient-b',
      pool_id: 'pool-dup',
      patient_name: '患者乙',
      department: '普外科',
      include_in_batch_1: true,
      matched_institute_id: 'H1',
      matched_patient_id: 'PAT-B',
      matched_visit_id: 'V-DUP-001',
    } as unknown as ManualSamplePoolItem
    const verified = verifyUniqueSourceBaselineItem(meta!, 'row-patient-b', [batch1Item])
    expect(verified).toEqual({
      instituteId: 'H1',
      patientId: 'PAT-B',
      visitId: 'V-DUP-001',
      sourceRecordLabel: '患者乙 · 普外科 · V-DUP-001',
    })

    // 2) 同住院号另一名患者（行 ID 或坐标不匹配）-> 拒绝误绑原卷
    const wrongPatientItem = {
      ...batch1Item,
      id: 'row-patient-a',
      matched_patient_id: 'PAT-A',
    } as unknown as ManualSamplePoolItem
    expect(verifyUniqueSourceBaselineItem(meta!, 'row-patient-b', [wrongPatientItem])).toBeNull()

    // 3) 返回多条结果 -> 拒绝 items[0] 兜底
    expect(
      verifyUniqueSourceBaselineItem(meta!, 'row-patient-b', [batch1Item, wrongPatientItem]),
    ).toBeNull()

    // 4) 行 ID 相同但患者坐标与 source_record_id 冲突 -> 拒绝
    const mismatchedPatItem = {
      ...batch1Item,
      matched_patient_id: 'PAT-WRONG',
    } as unknown as ManualSamplePoolItem
    expect(verifyUniqueSourceBaselineItem(meta!, 'row-patient-b', [mismatchedPatItem])).toBeNull()

    // 5) 缺少保存样本行 ID 时不得把 group_key 或 visitId 当作行 ID 模糊查找
    const metaWithoutItemIds = { ...meta!, sourceItemIds: [] }
    expect(resolveSourceSampleRowIdForLookup(metaWithoutItemIds)).toBe('')
  })
})
