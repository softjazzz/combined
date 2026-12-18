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
})
