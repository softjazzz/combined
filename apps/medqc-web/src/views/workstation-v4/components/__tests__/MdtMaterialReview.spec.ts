import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  acknowledgeMdtAlert,
  archiveMdt,
  confirmMdtSection,
  exportMdt,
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
import { downloadFile } from '@/utils/file-processor'
import MdtMaterialView from '../../MdtMaterialView.vue'
import MdtMaterialBody from '../MdtMaterialBody.vue'

vi.mock('@/services/mdt-material-service', () => ({
  getMdtDraft: vi.fn(),
  patchMdtBlock: vi.fn(),
  acknowledgeMdtAlert: vi.fn(),
  confirmMdtSection: vi.fn(),
  reviewMdt: vi.fn(),
  archiveMdt: vi.fn(),
  exportMdt: vi.fn(),
  getMdtEvidence: vi.fn(),
  getMdtComparison: vi.fn(),
  MdtPrepareError: class extends Error {
    constructor(
      message: string,
      readonly status: number,
      readonly outdated = false,
      readonly code?: string,
    ) {
      super(message)
    }
  },
}))
vi.mock('@/utils/file-processor', () => ({ downloadFile: vi.fn() }))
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
  vi.unstubAllGlobals()
  document.body.replaceChildren()
  resetClinicalSourceMode()
})
describe('MDT 医生审核', () => {
  it.each(['draft', 'reviewed'] as const)(
    '停用后 %s 仅保留正文和核查定位，旧权限也不能触发操作',
    async (status) => {
      const draft = sample()
      draft.history_only = true
      draft.status = status
      draft.permissions.can_export = draft.permissions.can_archive = true
      draft.source_outdated = status === 'reviewed'
      draft.content_json.extra_hints = [block('e', '新增提示')]
      const w = await show(draft)
      expect(w.text()).toContain('仅可查看已授权的历史材料')
      expect(w.text()).not.toMatch(
        /查看原文|实际会诊意见|重新生成新版本|修改此句|确认无误|采纳并返回设置|归档材料/,
      )
      for (const label of ['Word', 'PDF', '复制纯文本']) {
        expect(action(w, label).element.disabled).toBe(true)
      }
      if (status === 'draft') expect(action(w, '审核通过').element.disabled).toBe(true)
      await w.get('[data-testid="mdt-review-item"]').trigger('click')
      await flushPromises()
      expect(document.activeElement?.textContent).toContain('时间与数值待核')
      const body = w.getComponent(MdtMaterialBody)
      body.vm.$emit('adopt', draft.content_json.extra_hints[0])
      body.vm.$emit('acknowledge', 'A1')
      body.vm.$emit('evidence', ['S1'])
      body.vm.$emit('confirm', draft.content_json.summary[0], 'citation_unverified')
      expect(w.emitted('regenerate')).toBeUndefined()
      expect(acknowledgeMdtAlert).not.toHaveBeenCalled()
      expect(getMdtEvidence).not.toHaveBeenCalled()
      expect(patchMdtBlock).not.toHaveBeenCalled()
      w.unmount()
    },
  )

  it('从审核切入只读历史时清空原文弹窗、回放意见和上一稿正文', async () => {
    const w = await show()
    vi.mocked(getMdtComparison).mockResolvedValueOnce({ text: '原稿意见', source: '会诊', time })
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({
      items: [
        { source: '查房', time, quote: '原稿证据', before: '', after: '', fact_id: 'S1', available: true },
      ],
    })
    await action(w, '实际会诊意见').trigger('click')
    await action(w, '查看原文').trigger('click')
    await flushPromises()
    expect(w.get('mark').text()).toBe('原稿证据')
    expect(w.get('aside').text()).toContain('原稿意见')
    const history = sample()
    history.material_id = 'M2'
    history.history_only = true
    history.content_json.title.text = '历史版本'
    vi.mocked(getMdtDraft).mockResolvedValueOnce(history)
    await w.setProps({ materialId: 'M2' })
    await flushPromises()
    expect(w.text()).toContain('历史版本')
    expect(w.text()).not.toMatch(/原稿证据|原稿意见|心肾功能评估|查看原文|实际会诊意见/)
    expect(w.find('[role="dialog"]').exists()).toBe(false)
    w.unmount()
  })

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
    expect(w.get('[role="dialog"]').text()).toContain('以原始病历为准')
    await action(w, '确认签署').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 4)
    expect(w.text()).not.toContain('修改此句')
    expect(action(w, '主任复签').element.disabled).toBe(true)
    for (const label of ['Word', 'PDF', '复制纯文本'])
      expect(action(w, label).element.disabled).toBe(true)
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
      permissions: { ...pending.permissions, can_archive: true, can_export: true },
    }
    vi.mocked(reviewMdt).mockResolvedValueOnce(reviewed)
    await action(director, '主任复签').trigger('click')
    await action(director, '确认签署').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenLastCalledWith(caseRef, materialId, 5)
    expect(action(director, '复制纯文本').element.disabled).toBe(false)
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
    const revokedEvidence = await show()
    vi.mocked(getMdtEvidence).mockRejectedValueOnce(new MdtPrepareError('未找到材料', 404, false, 'mdt_material_unavailable'))
    await action(revokedEvidence, '查看原文').trigger('click')
    await flushPromises()
    expect(revokedEvidence.text()).toContain('无权访问此材料')
    expect(revokedEvidence.find('article').exists()).toBe(false)
    revokedEvidence.unmount()
    const revokedSign = await show({
      ...sample(),
      content_json: { ...sample().content_json, summary: [], data_alerts: [] },
      stats_json: { ...sample().stats_json, pending_count: 0, unread_alerts: 0 },
    })
    vi.mocked(reviewMdt).mockRejectedValueOnce(new MdtPrepareError('未找到材料', 404, false, 'mdt_material_unavailable'))
    await action(revokedSign, '审核通过').trigger('click')
    await action(revokedSign, '确认签署').trigger('click')
    await flushPromises()
    expect(revokedSign.text()).toContain('无权访问此材料')
    expect(revokedSign.find('article').exists()).toBe(false)
    revokedSign.unmount()
    const revokedCompare = await show()
    vi.mocked(getMdtComparison).mockRejectedValueOnce(new MdtPrepareError('未找到材料', 404, false, 'mdt_material_unavailable'))
    await action(revokedCompare, '实际会诊意见').trigger('click')
    await flushPromises()
    expect(revokedCompare.text()).toContain('无权访问此材料')
    expect(revokedCompare.find('article').exists()).toBe(false)
    revokedCompare.unmount()
    const closed = await show({ ...sample(), review_enabled: false })
    expect(closed.text()).toContain('审核尚未开放')
    await action(closed, '返回速读').trigger('click')
    expect(closed.emitted('back')).toHaveLength(1)
    closed.unmount()
  })
})

function reviewed(): MdtDraft {
  const d = sample()
  return {
    ...d,
    status: 'reviewed',
    scene: 'remote',
    reviewed_at: time,
    review_declaration: 'AI 辅助生成，以原始病历为准，已由主治医师审核。',
    permissions: { ...d.permissions, can_edit: false, can_archive: true, can_export: true },
    stats_json: { ...d.stats_json, pending_count: 0, unread_alerts: 0 },
  }
}

function deferredExport() {
  let resolve!: (value: string | Blob) => void
  vi.mocked(exportMdt).mockReturnValueOnce(
    new Promise((done) => {
      resolve = done
    }),
  )
  return resolve
}

describe('MDT 审核版本导出', () => {
  const writeText = vi.fn()
  beforeEach(() => {
    vi.stubGlobal('navigator', { clipboard: { writeText } })
  })

  it.each([undefined, false])('未取得明确导出权（%s）禁用三种操作', async (can_export) => {
    const d = reviewed()
    d.permissions.can_export = can_export
    const w = await show(d)
    expect(w.text()).toContain('无导出权限')
    for (const label of ['Word', 'PDF', '复制纯文本'])
      expect(action(w, label).element.disabled).toBe(true)
    w.unmount()
  })

  it('只传审核版、格式和附录选择，纯文本仅复制服务端返回值', async () => {
    const d = reviewed()
    const w = await show(d)
    expect(w.text()).toContain(d.review_declaration)
    expect(w.text()).not.toContain('本阶段暂不开放')
    expect(w.text()).toContain('仅限本次会诊讨论')
    expect(w.text()).toContain('远程')
    expect(w.find('select').exists()).toBe(false)
    const appendix = w.get<HTMLInputElement>('input[type="checkbox"]')
    expect(appendix.element.checked).toBe(false)
    const doc = new Blob(['DOCX'])
    vi.mocked(exportMdt).mockResolvedValueOnce(doc)
    await action(w, 'Word').trigger('click')
    await flushPromises()
    expect(exportMdt).toHaveBeenLastCalledWith(caseRef, materialId, 3, 'docx', false)
    expect(downloadFile).toHaveBeenLastCalledWith(doc, 'MDT讨论材料.docx')
    await appendix.setValue(true)
    expect(w.text()).toContain('未采纳')
    expect(w.text()).toContain('用药风险')
    const pdf = new Blob(['PDF'])
    vi.mocked(exportMdt).mockResolvedValueOnce(pdf)
    await action(w, 'PDF').trigger('click')
    await flushPromises()
    expect(exportMdt).toHaveBeenLastCalledWith(caseRef, materialId, 3, 'pdf', true)
    expect(downloadFile).toHaveBeenLastCalledWith(pdf, 'MDT讨论材料.pdf')
    vi.mocked(exportMdt).mockResolvedValueOnce('服务端脱敏正文')
    await action(w, '复制纯文本').trigger('click')
    await flushPromises()
    expect(exportMdt).toHaveBeenLastCalledWith(caseRef, materialId, 3, 'text', true)
    expect(writeText).toHaveBeenCalledWith('服务端脱敏正文')
    expect(w.text()).toContain('已复制')
    expect(w.text()).not.toContain('服务端脱敏正文')
    await appendix.setValue(false)
    expect(w.text()).not.toContain('已复制')
    w.unmount()
  })

  it('冲突时禁用全部导出，重新加载后仅提交新修订号', async () => {
    const w = await show(reviewed())
    vi.mocked(exportMdt).mockRejectedValueOnce(new MdtPrepareError('内部消息', 409))
    await action(w, 'Word').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('版本冲突')
    expect(action(w, 'PDF').element.disabled).toBe(true)
    expect(downloadFile).not.toHaveBeenCalled()
    vi.mocked(getMdtDraft).mockResolvedValueOnce({ ...reviewed(), revision: 4 })
    await action(w, '重新加载').trigger('click')
    await flushPromises()
    vi.mocked(exportMdt).mockResolvedValueOnce('新版本')
    await action(w, '复制纯文本').trigger('click')
    await flushPromises()
    expect(exportMdt).toHaveBeenLastCalledWith(caseRef, materialId, 4, 'text', false)
    expect(writeText).toHaveBeenCalledWith('新版本')
    w.unmount()
  })

  it('生成失败和剪贴板失败可重试，拒绝后清空正文，不显示内部错误', async () => {
    const w = await show(reviewed())
    vi.mocked(exportMdt)
      .mockRejectedValueOnce(new MdtPrepareError('内部详情', 500))
      .mockResolvedValueOnce('仅供复制')
      .mockRejectedValueOnce(new MdtPrepareError('内部详情', 403))
    await action(w, 'PDF').trigger('click')
    await flushPromises()
    expect(downloadFile).not.toHaveBeenCalled()
    expect(w.text()).toContain('导出失败')
    writeText.mockRejectedValueOnce(new Error('内部详情'))
    await action(w, '复制纯文本').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('复制失败')
    expect(w.text()).not.toMatch(/内部详情|已复制/)
    await action(w, 'Word').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('无权访问此材料')
    expect(w.text()).not.toMatch(/心肾功能评估|内部详情/)
    expect(downloadFile).not.toHaveBeenCalled()
    w.unmount()
  })

  it.each(['病例', '临床来源', '归档', '撤权', '卸载'])('%s变化后禁止迟到的导出结果落地', async (change) => {
    const w = await show(reviewed())
    const finish = deferredExport()
    await w.get('input[type="checkbox"]').setValue(true)
    const text = change === '病例' || change === '归档'
    await action(w, text ? '复制纯文本' : 'PDF').trigger('click')
    expect(action(w, 'Word').element.disabled).toBe(true)
    await action(w, 'Word').trigger('click')
    expect(exportMdt).toHaveBeenCalledTimes(1)
    if (change === '病例') {
      vi.mocked(getMdtDraft).mockResolvedValueOnce(reviewed())
      await w.setProps({ caseRef: { ...caseRef, patient_id: 'SYN-P02' } })
      await flushPromises()
      expect(w.get<HTMLInputElement>('input[type="checkbox"]').element.checked).toBe(false)
    } else if (change === '临床来源') {
      setClinicalSourceMode('legacy_compat', 'legacy_pg')
    } else if (change === '归档') {
      vi.mocked(archiveMdt).mockResolvedValueOnce({ ...reviewed(), status: 'archived' })
      await action(w, '归档材料').trigger('click')
      await action(w, '确认归档').trigger('click')
    } else if (change === '撤权') {
      vi.mocked(getMdtComparison).mockRejectedValueOnce(new MdtPrepareError('内部详情', 403))
      await action(w, '实际会诊意见').trigger('click')
    } else w.unmount()
    await flushPromises()
    finish(text ? '迟到文本' : new Blob(['迟到文件']))
    await flushPromises()
    expect(writeText).not.toHaveBeenCalled()
    expect(downloadFile).not.toHaveBeenCalled()
    if (change !== '卸载') w.unmount()
  })

  it('按节确认携带服务端待审句块清单与当前修订号，409 标记版本冲突且只读不触发', async () => {
    const draft = sample()
    draft.content_json.summary = [block('s1', 'AI 归纳待核', ['wording_unverified'])]
    draft.section_actions = {
      '1': { can_confirm: true, pending_block_ids: ['s1'], blocked_reason: '' },
    }
    const w = await show(draft)
    const updated = {
      ...draft,
      revision: 4,
      section_actions: { '1': { can_confirm: false, pending_block_ids: [], blocked_reason: '' } },
    }
    vi.mocked(confirmMdtSection).mockResolvedValueOnce(updated)
    await w.get('[data-testid="mdt-section-confirm"]').trigger('click')
    await flushPromises()
    expect(confirmMdtSection).toHaveBeenCalledWith(caseRef, materialId, 3, '1', ['s1'])
    expect(w.findAll('[data-testid="mdt-section-confirm"]')).toHaveLength(0)

    // 再次加载后遇到 409 应切入版本冲突提示。
    vi.mocked(getMdtDraft).mockResolvedValueOnce({ ...draft, material_id: 'M1-reload' })
    await w.setProps({ materialId: 'M1-reload' })
    await flushPromises()
    vi.mocked(confirmMdtSection).mockRejectedValueOnce(new MdtPrepareError('冲突', 409))
    await w.get('[data-testid="mdt-section-confirm"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('版本冲突')
    w.unmount()
  })

  it('页头显示就诊号与版本，右侧风险胶囊一键定位冲突，原文弹窗区分引用与高亮数并严守文书归属边界', async () => {
    const w = await show()
    expect(w.text()).toContain('就诊号 SYN-V01')
    expect(w.text()).toContain('V1')

    // 点击“冲突/异常”胶囊直接筛选并聚焦首个冲突句
    await w.get('[data-testid="mdt-risk-jump-hard"]').trigger('click')
    await flushPromises()
    expect(w.findAll('[data-testid="mdt-review-item"]')).toHaveLength(2)
    expect(document.activeElement?.textContent).toContain('表述需改写')

    // 切到“证据待核”并使用“下一项”顺序定位
    await w.findAll('[role="tab"]').find((t) => t.text().includes('证据待核'))!.trigger('click')
    expect(w.findAll('[data-testid="mdt-review-item"]')).toHaveLength(1)
    await w.get('[data-testid="mdt-locate-next"]').trigger('click')
    await flushPromises()
    expect(document.activeElement?.textContent).toContain('时间与数值待核')

    // 1) 真实生产 source_key：同文书非重叠多引文合并为 1 卡并区分引用数与高亮数
    const shared = '患者因四肢无力1月入院，查体肌力3/5级，伴夜间失眠。'
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({
      items: [
        {
          source_key: 'doc:1111222233334444',
          source: '入院记录',
          time,
          before: '患者因',
          quote: '四肢无力1月入院',
          after: '，查体肌力3/5级，伴夜间失眠。',
          fact_id: 'F001',
          available: true,
        },
        {
          source_key: 'doc:1111222233334444',
          source: '入院记录',
          time,
          before: '患者因四肢无力1月入院，查体',
          quote: '肌力3/5级',
          after: '，伴夜间失眠。',
          fact_id: 'F002',
          available: true,
        },
        // 2) 同名同时间同模板正文但不同匿名 source_key：严禁误合并
        {
          source_key: 'doc:5555666677778888',
          source: '入院记录',
          time,
          before: '患者因',
          quote: '四肢无力1月入院',
          after: '，查体肌力3/5级，伴夜间失眠。',
          fact_id: 'F003',
          available: true,
        },
        // 3) 同 source_key 下重复与重叠引文：3 次引用折叠为 1 处高亮
        {
          source_key: 'doc:9999aaaabbbbcccc',
          source: '查房记录',
          time,
          before: '晨间查房见',
          quote: '复查肌力好转',
          after: '，继续原方案。',
          fact_id: 'F004',
          available: true,
        },
        {
          source_key: 'doc:9999aaaabbbbcccc',
          source: '查房记录',
          time,
          before: '晨间查房见',
          quote: '复查肌力好转',
          after: '，继续原方案。',
          fact_id: 'F005',
          available: true,
        },
        {
          source_key: 'doc:9999aaaabbbbcccc',
          source: '查房记录',
          time,
          before: '晨间查房见复查',
          quote: '肌力好转，继续',
          after: '原方案。',
          fact_id: 'F006',
          available: true,
        },
        // 4) 缺失稳定来源键（旧接口/异常载荷）：不同 fact_id 即使同名同时间同上下文也不得跨事实合并
        {
          source: '上级医师查房记录',
          time,
          before: '模板前文。',
          quote: '继续观察生命体征',
          after: '。模板后文。',
          fact_id: 'F010',
          available: true,
        },
        {
          source: '上级医师查房记录',
          time,
          before: '模板前文。',
          quote: '继续观察生命体征',
          after: '。模板后文。',
          fact_id: 'F011',
          available: true,
        },
        // 5) 缺失稳定来源键但同一 fact_id 重复返回：允许同 fact_id 内去重
        {
          source: '上级医师查房记录',
          time,
          before: '模板前文。',
          quote: '继续观察生命体征',
          after: '。模板后文。',
          fact_id: 'F010',
          available: true,
        },
      ],
    })
    await action(w, '查看原文').trigger('click')
    await flushPromises()
    const entries = w.findAll('.evidence-entry')
    expect(entries).toHaveLength(5)
    expect(entries[0].text()).toContain('引用 2 处 · 2 处高亮')
    expect(entries[0].findAll('mark').map((m) => m.text())).toEqual(['四肢无力1月入院', '肌力3/5级'])
    expect(entries[0].text()).toContain(shared)
    expect(entries[1].text()).not.toContain('引用 2 处')
    expect(entries[1].findAll('mark').map((m) => m.text())).toEqual(['四肢无力1月入院'])
    expect(entries[2].text()).toContain('引用 3 处 · 1 处高亮')
    expect(entries[2].findAll('mark').map((m) => m.text())).toEqual(['复查肌力好转，继续'])
    expect(entries[3].text()).toContain('引用 2 处 · 1 处高亮')
    expect(entries[4].text()).not.toContain('引用 2 处')
    w.unmount()
  })

  it('滚动正文时通过组件容器同步目录高亮，并在页头滚出后展示紧凑常驻身份栏与统一窄屏导航入口', async () => {
    const w = await show()
    expect(w.find('[data-testid="mdt-sticky-identity"]').exists()).toBe(false)
    expect(w.get('.review-directory [aria-current="location"]').text()).toContain('01')

    const header = w.get('.review-top-bar').element as HTMLElement
    const chapters = w.findAll('.material-body .chapter[data-section]').map((c) => c.element as HTMLElement)
    expect(chapters.length).toBeGreaterThanOrEqual(5)

    // 模拟向下滚动：页头移出视口，第 1/2 节已滚过，第 3 节进入顶部阈值
    let headerBottom = -40
    const tops: Record<string, number> = {
      '1': -500,
      '2': -200,
      '3': 80,
      '3a': 420,
      '4': 680,
      '5': 960,
    }
    vi.spyOn(header, 'getBoundingClientRect').mockImplementation(
      () => ({ top: headerBottom - 60, bottom: headerBottom, height: 60, left: 0, right: 0, width: 1000, x: 0, y: 0, toJSON: () => ({}) }),
    )
    for (const ch of chapters) {
      const sec = ch.dataset.section || ''
      vi.spyOn(ch, 'getBoundingClientRect').mockImplementation(
        () => ({ top: tops[sec] ?? 1200, bottom: (tops[sec] ?? 1200) + 200, height: 200, left: 0, right: 0, width: 700, x: 0, y: 0, toJSON: () => ({}) }),
      )
    }

    window.dispatchEvent(new Event('scroll'))
    await flushPromises()

    const sticky = w.get('[data-testid="mdt-sticky-identity"]')
    expect(sticky.text()).toContain('就诊号 SYN-V01')
    expect(sticky.text()).toContain('回放')
    expect(sticky.text()).toContain('V1')
    expect(sticky.text()).toContain('草稿 · 待审核')
    expect(w.get('.review-directory [aria-current="location"]').text()).toContain('03')

    // 验证统一常驻身份栏内的窄屏导航按钮可展开目录、展开核查清单并支持定位后返回清单
    expect(w.get('.review-switch').classes()).toContain('is-superseded')
    await w.get('[data-testid="mdt-sticky-contents"]').trigger('click')
    expect(w.get('.review-directory').classes()).toContain('side-open')
    await w.get('[data-testid="mdt-sticky-panel"]').trigger('click')
    expect(w.get('.review-panel').classes()).toContain('side-open')
    await w.get('[data-testid="mdt-risk-jump-hard"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="mdt-sticky-return-queue"]').exists()).toBe(true)
    await w.get('[data-testid="mdt-sticky-return-queue"]').trigger('click')
    expect(w.get('.review-panel').classes()).toContain('side-open')

    // 继续滚动至第 5 节
    tops['3'] = -300
    tops['3a'] = -150
    tops['4'] = -40
    tops['5'] = 90
    window.dispatchEvent(new Event('scroll'))
    await flushPromises()
    expect(w.get('.review-directory [aria-current="location"]').text()).toContain('05')

    // 滚回顶部后隐藏常驻身份栏
    headerBottom = 72
    tops['1'] = 100
    tops['2'] = 400
    tops['3'] = 700
    tops['3a'] = 900
    tops['4'] = 1100
    tops['5'] = 1300
    window.dispatchEvent(new Event('scroll'))
    await flushPromises()
    expect(w.find('[data-testid="mdt-sticky-identity"]').exists()).toBe(false)
    expect(w.get('.review-directory [aria-current="location"]').text()).toContain('01')
    w.unmount()
  })

  it('分批取证返回不完整时在原文弹窗内显式告警并支持一键重试，绝不静默展示残缺证据', async () => {
    const w = await show()
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({
      items: [
        {
          source: '检验报告',
          time,
          quote: '氧饱和度 88%',
          before: '',
          after: '',
          fact_id: 'S1',
          available: true,
        },
      ],
      incomplete: true,
      requestedCount: 65,
      missingCount: 1,
      missingIds: ['S65'],
    })
    await action(w, '查看原文').trigger('click')
    await flushPromises()
    const alert = w.get('[data-testid="mdt-evidence-incomplete"]')
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.text()).toContain('缺少 1／65 条')
    expect(w.get('mark').text()).toBe('氧饱和度 88%')

    // 点击重试返回完整证据后告警消失
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({
      items: [
        {
          source: '检验报告',
          time,
          quote: '氧饱和度 88%',
          before: '',
          after: '',
          fact_id: 'S1',
          available: true,
        },
      ],
      incomplete: false,
      requestedCount: 1,
      missingCount: 0,
      missingIds: [],
    })
    await alert.get('button').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="mdt-evidence-incomplete"]').exists()).toBe(false)
    w.unmount()
  })
})
