import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useAuthStore } from '@/stores/auth'
import { generateWardDailyNote, prepareWardDailyNote, WardAssistantApiError, type WardRosterPatient } from '@/services/ward-assistant-service'
import WardDailyNotePanel from '../components/ai-clinical-doc/WardDailyNotePanel.vue'
import { provideWardNoteSession } from '../components/ai-clinical-doc/useWardNoteSession'

vi.mock('@/stores/auth', async () => {
  const { defineStore } = await import('pinia')
  return { useAuthStore: defineStore('auth', { state: () => ({ user: { id: '' } }) }) }
})

vi.mock('@/services/ward-assistant-service', async (original) => ({
  ...await original<typeof import('@/services/ward-assistant-service')>(),
  prepareWardDailyNote: vi.fn(),
  generateWardDailyNote: vi.fn(),
  getActiveWardClinicalSourceId: () => 'test-source',
}))

const testPatient: WardRosterPatient = {
  institute_id: 'IN', patient_id: 'P', visit_id: 'A', name: '合成患者', sex: '', age: 30,
  department: '', bed_no: '01', diagnosis: '', admission_days: 1, post_op_days: null,
  is_starred: false, is_priority: false, personal_memo: '', shift_handover_note: '',
  shift_included: false, shift_sort_order: 0, last_viewed_at: null, has_unread: false,
  new_report_count: 0, new_consultation_count: 0, new_critical_count: 0, late_sync_count: 0,
  latest_clinical_time: null, latest_sync_time: null, open_todo_count: 0,
}

async function mountSession() {
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  const actor = (id: string) => { pinia.state.value.auth.user = { id } }
  actor('first')
  expect(auth.user?.id).toBe('first')
  const patient = ref(testPatient)
  const visible = ref(true)
  const revision = ref(0)
  const date = ref('2026-12-28')
  vi.mocked(prepareWardDailyNote).mockImplementation(async (req) => ({
    case_ref: req, note_type: req.note_type, note_date: date.value, has_structured_vitals: false, draft: null,
    sources: [{ source_id: 'a', citation_index: 1, title: '测试', time: '', category: '', category_label: '', snippet: '测试', table: '' }],
    senior_round_availability: { found: false, physician_name: '', physician_title: '', record_time: '', excerpt: '' },
  }))
  const wrapper = mount(defineComponent({
    setup() {
      provideWardNoteSession(revision)
      return () => visible.value ? h(WardDailyNotePanel, {
        key: patient.value.visit_id, patient: patient.value, sourceRevision: revision.value,
      }) : null
    },
  }), { global: { plugins: [pinia] } })
  await flushPromises()
  const get = (id: string) => wrapper.get('[data-testid="' + id + '"]')
  const input = () => get('wa-doctor-supplement')
  const value = () => (input().element as HTMLTextAreaElement).value
  async function remount() {
    visible.value = false
    await flushPromises()
    visible.value = true
    await flushPromises()
  }
  return { wrapper, patient, actor, revision, date, get, input, value, remount }
}

describe('今日病程本页暂存', () => {
  it('同患者不同住院隔离，切床、顶栏切页后还原未提交的补充和取材选择', async () => {
    const { wrapper, patient, get, input, value, remount } = await mountSession()
    expect(get('wa-toggle-note-sources').attributes('aria-expanded')).toBe('false')
    await get('wa-toggle-note-sources').trigger('click')
    await get('wa-note-src-a').get('input').setValue(false)
    await input().setValue('仅属于住院 A')
    patient.value = { ...testPatient, visit_id: 'B' }
    await flushPromises()
    expect(value()).toBe('')
    await input().setValue('仅属于住院 B')
    patient.value = testPatient
    await flushPromises()
    expect(value()).toBe('仅属于住院 A')
    await remount()
    expect(value()).toBe('仅属于住院 A')
    expect(get('wa-toggle-note-sources').text()).toContain('0/1')
    wrapper.unmount()
  })

  it('上级查房与日常病程独立，切走时保存未填完的上级意见', async () => {
    const { wrapper, get, input, value } = await mountSession()
    await input().setValue('日常')
    await get('wa-note-type-senior').trigger('click')
    await flushPromises()
    expect(value()).toBe('')
    await get('wa-senior-opinion-input').setValue('尚在输入')
    await get('wa-note-type-daily').trigger('click')
    await flushPromises()
    expect(value()).toBe('日常')
    await get('wa-note-type-senior').trigger('click')
    await flushPromises()
    expect((get('wa-senior-opinion-input').element as HTMLInputElement).value).toBe('尚在输入')
    expect(get('wa-generate-note-btn').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('跨日重新准备材料时，旧日补充不带入新日期', async () => {
    const { wrapper, get, date, input, value } = await mountSession()
    await input().setValue('昨日查体')
    date.value = '2026-12-29'
    vi.mocked(generateWardDailyNote).mockRejectedValueOnce(
      new WardAssistantApiError('材料更新', 409, 'material_catalog_changed'),
    )
    await get('wa-generate-note-btn').trigger('click')
    await flushPromises()
    expect(value()).toBe('')
    wrapper.unmount()
  })

  it('隔日不套用，换账号和切源均立即清除，切回亦不恢复', async () => {
    const { wrapper, actor, revision, date, input, value, remount } = await mountSession()
    await input().setValue('昨天')
    date.value = '2026-12-29'
    await remount()
    expect(value()).toBe('')
    await input().setValue('旧源')
    revision.value++
    await flushPromises()
    expect(value()).toBe('')
    await input().setValue('旧账号')
    actor('second')
    await flushPromises()
    expect(value()).toBe('')
    actor('first')
    await flushPromises()
    expect(value()).toBe('')
    wrapper.unmount()
  })
})
