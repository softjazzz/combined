import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  fetchStyleProfiles: vi.fn(),
  saveDefaultStyleProfile: vi.fn(),
  upsertDepartmentStyleProfile: vi.fn(),
  deleteDepartmentStyleProfile: vi.fn(),
  extractStyleProfile: vi.fn(),
}))

const messageMocks = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
}))

vi.mock('@/services/discharge-style-profiles', () => apiMocks)
vi.mock('ant-design-vue', async () => {
  const actual = await vi.importActual<typeof import('ant-design-vue')>('ant-design-vue')
  return {
    ...actual,
    message: messageMocks,
  }
})

import DischargeStyleConfigView from '../DischargeStyleConfigView.vue'

function sampleCatalog() {
  return {
    revision: 2,
    updated_at: '2026-12-18T08:00:00Z',
    default_profile: {
      detail_level: 'standard' as const,
      sections: {
        entry: '全院默认入院写法',
        course: '全院默认经过写法',
        condition: '全院默认出院写法',
        advice: '全院默认医嘱写法',
      },
      focus_keywords: ['肌酐'],
      updated_at: '2026-12-18T08:00:00Z',
    },
    departments: {
      心血管内科: {
        profile_key: '心血管内科',
        display_name: '心血管内科',
        aliases: ['心内科'],
        enabled: true,
        detail_level: 'detailed' as const,
        sections: {
          entry: '心内入院起笔',
          course: '保留TIMI血流分级',
          condition: '写双下肢水肿',
          advice: '按编号列随访',
        },
        focus_keywords: ['肌钙蛋白', 'TIMI'],
        updated_at: '2026-12-18T08:00:00Z',
      },
    },
    builtin_default: {
      detail_level: 'standard' as const,
      sections: {
        entry: '内置入院',
        course: '内置经过',
        condition: '内置出院',
        advice: '内置医嘱',
      },
      focus_keywords: [],
    },
  }
}

describe('DischargeStyleConfigView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMocks.fetchStyleProfiles.mockResolvedValue(sampleCatalog())
  })

  it('加载全院默认与科室列表，并可切换科室查看字数与重点词', async () => {
    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    expect(apiMocks.fetchStyleProfiles).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('全院默认写法')
    expect(wrapper.text()).toContain('心血管内科')
    expect((wrapper.get('[data-testid="section-entry"]').element as HTMLTextAreaElement).value).toBe(
      '全院默认入院写法',
    )

    await wrapper.get('[data-testid="dept-item-心血管内科"]').trigger('click')
    expect((wrapper.get('[data-testid="section-course"]').element as HTMLTextAreaElement).value).toBe(
      '保留TIMI血流分级',
    )
    expect(wrapper.text()).toContain('肌钙蛋白')
    expect(wrapper.text()).toContain('TIMI')
    expect(wrapper.text()).toContain('/350')
  })

  it('支持新建科室保存并传递乐观锁版本号，失败时不丢当前表单内容', async () => {
    apiMocks.upsertDepartmentStyleProfile.mockRejectedValueOnce(
      new Error('配置版本已变更为 3，请刷新后重试'),
    )
    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    await wrapper.get('[data-testid="btn-add-dept"]').trigger('click')
    await wrapper.get('[data-testid="input-dept-name"]').setValue('脊柱外科')
    await wrapper.get('[data-testid="section-course"]').setValue('按术式与切口恢复组织。')
    await wrapper.get('[data-testid="btn-save"]').trigger('click')
    await flushPromises()

    expect(apiMocks.upsertDepartmentStyleProfile).toHaveBeenCalledWith(
      '脊柱外科',
      expect.objectContaining({
        display_name: '脊柱外科',
        expected_revision: 2,
        sections: expect.objectContaining({ course: '按术式与切口恢复组织。' }),
      }),
    )
    expect(messageMocks.error).toHaveBeenCalled()
    expect((wrapper.get('[data-testid="section-course"]').element as HTMLTextAreaElement).value).toBe(
      '按术式与切口恢复组织。',
    )
  })

  it('冷启动粘贴样稿提炼后回填表单并展示 warnings，不自动保存', async () => {
    apiMocks.extractStyleProfile.mockResolvedValue({
      draft: {
        detail_level: 'concise',
        sections: {
          entry: '提炼入院写法',
          course: '提炼经过写法',
          condition: '提炼出院写法',
          advice: '提炼医嘱写法',
        },
        focus_keywords: ['切口', '引流'],
      },
      warnings: ['出院医嘱含具体药量已清空'],
      model: 'qwen3.8-flash',
      example_count: 1,
    })

    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    await wrapper.get('[data-testid="dept-item-心血管内科"]').trigger('click')
    await wrapper.get('[data-testid="btn-open-extract"]').trigger('click')
    await wrapper.get('[data-testid="extract-sample-0"]').setValue('出院记录样稿正文内容')
    await wrapper.get('[data-testid="btn-run-extract"]').trigger('click')
    await flushPromises()

    expect(apiMocks.extractStyleProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        department_name: '心血管内科',
        examples: ['出院记录样稿正文内容'],
      }),
    )
    expect(apiMocks.upsertDepartmentStyleProfile).not.toHaveBeenCalled()
    expect((wrapper.get('[data-testid="section-entry"]').element as HTMLTextAreaElement).value).toBe(
      '提炼入院写法',
    )
    expect(wrapper.text()).toContain('出院医嘱含具体药量已清空')
    expect(wrapper.text()).toContain('切口')
  })

  it('新建重名科室不静默覆盖，含斜杠科室名生成无斜杠 key，批量重点词不被 20 字截断', async () => {
    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    // 1. 新建与现有科室重名时本地拦截，不静默覆盖
    await wrapper.get('[data-testid="btn-add-dept"]').trigger('click')
    await wrapper.get('[data-testid="input-dept-name"]').setValue('心血管内科')
    await wrapper.get('[data-testid="btn-save"]').trigger('click')
    await flushPromises()
    expect(apiMocks.upsertDepartmentStyleProfile).not.toHaveBeenCalled()
    expect(messageMocks.error).toHaveBeenCalled()

    // 2. 批量输入超过 20 字符的多词列表完整拆分为多个重点词
    const kwInput = wrapper.get('[data-testid="input-keyword"]')
    await kwInput.setValue('肌钙蛋白、NT-proBNP、冠脉造影、TIMI血流分级')
    await wrapper.get('[data-testid="btn-add-keyword"]').trigger('click')
    expect(wrapper.text()).toContain('肌钙蛋白')
    expect(wrapper.text()).toContain('NT-proBNP')
    expect(wrapper.text()).toContain('冠脉造影')
    expect(wrapper.text()).toContain('TIMI血流分级')

    // 3. 含斜杠科室名（如 骨/烧伤科）派生无斜杠 profile_key 但保留原 display_name
    apiMocks.upsertDepartmentStyleProfile.mockResolvedValueOnce({
      ...sampleCatalog(),
      revision: 3,
      departments: {
        ...sampleCatalog().departments,
        '骨-烧伤科': {
          profile_key: '骨-烧伤科',
          display_name: '骨/烧伤科',
          aliases: [],
          enabled: true,
          detail_level: 'standard',
          sections: { entry: '', course: '', condition: '', advice: '' },
          focus_keywords: ['肌钙蛋白', 'NT-proBNP', '冠脉造影', 'TIMI血流分级'],
          updated_at: '2026-12-18T08:05:00Z',
        },
      },
    })
    await wrapper.get('[data-testid="input-dept-name"]').setValue('骨/烧伤科')
    await wrapper.get('[data-testid="btn-save"]').trigger('click')
    await flushPromises()
    expect(apiMocks.upsertDepartmentStyleProfile).toHaveBeenCalledWith(
      '骨-烧伤科',
      expect.objectContaining({ display_name: '骨/烧伤科' }),
    )
  })

  it('提炼请求未完成时切换页面对象，迟到响应不会污染当前编辑表单', async () => {
    let resolveExtract!: (value: unknown) => void
    apiMocks.extractStyleProfile.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveExtract = resolve
        }),
    )

    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    await wrapper.get('[data-testid="dept-item-心血管内科"]').trigger('click')
    await wrapper.get('[data-testid="btn-open-extract"]').trigger('click')
    await wrapper.get('[data-testid="extract-sample-0"]').setValue('心内科优秀样稿')
    await wrapper.get('[data-testid="btn-run-extract"]').trigger('click')

    // 提炼进行中弹窗关闭按钮应禁用，且即使外部切换科室后迟到结果返回，也不能覆盖当前表单
    expect((wrapper.get('[data-testid="btn-close-extract"]').element as HTMLButtonElement).disabled).toBe(true)
    await wrapper.get('[data-testid="dept-item-default"]').trigger('click')
    resolveExtract({
      draft: {
        detail_level: 'concise',
        sections: { entry: '迟到内容', course: '迟到内容', condition: '', advice: '' },
        focus_keywords: ['迟到词'],
      },
      warnings: ['迟到告警'],
      model: 'qwen3.8-flash',
      example_count: 1,
    })
    await flushPromises()
    expect((wrapper.get('[data-testid="section-entry"]').element as HTMLTextAreaElement).value).toBe(
      '全院默认入院写法',
    )
    expect(wrapper.text()).not.toContain('迟到告警')
  })

  it('P1-3 已有科室提炼目标只读锁定，不允许错位保存到其他科室（Codex222 永久回归）', async () => {
    const cat = sampleCatalog()
    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    await wrapper.get('[data-testid="dept-item-心血管内科"]').trigger('click')
    await wrapper.get('[data-testid="btn-open-extract"]').trigger('click')
    const targetInput = wrapper.get('[data-testid="extract-dept-name"]')
      .element as HTMLInputElement
    expect(targetInput.disabled).toBe(true)
    expect(targetInput.readOnly).toBe(true)
    expect(targetInput.value).toBe('心血管内科')

    apiMocks.extractStyleProfile.mockResolvedValueOnce({
      draft: {
        detail_level: 'standard',
        sections: { entry: '', course: '保留心电图与冠脉造影要点。', condition: '', advice: '' },
        focus_keywords: ['冠脉造影'],
      },
      warnings: [],
      model: 'qwen3.8-flash',
      example_count: 1,
    })
    apiMocks.upsertDepartmentStyleProfile.mockResolvedValueOnce(cat)

    await wrapper.get('[data-testid="extract-sample-0"]').setValue('合成心内科脱敏样稿')
    await wrapper.get('[data-testid="btn-run-extract"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="btn-save"]').trigger('click')
    await flushPromises()

    const req = apiMocks.extractStyleProfile.mock.calls[0][0]
    const [savedKey, savedPayload] = apiMocks.upsertDepartmentStyleProfile.mock.calls[0]
    expect(req.department_name).toBe('心血管内科')
    expect(savedKey).toBe('心血管内科')
    expect(savedPayload.display_name).toBe('心血管内科')
  })

  it('P1-3 新建科室提炼目标与主表单名称共用权威状态，提炼与保存目标完全一致', async () => {
    const wrapper = mount(DischargeStyleConfigView)
    await flushPromises()

    await wrapper.get('[data-testid="btn-add-dept"]').trigger('click')
    await wrapper.get('[data-testid="btn-open-extract"]').trigger('click')
    const modalDeptInput = wrapper.get('[data-testid="extract-dept-name"]')
    expect((modalDeptInput.element as HTMLInputElement).disabled).toBe(false)
    await modalDeptInput.setValue('骨科')
    expect((wrapper.get('[data-testid="input-dept-name"]').element as HTMLInputElement).value).toBe(
      '骨科',
    )

    apiMocks.extractStyleProfile.mockResolvedValueOnce({
      draft: {
        detail_level: 'concise',
        sections: { entry: '', course: '按骨折部位和固定方式组织。', condition: '', advice: '' },
        focus_keywords: ['固定方式'],
      },
      warnings: [],
      model: 'qwen3.8-flash',
      example_count: 1,
    })
    apiMocks.upsertDepartmentStyleProfile.mockResolvedValueOnce({
      ...sampleCatalog(),
      revision: 3,
      departments: {
        ...sampleCatalog().departments,
        骨科: {
          profile_key: '骨科',
          display_name: '骨科',
          aliases: [],
          enabled: true,
          detail_level: 'concise',
          sections: { entry: '', course: '按骨折部位和固定方式组织。', condition: '', advice: '' },
          focus_keywords: ['固定方式'],
          updated_at: '2026-12-21T03:50:00Z',
        },
      },
    })

    await wrapper.get('[data-testid="extract-sample-0"]').setValue('合成骨科脱敏样稿')
    await wrapper.get('[data-testid="btn-run-extract"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="btn-save"]').trigger('click')
    await flushPromises()

    expect(apiMocks.extractStyleProfile).toHaveBeenCalledWith(
      expect.objectContaining({ department_name: '骨科' }),
    )
    expect(apiMocks.upsertDepartmentStyleProfile).toHaveBeenCalledWith(
      '骨科',
      expect.objectContaining({
        display_name: '骨科',
        sections: expect.objectContaining({ course: '按骨折部位和固定方式组织。' }),
      }),
    )
  })
})
