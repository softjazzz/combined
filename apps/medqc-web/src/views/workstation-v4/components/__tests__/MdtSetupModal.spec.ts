import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  MdtPrepareError,
  prepareMdt,
  listMdtVersions,
  submitMdt,
  suggestMdt,
  getMdtJob,
  getMdtDraft,
  type MdtDraft,
  type MdtSuggestions,
  type PreparedCase,
} from '@/services/mdt-material-service'
import MdtSetupModal from '../MdtSetupModal.vue'
import { resetClinicalSourceMode, setClinicalSourceMode } from '@/utils/clinical-source'

vi.mock('@/services/mdt-material-service', () => ({
  prepareMdt: vi.fn(),
  suggestMdt: vi.fn(),
  listMdtVersions: vi.fn(),
  submitMdt: vi.fn(),
  getMdtJob: vi.fn(),
  getMdtDraft: vi.fn(),
  MdtPrepareError: class extends Error {
    constructor(
      message: string,
      readonly status: number,
      readonly outdated = false,
    ) {
      super(message)
    }
  },
}))

const prepare = vi.mocked(prepareMdt)
const caseRef = { institute_id: 'SYN-I01', patient_id: 'SYN-P01', visit_id: 'MDT-S01' }
const morning = '2026-08-06T09:00:00+08:00'
const afternoon = '2026-08-06T14:00:00+08:00'

function snapshot(id: 'A' | 'B' = 'B'): PreparedCase {
  const late = id === 'B'
  return {
    admission_time: '2026-08-01T08:00:00+08:00',
    discharge_time: '2026-08-10T10:00:00+08:00',
    department: '心血管内科',
    default_mode: 'replay',
    default_anchor_record_id: 'B',
    anchors: [
      {
        anchor_type: 'consultation',
        anchor_record_id: 'A',
        record_time: morning,
        department: '肾内科',
        is_mdt: false,
      },
      {
        anchor_type: 'consultation',
        anchor_record_id: 'B',
        record_time: afternoon,
        department: '多学科会诊',
        is_mdt: true,
      },
    ],
    selected: {
      mode: 'replay',
      cutoff_time: late ? afternoon : morning,
      anchor: { anchor_type: 'consultation', anchor_record_id: id },
    },
    source_content_hash: id,
    availability: { lab: 'available', exam: late ? 'available' : 'empty', drug_order: 'missing' },
    estimated_counts: {
      intensive_docs: late ? 6 : 4,
      light_docs: 1,
      lab_items: 1,
      lab_rows: late ? 3 : 2,
      exam_reports: late ? 1 : 0,
      gaps: late ? 2 : 3,
    },
    consultation_requests: late
      ? [{ record_id: 'r1', request_time: '2026-08-06T11:00:00+08:00', purpose: '评估心功能' }]
      : [],
    prefill_reason: late ? '' : '未取得可独立核实的会诊申请目的',
    default_departments: late ? ['心内科', '麻醉科'] : ['肾内科'],
    clues: late
      ? [{ source: '检查报告', text: 'LVEF 38%' }]
      : [{ source: '病程转述', text: '肌酐升高' }],
    gaps: { qc: ['凝血结果缺失'], department_checklist: late ? [] : ['未见超声报告'] },
    warnings: ['病程时间缺失'],
  }
}

function show(regeneration?: { materialId: string; revision: number; hintId: string }, attachTo?: HTMLElement) {
  return mount(MdtSetupModal, {
    attachTo,
    props: { open: true, caseRef, regeneration },
    global: {
      stubs: {
        AModal: { props: ['open'], template: '<div v-if="open"><slot name="title"/><slot/></div>' },
        ASelect: { props: ['value'], template: '<div>{{ value.join("、") }}</div>' },
      },
    },
  })
}

beforeEach(() => {
  vi.resetAllMocks()
  prepare.mockReset().mockResolvedValue(snapshot())
  vi.mocked(listMdtVersions).mockResolvedValue({ materials: [] })
})

describe('MDT 生成设置', () => {
  const job = { material_id: 'M-1', job_id: 'J-1' }
  const offered = { text: '核查问题', sources: ['病程 08-03'], fact_ids: ['F1'] }
  const advice = { additions: [offered], refinements: [], departments: [] }
  const ready = { ...snapshot(), generation_enabled: true, source_token: 'S1' }
  async function enabled() {
    prepare.mockResolvedValue(ready)
    const wrapper = show()
    await flushPromises()
    return wrapper
  }

  it('原稿可空，采纳时保留 AI 原文和修订文本，确认后仅提交一次，进度失败重查原任务', async () => {
    const wrapper = await enabled()
    vi.mocked(suggestMdt).mockResolvedValue(advice)
    await action(wrapper, 'AI 补充建议').trigger('click')
    await flushPromises()
    expect(suggestMdt).toHaveBeenCalledWith(
      expect.objectContaining({ discussion_points: [], source_token: 'S1' }),
    )
    expect(wrapper.text()).toContain('病程 08-03')
    await action(wrapper, '修改后采纳').trigger('click')
    await wrapper.get('[aria-label="修改建议"]').setValue('确认后的问题')
    await action(wrapper, '确认采纳').trigger('click')
    const generate = action(wrapper, '生成材料')
    expect(generate.element.disabled).toBe(true)
    await wrapper.get('input[type=checkbox]').setValue(true)
    let release!: (value: typeof job) => void
    vi.mocked(submitMdt).mockReturnValueOnce(
      new Promise((resolve) => {
        release = resolve
      }),
    )
    vi.mocked(getMdtJob)
      .mockRejectedValueOnce(new Error('SYN-PRIVATE'))
      .mockResolvedValue({
        ...job,
        status: 'running',
        stage: 'S4',
        completed_batches: 1,
        total_batches: 2,
        percent: 45,
      })
    await generate.trigger('click')
    await generate.trigger('click')
    expect(submitMdt).toHaveBeenCalledTimes(1)
    expect(submitMdt).toHaveBeenCalledWith({
      ...caseRef,
      ...ready.selected,
      source_content_hash: 'B',
      source_token: 'S1',
      discussion_points: [{ text: '确认后的问题', origin: 'ai', ai_original: '核查问题' }],
      departments: ready.default_departments,
      length: 'standard',
      scene: 'internal',
      confirmed: true,
    })
    release(job)
    await flushPromises()
    expect(wrapper.text()).not.toContain('SYN-PRIVATE')
    await action(wrapper, '重新读取').trigger('click')
    await flushPromises()
    expect(getMdtJob).toHaveBeenLastCalledWith(caseRef, 'J-1')
    expect(wrapper.text()).toContain('45%')
    expect(wrapper.text()).toContain('1 / 2')
    wrapper.unmount()
  })

  it('完善可撤回，忽略不改稿，合成医生改稿保留到重取材，丢弃 AI 题和科室', async () => {
    const wrapper = await enabled()
    vi.mocked(suggestMdt).mockResolvedValue({
      ...advice,
      refinements: [{ ...offered, text: '完善后', index: 0 }],
      departments: [{ ...offered, text: '肾内科' }],
    })
    await wrapper.get('[aria-label="讨论点 1"]').setValue('医生原话')
    await wrapper.get('input[type=checkbox]').setValue(true)
    await action(wrapper, 'AI 补充建议').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('input[type=checkbox]').element.checked).toBe(false)
    await action(wrapper, '采纳').trigger('click')
    await action(wrapper, '忽略').trigger('click')
    await action(wrapper, '采纳').trigger('click')
    expect(wrapper.text()).toContain('AI 建议 · 肾内科')
    await action(wrapper, '撤回科室').trigger('click')
    await action(wrapper, '撤回采纳').trigger('click')
    expect(wrapper.get<HTMLTextAreaElement>('[aria-label="讨论点 1"]').element.value).toBe(
      '医生原话',
    )
    await action(wrapper, 'AI 补充建议').trigger('click')
    await flushPromises()
    await action(wrapper, '采纳').trigger('click')
    await action(wrapper, '采纳').trigger('click')
    await wrapper.get('input[type=checkbox]').setValue(true)
    vi.mocked(submitMdt).mockRejectedValueOnce(new MdtPrepareError('数据已更新', 409, true))
    await action(wrapper, '生成材料').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLTextAreaElement>('[aria-label="讨论点 1"]').element.value).toBe(
      '医生原话',
    )
    expect(wrapper.findAll('textarea')).toHaveLength(1)
    expect(wrapper.text()).toContain('取材已变化')
    expect(action(wrapper, '生成材料').element.disabled).toBe(true)
    wrapper.unmount()
  })

  it('原话改变后、锚点切换后均拒绝旧建议，撤权则清空原稿', async () => {
    const wrapper = await enabled()
    for (const change of ['原话', '锚点']) {
      let release!: (value: MdtSuggestions) => void
      vi.mocked(suggestMdt).mockReturnValueOnce(
        new Promise((resolve) => {
          release = resolve
        }),
      )
      await action(wrapper, 'AI 补充建议').trigger('click')
      if (change === '原话') await wrapper.get('textarea').setValue('修改医生原话')
      else {
        prepare.mockResolvedValueOnce({
          ...snapshot('A'),
          generation_enabled: true,
          source_token: 'S1',
        })
        await wrapper.get('[aria-label="会诊时间轴"] button').trigger('click')
      }
      release(advice)
      await flushPromises()
      expect(wrapper.text()).not.toContain('核查问题')
    }
    vi.mocked(suggestMdt).mockRejectedValueOnce(new MdtPrepareError('无权', 403))
    await action(wrapper, 'AI 补充建议').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('无权访问此材料')
    expect(wrapper.find('textarea').exists()).toBe(false)
    wrapper.unmount()
  })

  function syntheticDraft() {
    const block = {
      block_id: 'title',
      text: '测试概述',
      inferred: false,
      verification_status: 'verified',
      verification_notes: [],
      verification_issues: [],
      fact_ids: [],
    }
    const detail: MdtDraft = {
      material_id: 'M-1',
      status: 'draft',
      revision: 1,
      version: 1,
      source_outdated: true,
      ...ready.selected,
      scene: 'internal',
      length: 'standard',
      review_enabled: false,
      pending_director: false,
      first_signed_at: null,
      reviewed_at: null,
      permissions: {
        can_edit: false,
        can_review: false,
        can_archive: false,
        can_regenerate: false,
        can_compare: false,
      },
      blockers: [],
      block_actions: {},
      stats_json: {
        pending_count: 1,
        unread_alerts: 0,
        total_blocks: 4,
        intensive_docs: 6,
        light_docs: 1,
        reference_count: 3,
      },
      content_json: {
        title: block,
        summary: [{ ...block, block_id: 's', verification_status: 'citation_unverified' }],
        course: [block],
        diagnoses: [block],
        treatment: [],
        prior_consults: [],
        dept_focus: [],
        key_findings: [],
        labs: [],
        exams: [],
        orders: [],
        extra_hints: [],
        rule_hints: [],
        data_alerts: [],
        gaps: ready.gaps,
        warnings: [],
        discussion_points: [{ text: '测试问题', origin: 'doctor' }],
        departments: ['肾内科'],
        issues: [{ point_index: 1, conflict: block, evidence: [], ask_departments: ['肾内科'] }],
      },
    }
    return detail
  }

  const stopped = { history_only: true, generation_enabled: false, review_enabled: true } as const
  const history = {
    ...job,
    version: 3,
    status: 'draft',
    created_at: afternoon,
    mode: 'replay',
    cutoff_time: afternoon,
  } as const

  it('停用后只展示已授权历史材料，从列表直接只读查看，不查询任务', async () => {
    prepare.mockResolvedValueOnce(stopped)
    vi.mocked(listMdtVersions).mockResolvedValueOnce({
      ...stopped,
      materials: [history, { ...history, material_id: 'M-2', status: 'generating' }],
    })
    const wrapper = show(undefined, document.body)
    await flushPromises()
    expect(document.activeElement).toBe(wrapper.get('[aria-label="关闭"]').element)
    expect(listMdtVersions).toHaveBeenCalledWith(caseRef)
    expect(wrapper.text()).toContain('仅可查看已授权的历史材料')
    expect(wrapper.text()).toContain('第 3 版')
    expect(wrapper.text()).not.toMatch(/生成材料|进入审核|查看进度|补充建议|取材范围/)
    expect(wrapper.find('textarea').exists()).toBe(false)
    await action(wrapper, '查看材料').trigger('click')
    expect(wrapper.emitted('review')).toEqual([['M-1']])
    expect(getMdtJob).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  const firstPage = { ...stopped, materials: [history], next_before_version: 3 }
  const older = { ...history, material_id: 'M-0', version: 1 }

  it('历史翻页失败保留已加载的材料，按原游标重试可查看更早版本', async () => {
    prepare.mockResolvedValueOnce(stopped)
    vi.mocked(listMdtVersions)
      .mockResolvedValueOnce(firstPage)
      .mockRejectedValueOnce(new Error('SYN-PRIVATE'))
      .mockResolvedValueOnce({ ...stopped, materials: [older], next_before_version: null })
    const wrapper = show()
    await flushPromises()
    await action(wrapper, '加载更早版本').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('第 3 版')
    expect(wrapper.text()).not.toContain('SYN-PRIVATE')
    await action(wrapper, '重新读取').trigger('click')
    await flushPromises()
    expect(vi.mocked(listMdtVersions).mock.calls).toEqual([[caseRef], [caseRef, 3], [caseRef, 3]])
    expect(wrapper.text()).toContain('第 1 版')
    expect(wrapper.text()).not.toContain('加载更早版本')
    const actions = wrapper.findAll('details button')
    expect(actions).toHaveLength(2)
    await actions[1].trigger('click')
    expect(wrapper.emitted('review')).toEqual([['M-0']])
    wrapper.unmount()
  })

  it('旧入口翻页跨过无可查看草稿的一页，预览返回后保留已加载版本', async () => {
    const legacy = { ...stopped, review_enabled: false }
    prepare.mockResolvedValueOnce(legacy)
    vi.mocked(listMdtVersions)
      .mockResolvedValueOnce({
        ...legacy,
        materials: [{ ...history, status: 'failed' }],
        next_before_version: 3,
      })
      .mockResolvedValueOnce({ ...legacy, materials: [older], next_before_version: null })
    vi.mocked(getMdtDraft).mockResolvedValueOnce({
      ...syntheticDraft(),
      material_id: older.material_id,
      history_only: true,
    })
    const wrapper = show()
    await flushPromises()
    expect(wrapper.text()).not.toContain('暂无可查看')
    await action(wrapper, '加载更早版本').trigger('click')
    await flushPromises()
    await action(wrapper, '查看草稿').trigger('click')
    await flushPromises()
    await action(wrapper, '返回历史材料').trigger('click')
    expect(wrapper.text()).toContain('第 1 版')
    expect(listMdtVersions).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it.each(['恢复启用', '审核权限变更', '病例变更', '临床来源变更'])(
    '历史翻页期间%s，禁止混入上一页或迟到结果',
    async (change) => {
      prepare.mockResolvedValue(stopped)
      let release!: (page: Awaited<ReturnType<typeof listMdtVersions>>) => void
      vi.mocked(listMdtVersions)
        .mockResolvedValueOnce(firstPage)
        .mockReturnValueOnce(
          new Promise((resolve) => {
            release = resolve
          }),
        )
        .mockResolvedValueOnce({ ...stopped, materials: [] })
      const wrapper = show()
      try {
        await flushPromises()
        const load = action(wrapper, '加载更早版本')
        await load.trigger('click')
        expect(load.element.disabled).toBe(true)
        if (change === '病例变更')
          await wrapper.setProps({ caseRef: { ...caseRef, visit_id: 'MDT-S02' } })
        if (change === '临床来源变更') setClinicalSourceMode('legacy_compat', 'legacy_pg')
        release({
          history_only: change !== '恢复启用',
          review_enabled: change !== '审核权限变更',
          materials: [older],
        })
        await flushPromises()
        expect(wrapper.text()).not.toMatch(/第 [13] 版|查看材料|查看草稿|加载更早版本|进入审核/)
        if (change === '恢复启用' || change === '审核权限变更') {
          expect(wrapper.text()).toContain('请重新打开')
        }
      } finally {
        wrapper.unmount()
        resetClinicalSourceMode()
      }
    },
  )

  it('启用状态的最近任务不允许翻页', async () => {
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ ...firstPage, history_only: false })
    const wrapper = await enabled()
    expect(wrapper.text()).toContain('第 3 版')
    expect(wrapper.text()).not.toContain('加载更早版本')
    wrapper.unmount()
  })

  it('审核未启用时只读预览发起人的草稿，返回历史不开放设置', async () => {
    prepare.mockResolvedValueOnce({ ...stopped, review_enabled: false })
    vi.mocked(listMdtVersions).mockResolvedValue({
      history_only: true,
      review_enabled: false,
      materials: [history, { ...history, material_id: 'M-2', status: 'reviewed' }],
    })
    const draft = syntheticDraft()
    draft.stats_json.pending_count = 0
    draft.content_json.summary = [
      { ...draft.content_json.title, block_id: 's1', verification_status: 'edited_by_doctor' },
      { ...draft.content_json.title, block_id: 's2', verification_status: 'confirmed_by_doctor' },
    ]
    draft.content_json.dept_focus = [
      { dept: '肿瘤科', items: [], empty_reason: '该科室未配置核对清单' },
      { dept: '旧科室', items: [] },
    ]
    vi.mocked(getMdtDraft).mockResolvedValueOnce({ ...draft, history_only: true })
    const wrapper = show()
    await flushPromises()
    expect(wrapper.text()).not.toMatch(/已审核|查看材料|进入审核/)
    await action(wrapper, '查看草稿').trigger('click')
    await flushPromises()
    const preview = wrapper.get('[aria-label="只读草稿"]')
    expect(preview.text()).toContain('测试概述')
    expect(preview.text()).toContain('AI 根据现有病历资料整理，仅供 MDT 讨论参考，请结合原始资料审核确认。')
    expect(preview.text()).not.toContain('待确认')
    expect(preview.find('.mq-status--warning').exists()).toBe(false)
    expect(preview.text()).toContain('肿瘤科 · 该科室未配置核对清单')
    expect(preview.text()).toContain('旧科室 · 相关证据见原始临床资料')
    expect(getMdtJob).not.toHaveBeenCalled()
    await action(wrapper, '返回历史材料').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toMatch(/测试概述|取材范围|生成材料/)
    wrapper.unmount()
  })

  it.each(['详情', '取材', '列表'])(
    '重新生成期间%s返回停用时，清空原稿和取材信息',
    async (step) => {
      const draft = syntheticDraft()
      draft.review_enabled = true
      draft.permissions.can_regenerate = true
      draft.history_only = step === '详情'
      vi.mocked(getMdtDraft).mockResolvedValueOnce(draft)
      prepare.mockResolvedValueOnce(step === '取材' ? stopped : ready)
      vi.mocked(listMdtVersions).mockResolvedValueOnce({ ...stopped, materials: [] })
      const wrapper = show({ materialId: 'M-1', revision: 1, hintId: '' })
      await flushPromises()
      expect(wrapper.text()).toContain('暂无可查看的历史材料')
      expect(wrapper.text()).not.toMatch(/测试问题|心血管内科|LVEF|生成新版本/)
      expect(wrapper.find('textarea').exists()).toBe(false)
      if (step === '详情') expect(prepare).not.toHaveBeenCalled()
      expect(submitMdt).not.toHaveBeenCalled()
      wrapper.unmount()
    },
  )

  it('切换病例后丢弃上一个病例迟到的历史列表，撤权后不显示就诊号', async () => {
    prepare.mockResolvedValue(stopped)
    let release!: (value: { materials: (typeof history)[] }) => void
    vi.mocked(listMdtVersions)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          release = resolve
        }),
      )
      .mockRejectedValueOnce(new MdtPrepareError('已撤权', 403))
    const wrapper = show()
    await flushPromises()
    await wrapper.setProps({ caseRef: { ...caseRef, visit_id: 'MDT-S02' } })
    release({ materials: [history] })
    await flushPromises()
    expect(wrapper.text()).toContain('无权访问此材料')
    expect(wrapper.text()).not.toMatch(/MDT-S0|第 3 版|查看草稿/)
    wrapper.unmount()
  })

  it('待二审从列表直达正式审核，不请求他人的任务进度', async () => {
    vi.mocked(listMdtVersions).mockResolvedValueOnce({
      materials: [
        {
          ...job,
          status: 'draft',
          version: 2,
          mode: 'replay',
          cutoff_time: afternoon,
          created_at: afternoon,
          review_enabled: true,
          pending_director: true,
        },
      ],
    })
    const wrapper = await enabled()
    expect(wrapper.text()).toContain('待二审')
    await action(wrapper, '进入审核').trigger('click')
    expect(wrapper.emitted('review')).toEqual([['M-1']])
    expect(getMdtJob).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('从审核页采纳提示后重取原版范围，明确确认后才生成新稿', async () => {
    const draft = syntheticDraft()
    draft.review_enabled = true
    draft.source_outdated = false
    draft.permissions.can_regenerate = true
    draft.content_json.extra_hints = [
      { ...draft.content_json.title, block_id: 'hint-1', text: '需补充哪些检查？' },
    ]
    vi.mocked(getMdtDraft).mockResolvedValueOnce(draft)
    prepare.mockResolvedValueOnce(ready)
    const wrapper = show({ materialId: 'M-1', revision: 1, hintId: 'hint-1' })
    await flushPromises()
    expect(getMdtDraft).toHaveBeenCalledWith(caseRef, 'M-1')
    expect(prepare).toHaveBeenCalledWith({
      ...caseRef,
      mode: 'replay',
      cutoff_time: afternoon,
      ...ready.selected.anchor,
    })
    expect(wrapper.findAll('textarea').map((item) => item.element.value)).toEqual([
      '测试问题',
      '需补充哪些检查？',
    ])
    expect(submitMdt).not.toHaveBeenCalled()
    expect(action(wrapper, '生成新版本').attributes('disabled')).toBeDefined()
    await wrapper.get('input[type=checkbox]').setValue(true)
    await action(wrapper, '生成新版本').trigger('click')
    expect(submitMdt).toHaveBeenCalledWith(
      expect.objectContaining({
        confirmed: true,
        departments: ['肾内科'],
        discussion_points: [
          { text: '测试问题', origin: 'doctor' },
          { text: '需补充哪些检查？', origin: 'ai', ai_original: '需补充哪些检查？' },
        ],
      }),
    )
    wrapper.unmount()
  })

  it('回设置时修订号冲突不回填草稿或触发生成', async () => {
    const draft = syntheticDraft()
    draft.review_enabled = true
    draft.permissions.can_regenerate = true
    vi.mocked(getMdtDraft).mockResolvedValueOnce(draft)
    const wrapper = show({ materialId: 'M-1', revision: 2, hintId: 'hint-1' })
    await flushPromises()
    expect(wrapper.text()).toContain('材料已更新')
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(prepare).not.toHaveBeenCalled()
    expect(submitMdt).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('重新进入可找回原任务，成功后只读显示草稿，关闭前进入其他病例不残留原文', async () => {
    vi.mocked(listMdtVersions).mockResolvedValueOnce({
      materials: [
        {
          ...job,
          status: 'generating',
          version: 1,
          created_at: afternoon,
          mode: 'replay',
          cutoff_time: afternoon,
        },
      ],
    })
    const wrapper = await enabled()
    const detail = syntheticDraft()
    vi.mocked(getMdtJob).mockResolvedValueOnce({
      ...job,
      status: 'succeeded',
      percent: 100,
      stage: 'S7',
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(detail)
    await action(wrapper, '查看进度').trigger('click')
    await flushPromises()
    expect(getMdtDraft).toHaveBeenCalledWith(caseRef, job.material_id)
    expect(wrapper.text()).toContain('AI 根据现有病历资料整理，仅供 MDT 讨论参考')
    expect(wrapper.text()).toContain('测试概述')
    expect(wrapper.text()).toContain('五、原始临床资料')
    expect(wrapper.text()).toContain('六、MDT 讨论意见')
    expect(wrapper.text()).not.toContain('引文待核')
    expect(wrapper.text()).toContain('病历资料已更新')
    expect(wrapper.text()).not.toMatch(/审核通过|导出|复制/)
    await wrapper.setProps({ caseRef: { ...caseRef, patient_id: 'SYN-P02' } })
    expect(wrapper.text()).not.toContain('测试概述')
    wrapper.unmount()
  })
  it('页签来源改变后丢弃原来源的在途结果', async () => {
    const wrapper = show()
    try {
      setClinicalSourceMode('legacy_compat', 'legacy_pg')
      await flushPromises()
      expect(wrapper.text()).toContain('临床来源已变更')
      expect(wrapper.text()).not.toMatch(/LVEF|心血管内科|MDT-S01/)
    } finally {
      wrapper.unmount()
      resetClinicalSourceMode()
    }
  })

  it('切换同日锚点立即清空旧范围，迟到的下午响应不覆盖上午，保留手写稿并重新确认', async () => {
    const wrapper = show()
    await flushPromises()
    expect(prepare).toHaveBeenCalledWith(caseRef)
    expect(wrapper.text()).toContain('LVEF 38%')
    expect(wrapper.text()).toContain('评估心功能')
    expect(wrapper.text()).toContain('麻醉科')
    await wrapper.get('textarea').setValue('医生手写问题')
    await wrapper.get('input[type=checkbox]').setValue(true)
    const [a, b] = wrapper.findAll('[aria-label="会诊时间轴"] button')
    prepare.mockResolvedValueOnce(snapshot('A'))
    await a.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('范围已变，请重新确认')
    expect(wrapper.get('input[type=checkbox]').element).toHaveProperty('checked', false)

    let release!: (response: PreparedCase) => void
    prepare.mockReturnValueOnce(
      new Promise((resolve) => {
        release = resolve
      }),
    )
    await b.trigger('click')
    expect(wrapper.text()).not.toContain('肌酐升高')
    expect(wrapper.find('[aria-label="生成计划"]').exists()).toBe(false)
    prepare.mockResolvedValueOnce(snapshot('A'))
    await a.trigger('click')
    release(snapshot())
    await flushPromises()
    expect(wrapper.get('textarea').element.value).toBe('医生手写问题')
    expect(wrapper.text()).toContain('肌酐升高')
    expect(wrapper.text()).toContain('时段内无记录')
    expect(wrapper.text()).toContain('缺表')
    expect(wrapper.text()).toContain('未见超声报告')
    expect(wrapper.text()).not.toMatch(/评估心功能|LVEF|麻醉科/)
    expect(wrapper.get('[aria-label="生成计划"]').text()).toContain('4')
  })

  function action(wrapper: ReturnType<typeof show>, text: string) {
    const button = wrapper.findAll('button').find((element) => element.text() === text)
    if (!button) throw new Error('未找到按钮 ' + text)
    return button
  }

  it('前调截止时点保留会诊锚点、沿用院区时区，禁止选择锚点之后的时间', async () => {
    const wrapper = show()
    await flushPromises()
    const time = wrapper.get('input[type=datetime-local]')
    await time.setValue('2026-08-06T14:01')
    expect(wrapper.text()).toContain('入院时间与所选时点之间')
    expect(action(wrapper, '应用时间').element.disabled).toBe(true)
    expect(wrapper.text()).not.toContain('LVEF')
    await time.setValue('2026-08-06T11:00')
    await action(wrapper, '应用时间').trigger('click')
    expect(prepare).toHaveBeenLastCalledWith({
      ...caseRef,
      mode: 'replay',
      anchor_type: 'consultation',
      anchor_record_id: 'B',
      cutoff_time: '2026-08-06T11:00:00+08:00',
    })
  })

  it('没有默认记录时复盘锁定为出院时刻，切至手动回放清除复盘资料', async () => {
    const source = snapshot()
    const discharge = '2026-08-10T10:00:00+08:00'
    prepare.mockResolvedValueOnce({
      ...source,
      default_mode: 'post_discharge',
      default_anchor_record_id: null,
      anchors: [],
      selected: { mode: 'post_discharge', cutoff_time: discharge, anchor: null },
    })
    const wrapper = show()
    await flushPromises()
    expect(wrapper.text()).toContain('未找到默认会诊时点')
    expect(wrapper.text()).toContain('出院后复盘材料')
    expect(wrapper.find('input[type=datetime-local]').exists()).toBe(false)
    await action(wrapper, '出院回放').trigger('click')
    expect(wrapper.text()).not.toContain('LVEF')
    expect(prepare).toHaveBeenCalledTimes(1)
    await wrapper.get('input[type=datetime-local]').setValue('2026-08-06T09:00')
    await action(wrapper, '应用时间').trigger('click')
    expect(prepare).toHaveBeenLastCalledWith({
      ...caseRef,
      mode: 'replay',
      anchor_type: 'manual',
      anchor_record_id: null,
      cutoff_time: morning,
    })
    await action(wrapper, '出院后复盘').trigger('click')
    expect(prepare).toHaveBeenLastCalledWith({ ...caseRef, mode: 'post_discharge' })
  })

  it('实时模式以服务端时间为上限，无需会诊记录', async () => {
    prepare.mockResolvedValueOnce({
      ...snapshot(),
      discharge_time: null,
      default_mode: 'live',
      default_anchor_record_id: null,
      selected: { mode: 'live', cutoff_time: afternoon, anchor: null },
    })
    const wrapper = show()
    await flushPromises()
    expect(wrapper.text()).toContain('在院实时')
    expect(wrapper.text()).not.toContain('出院回放')
    const input = wrapper.get('input[type=datetime-local]')
    expect(input.attributes('max')).toBe('2026-08-06T14:00:00')
    await input.setValue('2026-08-06T09:00')
    await action(wrapper, '应用时间').trigger('click')
    expect(prepare).toHaveBeenLastCalledWith({ ...caseRef, mode: 'live', cutoff_time: morning })
  })

  it('申请目的由医生主动加入，最多五个讨论点，空白或编辑后须重新确认，未接入的操作禁用', async () => {
    const wrapper = show()
    await flushPromises()
    const check = wrapper.get<HTMLInputElement>('input[type=checkbox]')
    expect(check.element.disabled).toBe(true)
    expect(wrapper.get('textarea').element.value).toBe('')
    await action(wrapper, '加入讨论点').trigger('click')
    expect(wrapper.get('textarea').element.value).toBe('评估心功能')
    await check.setValue(true)
    await wrapper.get('textarea').setValue('修改后的问题')
    expect(check.element.checked).toBe(false)
    const add = action(wrapper, '添加讨论点')
    for (let index = 1; index < 5; ++index) await add.trigger('click')
    expect(wrapper.findAll('textarea')).toHaveLength(5)
    expect(add.element.disabled).toBe(true)
    expect(check.element.disabled).toBe(true)
    await wrapper.get('[aria-label="删除讨论点 2"]').trigger('click')
    expect(add.element.disabled).toBe(false)
    await wrapper.get('[aria-label="会诊时间轴"] button').trigger('click')
    expect(wrapper.findAll('textarea').map((row) => row.element.value)).not.toContain(
      '修改后的问题',
    )
    expect(action(wrapper, 'AI 补充建议').element.disabled).toBe(true)
    expect(action(wrapper, '生成材料').element.disabled).toBe(true)
    await action(wrapper, '取消').trigger('click')
    expect(wrapper.emitted('update:open')).toEqual([[false]])
  })

  it('同就诊号跨院重置问题和规格，关闭后忽略尚未返回的准备结果', async () => {
    const wrapper = show()
    await flushPromises()
    await wrapper.get('textarea').setValue('旧稿')
    await wrapper.get('select').setValue('brief')
    const other = { ...caseRef, institute_id: 'SYN-I02' }
    prepare.mockResolvedValueOnce(snapshot('A'))
    await wrapper.setProps({ caseRef: other })
    await flushPromises()
    expect(prepare).toHaveBeenLastCalledWith(other)
    expect(wrapper.get('textarea').element.value).toBe('')
    expect(wrapper.get('select').element.value).toBe('standard')
    expect(wrapper.text()).not.toContain('LVEF')
    let release!: (response: PreparedCase) => void
    prepare.mockReturnValueOnce(
      new Promise((resolve) => {
        release = resolve
      }),
    )
    await wrapper.setProps({ caseRef })
    await wrapper.setProps({ open: false })
    prepare.mockResolvedValueOnce(snapshot('A'))
    await wrapper.setProps({ open: true })
    release(snapshot())
    await flushPromises()
    expect(wrapper.text()).not.toContain('LVEF')
  })

  it.each([
    [403, '无权访问此材料'],
    [409, '临床来源已变更，请重新进入病历。'],
  ] as const)(
    '读取失败不显示旧统计，重试同一范围返回 %i 后清空所有病例信息',
    async (status, message) => {
      const wrapper = show()
      await flushPromises()
      await wrapper.get('textarea').setValue('旧稿')
      prepare.mockRejectedValueOnce(new Error('不得展示的底层错误'))
      await wrapper.get('[aria-label="会诊时间轴"] button').trigger('click')
      await flushPromises()
      expect(wrapper.text()).toContain('读取病例资料失败')
      expect(wrapper.text()).not.toMatch(/底层错误|LVEF|精读文书/)
      const failed = prepare.mock.calls[1][0]
      prepare.mockRejectedValueOnce(new MdtPrepareError(message, status))
      await action(wrapper, '重试').trigger('click')
      await flushPromises()
      expect(prepare).toHaveBeenLastCalledWith(failed)
      expect(wrapper.text()).toContain(message)
      expect(wrapper.text()).not.toMatch(/MDT-S01|2026|心血管内科/)
      expect(wrapper.find('textarea').exists()).toBe(false)
    },
  )
})
