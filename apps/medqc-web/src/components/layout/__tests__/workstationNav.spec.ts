import { describe, expect, it } from 'vitest'
import {
  WORKSTATION_NAV,
  filterVisibleNav,
  findActiveNav,
  resolveAuthorizedWorkstationPath,
  resolveBreadcrumb,
  resolveDefaultWorkstationPath,
  type NavRouteLike,
} from '../workstationNav'

function route(path: string, query: Record<string, string> = {}, title = ''): NavRouteLike {
  return { path, query, meta: title ? { title } : {} }
}

const B = '/workstation-v5'

describe('workstationNav 选中项', () => {
  it.each([
    [route(B), 'home'],
    [route(`${B}/qc-overview`), 'home'],
    [route(`${B}/ai-clinical-doc`), 'ai-clinical-doc'],
    [route(`${B}/ai-clinical-doc`, { tool: 'mdt', institute_id: 'H1', patient_id: 'P1', visit_id: 'V1' }), 'ai-clinical-doc'],
    [route(`${B}/worklist`), 'worklist'],
    [route(`${B}/qc-task`), 'worklist'],
    [route(`${B}/feedback`), 'feedback-worklist'],
    [route(`${B}/case-communications`), 'feedback-worklist'],
    [route(`${B}/messages`), 'message-center'],
    [route(`${B}/qc-result`), 'message-center'],
    [route(B, { record_id: 'r1' }), 'worklist'],
    [route(B, { task_id: 't1' }), 'worklist'],
    [route(B, { source: 'analytics', analytics_scope: 'final', analytics_rule_id: 'R1' }), 'worklist'],
    [route(B, { source: 'analytics' }), 'home'],
    [route(`${B}/worklist`, { stage: 'frontpage_generate' }), 'stage-frontpage-generate'],
    [route(B, { stage: 'frontpage_qc' }), 'stage-frontpage-qc'],
    [route(`${B}/frontpage-qc`), 'frontpage-qc-v2'],
    [route(`${B}/worklist`, { stage: 'settlement_qc' }), 'stage-settlement-qc'],
    [route(`${B}/rules`, { tab: 'semantic', ruleSetKey: 'luxian_0609_qc_v1' }), 'rules'],
    [route(`${B}/rules/custom-workspace`), 'custom-rules'],
    [route(`${B}/rules/validation`), 'rule-validation'],
    [route(`${B}/rules/validation/LX0609-06-01-01`), 'rule-validation'],
    [route(`${B}/customer-sample-validation/tasks`), 'customer-sample-validation'],
    [route(`${B}/customer-sample-validation/surgery-catalog`), 'surgery-catalog'],
    [route(`${B}/qc-reference-catalogs`), 'surgery-catalog'],
    [route(`${B}/drg/payment`), 'drg'],
    [route(`${B}/grouper`), 'drg'],
    [route(`${B}/data`), 'data'],
    [route(`${B}/discharge-styles`), 'discharge-styles'],
  ])('%o → %s', (r, key) => {
    expect(findActiveNav(WORKSTATION_NAV, r)?.item.key).toBe(key)
  })

  it('导航外页面不误选任何入口', () => {
    expect(findActiveNav(WORKSTATION_NAV, route(`${B}/tender-acceptance`))).toBeNull()
  })
})

describe('workstationNav 面包屑', () => {
  it('首页只显示首页', () => {
    expect(resolveBreadcrumb(WORKSTATION_NAV, route(B, {}, '工作台'))).toEqual(['首页'])
  })

  it('AI临床文书作为独立一级菜单无分组标题且面包屑为自身标题', () => {
    const group = WORKSTATION_NAV.find((item) => item.key === 'ai-clinical-doc')
    expect(group?.label).toBeUndefined()
    expect(group?.items.map((item) => item.key)).toEqual(['ai-clinical-doc'])
    expect(WORKSTATION_NAV.map((item) => item.key).indexOf('ai-clinical-doc')).toBe(
      WORKSTATION_NAV.map((item) => item.key).indexOf('home') + 1,
    )
    expect(resolveBreadcrumb(WORKSTATION_NAV, route(`${B}/ai-clinical-doc`, {}, 'AI临床文书'))).toEqual([
      'AI临床文书',
    ])
  })

  it('阶段页显示阶段名而不是病历池', () => {
    expect(
      resolveBreadcrumb(
        WORKSTATION_NAV,
        route(`${B}/worklist`, { stage: 'frontpage_generate' }, '病历池'),
      ),
    ).toEqual(['首页与结算清单', '生成首页'])
  })

  it('规则页带出当前 Tab，缺省为语义规则', () => {
    expect(resolveBreadcrumb(WORKSTATION_NAV, route(`${B}/rules`, { tab: 'semantic' }))).toEqual([
      '规则',
      '质控规则',
      '语义规则',
    ])
    expect(resolveBreadcrumb(WORKSTATION_NAV, route(`${B}/rules`))).toEqual([
      '规则',
      '质控规则',
      '语义规则',
    ])
  })

  it('DRG 子页带出子页名', () => {
    expect(resolveBreadcrumb(WORKSTATION_NAV, route(`${B}/grouper`, {}, '医保分组器'))).toEqual([
      '分析',
      'DRG/DIP 分析',
      '分组器',
    ])
  })

  it('入口下的子页面追加自身标题', () => {
    expect(
      resolveBreadcrumb(
        WORKSTATION_NAV,
        route(`${B}/customer-sample-validation/tasks`, {}, '质控记录'),
      ),
    ).toEqual(['质控作业', '客户样本验证', '质控记录'])
  })

  it('导航外页面退回路由标题', () => {
    expect(
      resolveBreadcrumb(WORKSTATION_NAV, route(`${B}/tender-acceptance`, {}, '投标验收看板')),
    ).toEqual(['投标验收看板'])
  })
})

describe('workstationNav 可见性', () => {
  const permissions: Record<string, string[]> = {
    [`${B}/ai-clinical-doc`]: [
      'admin',
      'qc_manager',
      'dept_qc',
      'dept_director',
      'doctor',
      'sync_admin',
      'super_admin',
    ],
    [`${B}/messages`]: ['admin', 'qc_manager', 'qc_staff', 'sync_admin', 'super_admin'],
    [`${B}/records/running`]: ['admin', 'qc_manager'],
    [`${B}/qc-reference-catalogs`]: ['admin', 'qc_manager', 'qc_staff', 'sync_admin', 'super_admin'],
    [`${B}/customer-sample-validation/surgery-catalog`]: ['admin', 'qc_manager', 'qc_staff', 'sync_admin', 'super_admin'],
    [`${B}/rules/validation`]: ['admin', 'qc_manager'],
    [`${B}/discharge-styles`]: ['admin', 'qc_manager', 'sync_admin', 'super_admin'],
  }
  const resolvePermission = (to: { path: string }) => permissions[to.path]

  const keys = (groups: ReturnType<typeof filterVisibleNav>) =>
    groups.flatMap((group) => group.items.map((item) => item.key))

  it('按路由 meta.permission 隐藏无权限入口', () => {
    const visible = keys(
      filterVisibleNav(WORKSTATION_NAV, {
        isDemoFeedbackAccount: false,
        userRoles: ['doctor'],
        resolvePermission,
      }),
    )
    expect(visible).not.toContain('records-running')
    expect(visible).not.toContain('message-center')
    expect(visible).not.toContain('surgery-catalog')
    expect(visible).not.toContain('rule-validation')
    expect(visible).not.toContain('discharge-styles')
    expect(visible).toContain('ai-clinical-doc')
    expect(visible).toContain('worklist')

    const coderVisible = keys(
      filterVisibleNav(WORKSTATION_NAV, {
        isDemoFeedbackAccount: false,
        userRoles: ['coder'],
        resolvePermission,
      }),
    )
    expect(coderVisible).not.toContain('ai-clinical-doc')
  })

  it('质控反馈记录只对演示反馈账号可见', () => {
    const base = { userRoles: ['admin'], resolvePermission }
    expect(
      keys(filterVisibleNav(WORKSTATION_NAV, { ...base, isDemoFeedbackAccount: false })),
    ).not.toContain('qc-feedback-demo')
    expect(
      keys(filterVisibleNav(WORKSTATION_NAV, { ...base, isDemoFeedbackAccount: true })),
    ).toContain('qc-feedback-demo')
  })

  it('原有入口一个不少（演示账号 + 管理员）', () => {
    const visible = keys(
      filterVisibleNav(WORKSTATION_NAV, {
        isDemoFeedbackAccount: true,
        userRoles: ['admin'],
        resolvePermission,
      }),
    )
    // 保留业务线全部入口，并接入独立一级菜单 AI临床文书、首页质控与出院科室写法配置入口。
    expect(visible).toHaveLength(29)
    expect(visible).toContain('ai-clinical-doc')
    expect(visible).toContain('feedback-worklist')
    expect(visible).toContain('frontpage-qc-v2')
    expect(visible).toContain('rule-validation')
    expect(visible).toContain('discharge-styles')
  })

  it('super_admin 可见全部非演示专属导航入口，且不误显演示反馈入口', () => {
    const visible = keys(
      filterVisibleNav(WORKSTATION_NAV, {
        isDemoFeedbackAccount: false,
        userRoles: ['super_admin'],
        resolvePermission,
      }),
    )
    expect(visible).toContain('stats')
    expect(visible).toContain('report-record-quality')
    expect(visible).toContain('records-running')
    expect(visible).toContain('rule-validation')
    expect(visible).not.toContain('qc-feedback-demo')
  })

  it('统一默认工作台着陆页解析覆盖 coder、qc_staff 与管理/医生角色', () => {
    expect(resolveDefaultWorkstationPath(['coder'])).toBe(`${B}/frontpage-qc`)
    expect(resolveDefaultWorkstationPath(['coder', 'doctor'])).toBe(B)
    expect(resolveDefaultWorkstationPath(['qc_staff'])).toBe(`${B}/feedback`)
    expect(resolveDefaultWorkstationPath(['dept_qc'])).toBe(B)
    expect(resolveDefaultWorkstationPath(['dept_director'])).toBe(B)
    expect(resolveDefaultWorkstationPath(['super_admin'])).toBe(B)
    expect(resolveDefaultWorkstationPath(['sync_admin'])).toBe(B)
    expect(resolveAuthorizedWorkstationPath(['nurse'])).toBeNull()
    expect(resolveDefaultWorkstationPath(['nurse'])).toBe(B)
  })

  it.each([
    [['dept_qc']],
    [['dept_director']],
    [['doctor', 'dept_qc']],
    [['doctor', 'dept_director']],
  ])('科室只读角色 %j 仅展示质控首页、病历池、运行病历质控、终末病历质控四个入口', (roles) => {
    const visible = filterVisibleNav(WORKSTATION_NAV, {
      isDemoFeedbackAccount: false,
      userRoles: roles,
      resolvePermission: () => undefined,
    })
    expect(keys(visible)).toEqual(['home', 'worklist', 'records-running', 'records-final'])
    expect(resolveAuthorizedWorkstationPath(roles)).toBe(B)
  })
})
