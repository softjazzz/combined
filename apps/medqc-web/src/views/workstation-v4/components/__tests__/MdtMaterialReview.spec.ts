import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  acknowledgeMdtAlert,
  archiveMdt,
  getMdtComparison,
  getMdtDraft,
  getMdtEvidence,
  MdtPrepareError,
  patchMdtBlock,
  reviewMdt,
  type MdtBlock,
  type MdtDraft,
} from '@/services/mdt-material-service'
import { setClinicalSourceMode, resetClinicalSourceMode } from '@/utils/clinical-source'
import MdtMaterialView from '../../MdtMaterialView.vue'
import MdtMaterialBody from '../MdtMaterialBody.vue'

vi.mock('@/services/mdt-material-service', () => ({
  getMdtDraft: vi.fn(),
  patchMdtBlock: vi.fn(),
  acknowledgeMdtAlert: vi.fn(),
  reviewMdt: vi.fn(),
  archiveMdt: vi.fn(),
  getMdtEvidence: vi.fn(),
  getMdtComparison: vi.fn(),
  MdtPrepareError: class extends Error {
    constructor(
      message: string,
      readonly status: number,
    ) {
      super(message)
    }
  },
}))
const caseRef = { institute_id: 'SYN-I01', patient_id: 'SYN-P01', visit_id: 'SYN-V01' }
const materialId = 'M1'
const time = '2026-08-06T14:00:00+08:00'
function block(block_id: string, text: string, issues: string[] = []): MdtBlock {
  return {
    block_id,
    text,
    verification_issues: issues,
    verification_notes: [],
    verification_status: issues[0] || 'verified',
    fact_ids: ['S1'],
    inferred: false,
  }
}
function sample(): MdtDraft {
  return {
    material_id: materialId,
    version: 1,
    revision: 3,
    status: 'draft',
    source_outdated: false,
    mode: 'replay',
    scene: 'internal',
    length: 'standard',
    cutoff_time: time,
    anchor: { anchor_type: 'consultation', anchor_record_id: 'B' },
    review_enabled: true,
    pending_director: false,
    first_signed_at: null,
    reviewed_at: null,
    permissions: {
      can_edit: true,
      can_review: true,
      can_archive: false,
      can_compare: true,
      can_regenerate: true,
    },
    blockers: [],
    block_actions: {
      b: { can_delete: true, confirmable_issues: ['citation_unverified', 'number_unverified'] },
      c: { can_delete: true, confirmable_issues: [] },
    },
    stats_json: {
      pending_count: 2,
      unread_alerts: 1,
      total_blocks: 4,
      intensive_docs: 6,
      light_docs: 1,
      reference_count: 3,
    },
    content_json: {
      title: block('a', '心肾功能评估'),
      summary: [
        block('b', '时间与数值待核', ['citation_unverified', 'number_unverified']),
        block('c', '表述需改写', ['directive_unverified']),
      ],
      discussion_points: [{ text: '如何评估？', origin: 'doctor' }],
      departments: ['肾内科'],
      data_alerts: [
        { ...block('d', '记录冲突'), alert: 'A1', is_error: true, acknowledged: false },
      ],
      course: [],
      key_findings: [],
      labs: [],
      exams: [],
      diagnoses: [],
      treatment: [],
      orders: [],
      prior_consults: [],
      issues: [],
      extra_hints: [],
      rule_hints: [],
      dept_focus: [],
      gaps: { qc: [], department_checklist: [] },
      warnings: [],
    },
  }
}
async function show(draft = sample()) {
  vi.mocked(getMdtDraft).mockResolvedValueOnce(draft)
  const w = mount(MdtMaterialView, {
    attachTo: document.body,
    props: { caseRef, materialId },
    global: {
      stubs: {
        AModal: {
          props: ['open'],
          template:
            '<div v-if="open" role="dialog"><slot name="title"/><slot/><slot name="footer"/></div>',
        },
      },
    },
  })
  await flushPromises()
  return w
}
type Page = Awaited<ReturnType<typeof show>>
function action(w: Page, label: string) {
  const btn = w.findAll('button').find((b) => b.text() === label)
  if (!btn) throw new Error('缺少操作 ' + label)
  return btn
}
beforeEach(() => {
  vi.resetAllMocks()
})
afterEach(() => {
  document.body.replaceChildren()
  resetClinicalSourceMode()
})
describe('MDT 医生审核', () => {
  it('清单按句计数，未阅异常另计，定位正文，指令不允许确认，草稿禁用导出', async () => {
    const w = await show()
    expect(w.text()).toContain('待确认 2／4 句')
    const items = w.findAll('[data-testid="mdt-review-item"]')
    expect(items).toHaveLength(3)
    await items[0].trigger('click')
    await flushPromises()
    expect(document.activeElement?.textContent).toContain('时间与数值待核')
    await action(w, '返回清单').trigger('click')
    await flushPromises()
    expect(document.activeElement).toBe(items[0].element)
    for (const label of ['审核通过', 'Word', 'PDF', '复制纯文本'])
      expect(action(w, label).element.disabled).toBe(true)
    w.getComponent(MdtMaterialBody).vm.$emit(
      'confirm',
      sample().content_json.summary[1],
      'directive_unverified',
    )
    expect(patchMdtBlock).not.toHaveBeenCalled()
    w.unmount()
  })
  it('切换临床来源时立即清空材料和未保存的编辑', async () => {
    const w = await show()
    await action(w, '修改此句').trigger('click')
    await w.get('textarea').setValue('原来源输入')
    setClinicalSourceMode('legacy_compat', 'legacy_pg')
    await flushPromises()
    expect(w.find('textarea').exists()).toBe(false)
    expect(w.text()).not.toContain('心肾功能评估')
    expect(w.text()).toContain('临床来源已变更')
    w.unmount()
  })
  it('无独立意见时明确提示并停止重试，取材更新后关闭原文与对照', async () => {
    const w = await show()
    vi.mocked(getMdtComparison).mockRejectedValueOnce(new MdtPrepareError('缺少独立意见', 404))
    await action(w, '实际会诊意见').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('未找到可独立对照的会诊意见')
    expect(w.get('aside').text()).not.toContain('重试')
    w.unmount()
    const old = await show({ ...sample(), source_outdated: true })
    expect(old.text()).not.toMatch(/查看原文|实际会诊意见/)
    await action(old, '重新生成新版本').trigger('click')
    expect(old.emitted('regenerate')?.[0]?.[1]).toBe('')
    old.unmount()
  })
  it('编辑冲突保留输入，拒绝覆盖直至重载，服务端复验后同步更新', async () => {
    const w = await show()
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new MdtPrepareError('内部详情', 409))
    w.getComponent(MdtMaterialBody).vm.$emit('edit', sample().content_json.summary[0])
    await flushPromises()
    await w.get('textarea').setValue('核实后改写')
    await action(w, '保存').trigger('click')
    await flushPromises()
    expect(patchMdtBlock).toHaveBeenCalledWith(caseRef, materialId, 3, 'b', {
      action: 'edit',
      text: '核实后改写',
    })
    expect(w.get('textarea').element.value).toBe('核实后改写')
    expect(w.text()).not.toContain('内部详情')
    expect(action(w, '保存').element.disabled).toBe(true)
    vi.mocked(getMdtDraft).mockResolvedValueOnce({ ...sample(), revision: 4 })
    await action(w, '重新加载').trigger('click')
    await flushPromises()
    expect(w.find('textarea').exists()).toBe(false)
    expect(getMdtDraft).toHaveBeenCalledTimes(2)
    w.unmount()
  })
  it('每次仅确认一类问题，余项按服务端结果显示，编辑态内二次确认删除', async () => {
    const w = await show()
    const next = sample()
    next.revision = 4
    next.content_json.summary[0].verification_issues = ['number_unverified']
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(next)
    await action(w, '确认无误').trigger('click')
    await flushPromises()
    expect(patchMdtBlock).toHaveBeenCalledWith(caseRef, materialId, 3, 'b', {
      action: 'confirm',
      issue: 'citation_unverified',
    })
    expect(w.get('[data-testid="mdt-review-item"]').text()).toContain('数值待核')
    expect(w.text()).not.toContain('引用待核')
    expect(w.text()).not.toContain('删除此句')
    w.getComponent(MdtMaterialBody).vm.$emit('edit', next.content_json.summary[1])
    await flushPromises()
    await action(w, '删除此句').trigger('click')
    expect(patchMdtBlock).toHaveBeenCalledTimes(1)
    const result = sample()
    result.content_json.summary.pop()
    result.revision = 5
    result.stats_json.pending_count = 1
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(result)
    await action(w, '确认删除').trigger('click')
    await flushPromises()
    expect(patchMdtBlock).toHaveBeenLastCalledWith(caseRef, materialId, 4, 'c', {
      action: 'delete',
    })
    expect(w.text()).not.toContain('表述需改写')
    w.unmount()
  })

  it('未阅即阻断，首签后锁定，复签再归档，每次都携带服务端的新版本', async () => {
    const d = sample()
    d.content_json.summary = []
    d.stats_json.pending_count = 0
    d.require_director_review = true
    const w = await show(d)
    expect(action(w, '提交初审').element.disabled).toBe(true)
    const updated = {
      ...d,
      revision: 4,
      stats_json: { ...d.stats_json, unread_alerts: 0 },
      content_json: {
        ...d.content_json,
        data_alerts: [{ ...d.content_json.data_alerts[0], acknowledged: true }],
      },
    }
    vi.mocked(acknowledgeMdtAlert).mockResolvedValueOnce(updated)
    await action(w, '标记已阅').trigger('click')
    await flushPromises()
    expect(acknowledgeMdtAlert).toHaveBeenCalledWith(caseRef, materialId, 3, 'A1')
    expect(w.text()).toContain('未阅异常 0 项')
    const pending = {
      ...updated,
      revision: 5,
      pending_director: true,
      first_signed_at: time,
      permissions: { ...d.permissions, can_review: false },
    }
    vi.mocked(reviewMdt).mockResolvedValueOnce(pending)
    await action(w, '提交初审').trigger('click')
    await action(w, '确认签署').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 4)
    expect(w.text()).not.toContain('修改此句')
    expect(action(w, '主任复签').element.disabled).toBe(true)
    w.unmount()
    const director = await show({
      ...pending,
      permissions: { ...pending.permissions, can_review: true },
    })
    const reviewed: MdtDraft = {
      ...pending,
      revision: 6,
      pending_director: false,
      status: 'reviewed',
      reviewed_at: time,
      permissions: { ...pending.permissions, can_archive: true },
    }
    vi.mocked(reviewMdt).mockResolvedValueOnce(reviewed)
    await action(director, '主任复签').trigger('click')
    await action(director, '确认签署').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenLastCalledWith(caseRef, materialId, 5)
    vi.mocked(archiveMdt).mockResolvedValueOnce({ ...reviewed, revision: 7, status: 'archived' })
    await action(director, '归档材料').trigger('click')
    await action(director, '确认归档').trigger('click')
    await flushPromises()
    expect(archiveMdt).toHaveBeenCalledWith(caseRef, materialId, 6)
    expect(director.text()).toContain('已归档')
    expect(director.text()).not.toContain('修改此句')
    expect(action(director, '复制纯文本').element.disabled).toBe(true)
    director.unmount()
  })

  it('原文和实际会诊意见独立按需读取，高亮引文，收起即清理，切换病例拒绝迟到回填', async () => {
    const w = await show()
    expect(getMdtEvidence).not.toHaveBeenCalled()
    expect(getMdtComparison).not.toHaveBeenCalled()
    vi.mocked(getMdtComparison).mockResolvedValueOnce({
      text: '仅回放可见',
      source: '会诊记录',
      time,
    })
    await action(w, '实际会诊意见').trigger('click')
    await flushPromises()
    expect(getMdtComparison).toHaveBeenCalledWith(caseRef, materialId)
    expect(w.get('aside').text()).toContain('仅回放可见')
    expect(w.get('article').text()).not.toContain('仅回放可见')
    await action(w, '实际会诊意见').trigger('click')
    expect(w.text()).not.toContain('仅回放可见')
    const items = [
      {
        source: '查房',
        time,
        quote: '未诉胸闷',
        before: '晨间',
        after: '。',
        fact_id: 'S1',
        available: true,
      },
    ]
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({ items })
    await action(w, '查看原文').trigger('click')
    await flushPromises()
    expect(getMdtEvidence).toHaveBeenCalledWith(caseRef, materialId, ['S1'])
    expect(w.get('mark').text()).toBe('未诉胸闷')
    await action(w, '关闭').trigger('click')
    expect(w.text()).not.toContain('未诉胸闷')
    let release!: (value: { items: typeof items }) => void
    vi.mocked(getMdtEvidence).mockReturnValueOnce(
      new Promise((resolve) => {
        release = resolve
      }),
    )
    await action(w, '查看原文').trigger('click')
    vi.mocked(getMdtDraft).mockRejectedValueOnce(new MdtPrepareError('内部详情', 403))
    await w.setProps({ caseRef: { ...caseRef, visit_id: 'V2' } })
    release({ items })
    await flushPromises()
    expect(w.text()).toContain('无权访问此材料')
    expect(w.text()).not.toMatch(/未诉胸闷|心肾功能评估|内部详情/)
    w.unmount()
  })

  it('非回放不开放对照，取证被拒立即移除正文，未开放审核时可回到速读', async () => {
    const w = await show({ ...sample(), mode: 'live' })
    expect(w.text()).not.toContain('实际会诊意见')
    vi.mocked(getMdtEvidence).mockRejectedValueOnce(new MdtPrepareError('内部详情', 403))
    await action(w, '查看原文').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('无权访问此材料')
    expect(w.find('article').exists()).toBe(false)
    w.unmount()
    const closed = await show({ ...sample(), review_enabled: false })
    expect(closed.text()).toContain('审核尚未开放')
    await action(closed, '返回速读').trigger('click')
    expect(closed.emitted('back')).toHaveLength(1)
    closed.unmount()
  })
})
