<template>
  <section
    class="wa-two"
    aria-label="我的管床待办"
    data-testid="wa-todo-board"
  >
    <div
      class="mq-card"
      style="padding: 20px"
    >
      <div style="margin-bottom: 14px">
        <h2 class="mq-card__title">
          我的管床待办
        </h2>
        <div class="wa-desc">
          个人待办跨设备同步，完成后请手动勾选。
        </div>
      </div>

      <!-- 新增待办条 -->
      <form
        class="wa-todo-add"
        @submit.prevent="submitNewTodo"
      >
        <select
          :value="selectedPatientKey"
          class="mq-input"
          style="width: 152px"
          aria-label="选择关联患者"
          data-testid="wa-todo-patient-select"
          @change="onPatientSelectChange"
        >
          <option
            value=""
            disabled
          >
            请选择关联患者…
          </option>
          <option
            v-for="p in patients"
            :key="patientKeyOf(p)"
            :value="patientKeyOf(p)"
          >
            {{ formatBedText(p.bed_no) }} {{ p.name }}
          </option>
        </select>

        <select
          v-model="newCategory"
          class="mq-input"
          style="width: 112px"
          aria-label="选择待办分类"
          data-testid="wa-todo-category-select"
        >
          <option
            v-for="cat in WARD_TODO_CATEGORIES"
            :key="cat"
            :value="cat"
          >
            {{ WARD_TODO_CATEGORY_LABELS[cat] }}
          </option>
        </select>

        <input
          v-model="newContent"
          :disabled="!selectedPatient"
          type="text"
          class="mq-input"
          style="flex: 1 1 200px"
          maxlength="500"
          placeholder="添加个人待办，如：明早复查电解质、15:00 与家属谈话…"
          aria-label="待办内容"
          data-testid="wa-todo-content-input"
          @input="patientResetNotice = ''"
        >

        <select
          v-model="newDuePreset"
          class="mq-input"
          style="width: 92px"
          aria-label="待办日期"
          data-testid="wa-todo-due-select"
        >
          <option value="today">
            今天
          </option>
          <option value="tomorrow">
            明天
          </option>
        </select>

        <button
          type="submit"
          class="mq-btn mq-btn--primary"
          :disabled="!selectedPatient || !newContent.trim() || submitting"
          data-testid="wa-todo-add-btn"
        >
          <MqIcon
            name="add"
            :size="14"
          />
          添加
        </button>
      </form>

      <div
        v-if="patientResetNotice"
        class="wa-banner wa-banner--warning"
        style="margin-bottom: 12px"
        role="alert"
        data-testid="wa-todo-reset-notice"
      >
        <MqIcon
          name="pending"
          :size="15"
        />
        <span class="wa-banner__msg">{{ patientResetNotice }}</span>
      </div>

      <div
        v-if="loading"
        class="wa-empty-box"
        role="status"
      >
        正在加载本人待办列表…
      </div>

      <div
        v-else-if="error"
        class="wa-banner wa-banner--danger"
        role="alert"
      >
        <span class="wa-banner__msg">{{ error }}</span>
        <button
          type="button"
          class="mq-btn wa-btn-xs"
          @click="$emit('refresh')"
        >
          重试
        </button>
      </div>

      <template v-else>
        <div
          v-for="group in visibleGroups"
          :key="group.key"
          class="wa-todo-group"
          :data-testid="`wa-todo-group-${group.key}`"
        >
          <div class="wa-todo-group__head">
            <span
              v-if="group.dotClass"
              class="wa-dot"
              :class="group.dotClass"
            />
            <span>{{ group.label }}</span>
            <span class="wa-desc wa-num">{{ group.openCount }} 项未完成</span>
          </div>

          <div class="mq-inset">
            <div
              v-for="item in group.items"
              :key="item.todo_id"
              class="wa-todo-row"
              :class="{ 'is-done': item.status === 'done' }"
              :data-testid="`wa-todo-item-${item.todo_id}`"
            >
              <input
                type="checkbox"
                :checked="item.status === 'done'"
                :aria-label="`标记待办完成：${item.content}`"
                :data-testid="`wa-todo-check-${item.todo_id}`"
                @change="$emit('toggle-done', item)"
              >

              <button
                type="button"
                class="mq-btn wa-btn-ghost wa-btn-xs mq-mono"
                style="padding: 0 4px"
                @click="jumpToItemPatient(item)"
              >
                {{ bedLabelFor(item) }}
              </button>

              <div style="min-width: 0">
                <div class="wa-todo-row__text">
                  {{ item.content }}
                </div>
                <div class="wa-desc">
                  {{ patientNameFor(item) }} · {{ sourceLabelFor(item.source_type) }} · {{ item.due_date }}
                </div>
              </div>

              <div class="wa-todo-row__actions">
                <span class="mq-status wa-status-plain">
                  {{ WARD_TODO_CATEGORY_LABELS[item.category] || item.category }}
                </span>
                <button
                  v-if="item.status !== 'done' && item.due_bucket !== 'tomorrow'"
                  type="button"
                  class="mq-btn wa-btn-xs"
                  :data-testid="`wa-todo-defer-${item.todo_id}`"
                  @click="$emit('defer-tomorrow', item)"
                >
                  延至明日
                </button>
                <button
                  v-if="item.source_type === 'manual'"
                  type="button"
                  class="mq-btn wa-btn-ghost wa-btn-xs"
                  :data-testid="`wa-todo-delete-${item.todo_id}`"
                  @click="$emit('delete-todo', item)"
                >
                  删除
                </button>
              </div>
            </div>
          </div>
        </div>

        <div
          v-if="!visibleGroups.length"
          class="mq-soft wa-empty-box"
          data-testid="wa-todo-empty"
        >
          当前暂无管床待办，可在上方快速添加或在「今日病程」中确认明日计划入待办。
        </div>

        <details
          v-if="doneItems.length"
          style="margin-top: 12px"
          data-testid="wa-todo-done-section"
        >
          <summary
            class="wa-desc"
            style="cursor: pointer; padding: 4px 2px"
          >
            查看已完成待办（{{ doneItems.length }} 项）
          </summary>
          <div
            class="mq-inset"
            style="margin-top: 8px"
          >
            <div
              v-for="item in doneItems"
              :key="item.todo_id"
              class="wa-todo-row is-done"
              :data-testid="`wa-todo-item-${item.todo_id}`"
            >
              <input
                type="checkbox"
                checked
                :aria-label="`取消完成：${item.content}`"
                :data-testid="`wa-todo-check-${item.todo_id}`"
                @change="$emit('toggle-done', item)"
              >
              <button
                type="button"
                class="mq-btn wa-btn-ghost wa-btn-xs mq-mono"
                style="padding: 0 4px"
                @click="jumpToItemPatient(item)"
              >
                {{ bedLabelFor(item) }}
              </button>
              <div style="min-width: 0">
                <div class="wa-todo-row__text">
                  {{ item.content }}
                </div>
                <div class="wa-desc">
                  {{ patientNameFor(item) }} · {{ sourceLabelFor(item.source_type) }}
                </div>
              </div>
              <span class="mq-status wa-status-plain">
                {{ WARD_TODO_CATEGORY_LABELS[item.category] || item.category }}
              </span>
            </div>
          </div>
        </details>
      </template>
    </div>

    <!-- 右侧一致口径统计面板 -->
    <aside
      class="mq-card"
      style="padding: 20px; display: flex; flex-direction: column; gap: 12px"
      aria-label="待办统计与原则"
      data-testid="wa-todo-stats-panel"
    >
      <h3 class="wa-sub-title">
        待办统计
      </h3>
      <div class="mq-soft wa-todo-stats">
        <div>
          <div
            class="wa-todo-stats__num wa-num"
            data-testid="wa-todo-count-open-all"
          >
            {{ counts.open_all }}
          </div>
          <div class="wa-desc">
            全部未完成
          </div>
        </div>
        <div>
          <div
            class="wa-todo-stats__num wa-num"
            data-testid="wa-todo-count-today-overdue"
          >
            {{ counts.overdue + counts.today }}
          </div>
          <div class="wa-desc">
            今日及逾期
          </div>
        </div>
        <div>
          <div
            class="wa-todo-stats__num wa-num"
            data-testid="wa-todo-count-tomorrow"
          >
            {{ counts.tomorrow }}
          </div>
          <div class="wa-desc">
            明日计划
          </div>
        </div>
      </div>

      <div
        class="mq-soft"
        style="padding: 12px 14px; font-size: 12.5px; line-height: 1.8; color: var(--mq-text-secondary)"
      >
        <div><strong>安全与防误判原则</strong></div>
        <div>· 绝不因检验报告回传或医嘱开立就自动打勾；</div>
        <div>· 昨日未结项自动滚入「已逾期」，可一键「延至明日」；</div>
        <div>· 点击左侧床号可直达该患者工作区核对原始病历。</div>
      </div>
    </aside>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import {
  WARD_TODO_CATEGORIES,
  WARD_TODO_CATEGORY_LABELS,
  type WardCaseRef,
  type WardRosterPatient,
  type WardTodoCategory,
  type WardTodoCounts,
  type WardTodoCreateInput,
  type WardTodoItem,
  type WardTodoSourceType,
} from '@/services/ward-assistant-service'

const props = defineProps<{
  todos: readonly WardTodoItem[]
  counts: WardTodoCounts
  patients: readonly WardRosterPatient[]
  currentPatient?: WardCaseRef | null
  loading: boolean
  error: string
  submitting?: boolean
  sourceRevision?: number
  clinicalSourceId?: string
}>()

const emit = defineEmits<{
  refresh: []
  'create-todo': [payload: WardTodoCreateInput & { clinical_source_id?: string }]
  'toggle-done': [todo: WardTodoItem]
  'defer-tomorrow': [todo: WardTodoItem]
  'delete-todo': [todo: WardTodoItem]
  'jump-patient': [caseRef: WardCaseRef]
}>()

const PATIENT_RESET_NOTICE_TEXT =
  '原选中患者已不在当前列表或已切换数据源，已清空未提交待办，请重新选择患者'

const selectedPatientKey = ref('')
const newCategory = ref<WardTodoCategory>('memo')
const newContent = ref('')
const newDuePreset = ref<'today' | 'tomorrow'>('today')
const patientResetNotice = ref('')
const requireExplicitReselect = ref(false)

function patientKeyOf(p: WardCaseRef): string {
  return buildCaseRecordKey(p.institute_id, p.patient_id, p.visit_id) || ''
}

const patientByKey = computed(() => {
  const map = new Map<string, WardRosterPatient>()
  for (const p of props.patients) {
    map.set(patientKeyOf(p), p)
  }
  return map
})

const selectedPatient = computed<WardRosterPatient | null>(() =>
  selectedPatientKey.value ? patientByKey.value.get(selectedPatientKey.value) ?? null : null,
)

function onPatientSelectChange(event: Event) {
  const select = event.target as HTMLSelectElement
  if (newContent.value.trim() && selectedPatient.value && selectedPatientKey.value !== select.value) {
    select.value = selectedPatientKey.value
    patientResetNotice.value = '请先提交或清空当前患者的待办内容，再切换患者。'
    return
  }
  if (!selectedPatient.value) newContent.value = ''
  selectedPatientKey.value = select.value
  if (selectedPatient.value) {
    requireExplicitReselect.value = false
    patientResetNotice.value = ''
  }
}

watch(
  [() => props.sourceRevision ?? 0, () => props.clinicalSourceId ?? ''],
  ([nextRev, nextSource], [prevRev, prevSource]) => {
    if (prevRev === undefined || (nextRev === prevRev && nextSource === prevSource)) return
    const hadDraft = Boolean(newContent.value.trim())
    const hadSelection = Boolean(selectedPatientKey.value)
    newContent.value = ''
    selectedPatientKey.value = ''
    requireExplicitReselect.value = true
    if (hadDraft || hadSelection) {
      patientResetNotice.value = PATIENT_RESET_NOTICE_TEXT
    }
  },
)

watch(
  () => props.patients,
  (list) => {
    const hadDraft = Boolean(newContent.value.trim())
    const hadSelection = Boolean(selectedPatientKey.value)
    if (hadSelection && !patientByKey.value.has(selectedPatientKey.value)) {
      selectedPatientKey.value = ''
      newContent.value = ''
      requireExplicitReselect.value = true
      patientResetNotice.value = PATIENT_RESET_NOTICE_TEXT
      return
    }
    if (!list.length) {
      selectedPatientKey.value = ''
      if (hadDraft) {
        newContent.value = ''
        requireExplicitReselect.value = true
        patientResetNotice.value = PATIENT_RESET_NOTICE_TEXT
      }
      return
    }
    // 仅接受当前住院的完整三键，患者未选中或不在授权名册时由医生明确选择。
    if (props.currentPatient && !hadSelection && !requireExplicitReselect.value && !hadDraft) {
      const key = patientKeyOf(props.currentPatient)
      if (key && patientByKey.value.has(key)) selectedPatientKey.value = key
    }
  },
  { immediate: true },
)

const visibleGroups = computed(() => {
  const defs: Array<{ key: 'overdue' | 'today' | 'tomorrow'; label: string; dotClass: string }> = [
    { key: 'overdue', label: '已逾期', dotClass: 'wa-dot--warning' },
    { key: 'today', label: '今天', dotClass: '' },
    { key: 'tomorrow', label: '明天及后续', dotClass: '' },
  ]
  return defs
    .map((def) => {
      const items = props.todos.filter(
        (t) => t.status !== 'done' && t.status !== 'archived' && t.due_bucket === def.key,
      )
      return {
        ...def,
        items,
        openCount: items.length,
      }
    })
    .filter((g) => g.items.length > 0)
})

const doneItems = computed(() => props.todos.filter((t) => t.status === 'done'))

function formatBedText(raw: string | null | undefined): string {
  const clean = String(raw || '').trim()
  if (!clean) return '未同步'
  return clean.endsWith('床') ? clean : `${clean}床`
}

function bedLabelFor(item: WardTodoItem): string {
  const raw = item.bed_no || patientByKey.value.get(patientKeyOf(item))?.bed_no || ''
  return formatBedText(raw)
}

function patientNameFor(item: WardTodoItem): string {
  return item.patient_name || patientByKey.value.get(patientKeyOf(item))?.name || item.visit_id
}

function sourceLabelFor(src: WardTodoSourceType): string {
  if (src === 'daily_note_plan') return '病程草稿 · 医生已确认'
  if (src === 'plan_tracking') return '昨日计划追踪'
  if (src === 'mdt_handoff') return 'MDT 接力跟进'
  return '手动添加'
}

function jumpToItemPatient(item: WardTodoItem) {
  emit('jump-patient', {
    institute_id: item.institute_id,
    patient_id: item.patient_id,
    visit_id: item.visit_id,
  })
}

function submitNewTodo() {
  const content = newContent.value.trim()
  const target = selectedPatient.value
  if (!content || !target || props.submitting) return
  emit('create-todo', {
    institute_id: target.institute_id,
    patient_id: target.patient_id,
    visit_id: target.visit_id,
    category: newCategory.value,
    source_type: 'manual',
    content,
    due_preset: newDuePreset.value,
    ...(props.clinicalSourceId ? { clinical_source_id: props.clinicalSourceId } : {}),
  })
  newContent.value = ''
}
</script>

<style scoped src="../../styles/ward-assistant.css"></style>
