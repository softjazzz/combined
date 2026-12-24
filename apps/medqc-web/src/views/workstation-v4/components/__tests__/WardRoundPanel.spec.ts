import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import WardRoundPanel from '../WardRoundPanel.vue'
import WorkstationDocBar from '../discharge-workstation/WorkstationDocBar.vue'
import { buildRoundCopy } from '@/services/ward-round-service'
import type { RoundBrief, RoundFact } from '@/services/ward-round-service'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/services/apiService', () => ({ apiClient: { get, post } }))

const props = { visitId: 'V-1', patientId: 'P-1', instituteId: 'H-1' }
const source = {
  title: '报告',
  time: '2026-04-03T07:00:00',
  document_id: 'lab-1',
  table: 'labtest_item_report',
}
const fact: RoundFact = {
  kind: '检验',
  text: '血红蛋白 98 g/L',
  previous: '112',
  delta: '-14',
  unit: 'g/L',
  sources: [source, { ...source, document_id: 'lab-0' }],
}
const data: RoundBrief = {
  mode: 'live',
  version: 'v1',
  start: '2026-04-02T09:00:00',
  end: '2026-04-03T08:00:00',
  anchor: '主治查房',
  day: 3,
  round_times: ['2026-04-02T09:00:00'],
  facts: [fact],
  tasks: [{ kind: '上次交代', text: '复查血红蛋白', state: '关联待核实', sources: [source] }],
  reminders: ['72 小时'],
  gaps: ['未取得护理记录数据'],
}
const response = (value: unknown) => ({ data: { success: true, data: value } })

describe('单病例查房', () => {
  it('复制仅包含受限数值，不携带文书、姓名、编号、时间和原文', () => {
    const text = buildRoundCopy({ ...data, facts: [fact, { ...fact, text: '合成甲号 1234 g/L' }] })
    expect(text).toContain('血红蛋白 98 g/L')
    expect(text).not.toMatch(/合成甲号|复查血红蛋白|lab-1|2026-04/)
  })

  beforeEach(() => {
    vi.resetAllMocks()
    get.mockResolvedValue(response(data))
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 3,
            clinical_changes: [{ summary: '血红蛋白降至98g/L（前值112）', source_ids: ['L1'], sources: [source] }],
            plan_followup: [
              {
                plan: '复查血红蛋白',
                status: '仅见开立医嘱，待核实执行',
                detail: '仅见检验医嘱开立',
                source_ids: ['O1'],
                sources: [source],
              },
            ],
            unresolved_issues: [],
            round_focus: [
              {
                title: '评估贫血加重原因',
                reason: '血红蛋白较前下降14g/L',
                source_ids: ['L1'],
                sources: [source],
                pinned_critical: false,
              },
            ],
            bedside_questions: [
              {
                question: '询问患者有无头晕乏力或黑便？',
                target: '排查隐匿性失血',
                source_ids: ['L1'],
                sources: [source],
              },
            ],
          }),
        )
      }
      return Promise.resolve(
        response({ status: 'ready', questions: [{ question: '有无后续记录？', evidence: fact }] }),
      )
    })
  })

  it('无需手动生成；两种视角共用资料，前值独立定位', async () => {
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.text()).toContain('变化 -14 g/L')
    expect(wrap.text()).toContain('资料范围有限')
    expect(wrap.text()).toContain('有无后续记录？')
    expect(wrap.text()).toContain('关联待核实')
    expect(wrap.text()).toContain('评估贫血加重原因')
    expect(wrap.text()).toContain('询问患者有无头晕乏力或黑便？')
    await wrap.findAll('.mq-segmented__item')[1].trigger('click')
    expect(wrap.find('aside h3').text()).toContain('床旁待核实')
    const focusCalls = post.mock.calls.filter(([url]) => String(url).endsWith('/focus'))
    const aiCalls = post.mock.calls.filter(([url]) => String(url).endsWith('/ai-briefing'))
    expect(focusCalls).toHaveLength(1)
    expect(aiCalls).toHaveLength(1)
    expect(focusCalls[0][1]).toEqual({
      institute_id: 'H-1',
      patient_id: 'P-1',
      window: 'round',
      replay_at: '',
      version: 'v1',
    })
    await wrap.findAll('.changes article button')[1].trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'lab-0' }]])
  })

  it('切换范围与回放重新取材，生成失败时事实仍可读', async () => {
    post.mockRejectedValue(new Error('offline'))
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    await wrap.get('[aria-label="查房时间范围"]').setValue('48')
    await flushPromises()
    await wrap.get('[aria-label="历史查房回放"]').setValue(data.round_times[0])
    await flushPromises()
    expect(get.mock.calls[2][1].params).toMatchObject({
      window: '48',
      replay_at: data.round_times[0],
    })
    expect(wrap.text()).toContain('重点排序暂不可用')
    expect(wrap.text()).toContain('血红蛋白 98 g/L')
  })

  it('切床时清空旧内容并忽略迟到的提炼结果', async () => {
    let finishFocus!: (value: unknown) => void
    let finishAi!: (value: unknown) => void
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return new Promise((resolve) => {
          finishAi = resolve
        })
      }
      return new Promise((resolve) => {
        finishFocus = resolve
      })
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.text()).toContain('正在整理重点')
    get.mockResolvedValueOnce(response({ ...data, facts: [], tasks: [], round_times: [] }))
    await wrap.setProps({ patientId: 'P-2', visitId: 'V-2' })
    await flushPromises()
    finishFocus(response({ status: 'ready', questions: [{ question: '旧病例', evidence: fact }] }))
    finishAi(
      response({
        status: 'ready',
        clinical_changes: [{ summary: '旧病例AI结论', source_ids: ['L1'], sources: [source] }],
        plan_followup: [],
        unresolved_issues: [],
        round_focus: [],
        bedside_questions: [],
      }),
    )
    await flushPromises()
    expect(post.mock.calls[0][2].signal.aborted).toBe(true)
    expect(post.mock.calls[1][2].signal.aborted).toBe(true)
    expect(wrap.text()).not.toContain('旧病例')
    expect(wrap.text()).not.toContain('血红蛋白')
  })

  it('背景单列且不进入复制或新增变化，只有历史时不调用本地排序但可触发 AI 结合背景', async () => {
    const history = [{ ...fact, text: '切口无渗血' }]
    const result = { ...data, facts: [], tasks: [], history }
    get.mockResolvedValue(response(result))
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.get('[aria-label="上次查房背景"]').text()).toContain('切口无渗血')
    expect(wrap.get('.changes').text()).not.toContain('切口无渗血')
    expect(wrap.text()).toContain('请对照下方上次查房背景核实')
    expect(buildRoundCopy(result)).not.toContain('切口无渗血')
    const focusCalls = post.mock.calls.filter(([url]) => String(url).endsWith('/focus'))
    expect(focusCalls).toHaveLength(0)
  })

  it('显示窗口内床旁摘录与本地确定性排序标签', async () => {
    const bedside = [{ ...fact, kind: '出入量与排泄', text: '尿量200ml' }]
    get.mockResolvedValue(response({ ...data, bedside }))
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'unavailable',
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(
        response({
          status: 'ready',
          selection: 'local',
          questions: [{ question: '请核对', evidence: fact }],
        }),
      )
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.get('[aria-label="窗口内床旁观察"]').text()).toContain('尿量200ml')
    expect(wrap.text()).toContain('本地确定性排序')
    expect(wrap.text()).not.toContain('AI 选取')
  })

  it('按主题分开展示当前依据、既往描述和计划，切换只读本地证据', async () => {
    const review = {
      specialty: '骨科',
      stage: '术后',
      basis: '记录科室',
      topics: [
        {
          name: '血常规',
          state: 'current',
          evidence: fact,
          plan: data.tasks[0],
          order: null,
          history: null,
        },
        {
          name: '切口',
          state: 'history',
          evidence: null,
          history: { ...fact, text: '上次切口干燥' },
          plan: null,
          order: null,
        },
        {
          name: '血气',
          state: 'pending',
          evidence: null,
          order: { ...fact, text: '血气分析医嘱' },
          history: null,
          plan: null,
        },
      ],
    }
    get.mockResolvedValue(response({ ...data, review }))
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const panel = wrap.get('[aria-label="查房问题清单"]')
    expect(panel.text()).toContain('骨科方向')
    expect(panel.text()).toContain('关联待核实')
    await panel.get('.line button').trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'lab-1' }]])
    const buttons = panel.findAll('.choices button')
    await buttons[1].trigger('click')
    expect(panel.text()).toContain('上次切口干燥')
    expect(panel.text()).not.toContain('窗口内证据')
    await buttons[2].trigger('click')
    expect(panel.text()).toContain('血气分析医嘱')
    expect(panel.text()).toContain('不能证明计划已执行')
    expect(post.mock.calls.filter(([url]) => String(url).endsWith('/focus'))).toHaveLength(1)
  })

  it('没有当前候选时仍展示独立的追问，且不调用模型', async () => {
    const review = {
      specialty: '外科',
      stage: '术后',
      basis: '病程线索',
      topics: [],
      checks: [{ name: '创面与切口', reason: '历史线索', question: '伤口愈合情况如何？' }],
    }
    get.mockResolvedValue(response({ ...data, review, tasks: [], facts: [] }))
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const checks = wrap.get('[aria-label="床旁追问"]')
    expect(checks.text()).toContain('历史线索')
    expect(checks.text()).toContain('伤口愈合情况如何？')
    expect(checks.text()).toContain('不代表已发生')
    expect(wrap.text()).not.toContain('窗口内证据')
    expect(post).not.toHaveBeenCalled()
  })

  it('持续关注与窗口资料分开，并允许核对追问依据', async () => {
    const review = {
      specialty: '综合',
      stage: '在院随访',
      basis: '病程线索',
      topics: [],
      availability: { reports: 0, notes: 0, orders: 1, history: 2, plans: 0 },
      continuing: [{ name: '颅脑影像', origin: fact, progress: { ...fact, text: '已安排复查' } }],
      checks: [{ name: '颅脑影像', reason: '历史线索', question: '头颅影像有无复查？', reference: fact }],
    }
    get.mockResolvedValue(response({ ...data, review, tasks: [], facts: [] }))
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.get('[aria-label="可用资料"]').text()).toContain('不能确认当前情况')
    const section = wrap.get('[aria-label="持续关注"]')
    expect(section.text()).toContain('有后续线索')
    expect(section.text()).toContain('已安排复查')
    expect(section.text()).not.toContain('已完成')
    await wrap.get('[aria-label="床旁追问"] details button').trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'lab-1' }]])
    expect(post).not.toHaveBeenCalled()
  })

  it('病例标识不完整时不请求', async () => {
    const wrap = mount(WardRoundPanel, { props: { ...props, patientId: '' } })
    expect(wrap.text()).toContain('病例标识不完整')
    expect(get).not.toHaveBeenCalled()
  })

  it('按来源 role 区分最新检验、前值与此前会诊，展示主副分离文案并支持各自定位', async () => {
    const pairedFact: RoundFact = {
      kind: '检验',
      text: '血红蛋白 71 g/L',
      previous: '64',
      delta: '+7',
      unit: 'g/L',
      context_note: '较早会诊记录（04-02 18:00）曾描述相关变化，两处时点不同，请结合最新检验核对。',
      sources: [
        { ...source, document_id: 'lab-new', title: '检验', role: 'current' },
        { ...source, document_id: 'lab-prev', title: '检验', time: '2026-04-02T12:00:00', role: 'previous' },
        { ...source, document_id: 'con-old', table: 'consultation_record', title: '会诊记录', time: '2026-04-02T18:00:00', role: 'narrative' },
      ],
    }
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'unavailable',
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(
        response({
          status: 'ready',
          selection: 'local',
          questions: [
            { question: '最新检验结果与较早记录时点不同，请核对当前趋势。', evidence: pairedFact },
            { question: '这项新结果是否已评估，后续需核实什么？', evidence: fact },
          ],
          total_eligible: 7,
          remaining_count: 4,
          remaining_critical_count: 2,
        }),
      )
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.text()).toContain('本地确定性排序')
    expect(wrap.text()).not.toContain('AI 排序')
    expect(wrap.text()).toContain('较早会诊记录（04-02 18:00）曾描述相关变化')
    expect(wrap.text()).toContain('另有 4 项待核实，其中 2 项为危急事件')
    const focusSection = wrap.findAll('aside section')[1]
    const focusButtons = focusSection.findAll('article button')
    expect(focusButtons[0].text()).toContain('检验')
    expect(focusButtons[1].text()).toContain('前值')
    expect(focusButtons[2].text()).toContain('此前会诊记录')
    await focusButtons[2].trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'con-old' }]])
    await wrap.get('.overflow-hint button').trigger('click')
    expect(wrap.find('.overflow-hint').exists()).toBe(true)
  })

  it('展示 AI 查房前要点五板块、危急置顶、医嘱降级标签，点击出处定位原文且支持重新提炼', async () => {
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 5,
            clinical_changes: [{ summary: '肌酐升至429μmol/L', source_ids: ['L1'], sources: [source] }],
            plan_followup: [
              {
                plan: '准备血透通路',
                status: '仅见开立医嘱，待核实执行',
                detail: '仅见置管申请医嘱',
                source_ids: ['O1'],
                sources: [{ ...source, document_id: 'ord-dialysis', title: '非药品医嘱' }],
              },
            ],
            unresolved_issues: [{ issue: '利尿后尿量仍偏少', source_ids: ['N1'], sources: [source] }],
            round_focus: [
              {
                title: '危急事件待核实：血钾6.8mmol/L',
                reason: '程序强置顶核对处置',
                source_ids: ['C1'],
                sources: [{ ...source, document_id: 'crit-k', title: '危急值记录' }],
                pinned_critical: true,
              },
            ],
            bedside_questions: [
              {
                question: '患者目前有无胸闷气促及双肺湿啰音？',
                target: '评估容量负荷与透析指征',
                source_ids: ['N1'],
                sources: [source],
              },
            ],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [{ question: '请核对', evidence: fact }] }))
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    expect(aiSection.text()).toContain('危急置顶')
    expect(aiSection.text()).toContain('仅见开立医嘱，待核实执行')
    expect(aiSection.text()).toContain('患者目前有无胸闷气促及双肺湿啰音？')
    await aiSection.get('.ai-src-btn').trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'crit-k' }]])
    const refreshBtn = aiSection.findAll('header button').find((b) => b.text().includes('重新提炼'))
    expect(refreshBtn).toBeTruthy()
    await refreshBtn!.trigger('click')
    await flushPromises()
    const aiCalls = post.mock.calls.filter(([url]) => String(url).endsWith('/ai-briefing'))
    expect(aiCalls).toHaveLength(2)
    expect(aiCalls[1][1]).toMatchObject({ force_refresh: true, mode: 'auto' })
  })

  it('AI 查房提炼失败时优雅降级提示，不影响确定性底板与本地重点展示', async () => {
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) return Promise.reject(new Error('llm timeout'))
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [{ question: '有无后续记录？', evidence: fact }] }))
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    expect(wrap.get('[aria-label="AI 查房前要点"]').text()).toContain('已自动保留下方确定性底板')
    expect(wrap.text()).toContain('血红蛋白 98 g/L')
    expect(wrap.text()).toContain('有无后续记录？')
  })

  it('支持医生自由切换思考模式（智能/深度/快速）、保留同会话偏好并展示可读来源标签', async () => {
    post.mockImplementation((url: string, body: Record<string, unknown>) => {
      if (url.endsWith('/ai-briefing')) {
        const reqMode = String(body.mode || 'auto')
        const resolvedDeep = reqMode === 'deep'
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 6,
            thinking_mode: resolvedDeep ? 'deep' : 'fast',
            thinking_reason:
              reqMode === 'deep'
                ? '手动深度分析'
                : reqMode === 'fast'
                  ? '手动快速模式'
                  : '常规快速模式',
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [
              {
                title: resolvedDeep ? '深度复核：血红蛋白趋势' : '血红蛋白下降',
                reason: '结合前值复核',
                source_ids: ['L1'],
                sources: [{ ...source, label: '检验·血红蛋白' }],
              },
            ],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const modeGroup = aiSection.get('[aria-label="AI 思考模式"]')
    const buttons = modeGroup.findAll('button')
    expect(buttons.map((b) => b.text().trim())).toEqual(['智能', '深度', '快速'])
    expect(buttons[0].attributes('aria-pressed')).toBe('true')
    expect(aiSection.text()).toContain('智能选择 · 本次采用快速分析')
    expect(aiSection.text()).toContain('检验·血红蛋白')

    // 切换至深度思考（默认走缓存，force_refresh=false）
    await buttons[1].trigger('click')
    await flushPromises()
    expect(buttons[1].attributes('aria-pressed')).toBe('true')
    expect(aiSection.text()).toContain('深度思考 · 手动深度分析')

    // 切换至快速模式（重症或赶时间时可主动关闭思考）
    await buttons[2].trigger('click')
    await flushPromises()
    expect(buttons[2].attributes('aria-pressed')).toBe('true')
    expect(aiSection.text()).toContain('快速模式')

    // 点击重新提炼应保持当前选中的 fast 模式并带 force_refresh=true
    const refreshBtn = aiSection.findAll('header button').find((b) => b.text().includes('重新提炼'))
    await refreshBtn!.trigger('click')
    await flushPromises()

    const aiCalls = post.mock.calls.filter(([url]) => String(url).endsWith('/ai-briefing'))
    expect(aiCalls).toHaveLength(4)
    expect(aiCalls[0][1]).toMatchObject({ mode: 'auto', force_refresh: false })
    expect(aiCalls[1][1]).toMatchObject({ mode: 'deep', force_refresh: false })
    expect(aiCalls[2][1]).toMatchObject({ mode: 'fast', force_refresh: false })
    expect(aiCalls[3][1]).toMatchObject({ mode: 'fast', force_refresh: true })
  })

  it('以 POMR 临床问题卡与右侧病历原文联动高亮展示，支持 [1] 引用切换与检验趋势表', async () => {
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 4,
            requested_mode: 'auto',
            thinking_mode: 'fast',
            thinking_reason: '常规快速模式',
            generated_at: '2026-04-03T08:05:00',
            clinical_problems: [
              {
                title: '压力性损伤与皮肤完整性',
                status: '持续',
                current_situation: '骶尾部Ⅱ期压力性损伤，伴挫皮',
                change_summary: '分期维持Ⅱ期',
                bedside_check: '查看敷料下皮肤有无新发破损',
                check_type: '观察',
                evidence_quote: '骶尾部Ⅱ期压力性损伤',
                source_ids: ['N1'],
                sources: [{ ...source, document_id: 'doc-round-1', title: '查房记录' }],
                citation_indices: [1],
              },
            ],
            citations: [
              {
                index: 1,
                source_id: 'N1',
                document_id: 'doc-round-1',
                table: 'senior_course_record',
                title: '副主任医师查房记录',
                label: '副主任医师查房记录',
                time: '2026-04-02T09:00:00',
                snippet: '今日查体：骶尾部Ⅱ期压力性损伤，敷料干燥在位。',
              },
              {
                index: 2,
                source_id: 'L1',
                document_id: 'lab-hb-2',
                table: 'labtest_item_report',
                title: '检验',
                label: '检验·血红蛋白',
                time: '2026-04-03T06:00:00',
                snippet: '血红蛋白 98 g/L（前值 110）',
              },
            ],
            lab_trends: [
              {
                name: '血红蛋白',
                previous: '110',
                current: '98',
                delta: '-12',
                unit: 'g/L',
                flag: 'L',
                time: '2026-04-03T06:00:00',
                document_id: 'lab-hb-2',
              },
            ],
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    expect(aiSection.text()).toContain('智能选择 · 本次采用快速分析')
    expect(aiSection.text()).toContain('压力性损伤与皮肤完整性')
    expect(aiSection.text()).toContain('查看敷料下皮肤有无新发破损')
    const evidencePane = aiSection.get('[aria-label="病历原文证据预览"]')
    expect(evidencePane.text()).toContain('副主任医师查房记录')
    expect(evidencePane.get('mark').text()).toBe('骶尾部Ⅱ期压力性损伤')
    expect(evidencePane.text()).toContain('1 / 2')
    await evidencePane.findAll('button').find((b) => b.text().includes('下一处'))!.trigger('click')
    expect(evidencePane.text()).toContain('2 / 2')
    expect(evidencePane.text()).toContain('检验·血红蛋白')
    // 右侧仅保留右上角单一「查看完整病历」入口，并提供本页引用索引列表
    expect(evidencePane.findAll('button').filter((b) => b.text().includes('查看完整病历'))).toHaveLength(1)
    expect(evidencePane.get('[aria-label="本页引用索引"]').text()).toContain('副主任医师查房记录')
    await evidencePane.get('.ai-src-btn').trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'lab-hb-2' }]])
  })

  it('同报告同时间不同检验项目生成独立引用与摘录，且旧格式不按数组下标错配并在历史模式统一文案', async () => {
    get.mockResolvedValue(response({ ...data, mode: 'discharged' }))
    const crpSrc = {
      ...source,
      source_id: 'L1',
      document_id: 'lab-same-A',
      time: '2026-04-03T06:00:00',
      label: '检验·C反应蛋白',
      snippet: 'C反应蛋白 91.6 mg/L（前值 52.9 mg/L）',
    }
    const hgbSrc = {
      ...source,
      source_id: 'L2',
      document_id: 'lab-same-A',
      time: '2026-04-03T06:00:00',
      label: '检验·血红蛋白',
      snippet: '血红蛋白 71 g/L（前值 64 g/L）',
    }
    const consultSrc = {
      ...source,
      source_id: 'N1',
      table: 'consultation_record',
      document_id: 'con-9',
      time: '2026-04-02T18:00:00',
      title: '会诊记录',
      label: '会诊记录',
      snippet: '血管外科会诊建议暂禁抗凝。',
    }
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 3,
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            // 旧格式：round_focus 与 bedside_questions 顺序颠倒且含无法关联的独立追问
            round_focus: [
              {
                title: '感染指标评估',
                reason: 'CRP 升至 91.6 mg/L',
                source_ids: ['L1'],
                sources: [crpSrc],
              },
              {
                title: '贫血趋势评估',
                reason: '血红蛋白 71 g/L',
                source_ids: ['L2'],
                sources: [hgbSrc],
              },
            ],
            bedside_questions: [
              {
                question: '询问有无黑便与头晕？',
                target: '排查隐匿失血',
                source_ids: ['L2'],
                sources: [hgbSrc],
              },
              {
                question: '核实抗凝暂停方案是否延续？',
                target: '会诊落实',
                source_ids: ['N1'],
                sources: [consultSrc],
              },
            ],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const cards = aiSection.findAll('.wr-problem-card')
    expect(cards).toHaveLength(2)

    // P1-4：不能把 bedside_questions[0]（贫血追问）按数组下标错配到 round_focus[0]（感染指标）
    expect(cards[0].text()).toContain('感染指标评估')
    expect(cards[0].text()).not.toContain('询问有无黑便与头晕？')
    expect(cards[1].text()).toContain('贫血趋势评估')
    expect(cards[1].text()).toContain('询问有无黑便与头晕？')

    // 无法可靠关联的会诊追问独立展示，且在历史只读模式下主卡与补充区文案统一为历史参考，不展示勾选框
    expect(aiSection.findAll('input[type="checkbox"]')).toHaveLength(0)
    expect(cards[0].text()).toContain('当时床旁核实（历史参考）')
    const extraSec = aiSection.get('[aria-label="AI 个性化床旁追问"]')
    expect(extraSec.text()).toContain('当时补充核实（历史参考）')
    expect(extraSec.text()).toContain('核实抗凝暂停方案是否延续？')

    // P1-3：同报告 lab-same-A 同时间两项检验生成独立引用 [1] 和 [2]，各自展示准确摘录
    const evidencePane = aiSection.get('[aria-label="病历原文证据预览"]')
    expect(evidencePane.text()).toContain('1 / 3')
    expect(evidencePane.text()).toContain('C反应蛋白 91.6 mg/L')
    expect(evidencePane.text()).not.toContain('血红蛋白 71 g/L')

    await cards[1].trigger('click')
    expect(evidencePane.text()).toContain('2 / 3')
    expect(evidencePane.text()).toContain('血红蛋白 71 g/L')
    expect(evidencePane.text()).not.toContain('C反应蛋白 91.6 mg/L')
  })

  it('旧格式追问目标与来源冲突时不回退错配，且同文案不同来源的未消费追问保留在补充核实区', async () => {
    const s1 = { ...source, source_id: 'S1', document_id: 'doc-s1', label: '检验·C反应蛋白', snippet: 'CRP 195 mg/L' }
    const s2 = { ...source, source_id: 'S2', document_id: 'doc-s2', label: '检验·血红蛋白', snippet: 'HGB 71 g/L' }
    const s3 = {
      ...source,
      source_id: 'S3',
      table: 'consultation_record',
      document_id: 'doc-s3',
      title: '会诊记录',
      label: '会诊记录',
      snippet: '会诊建议复查凝血功能。',
    }
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 3,
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [
              { title: '感染指标变化', reason: 'CRP 升高', source_ids: ['S1'], sources: [s1] },
              { title: '贫血风险', reason: '血红蛋白偏低', source_ids: ['S2'], sources: [s2] },
            ],
            bedside_questions: [
              // 正常配入 A
              { question: '复查结果是否已回报？', target: '感染指标变化', source_ids: ['S1'], sources: [s1] },
              // 明确指向 A 但来源属于 B -> 目标与来源冲突，禁止回退挂到 B
              { question: '冲突追问：核查体温曲线？', target: '感染指标变化', source_ids: ['S2'], sources: [s2] },
              // 与第 1 条追问文案完全相同，但来源为 S3 且未消费 -> 不得被按文本去重隐藏
              { question: '复查结果是否已回报？', target: '会诊复核', source_ids: ['S3'], sources: [s3] },
            ],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const cards = aiSection.findAll('.wr-problem-card')
    expect(cards).toHaveLength(2)

    // A 正常配入第 1 条追问；B 不得挂入冲突追问
    expect(cards[0].text()).toContain('感染指标变化')
    expect(cards[0].text()).toContain('复查结果是否已回报？')
    expect(cards[1].text()).toContain('贫血风险')
    expect(cards[1].text()).not.toContain('冲突追问：核查体温曲线？')

    // 补充床旁核实区应保留 2 条独立追问：冲突追问 + 同文案不同来源的 S3 追问
    const extraSec = aiSection.get('[aria-label="AI 个性化床旁追问"]')
    expect(extraSec.text()).toContain('2 项')
    expect(extraSec.text()).toContain('冲突追问：核查体温曲线？')
    expect(extraSec.text()).toContain('复查结果是否已回报？')
    expect(extraSec.text()).toContain('会诊复核')
  })

  it('POMR 模式下同文案不同来源的独立补充追问不被按问题文本误隐藏', async () => {
    const s1 = { ...source, source_id: 'S1', document_id: 'doc-s1', label: '检验·C反应蛋白' }
    const s3 = { ...source, source_id: 'S3', document_id: 'doc-s3', label: '会诊记录' }
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 2,
            clinical_problems: [
              {
                title: '感染指标变化',
                status: '加重',
                current_situation: 'CRP 升高',
                bedside_check: '复查结果是否已回报？',
                check_type: '核对',
                source_ids: ['S1'],
                sources: [s1],
                citation_indices: [1],
              },
            ],
            citations: [
              { index: 1, source_id: 'S1', document_id: 'doc-s1', table: 'labtest_item_report', title: '检验', label: '检验·C反应蛋白', time: '2026-04-03T06:00:00', snippet: 'CRP' },
              { index: 2, source_id: 'S3', document_id: 'doc-s3', table: 'consultation_record', title: '会诊', label: '会诊记录', time: '2026-04-03T07:00:00', snippet: '会诊复查' },
            ],
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [],
            bedside_questions: [
              { question: '复查结果是否已回报？', target: '感染指标变化', source_ids: ['S1'], sources: [s1], citation_indices: [1] },
              { question: '复查结果是否已回报？', target: '会诊跟进', source_ids: ['S3'], sources: [s3], citation_indices: [2] },
            ],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const extraSec = wrap.get('[aria-label="AI 个性化床旁追问"]')
    expect(extraSec.text()).toContain('1 项')
    expect(extraSec.text()).toContain('会诊跟进')
    expect(extraSec.text()).toContain('[2]')
  })

  it('历史查房回放下拉对同分钟不同秒数的查房时点自动展示秒级并去重完全重复项', async () => {
    get.mockResolvedValue(
      response({
        ...data,
        round_times: [
          '2026-09-14T08:49:42',
          '2026-09-14T08:49:10',
          '2026-09-14T08:49:10',
          '2026-09-13T09:15:00',
        ],
      }),
    )
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const options = wrap.findAll('select[aria-label="历史查房回放"] option').map((opt) => opt.text())
    expect(options).toEqual([
      '当前病历',
      '回放至 2026-09-14 08:49:42 前',
      '回放至 2026-09-14 08:49:10 前',
      '回放至 2026-09-13 09:15 前',
    ])
  })

  it('未解决问题板块在非空时可见并联动右侧病历原文，空数组时完全隐藏', async () => {
    const pSrc = {
      ...source,
      source_id: 'N1',
      document_id: 'doc-p1',
      title: '查房记录',
      label: '主任医师查房记录',
      snippet: '患者目前血压平稳，继续观察。',
    }
    const uSrc1 = {
      ...source,
      source_id: 'N2',
      table: 'nursing_record',
      document_id: 'doc-u1',
      title: '护理记录',
      label: '护理记录',
      snippet: '24小时尿量偏少，继续观察出入量平衡。',
    }
    const uSrc2 = {
      ...source,
      source_id: 'N3',
      table: 'daily_course_record',
      document_id: 'doc-u2',
      title: '日常病程记录',
      label: '日常病程记录',
      snippet: '已向家属告知低蛋白血症风险，家属暂缓输注白蛋白。',
    }
    let showUnresolved = true
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 3,
            clinical_problems: [
              {
                title: '血压监测',
                status: '持续',
                current_situation: '目前血压平稳',
                bedside_check: '复测卧立位血压',
                check_type: '查体',
                source_ids: ['N1'],
                sources: [pSrc],
              },
            ],
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: showUnresolved
              ? [
                  { issue: '利尿后尿量仍偏少，需核实出入量平衡', source_ids: ['N2'], sources: [uSrc1] },
                  { issue: '家属暂缓输注白蛋白，需确认后续意愿', source_ids: ['N3'], sources: [uSrc2] },
                ]
              : [],
            round_focus: [],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()

    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const unresolvedSec = aiSection.get('[aria-label="未解决问题"]')
    expect(unresolvedSec.text()).toContain('未解决问题与待核实事项')
    expect(unresolvedSec.text()).toContain('2 项')
    expect(unresolvedSec.text()).toContain('利尿后尿量仍偏少，需核实出入量平衡')
    expect(unresolvedSec.text()).toContain('家属暂缓输注白蛋白，需确认后续意愿')

    // 未传 citations 时 allCitations 回退应收集 unresolved_issues.sources 并支持联动右侧原文面板
    const citeBtns = unresolvedSec.findAll('.wr-cite-btn')
    expect(citeBtns).toHaveLength(2)
    await citeBtns[1].trigger('click')

    const evidencePane = aiSection.get('[aria-label="病历原文证据预览"]')
    expect(evidencePane.text()).toContain('日常病程记录')
    expect(evidencePane.text()).toContain('家属暂缓输注白蛋白')
    await evidencePane.get('.ai-src-btn').trigger('click')
    expect(wrap.emitted('open-document')).toEqual([[{ documentId: 'doc-u2' }]])

    // unresolved_issues 为空时完全隐藏该板块
    showUnresolved = false
    await wrap.setProps({ patientId: 'P-empty-u', visitId: 'V-empty-u' })
    await flushPromises()
    expect(wrap.find('[aria-label="未解决问题"]').exists()).toBe(false)
    expect(wrap.text()).not.toContain('未解决问题与待核实事项')
  })

  it('各板块超出默认条数时首屏保持紧凑，支持展开剩余项、引用联动、收起与切床重置', async () => {
    const makeCite = (index: number) => ({
      index,
      source_id: `S${index}`,
      document_id: `doc-${index}`,
      table: 'labtest_item_report',
      title: `病历来源-${index}`,
      label: `证据-${index}`,
      time: '2026-04-03T07:00:00',
      snippet: `原文摘录-${index}，用于核对第 ${index} 条临床记录。`,
    })
    const makeSrc = (index: number) => ({
      ...source,
      source_id: `S${index}`,
      document_id: `doc-${index}`,
      title: `病历来源-${index}`,
      label: `证据-${index}`,
      snippet: `原文摘录-${index}，用于核对第 ${index} 条临床记录。`,
    })
    const citations = Array.from({ length: 30 }, (_, i) => makeCite(i + 1))
    const buildPayload = () => ({
      status: 'ready',
      source_count: 30,
      citations,
      clinical_problems: Array.from({ length: 6 }, (_, i) => ({
        title: `临床问题-${i + 1}`,
        status: '待核实',
        current_situation: `当前情况-${i + 1}`,
        bedside_check: `核对第 ${i + 1} 项床旁体征`,
        check_type: '查体',
        evidence_quote: `原文摘录-${i + 1}`,
        source_ids: [`S${i + 1}`],
        sources: [makeSrc(i + 1)],
        citation_indices: [i + 1],
      })),
      plan_followup: Array.from({ length: 6 }, (_, i) => ({
        plan: `计划落实-${i + 1}`,
        status: i === 5 ? '仅见开立医嘱，待核实执行' : '已见落实线索',
        detail: `计划详情-${i + 1}`,
        source_ids: [`S${i + 7}`],
        sources: [makeSrc(i + 7)],
        citation_indices: [i + 7],
      })),
      clinical_changes: Array.from({ length: 6 }, (_, i) => ({
        summary: `病情变化-${i + 1}`,
        trend: '加重',
        source_ids: [`S${i + 13}`],
        sources: [makeSrc(i + 13)],
        citation_indices: [i + 13],
      })),
      unresolved_issues: Array.from({ length: 6 }, (_, i) => ({
        issue: `未解决问题-${i + 1}`,
        source_ids: [`S${i + 19}`],
        sources: [makeSrc(i + 19)],
        citation_indices: [i + 19],
      })),
      round_focus: [],
      bedside_questions: Array.from({ length: 6 }, (_, i) => ({
        question: `补充追问-${i + 1}？`,
        target: `追问目标-${i + 1}`,
        source_ids: [`S${i + 25}`],
        sources: [makeSrc(i + 25)],
        citation_indices: [i + 25],
      })),
    })

    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) return Promise.resolve(response(buildPayload()))
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()

    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const evidencePane = aiSection.get('[aria-label="病历原文证据预览"]')

    // 1) 首屏默认条数：problems 5 / plan_followup 4 / clinical_changes 4 / unresolved_issues 4 / extraQuestions 4
    const probSec = aiSection.get('[aria-label="本次查房重点"]')
    expect(probSec.findAll('.wr-problem-card')).toHaveLength(5)
    expect(probSec.text()).not.toContain('临床问题-6')
    expect(probSec.get('.wr-section-expand__btn').text()).toContain('展开剩余 1 项')

    const planSec = aiSection.get('[aria-label="上次计划落实"]')
    expect(planSec.findAll('.wr-compact-row')).toHaveLength(4)
    expect(planSec.text()).toContain('6 项')
    expect(planSec.text()).not.toContain('计划落实-5')
    expect(planSec.get('.wr-section-expand__btn').text()).toContain('展开剩余 2 项')

    const changeSec = aiSection.get('[aria-label="核心病情变化"]')
    expect(changeSec.findAll('.wr-compact-row')).toHaveLength(4)
    expect(changeSec.text()).toContain('6 项')
    expect(changeSec.text()).not.toContain('病情变化-5')
    expect(changeSec.get('.wr-section-expand__btn').text()).toContain('展开剩余 2 项')

    const unresolvedSec = aiSection.get('[aria-label="未解决问题"]')
    expect(unresolvedSec.findAll('.wr-compact-row')).toHaveLength(4)
    expect(unresolvedSec.text()).toContain('6 项')
    expect(unresolvedSec.text()).not.toContain('未解决问题-5')
    expect(unresolvedSec.get('.wr-section-expand__btn').text()).toContain('展开剩余 2 项')

    const extraSec = aiSection.get('[aria-label="AI 个性化床旁追问"]')
    expect(extraSec.findAll('.wr-compact-row')).toHaveLength(4)
    expect(extraSec.text()).toContain('6 项')
    expect(extraSec.text()).not.toContain('补充追问-5？')
    expect(extraSec.get('.wr-section-expand__btn').text()).toContain('展开剩余 2 项')

    // 2) 临床问题展开后选择第 6 项并勾选核实框，收起与再展开后索引状态保持一致
    await probSec.get('.wr-section-expand__btn').trigger('click')
    expect(probSec.findAll('.wr-problem-card')).toHaveLength(6)
    expect(probSec.get('.wr-section-expand__btn').text()).toContain('收起')
    const probCards = probSec.findAll('.wr-problem-card')
    await probCards[5].trigger('click')
    expect(probCards[5].classes()).toContain('is-selected')
    expect(evidencePane.text()).toContain('证据-6')
    expect(evidencePane.text()).toContain('原文摘录-6')
    await probCards[5].get('input[type="checkbox"]').setValue(true)
    expect(probCards[5].get('.wr-check-row').classes()).toContain('is-done')

    await probSec.get('.wr-section-expand__btn').trigger('click')
    expect(probSec.findAll('.wr-problem-card')).toHaveLength(5)
    await probSec.get('.wr-section-expand__btn').trigger('click')
    expect(probSec.findAll('.wr-problem-card')[5].classes()).toContain('is-selected')
    expect(probSec.findAll('.wr-problem-card')[5].get('.wr-check-row').classes()).toContain('is-done')

    // 3) 计划落实、病情变化、未解决问题、补充追问展开后均可点击剩余项引用并收起
    await planSec.get('.wr-section-expand__btn').trigger('click')
    expect(planSec.findAll('.wr-compact-row')).toHaveLength(6)
    expect(planSec.text()).toContain('计划落实-6')
    expect(planSec.text()).toContain('仅见开立医嘱，待核实执行')
    await planSec.findAll('.wr-compact-row')[5].get('.wr-cite-btn').trigger('click')
    expect(evidencePane.text()).toContain('证据-12')
    expect(evidencePane.text()).toContain('原文摘录-12')
    await planSec.get('.wr-section-expand__btn').trigger('click')
    expect(planSec.findAll('.wr-compact-row')).toHaveLength(4)

    await changeSec.get('.wr-section-expand__btn').trigger('click')
    expect(changeSec.findAll('.wr-compact-row')).toHaveLength(6)
    await changeSec.findAll('.wr-compact-row')[5].get('.wr-cite-btn').trigger('click')
    expect(evidencePane.text()).toContain('证据-18')
    await changeSec.get('.wr-section-expand__btn').trigger('click')
    expect(changeSec.findAll('.wr-compact-row')).toHaveLength(4)

    await unresolvedSec.get('.wr-section-expand__btn').trigger('click')
    expect(unresolvedSec.findAll('.wr-compact-row')).toHaveLength(6)
    await unresolvedSec.findAll('.wr-compact-row')[5].get('.wr-cite-btn').trigger('click')
    expect(evidencePane.text()).toContain('证据-24')
    await unresolvedSec.get('.wr-section-expand__btn').trigger('click')
    expect(unresolvedSec.findAll('.wr-compact-row')).toHaveLength(4)

    await extraSec.get('.wr-section-expand__btn').trigger('click')
    expect(extraSec.findAll('.wr-compact-row')).toHaveLength(6)
    await extraSec.findAll('.wr-compact-row')[5].get('.wr-cite-btn').trigger('click')
    expect(evidencePane.text()).toContain('证据-30')

    // 4) 保持多个板块展开后切换病例，应全部重置回首屏紧凑视图
    await changeSec.get('.wr-section-expand__btn').trigger('click')
    await unresolvedSec.get('.wr-section-expand__btn').trigger('click')
    expect(changeSec.findAll('.wr-compact-row')).toHaveLength(6)
    expect(unresolvedSec.findAll('.wr-compact-row')).toHaveLength(6)

    await wrap.setProps({ patientId: 'P-switch', visitId: 'V-switch' })
    await flushPromises()

    expect(wrap.get('[aria-label="本次查房重点"]').findAll('.wr-problem-card')).toHaveLength(5)
    expect(wrap.get('[aria-label="上次计划落实"]').findAll('.wr-compact-row')).toHaveLength(4)
    expect(wrap.get('[aria-label="核心病情变化"]').findAll('.wr-compact-row')).toHaveLength(4)
    expect(wrap.get('[aria-label="未解决问题"]').findAll('.wr-compact-row')).toHaveLength(4)
    expect(wrap.get('[aria-label="AI 个性化床旁追问"]').findAll('.wr-compact-row')).toHaveLength(4)
  })

  it('旧格式多条聚焦与仅见开立医嘱状态保护在首屏紧凑与展开后均保持完整', async () => {
    post.mockImplementation((url: string) => {
      if (url.endsWith('/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 6,
            clinical_changes: [],
            plan_followup: Array.from({ length: 5 }, (_, i) => ({
              plan: `旧格式计划-${i + 1}`,
              status: i === 4 ? '仅见开立医嘱，待核实执行' : '已见落实线索',
              detail: i === 4 ? '仅见非药品医嘱开立，未见执行回报' : '已见相关记录',
              source_ids: [`O${i + 1}`],
              sources: [
                {
                  ...source,
                  source_id: `O${i + 1}`,
                  document_id: `ord-${i + 1}`,
                  title: '医嘱记录',
                  label: `医嘱-${i + 1}`,
                  snippet: `医嘱明细-${i + 1}`,
                },
              ],
            })),
            unresolved_issues: [
              {
                issue: '旧格式未决事项：待复查胸片结果回报',
                source_ids: ['U1'],
                sources: [
                  {
                    ...source,
                    source_id: 'U1',
                    document_id: 'exam-u1',
                    title: '检查申请',
                    label: '检查申请',
                    snippet: '床旁胸片申请已提交，结果未回报。',
                  },
                ],
              },
            ],
            round_focus: Array.from({ length: 6 }, (_, i) => ({
              title: `旧格式重点-${i + 1}`,
              reason: `旧格式依据-${i + 1}`,
              source_ids: [`F${i + 1}`],
              sources: [
                {
                  ...source,
                  source_id: `F${i + 1}`,
                  document_id: `focus-${i + 1}`,
                  title: '查房记录',
                  label: `重点来源-${i + 1}`,
                  snippet: `重点原文-${i + 1}`,
                },
              ],
            })),
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()

    const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
    const probSec = aiSection.get('[aria-label="本次查房重点"]')
    expect(probSec.findAll('.wr-problem-card')).toHaveLength(5)
    expect(probSec.text()).not.toContain('旧格式重点-6')
    await probSec.get('.wr-section-expand__btn').trigger('click')
    expect(probSec.findAll('.wr-problem-card')).toHaveLength(6)
    expect(probSec.text()).toContain('旧格式重点-6')

    const planSec = aiSection.get('[aria-label="上次计划落实"]')
    expect(planSec.findAll('.wr-compact-row')).toHaveLength(4)
    await planSec.get('.wr-section-expand__btn').trigger('click')
    expect(planSec.findAll('.wr-compact-row')).toHaveLength(5)
    expect(planSec.text()).toContain('旧格式计划-5')
    expect(planSec.text()).toContain('仅见开立医嘱，待核实执行')

    const unresolvedSec = aiSection.get('[aria-label="未解决问题"]')
    expect(unresolvedSec.text()).toContain('旧格式未决事项：待复查胸片结果回报')
    await unresolvedSec.get('.wr-cite-btn').trigger('click')
    expect(aiSection.get('[aria-label="病历原文证据预览"]').text()).toContain('床旁胸片申请已提交')
  })

  it('WARD-ROUND-FINAL-01-R2：已引用且原排第6位的危急事件及未引用补卡危急事件均在默认首屏直接可见，展开完整保留普通问题并联动原文', async () => {
    const buildPostFixCriticalBriefing = (cited: boolean) => {
      const order = cited ? ['C1', 'N1', 'N2', 'N3', 'N4', 'N5'] : ['C1', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6']
      const citations = order.map((sid, idx) => ({
        index: idx + 1,
        source_id: sid,
        document_id: `test-${sid}`,
        table: 'synthetic',
        title: sid,
        label: sid,
        time: '',
        role: 'current' as const,
        snippet: `LINK-${sid}`,
      }))
      const problems = order.map((sid, idx) => {
        const isCrit = sid === 'C1'
        const src = {
          table: 'synthetic',
          document_id: `test-${sid}`,
          title: sid,
          snippet: `LINK-${sid}`,
          source_id: sid,
        }
        return {
          title: isCrit ? (cited ? '危急血钾异常处置复核' : '危急事件待核实：危急值血钾异常-C1') : `普通问题-${sid}`,
          status: isCrit ? '危急' : '持续',
          current_situation: isCrit ? (cited ? '合成现状-C1' : '危急值血钾异常-C1') : `合成现状-${sid}`,
          change_summary: isCrit && cited ? '危急值新发' : '',
          bedside_check: isCrit && !cited ? '核对危急值复查结果及当前紧急处置落实情况。' : `核对-${sid}`,
          check_type: '核对',
          evidence_quote: isCrit && !cited ? '危急值血钾异常-C1' : `原文-${sid}`,
          source_ids: [sid],
          sources: [src],
          pinned_critical: isCrit && !cited,
          citation_indices: [idx + 1],
        }
      })
      return {
        status: 'ready',
        source_count: order.length,
        clinical_problems: problems,
        clinical_changes: [],
        plan_followup: [],
        unresolved_issues: [],
        round_focus: problems.map((p) => ({
          title: p.title,
          reason: p.current_situation,
          source_ids: p.source_ids,
          sources: p.sources,
          pinned_critical: p.pinned_critical,
          citation_indices: p.citation_indices,
        })),
        bedside_questions: [],
        citations,
      }
    }

    for (const cited of [true, false]) {
      const payload = buildPostFixCriticalBriefing(cited)
      get.mockResolvedValue(response(data))
      post.mockImplementation((url: string) => {
        if (url.includes('/ward-round/ai-briefing')) {
          return Promise.resolve(response(payload))
        }
        return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
      })

      const wrap = mount(WardRoundPanel, { props })
      await flushPromises()

      const aiSection = wrap.get('[aria-label="AI 查房前要点"]')
      const probSec = aiSection.get('[aria-label="本次查房重点"]')

      // 默认首屏 5 张卡片，危急事件已在第 1 张直接可见，无需展开
      const defaultCards = probSec.findAll('.wr-problem-card')
      expect(defaultCards).toHaveLength(5)
      expect(probSec.findAll('.wr-problem-card--critical')).toHaveLength(1)
      expect(defaultCards[0].classes()).toContain('wr-problem-card--critical')
      expect(defaultCards[0].text()).toContain(cited ? '危急血钾异常处置复核' : '危急事件待核实：危急值血钾异常-C1')

      // 点击首位危急项引用 [1] 联动右侧原文
      await defaultCards[0].get('.wr-cite-btn').trigger('click')
      expect(aiSection.get('[aria-label="病历原文证据预览"]').text()).toContain('LINK-C1')

      // 展开后完整呈现全部有效问题（场景B=6条，场景A=7条），且末位普通问题原文联动正确
      await probSec.get('.wr-section-expand__btn').trigger('click')
      const expandedCards = probSec.findAll('.wr-problem-card')
      const expectedTotal = cited ? 6 : 7
      expect(expandedCards).toHaveLength(expectedTotal)
      const lastSid = cited ? 'N5' : 'N6'
      expect(expandedCards[expectedTotal - 1].text()).toContain(`普通问题-${lastSid}`)
      await expandedCards[expectedTotal - 1].get('.wr-cite-btn').trigger('click')
      expect(aiSection.get('[aria-label="病历原文证据预览"]').text()).toContain(`LINK-${lastSid}`)

      wrap.unmount()
    }
  })

  it('WARD-ROUND-V15 阶段1：展示 7 态分来源材料覆盖、三层检验趋势与院内更新模拟提示', async () => {
    const richBrief: RoundBrief = {
      ...data,
      gaps: [],
      status_summary: { mode: 'live', critical_count: 1, change_count: 1, task_count: 1 },
      material_coverage: {
        refreshed_at: '2026-04-03T08:00:00',
        refresh_mode: 'cdm_reread',
        his_live_sync: {
          enabled: false,
          status: 'pending_field_validation',
          label: '从院内系统更新（待现场同步验证，当前仅模拟状态）',
        },
        inpatient_mode_notice: '当前为在院查房模式：距上次读取时间仅作查询时效提示，不代表各来源资料齐全。',
        sources: [
          {
            source_key: 'course_records',
            label: '日常/上级查房及病程',
            status: 'available',
            status_label: '已获取',
            count: 3,
            latest_time: '2026-04-03T07:30:00',
            basis: '截点前已获取日常/上级查房及病程记录 3 份',
          },
          {
            source_key: 'lab_reports',
            label: '检验报告',
            status: 'query_failed',
            status_label: '查询失败',
            count: 0,
            latest_time: '',
            basis: '检验读取失败或越界受限，无法确认该来源覆盖',
          },
          {
            source_key: 'pathology_reports',
            label: '病理报告',
            status_label: '覆盖未知',
            status: 'unknown_coverage',
            count: 0,
            latest_time: '',
            basis: '未查到病理报告且无明确送检线索，覆盖状态未知（不默认视为已送检）',
          },
        ],
        summary_warnings: ['检验读取失败或越界受限，无法确认该来源覆盖'],
      },
    }
    get.mockResolvedValue(response(richBrief))
    post.mockImplementation((url: string) => {
      if (url.includes('/ward-round/ai-briefing')) {
        return Promise.resolve(
          response({
            status: 'ready',
            source_count: 2,
            clinical_problems: [
              {
                title: '贫血恢复核对',
                status: '改善',
                current_situation: '血红蛋白由 90 升至 125 g/L',
                bedside_check: '复查头晕与睑结膜色泽',
                source_ids: ['L1'],
                sources: [{ ...source, source_id: 'L1', snippet: '血红蛋白 125 g/L' }],
                citation_indices: [1],
              },
            ],
            lab_trends: [
              {
                trend_key: 'HGB|全血|g/L',
                name: '血红蛋白',
                canonical_name: '血红蛋白',
                specimen: '全血',
                previous: '90',
                current: '125',
                delta: '+35',
                unit: 'g/L',
                flag: 'N',
                time: '2026-04-03T06:00:00',
                document_id: 'lab-hgb-2',
                numeric_change: '90 → 125 g/L（+35 g/L）',
                reference_shift: '偏低(L) → 正常',
                clinical_direction: '改善（恢复正常）',
                is_abnormal_series: true,
                warnings: [],
              },
            ],
            clinical_changes: [],
            plan_followup: [],
            unresolved_issues: [],
            round_focus: [],
            bedside_questions: [],
          }),
        )
      }
      return Promise.resolve(response({ status: 'ready', selection: 'local', questions: [] }))
    })

    const wrap = mount(WardRoundPanel, {
      props: { ...props, embeddedInWorkstation: true },
    })
    await flushPromises()

    // 嵌入工作台时隐藏重复大标题
    expect(wrap.find('h2.wr-title').exists()).toBe(false)

    // 7 态覆盖面板严格区分 查询失败 与 覆盖未知，并展示院内更新模拟提示
    const covPanel = wrap.get('[data-testid="ward-round-coverage-panel"]')
    expect(covPanel.text()).toContain('资料覆盖 · 1/3 类已获取 · 2 类待核实')
    expect(covPanel.get('[data-testid="wr-coverage-lab_reports"]').text()).toContain('查询失败')
    expect(covPanel.get('[data-testid="wr-coverage-pathology_reports"]').text()).toContain('覆盖未知')
    await covPanel.get('[data-testid="wr-his-live-sync-btn"]').trigger('click')
    expect(covPanel.get('[data-testid="wr-his-sync-notice"]').text()).toContain('待现场同步验证')

    // 三层检验趋势清晰渲染且 L->正常 标为改善绿态
    const labSec = wrap.get('[aria-label="关键检验变化"]')
    expect(labSec.text()).toContain('全血')
    expect(labSec.text()).toContain('90 → 125 g/L（+35 g/L）')
    expect(labSec.text()).toContain('偏低(L) → 正常')
    expect(labSec.get('.wr-lab-dir--good').text()).toContain('改善（恢复正常）')

    // status-change 正确向宿主上报红色危急徽标，WorkstationDocBar 正确渲染
    const emitted = wrap.emitted('status-change') ?? []
    const lastStatus = emitted[emitted.length - 1]?.[0] as {
      badge: { label: string; tone: 'red' | 'green' | 'blue' | 'neutral' } | null
    }
    expect(lastStatus.badge).toEqual({ label: '危急 1', tone: 'red' })

    const bar = mount(WorkstationDocBar, {
      props: { activeTab: 'ward-round', wardRoundBadge: lastStatus.badge },
    })
    const badgeEl = bar.get('[data-testid="docbar-ward-round-status"]')
    expect(badgeEl.text()).toBe('危急 1')
    expect(badgeEl.classes()).toContain('red')
  })

  it('WARD-ROUND-V15 阶段1（AC-06）：切换住院病例时，先发后至的旧病例响应必须被隔离丢弃，严禁串病例覆盖', async () => {
    let resolveCaseA!: (value: unknown) => void
    let resolveCaseB!: (value: unknown) => void

    get.mockImplementation((url: string) => {
      if (url.includes('/V-A/')) {
        return new Promise((resolve) => {
          resolveCaseA = resolve
        })
      }
      return new Promise((resolve) => {
        resolveCaseB = resolve
      })
    })
    post.mockResolvedValue(response({ status: 'empty', questions: [], clinical_changes: [], plan_followup: [], unresolved_issues: [], round_focus: [], bedside_questions: [] }))

    const wrap = mount(WardRoundPanel, {
      props: { visitId: 'V-A', patientId: 'P-A', instituteId: 'H-1' },
    })
    // 尚未收到 V-A 响应即切换至 V-B
    await wrap.setProps({ visitId: 'V-B', patientId: 'P-B', instituteId: 'H-1' })

    // 先返回 V-B，再迟到返回 V-A（模拟底层忽略 AbortSignal 的极端迟到响应）
    resolveCaseB(response({ ...data, version: 'v-b', anchor: '患者B查房锚点' }))
    await flushPromises()
    expect(wrap.text()).toContain('患者B查房锚点')

    resolveCaseA(response({ ...data, version: 'v-a', anchor: '患者A迟到污染锚点' }))
    await flushPromises()
    expect(wrap.text()).toContain('患者B查房锚点')
    expect(wrap.text()).not.toContain('患者A迟到污染锚点')
  })
})
