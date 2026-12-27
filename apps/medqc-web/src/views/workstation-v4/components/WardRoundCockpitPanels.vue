<template>
  <section
    v-if="hasAnyCockpitContent"
    class="wrc-shell"
    aria-label="查房驾驶舱确定性汇总"
    data-testid="wr-cockpit-shell"
  >
    <!-- 1. 自动临床计时胶囊条（中性经过时长，无可靠时间不显示） -->
    <div
      v-if="timers.length"
      class="wrc-timers"
      role="list"
      aria-label="自动临床计时"
      data-testid="wr-clinical-timers"
    >
      <span
        v-for="timer in timers"
        :key="timer.key"
        role="listitem"
        class="wrc-timer-pill"
        :class="`wrc-timer-pill--${timer.tone}`"
        :title="timer.detail"
        :data-testid="`wr-timer-${timer.key}`"
      >
        <span class="wrc-timer-pill__label">{{ timer.label }}</span>
        <strong class="wrc-timer-pill__value">{{ timer.value_text }}</strong>
      </span>
      <span
        v-if="dataUpdatedAt"
        class="wrc-timers__updated"
      >
        数据截至 {{ formatWardRoundShortTime(dataUpdatedAt) }}
      </span>
    </div>

    <!-- 来自 MDT 的跟进提醒条（会话内接力） -->
    <div
      v-if="mdtFollowupItems && mdtFollowupItems.length"
      class="wrc-mdt-relay mq-inset"
      data-testid="wr-mdt-relay-banner"
    >
      <div class="wrc-mdt-relay__head">
        <strong>来自 MDT 讨论的后续跟进参考（{{ mdtFollowupItems.length }} 项）</strong>
        <button
          type="button"
          class="wr-btn wr-btn--sm"
          @click="$emit('dismiss-mdt-followups')"
        >
          清除参考
        </button>
      </div>
      <ul class="wrc-mdt-relay__list">
        <li
          v-for="item in mdtFollowupItems"
          :key="item.id"
        >
          {{ item.text }}
        </li>
      </ul>
    </div>

    <!-- 2. 昨日交代自动追踪 + 窗口新增异常（紧凑双页签卡片） -->
    <div
      v-if="hasTrackerOrAlerts"
      class="mq-card wrc-board"
      data-testid="wr-cockpit-board"
    >
      <header class="wrc-board__head">
        <div
          class="wr-sub-seg"
          role="tablist"
          aria-label="查房跟进视图"
        >
          <button
            type="button"
            role="tab"
            class="wr-sub-seg__btn"
            :class="{ 'is-active': activeTab === 'plans' }"
            :aria-selected="activeTab === 'plans'"
            data-testid="wr-cockpit-tab-plans"
            @click="activeTab = 'plans'"
          >
            昨日交代追踪 ({{ todayPlans.length + tomorrowPlans.length }})
          </button>
          <button
            type="button"
            role="tab"
            class="wr-sub-seg__btn"
            :class="{ 'is-active': activeTab === 'alerts' }"
            :aria-selected="activeTab === 'alerts'"
            data-testid="wr-cockpit-tab-alerts"
            @click="activeTab = 'alerts'"
          >
            新增异常与报告 ({{ alerts.length }})
          </button>
        </div>

        <div
          v-if="enableHandoff && (canSendToMdt || canSendToDischarge)"
          class="wrc-board__handoff"
        >
          <button
            v-if="canSendToMdt"
            type="button"
            class="wr-btn wr-btn--sm"
            data-testid="wr-handoff-to-mdt"
            @click="handleSendAllToMdt"
          >
            带入 MDT 议题
          </button>
          <button
            v-if="canSendToDischarge"
            type="button"
            class="wr-btn wr-btn--sm"
            data-testid="wr-handoff-to-discharge"
            @click="handleSendAllToDischarge"
          >
            带入出院随访
          </button>
        </div>
      </header>

      <!-- Tab 1: 昨日交代四态追踪 -->
      <div
        v-show="activeTab === 'plans'"
        class="wrc-board__body"
      >
        <p
          v-if="!todayPlans.length && !tomorrowPlans.length"
          class="wr-sub"
        >
          当前查房窗口内未提取到明确待跟进计划，请结合下方原始病历核对。
        </p>

        <div
          v-if="todayPlans.length"
          class="wrc-group"
        >
          <div class="wrc-group__head">
            <span>今日待跟进与核实</span>
            <span>{{ todayPlans.length }} 项</span>
          </div>
          <div class="wrc-plan-list">
            <article
              v-for="item in todayPlans"
              :key="item.item_id"
              class="wrc-plan-row"
              :class="{ 'is-verified': isVerified(item.item_id) }"
              :data-testid="`wr-plan-item-${item.item_id}`"
            >
              <div class="wrc-plan-row__main">
                <div class="wrc-plan-row__top">
                  <span
                    class="wrc-state-badge"
                    :class="statusBadgeClass(item)"
                  >
                    {{ displayStatusLabel(item) }}
                  </span>
                  <strong class="wrc-plan-row__text">{{ item.text }}</strong>
                </div>
                <p class="wrc-plan-row__meta">
                  <span>来源：{{ item.origin_title }} · {{ formatWardRoundShortTime(item.origin_time) }}</span>
                  <span class="wrc-dot-sep">·</span>
                  <span>{{ item.status_detail }}</span>
                  <span
                    v-if="item.elapsed_hours > 0"
                    class="wrc-dot-sep"
                  >·</span>
                  <span v-if="item.elapsed_hours > 0">已过 {{ item.elapsed_hours }} 小时</span>
                </p>
              </div>

              <div class="wrc-plan-row__actions">
                <button
                  v-if="firstDocId(item.followup_sources) || firstDocId(item.sources)"
                  type="button"
                  class="wr-btn wr-btn--sm"
                  @click="openFirstDoc(item.followup_sources.length ? item.followup_sources : item.sources)"
                >
                  查看原文
                </button>
                <button
                  v-if="allowVerify"
                  type="button"
                  class="wr-btn wr-btn--sm"
                  :class="{ 'wrc-btn-verified': isVerified(item.item_id) }"
                  :data-testid="`wr-verify-plan-${item.item_id}`"
                  @click="$emit('toggle-verify', item.item_id)"
                >
                  {{ isVerified(item.item_id) ? '已核实' : '标记已核实' }}
                </button>
              </div>
            </article>
          </div>
        </div>

        <div
          v-if="tomorrowPlans.length"
          class="wrc-group"
        >
          <div class="wrc-group__head">
            <span>明日与后续计划</span>
            <span>{{ tomorrowPlans.length }} 项</span>
          </div>
          <div class="wrc-plan-list">
            <article
              v-for="item in tomorrowPlans"
              :key="item.item_id"
              class="wrc-plan-row wrc-plan-row--upcoming"
              :data-testid="`wr-plan-tomorrow-${item.item_id}`"
            >
              <div class="wrc-plan-row__main">
                <div class="wrc-plan-row__top">
                  <span class="wrc-state-badge wrc-state-badge--upcoming">
                    计划日 {{ item.target_date }}
                  </span>
                  <strong class="wrc-plan-row__text">{{ item.text }}</strong>
                </div>
                <p class="wrc-plan-row__meta">
                  <span>来源：{{ item.origin_title }} · {{ formatWardRoundShortTime(item.origin_time) }}</span>
                </p>
              </div>
              <div class="wrc-plan-row__actions">
                <button
                  v-if="firstDocId(item.sources)"
                  type="button"
                  class="wr-btn wr-btn--sm"
                  @click="openFirstDoc(item.sources)"
                >
                  查看原文
                </button>
              </div>
            </article>
          </div>
        </div>

        <p class="wrc-disclaimer">
          系统仅依据已同步记录呈现状态，不因无关新病程自动核销；医生勾选仅作当前会话个人床旁核对，不替代 HIS/EMR 医嘱执行。
        </p>
      </div>

      <!-- Tab 2: 窗口新增异常与报告 -->
      <div
        v-show="activeTab === 'alerts'"
        class="wrc-board__body"
      >
        <p
          v-if="!alerts.length"
          class="wr-sub"
        >
          当前时间窗内暂无新返回的危急值、异常检验、检查、培养、病理或会诊意见。
        </p>
        <div
          v-else
          class="wrc-plan-list"
        >
          <article
            v-for="alert in alerts"
            :key="alert.alert_id"
            class="wrc-plan-row"
            :data-testid="`wr-alert-item-${alert.category}`"
          >
            <div class="wrc-plan-row__main">
              <div class="wrc-plan-row__top">
                <span
                  class="wrc-state-badge"
                  :class="alertBadgeClass(alert.category)"
                >
                  {{ alert.category_label }}
                </span>
                <strong class="wrc-plan-row__text">{{ alert.title }}</strong>
              </div>
              <p class="wrc-plan-row__summary">
                {{ alert.summary }}
              </p>
              <p class="wrc-plan-row__meta">
                <span>报告/记录时间 {{ formatWardRoundShortTime(alert.event_time) }}</span>
                <span class="wrc-dot-sep">·</span>
                <span>已过 {{ alert.elapsed_hours }} 小时</span>
              </p>
            </div>
            <div class="wrc-plan-row__actions">
              <button
                v-if="firstDocId(alert.sources)"
                type="button"
                class="wr-btn wr-btn--sm"
                @click="openFirstDoc(alert.sources)"
              >
                查看原文
              </button>
            </div>
          </article>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  formatWardRoundShortTime,
  type ClinicalTimerItem,
  type NewAbnormalAlertItem,
  type PlanTrackingGroup,
  type PlanTrackingItem,
  type RoundSource,
} from '@/services/ward-round-service'
import type {
  DischargeHandoffSupplement,
  WardRoundHandoffNote,
} from './ai-clinical-doc/useClinicalCockpitSession'

const props = defineProps<{
  timers: readonly ClinicalTimerItem[]
  planTracking?: PlanTrackingGroup
  alerts: readonly NewAbnormalAlertItem[]
  dataUpdatedAt?: string
  verifiedPlanIds?: readonly string[]
  allowVerify?: boolean
  enableHandoff?: boolean
  mdtFollowupItems?: readonly WardRoundHandoffNote[]
}>()

const emit = defineEmits<{
  open: [documentId: string]
  'toggle-verify': [itemId: string]
  'send-to-mdt': [points: string[]]
  'send-to-discharge': [items: DischargeHandoffSupplement[]]
  'dismiss-mdt-followups': []
}>()

const activeTab = ref<'plans' | 'alerts'>('plans')

watch(
  () => props.dataUpdatedAt,
  () => {
    activeTab.value = 'plans'
  },
)

const todayPlans = computed(() => props.planTracking?.today_followup ?? [])
const tomorrowPlans = computed(() => props.planTracking?.tomorrow_plan ?? [])
const mdtHandoffCandidates = computed<string[]>(() => {
  const candidates: string[] = []
  for (const alert of props.alerts.slice(0, 3)) {
    candidates.push(`${alert.category_label}：${alert.title}（${alert.summary}）`)
  }
  for (const item of todayPlans.value) {
    if (!isVerified(item.item_id) && item.status !== 'evidence_matched') {
      candidates.push(`待跟进：${item.text}（${item.status_label}）`)
    }
  }
  if (!candidates.length && todayPlans.value.length) {
    candidates.push(todayPlans.value[0].text)
  }
  return candidates.slice(0, 5)
})
const dischargeHandoffCandidates = computed<DischargeHandoffSupplement[]>(() => {
  const items: DischargeHandoffSupplement[] = []
  for (const plan of [...todayPlans.value, ...tomorrowPlans.value]) {
    if (!isVerified(plan.item_id)) {
      items.push({
        id: `wr-plan-${plan.item_id}`,
        text: `查房待跟进/复查计划：${plan.text}（当前状态：${plan.status_label}）`,
        category: 'pending_intent',
        sourceLabel: '查房计划追踪',
      })
    }
  }
  for (const alert of props.alerts.slice(0, 3)) {
    if (alert.category === 'pathology' || alert.category === 'micro_culture' || alert.category === 'consultation_opinion') {
      items.push({
        id: `wr-alert-${alert.alert_id}`,
        text: `${alert.category_label}提醒：${alert.title} — ${alert.summary}`,
        category: 'pending_intent',
        sourceLabel: '查房新增异常',
      })
    }
  }
  return items.slice(0, 8)
})
const canSendToMdt = computed(() => mdtHandoffCandidates.value.length > 0)
const canSendToDischarge = computed(() => dischargeHandoffCandidates.value.length > 0)
const hasTrackerOrAlerts = computed(
  () => todayPlans.value.length > 0 || tomorrowPlans.value.length > 0 || props.alerts.length > 0,
)
const hasAnyCockpitContent = computed(
  () =>
    props.timers.length > 0 ||
    hasTrackerOrAlerts.value ||
    Boolean(props.mdtFollowupItems?.length),
)

const verifiedSet = computed(() => new Set(props.verifiedPlanIds ?? []))

function isVerified(itemId: string): boolean {
  return verifiedSet.value.has(itemId)
}

function displayStatusLabel(item: PlanTrackingItem): string {
  if (isVerified(item.item_id)) return '医生已核实'
  return item.status_label
}

function statusBadgeClass(item: PlanTrackingItem): string {
  if (isVerified(item.item_id)) return 'wrc-state-badge--verified'
  switch (item.status) {
    case 'evidence_matched':
      return 'wrc-state-badge--matched'
    case 'ordered_pending_result':
      return 'wrc-state-badge--pending'
    default:
      return 'wrc-state-badge--unmatched'
  }
}

function alertBadgeClass(category: NewAbnormalAlertItem['category']): string {
  if (category === 'critical_value') return 'wrc-state-badge--danger'
  if (category === 'pathology' || category === 'micro_culture') return 'wrc-state-badge--pending'
  if (category === 'consultation_opinion') return 'wrc-state-badge--matched'
  return 'wrc-state-badge--upcoming'
}

function firstDocId(sources: readonly RoundSource[]): string {
  return sources.find((s) => Boolean(s.document_id))?.document_id ?? ''
}

function openFirstDoc(sources: readonly RoundSource[]) {
  const docId = firstDocId(sources)
  if (docId) emit('open', docId)
}

function handleSendAllToMdt() {
  if (mdtHandoffCandidates.value.length) {
    emit('send-to-mdt', mdtHandoffCandidates.value)
  }
}

function handleSendAllToDischarge() {
  if (dischargeHandoffCandidates.value.length) {
    emit('send-to-discharge', dischargeHandoffCandidates.value)
  }
}
</script>

<style scoped src="../styles/ward-round.css"></style>
