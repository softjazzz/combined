<template>
  <section
    class="mq-card wa-work"
    aria-label="患者工作区"
    data-testid="wa-patient-workspace"
  >
    <div
      v-if="!patient"
      class="wa-empty-box"
      style="padding: 48px 24px"
      data-testid="wa-patient-workspace-empty"
    >
      请在左侧管床花名册选择一位在院患者，即可同屏查看查房要点、起草今日病程、追踪新动态与时间轴。
    </div>

    <template v-else>
      <header class="wa-work__head">
        <div class="wa-work__patient">
          <div
            class="wa-bed wa-bed--lg"
            :class="{ 'wa-bed--empty': !patient.bed_no?.trim() }"
            data-testid="wa-workspace-bed"
          >
            <template v-if="patient.bed_no?.trim()">
              {{ patient.bed_no.trim() }}
            </template>
            <template v-else>
              床号<br>未同步
            </template>
          </div>
          <div class="wa-work__patient-meta">
            <div class="wa-work__name-row">
              <h2
                class="mq-card__title"
                data-testid="wa-workspace-patient-name"
              >
                {{ patient.name || '未命名患者' }}
              </h2>
              <span class="wa-desc">
                {{ [patient.sex, formatAge(patient.age), patient.department].filter(Boolean).join(' · ') }}
                · 住院号 <span class="mq-mono">{{ patient.visit_id }}</span>
              </span>
              <button
                type="button"
                class="wa-star-btn"
                :class="{ 'is-active': patient.is_starred }"
                :aria-pressed="patient.is_starred"
                aria-label="切换重点星标"
                data-testid="wa-workspace-star"
                @click="$emit('toggle-star', patient)"
              >
                <Star
                  :size="16"
                  :fill="patient.is_starred ? 'currentColor' : 'none'"
                />
              </button>
            </div>
            <div class="wa-work__dx">
              {{ patient.diagnosis || '待补充临床诊断' }}
            </div>
          </div>
        </div>

        <div class="wa-work__handoff">
          <button
            type="button"
            class="mq-btn wa-btn-sm"
            :disabled="effectiveReplayLocked"
            :title="effectiveReplayLocked ? '历史查房回放模式禁止带入当前文书' : '携带当前患者进入 MDT 要点起草'"
            data-testid="wa-handoff-mdt-btn"
            @click="$emit('handoff-mdt', patient)"
          >
            <Users :size="14" />
            带入 MDT
          </button>
          <button
            type="button"
            class="mq-btn wa-btn-sm"
            :disabled="effectiveReplayLocked"
            :title="effectiveReplayLocked ? '历史查房回放模式禁止带入当前文书' : '携带当前患者进入出院记录起草'"
            data-testid="wa-handoff-discharge-btn"
            @click="$emit('handoff-discharge', patient)"
          >
            <MqIcon
              name="doc"
              :size="14"
            />
            带入出院记录
          </button>
          <button
            type="button"
            class="mq-btn wa-btn-sm"
            data-testid="wa-workspace-open-docs"
            @click="$emit('open-raw-docs', patient)"
          >
            原始病历
          </button>
        </div>
      </header>

      <div class="wa-work__subbar">
        <div
          class="mq-segmented mq-segmented--sm"
          role="tablist"
          aria-label="患者工作区页签"
        >
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeTab === 'brief' }"
            :aria-selected="activeTab === 'brief'"
            data-testid="wa-ptab-brief"
            @click="$emit('update:activeTab', 'brief')"
          >
            查房要点
          </button>
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeTab === 'daily_note' }"
            :aria-selected="activeTab === 'daily_note'"
            data-testid="wa-ptab-daily-note"
            @click="$emit('update:activeTab', 'daily_note')"
          >
            今日病程
          </button>
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeTab === 'dynamics' }"
            :aria-selected="activeTab === 'dynamics'"
            data-testid="wa-ptab-dynamics"
            @click="$emit('update:activeTab', 'dynamics')"
          >
            新动态<template v-if="signalStatus !== 'unavailable' && totalNewCount > 0">
              {{ totalNewCount }}
            </template>
          </button>
          <button
            type="button"
            role="tab"
            class="mq-segmented__item"
            :class="{ 'is-active': activeTab === 'timeline' }"
            :aria-selected="activeTab === 'timeline'"
            data-testid="wa-ptab-timeline"
            @click="$emit('update:activeTab', 'timeline')"
          >
            时间轴与日历
          </button>
        </div>

        <div class="wa-memo-bar">
          <Pin
            :size="14"
            style="color: var(--mq-text-tertiary); flex-shrink: 0"
          />
          <span
            class="wa-desc"
            style="white-space: nowrap"
          >个人备忘</span>
          <input
            v-model="memoDraft"
            type="text"
            class="wa-memo-bar__input"
            maxlength="1000"
            placeholder="仅您可见，与正式病历隔离，回车或失焦自动保存…"
            aria-label="单床个人备忘"
            data-testid="wa-personal-memo-input"
            @blur="commitMemo"
            @keydown.enter.prevent="commitMemo"
          >
        </div>
      </div>

      <div class="wa-work__body">
        <div class="wa-facts">
          <div class="mq-soft wa-fact">
            <div class="wa-fact__k">
              住院天数
            </div>
            <div class="wa-fact__v wa-num">
              {{ patient.admission_days !== null ? `第 ${patient.admission_days} 天` : '—' }}
            </div>
          </div>
          <div class="mq-soft wa-fact">
            <div class="wa-fact__k">
              术后天数
            </div>
            <div class="wa-fact__v wa-num">
              {{
                !metricAvailability.post_op
                  ? '暂不可用'
                  : patient.post_op_days !== null
                    ? patient.post_op_days === 0
                      ? '术后当日'
                      : `第 ${patient.post_op_days} 天`
                    : '—'
              }}
            </div>
          </div>
          <div class="mq-soft wa-fact">
            <div class="wa-fact__k">
              窗口新动态
            </div>
            <div class="wa-fact__v wa-num">
              {{
                signalStatus === 'unavailable'
                  ? '暂不可用'
                  : totalNewCount > 0
                    ? `${totalNewCount} 条${signalStatus === 'partial' ? '（部分）' : ''}`
                    : signalStatus === 'partial'
                      ? '部分缺失'
                      : '0 条'
              }}
            </div>
          </div>
          <div class="mq-soft wa-fact">
            <div class="wa-fact__k">
              本床未完成待办
            </div>
            <div class="wa-fact__v wa-num">
              {{ patient.open_todo_count }} 项
            </div>
          </div>
        </div>

        <!-- 页签 1：查房要点（直接复用 WardRoundPanel.vue） -->
        <div
          v-if="activeTab === 'brief'"
          data-testid="wa-ptab-panel-brief"
        >
          <div
            class="wa-note-toolbar"
            style="margin-bottom: 12px"
          >
            <span class="wa-desc">
              {{ effectiveReplayLocked ? '历史回放模式 · 跨文书接力与起草今日病程已锁定' : '完整复用查房要点与历史回放能力；实时模式下可一键转入起草今日病程' }}
            </span>
            <button
              type="button"
              class="mq-btn mq-btn--primary wa-btn-sm"
              :disabled="effectiveReplayLocked"
              data-testid="wa-brief-to-daily-note-btn"
              @click="$emit('update:activeTab', 'daily_note')"
            >
              基于查房要点起草今日病程
              <ArrowRight :size="14" />
            </button>
          </div>

          <WardRoundPanel
            :key="patientCaseKey"
            :visit-id="patient.visit_id"
            :institute-id="patient.institute_id"
            :patient-id="patient.patient_id"
            :verified-plan-ids="verifiedPlanIds"
            :mdt-followup-items="mdtFollowupItems"
            :allow-verify="!effectiveReplayLocked"
            :enable-handoff="!effectiveReplayLocked"
            @mode-change="onWardRoundModeChange"
            @open-document="$emit('open-document', $event)"
            @toggle-verify="$emit('toggle-verify', $event)"
            @send-to-mdt="$emit('send-to-mdt', $event)"
            @send-to-discharge="$emit('send-to-discharge', $event)"
            @dismiss-mdt-followups="$emit('dismiss-mdt-followups')"
          />
        </div>

        <!-- 页签 2：今日病程（v-show 保持挂载，切去新动态再切回绝不丢未提交补充） -->
        <WardDailyNotePanel
          v-show="activeTab === 'daily_note'"
          :key="`${patientCaseKey}::${sourceRevision ?? 0}`"
          :patient="patient"
          :existing-todo-texts="existingTodoTexts"
          :source-revision="sourceRevision"
          @open-document="$emit('open-document', $event)"
          @todos-added="$emit('todos-added', $event)"
          @notify="$emit('notify', $event)"
        />

        <!-- 页签 3：新动态 -->
        <WardCaseDynamicsPane
          v-if="activeTab === 'dynamics'"
          :case-ref="patientCaseRef"
          :window-kind="windowKind"
          :source-revision="sourceRevision"
          @open-document="$emit('open-document', $event)"
        />

        <!-- 页签 4：时间轴与日历（直接复用 WardRoundTimelineCalendar.vue） -->
        <div
          v-if="activeTab === 'timeline'"
          data-testid="wa-ptab-panel-timeline"
        >
          <div
            class="wa-note-toolbar"
            style="margin-bottom: 12px"
          >
            <div class="mq-segmented mq-segmented--sm">
              <button
                type="button"
                class="mq-segmented__item"
                :class="{ 'is-active': timelineMode === 'calendar' }"
                @click="timelineMode = 'calendar'"
              >
                近 7 日诊疗日历
              </button>
              <button
                type="button"
                class="mq-segmented__item"
                :class="{ 'is-active': timelineMode === 'timeline' }"
                @click="timelineMode = 'timeline'"
              >
                全病程时间轴
              </button>
            </div>
            <span class="wa-desc">点击事件卡片可直接定位只读原始病历</span>
          </div>

          <WardRoundTimelineCalendar
            :key="patientCaseKey"
            :visit-id="patient.visit_id"
            :institute-id="patient.institute_id"
            :patient-id="patient.patient_id"
            :mode="timelineMode"
            @open="handleTimelineOpenDoc"
          />
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { ArrowRight, Pin, Star, Users } from 'lucide-vue-next'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import type {
  WardCaseRef,
  WardMetricAvailability,
  WardRosterPatient,
  WardSignalStatus,
  WardWindowKind,
} from '@/services/ward-assistant-service'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import WardCaseDynamicsPane from './WardCaseDynamicsPane.vue'
import WardDailyNotePanel from './WardDailyNotePanel.vue'
import type {
  DischargeHandoffSupplement,
  WardRoundHandoffNote,
} from './useClinicalCockpitSession'

const WardRoundPanel = defineAsyncComponent(() => import('../WardRoundPanel.vue'))
const WardRoundTimelineCalendar = defineAsyncComponent(
  () => import('../WardRoundTimelineCalendar.vue'),
)

export type PatientWorkspaceTab = 'brief' | 'daily_note' | 'dynamics' | 'timeline'

const props = defineProps<{
  patient: WardRosterPatient | null
  activeTab: PatientWorkspaceTab
  windowKind: WardWindowKind
  signalStatus: WardSignalStatus
  metricAvailability: WardMetricAvailability
  replayLocked?: boolean
  verifiedPlanIds?: readonly string[]
  mdtFollowupItems?: readonly WardRoundHandoffNote[]
  existingTodoTexts?: readonly string[]
  sourceRevision?: number
}>()

const emit = defineEmits<{
  'update:activeTab': [tab: PatientWorkspaceTab]
  'toggle-star': [patient: WardRosterPatient]
  'save-memo': [payload: { patient: WardRosterPatient; memo: string }]
  'handoff-mdt': [patient: WardRosterPatient]
  'handoff-discharge': [patient: WardRosterPatient]
  'open-raw-docs': [patient: WardRosterPatient]
  'open-document': [payload: PanoramaOpenDocumentPayload]
  'toggle-verify': [itemId: string]
  'send-to-mdt': [points: string[]]
  'send-to-discharge': [items: DischargeHandoffSupplement[]]
  'dismiss-mdt-followups': []
  'todos-added': [count: number]
  notify: [message: string]
}>()

const memoDraft = ref('')
const timelineMode = ref<'calendar' | 'timeline'>('calendar')
const localReplayLocked = ref(false)
const effectiveReplayLocked = computed(() => Boolean(props.replayLocked || localReplayLocked.value))

function onWardRoundModeChange(mode: 'live' | 'replay' | 'discharged') {
  localReplayLocked.value = mode === 'replay'
}

const patientCaseKey = computed(() =>
  props.patient
    ? buildCaseRecordKey(
        props.patient.institute_id,
        props.patient.patient_id,
        props.patient.visit_id,
      ) || `${props.patient.institute_id}||${props.patient.patient_id}||${props.patient.visit_id}`
    : '',
)

const patientCaseRef = computed<WardCaseRef>(() => ({
  institute_id: props.patient?.institute_id || '',
  patient_id: props.patient?.patient_id || '',
  visit_id: props.patient?.visit_id || '',
}))

const totalNewCount = computed(() => {
  const p = props.patient
  if (!p) return 0
  let sum = 0
  if (props.metricAvailability.new_report && typeof p.new_report_count === 'number') {
    sum += p.new_report_count
  }
  if (props.metricAvailability.new_consultation && typeof p.new_consultation_count === 'number') {
    sum += p.new_consultation_count
  }
  if (props.metricAvailability.new_critical && typeof p.new_critical_count === 'number') {
    sum += p.new_critical_count
  }
  return sum
})

watch(
  patientCaseKey,
  () => {
    localReplayLocked.value = false
  },
)

watch(
  () => props.activeTab,
  (tab) => {
    if (tab !== 'brief') localReplayLocked.value = false
  },
)

watch(
  () => `${patientCaseKey.value}::${props.patient?.personal_memo ?? ''}`,
  () => {
    memoDraft.value = props.patient?.personal_memo ?? ''
  },
  { immediate: true },
)

function formatAge(age: string | number | null | undefined): string {
  if (age === null || age === undefined || age === '') return ''
  const text = String(age).trim()
  return /^\d+(?:\.\d+)?$/.test(text) ? `${text}岁` : text
}

function commitMemo() {
  if (!props.patient) return
  const next = memoDraft.value.trim()
  if (next === (props.patient.personal_memo || '').trim()) return
  emit('save-memo', { patient: props.patient, memo: next })
}

function handleTimelineOpenDoc(documentId: string) {
  if (!documentId) return
  emit('open-document', { documentId })
}
</script>

<style scoped src="../../styles/ward-assistant.css"></style>
