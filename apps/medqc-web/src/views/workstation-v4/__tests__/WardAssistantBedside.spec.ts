import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import type { WardRosterPatient } from '@/services/ward-assistant-service'
import WardAssistantPatientWorkspace from '../components/ai-clinical-doc/WardAssistantPatientWorkspace.vue'

const patient: WardRosterPatient = {
  institute_id: 'demo', patient_id: 'A', visit_id: 'first', bed_no: '05床', name: '示例甲',
  sex: '女', age: 34, department: '示例科', diagnosis: '合成诊断', admission_days: 2,
  post_op_days: 0, new_critical_count: 1, new_report_count: 2, new_consultation_count: 0,
  is_starred: false, is_priority: true, personal_memo: '待核对新报告', shift_included: false,
  shift_sort_order: 0, shift_handover_note: '', last_viewed_at: null, has_unread: true,
  latest_clinical_time: null, latest_sync_time: null, late_sync_count: 0, open_todo_count: 1,
}

function mountBed() {
  return mount(WardAssistantPatientWorkspace, {
    props: {
      patient, activeTab: 'daily_note', windowKind: 'since_last', signalStatus: 'ok',
      metricAvailability: { new_report: true, new_critical: true, new_consultation: true, post_op: true },
    },
    global: {
      stubs: {
        WardRoundPanel: true, WardRoundTimelineCalendar: true,
        WardCaseDynamicsPane: { template: '<div>本床报告摘要</div>' },
        WardDailyNotePanel: { template: '<div data-testid="test-editor">起草今日病程</div>' },
      },
    },
  })
}

describe('单床工作区', () => {
  it('首屏展示本床动态和病程，切换患者不自动提炼查房要点或标记已看', async () => {
    const view = mountBed()
    const editor = view.get('[data-testid="test-editor"]').element
    expect(view.text()).toContain('本床报告摘要')
    expect(view.text()).toContain('术后当日')
    expect(view.text()).toContain('危急值 1')
    expect(view.find('[data-testid="wa-ptab-panel-brief"]').exists()).toBe(false)
    await view.setProps({ activeTab: 'dynamics' })
    await view.setProps({ activeTab: 'daily_note' })
    expect(view.get('[data-testid="test-editor"]').element).toBe(editor)

    const next = { ...patient, visit_id: 'second', personal_memo: '', bed_no: '12床' }
    await view.setProps({ patient: next })
    expect(view.find('[data-testid="wa-ptab-panel-brief"]').exists()).toBe(false)
    expect(view.get<HTMLInputElement>('[data-testid="wa-personal-memo-input"]').element.value).toBe('')
    expect(view.emitted('mark-viewed')).toBeUndefined()
    await view.get('[data-testid="wa-mark-case-viewed"]').trigger('click')
    await view.get('[data-testid="wa-workspace-todo"]').trigger('click')
    await view.get('[data-testid="wa-workspace-handover"]').trigger('click')
    expect(view.emitted('mark-viewed')).toHaveLength(1)
    expect(view.emitted('open-todo')).toEqual([[next]])
    expect(view.emitted('add-handover')).toEqual([[next]])
    view.unmount()
  })

  it('不允许缺少身份、回放中或已加入的患者误操作，未知来源不显示危急值数量', async () => {
    const view = mountBed()
    await view.setProps({ replayLocked: true })
    for (const id of ['wa-mark-case-viewed', 'wa-workspace-todo', 'wa-workspace-handover']) {
      expect(view.get(`[data-testid="${id}"]`).attributes('disabled')).toBeDefined()
    }
    await view.setProps({ replayLocked: false, signalStatus: 'unavailable',
      patient: { ...patient, has_unread: false, shift_included: true } })
    expect(view.find('[data-testid="wa-mark-case-viewed"]').exists()).toBe(false)
    expect(view.get('[data-testid="wa-workspace-handover"]').attributes('disabled')).toBeDefined()
    expect(view.text()).not.toContain('危急值 1')
    await view.setProps({ patient: { ...patient, visit_id: '' } })
    expect(view.find('[data-testid="wa-patient-workspace-empty"]').exists()).toBe(true)
    expect(view.find('[data-testid="test-editor"]').exists()).toBe(false)
    view.unmount()
  })
})
