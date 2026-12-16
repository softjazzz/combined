import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { Modal } from 'ant-design-vue'
import { clinicalSourceForRequest } from '@/utils/clinical-source'
import DischargeRecordPanel from '../DischargeRecordPanel.vue'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/services/apiService', () => ({ apiClient: { post } }))

const identity = { institute_id: 'test', patient_id: 'synthetic', visit_id: 'visit-1' }
const documents = [{ key: 'end', document_type: 'discharge_record', title: '出院记录', content: '原件独有内容' }]
function open(canReview = true, empty = false, unavailable = false, inpatient = false) {
  post.mockReset()
  post.mockResolvedValueOnce({ data: { success: true, data: {
    mode: inpatient ? 'inpatient' : 'replay', can_review: canReview, version: 'v1', blockers: unavailable ? ['处方不在取材时段'] : [], warnings: [],
    verification: { prescription: unavailable ? 'unavailable' : empty ? 'empty' : 'available', opinions: [], diagnoses: [] },
    fields: [
      ...(inpatient ? [{ key: 'discharge_dx', title: '出院诊断', text: '', locked: false, evidence: [] }] : []),
      { key: 'course', title: '诊疗经过', text: '合成治疗', locked: false, evidence: [
        { quote: '合成治疗', title: '病程摘录', document_id: 'course' },
      ] },
      { key: 'medication', title: '出院带药', text: empty ? '' : '合成药', locked: !empty, source: '有效处方', evidence: [] },
    ],
  } } })
  return mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
}

describe('标准出院记录', () => {
  it.each(['qwen4-35b-a3b', 'qwen3.8-flash'])('仅起草携带 %s，重生成失败保留编辑', async model => {
    const wrapper = open()
    await wrapper.get('.empty select').setValue(model)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[0][1]).toEqual({ ...identity, model })
    await wrapper.get('textarea').setValue('保留这份修改')
    await wrapper.get('.toolbar button').trigger('click')
    post.mockRejectedValueOnce(new Error('调用失败'))
    wrapper.getComponent(Modal).vm.$emit('ok')
    await flushPromises()
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('保留这份修改')
    expect(wrapper.text()).toContain('已保留当前稿')
    wrapper.unmount()
  })

  it('在院待核定诊断与正文错误分开显示，不能绕过自检进入审核', async () => {
    const wrapper = open(true, false, false, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('出院诊断待核定')
    expect(wrapper.text()).not.toContain('出院诊断未填写')
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [], pending: ['discharge_dx'], tasks: {}, check_id: 'c',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('审核并准备导出')
    await wrapper.get('[aria-label="出院诊断"]').setValue('合成诊断')
    expect(wrapper.text()).not.toContain('出院诊断待核定')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    wrapper.unmount()
  })

  it('发出纯三键，原件仅可对照，审核后开放且修改自动失效', async () => {
    const wrapper = open()
    expect(post).not.toHaveBeenCalled()
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/api/v1/discharge-records/generate', identity, expect.anything())
    expect(clinicalSourceForRequest(post.mock.calls[0][0], 'post')).toBe('independent_cdm')
    expect(wrapper.text()).not.toContain('原件独有内容')
    expect(wrapper.text()).not.toContain('复制纯文本')
    expect(wrapper.findAll('textarea')).toHaveLength(1)
    await wrapper.get('.source').trigger('click')
    expect(wrapper.text()).toContain('病程摘录')
    await wrapper.findAll('.mq-segmented__item')[2].trigger('click')
    expect(wrapper.text()).toContain('原件独有内容')
    await wrapper.findAll('.mq-segmented__item')[0].trigger('click')
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: { approval: '核对出院决定' }, check_id: 'c1' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][0]).toBe('/api/v1/discharge-records/check')
    expect(wrapper.get('footer input').attributes('disabled')).toBeDefined()
    await wrapper.get('.review-task input').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], output: { text: '已审核' } } } })
    await wrapper.get('footer input').setValue(true)
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[2][1]).toEqual({
      medication_decision: 'verify', none_reason: '', check_id: 'c1', acknowledged: ['approval'],
      ...identity, confirmed: true, version: 'v1', values: { course: '合成治疗', medication: '合成药' },
    })
    expect(wrapper.text()).toContain('复制纯文本')
    await wrapper.get('textarea').setValue('补充')
    expect(wrapper.text()).not.toContain('复制纯文本')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    expect((wrapper.get('.review-item input').element as HTMLInputElement).checked).toBe(false)
    await wrapper.get('textarea').setValue('')
    expect(wrapper.text()).toContain('诊疗经过未填写')
    wrapper.unmount()
  })

  it('空处方须明确选择无药，改稿后撤销，不能沿用旧核对单', async () => {
    const wrapper = open(true, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂未取得可用处方')
    await wrapper.get('.review-item input').setValue(true)
    await wrapper.get('[aria-label="无带药核实依据"]').setValue('查阅合成病程')
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: { approval: '核对出院决定' }, check_id: 'c2' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][1]).toMatchObject({
      medication_decision: 'none', none_reason: '查阅合成病程', values: { medication: '无出院带药' },
    })
    await wrapper.get('.paper textarea').setValue('病程有更正')
    expect(wrapper.find('.review-task').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂未取得可用处方')
    wrapper.unmount()
  })

  it('编辑正文保留核对区，只有点击依据才切换，核对区直接展示处方', async () => {
    const wrapper = open()
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    await wrapper.get('textarea').trigger('focusin')
    await wrapper.get('textarea').trigger('click')
    expect(wrapper.get('.rx-lines').text()).toBe('合成药')
    await wrapper.get('.source').trigger('click')
    expect(wrapper.text()).toContain('病程摘录')
    wrapper.unmount()
  })

  it('处方不可用时只保留具体阻断原因，不提供无带药选项', async () => {
    const wrapper = open(true, true, true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.review-item input').exists()).toBe(false)
    expect(wrapper.text()).toContain('需重新取材')
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['处方不在取材时段', '出院带药缺失或含占位符', '暂未取得可核验处方，不能确认无带药'],
      tasks: {}, check_id: 'check',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.problem p').map(x => x.text())).toEqual(['处方不在取材时段'])
    expect(wrapper.find('footer input').exists()).toBe(false)
    wrapper.unmount()
  })

  it('只读角色不展示确认入口', async () => {
    const wrapper = open(false)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('只读预览')
    expect(wrapper.find('footer button').exists()).toBe(false)
    expect(wrapper.get('textarea').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('展示新版模型架构说明并将 Qwen3.8 Flash 标为推荐项', () => {
    const wrapper = open()
    const options = wrapper.findAll('.empty select option').map(opt => ({
      value: (opt.element as HTMLOptionElement).value,
      label: opt.text().trim(),
    }))
    expect(options).toContainEqual({ value: 'qwen3.8-flash', label: 'Qwen3.8 Flash（推荐）' })
    expect(options).toContainEqual({ value: 'qwen4-35b-a3b', label: 'Qwen4 35B A3B' })
    expect(wrapper.get('[data-testid="model-pipeline-notice"]').text()).toContain(
      '采用脱敏完整病历一次成文，诊断、日期、带药由本地装配，出院医嘱与专项事件由独立质控核验',
    )
    expect(wrapper.text()).not.toContain('千问仅处理脱敏词和占位符')
    wrapper.unmount()
  })

  it('出院医嘱未准入时在栏头、自检侧栏与依据侧栏提示拦截并要求补录', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v2', blockers: [], warnings: [],
      generation: {
        model: 'qwen3.8-flash', selected: 0, rewritten: 0, rejected: 0,
        local_sections: ['medication'], elapsed_ms: 1200, pipeline: 'flash_c', advice_blocked: true,
      },
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: false,
          candidate_count: 0,
          reason: '末期病程未检索到明确院外医嘱或复诊随访线索',
          candidates: [],
        },
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成诊疗经过', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    const blockedText = '末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录'
    expect(wrapper.get('[data-section="advice"] [data-testid="advice-blocked-badge"]').text()).toContain('已拦截')
    expect(wrapper.get('[data-section="advice"] [data-testid="advice-blocked-banner"]').text()).toContain(blockedText)
    expect(wrapper.get('[data-testid="advice-admission-card"]').text()).toContain(blockedText)

    await wrapper.get('[data-section="advice"] .source').trigger('click')
    expect(wrapper.get('[data-testid="source-advice-blocked"]').text()).toContain(blockedText)
    wrapper.unmount()
  })

  it('出院医嘱准入通过时在自检与依据侧栏展示末期候选原句并支持定位原文', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v3', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true,
          candidate_count: 1,
          reason: '末期查房记录包含明确复诊及生活方式医嘱',
          candidates: [
            {
              document_id: 'doc-round-last',
              document_type: 'progress_note',
              title: '末次上级医师查房记录',
              time: '2026-03-08 09:00',
              quote: '出院后低盐低脂饮食，1周后心内科门诊复查血钾及心电图。',
              event: '出院医嘱线索',
            },
          ],
        },
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成诊疗经过', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '低盐低脂饮食，1周后门诊复查。', locked: false, evidence: [
          {
            document_id: 'doc-round-last',
            document_type: 'progress_note',
            title: '末次上级医师查房记录',
            time: '2026-03-08 09:00',
            quote: '出院后低盐低脂饮食，1周后心内科门诊复查血钾及心电图。',
            event: '出院医嘱线索',
          },
        ] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    const card = wrapper.get('[data-testid="advice-admission-card"]')
    expect(card.text()).toContain('已准入')
    expect(card.text()).toContain('出院后低盐低脂饮食，1周后心内科门诊复查血钾及心电图。')
    expect(wrapper.find('[data-testid="advice-blocked-banner"]').exists()).toBe(false)

    await card.get('button').trigger('click')
    expect(wrapper.emitted('open-document')?.[0]).toEqual([
      { documentId: 'doc-round-last', documentType: 'progress_note' },
    ])

    await wrapper.get('[data-section="advice"] .source').trigger('click')
    expect(wrapper.get('[data-testid="source-advice-candidates"]').text()).toContain(
      '出院后低盐低脂饮食，1周后心内科门诊复查血钾及心电图。',
    )
    // 依据页签不与候选列表重复渲染同一条医嘱证据
    expect(wrapper.findAll('aside article')).toHaveLength(1)
    wrapper.unmount()
  })

  it('专项事件时间线展示三态、支持定位原文、一键补入诊疗经过及复检转绿', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v4', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        event_timeline: [
          {
            event_key: 'evt-consult',
            event: '会诊',
            day: 2,
            date: '2026-03-02',
            time: '2026-03-02 14:20',
            title: '心内科会诊记录',
            document_id: 'doc-consult-1',
            document_type: 'consultation',
            quote: '请心内科会诊协助调整降压方案',
            status: 'covered',
            note: '已在第2天病程段落覆盖',
          },
          {
            event_key: 'evt-critical',
            event: '危急值',
            day: 3,
            date: '2026-03-03',
            time: '2026-03-03 08:10',
            title: '检验危急值处理记录',
            document_id: 'doc-crit-1',
            document_type: 'progress_note',
            quote: '血钾 2.7 mmol/L 危急值予补钾复查',
            status: 'ambiguous',
            note: '正文提及补钾但未明确对应日期，请核对归属',
          },
          {
            event_key: 'evt-surgery',
            event: '手术',
            day: 4,
            date: '2026-03-04',
            time: '2026-03-04 10:00',
            title: '手术记录',
            document_id: 'doc-surg-1',
            document_type: 'operation_record',
            quote: '全麻下行腹腔镜胆囊切除术，术程顺利',
            status: 'missing',
            note: '诊疗经过未检索到该手术事件',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '入院后予抗感染及对症支持治疗', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    const card = wrapper.get('[data-testid="event-timeline-card"]')
    expect(card.get('[data-testid="event-timeline-item-covered"] .mq-status--success').text()).toBe('已覆盖')
    expect(card.get('[data-testid="event-timeline-item-ambiguous"] .mq-status--warning').text()).toBe('归属待确认')
    expect(card.get('[data-testid="event-timeline-item-missing"] .mq-status--danger').text()).toBe('疑似遗漏')
    expect(card.text()).toContain('住院第 4 天')

    // 点击 ambiguous 事件的「定位原文」触发 open-document
    await card.get('[data-testid="event-timeline-item-ambiguous"] [data-testid="event-locate-btn"]').trigger('click')
    expect(wrapper.emitted('open-document')?.[0]).toEqual([
      { documentId: 'doc-crit-1', documentType: 'progress_note' },
    ])

    // 直接点击缺失手术的「一键补入诊疗经过」：自动补句号另起一段，并立即转待复检、隐藏旧结论补入按钮
    const courseInput = wrapper.get('[aria-label="诊疗经过"]')
    await card.get('[data-testid="event-timeline-item-missing"] [data-testid="event-append-course-btn"]').trigger('click')
    const updatedCourse = (courseInput.element as HTMLTextAreaElement).value
    expect(updatedCourse).toBe(
      '入院后予抗感染及对症支持治疗。\n2026-03-04（住院第4天）手术，全麻下行腹腔镜胆囊切除术，术程顺利',
    )
    expect(card.find('[data-testid="event-timeline-stale-badge"]').exists()).toBe(true)
    expect(card.find('[data-testid="event-timeline-item-covered"]').exists()).toBe(false)
    expect(card.find('[data-testid="event-append-course-btn"]').exists()).toBe(false)
    expect(card.findAll('[data-testid="event-locate-btn"]').length).toBeGreaterThan(0)

    // 复检返回最新 event_timeline，状态更新为 covered
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [],
      tasks: { confirm_events: '已核对专项事件' },
      check_id: 'c-timeline',
      event_timeline: [
        {
          event_key: 'evt-consult', event: '会诊', day: 2, date: '2026-03-02', time: '2026-03-02 14:20',
          title: '心内科会诊记录', document_id: 'doc-consult-1', document_type: 'consultation',
          quote: '请心内科会诊协助调整降压方案', status: 'covered', note: '已覆盖',
        },
        {
          event_key: 'evt-critical', event: '危急值', day: 3, date: '2026-03-03', time: '2026-03-03 08:10',
          title: '检验危急值处理记录', document_id: 'doc-crit-1', document_type: 'progress_note',
          quote: '血钾 2.7 mmol/L 危急值予补钾复查', status: 'covered', note: '已覆盖',
        },
        {
          event_key: 'evt-surgery', event: '手术', day: 4, date: '2026-03-04', time: '2026-03-04 10:00',
          title: '手术记录', document_id: 'doc-surg-1', document_type: 'operation_record',
          quote: '全麻下行腹腔镜胆囊切除术，术程顺利', status: 'covered', note: '已覆盖',
        },
      ],
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="event-timeline-item-covered"]')).toHaveLength(3)
    expect(wrapper.find('[data-testid="event-timeline-item-missing"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('一键补入在摘要含分号或他日日期时仍另起一段并保持首分句单一日期与事件类别', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v4-edge', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        event_timeline: [
          {
            event_key: 'evt-surg-semi',
            event: '手术',
            day: 3,
            date: '2026-08-03',
            time: '2026-08-03 10:00',
            title: '手术记录',
            document_id: 'doc-surg-semi',
            document_type: 'operation_record',
            quote: '麻醉满意；行腹腔镜手术',
            status: 'missing',
            note: '未检出手术记录',
          },
          {
            event_key: 'evt-path-cross-date',
            event: '病理',
            day: 5,
            date: '2026-08-05',
            time: '2026-08-05 15:00',
            title: '病理报告',
            document_id: 'doc-path-1',
            document_type: 'pathology_report',
            quote: '2026-08-03送检阑尾标本，病理诊断急性化脓性阑尾炎。',
            status: 'missing',
            note: '未检出病理记录',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '2026-08-01入院后抗感染治疗', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 补入第 1 条后进入待复检且隐藏旧补入按钮，复检确认第 2 条仍缺失后再补入第 2 条
    await wrapper.get('[data-event-key="evt-surg-semi"] [data-testid="event-append-course-btn"]').trigger('click')
    expect(wrapper.find('[data-testid="event-append-course-btn"]').exists()).toBe(false)
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['诊疗经过未检出病理记录'],
      tasks: {},
      check_id: 'c-semi-1',
      event_timeline: [
        {
          event_key: 'evt-surg-semi', event: '手术', day: 3, date: '2026-08-03', time: '2026-08-03 10:00',
          title: '手术记录', document_id: 'doc-surg-semi', document_type: 'operation_record',
          quote: '麻醉满意；行腹腔镜手术', status: 'covered', note: '已覆盖',
        },
        {
          event_key: 'evt-path-cross-date', event: '病理', day: 5, date: '2026-08-05', time: '2026-08-05 15:00',
          title: '病理报告', document_id: 'doc-path-1', document_type: 'pathology_report',
          quote: '2026-08-03送检阑尾标本，病理诊断急性化脓性阑尾炎。', status: 'missing', note: '未检出病理记录',
        },
      ],
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    await wrapper.get('[data-event-key="evt-path-cross-date"] [data-testid="event-append-course-btn"]').trigger('click')
    const finalCourse = (wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value
    expect(finalCourse).toBe(
      '2026-08-01入院后抗感染治疗。\n' +
      '2026-08-03（住院第3天）手术，麻醉满意；行腹腔镜手术。\n' +
      '2026-08-05（住院第5天）病理，2026-08-03送检阑尾标本，病理诊断急性化脓性阑尾炎。',
    )
    wrapper.unmount()
  })

  it('只读模式下专项事件漏项不提供一键补入按钮', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: false, version: 'v4-ro', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        event_timeline: [
          {
            event_key: 'evt-blood', event: '输血', day: 2, date: '2026-03-02', time: '2026-03-02 16:00',
            title: '输血记录', document_id: 'doc-blood-1', document_type: 'transfusion_record',
            quote: '输注悬浮红细胞 2U', status: 'missing', note: '未检出输血记录',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成诊疗经过', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="event-locate-btn"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="event-append-course-btn"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('依据页签支持按需定位原文：关键词与类别过滤、展开本地正文与跳转原文', async () => {
    const richDocs = [
      ...documents,
      {
        key: 'doc-adm-1',
        document_id: 'doc-adm-1',
        document_type: 'admission_record',
        title: '入院记录',
        content: '主诉：反复右上腹痛3天。查体：墨菲征阳性。',
      },
      {
        key: 'doc-surg-2',
        document_id: 'doc-surg-2',
        document_type: 'operation_record',
        title: '腹腔镜手术记录',
        content: '手术经过：气腹建立顺利，完整切除胆囊，出血约10ml。',
      },
    ]
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v5', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        document_index: [
          {
            document_id: 'doc-adm-1',
            document_type: 'admission_record',
            title: '入院记录',
            time: '2026-03-01 10:00',
            day: 1,
            category: '入院',
            excerpt: '反复右上腹痛3天，墨菲征阳性',
          },
          {
            document_id: 'doc-surg-2',
            document_type: 'operation_record',
            title: '腹腔镜手术记录',
            time: '2026-03-04 10:00',
            day: 4,
            category: '手术',
            excerpt: '腹腔镜胆囊切除术，出血约10ml',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成诊疗经过', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, {
      props: { identity, documents: richDocs },
      global: { stubs: { Modal: true } },
    })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 切换到「依据」页签
    await wrapper.findAll('.mq-segmented__item')[1].trigger('click')
    expect(wrapper.findAll('[data-testid="doc-index-item"]')).toHaveLength(2)

    // 类别过滤
    await wrapper.get('[data-testid="doc-cat-手术"]').trigger('click')
    expect(wrapper.findAll('[data-testid="doc-index-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="doc-index-item"]').text()).toContain('腹腔镜手术记录')

    // 重置类别并用关键词过滤
    await wrapper.get('[data-testid="doc-cat-all"]').trigger('click')
    await wrapper.get('[data-testid="doc-index-keyword"]').setValue('墨菲征')
    expect(wrapper.findAll('[data-testid="doc-index-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="doc-index-item"]').text()).toContain('入院记录')

    // 点击展开本地原始文书正文
    await wrapper.get('[data-testid="doc-index-toggle"]').trigger('click')
    expect(wrapper.get('[data-testid="doc-index-content"]').text()).toContain('主诉：反复右上腹痛3天。查体：墨菲征阳性。')

    // 点击「定位原文」触发抽屉跳转事件
    await wrapper.get('[data-testid="doc-index-open-btn"]').trigger('click')
    expect(wrapper.emitted('open-document')?.[0]).toEqual([
      { documentId: 'doc-adm-1', documentType: 'admission_record' },
    ])
    wrapper.unmount()
  })

  it('编辑诊疗经过（首次编辑、自检后编辑、一键补入）立即失效旧绿态并显示待复检，直至重新自检更新', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-stale', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true,
          candidate_count: 1,
          reason: '已拦截 1 条与原文不一致的模型医嘱建议',
          candidates: [
            {
              document_id: 'doc-round-1', document_type: 'senior_course_record',
              title: '查房记录', time: '2026-03-06 10:00', quote: '出院后1周门诊复查。', event: '',
            },
          ],
          unverified_items: [
            { text: '出院后3个月复查', status: 'time_conflict', reason: '出院医嘱时间（3个月）与末期病程候选（1周）不一致' },
          ],
        },
        event_timeline: [
          {
            event_key: 'evt-surg-covered',
            event: '手术',
            day: 3,
            date: '2026-03-03',
            time: '2026-03-03 10:00',
            title: '手术记录',
            document_id: 'doc-surg-covered',
            document_type: 'surgery_record',
            quote: '手术名称：合成手术。',
            status: 'covered',
            note: '诊疗经过同句已覆盖手术记录',
          },
          {
            event_key: 'evt-blood-missing',
            event: '输血',
            day: 4,
            date: '2026-03-04',
            time: '2026-03-04 14:00',
            title: '输血记录',
            document_id: 'doc-blood-missing',
            document_type: 'bloodtrans_record',
            quote: '输注悬浮红细胞2U',
            status: 'missing',
            note: '未检出输血记录',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '住院第3天行合成手术。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 未核验医嘱拦截提示展示正常
    expect(wrapper.get('[data-testid="advice-unverified-notice"]').text()).toContain('3个月')

    const card = wrapper.get('[data-testid="event-timeline-card"]')
    expect(card.get('[data-testid="event-timeline-item-covered"] .mq-status--success').text()).toBe('已覆盖')

    // 1. 首次编辑诊疗经过（删除手术描述）：立即隐藏绿色“已覆盖”，显示“待复检”
    const courseInput = wrapper.get('[aria-label="诊疗经过"]')
    await courseInput.setValue('入院后对症支持治疗。')
    expect(card.get('[data-testid="event-timeline-stale-badge"]').text()).toContain('待复检')
    expect(card.get('[data-testid="event-timeline-stale-notice"]').text()).toContain('重新运行自检')
    expect(card.find('.mq-status--success').exists()).toBe(false)
    expect(card.findAll('[data-testid="event-timeline-item-stale"]')).toHaveLength(2)

    // 2. 运行自检后刷新为最新状态（手术变为冲突/遗漏，输血仍遗漏）
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['诊疗经过写明未行手术，与原始手术记录冲突'],
      tasks: {},
      check_id: 'c-after-edit-1',
      event_timeline: [
        {
          event_key: 'evt-surg-covered', event: '手术', day: 3, date: '2026-03-03', time: '2026-03-03 10:00',
          title: '手术记录', document_id: 'doc-surg-covered', document_type: 'surgery_record',
          quote: '手术名称：合成手术。', status: 'conflict', note: '与原始手术记录冲突',
        },
        {
          event_key: 'evt-blood-missing', event: '输血', day: 4, date: '2026-03-04', time: '2026-03-04 14:00',
          title: '输血记录', document_id: 'doc-blood-missing', document_type: 'bloodtrans_record',
          quote: '输注悬浮红细胞2U', status: 'missing', note: '未检出输血记录',
        },
      ],
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(card.find('[data-testid="event-timeline-stale-badge"]').exists()).toBe(false)
    expect(card.get('[data-testid="event-timeline-item-conflict"] .mq-status--danger').text()).toBe('事实冲突')

    // 3. 一键补入后，立即再次进入“待复检”而不是沿用旧红/绿状态
    await card.get('[data-event-key="evt-blood-missing"] [data-testid="event-append-course-btn"]').trigger('click')
    expect(card.find('[data-testid="event-timeline-stale-badge"]').exists()).toBe(true)
    expect(card.find('.mq-status--success').exists()).toBe(false)

    // 4. 再次自检全绿后，再编辑诊疗经过（自检后编辑）绝不回退初稿绿态，立即转为“待复检”
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [],
      tasks: {},
      check_id: 'c-after-edit-2',
      event_timeline: [
        {
          event_key: 'evt-surg-covered', event: '手术', day: 3, date: '2026-03-03', time: '2026-03-03 10:00',
          title: '手术记录', document_id: 'doc-surg-covered', document_type: 'surgery_record',
          quote: '手术名称：合成手术。', status: 'covered', note: '已覆盖',
        },
        {
          event_key: 'evt-blood-missing', event: '输血', day: 4, date: '2026-03-04', time: '2026-03-04 14:00',
          title: '输血记录', document_id: 'doc-blood-missing', document_type: 'bloodtrans_record',
          quote: '输注悬浮红细胞2U', status: 'covered', note: '已覆盖',
        },
      ],
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(card.findAll('[data-testid="event-timeline-item-covered"]')).toHaveLength(2)

    await courseInput.setValue('再次删改诊疗经过。')
    expect(card.get('[data-testid="event-timeline-stale-badge"]').text()).toContain('待复检')
    expect(card.find('.mq-status--success').exists()).toBe(false)
    wrapper.unmount()
  })

  it('二轮 P2：复检报遗漏后编辑医嘱或切换带药决定绝不回退初稿绿标，且医嘱全部拦截/部分放行展示警告徽章', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-r2-p2', blockers: [], warnings: [],
      generation: {
        model: 'qwen3.8-flash', selected: 0, rewritten: 0, rejected: 1,
        local_sections: ['出院带药'], elapsed_ms: 800, pipeline: 'flash_c', advice_blocked: true,
      },
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true,
          candidate_count: 1,
          reason: '模型生成医嘱与原文存在时间不一致，已拦截全部未核验条目',
          candidates: [
            {
              document_id: 'doc-round-1', document_type: 'senior_course_record',
              title: '查房记录', time: '2026-03-06 10:00', quote: '出院后1周门诊复查。', event: '',
            },
          ],
          verified_items: [],
          unverified_items: [
            { text: '出院后3个月复查', status: 'time_conflict', reason: '出院医嘱时间（3个月）与末期病程候选（1周）不一致' },
          ],
        },
        event_timeline: [
          {
            event_key: 'evt-surg-1', event: '手术', day: 3, date: '2026-03-03', time: '2026-03-03 10:00',
            title: '手术记录', document_id: 'doc-surg-1', document_type: 'surgery_record',
            quote: '手术名称：合成手术。', status: 'covered', note: '已覆盖',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '住院第3天行合成手术。', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 1. 有候选但模型医嘱全部被拦截时，侧栏徽章必须为警告色且显示“全部拦截”，不得显示绿色“已准入”
    const adviceBadge = wrapper.get('[data-testid="advice-admission-badge"]')
    expect(adviceBadge.classes()).toContain('mq-status--warning')
    expect(adviceBadge.classes()).not.toContain('mq-status--success')
    expect(adviceBadge.text()).toContain('全部拦截')
    expect(wrapper.get('[data-section="advice"] [data-testid="advice-blocked-badge"]').text()).toContain('全部拦截')

    // 2. 删除手术 -> 自检报遗漏 -> 再编辑出院医嘱及切换带药决定 -> 必须继续保持遗漏态，绝不回退初稿绿色“已覆盖”
    await wrapper.get('[aria-label="诊疗经过"]').setValue('入院后对症支持治疗。')
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['诊疗经过未检出手术记录'],
      tasks: {},
      check_id: 'c-missing-1',
      event_timeline: [
        {
          event_key: 'evt-surg-1', event: '手术', day: 3, date: '2026-03-03', time: '2026-03-03 10:00',
          title: '手术记录', document_id: 'doc-surg-1', document_type: 'surgery_record',
          quote: '手术名称：合成手术。', status: 'missing', note: '诊疗经过未检出手术记录',
        },
      ],
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    const card = wrapper.get('[data-testid="event-timeline-card"]')
    expect(card.get('[data-testid="event-timeline-item-missing"] .mq-status--danger').text()).toBe('疑似遗漏')

    // 编辑其他栏（出院医嘱）与切换带药决定后，不应回退初稿的绿色“已覆盖”
    await wrapper.get('[aria-label="出院医嘱"]').setValue('出院后1周门诊复查。')
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    expect(card.find('[data-testid="event-timeline-item-covered"]').exists()).toBe(false)
    expect(card.get('[data-testid="event-timeline-item-missing"] .mq-status--danger').text()).toBe('疑似遗漏')
    wrapper.unmount()

    // 3. 部分放行 + 部分拦截场景：侧栏徽章显示警告色及放行/拦截计数
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-r2-partial', blockers: [], warnings: [],
      generation: {
        model: 'qwen3.8-flash', selected: 0, rewritten: 0, rejected: 1,
        local_sections: ['出院带药'], elapsed_ms: 800, pipeline: 'flash_c', advice_blocked: false,
      },
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true,
          candidate_count: 1,
          reason: '已核验放行 1 条，已拦截 1 条未证实指令',
          candidates: [
            {
              document_id: 'doc-round-1', document_type: 'senior_course_record',
              title: '查房记录', time: '2026-03-06 10:00', quote: '出院后1周门诊复查。', event: '',
            },
          ],
          verified_items: ['出院后1周门诊复查'],
          unverified_items: [
            { text: '立即停用所有药物', status: 'unsupported_action', reason: '出院医嘱含末期病程未证实的用药或停药指令' },
          ],
        },
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成诊疗经过', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '出院后1周门诊复查。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const partialWrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await partialWrapper.get('.empty button').trigger('click')
    await flushPromises()
    const partialBadge = partialWrapper.get('[data-testid="advice-admission-badge"]')
    expect(partialBadge.classes()).toContain('mq-status--warning')
    expect(partialBadge.text()).toContain('放行 1')
    expect(partialBadge.text()).toContain('拦截 1')
    partialWrapper.unmount()

    // 4. 四轮 P2：有医嘱候选但模型未成文（advice 为空）时，侧栏显示警告色“待补录”而非绿色“已准入”；
    // 且手动编辑诊疗经过进入待复检时隐藏一键补入按钮，仅保留定位原文
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-r4-p2', blockers: [], warnings: [],
      generation: {
        model: 'qwen3.8-flash', selected: 0, rewritten: 0, rejected: 0,
        local_sections: ['出院带药'], elapsed_ms: 500, pipeline: 'flash_c', advice_blocked: false,
      },
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true,
          candidate_count: 1,
          reason: '末期检出 1 条院外医嘱线索，模型未生成出院医嘱，请对照原句补录',
          candidates: [
            {
              document_id: 'doc-round-1', document_type: 'senior_course_record',
              title: '查房记录', time: '2026-03-06 10:00', quote: '出院后1周门诊复查。', event: '',
            },
          ],
          verified_items: [],
          unverified_items: [],
        },
        event_timeline: [
          {
            event_key: 'evt-surg-r4', event: '手术', day: 3, date: '2026-03-03', time: '2026-03-03 10:00',
            title: '手术记录', document_id: 'doc-surg-r4', document_type: 'surgery_record',
            quote: '手术名称：合成手术。', status: 'missing', note: '未检出手术记录',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '入院后对症治疗。', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const emptyAdviceWrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await emptyAdviceWrapper.get('.empty button').trigger('click')
    await flushPromises()
    const emptyBadge = emptyAdviceWrapper.get('[data-testid="advice-admission-badge"]')
    expect(emptyBadge.classes()).toContain('mq-status--warning')
    expect(emptyBadge.classes()).not.toContain('mq-status--success')
    expect(emptyBadge.text()).toContain('待补录')

    // 手动编辑诊疗经过后，待复检状态仅保留定位原文，禁用旧 missing 的一键补入按钮
    expect(emptyAdviceWrapper.find('[data-testid="event-append-course-btn"]').exists()).toBe(true)
    await emptyAdviceWrapper.get('[aria-label="诊疗经过"]').setValue('住院第3天已行合成手术。')
    expect(emptyAdviceWrapper.find('[data-testid="event-timeline-stale-badge"]').exists()).toBe(true)
    expect(emptyAdviceWrapper.find('[data-testid="event-append-course-btn"]').exists()).toBe(false)
    expect(emptyAdviceWrapper.find('[data-testid="event-locate-btn"]').exists()).toBe(true)
    emptyAdviceWrapper.unmount()
  })

  it('策略 A：改正文重置带药与自检时给出明确失效提示，底栏明确展示审核阻断原因', async () => {
    const wrapper = open(true)
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="footer-status-hint"]').text()).toContain('出院带药')

    // 确认带药并运行自检
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [], tasks: { t1: '核对出院意见', t2: '核对复查安排' }, check_id: 'c-ux',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="footer-block-reason"]').text()).toContain('2 项定向核对未确认')

    // 修改正文触发策略 A 全重置，并显式提示原因
    await wrapper.get('[aria-label="诊疗经过"]').setValue('合成治疗，人工微调。')
    expect(wrapper.get('[data-testid="edit-reset-notice"]').text()).toContain('已重置')
    expect(wrapper.get('[data-testid="footer-status-hint"]').text()).toContain('已重置')
    expect((wrapper.get('.review-item input[type=checkbox]').element as HTMLInputElement).checked).toBe(false)
    wrapper.unmount()
  })

  it('待处理优先折叠已覆盖事件，补入诊疗经过展示预览并支持单步撤销', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-ux-2', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        event_timeline: [
          {
            event_key: 'evt-cov', event: '手术', day: 2, date: '2026-11-03', time: '2026-11-03 14:00',
            title: '手术记录', document_id: 'doc-s', document_type: 'operation_record',
            quote: '腹腔镜胆囊切除术。', status: 'covered', note: '已覆盖',
          },
          {
            event_key: 'evt-miss', event: '病理', day: 5, date: '2026-11-06', time: '2026-11-06 16:00',
            title: '病理报告', document_id: 'doc-p', document_type: 'pathology_exam_report',
            quote: '急性化脓性胆囊炎。', status: 'missing', note: '未提及病理结论',
          },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '入院后手术顺利。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 已覆盖事件默认收起在 fold-block，未覆盖事件展现在顶部并附建议补入预览
    const coveredFold = wrapper.get('[data-testid="covered-events-fold"]')
    expect(coveredFold.attributes('open')).toBeUndefined()
    expect(coveredFold.findAll('[data-testid="event-timeline-item-covered"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="event-append-preview"]').text()).toContain('2026-11-06（住院第5天）病理，急性化脓性胆囊炎。')

    // 点击一键补入后显示撤销条，撤销后恢复原正文；再次补入并运行自检后撤销条自动清除
    await wrapper.get('[data-event-key="evt-miss"] [data-testid="event-append-course-btn"]').trigger('click')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toContain('急性化脓性胆囊炎')
    expect(wrapper.get('[data-testid="course-append-undo-bar"]').text()).toContain('病理')
    await wrapper.get('[data-testid="course-append-undo-btn"]').trigger('click')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe('入院后手术顺利。')
    expect(wrapper.find('[data-testid="course-append-undo-bar"]').exists()).toBe(false)

    await wrapper.get('[data-event-key="evt-miss"] [data-testid="event-append-course-btn"]').trigger('click')
    expect(wrapper.find('[data-testid="course-append-undo-bar"]').exists()).toBe(true)
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: {}, check_id: 'c-ux-2' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="course-append-undo-bar"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('P1-1/P1-2：定位下一项精准命中首个未确认任务与多专项事件，清零后隐藏入口且不回跳医嘱拦截', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-p1-locate', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
        advice_admission: {
          admitted: true, candidate_count: 2, reason: '拦截 1 条无依据建议',
          candidates: [{ document_id: 'doc-r', document_type: 'senior_course_record', title: '查房', time: '2026-11-08 08:30', quote: '1周复查。', event: '' }],
          verified_items: ['1周复查。'],
          unverified_items: [{ text: '口服头孢5天', status: 'blocked', reason: '无依据' }],
        },
        event_timeline: [
          { event_key: 'evt-1', event: '病理', day: 4, date: '2026-11-05', time: '2026-11-05 10:00', title: '病理', document_id: 'd1', document_type: 'pathology', quote: '病理1', status: 'missing', note: '漏病理' },
          { event_key: 'evt-2', event: '输血', day: 5, date: '2026-11-06', time: '2026-11-06 10:00', title: '输血', document_id: 'd2', document_type: 'transfusion', quote: '输血2', status: 'ambiguous', note: '待确认' },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '合成经过', locked: false, evidence: [] },
        { key: 'advice', title: '出院医嘱', text: '1周复查。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 自检前先核对带药，随后连续定位多个专项事件应分别命中 evt-1 与 evt-2
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
    expect(wrapper.get('[data-event-key="evt-1"]').classes()).toContain('is-located')
    await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
    expect(wrapper.get('[data-event-key="evt-2"]').classes()).toContain('is-located')

    // 运行自检产出 3 项定向任务，依次勾选并核验定位精准推进
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [], tasks: { t1: '核对病理', t2: '核对拦截医嘱', t3: '核对出院决定' }, check_id: 'c-loc',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
    expect(wrapper.get('[data-task-key="t1"]').classes()).toContain('is-located')

    await wrapper.get('[data-task-key="t1"] input[type=checkbox]').setValue(true)
    await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
    expect(wrapper.get('[data-task-key="t2"]').classes()).toContain('is-located')

    await wrapper.get('[data-task-key="t2"] input[type=checkbox]').setValue(true)
    await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
    expect(wrapper.get('[data-task-key="t3"]').classes()).toContain('is-located')

    // 全部定向任务确认后：待处理清零、定位入口彻底隐藏、不再回跳医嘱拦截
    await wrapper.get('[data-task-key="t3"] input[type=checkbox]').setValue(true)
    expect(wrapper.get('[data-testid="pending-summary-badge"]').text()).toContain('已清零')
    expect(wrapper.find('[data-testid="locate-next-pending-btn"]').exists()).toBe(false)
    expect(wrapper.findAll('.mq-segmented__item')[0].text().trim()).toBe('核对')
    expect(wrapper.get('[data-testid="footer-block-reason"]').text()).toContain('勾选左侧确认框')
    wrapper.unmount()
  })

  it('P1-3：区分系统已检出与医生已核对，无带药未填依据不得提前显示已确认', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-p1-3', blockers: [], warnings: [],
      verification: {
        prescription: 'empty', opinions: [], diagnoses: [], late_diagnosis: false,
        event_timeline: [
          { event_key: 'evt-c', event: '手术', day: 2, date: '2026-11-03', time: '2026-11-03 10:00', title: '手术', document_id: 'ds', document_type: 'surgery', quote: '手术顺利', status: 'covered', note: '已覆盖' },
        ],
      },
      fields: [
        { key: 'course', title: '诊疗经过', text: '住院第2天手术顺利。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '', locked: false, source: '', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 系统已覆盖不显示「已核对」，显示「系统已检出」
    const sysBadge = wrapper.get('[data-testid="covered-events-system-badge"]')
    expect(sysBadge.text()).toBe('系统已检出')
    expect(wrapper.get('[data-testid="covered-events-fold"] summary').text()).not.toContain('已核对')

    // 勾选无出院带药但未填依据时，仍为警告「待填依据」且底栏提示需填依据
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    const medBadge = wrapper.get('[data-testid="medication-status-badge"]')
    expect(medBadge.text()).toBe('待填依据')
    expect(medBadge.classes()).toContain('mq-status--warning')
    expect(wrapper.get('[data-testid="footer-status-hint"]').text()).toContain('核实依据')

    // 填写依据但尚未自检时：显示蓝色「已填写 · 待自检」，不得提前变绿
    await wrapper.get('[aria-label="无带药核实依据"]').setValue('待确认')
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).toBe('已填写 · 待自检')
    expect(wrapper.get('[data-testid="medication-status-badge"]').classes()).toContain('mq-status--info')
    expect(wrapper.get('[data-testid="medication-status-badge"]').classes()).not.toContain('mq-status--success')

    // 占位符「待确认」「详见病历」被后端自检拦截时，不得转绿并提示未通过自检
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: ['请先查证处方，确无带药时须明确选择并填写核实依据'], tasks: {}, check_id: 'c-placeholder',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).toBe('依据未通过自检')
    expect(wrapper.get('[data-testid="medication-status-badge"]').classes()).toContain('mq-status--warning')

    await wrapper.get('[aria-label="无带药核实依据"]').setValue('详见病历')
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).toBe('已填写 · 待自检')
    expect(wrapper.get('[data-testid="medication-status-badge"]').classes()).toContain('mq-status--info')

    // 填写有效依据并通过后端自检后，才显示绿色「已确认无带药」
    await wrapper.get('[aria-label="无带药核实依据"]').setValue('已核查出院病程及医嘱系统，确无带药')
    post.mockResolvedValueOnce({ data: { success: true, data: {
      issues: [], tasks: { approval: '核对出院决定' }, check_id: 'c-valid-none',
    } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).toBe('已确认无带药')
    expect(wrapper.get('[data-testid="medication-status-badge"]').classes()).toContain('mq-status--success')

    // 审核完成后清除自检票据，仍应保留当前稿的核验状态。
    await wrapper.get('.review-task input').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], output: { text: '已审核' } } } })
    await wrapper.get('footer input').setValue(true)
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('footer').text()).toContain('本稿已审核')
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).toBe('已确认无带药')
    await wrapper.get('[aria-label="诊疗经过"]').setValue('补充')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    expect(wrapper.get('[data-testid="medication-status-badge"]').text()).not.toBe('已确认无带药')
    wrapper.unmount()
  })

  it('P2：自检失败保留补入撤销能力、诊断对照随当前稿动态更新、待复检事件默认收敛', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-p2', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], late_diagnosis: false,
        diagnoses: [
          { title: '入院记录 · 初步诊断', document_id: 'd-adm', text: '急性胆囊炎', differs: false },
          { title: '首次病程 · 初步诊断', document_id: 'd-fc', text: '急性胆囊炎；低钾血症', differs: true },
        ],
        event_timeline: [
          { event_key: 'evt-p2', event: '病理', day: 5, date: '2026-11-06', time: '2026-11-06 16:00', title: '病理报告', document_id: 'd-p', document_type: 'pathology', quote: '化脓性胆囊炎。', status: 'missing', note: '漏病理' },
        ],
      },
      fields: [
        { key: 'admission_dx', title: '入院诊断', text: '急性胆囊炎', locked: false, evidence: [] },
        { key: 'course', title: '诊疗经过', text: '手术顺利。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 诊断对照展示当前稿基准，采用新来源后差异状态实时更新
    const diagFold = wrapper.get('[data-testid="diagnosis-compare-fold"]')
    expect(diagFold.get('[data-testid="diagnosis-compare-baseline"]').text()).toContain('急性胆囊炎')
    await diagFold.get('button').trigger('click')
    expect((wrapper.get('[aria-label="入院诊断"]').element as HTMLTextAreaElement).value).toBe('急性胆囊炎；低钾血症')
    expect(diagFold.get('[data-testid="diagnosis-compare-baseline"]').text()).toContain('低钾血症')

    // 补入事件后进入待复检且原事件默认折叠；自检请求失败时保留撤销条
    await wrapper.get('[data-event-key="evt-p2"] [data-testid="event-append-course-btn"]').trigger('click')
    const staleFold = wrapper.get('[data-testid="stale-events-fold"]')
    expect(staleFold.attributes('open')).toBeUndefined()
    expect(wrapper.find('[data-testid="course-append-undo-bar"]').exists()).toBe(true)

    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockRejectedValueOnce(new Error('网络超时'))
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="course-append-undo-bar"]').exists()).toBe(true)

    // 失败后仍可点击撤销恢复原诊疗经过
    await wrapper.get('[data-testid="course-append-undo-btn"]').trigger('click')
    expect((wrapper.get('[aria-label="诊疗经过"]').element as HTMLTextAreaElement).value).toBe('手术顺利。')
    wrapper.unmount()
  })

  it('P1-1：导航游标与高亮分离，阅读停顿超过 3 秒后再次点击仍定位第二条待办', async () => {
    vi.useFakeTimers()
    try {
      post.mockReset()
      post.mockResolvedValueOnce({ data: { success: true, data: {
        mode: 'replay', can_review: true, version: 'v-cursor-timer', blockers: [], warnings: [],
        verification: {
          prescription: 'available', opinions: [], diagnoses: [], late_diagnosis: false,
          event_timeline: [
            { event_key: 'evt-a', event: '病理', day: 4, date: '2026-11-05', time: '2026-11-05 10:00', title: '病理', document_id: 'da', document_type: 'pathology', quote: '病理A', status: 'missing', note: '漏病理' },
            { event_key: 'evt-b', event: '输血', day: 5, date: '2026-11-06', time: '2026-11-06 10:00', title: '输血', document_id: 'db', document_type: 'transfusion', quote: '输血B', status: 'ambiguous', note: '待确认' },
          ],
        },
        fields: [
          { key: 'course', title: '诊疗经过', text: '合成经过', locked: false, evidence: [] },
          { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
        ],
      } } })
      const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
      await wrapper.get('.empty button').trigger('click')
      await flushPromises()
      await wrapper.get('.review-item input[type=checkbox]').setValue(true)

      // 第一次点击定位 evt-a
      await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
      expect(wrapper.get('[data-event-key="evt-a"]').classes()).toContain('is-located')

      // 停顿 3.5 秒后高亮自动消失，但导航游标保持在 evt-a
      vi.advanceTimersByTime(3500)
      await flushPromises()
      expect(wrapper.get('[data-event-key="evt-a"]').classes()).not.toContain('is-located')

      // 再次点击应推进到 evt-b，绝不回到 evt-a
      await wrapper.get('[data-testid="locate-next-pending-btn"]').trigger('click')
      expect(wrapper.get('[data-event-key="evt-b"]').classes()).toContain('is-located')
      expect(wrapper.get('[data-event-key="evt-a"]').classes()).not.toContain('is-located')
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('P1-2：诊断对照未编辑时沿用后端权威判定，编辑后按后端 _terms 规则（换行/编号/NFKC）对齐并标待复检', async () => {
    post.mockReset()
    post.mockResolvedValueOnce({ data: { success: true, data: {
      mode: 'replay', can_review: true, version: 'v-diag-terms', blockers: [], warnings: [],
      verification: {
        prescription: 'available', opinions: [], late_diagnosis: false,
        diagnoses: [
          { title: '来源A（换行）', document_id: 'doc-a', text: '甲\n乙', differs: true },
          { title: '来源B（编号）', document_id: 'doc-b', text: '1.甲\n2.乙', differs: false },
          { title: '来源C（全角NFKC）', document_id: 'doc-c', text: '１．甲\n２、乙', differs: false },
        ],
      },
      fields: [
        { key: 'admission_dx', title: '入院诊断', text: '甲\n乙', locked: false, evidence: [] },
        { key: 'course', title: '诊疗经过', text: '手术顺利。', locked: false, evidence: [] },
        { key: 'medication', title: '出院带药', text: '合成药', locked: true, source: '有效处方', evidence: [] },
      ],
    } } })
    const wrapper = mount(DischargeRecordPanel, { props: { identity, documents }, global: { stubs: { Modal: true } } })
    await wrapper.get('.empty button').trigger('click')
    await flushPromises()

    // 未修改时严格沿用后端 candidate.differs（即使文本相同，后端标 differs=true 也不覆盖）
    expect(wrapper.get('[data-diagnosis-doc="doc-a"]').text()).toContain('与当前稿有差异')
    expect(wrapper.get('[data-testid="diagnosis-compare-status"]').text()).toBe('存在差异')

    // 改为单行「甲 乙」：与「甲\n乙」按行比较应判定有差异，且顶部标「已修改 · 待复检」
    await wrapper.get('[aria-label="入院诊断"]').setValue('甲 乙')
    expect(wrapper.get('[data-testid="diagnosis-compare-status"]').text()).toBe('已修改 · 待复检')
    expect(wrapper.get('[data-testid="diagnosis-recheck-note"]').text()).toContain('参考比对')
    expect(wrapper.get('[data-diagnosis-doc="doc-a"]').text()).toContain('与当前稿有差异（待复检）')

    // 改为「甲\n乙」不同编号形态：与「1.甲\n2.乙」和全角「１．甲\n２、乙」按 _terms(NFKC+去序号) 均应判定一致
    await wrapper.get('[aria-label="入院诊断"]').setValue('1、甲\n2.乙')
    expect(wrapper.get('[data-diagnosis-doc="doc-a"]').text()).toContain('与当前稿一致（待复检）')
    expect(wrapper.get('[data-diagnosis-doc="doc-b"]').text()).toContain('与当前稿一致（待复检）')
    expect(wrapper.get('[data-diagnosis-doc="doc-c"]').text()).toContain('与当前稿一致（待复检）')

    // 运行自检成功后去除待复检标签
    await wrapper.get('.review-item input[type=checkbox]').setValue(true)
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], tasks: {}, check_id: 'c-diag' } } })
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="diagnosis-compare-status"]').text()).toBe('均与当前稿一致')

    // 审核完成后清除自检票据，仍应保留当前稿的核验状态。
    post.mockResolvedValueOnce({ data: { success: true, data: { issues: [], output: { text: '已审核' } } } })
    await wrapper.get('footer input').setValue(true)
    await wrapper.get('footer button').trigger('click')
    await flushPromises()
    expect(wrapper.get('footer').text()).toContain('本稿已审核')
    expect(wrapper.get('[data-testid="diagnosis-compare-status"]').text()).toBe('均与当前稿一致')
    await wrapper.get('[aria-label="诊疗经过"]').setValue('补充')
    expect(wrapper.get('footer button').text()).toContain('运行自检')
    expect(wrapper.get('[data-testid="diagnosis-compare-status"]').text()).not.toBe('均与当前稿一致')
    wrapper.unmount()
  })
})
