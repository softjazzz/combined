<template>
  <section
    class="wa-two"
    aria-label="三类临床工作清单"
    data-testid="wa-worklists-pane"
  >
    <div
      class="mq-card"
      style="padding: 20px; display: flex; flex-direction: column; gap: 14px"
    >
      <div class="wa-note-toolbar wa-no-print">
        <div
          class="mq-segmented"
          role="tablist"
          aria-label="工作清单类型"
        >
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeList === 'morning' }"
            :aria-selected="activeList === 'morning'"
            data-testid="wa-worklist-tab-morning"
            @click="activeList = 'morning'"
          >
            早查房清单
          </button>
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeList === 'sbar' }"
            :aria-selected="activeList === 'sbar'"
            data-testid="wa-worklist-tab-sbar"
            @click="activeList = 'sbar'"
          >
            值班交班清单 (SBAR)
          </button>
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeList === 'tomorrow' }"
            :aria-selected="activeList === 'tomorrow'"
            data-testid="wa-worklist-tab-tomorrow"
            @click="activeList = 'tomorrow'"
          >
            明日工作清单
          </button>
        </div>

        <div style="display: flex; gap: 8px">
          <button
            type="button"
            class="mq-btn wa-btn-sm"
            :disabled="copyDisabled"
            data-testid="wa-worklist-copy-btn"
            @click="copyCurrentPlainText"
          >
            <MqIcon
              name="copy"
              :size="14"
            />
            复制
          </button>
          <button
            type="button"
            class="mq-btn wa-btn-sm"
            :disabled="copyDisabled"
            data-testid="wa-worklist-print-btn"
            @click="printCurrentList"
          >
            <Printer :size="14" />
            打印
          </button>
        </div>
      </div>

      <div
        v-if="loading"
        class="wa-empty-box"
        role="status"
        data-testid="wa-worklist-loading"
      >
        正在汇总工作清单…
      </div>

      <div
        v-else-if="error"
        class="wa-banner wa-banner--danger"
        role="alert"
        data-testid="wa-worklist-error"
      >
        <span class="wa-banner__msg">{{ error }}</span>
        <button
          type="button"
          class="mq-btn wa-btn-xs"
          @click="loadActiveWorklist()"
        >
          重试
        </button>
      </div>

      <!-- 1. 早查房清单 -->
      <template v-else-if="activeList === 'morning' && morningData">
        <div
          v-if="morningData.blocked || morningData.signal_status === 'unavailable'"
          class="wa-banner wa-banner--danger"
          role="alert"
          data-testid="wa-morning-blocked-banner"
        >
          <MqIcon
            name="tech_error"
            :size="16"
          />
          <span>{{ morningData.blocked_reason || '暂时无法读取查房资料，请稍后重试。' }}</span>
        </div>
        <div
          v-else-if="morningData.signal_status === 'partial'"
          class="wa-banner wa-banner--warning"
          role="status"
          data-testid="wa-morning-partial-banner"
        >
          <MqIcon
            name="pending"
            :size="16"
          />
          <span>部分来源不可用（{{ morningData.unavailable_sources.join('、') || '部分临床资料' }}），请核对原始病历。</span>
        </div>

        <div
          class="wa-paper"
          data-testid="wa-morning-paper"
        >
          <template v-if="morningData.blocked || morningData.signal_status === 'unavailable'">
            <div class="wa-paper__head">
              <h3>早查房清单 · 数据暂不可用</h3>
            </div>
            <p
              class="wa-desc"
              style="margin-top: 8px"
            >
              当前无法确认患者有无新动态，请核对原始病历。
            </p>
          </template>
          <template v-else>
            <div class="wa-paper__head">
              <h3>{{ morningData.title || `早查房清单（${morningData.rows.length} 人）` }}</h3>
              <span class="wa-desc wa-num">{{ formatWardDateTime(morningData.generated_at) }}</span>
            </div>

            <table
              v-if="morningData.rows.length"
              class="mq-table"
              style="margin-top: 12px"
            >
              <thead>
                <tr>
                  <th style="width: 72px">
                    床号
                  </th>
                  <th style="width: 110px">
                    患者
                  </th>
                  <th>今日重点与个人备忘</th>
                  <th style="width: 84px">
                    待办
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in morningData.rows"
                  :key="caseKeyOf(row)"
                >
                  <td class="mq-mono">
                    {{ row.bed_no?.trim() || '未同步' }}
                  </td>
                  <td>
                    <button
                      type="button"
                      class="mq-btn wa-btn-ghost wa-btn-xs"
                      style="padding: 0; height: auto"
                      @click="jumpPatient(row)"
                    >
                      {{ row.name }}
                    </button>
                    <div class="wa-desc wa-num">
                      {{ row.admission_days !== null ? `D${row.admission_days}` : '在院' }}
                      <template v-if="morningData.metric_availability.post_op && row.post_op_days !== null">
                        · 术后D{{ row.post_op_days }}
                      </template>
                    </div>
                  </td>
                  <td>
                    <div
                      v-for="(line, lIdx) in row.focus_lines"
                      :key="lIdx"
                    >
                      <span
                        v-if="lIdx === 0 && row.has_critical"
                        class="wa-dot wa-dot--danger"
                        style="margin-right: 6px"
                      />
                      {{ line }}
                    </div>
                    <div
                      v-if="row.personal_memo"
                      class="wa-desc"
                    >
                      备忘：{{ row.personal_memo }}
                    </div>
                  </td>
                  <td class="wa-num">
                    {{ row.open_todo_count ? `${row.open_todo_count} 项` : '—' }}
                  </td>
                </tr>
              </tbody>
            </table>
            <div
              v-else
              class="wa-empty-box"
            >
              当前筛选条件下暂无符合条件的在院患者。
            </div>
          </template>
        </div>
      </template>

      <!-- 2. 值班交班清单 (SBAR) -->
      <template v-else-if="activeList === 'sbar' && sbarData">
        <div
          v-if="sbarData.truncated"
          class="wa-banner wa-banner--warning"
          role="status"
          data-testid="wa-sbar-truncated-banner"
        >
          <MqIcon
            name="pending"
            :size="16"
          />
          <span>在院患者共 {{ sbarData.total_authorized ?? sbarItems.length }} 人，显示前 {{ sbarData.cap ?? 200 }} 人及全部已选患者。</span>
        </div>

        <div
          v-if="sbarData.signal_status !== 'ok'"
          class="wa-banner"
          :class="sbarData.signal_status === 'unavailable' ? 'wa-banner--danger' : 'wa-banner--warning'"
        >
          <MqIcon
            name="pending"
            :size="16"
          />
          <span>
            {{
              sbarData.signal_status === 'unavailable'
                ? '暂时无法读取临床资料，请核对患者现状。'
                : `部分来源暂不可用（${sbarData.unavailable_sources.join('、')}），请结合床旁情况交班。`
            }}
          </span>
        </div>

        <div
          class="wa-paper"
          data-testid="wa-sbar-paper"
        >
          <div class="wa-paper__head">
            <h3>{{ sbarData.title || '值班交班清单（SBAR）' }}</h3>
            <span class="wa-desc wa-num">已选 {{ sbarItems.length }} 人 · {{ formatWardDateTime(sbarData.generated_at) }}</span>
          </div>

          <div
            v-if="!sbarItems.length"
            class="wa-empty-box"
          >
            请在右侧勾选需要纳入今日值班交班的患者。
          </div>

          <div
            v-for="(item, idx) in sbarItems"
            :key="caseKeyOf(item)"
            class="wa-sbar-card"
            :data-testid="`wa-sbar-card-${item.visit_id}`"
          >
            <div class="wa-sbar-card__head">
              <div>
                <strong>{{ idx + 1 }}. {{ formatBedText(item.bed_no) }} {{ item.name }}</strong>
                <span
                  class="wa-desc"
                  style="margin-left: 8px"
                >{{ item.diagnosis }}</span>
              </div>
              <div
                style="display: flex; gap: 4px"
                class="wa-no-print"
              >
                <button
                  type="button"
                  class="mq-btn wa-btn-xs"
                  :disabled="idx === 0 || savingOrder"
                  :data-testid="`wa-sbar-up-${item.visit_id}`"
                  @click="moveSbarItem(idx, -1)"
                >
                  <ArrowUp :size="13" />
                </button>
                <button
                  type="button"
                  class="mq-btn wa-btn-xs"
                  :disabled="idx === sbarItems.length - 1 || savingOrder"
                  :data-testid="`wa-sbar-down-${item.visit_id}`"
                  @click="moveSbarItem(idx, 1)"
                >
                  <ArrowDown :size="13" />
                </button>
              </div>
            </div>

            <div><strong>S 现状</strong> {{ item.situation }}</div>
            <div><strong>B 背景</strong> {{ item.background }}</div>
            <div><strong>A 评估</strong> {{ sbarAssessmentBase(item) || '无新增异常提示' }}</div>
            <div
              v-if="sbarTodosFor(item).length"
              class="wa-sbar-todos"
              :data-testid="`wa-sbar-todos-${item.visit_id}`"
            >
              <div class="wa-no-print">
                <strong>未完成待办（{{ sbarTodosFor(item).length }} 项）</strong>
                <ul class="wa-sbar-todos__list">
                  <li
                    v-for="(tdText, tdIdx) in visibleSbarTodos(item)"
                    :key="`${tdIdx}-${tdText}`"
                  >
                    {{ tdText }}
                  </li>
                </ul>
                <button
                  v-if="sbarTodosFor(item).length > 3"
                  type="button"
                  class="mq-btn wa-btn-ghost wa-btn-xs"
                  :data-testid="`wa-sbar-todos-toggle-${item.visit_id}`"
                  @click="toggleSbarTodosExpanded(item)"
                >
                  {{ isSbarTodosExpanded(item) ? '收起待办' : `展开全部 ${sbarTodosFor(item).length} 条` }}
                </button>
              </div>
              <div
                class="wa-print-only"
                :data-testid="`wa-sbar-todos-print-${item.visit_id}`"
              >
                <strong>未完成待办（{{ sbarTodosFor(item).length }} 项）：</strong>{{ sbarTodosFor(item).join('；') }}
              </div>
            </div>
            <div style="margin-top: 4px">
              <strong>R 交班关注与建议（移出输入框或按 Ctrl + 回车保存）</strong>
              <textarea
                :value="noteFor(item)"
                rows="2"
                class="wa-sbar-r wa-no-print"
                maxlength="2000"
                placeholder="填写夜班需重点盯防的复查、病情变化或处置预案…"
                :data-testid="`wa-sbar-r-${item.visit_id}`"
                @input="editSbarNote(item, $event)"
                @blur="saveSbarNote(item)"
                @keydown.ctrl.enter.prevent="saveSbarNote(item)"
              />
              <div class="wa-print-only">
                {{ noteFor(item) || '（待值班/管床医生填写）' }}
              </div>
            </div>
          </div>
        </div>
      </template>

      <!-- 3. 明日工作清单 -->
      <template v-else-if="activeList === 'tomorrow' && tomorrowData">
        <div
          class="wa-paper"
          data-testid="wa-tomorrow-paper"
        >
          <div class="wa-paper__head">
            <h3>{{ tomorrowData.title || '明日工作清单' }}</h3>
            <span class="wa-desc wa-num">{{ tomorrowData.target_date }} · 已确认 {{ tomorrowData.total_count }} 项<template v-if="filteredTomorrowCandidates.length"> · 候选 {{ filteredTomorrowCandidates.length }} 项</template></span>
          </div>

          <section
            class="wa-tomorrow-section"
            aria-label="医生已确认待办"
            data-testid="wa-tomorrow-confirmed-section"
          >
            <div class="wa-tomorrow-section__head">
              <strong>医生已确认待办</strong>
              <span class="mq-status mq-status--info wa-num">{{ tomorrowData.total_count }} 项</span>
            </div>

            <div
              v-if="!tomorrowData.groups.length"
              class="wa-empty-box"
            >
              当前分类下暂无医生已确认的明日待办。
            </div>

            <div
              v-for="group in tomorrowData.groups"
              :key="group.category"
              style="margin-top: 10px"
            >
              <div style="font-weight: 700; margin-bottom: 4px">
                {{ group.category_label || WARD_TODO_CATEGORY_LABELS[group.category] }}
              </div>
              <div
                v-for="todo in group.items"
                :key="todo.todo_id"
                style="display: flex; align-items: center; gap: 8px; padding: 3px 0"
              >
                <input
                  type="checkbox"
                  :checked="todo.status === 'done'"
                  style="accent-color: var(--mq-brand-600)"
                  @change="toggleTomorrowTodo(todo)"
                >
                <span class="mq-mono">{{ todo.bed_no?.trim() || '—' }}</span>
                <button
                  type="button"
                  class="mq-btn wa-btn-ghost wa-btn-xs"
                  style="padding: 0; height: auto"
                  @click="jumpPatient(todo)"
                >
                  {{ todo.patient_name || todo.visit_id }}
                </button>
                <span>{{ todo.content }}</span>
              </div>
            </div>
          </section>

          <section
            v-if="filteredTomorrowCandidates.length"
            class="wa-tomorrow-section wa-tomorrow-section--candidates"
            aria-label="系统识别的候选事项"
            data-testid="wa-tomorrow-candidates-section"
          >
            <div class="wa-tomorrow-section__head">
              <strong>系统识别的候选事项（来自诊疗计划/排期/待回报告，待医生确认）</strong>
              <span class="mq-status mq-status--warning wa-num">待确认 {{ filteredTomorrowCandidates.length }} 项</span>
            </div>
            <div class="mq-inset">
              <div
                v-for="(cand, cIdx) in filteredTomorrowCandidates"
                :key="cand.candidate_id"
                class="wa-candidate-row"
                :data-testid="`wa-tomorrow-candidate-${cIdx}`"
              >
                <div style="min-width: 0">
                  <div style="display: flex; flex-wrap: wrap; align-items: center; gap: 6px">
                    <span class="mq-mono">{{ formatBedText(cand.bed_no) }}</span>
                    <button
                      type="button"
                      class="mq-btn wa-btn-ghost wa-btn-xs"
                      style="padding: 0; height: auto"
                      @click="jumpPatient(cand)"
                    >
                      {{ cand.patient_name || cand.visit_id }}
                    </button>
                    <span>{{ cand.content }}</span>
                  </div>
                  <div class="wa-desc">
                    {{ cand.category_label || WARD_TODO_CATEGORY_LABELS[cand.category] }} · {{ cand.evidence_label }}
                  </div>
                </div>
                <span
                  v-if="confirmedCandidateIds.includes(cand.candidate_id)"
                  class="mq-status mq-status--success"
                >
                  已确认加入
                </span>
                <button
                  v-else
                  type="button"
                  class="mq-btn wa-btn-xs wa-no-print"
                  :disabled="confirmingCandidateId === cand.candidate_id"
                  :data-testid="`wa-tomorrow-confirm-candidate-${cIdx}`"
                  @click="confirmTomorrowCandidate(cand)"
                >
                  <MqIcon
                    name="add"
                    :size="13"
                  />
                  确认加入待办
                </button>
              </div>
            </div>
          </section>
        </div>
      </template>
    </div>

    <!-- 右侧清单设置与筛选栏 -->
    <aside
      class="mq-card wa-no-print"
      style="padding: 20px; display: flex; flex-direction: column; gap: 12px"
      aria-label="工作清单配置"
    >
      <template v-if="activeList === 'morning'">
        <h3 class="wa-sub-title">
          早查房清单设置
        </h3>
        <span class="wa-desc">排序方式</span>
        <div class="mq-segmented mq-segmented--sm">
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': morningSort === 'priority' }"
            @click="morningSort = 'priority'"
          >
            重要程度
          </button>
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': morningSort === 'bed' }"
            @click="morningSort = 'bed'"
          >
            床号
          </button>
          <button
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': morningSort === 'visit' }"
            @click="morningSort = 'visit'"
          >
            住院号
          </button>
        </div>

        <label style="display: flex; align-items: center; gap: 8px; font-size: 13px; cursor: pointer">
          <input
            v-model="morningStarredOnly"
            type="checkbox"
            style="accent-color: var(--mq-brand-600)"
            data-testid="wa-morning-starred-only"
          >
          仅看重点星标患者
        </label>

        <div
          class="mq-soft"
          style="padding: 12px 14px; font-size: 12.5px; color: var(--mq-text-secondary); line-height: 1.75"
        >
          汇总在院患者的新动态、备忘和待办。
        </div>
      </template>

      <template v-else-if="activeList === 'sbar'">
        <h3 class="wa-sub-title">
          选择交班患者（可调序）
        </h3>
        <div class="mq-inset">
          <label
            v-for="p in patients"
            :key="caseKeyOf(p)"
            class="wa-src-item"
            :data-testid="`wa-sbar-pick-${p.visit_id}`"
          >
            <input
              type="checkbox"
              :checked="isSbarPicked(p)"
              :disabled="savingOrder || loading || !!error || !sbarData"
              @change="toggleSbarPick(p)"
            >
            <div>
              <div class="wa-src-item__title">
                {{ formatBedText(p.bed_no) }} {{ p.name }}
              </div>
              <div class="wa-desc">{{ p.diagnosis || p.department }}</div>
            </div>
            <span />
          </label>
        </div>
        <div class="wa-desc">
          在清单中编辑交班建议，点 ↑ ↓ 调整汇报顺序。
        </div>
      </template>

      <template v-else>
        <h3 class="wa-sub-title">
          按事项分类筛选
        </h3>
        <div style="display: flex; flex-wrap: wrap; gap: 6px">
          <button
            type="button"
            class="wa-chip"
            :class="{ 'is-active': tomorrowCategory === 'all' }"
            data-testid="wa-tomorrow-cat-all"
            @click="tomorrowCategory = 'all'"
          >
            全部类别
          </button>
          <button
            v-for="cat in WARD_TODO_CATEGORIES"
            :key="cat"
            type="button"
            class="wa-chip"
            :class="{ 'is-active': tomorrowCategory === cat }"
            :data-testid="`wa-tomorrow-cat-${cat}`"
            @click="tomorrowCategory = cat"
          >
            {{ WARD_TODO_CATEGORY_LABELS[cat] }}
          </button>
        </div>
        <div class="wa-desc">
          汇集医生确认的明日诊疗计划、已开单待回报告与手动备忘，方便明早逐项过床核对。
        </div>
      </template>
    </aside>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue'
import { ArrowDown, ArrowUp, Printer } from 'lucide-vue-next'
import MqIcon from '@/components/icons/MqIcon.vue'
import { buildCaseRecordKey, serializeCaseRecordKey } from '../../utils/caseRecordKey'
import {
  createWardTodos,
  fetchMorningWorklist,
  fetchSbarWorklist,
  fetchTomorrowWorklist,
  formatWardDateTime,
  normalizeCandidateTodoSourceType,
  parseSbarAssessment,
  patchWardTodo,
  updateWardHandoverOrder,
  updateWardPatientState,
  WARD_TODO_CATEGORIES,
  WARD_TODO_CATEGORY_LABELS,
  WardAssistantApiError,
  type WardCaseRef,
  type WardMorningWorklistResponse,
  type WardRosterPatient,
  type WardRosterSort,
  type WardSbarWorklistItem,
  type WardSbarWorklistResponse,
  type WardTodoCategory,
  type WardTodoItem,
  type WardTomorrowCandidateItem,
  type WardTomorrowWorklistResponse,
  type WardWindowKind,
} from '@/services/ward-assistant-service'

export type WorklistTabKind = 'morning' | 'sbar' | 'tomorrow'

const props = defineProps<{
  patients: readonly WardRosterPatient[]
  windowKind: WardWindowKind
  sourceRevision?: number
  pendingHandover?: { patient: WardCaseRef; sourceRevision: number } | null
}>()

const emit = defineEmits<{
  'jump-patient': [caseRef: WardCaseRef]
  notify: [message: string]
  'todos-updated': []
  'patients-updated': []
  'handover-consumed': []
}>()

const activeList = defineModel<WorklistTabKind>('activeList', { default: 'morning' })
const morningSort = ref<WardRosterSort>('priority')
const morningStarredOnly = ref(false)
const tomorrowCategory = ref<WardTodoCategory | 'all'>('all')

const loading = ref(false)
const error = ref('')
const savingOrder = ref(false)
const customSbarExplicit = ref(false)

const morningData = shallowRef<WardMorningWorklistResponse | null>(null)
const sbarData = shallowRef<WardSbarWorklistResponse | null>(null)
const sbarItems = ref<WardSbarWorklistItem[]>([])
// 工作台持有本次会话未保存的交班建议，切页时保留，切源时清空。
const draftNotes = defineModel<Record<string, string>>('draftNotes', { default: () => ({}) })
const expandedSbarTodos = reactive<Record<string, boolean>>({})
const tomorrowData = shallowRef<WardTomorrowWorklistResponse | null>(null)
const confirmingCandidateId = ref('')
const confirmedCandidateIds = ref<string[]>([])

let controller: AbortController | null = null
let requestSeq = 0
let disposed = false

function caseKeyOf(item: WardCaseRef): string {
  return serializeCaseRecordKey(item.institute_id, item.patient_id, item.visit_id)
}

function sbarAssessmentBase(item: WardSbarWorklistItem): string {
  return parseSbarAssessment(item).baseAssessment
}

function sbarTodosFor(item: WardSbarWorklistItem): string[] {
  return parseSbarAssessment(item).todos
}

function isSbarTodosExpanded(item: WardSbarWorklistItem): boolean {
  return Boolean(expandedSbarTodos[caseKeyOf(item)])
}

function visibleSbarTodos(item: WardSbarWorklistItem): string[] {
  const todos = sbarTodosFor(item)
  if (todos.length <= 3 || isSbarTodosExpanded(item)) return todos
  return todos.slice(0, 3)
}

function toggleSbarTodosExpanded(item: WardSbarWorklistItem) {
  const key = caseKeyOf(item)
  expandedSbarTodos[key] = !expandedSbarTodos[key]
}

const filteredTomorrowCandidates = computed<WardTomorrowCandidateItem[]>(() => {
  const list = tomorrowData.value?.candidates ?? []
  if (tomorrowCategory.value === 'all') return list
  return list.filter((c) => c.category === tomorrowCategory.value)
})

const copyDisabled = computed(() => {
  if (loading.value || Boolean(error.value)) return true
  if (activeList.value === 'morning') {
    return !morningData.value || morningData.value.blocked || morningData.value.signal_status === 'unavailable'
  }
  if (activeList.value === 'sbar') return !sbarData.value || !sbarItems.value.length
  return !tomorrowData.value
})

function formatBedText(raw: string | null | undefined): string {
  const clean = String(raw || '').trim()
  if (!clean) return '未同步'
  return clean.endsWith('床') ? clean : `${clean}床`
}

function buildCurrentPlainText(): string {
  if (activeList.value === 'morning') return morningData.value?.plain_text || ''
  if (activeList.value === 'sbar') {
    if (sbarItems.value.length) {
      return [
        sbarData.value?.title || '值班交班清单（SBAR）',
        ...sbarItems.value.map((item, i) => {
          const { baseAssessment, todos } = parseSbarAssessment(item)
          const fullAssessment = todos.length
            ? [baseAssessment, `未完成待办（${todos.length}项）：${todos.join('；')}`]
                .filter(Boolean)
                .join('；')
            : item.assessment
          return `${i + 1}. ${formatBedText(item.bed_no)} ${item.name}\nS: ${item.situation}\nB: ${item.background}\nA: ${fullAssessment}\nR: ${noteFor(item)}`
        }),
      ].join('\n\n')
    }
    return sbarData.value?.plain_text || ''
  }
  return tomorrowData.value?.plain_text || ''
}

async function copyCurrentPlainText() {
  const text = buildCurrentPlainText().trim()
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    emit('notify', '清单已复制为纯文本')
  } catch {
    emit('notify', '当前环境不支持写入剪贴板')
  }
}

function printCurrentList() {
  window.print()
}

function jumpPatient(refObj: WardCaseRef) {
  emit('jump-patient', {
    institute_id: refObj.institute_id,
    patient_id: refObj.patient_id,
    visit_id: refObj.visit_id,
  })
}

function noteFor(item: WardSbarWorklistItem): string {
  return draftNotes.value[caseKeyOf(item)] ?? item.recommendation ?? ''
}

function editSbarNote(item: WardSbarWorklistItem, event: Event) {
  if (!(event.target instanceof HTMLTextAreaElement)) return
  draftNotes.value = { ...draftNotes.value, [caseKeyOf(item)]: event.target.value }
}

function discardSavedNote(key: string, saved: string) {
  if (draftNotes.value[key]?.trim() !== saved) return
  const remaining = { ...draftNotes.value }
  delete remaining[key]
  draftNotes.value = remaining
}

function clearWorklistCaches() {
  morningData.value = null
  sbarData.value = null
  sbarItems.value = []
  tomorrowData.value = null
  error.value = ''
  customSbarExplicit.value = false
  confirmingCandidateId.value = ''
  confirmedCandidateIds.value = []
  draftNotes.value = {}
  savingOrder.value = false
  for (const key of Object.keys(expandedSbarTodos)) delete expandedSbarTodos[key]
}

async function loadActiveWorklist() {
  const seq = ++requestSeq
  controller?.abort()
  const localController = new AbortController()
  controller = localController
  loading.value = true
  error.value = ''
  try {
    if (activeList.value === 'morning') {
      const res = await fetchMorningWorklist(
        {
          window: props.windowKind,
          sort: morningSort.value,
          starred_only: morningStarredOnly.value,
        },
        { signal: localController.signal },
      )
      if (seq !== requestSeq || localController.signal.aborted) return
      morningData.value = res
    } else if (activeList.value === 'sbar') {
      const res = await fetchSbarWorklist(
        {
          window: props.windowKind,
          include_all_starred: !(
            customSbarExplicit.value || props.patients.some((p) => p.shift_included)
          ),
        },
        { signal: localController.signal },
      )
      if (seq !== requestSeq || localController.signal.aborted) return
      sbarData.value = res
      sbarItems.value = [...(res.items || [])]
    } else {
      const res = await fetchTomorrowWorklist(
        { category: tomorrowCategory.value },
        { signal: localController.signal },
      )
      if (seq !== requestSeq || localController.signal.aborted) return
      tomorrowData.value = res
    }
  } catch (err) {
    if (seq !== requestSeq || localController.signal.aborted) return
    error.value = err instanceof WardAssistantApiError ? err.message : '生成工作清单失败，请稍后重试'
  } finally {
    if (seq === requestSeq) {
      loading.value = false
    }
  }
}

function isSbarPicked(p: WardRosterPatient): boolean {
  const key = caseKeyOf(p)
  return sbarItems.value.some((i) => caseKeyOf(i) === key)
}

async function toggleSbarPick(p: WardRosterPatient, addOnly = false) {
  if (savingOrder.value || loading.value || error.value || !sbarData.value) return
  const reqRev = props.sourceRevision ?? 0
  const key = caseKeyOf(p)
  const picked = sbarItems.value.find((i) => caseKeyOf(i) === key)
  if (addOnly && picked?.shift_included) {
    emit('notify', '该患者已在交班清单中')
    return
  }
  savingOrder.value = true
  const nextOrder = picked
    ? sbarItems.value.filter((i) => addOnly || caseKeyOf(i) !== key)
    : [
        ...sbarItems.value,
        {
          institute_id: p.institute_id,
          patient_id: p.patient_id,
          visit_id: p.visit_id,
          bed_no: p.bed_no,
          name: p.name,
          diagnosis: p.diagnosis,
          admission_days: p.admission_days,
          post_op_days: p.post_op_days,
          shift_included: true,
          shift_sort_order: 1000,
          situation: p.highlight_summary || '在院观察中',
          background: p.diagnosis || '',
          assessment: '',
          recommendation: p.shift_handover_note || '',
        },
      ]

  // 仅提交发生变更的患者（及首次从“默认星标”转显式勾选时仍保留的默认项），
  // 绝不把当前列表其余 199 名未选患者一并提交，既避免超 200 上限也不清除页外已选患者（如第 201 例）
  const implicitStarredToPersist = nextOrder.filter((item) => !item.shift_included)
  const explicitMaxOrder = sbarItems.value.reduce(
    (maxVal, item) => (item.shift_included ? Math.max(maxVal, Number(item.shift_sort_order) || 0) : maxVal),
    0,
  )
  const persistedImplicitWithOrder = implicitStarredToPersist.map((item, idx) => ({
    item,
    order:
      item.shift_sort_order && Number(item.shift_sort_order) < 1000
        ? Number(item.shift_sort_order)
        : explicitMaxOrder + (idx + 1) * 10,
  }))
  const nextAppendOrder =
    Math.max(
      explicitMaxOrder,
      persistedImplicitWithOrder.reduce((m, entry) => Math.max(m, entry.order), 0),
    ) + 10
  const deltaPayload = persistedImplicitWithOrder.map(({ item, order }) => ({
    institute_id: item.institute_id,
    patient_id: item.patient_id,
    visit_id: item.visit_id,
    shift_included: true,
    shift_sort_order: order,
  }))
  // 从患者栏明确加入默认星标床位时，上方已经包含该床，不再重复追加。
  if (!picked || !addOnly) {
    deltaPayload.push({
      institute_id: p.institute_id,
      patient_id: p.patient_id,
      visit_id: p.visit_id,
      shift_included: !picked,
      shift_sort_order: picked ? 1000 : nextAppendOrder,
    })
  }
  const persistedOrderMap = new Map(
    deltaPayload.map((row) => [caseKeyOf(row), row.shift_sort_order]),
  )
  try {
    await updateWardHandoverOrder(deltaPayload)
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    customSbarExplicit.value = true
    sbarItems.value = nextOrder.map((item) => {
      const k = caseKeyOf(item)
      return {
        ...item,
        shift_included: true,
        shift_sort_order: persistedOrderMap.get(k) ?? item.shift_sort_order,
      }
    })
    if (addOnly) emit('notify', '已加入交班清单')
    emit('patients-updated')
    if (activeList.value === 'sbar') await loadActiveWorklist()
  } catch (err) {
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    emit('notify', err instanceof WardAssistantApiError ? err.message : '更新交班名单失败')
  } finally {
    if ((props.sourceRevision ?? 0) === reqRev) savingOrder.value = false
  }
}

async function moveSbarItem(idx: number, delta: -1 | 1) {
  const targetIdx = idx + delta
  if (targetIdx < 0 || targetIdx >= sbarItems.value.length) return
  const reqRev = props.sourceRevision ?? 0
  const prev = [...sbarItems.value]
  const next = [...sbarItems.value]
  const tmp = next[idx]
  next[idx] = next[targetIdx]
  next[targetIdx] = tmp
  const normalizedNext = next.map((item, orderIdx) => ({
    ...item,
    shift_included: true,
    shift_sort_order: (orderIdx + 1) * 10,
  }))
  sbarItems.value = normalizedNext
  savingOrder.value = true
  try {
    await updateWardHandoverOrder(
      normalizedNext.map((item) => ({
        institute_id: item.institute_id,
        patient_id: item.patient_id,
        visit_id: item.visit_id,
        shift_included: true,
        shift_sort_order: item.shift_sort_order,
      })),
    )
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    customSbarExplicit.value = true
    emit('notify', '交班汇报顺序已保存')
  } catch (err) {
    if ((props.sourceRevision ?? 0) === reqRev) {
      sbarItems.value = prev
      emit('notify', err instanceof WardAssistantApiError ? err.message : '保存交班顺序失败')
    }
  } finally {
    if ((props.sourceRevision ?? 0) === reqRev) savingOrder.value = false
  }
}

async function saveSbarNote(item: WardSbarWorklistItem) {
  const reqRev = props.sourceRevision ?? 0
  const key = caseKeyOf(item)
  const nextNote = noteFor(item).trim()
  if (nextNote === (item.recommendation || '').trim()) {
    discardSavedNote(key, nextNote)
    return
  }
  try {
    await updateWardPatientState({
      institute_id: item.institute_id,
      patient_id: item.patient_id,
      visit_id: item.visit_id,
      shift_handover_note: nextNote,
    })
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    const current = sbarItems.value.find((row) => caseKeyOf(row) === key)
    if (current) current.recommendation = nextNote
    discardSavedNote(key, nextNote)
    emit('notify', `已保存 ${item.name} 的交班建议`)
    emit('patients-updated')
  } catch (err) {
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    emit('notify', err instanceof WardAssistantApiError ? err.message : '保存交班建议失败')
  }
}

async function toggleTomorrowTodo(todo: WardTodoItem) {
  try {
    await patchWardTodo(todo.todo_id, {
      status: todo.status === 'done' ? 'open' : 'done',
    })
    emit('todos-updated')
    await loadActiveWorklist()
  } catch (err) {
    emit('notify', err instanceof WardAssistantApiError ? err.message : '更新待办状态失败')
  }
}

async function confirmTomorrowCandidate(cand: WardTomorrowCandidateItem) {
  if (confirmingCandidateId.value || confirmedCandidateIds.value.includes(cand.candidate_id)) return
  const reqRev = props.sourceRevision ?? 0
  confirmingCandidateId.value = cand.candidate_id
  const dueDate = cand.due_date || tomorrowData.value?.target_date || undefined
  try {
    await createWardTodos([
      {
        institute_id: cand.institute_id,
        patient_id: cand.patient_id,
        visit_id: cand.visit_id,
        category: cand.category || 'review',
        source_type: normalizeCandidateTodoSourceType(cand.source_type),
        content: cand.content,
        due_date: dueDate,
        ...(dueDate ? {} : { due_preset: 'tomorrow' as const }),
        source_ref_hash: cand.source_ref_hash || cand.candidate_id,
      },
    ])
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    confirmedCandidateIds.value = [...confirmedCandidateIds.value, cand.candidate_id]
    emit('notify', dueDate ? `已确认加入待办（${dueDate}）` : '已确认加入待办')
    emit('todos-updated')
    await loadActiveWorklist()
  } catch (err) {
    if (disposed || (props.sourceRevision ?? 0) !== reqRev) return
    emit('notify', err instanceof WardAssistantApiError ? err.message : '确认加入待办失败')
  } finally {
    if ((props.sourceRevision ?? 0) === reqRev) confirmingCandidateId.value = ''
  }
}

watch(
  () => props.sourceRevision ?? 0,
  () => {
    clearWorklistCaches()
  },
)

watch(
  () => `${activeList.value}||${props.windowKind}||${morningSort.value}||${morningStarredOnly.value}||${tomorrowCategory.value}||${props.sourceRevision ?? 0}`,
  () => {
    void loadActiveWorklist()
  },
  { immediate: true },
)

// 先读取完整交班顺序，再追加指定住院。重复点击绝不能移除已选患者。
let consumedHandover: typeof props.pendingHandover
watch(
  [() => props.pendingHandover, activeList, loading, savingOrder, sbarData, error],
  ([pending, tab, busy, saving, data, failure]) => {
    if (!pending || pending === consumedHandover) return
    if (tab !== 'sbar' || pending.sourceRevision !== (props.sourceRevision ?? 0)) {
      consumedHandover = pending
      emit('handover-consumed')
      return
    }
    if (busy || saving || !data || failure) return
    consumedHandover = pending
    emit('handover-consumed')
    const { institute_id, patient_id, visit_id } = pending.patient
    const key = buildCaseRecordKey(institute_id, patient_id, visit_id)
    const matches = props.patients.filter((patient) => caseKeyOf(patient) === key)
    if (!key || matches.length !== 1) {
      emit('notify', '无法确认当前住院，请返回管床速览重新选择患者')
      return
    }
    void toggleSbarPick(matches[0], true)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  disposed = true
  if (props.pendingHandover && props.pendingHandover !== consumedHandover) emit('handover-consumed')
  requestSeq += 1
  controller?.abort()
})
</script>

<style scoped src="../../styles/ward-assistant.css"></style>
<style>
@media print {
  .mq-sider,
  .ant-layout-sider {
    display: none !important;
  }
}
</style>
