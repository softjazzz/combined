import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import {
  matchesWardRoster, useWardAssistantHub,
  type WardCaseRef, type WardRosterPatient, type WardRosterResponse,
} from '@/services/ward-assistant-service'
import { buildCaseRecordKey } from '../utils/caseRecordKey'
import WardTodoBoardPane from '../components/ai-clinical-doc/WardTodoBoardPane.vue'
import WardAssistantRosterPane from '../components/ai-clinical-doc/WardAssistantRosterPane.vue'

const first: WardRosterPatient = {
  institute_id: 'i', patient_id: 'p', visit_id: 'v1', bed_no: '12床', name: '甲', sex: '男', age: 50,
  department: '内科', diagnosis: '示例', admission_days: 2, post_op_days: 0,
  is_starred: false, is_priority: false, personal_memo: '', shift_handover_note: '',
  shift_included: false, shift_sort_order: 0, last_viewed_at: null, has_unread: true,
  new_critical_count: 1, new_report_count: 1, new_consultation_count: 0, late_sync_count: 0,
  latest_clinical_time: null, latest_sync_time: null, open_todo_count: 0,
}
const second: WardRosterPatient = {
  ...first, bed_no: '05床', name: '乙', patient_id: 'p2', visit_id: 'v2', new_report_count: 0,
  new_critical_count: 0, new_consultation_count: 1, post_op_days: null,
}
const available = { new_critical: true, new_report: true, new_consultation: true, post_op: true }
function key(p: WardCaseRef) {
  return buildCaseRecordKey(p.institute_id, p.patient_id, p.visit_id) || ''
}
function todo(target?: WardCaseRef) {
  return mount(WardTodoBoardPane, {
    props: {
      todos: [], counts: { open_all: 0, overdue: 0, today: 0, tomorrow: 0, done: 0 },
      patients: [first, second], loading: false, error: '', currentPatient: target,
    },
  })
}

describe('管床助手 · 患者上下文', () => {
  it('05床打开待办仍为05床，不能将已写内容换给12床', async () => {
    const w = todo(second)
    const select = w.get<HTMLSelectElement>('[data-testid="wa-todo-patient-select"]')
    expect(select.element.value).toBe(key(second))
    await w.get('[data-testid="wa-todo-content-input"]').setValue('跟进会诊')
    await select.setValue(key(first))
    expect(select.element.value).toBe(key(second))
    expect(w.get('[role="alert"]').text()).toContain('请先提交或清空')
    await w.get('form').trigger('submit')
    expect(w.emitted('create-todo')?.[0]?.[0]).toMatchObject({ visit_id: 'v2', patient_id: 'p2' })
    w.unmount()
  })

  it.each([undefined, { ...second, institute_id: 'other' }])('未指定或跨机构时不默认首位', (target) => {
    const w = todo(target)
    expect(w.get<HTMLSelectElement>('[data-testid="wa-todo-patient-select"]').element.value).toBe('')
    expect(w.get('[data-testid="wa-todo-add-btn"]').attributes('disabled')).toBeDefined()
    w.unmount()
  })

  it('筛选隐藏当前患者，回车确认唯一项，键盘上下换床，输入法选字不触发切换', async () => {
    const w = mount(WardAssistantRosterPane, {
      props: {
        patients: [first, second], selectedCaseKey: key(first), loading: false, error: '', sort: 'priority',
        signalStatus: 'ok', truncated: false, totalAuthorized: 2, cap: 200, metricAvailability: available,
        filter: 'all', searchQuery: '05',
      },
    })
    const input = w.get('input')
    await input.trigger('compositionstart')
    await input.trigger('keydown', { key: 'Enter' })
    expect(w.emitted('select')).toBeUndefined()
    await input.trigger('compositionend')
    await input.trigger('keydown', { key: 'Enter' })
    expect(w.emitted('select')?.[0]?.[0]).toEqual(second)
    await w.setProps({ searchQuery: '' })
    await w.get('[data-testid="wa-roster-row-v2"]').trigger('keydown', { key: 'ArrowUp' })
    expect(w.emitted('select')?.[1]?.[0]).toEqual(first)
    await w.get('[data-testid="wa-roster-star-v1"]').trigger('keydown', { key: 'Enter' })
    expect(w.emitted('select')).toHaveLength(2)
    w.unmount()
  })

  it('四卡与右侧共同筛选，跳转清除筛选，切床不自动标已看，刷新患者离开不改选首位', async () => {
    const response: WardRosterResponse = {
      scope_title: '', clinical_source_id: 'independent_cdm', window: 'since_last', window_start: null,
      window_end: null, last_viewed_at: null, data_updated_at: '', signal_status: 'ok',
      metric_availability: available, unavailable_sources: [], truncated: false, total_authorized: 2, cap: 200,
      patients: [{ ...second }, { ...first }],
      summary: {
        new_report_count: 1, new_consultation_count: 1, new_critical_count: 1,
        post_op_count: 1, total_inpatients: 2, starred_count: 0,
      },
    }
    const fetchWardRoster = vi.fn().mockResolvedValue(response)
    const markWardViewed = vi.fn().mockResolvedValue({ scope: 'case', last_viewed_at: '2026-01-01' })
    const hub = useWardAssistantHub({
      clinicalSourceReady: ref(true), isWorkspaceActive: ref(false), onToast: vi.fn(), caseKeyOf: key,
      api: { fetchWardRoster, markWardViewed },
    })
    await hub.loadRoster()
    expect(hub.selectedRosterPatient.value).toEqual(first)
    hub.rosterSearch.value = '05'
    expect(hub.selectedRosterPatient.value).toBeNull()
    hub.handleSelectRosterPatient(second)
    expect(hub.selectedRosterPatient.value).toEqual(second)
    expect(markWardViewed).not.toHaveBeenCalled()
    for (const card of hub.kpiCards.value) {
      hub.toggleKpiFilter(card)
      const matched = response.patients.filter(p => matchesWardRoster(p, '', hub.rosterFilter.value, 'ok', available))
      expect(matched).toEqual([card.key === 'consults' ? second : first])
      expect(hub.selectedRosterPatient.value).toEqual(card.key === 'consults' ? second : null)
    }
    hub.handleJumpToPatient(second)
    expect(hub.rosterFilter.value).toBe('all')
    expect(hub.selectedRosterPatient.value).toEqual(second)
    markWardViewed.mockRejectedValueOnce(new Error('timeout'))
    await hub.markSelectedViewed()
    expect(hub.selectedRosterPatient.value?.has_unread).toBe(true)
    await hub.markSelectedViewed()
    expect(hub.selectedRosterPatient.value?.has_unread).toBe(false)
    fetchWardRoster.mockResolvedValueOnce({ ...response, patients: [first] })
    await hub.loadRoster()
    expect(hub.selectedRosterPatient.value).toBeNull()
    hub.clearCaches()
    hub.activeTopTab.value = 'todo'
    await hub.loadRoster()
    expect(hub.selectedRosterPatient.value).toBeNull()
    hub.dispose()
  })
})
