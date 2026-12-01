/* eslint-disable vue/one-component-per-file */
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, reactive } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import QcReferenceCatalogsView from '@/views/workstation-v4/qc-reference-catalogs/QcReferenceCatalogsView.vue'

const hoisted = vi.hoisted(() => ({
  fetchSummaries: vi.fn(),
  fetchItems: vi.fn(),
  upsertItem: vi.fn(),
  updateStatus: vi.fn(),
  importCsv: vi.fn(),
  resetCatalog: vi.fn(),
  downloadTemplate: vi.fn(),
  routerReplace: vi.fn(),
  message: { success: vi.fn(), error: vi.fn() },
}))

const reactiveRoute = reactive<{ query: Record<string, unknown> }>({ query: {} })

vi.mock('vue-router', () => ({
  useRouter: () => ({ replace: hoisted.routerReplace }),
  useRoute: () => reactiveRoute,
}))

vi.mock('ant-design-vue', () => ({ message: hoisted.message }))

vi.mock('@/services/qcReferenceCatalogService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/qcReferenceCatalogService')>()
  return {
    ...actual,
    fetchReferenceCatalogSummaries: hoisted.fetchSummaries,
    fetchReferenceCatalogItems: hoisted.fetchItems,
    upsertReferenceCatalogItem: hoisted.upsertItem,
    updateReferenceCatalogItemStatus: hoisted.updateStatus,
    importReferenceCatalogCsv: hoisted.importCsv,
    resetReferenceCatalog: hoisted.resetCatalog,
    downloadReferenceCatalogTemplate: hoisted.downloadTemplate,
  }
})

const passthroughStub = defineComponent({
  inheritAttrs: false,
  setup(_, { attrs, slots }) {
    return () => h('div', attrs, slots.default?.())
  },
})

const AButtonStub = defineComponent({
  inheritAttrs: false,
  setup(_, { attrs, slots }) {
    return () => h('button', { type: 'button', ...attrs }, slots.default?.())
  },
})

const AInputStub = defineComponent({
  props: { value: { type: String, default: '' } },
  emits: ['update:value', 'pressEnter'],
  setup(props, { attrs, emit }) {
    return () =>
      h('input', {
        ...attrs,
        value: props.value,
        onInput: (e: Event) => emit('update:value', (e.target as HTMLInputElement).value),
      })
  },
})

const AModalStub = defineComponent({
  props: { open: { type: Boolean, default: false }, title: { type: String, default: '' } },
  emits: ['update:open', 'ok'],
  setup(props, { slots, emit }) {
    return () =>
      props.open
        ? h('div', { class: 'modal-stub', 'data-title': props.title }, [
            slots.default?.(),
            h(
              'button',
              { type: 'button', class: 'modal-ok-btn', onClick: () => emit('ok') },
              '确认',
            ),
          ])
        : null
  },
})

const ATableStub = defineComponent({
  name: 'ATableStub',
  props: {
    columns: { type: Array, default: () => [] },
    dataSource: { type: Array, default: () => [] },
  },
  setup(props, { slots }) {
    return () =>
      h(
        'div',
        { class: 'table-stub' },
        (props.dataSource as Array<Record<string, unknown>>).map((record) =>
          h(
            'div',
            { class: 'table-row-stub', 'data-key': String(record.key || '') },
            (props.columns as Array<{ key: string }>).map((column) =>
              slots.bodyCell ? slots.bodyCell({ column, record }) : null,
            ),
          ),
        ),
      )
  },
})

function makeOverview(overrides: Record<string, unknown> = {}) {
  return {
    institute_id: 'HOSP-A',
    can_edit: true,
    can_edit_role: true,
    is_global_admin: false,
    available_institutes: ['HOSP-A'],
    catalogs: [
      {
        key: 'surgery_procedure',
        title: '手术分级目录',
        short_title: '手术分级',
        description: '手术与操作分级',
        affected_rules: ['LX0609-04-01-03'],
        policy: '院区覆盖优先于国家目录',
        baseline_version: 'luxian-surgery-2025-v1',
        revision: 2,
        version_hash: 'abcdef1234567890',
        short_hash: 'abcdef123456',
        updated_at: '2026-11-29T10:00:00Z',
        updated_by_name: '质控主管',
        change_reason: '院内调整',
        summary: {
          total: 100,
          active: 99,
          baseline: 97,
          overridden: 1,
          custom: 1,
          disabled: 1,
          surgery: 80,
          operation: 19,
          level_four_surgery: 25,
        },
        override_count: 3,
      },
      {
        key: 'special_antimicrobial',
        title: '特殊使用级抗菌药物',
        short_title: '特殊抗菌药',
        description: '特殊级抗菌药物目录',
        affected_rules: ['LX0609-05-01-06'],
        policy: '按通用名和别名匹配',
        baseline_version: 'v1',
        revision: 0,
        version_hash: '111111222222',
        short_hash: '111111222222',
        updated_at: null,
        updated_by_name: '',
        change_reason: '',
        summary: {
          total: 30,
          active: 30,
          baseline: 30,
          overridden: 0,
          custom: 0,
          disabled: 0,
          surgery: 0,
          operation: 0,
          level_four_surgery: 0,
        },
        override_count: 0,
      },
      {
        key: 'key_antimicrobial',
        title: '重点抗菌药物',
        short_title: '重点抗菌药',
        description: '病原学送检目录',
        affected_rules: ['LX0609-05-01-04'],
        policy: '开具重点抗菌药前需送检',
        baseline_version: 'v1',
        revision: 0,
        version_hash: '333333444444',
        short_hash: '333333444444',
        updated_at: null,
        updated_by_name: '',
        change_reason: '',
        summary: {
          total: 25,
          active: 25,
          baseline: 25,
          overridden: 0,
          custom: 0,
          disabled: 0,
          surgery: 0,
          operation: 0,
          level_four_surgery: 0,
        },
        override_count: 0,
      },
      {
        key: 'invasive_procedure',
        title: '有创操作目录',
        short_title: '有创操作',
        description: '有创操作记录目录',
        affected_rules: ['LX0609-10-03-01'],
        policy: '有创操作需补齐记录',
        baseline_version: 'v1',
        revision: 0,
        version_hash: '555555666666',
        short_hash: '555555666666',
        updated_at: null,
        updated_by_name: '',
        change_reason: '',
        summary: {
          total: 10,
          active: 10,
          baseline: 10,
          overridden: 0,
          custom: 0,
          disabled: 0,
          surgery: 0,
          operation: 0,
          level_four_surgery: 0,
        },
        override_count: 0,
      },
    ],
    ...overrides,
  }
}

function makeItemsPage(overrides: Record<string, unknown> = {}) {
  return {
    catalog_key: 'surgery_procedure',
    title: '手术分级目录',
    description: '手术与操作分级',
    policy: '院区覆盖优先于国家目录',
    affected_rules: ['LX0609-04-01-03'],
    baseline_version: 'luxian-surgery-2025-v1',
    institute_id: 'HOSP-A',
    revision: 2,
    version_hash: 'abcdef1234567890',
    short_hash: 'abcdef123456',
    updated_at: '2026-11-29T10:00:00Z',
    updated_by_name: '质控主管',
    change_reason: '院内调整',
    can_edit: true,
    is_global_admin: false,
    summary: {
      total: 100,
      active: 99,
      baseline: 97,
      overridden: 1,
      custom: 1,
      disabled: 1,
      surgery: 80,
      operation: 19,
      level_four_surgery: 25,
    },
    filter_options: {
      categories: ['手术', '治疗性操作'],
      levels: ['四级', '三级', '二级', '一级'],
      sources: [{ value: 'modified', label: '仅本院变更' }],
    },
    items: [
      {
        key: '01.2408',
        code: '01.2408',
        name: '颅内血肿清除术',
        category: '手术',
        effective_level: '四级',
        override_status: 'baseline',
        is_baseline: true,
        active: true,
      },
    ],
    total: 1,
    page: 1,
    page_size: 20,
    total_pages: 1,
    ...overrides,
  }
}

function mountView() {
  return mount(QcReferenceCatalogsView, {
    global: {
      stubs: {
        ATable: ATableStub,
        'a-table': ATableStub,
        AButton: AButtonStub,
        'a-button': AButtonStub,
        AInput: AInputStub,
        'a-input': AInputStub,
        ATextarea: AInputStub,
        'a-textarea': AInputStub,
        ASelect: passthroughStub,
        'a-select': passthroughStub,
        ASelectOption: passthroughStub,
        'a-select-option': passthroughStub,
        AModal: AModalStub,
        'a-modal': AModalStub,
        ARadioGroup: passthroughStub,
        'a-radio-group': passthroughStub,
        ARadio: passthroughStub,
        'a-radio': passthroughStub,
        AEmpty: passthroughStub,
        'a-empty': passthroughStub,
      },
    },
  })
}

describe('QcReferenceCatalogsView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    reactiveRoute.query = {}
    hoisted.fetchSummaries.mockResolvedValue(makeOverview())
    hoisted.fetchItems.mockResolvedValue(makeItemsPage())
    hoisted.upsertItem.mockResolvedValue({ revision: 3 })
    hoisted.updateStatus.mockResolvedValue({ revision: 3 })
    hoisted.importCsv.mockResolvedValue({ revision: 3, imported_rows: 1, added: 1, updated: 0, disabled: 0 })
    hoisted.resetCatalog.mockResolvedValue({ revision: 3, cleared_overrides: 3 })
  })

  it('渲染 4 个目录 Tab、无嵌套 <main>，切换 Tab 正确请求对应目录并透传 AbortSignal', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('main').exists()).toBe(false)
    expect(wrapper.find('[data-testid="catalog-tab-surgery_procedure"]').text()).toContain('3 项变更')
    expect(wrapper.find('[data-testid="catalog-tab-special_antimicrobial"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="catalog-tab-key_antimicrobial"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="catalog-tab-invasive_procedure"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="catalog-version"]').text()).toBe('v2 · abcdef123456')

    const initialSignal = hoisted.fetchItems.mock.calls[0][2].signal as AbortSignal
    expect(initialSignal).toBeInstanceOf(AbortSignal)
    expect(hoisted.fetchItems.mock.calls[0][2].skipErrorToast).toBe(true)

    hoisted.fetchItems.mockResolvedValueOnce(
      makeItemsPage({
        catalog_key: 'special_antimicrobial',
        title: '特殊使用级抗菌药物',
        revision: 0,
        short_hash: '111111222222',
      }),
    )
    await wrapper.get('[data-testid="catalog-tab-special_antimicrobial"]').trigger('click')
    await flushPromises()

    expect(hoisted.fetchItems).toHaveBeenLastCalledWith(
      'special_antimicrobial',
      expect.objectContaining({ page: 1, pageSize: 20 }),
      expect.objectContaining({ signal: expect.any(AbortSignal), skipErrorToast: true }),
    )
    expect(hoisted.routerReplace).toHaveBeenCalledWith({
      query: expect.objectContaining({ catalog: 'special_antimicrobial' }),
    })

    const lastSignal = hoisted.fetchItems.mock.calls.at(-1)?.[2].signal as AbortSignal
    wrapper.unmount()
    expect(lastSignal.aborted).toBe(true)
  })

  it('只读角色隐藏新增、CSV 导入、恢复默认与行内操作按钮', async () => {
    hoisted.fetchSummaries.mockResolvedValueOnce(makeOverview({ can_edit: false, can_edit_role: false }))
    hoisted.fetchItems.mockResolvedValueOnce(makeItemsPage({ can_edit: false }))

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="catalog-add-item"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="catalog-open-import"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="catalog-open-reset"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="catalog-edit-01.2408"]').exists()).toBe(false)
  })

  it('新增条目携带 expected_revision，遇到 409 并发冲突展示刷新提示', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-testid="catalog-add-item"]').trigger('click')
    await wrapper.get('[data-testid="catalog-form-code"]').setValue('HOSP-001')
    await wrapper.get('[data-testid="catalog-form-name"]').setValue('本院定制四级手术')

    hoisted.upsertItem.mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          error: {
            code: 'catalog_revision_conflict',
            message: '目录已被他人更新，请刷新后重试',
            current_revision: 5,
          },
        },
      },
    })

    await wrapper.get('.modal-ok-btn').trigger('click')
    await flushPromises()

    expect(hoisted.upsertItem).toHaveBeenCalledWith(
      'surgery_procedure',
      expect.objectContaining({
        institute_id: 'HOSP-A',
        code: 'HOSP-001',
        name: '本院定制四级手术',
        expected_revision: 2,
      }),
    )
    expect(wrapper.get('[data-testid="catalog-edit-error"]').text()).toContain('目录已被他人更新')
    expect(wrapper.get('[data-testid="catalog-edit-error"]').text()).toContain('刷新最新版本')
  })

  it('全局管理员未选院区时展示内置基线预览提示并隐藏写操作', async () => {
    hoisted.fetchSummaries.mockResolvedValueOnce(
      makeOverview({
        institute_id: '',
        can_edit: false,
        can_edit_role: true,
        is_global_admin: true,
        available_institutes: ['HOSP-A', 'HOSP-B'],
      }),
    )
    hoisted.fetchItems.mockResolvedValueOnce(
      makeItemsPage({ institute_id: '', can_edit: false, is_global_admin: true }),
    )

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="catalog-baseline-preview-banner"]').text()).toContain(
      '内置基线只读预览',
    )
    expect(wrapper.find('[data-testid="catalog-institute-select"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="catalog-add-item"]').exists()).toBe(false)
  })
})
