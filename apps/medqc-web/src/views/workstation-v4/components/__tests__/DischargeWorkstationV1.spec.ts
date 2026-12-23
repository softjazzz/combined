import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { buildReviewedJsonPayload } from '@/services/discharge-records'
import DischargeRecordPanel from '../DischargeRecordPanel.vue'

const post = vi.hoisted(() => vi.fn())
const put = vi.hoisted(() => vi.fn())
vi.mock('@/services/apiService', () => ({ apiClient: { post, put } }))

const identityA = { institute_id: 'inst-1', patient_id: 'pat-1', visit_id: 'visit-A' }
const identityB = { institute_id: 'inst-1', patient_id: 'pat-2', visit_id: 'visit-B' }
const baseDocs = [
  { key: 'doc-1', document_id: 'doc-1', document_type: 'progress_note', title: '病程记录', content: '2026-03-02 查房记录正文' },
]

function makeCoverage(overrideSources?: unknown[]) {
  return {
    refreshed_at: '2026-03-10 09:30',
    refresh_mode: 'cdm_reread',
    his_live_sync: {
      enabled: false,
      status: 'pending_field_validation',
      label: '从院内系统更新（待现场同步验证，当前仅模拟状态）',
    },
    inpatient_mode_notice: '在院拟出院态不以拟出院日期替代实际出院时间。',
    sources: overrideSources ?? [
      { source_key: 'admission_record', label: '入院记录', status: 'available', status_label: '已获取', count: 1, latest_time: '2026-03-01 10:00' },
      { source_key: 'diagnoses', label: '诊断信息', status: 'unknown_coverage', status_label: '覆盖未知', basis: '未取得结构化出院诊断，可能存在迟到新增' },
      { source_key: 'pathology_reports', label: '病理报告', status: 'empty_confirmed', status_label: '确认无记录', basis: '未见病理送检依据，不显示待回报' },
      { source_key: 'discharge_prescriptions', label: '出院带药处方', status: 'available', status_label: '已获取', count: 2 },
    ],
    summary_warnings: ['诊断信息覆盖未知，请结合 HIS 核实。'],
  }
}

function makeRichDraft(overrides: Record<string, unknown> = {}) {
  return {
    mode: 'replay',
    can_review: true,
    version: 'a'.repeat(64),
    department: '呼吸内科',
    admission: '2026-03-01',
    discharge: '2026-03-08',
    discharge_source: '出院登记',
    deadline: '2026-03-09 10:00',
    method: 'flash_c',
    blockers: [],
    warnings: [],
    reminders: [],
    oncology: false,
    draft_revision: 0,
    coverage: makeCoverage(),
    lab_trends: {
      items: [
        {
          trend_key: 'lymph_pct|全血|%',
          canonical_name: '淋巴细胞百分数',
          raw_names: ['*淋巴细胞百分数测定'],
          specimen: '全血',
          unit: '%',
          is_abnormal_series: true,
          point_count: 2,
          points: [
            { value_raw: '14.9', unit: '%', time: '2026-03-02 08:00', reference_range: '20-50', abnormal_indicator: 'L', document_id: 'lab-1' },
            { value_raw: '20.4', unit: '%', time: '2026-03-07 08:00', reference_range: '20-50', abnormal_indicator: '', document_id: 'lab-2' },
          ],
          numeric_change: '14.9% -> 20.4% (+5.5%)',
          reference_shift: '偏低(L) -> 正常',
          clinical_direction: '回升至正常',
          insert_text: '淋巴细胞百分数由 14.9%（偏低，2026-03-02）回升至 20.4%（正常，2026-03-07）',
          source_document_ids: ['lab-1', 'lab-2'],
          warnings: [],
        },
        {
          trend_key: 'wbc|全血|10^9/L',
          canonical_name: '白细胞计数',
          raw_names: ['白细胞计数'],
          specimen: '全血',
          unit: '10^9/L',
          is_abnormal_series: false,
          point_count: 2,
          points: [],
          numeric_change: '6.2 -> 6.5 10^9/L',
          reference_shift: '正常 -> 正常',
          clinical_direction: '稳定',
          insert_text: '白细胞计数稳定在 6.2-6.5×10^9/L',
          source_document_ids: ['lab-1'],
          warnings: [],
        },
      ],
      unmerged_notes: ['C反应蛋白存在异单位记录（mg/L 与 μg/L），未自动合并。'],
      total_count: 2,
      abnormal_count: 1,
    },
    verification: {
      prescription: 'available',
      opinions: [],
      diagnoses: [],
      late_diagnosis: false,
    },
    fields: [
      { key: 'admission_dx', title: '入院诊断', text: '社区获得性肺炎', locked: true, source: '诊断登记', evidence: [] },
      { key: 'discharge_dx', title: '出院诊断', text: '社区获得性肺炎', locked: false, source: '', evidence: [] },
      { key: 'medication', title: '出院带药', text: '阿莫西林 0.5g 口服 tid', locked: true, source: '有效处方', evidence: [] },
      { key: 'entry', title: '入院情况', text: '发热咳嗽3天入院。', locked: false, source: '', evidence: [] },
      { key: 'course', title: '诊疗经过', text: '入院后予抗感染及对症支持治疗，病情好转。', locked: false, source: '', evidence: [] },
      { key: 'condition', title: '出院情况', text: '一般情况可，无发热。', locked: false, source: '', evidence: [] },
      { key: 'advice', title: '出院医嘱', text: '1周后呼吸科门诊复查。', locked: false, source: '', evidence: [] },
    ],
    ...overrides,
  }
}

const modalStub = {
  props: ['open', 'title'],
  emits: ['update:open', 'ok', 'cancel'],
  template: `
    <div v-if="open" class="stub-modal" :data-modal-title="title">
      <slot />
      <button type="button" class="stub-modal-ok" @click="$emit('ok')">OK</button>
      <button type="button" class="stub-modal-cancel" @click="$emit('cancel')">Cancel</button>
    </div>
  `,
}
const drawerStub = {
  props: ['open', 'title'],
  emits: ['update:open'],
  template: `<div v-if="open" class="stub-drawer" :data-drawer-title="title"><slot /></div>`,
}
const modalDrawerStubs = {
  Modal: modalStub,
  AModal: modalStub,
  Drawer: drawerStub,
  ADrawer: drawerStub,
  teleport: true,
}

describe('AI 医生工作台 V1.0 全闭环 UI', () => {
  beforeEach(() => {
    post.mockReset()
    put.mockReset()
  })

  it('AC-01/02：顶部覆盖状态条区分7态与双刷新按钮，重新读取发现差异时失效旧审核并提醒', async () => {
    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="material-coverage-bar"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="coverage-source-diagnoses"]').text()).toContain('覆盖未知')
    expect(wrapper.get('[data-testid="coverage-source-pathology_reports"]').text()).toContain('确认无记录')
    expect(wrapper.get('[data-testid="coverage-source-pathology_reports"]').text()).not.toContain('已送检待回报')

    // 点击「从院内系统更新（待现场验证）」仅提示模拟态，不发伪造实时接口
    await wrapper.get('[data-testid="his-live-sync-btn"]').trigger('click')
    expect(wrapper.get('[data-testid="his-sync-sim-notice"]').text()).toContain('待现场同步验证')
    expect(post).toHaveBeenCalledTimes(1)

    // 先完成自检，再点击「重新读取现有资料」返回新 version + 新来源状态 -> 立即失效旧自检并展示差异提醒
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: {}, check_id: 'c-cov' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('footer button').text()).toContain('审核并准备导出')

    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          ...makeRichDraft({ version: 'b'.repeat(64) }),
          coverage: makeCoverage([
            { source_key: 'admission_record', label: '入院记录', status: 'available', status_label: '已获取', count: 1 },
            { source_key: 'diagnoses', label: '诊断信息', status: 'available', status_label: '已获取', count: 2 },
            { source_key: 'pathology_reports', label: '病理报告', status: 'pending_report', status_label: '已送检待回报', basis: '见病理送检单 #99' },
            { source_key: 'discharge_prescriptions', label: '出院带药处方', status: 'available', status_label: '已获取', count: 2 },
          ]),
        },
      },
    })
    await wrapper.get('[data-testid="refresh-cdm-btn"]').trigger('click')
    await flushPromises()

    expect(post.mock.calls[2][0]).toBe('/api/v1/discharge-records/prepare')
    expect(wrapper.get('[data-testid="material-diff-banner"]').text()).toContain('材料变化')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    wrapper.unmount()
  })

  it('生成前确认弹窗：严格分栏写作指令与医生确认补充事实，锁定诊断只读、解锁诊断可核定并传参至 /generate', async () => {
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          ...makeRichDraft({
            mode: 'inpatient',
            fields: [
              { key: 'admission_dx', title: '入院诊断', text: '急性肺炎', locked: true, source: '诊断登记', evidence: [] },
              { key: 'discharge_dx', title: '出院诊断', text: '', locked: false, source: '', evidence: [] },
              { key: 'medication', title: '出院带药', text: '阿莫西林', locked: true, source: '有效处方', evidence: [] },
            ],
            available_styles: {
              active: { profile_key: 'respiratory', display_name: '呼吸科标准', detail_level: 'standard' },
              options: [
                { profile_key: 'default', display_name: '全院默认' },
                { profile_key: 'respiratory', display_name: '呼吸科标准' },
              ],
            },
          }),
        },
      },
    })

    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })

    await wrapper.get('[data-testid="open-pregen-btn"]').trigger('click')
    await flushPromises()

    expect(post.mock.calls[0][0]).toBe('/api/v1/discharge-records/prepare')
    expect(wrapper.get('[data-testid="pregen-dx-admission_dx"]').text()).toContain('来源已锁定 · 只读')
    expect(wrapper.find('[data-testid="pregen-dx-input-admission_dx"]').exists()).toBe(false)

    // 填写解锁出院诊断、写作指令、并添加一条医生明确确认补充事实
    await wrapper.get('[data-testid="pregen-dx-input-discharge_dx"]').setValue('肺炎（好转）')
    await wrapper.get('[data-testid="pregen-writing-instructions-input"]').setValue('按时间顺序精简表述')
    await wrapper.get('[data-testid="pregen-supplement-input"]').setValue('患者出院前复查体温正常')
    await wrapper.get('[data-testid="pregen-add-supplement-btn"]').trigger('click')
    expect(wrapper.get('[data-testid="pregen-supplement-list"]').text()).toContain('患者出院前复查体温正常')

    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    await wrapper.get('[data-modal-title="生成前材料与指令确认"] .stub-modal-ok').trigger('click')
    await flushPromises()

    expect(post.mock.calls[1][0]).toBe('/api/v1/discharge-records/generate')
    expect(post.mock.calls[1][1]).toMatchObject({
      ...identityA,
      style_profile_key: 'respiratory',
      writing_instructions: ['按时间顺序精简表述'],
      draft_diagnosis_overrides: { discharge_dx: '肺炎（好转）' },
    })
    expect(post.mock.calls[1][1].confirmed_supplements).toHaveLength(1)
    expect(post.mock.calls[1][1].confirmed_supplements[0]).toMatchObject({
      category: 'doctor_confirmed_fact',
      text: '患者出院前复查体温正常',
    })
    wrapper.unmount()
  })

  it('七字段合同 + AI局部修改抽屉：手工编辑保护默认不勾选授权、Diff展示与>=10步撤销且递增revision', async () => {
    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 上方 3 个结构化核对卡独立存在，锁定入院诊断可提差异备注而不修改锁定原文
    expect(wrapper.get('[data-testid="structured-check-cards"]').findAll('[data-section]')).toHaveLength(3)
    expect(wrapper.get('[data-testid="prose-editor-group"]').findAll('[data-section]')).toHaveLength(4)
    await wrapper.get('[data-testid="toggle-diff-note-admission_dx"]').trigger('click')
    await wrapper.get('[aria-label="入院诊断差异备注"]').setValue('HIS 主诊断待补右侧标注')
    expect(wrapper.get('[data-testid="locked-value-admission_dx"]').text()).toBe('社区获得性肺炎')

    // 连续编辑 11 步，验证支持 >=10 步撤销且每次撤销修订号严格递增
    const courseEditor = wrapper.get('[aria-label="诊疗经过"]')
    for (let i = 1; i <= 11; i += 1) {
      await courseEditor.setValue(`第${i}次手稿修订内容。`)
    }
    const revBeforeUndo = Number(wrapper.get('[data-testid="draft-revision-badge"]').attributes('data-local-edit-seq'))
    for (let i = 0; i < 10; i += 1) {
      await wrapper.get('[data-testid="global-undo-btn"]').trigger('click')
    }
    expect((courseEditor.element as HTMLTextAreaElement).value).toBe('第1次手稿修订内容。')
    const revAfterUndo = Number(wrapper.get('[data-testid="draft-revision-badge"]').attributes('data-local-edit-seq'))
    expect(revAfterUndo).toBe(revBeforeUndo + 10)

    // 打开 AI 局部修改抽屉并模拟返回涉及手工编辑区的 Diff
    await wrapper.get('[data-testid="ai-revise-btn-course"]').trigger('click')
    await wrapper.get('[data-testid="revise-instruction-input"]').setValue('精简表述')
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          field_key: 'course',
          original_text: '第1次手稿修订内容。',
          candidate_text: '精简后诊疗经过。',
          diff_ops: [
            { op: 'delete', text: '第1次手稿修订内容。' },
            { op: 'insert', text: '精简后诊疗经过。' },
          ],
          touched_manual_ranges: [{ start: 0, end: 9, field_key: 'course', label: '手工修改区 #1' }],
          requires_manual_overwrite_confirm: true,
          l1_issues: [],
          rejected_unconfirmed_expansions: [],
          affects_medication_confirmation: false,
        },
      },
    })
    await wrapper.get('[data-testid="submit-revision-btn"]').trigger('click')
    await flushPromises()

    // 涉及手工编辑区：警告出现、授权框默认不勾选、采纳按钮禁用
    expect(wrapper.find('[data-testid="manual-overwrite-warning"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="revise-diff-view"]').findAll('[data-diff-op="delete"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="revise-diff-view"]').findAll('[data-diff-op="insert"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="adopt-revision-btn"]').attributes('disabled')).toBeDefined()

    // 明确勾选授权后允许采纳
    await wrapper.get('[data-testid="allow-overwrite-manual-checkbox"]').setValue(true)
    expect(wrapper.get('[data-testid="adopt-revision-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-testid="adopt-revision-btn"]').trigger('click')
    expect((courseEditor.element as HTMLTextAreaElement).value).toBe('精简后诊疗经过。')
    wrapper.unmount()
  })

  it('AC-06 并发与迟到响应隔离：改写期间继续输入丢弃迟到响应，切换患者立即中止并清空状态', async () => {
    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 发起 AI 局部修改（挂起 Promise）
    let resolveLateRevise!: (val: unknown) => void
    post.mockReturnValueOnce(new Promise((resolve) => { resolveLateRevise = resolve }))
    await wrapper.get('[data-testid="ai-revise-btn-course"]').trigger('click')
    await wrapper.get('[data-testid="revise-instruction-input"]').setValue('润色')
    await wrapper.get('[data-testid="submit-revision-btn"]').trigger('click')

    // AI 返回前医生继续输入 -> draftRevision 递增
    await wrapper.get('[aria-label="诊疗经过"]').setValue('医生最新手稿，绝不可被迟到响应覆盖。')

    // 迟到响应到达 -> 必须丢弃并提示，不渲染旧建议、不覆盖正文
    resolveLateRevise({
      data: {
        success: true,
        data: {
          field_key: 'course',
          original_text: '旧文本',
          candidate_text: '过期AI覆盖稿',
          diff_ops: [],
          touched_manual_ranges: [],
          l1_issues: [],
          rejected_unconfirmed_expansions: [],
          affects_medication_confirmation: false,
        },
      },
    })
    await flushPromises()
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe(
      '医生最新手稿，绝不可被迟到响应覆盖。',
    )
    expect(wrapper.find('[data-testid="revise-result-panel"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="stale-response-notice"]').text()).toContain('丢弃过期改写建议')

    // 切换患者 B：立即 abort 在途请求并清空旧患者草稿
    put.mockResolvedValueOnce({
      data: { success: true, data: { draft_revision: 1, material_version: 'a'.repeat(64), values: {} } },
    })
    let resolvePatA!: (val: unknown) => void
    post.mockReturnValueOnce(new Promise((resolve) => { resolvePatA = resolve }))
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    const capturedSignal = post.mock.calls[post.mock.calls.length - 1][2].signal as AbortSignal
    expect(post.mock.calls[post.mock.calls.length - 1][0]).toBe('/api/v1/discharge-records/check')
    expect(capturedSignal.aborted).toBe(false)

    await wrapper.setProps({ identity: identityB })
    await flushPromises()
    expect(capturedSignal.aborted).toBe(true)
    expect(wrapper.find('.empty').exists()).toBe(true)

    resolvePatA({ data: { success: true, data: { issues: ['患者A旧问题'], tasks: {}, check_id: 'old-a' } } })
    await flushPromises()
    expect(wrapper.text()).not.toContain('患者A旧问题')
    wrapper.unmount()
  })

  it('精细化用药重置：普通非用药编辑保留无带药理由草稿，诊疗经过出现停药/换药关键词彻底清空并警示', async () => {
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: makeRichDraft({
          verification: { prescription: 'empty', opinions: [], diagnoses: [], late_diagnosis: false },
          fields: [
            { key: 'course', title: '诊疗经过', text: '入院后对症治疗。', locked: false, source: '', evidence: [] },
            { key: 'medication', title: '出院带药', text: '', locked: false, source: '', evidence: [] },
          ],
        }),
      },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 选择无带药并填写核实理由
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    await wrapper.get('[aria-label="无带药核实依据"]').setValue('已核查出院医嘱及病程，确无带药')

    // 普通非用药编辑：重置确认状态，但重新勾选无带药时保留理由草稿
    await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后对症支持治疗，一般情况可。')
    expect(wrapper.find('[data-testid="medication-impact-reset-notice"]').exists()).toBe(false)
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    expect((wrapper.get('[aria-label="无带药核实依据"]').element as HTMLTextAreaElement).value).toBe(
      '已核查出院医嘱及病程，确无带药',
    )

    // 诊疗经过涉及停药/换药改动：彻底清空理由草稿并给出用药复核警示
    await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后停用阿司匹林并调整抗凝方案。')
    expect(wrapper.get('[data-testid="medication-impact-reset-notice"]').text()).toContain('彻底重置出院带药核对')
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    expect((wrapper.get('[aria-label="无带药核实依据"]').element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })

  it('AC-09 检验趋势面板：三层分开展示、只看异常过滤、异单位未合并提示与一键插入诊疗经过/出院情况', async () => {
    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    await wrapper.get('[data-tab-key="labs"]').trigger('click')
    expect(wrapper.get('[data-testid="lab-unmerged-notes"]').text()).toContain('异单位记录')
    expect(wrapper.findAll('[data-testid="lab-trend-item"]')).toHaveLength(2)

    const firstCard = wrapper.findAll('[data-testid="lab-trend-item"]')[0]
    expect(firstCard.get('[data-testid="lab-numeric-change"]').text()).toBe('14.9% -> 20.4% (+5.5%)')
    expect(firstCard.get('[data-testid="lab-reference-shift"]').text()).toBe('偏低(L) -> 正常')
    expect(firstCard.get('[data-testid="lab-clinical-direction"]').text()).toBe('回升至正常')

    // 勾选只看异常 -> 过滤掉稳定正常指标
    await wrapper.get('[data-testid="lab-only-abnormal-toggle"]').setValue(true)
    expect(wrapper.findAll('[data-testid="lab-trend-item"]')).toHaveLength(1)

    // 一键插入诊疗经过与出院情况
    await wrapper.get('[data-testid="insert-trend-course"]').trigger('click')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toContain('淋巴细胞百分数由 14.9%')
    await wrapper.get('[data-testid="insert-trend-condition"]').trigger('click')
    expect((wrapper.get('[aria-label="出院情况"]').element as HTMLTextAreaElement).value).toContain('淋巴细胞百分数由 14.9%')
    wrapper.unmount()
  })

  it('AC-10/07/08 三级质控侧栏、同源分章复制门禁与 409 乐观锁冲突保护', async () => {
    const clipboardWrite = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: clipboardWrite },
      configurable: true,
    })

    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 未审核时禁止复制事件，且不展示任何复制/导出按钮
    const copyEvent = new Event('copy', { cancelable: true })
    wrapper.get('section.discharge').element.dispatchEvent(copyEvent)
    expect(copyEvent.defaultPrevented).toBe(true)
    expect(wrapper.find('[data-testid="copy-section-course"]').exists()).toBe(false)

    // 运行自检返回三级草稿质控（含 must_fix / targeted_check / 3种 notice_or_unassessed）
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          issues: ['恶性肿瘤缺少后续治疗计划'],
          tasks: { t_dx: '核对诊断差异' },
          check_id: 'c-qc-1',
          draft_qc: {
            must_fix: [
              { id: 'mf-1', rule_id: 'LX0609-08-01-04', field_key: 'advice', message: '恶性肿瘤缺少后续治疗计划', can_ai_fix: true },
              { id: 'mf-2', rule_id: 'LX0609-08-01-02', field_key: 'medication', message: '锁定处方不可AI改写', can_ai_fix: false },
            ],
            targeted_check: [
              { id: 'tc-1', task_key: 't_dx', rule_id: 'L1', field_key: 'discharge_dx', message: '核对诊断差异', can_ai_fix: false },
            ],
            notice_or_unassessed: [
              { id: 'n-1', rule_id: 'LX0609-08-02-01', sub_status: 'not_at_eval_point', message: '在院拟出院尚未到评估时点', can_ai_fix: false },
              { id: 'n-2', rule_id: 'LX0609-08-02-02', sub_status: 'evidence_insufficient', message: '未检索到上级查房原句，证据不足', can_ai_fix: false },
              { id: 'n-3', rule_id: 'LX0609-08-01-04', sub_status: 'execution_failed', message: '语义校验超时，执行失败', can_ai_fix: false },
            ],
            passed_rules: ['LX0609-08-01-05'],
            stats: { must_fix: 2, targeted_check: 1, evidence_insufficient: 1, not_at_eval_point: 1, execution_failed: 1, passed: 1 },
          },
        },
      },
    })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()

    // 验证三级分区、无一键全选、仅 can_ai_fix=true 的正文章节项展示 AI辅助修正、三类暂不可评准确标注且不混入已通过
    expect(wrapper.get('[data-testid="draft-qc-must-fix"]').findAll('[data-testid="qc-ai-fix-btn"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="draft-qc-targeted-check"]').text()).not.toContain('全选')
    const noticeText = wrapper.get('[data-testid="draft-qc-notice"]').text()
    expect(noticeText).toContain('尚未到评估时点')
    expect(noticeText).toContain('证据不足')
    expect(noticeText).toContain('执行失败')
    expect(wrapper.get('[data-testid="draft-qc-notice"]').findAll('[data-testid="qc-ai-fix-btn"]')).toHaveLength(0)
    expect(wrapper.get('[data-testid="draft-qc-passed"]').text()).not.toContain('执行失败')

    // 点击 AI辅助修正 打开局部修改抽屉
    await wrapper.get('[data-testid="qc-ai-fix-btn"]').trigger('click')
    expect(wrapper.get('[data-testid="ai-revision-drawer"]').text()).toContain('目标章节：出院医嘱')

    // 二次自检清零 must_fix 并审核通过，验证分章复制严格读 output.sections 而非未审核 values
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          issues: [],
          tasks: { t_ok: '确认核对' },
          check_id: 'c-qc-2',
          draft_qc: {
            must_fix: [],
            targeted_check: [{ id: 'tc-ok', task_key: 't_ok', message: '确认核对', can_ai_fix: false }],
            notice_or_unassessed: [],
            passed_rules: ['LX0609-08-01-04'],
            stats: { must_fix: 0, targeted_check: 1, evidence_insufficient: 0, not_at_eval_point: 0, execution_failed: 0, passed: 1 },
          },
        },
      },
    })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    await wrapper.get('[data-task-key="t_ok"] input').setValue(true)
    await wrapper.get('footer input').setValue(true)
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          issues: [],
          output: {
            text: '出院记录\n【诊疗经过】\n已审核同源诊疗经过文本',
            docx: 'AA==',
            pdf: 'AA==',
            sections: {
              course: '已审核同源诊疗经过文本',
              advice: '已审核同源出院医嘱文本',
            },
          },
        },
      },
    })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="copy-section-course"]').trigger('click')
    expect(clipboardWrite).toHaveBeenCalledWith('已审核同源诊疗经过文本')

    // 409 草稿并发冲突弹窗：保留双方版本并展示差异，禁止静默推进服务端修订号
    await wrapper.get('[aria-label="诊疗经过"]').setValue('本地最新手稿内容')
    put.mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            message: '草稿已在另一窗口保存至修订 #5',
            current_revision: 5,
            changed_fields: ['course'],
            server_values: { course: '服务端窗口B已保存的修订5内容' },
          },
        },
      },
    })
    await wrapper.get('[data-testid="save-draft-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-modal-title="检测到并发编辑冲突（409）"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="conflict-diff-course"]').text()).toContain('本地最新手稿内容')
    expect(wrapper.get('[data-testid="conflict-diff-course"]').text()).toContain('服务端窗口B已保存的修订5内容')
    // 未勾选确认框前，覆盖按钮必须禁用
    expect((wrapper.get('[data-testid="conflict-confirm-overwrite-btn"]').element as HTMLButtonElement).disabled).toBe(true)
    // 点击“暂不覆盖，保留本地核对”：保留手稿且绝不静默覆盖
    await wrapper.get('[data-testid="conflict-defer-btn"]').trigger('click')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe('本地最新手稿内容')
    expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('自动保存已暂停')
    wrapper.unmount()
  })

  it('P1-2：防抖自动保存生效，且冲突解决支持显式二次确认覆盖或加载服务端版本并保留本地撤销备份', async () => {
    vi.useFakeTimers()
    try {
      post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
      const wrapper = mount(DischargeRecordPanel, {
        props: { identity: identityA, documents: baseDocs },
        global: { stubs: modalDrawerStubs },
      })
      await wrapper.get('.empty button').trigger('click')
      await flushPromises()

      // 编辑正文 -> 立即显示“有未保存改动”，1500ms 后自动调用 PUT /draft-session
      put.mockResolvedValueOnce({
        data: {
          success: true,
          data: { draft_revision: 2, material_version: 'v'.repeat(64), values: {} },
        },
      })
      await wrapper.get('[aria-label="诊疗经过"]').setValue('自动保存触发的新诊疗经过内容。')
      expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('有未保存改动')

      vi.advanceTimersByTime(1600)
      await flushPromises()
      expect(put).toHaveBeenCalledTimes(1)
      expect(put.mock.calls[0][0]).toBe('/api/v1/discharge-records/draft-session')
      expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('已暂存 #2')

      // 再次编辑触发 409 冲突 -> 必须展示双方差异，勾选确认后才允许提交基于 current_revision=4 的覆盖
      put.mockRejectedValueOnce({
        response: {
          status: 409,
          data: {
            detail: {
              message: '草稿版本冲突',
              current_revision: 4,
              changed_fields: ['course'],
              server_values: { course: '另一窗口保存的第4版正文' },
            },
          },
        },
      })
      await wrapper.get('[aria-label="诊疗经过"]').setValue('本地冲突手稿内容。')
      vi.advanceTimersByTime(1600)
      await flushPromises()

      expect(wrapper.get('[data-testid="conflict-diff-course"]').text()).toContain('另一窗口保存的第4版正文')
      expect((wrapper.get('[data-testid="conflict-confirm-overwrite-btn"]').element as HTMLButtonElement).disabled).toBe(true)

      await wrapper.get('[data-testid="conflict-overwrite-checkbox"]').setValue(true)
      expect((wrapper.get('[data-testid="conflict-confirm-overwrite-btn"]').element as HTMLButtonElement).disabled).toBe(false)

      put.mockResolvedValueOnce({
        data: {
          success: true,
          data: { draft_revision: 5, material_version: 'v'.repeat(64), values: {} },
        },
      })
      await wrapper.get('[data-testid="conflict-confirm-overwrite-btn"]').trigger('click')
      await flushPromises()
      expect(put.mock.calls[2][1].expected_revision).toBe(4)
      expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('已暂存 #5')
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('R2.1 P0-1：连续输入后本地序号与服务端修订严格分离，自动保存与保存中继续编辑均能正常自检，且提示文案准确', async () => {
    vi.useFakeTimers()
    try {
      post.mockResolvedValueOnce({
        data: { success: true, data: makeRichDraft({ draft_revision: 0 }) },
      })
      const wrapper = mount(DischargeRecordPanel, {
        props: { identity: identityA, documents: baseDocs },
        global: { stubs: modalDrawerStubs },
      })

      // 暂存提示文案不再误写“关闭后清空”
      const noticeText = wrapper.get('[data-testid="draft-persistence-notice"]').text()
      expect(noticeText).not.toContain('关闭后清空')
      expect(noticeText).toContain('自动暂存')

      await wrapper.get('.empty button').trigger('click')
      await flushPromises()

      // 连续 3 次输入（模拟 walk693 连续敲击 a / ab / abc）
      await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后予抗感染治疗a')
      await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后予抗感染治疗ab')
      await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后予抗感染治疗abc')

      put.mockResolvedValueOnce({
        data: { success: true, data: { draft_revision: 1, material_version: 'v'.repeat(64), values: {} } },
      })
      vi.advanceTimersByTime(1600)
      await flushPromises()

      // 顶部修订号必须与服务端一致显示 #1，绝不同时出现“修订 #3 + 已暂存 #1”
      expect(wrapper.get('[data-testid="draft-revision-badge"]').text()).toContain('服务端修订 #1')
      expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('已暂存 #1')

      // 点击运行自检 -> 发给 /check 的 draft_revision 必须是权威服务端修订 1（绝非 3）
      post.mockResolvedValueOnce({
        data: {
          success: true,
          data: { issues: [], tasks: { approval: '核实出院决定' }, check_id: 'chk-r21-1' },
        },
      })
      await wrapper.get('footer button').trigger('click')
      await flushPromises()
      const checkCall = post.mock.calls.find((c) => c[0] === '/api/v1/discharge-records/check')
      expect(checkCall?.[1]?.draft_revision).toBe(1)

      // 保存请求在途期间继续编辑 -> 返回后保持脏态并在自检前自动补存 rev=3 再发送 check(draft_revision=3)
      let resolveInflightSave!: (v: unknown) => void
      put.mockReturnValueOnce(new Promise((resolve) => { resolveInflightSave = resolve }))
      await wrapper.get('[aria-label="诊疗经过"]').setValue('第一次在途编辑')
      vi.advanceTimersByTime(1600)
      await flushPromises()

      // 在途保存尚未返回时医生继续敲字
      await wrapper.get('[aria-label="诊疗经过"]').setValue('保存期间继续编辑的最新手稿')
      resolveInflightSave({
        data: { success: true, data: { draft_revision: 2, material_version: 'v'.repeat(64), values: {} } },
      })
      await flushPromises()
      expect(wrapper.get('[data-testid="autosave-status-badge"]').text()).toContain('有未保存改动')

      // 立即点自检（不等防抖）-> 自检前先自动补存为 rev=3，再以 draft_revision=3 调用 /check
      put.mockResolvedValueOnce({
        data: { success: true, data: { draft_revision: 3, material_version: 'v'.repeat(64), values: {} } },
      })
      post.mockResolvedValueOnce({
        data: {
          success: true,
          data: { issues: [], tasks: { approval: '核实出院决定' }, check_id: 'chk-r21-3' },
        },
      })
      await wrapper.get('footer button').trigger('click')
      await flushPromises()
      const checkCalls = post.mock.calls.filter((c) => c[0] === '/api/v1/discharge-records/check')
      expect(checkCalls[checkCalls.length - 1][1].draft_revision).toBe(3)
      expect(put).toHaveBeenCalledTimes(3)
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('R2.2 P0-1/P0-2：空态恢复草稿直接进入编辑界面、七字段逐值一致且零模型调用；材料变化时保留手稿并阻断自检直至核对', async () => {
    const savedValues = {
      admission_dx: '社区获得性肺炎',
      discharge_dx: '社区获得性肺炎（好转）',
      medication: '阿莫西林 0.5g 口服 tid',
      entry: '发热咳嗽3天入院。[MARK-ENTRY]',
      course: '抗感染治疗好转。[MARK-COURSE]',
      condition: '一般情况可。[MARK-COND]',
      advice: '1周后复查。[MARK-ADVICE]',
    }
    const preparedDraft = makeRichDraft({
      method: 'restored',
      draft_revision: 2,
      version: 'a'.repeat(64),
    })

    // 1. 正常空态恢复：仅调用 /draft-session/load，绝不调用 /generate，直接渲染编辑器且七字段逐值一致
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 2,
          material_version: 'a'.repeat(64),
          current_material_version: 'a'.repeat(64),
          material_changed: false,
          values: savedValues,
          medication_decision: 'verify',
          none_reason: '',
          confirmed_supplements: [{ category: 'doctor_confirmed_fact', field_key: 'course', text: '复查体温正常' }],
          manual_ranges: { course: [{ start: 0, end: 8, field_key: 'course', label: '手改' }] },
          prepared: preparedDraft,
        },
      },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    expect(wrapper.find('.empty').exists()).toBe(true)
    await wrapper.get('[data-testid="load-session-btn"]').trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toBe('/api/v1/discharge-records/draft-session/load')
    expect(wrapper.find('.empty').exists()).toBe(false)
    expect(wrapper.find('.workspace').exists()).toBe(true)
    expect(wrapper.get('[data-testid="draft-revision-badge"]').text()).toContain('服务端修订 #2')
    expect((wrapper.get('[aria-label="入院情况"]').element as HTMLTextAreaElement).value).toBe(savedValues.entry)
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe(savedValues.course)
    expect((wrapper.get('[aria-label="出院情况"]').element as HTMLTextAreaElement).value).toBe(savedValues.condition)
    expect((wrapper.get('[aria-label="出院医嘱"]').element as HTMLTextAreaElement).value).toBe(savedValues.advice)
    expect((wrapper.get('[aria-label="出院诊断"]').element as HTMLTextAreaElement).value).toBe(savedValues.discharge_dx)
    expect(wrapper.find('[data-testid="export-docx-btn"]').exists()).toBe(false)
    wrapper.unmount()

    // 2. 材料版本变化恢复：保留旧手稿、展示差异横幅、阻断直接自检；点击核对并同步锁定字段后保存新版本方可自检
    post.mockReset()
    put.mockReset()
    const preparedV2 = makeRichDraft({
      method: 'restored',
      draft_revision: 2,
      version: 'b'.repeat(64),
      fields: [
        { key: 'admission_dx', title: '入院诊断', text: '社区获得性肺炎（修订）', locked: true, source: '诊断登记', evidence: [] },
        { key: 'discharge_dx', title: '出院诊断', text: '社区获得性肺炎', locked: false, source: '', evidence: [] },
        { key: 'medication', title: '出院带药', text: '左氧氟沙星 0.5g 口服 qd', locked: true, source: '有效处方', evidence: [] },
        { key: 'entry', title: '入院情况', text: '默认入院', locked: false, source: '', evidence: [] },
        { key: 'course', title: '诊疗经过', text: '默认经过', locked: false, source: '', evidence: [] },
        { key: 'condition', title: '出院情况', text: '默认出院', locked: false, source: '', evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '默认医嘱', locked: false, source: '', evidence: [] },
      ],
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 2,
          material_version: 'a'.repeat(64),
          current_material_version: 'b'.repeat(64),
          material_changed: true,
          material_change_details: {
            saved_version: 'a'.repeat(64),
            current_version: 'b'.repeat(64),
            affected_fields: ['admission_dx', 'medication'],
            locked_field_diffs: [
              {
                key: 'medication',
                title: '出院带药',
                saved_text: savedValues.medication,
                current_text: '左氧氟沙星 0.5g 口服 qd',
                locked: true,
              },
            ],
            prescription_status: 'available',
          },
          values: savedValues,
          medication_decision: 'verify',
          prepared: preparedV2,
        },
      },
    })
    const wrapperV2 = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapperV2.get('[data-testid="load-session-btn"]').trigger('click')
    await flushPromises()

    expect(wrapperV2.find('[data-testid="restored-material-mismatch-banner"]').exists()).toBe(true)
    expect(wrapperV2.get('[data-testid="material-mismatch-diff-medication"]').text()).toContain('左氧氟沙星')
    expect((wrapperV2.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe(savedValues.course)

    // 未核对前点击自检被阻断，不得发 /check
    await wrapperV2.get('footer button').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)

    // 点击核对并绑定新版本 -> 保留正文手稿，同步锁定处方，保存为 rev=3
    put.mockResolvedValueOnce({
      data: { success: true, data: { draft_revision: 3, material_version: 'b'.repeat(64), values: {} } },
    })
    await wrapperV2.get('[data-testid="reconcile-material-continue-btn"]').trigger('click')
    await flushPromises()
    expect(put).toHaveBeenCalledTimes(1)
    expect(put.mock.calls[0][1].material_version).toBe('b'.repeat(64))
    expect(put.mock.calls[0][1].values.course).toBe(savedValues.course)
    expect(put.mock.calls[0][1].values.medication).toBe('左氧氟沙星 0.5g 口服 qd')
    expect(wrapperV2.find('[data-testid="restored-material-mismatch-banner"]').exists()).toBe(false)
    wrapperV2.unmount()
  })

  it('R2.2 P0-3：已有草稿时从初始页生成、生成前弹窗生成均触发覆盖确认；取消不变、选择恢复不调生成、确认失败保留原稿', async () => {
    // 场景 A：初始页点击「生成草稿」-> 服务端返回 409 saved_draft_exists -> 弹出确认框
    post.mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            code: 'saved_draft_exists',
            message: '当前病例已有已暂存草稿（修订 #2）',
            has_saved_session: true,
            current_revision: 2,
          },
        },
      },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('[data-testid="empty-generate-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-modal-title="重新生成出院记录"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="confirm-reset-warning-text"]').text()).toContain('修订 #2')

    // 点击「取消」：不发任何额外请求
    await wrapper.get('[data-modal-title="重新生成出院记录"] .stub-modal-cancel').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-modal-title="重新生成出院记录"]').exists()).toBe(false)

    // 再次点击「生成草稿」：前端已知存在 rev=2，直接弹窗（不再发 /generate）-> 点击「恢复已有草稿」进入编辑器且零生成请求
    await wrapper.get('[data-testid="empty-generate-btn"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 2,
          material_version: 'a'.repeat(64),
          current_material_version: 'a'.repeat(64),
          material_changed: false,
          values: { course: '被保护的既有手稿内容' },
          prepared: makeRichDraft({ method: 'restored', draft_revision: 2 }),
        },
      },
    })
    await wrapper.get('[data-testid="confirm-reset-restore-btn"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[1][0]).toBe('/api/v1/discharge-records/draft-session/load')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe('被保护的既有手稿内容')

    // 场景 B：在编辑页点击「重新生成」-> 确认生成但服务端失败 -> 保留当前手稿
    await wrapper.get('[data-testid="header-regenerate-btn"]').trigger('click')
    post.mockRejectedValueOnce(new Error('模拟模型服务超时'))
    await wrapper.get('[data-modal-title="重新生成出院记录"] .stub-modal-ok').trigger('click')
    await flushPromises()
    expect(post.mock.calls[2][1]).toMatchObject({ confirm_overwrite_existing: true, expected_revision: 2 })
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe('被保护的既有手稿内容')
    expect(wrapper.text()).toContain('已保留当前稿')
    wrapper.unmount()
  })

  it('R2.2 并发重新生成保护：确认携带 expected_revision，冲突返回 409 弹出差异并阻止隐式保存；生成期间另存不推进基准', async () => {
    // 1. 恢复 rev=2 后点击重新生成 -> 期间 B 保存 rev=3 -> 确认重生成收到 409 -> 弹冲突差异框，绝不覆盖，点击自检也不发隐式 PUT
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 2,
          material_version: 'a'.repeat(64),
          current_material_version: 'a'.repeat(64),
          material_changed: false,
          values: { entry: '窗口A本地手稿abc', course: '诊疗经过A' },
          prepared: makeRichDraft({ method: 'restored', draft_revision: 2 }),
        },
      },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('[data-testid="load-session-btn"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="header-regenerate-btn"]').trigger('click')
    post.mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            code: 'draft_revision_conflict',
            message: '重新生成确认已过期：确认时基于修订 #2，服务端已更新至修订 #3',
            expected_revision: 2,
            current_revision: 3,
            changed_fields: ['entry'],
            server_values: { entry: '窗口A本地手稿abcOTHEREDIT' },
          },
        },
      },
    })
    await wrapper.get('[data-modal-title="重新生成出院记录"] .stub-modal-ok').trigger('click')
    await flushPromises()

    expect(post.mock.calls[1][1]).toMatchObject({ confirm_overwrite_existing: true, expected_revision: 2 })
    expect(wrapper.find('[data-modal-title="检测到并发编辑冲突（409）"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="conflict-diff-entry"]').text()).toContain('OTHEREDIT')
    expect((wrapper.get('[aria-label="入院情况"]').element as HTMLTextAreaElement).value).toBe('窗口A本地手稿abc')

    // 冲突挂起状态下点击自检 -> 绝不发隐式 PUT 或 /check
    await wrapper.get('[data-testid="conflict-defer-btn"]').trigger('click')
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(put).toHaveBeenCalledTimes(0)
    expect(post).toHaveBeenCalledTimes(2)
    wrapper.unmount()

    // 2. 时序二：生成期间 B 另存导致响应携带较新 draft_revision=3 -> 前端锁定确认基准 expected_revision=2，后续自检保存仍以 2 触发 409
    post.mockReset()
    put.mockReset()
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 2,
          material_version: 'a'.repeat(64),
          current_material_version: 'a'.repeat(64),
          material_changed: false,
          values: { entry: '旧稿内容' },
          prepared: makeRichDraft({ method: 'restored', draft_revision: 2 }),
        },
      },
    })
    const wrapper2 = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper2.get('[data-testid="load-session-btn"]').trigger('click')
    await flushPromises()

    await wrapper2.get('[data-testid="header-regenerate-btn"]').trigger('click')
    post.mockResolvedValueOnce({
      data: { success: true, data: makeRichDraft({ draft_revision: 3 }) },
    })
    await wrapper2.get('[data-modal-title="重新生成出院记录"] .stub-modal-ok').trigger('click')
    await flushPromises()

    // 修订徽章必须保持确认基准 #2，绝不被响应静默推进为 #3
    expect(wrapper2.get('[data-testid="draft-revision-badge"]').text()).toContain('服务端修订 #2')
    put.mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            message: '草稿版本冲突：预期 2，当前 3',
            current_revision: 3,
            changed_fields: ['entry'],
            server_values: { entry: 'B在生成期间保存的OTHEREDIT' },
          },
        },
      },
    })
    await wrapper2.get('footer button').trigger('click')
    await flushPromises()
    expect(put).toHaveBeenCalledTimes(1)
    expect(put.mock.calls[0][1].expected_revision).toBe(2)
    expect(wrapper2.find('[data-modal-title="检测到并发编辑冲突（409）"]').exists()).toBe(true)
    expect(wrapper2.get('[data-testid="conflict-diff-entry"]').text()).toContain('B在生成期间保存的OTHEREDIT')
    wrapper2.unmount()
  })

  it('v2 纸面内起草前确认 + 底部命令栏就地改写（范围跟随、手工保护、迟到丢弃）与只读 403 无感回退', async () => {
    // 1. autoBootstrap 无暂存 -> 直接进入纸面内起草前确认 PrepareSheet（零模型调用）
    const emptyPrepared = makeRichDraft({
      method: 'prepared_only',
      fields: [
        { key: 'admission_dx', title: '入院诊断', text: '社区获得性肺炎', locked: true, source: '诊断登记', evidence: [] },
        { key: 'discharge_dx', title: '出院诊断', text: '肺炎\n高血压', locked: false, source: '', evidence: [] },
        { key: 'medication', title: '出院带药', text: '阿莫西林', locked: true, source: '有效处方', evidence: [] },
        { key: 'entry', title: '入院情况', text: '主诉：发热咳嗽3天。（prepare 预提正文）', locked: false, source: '', evidence: [] },
        { key: 'course', title: '诊疗经过', text: '住院期间予抗感染治疗。（prepare 预提正文）', locked: false, source: '', evidence: [] },
        { key: 'condition', title: '出院情况', text: '', locked: false, source: '', evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '', locked: false, source: '', evidence: [] },
      ],
      available_styles: {
        active: { profile_key: 'respiratory_builtin', display_name: '呼吸科标准（内置）' },
        options: [{ profile_key: 'default', display_name: '全院默认' }],
      },
    })
    post.mockResolvedValueOnce({
      data: { success: true, data: { exists: false, draft_revision: 0, prepared: emptyPrepared } },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs, autoBootstrap: true },
      global: { stubs: modalDrawerStubs },
    })
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toBe('/api/v1/discharge-records/draft-session/load')
    expect(wrapper.find('[data-testid="in-paper-prepare-sheet"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="patient-facts-rail"]').exists()).toBe(true)
    // 验证 normalizeStyleOptions 自动补齐 active 风格，下拉框非空白
    expect((wrapper.get('[data-testid="prep-style-select"]').element as HTMLSelectElement).value).toBe('respiratory_builtin')

    await wrapper.get('[data-testid="prep-writing-instructions-input"]').setValue('精简时间线')
    await wrapper.get('[data-testid="prep-supplement-input"]').setValue('出院后 2 周门诊复诊')
    await wrapper.get('[data-testid="prep-add-supplement-btn"]').trigger('click')

    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    await wrapper.get('[data-testid="prep-confirm-generate-btn"]').trigger('click')
    await flushPromises()

    expect(post.mock.calls[1][0]).toBe('/api/v1/discharge-records/generate')
    expect(post.mock.calls[1][1]).toMatchObject({
      style_profile_key: 'respiratory_builtin',
      writing_instructions: ['精简时间线'],
    })
    expect(wrapper.find('[data-testid="in-paper-prepare-sheet"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="ai-command-bar"]').exists()).toBe(true)

    // 2. 点击「出院情况」段落 -> 底部命令栏范围自动切换为 condition，发起改写并在纸面展示就地 Diff 与手工保护
    await wrapper.get('[data-section="condition"]').trigger('click')
    expect((wrapper.get('[data-testid="command-bar-scope"]').element as HTMLSelectElement).value).toBe('condition')
    await wrapper.get('[data-testid="command-bar-input"]').setValue('补充退热时长')
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          field_key: 'condition',
          original_text: '一般情况可，无发热。',
          revised_text: '一般情况可，体温正常5天。',
          diff_ops: [
            { op: 'equal', text: '一般情况可，' },
            { op: 'delete', text: '无发热' },
            { op: 'insert', text: '体温正常5天' },
            { op: 'equal', text: '。' },
          ],
          touched_manual_ranges: [{ start: 6, end: 9 }],
          requires_manual_overwrite_confirm: true,
          l1_issues: [],
          rejected_unconfirmed_expansions: [],
          affects_medication_confirmation: false,
          draft_revision: 0,
        },
      },
    })
    await wrapper.get('[data-testid="command-bar-submit"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="inline-command-diffbox"]').exists()).toBe(true)
    expect((wrapper.get('[data-testid="inline-diff-adopt"]').element as HTMLButtonElement).disabled).toBe(true)
    await wrapper.get('[data-testid="inline-diff-allow-manual"]').setValue(true)
    await wrapper.get('[data-testid="inline-diff-adopt"]').trigger('click')
    expect((wrapper.get('[aria-label="出院情况"]').element as HTMLTextAreaElement).value).toBe('一般情况可，体温正常5天。')

    // 3. 迟到响应隔离：命令栏改写进行中继续手动编辑 -> 返回后丢弃，不覆盖手稿
    let resolveLate!: (v: unknown) => void
    post.mockImplementationOnce(() => new Promise((r) => { resolveLate = r }))
    await wrapper.get('[data-testid="command-bar-input"]').setValue('再精简')
    await wrapper.get('[data-testid="command-bar-submit"]').trigger('click')
    await wrapper.get('[aria-label="出院情况"]').setValue('医生手工最新手稿')
    resolveLate({
      data: {
        success: true,
        data: {
          field_key: 'condition',
          original_text: '一般情况可，体温正常5天。',
          revised_text: '迟到的AI覆盖文本',
          diff_ops: [],
          touched_manual_ranges: [],
          requires_manual_overwrite_confirm: false,
          l1_issues: [],
          rejected_unconfirmed_expansions: [],
          affects_medication_confirmation: false,
          draft_revision: 0,
        },
      },
    })
    await flushPromises()
    expect((wrapper.get('[aria-label="出院情况"]').element as HTMLTextAreaElement).value).toBe('医生手工最新手稿')
    expect(wrapper.get('[data-testid="stale-response-notice"]').text()).toContain('丢弃过期改写建议')
    wrapper.unmount()

    // 4. 只读角色 403 无感回退 /prepare，无红条报错
    post.mockReset()
    post.mockRejectedValueOnce({ response: { status: 403, data: { detail: '仅主管医师可保存草稿' } } })
    post.mockResolvedValueOnce({
      data: { success: true, data: makeRichDraft({ can_review: false, method: 'prepared_only' }) },
    })
    const roWrapper = mount(DischargeRecordPanel, {
      props: { identity: identityB, documents: baseDocs, autoBootstrap: true },
      global: { stubs: modalDrawerStubs },
    })
    await flushPromises()
    expect(roWrapper.find('.ant-alert-error').exists()).toBe(false)
    expect(roWrapper.find('[data-testid="ai-command-bar"]').exists()).toBe(false)
    expect(roWrapper.find('[data-testid="discharge-paper"]').exists()).toBe(true)
    roWrapper.unmount()
  })

  it('同源结构化 JSON 导出严格来自已审核 output 七字段，未审核时隐藏出口', async () => {
    const payload = buildReviewedJsonPayload({
      text: '【入院诊断】\n社区获得性肺炎\n【出院医嘱】\n两周后复诊\n审核完成时间：2026-12-22 23:30（非电子签名）',
      docx: 'ZG9jeA==',
      pdf: 'cGRm',
      completed_at: '2026-12-22 23:30',
      sections: {
        admission_dx: '社区获得性肺炎',
        entry: '咳嗽发热3天入院。',
        course: '予抗感染治疗后体温正常。',
        discharge_dx: '社区获得性肺炎（已好转）',
        condition: '一般情况可，体温正常。',
        advice: '两周后门诊复诊。',
        medication: '左氧氟沙星片 0.5g 口服 qd',
      },
    })
    expect(payload.schema).toBe('medqc.discharge_record.reviewed.v1')
    expect(payload.non_electronic_signature).toBe(true)
    expect(Object.keys(payload.sections)).toEqual([
      'admission_dx',
      'entry',
      'course',
      'discharge_dx',
      'condition',
      'advice',
      'medication',
    ])
    expect(payload.sections.medication).toBe('左氧氟沙星片 0.5g 口服 qd')
    expect(payload.completed_at).toBe('2026-12-22 23:30')

    // 未通过审核时 JSON / Word / PDF / 复制按钮全部隐藏
    post.mockResolvedValueOnce({ data: { success: true, data: makeRichDraft() } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="export-json-btn"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="export-pdf-btn"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="export-docx-btn"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('后端返回 clinical_source_disabled 时展示清晰中文提示而非原始英文错误码', async () => {
    post.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: 'clinical_source_disabled' },
      },
    })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity: identityA, documents: baseDocs },
      global: { stubs: modalDrawerStubs },
    })
    await wrapper.get('[data-testid="empty-generate-btn"]').trigger('click')
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('当前临床数据源未启用')
    expect(text).not.toContain('clinical_source_disabled')
    wrapper.unmount()
  })
})
