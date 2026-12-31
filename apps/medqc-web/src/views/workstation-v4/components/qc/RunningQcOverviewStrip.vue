<template>
  <section
    class="mq-card running-qc-overview"
    aria-label="运行病历质控概览"
    data-testid="running-qc-overview-strip"
    :aria-busy="loading"
  >
    <header class="running-qc-overview__head">
      <div class="running-qc-overview__title-group">
        <div class="running-qc-overview__title-row">
          <h2 class="running-qc-overview__title">
            本轮概览
          </h2>
          <span
            class="mq-status"
            :class="taskStatusPresentation.statusClass"
            data-testid="running-qc-task-status"
          >
            {{ taskStatusPresentation.label }}
          </span>
          <span
            v-if="triggerModeLabel"
            class="running-qc-pill running-qc-pill--info"
          >
            {{ triggerModeLabel }}
          </span>
          <span
            v-if="overview?.qc_date"
            class="running-qc-pill"
          >
            质控日 {{ overview.qc_date }}
          </span>
        </div>
        <div class="running-qc-overview__meta-strip">
          <span class="running-qc-overview__meta-item">
            最近质控 <strong>{{ formatRunningQcTimestamp(overview?.latest_qc_time) }}</strong>
          </span>
          <span class="running-qc-overview__meta-item">
            评价截止 <strong>{{ formatRunningQcTimestamp(overview?.evaluation_cutoff) }}</strong>
          </span>
          <span class="running-qc-overview__meta-item">
            数据截止 <strong>{{ formatRunningQcTimestamp(overview?.data_cutoff_time) }}</strong>
          </span>
          <span
            v-if="canViewSchedule && overview?.schedule"
            class="running-qc-overview__meta-item"
          >
            定时任务
            <strong>
              {{
                overview.schedule.enabled
                  ? `${overview.schedule.run_time} 执行`
                  : `已关闭`
              }}
            </strong>
          </span>
        </div>
      </div>

      <div class="running-qc-overview__actions">
        <button
          type="button"
          class="mq-btn running-qc-overview__action-btn"
          data-testid="running-qc-rules-matrix-trigger"
          @click="openRulesMatrixModal"
        >
          <MqIcon
            name="rules"
            :size="15"
          />
          规则说明
        </button>
        <button
          v-if="canViewSchedule"
          type="button"
          class="mq-btn running-qc-overview__action-btn"
          data-testid="running-qc-schedule-trigger"
          @click="openScheduleModal"
        >
          <MqIcon
            name="task"
            :size="15"
          />
          {{ canManageSchedule ? '定时配置' : '查看排程' }}
        </button>
      </div>
    </header>

    <div
      class="running-qc-overview__metrics"
      data-testid="running-qc-overview-metrics"
    >
      <article
        v-for="metric in visibleMetrics"
        :key="metric.key"
        class="running-qc-metric-card"
        :class="`running-qc-metric-card--${metric.cardTone}`"
        :data-testid="`running-qc-metric-${metric.key}`"
      >
        <div class="running-qc-metric-card__top">
          <span class="running-qc-metric-card__label">{{ metric.label }}</span>
          <MqIconTile
            class="running-qc-metric-icon"
            :name="metric.icon"
            :tone="metric.iconTone"
            :size="32"
            :icon-size="18"
          />
        </div>
        <div class="running-qc-metric-card__value-row">
          <strong class="running-qc-metric-card__value">
            {{ overview && !hideMetricsForUnavailableSource ? metric.value : '—' }}
          </strong>
          <span class="running-qc-metric-card__unit">{{ metric.unit }}</span>
        </div>
      </article>
    </div>

    <div
      v-if="
        sourceUnavailableBanner ||
          failedScheduledRetryAttempt ||
          recheckSummary ||
          showTrialNotice ||
          visibleWarnings.length > 0
      "
      class="running-qc-overview__banners"
    >
      <div
        v-if="sourceUnavailableBanner"
        class="running-qc-banner running-qc-banner--danger"
        role="alert"
        data-testid="running-qc-source-unavailable-banner"
      >
        <span class="running-qc-banner__badge">独立在院数据源不可用</span>
        <span class="running-qc-banner__body">{{ sourceUnavailableBanner }}</span>
      </div>
      <div
        v-if="failedScheduledRetryAttempt"
        class="running-qc-banner running-qc-banner--danger"
        role="alert"
        data-testid="running-qc-failed-retry-banner"
      >
        <span class="running-qc-banner__badge">最新定时重试失败 · 仍展示当日有效正式批次</span>
        <span class="running-qc-banner__body">
          当日有效正式批次（状态：{{ taskStatusPresentation.label }}）保持不变，后续定时重试失败未覆盖原有效结果
          <template v-if="failedScheduledRetryAttempt.attempted_at">
            · 重试时间 {{ formatRunningQcTimestamp(failedScheduledRetryAttempt.attempted_at) }}
          </template>
          <template v-if="!confirmedResultsOnly && failedScheduledRetryAttempt.error_summary">
            （{{ failedScheduledRetryAttempt.error_summary }}）
          </template>
        </span>
      </div>
      <div
        v-if="recheckSummary && recheckSummary.completedCases > 0"
        class="running-qc-banner running-qc-banner--info"
        role="status"
        data-testid="running-qc-recheck-summary-note"
      >
        <span class="running-qc-banner__badge">同日手动复查最新动态</span>
        <span class="running-qc-banner__body">
          当日冻结统计保持不变；已完成手动补充复查 {{ recheckSummary.completedCases }} 份
          <template v-if="recheckSummary.resolvedToZeroCases > 0">
            （其中 {{ recheckSummary.resolvedToZeroCases }} 份复查后已闭环）
          </template>
          <template v-if="recheckSummary.failedCases > 0">
            ；另有 {{ recheckSummary.failedCases }} 份手动复查失败（未计入已完成复查）
          </template>
          <template v-if="recheckSummary.latestValidAt">
            · 最近复查 {{ formatRunningQcTimestamp(recheckSummary.latestValidAt) }}
          </template>
        </span>
      </div>
      <div
        v-else-if="recheckSummary"
        class="running-qc-banner running-qc-banner--danger"
        role="alert"
        data-testid="running-qc-recheck-summary-note"
      >
        <span class="running-qc-banner__badge">同日手动复查失败</span>
        <span class="running-qc-banner__body">
          当日冻结统计保持不变；最近手动复查失败{{ recheckSummary.failedCases > 0 ? ` ${recheckSummary.failedCases} 份` : '' }}（未计入已完成复查）
          <template v-if="recheckSummary.latestAttemptAt">
            · 尝试时间 {{ formatRunningQcTimestamp(recheckSummary.latestAttemptAt) }}
          </template>
        </span>
      </div>
      <div
        v-if="showTrialNotice"
        class="running-qc-banner running-qc-banner--info"
        role="note"
        data-testid="running-qc-trial-notice"
      >
        <span class="running-qc-banner__badge">试评</span>
        <span class="running-qc-banner__body">推定在院病历仅供试评，不计入正式评分和科室排名。</span>
      </div>
      <div
        v-for="(warning, idx) in visibleWarnings"
        :key="`${idx}-${warning}`"
        class="running-qc-banner running-qc-banner--warning"
        role="status"
        data-testid="running-qc-data-warning"
      >
        <span class="running-qc-banner__badge">提示</span>
        <span class="running-qc-banner__body">{{ warning }}</span>
      </div>
    </div>

    <!-- 凌晨定时配置弹窗 -->
    <Modal
      v-model:open="scheduleModalOpen"
      :footer="null"
      :width="560"
      wrap-class-name="mq-modal"
      destroy-on-close
    >
      <div data-testid="running-qc-schedule-modal">
        <div class="running-qc-modal-head">
          <MqIconTile
            name="task"
            tone="brand"
            :size="42"
            :icon-size="22"
          />
          <div class="running-qc-modal-head__copy">
            <h3 class="running-qc-modal-head__title">
              凌晨自动运行质控定时配置
            </h3>
            <p class="running-qc-modal-head__desc">
              按北京时间（Asia/Shanghai）冻结在院名单、评价截止时刻与规则版本，不遗漏长期住院患者。
            </p>
          </div>
        </div>

        <div
          v-if="!canEditSchedule"
          class="running-qc-banner running-qc-banner--warning"
          style="margin-bottom: var(--mq-space-3)"
          data-testid="running-qc-schedule-readonly-tip"
        >
          <span class="running-qc-banner__badge">只读模式</span>
          <span class="running-qc-banner__body">{{ scheduleReadonlyReason }}</span>
        </div>

        <div
          v-if="scheduleNotice"
          class="running-qc-banner"
          :class="scheduleNoticeTone === 'error' ? 'running-qc-banner--danger' : 'running-qc-banner--info'"
          style="margin-bottom: var(--mq-space-3)"
          role="status"
        >
          <span class="running-qc-banner__body">{{ scheduleNotice }}</span>
        </div>

        <Spin :spinning="scheduleLoading">
          <div class="mq-soft running-qc-modal-summary">
            <div class="running-qc-switch-row">
              <div class="mq-field">
                <span class="mq-field__label">启用每日凌晨自动运行质控</span>
                <span class="mq-field__hint">默认关闭；仅在医院完成数据同步与审批后按需开启。</span>
              </div>
              <Switch
                v-model:checked="scheduleForm.enabled"
                :disabled="!canEditSchedule || scheduleSaving"
                data-testid="running-qc-schedule-enabled-switch"
              />
            </div>

            <div class="running-qc-form-grid">
              <label class="mq-field">
                <span class="mq-field__label">执行时区</span>
                <input
                  v-model="scheduleForm.timezone"
                  type="text"
                  class="mq-input mq-mono"
                  disabled
                >
              </label>
              <label class="mq-field">
                <span class="mq-field__label">冻结评价截止时刻</span>
                <input
                  v-model="scheduleForm.evaluation_cutoff_time"
                  type="time"
                  class="mq-input mq-mono"
                  :disabled="!canEditSchedule || scheduleSaving"
                  data-testid="running-qc-schedule-cutoff-input"
                >
                <span class="mq-field__hint">默认 00:00（冻结当日零点前已同步在院资料）</span>
              </label>
              <label class="mq-field">
                <span class="mq-field__label">每日启动执行时间</span>
                <input
                  v-model="scheduleForm.run_time"
                  type="time"
                  class="mq-input mq-mono"
                  :disabled="!canEditSchedule || scheduleSaving"
                  data-testid="running-qc-schedule-runtime-input"
                >
                <span class="mq-field__hint">默认 02:00（避开白天诊疗与数据同步高峰）</span>
              </label>
              <div class="mq-field">
                <span class="mq-field__label">下次计划 / 最近执行</span>
                <span class="mq-field__hint">
                  下次计划：{{ formatRunningQcTimestamp(scheduleDetail?.next_due) }}
                </span>
                <span class="mq-field__hint">
                  最近状态：{{ scheduleDetail?.last_run_status || '暂无定时执行记录' }}
                </span>
              </div>
            </div>
          </div>
        </Spin>

        <div class="running-qc-modal-footer">
          <button
            type="button"
            class="mq-btn"
            @click="scheduleModalOpen = false"
          >
            {{ canEditSchedule ? '取消' : '关闭' }}
          </button>
          <button
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="!canEditSchedule || scheduleLoading || scheduleSaving"
            data-testid="running-qc-schedule-save"
            @click="saveScheduleConfig"
          >
            {{ scheduleSaving ? '正在保存…' : '保存定时配置' }}
          </button>
        </div>
      </div>
    </Modal>

    <!-- 规则说明只读弹窗 -->
    <Modal
      v-model:open="rulesModalOpen"
      :footer="null"
      :width="820"
      wrap-class-name="mq-modal"
      destroy-on-close
    >
      <div data-testid="running-qc-rules-matrix-modal">
        <div class="running-qc-modal-head">
          <MqIconTile
            name="rules"
            tone="brand"
            :size="42"
            :icon-size="22"
          />
          <div class="running-qc-modal-head__copy">
            <h3 class="running-qc-modal-head__title">
              55条启用规则运行质控适配说明
            </h3>
            <p class="running-qc-modal-head__desc">
              严格保留55条正式启用规则与28条暂停规则口径；E组6条终末专属规则不纳入常规运行质控及运行评分分母。
            </p>
          </div>
        </div>

        <div
          v-if="rulesError"
          class="running-qc-banner running-qc-banner--danger"
          style="margin-bottom: var(--mq-space-3)"
        >
          <span class="running-qc-banner__body">{{ rulesError }}</span>
        </div>

        <Spin :spinning="rulesLoading">
          <div
            v-if="rulesMatrix"
            class="running-qc-matrix-summary"
          >
            <span class="running-qc-pill running-qc-pill--info">
              启用规则 {{ rulesMatrix.summary?.total_active_rules ?? rulesMatrix.items.length }} 条
            </span>
            <span class="running-qc-pill running-qc-pill--success">
              运行可执行 {{ rulesMatrix.summary?.executable_count ?? executableRuleCount }} 条
            </span>
            <span class="running-qc-pill">
              E组终末专属 {{ rulesMatrix.summary?.terminal_only_count ?? terminalOnlyRuleCount }} 条
            </span>
            <span
              v-if="(rulesMatrix.summary?.blocked_count ?? blockedRuleCount) > 0"
              class="running-qc-pill running-qc-pill--warning"
            >
              数据/链路待补齐 {{ rulesMatrix.summary?.blocked_count ?? blockedRuleCount }} 条
            </span>
          </div>

          <div
            class="mq-segmented mq-segmented--sm"
            style="margin-bottom: var(--mq-space-3)"
            role="group"
            aria-label="按规则分组筛选"
          >
            <button
              v-for="groupOpt in RULE_GROUP_OPTIONS"
              :key="groupOpt.value"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': activeRuleGroup === groupOpt.value }"
              @click="activeRuleGroup = groupOpt.value"
            >
              {{ groupOpt.label }}
            </button>
          </div>

          <div class="running-qc-matrix-table-wrap">
            <table class="mq-table">
              <thead>
                <tr>
                  <th>规则编号</th>
                  <th>规则名称</th>
                  <th>分组</th>
                  <th>运行态适配</th>
                  <th>说明 / 依赖契约</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="rule in filteredMatrixItems"
                  :key="rule.rule_id"
                >
                  <td class="mq-mono">
                    {{ rule.rule_id }}
                  </td>
                  <td>{{ rule.rule_name || rule.qc_point || '—' }}</td>
                  <td>{{ rule.group }} 组</td>
                  <td>
                    <span
                      class="mq-status"
                      :class="ruleStatusClass(rule.running_status)"
                    >
                      {{ ruleStatusLabel(rule.running_status) }}
                    </span>
                  </td>
                  <td>{{ rule.block_reason || rule.note || (rule.source_keys?.join('、') || '—') }}</td>
                </tr>
                <tr v-if="!rulesLoading && filteredMatrixItems.length === 0">
                  <td colspan="5">
                    当前分组暂无规则记录
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </Spin>

        <div
          class="running-qc-modal-footer"
          style="grid-template-columns: minmax(0, 1fr)"
        >
          <button
            type="button"
            class="mq-btn"
            @click="rulesModalOpen = false"
          >
            关闭
          </button>
        </div>
      </div>
    </Modal>
  </section>
</template>

<script setup lang="ts">
import { Modal, Spin, Switch } from 'ant-design-vue'
import { computed, reactive, ref } from 'vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import type { MqIconName, MqIconTone } from '@/components/icons/mqIcons'
import {
  fetchRunningQcSchedule,
  fetchRunningRulesMatrix,
  formatRunningQcTimestamp,
  updateRunningQcSchedule,
  type RunningQcOverview,
  type RunningQcScheduleConfig,
  type RunningRuleMatrixItem,
  type RunningRulesMatrixResponse,
} from '@/services/running-qc-service'

const props = withDefaults(
  defineProps<{
    overview: RunningQcOverview | null
    loading?: boolean
    confirmedResultsOnly?: boolean
    canManageSchedule?: boolean
    canViewSchedule?: boolean
    readonlyScheduleHint?: string
  }>(),
  {
    loading: false,
    confirmedResultsOnly: false,
    canManageSchedule: false,
    canViewSchedule: true,
    readonlyScheduleHint: '仅医院系统管理员可修改凌晨定时配置，演示账号与非管理角色仅支持只读查看。',
  },
)

const emit = defineEmits<{
  'schedule-updated': [config: RunningQcScheduleConfig]
}>()

interface OverviewMetricCard {
  key: string
  label: string
  value: number
  unit: string
  icon: MqIconName
  iconTone: MqIconTone
  cardTone: 'neutral' | 'info' | 'success' | 'warning' | 'danger'
}

const visibleMetrics = computed<OverviewMetricCard[]>(() => {
  const counts = props.overview?.counts
  const enrolled = counts?.enrolled_cases ?? 0
  const confirmedCases = counts?.confirmed_issue_cases ?? 0
  const newIssues = counts?.new_issues ?? 0
  const persistingIssues = counts?.persisting_issues ?? 0
  const rectifiedIssues = counts?.rectified_issues ?? 0
  const abnormal = counts?.uncompleted_or_abnormal ?? 0

  const list: OverviewMetricCard[] = [
    {
      key: 'enrolled',
      label: '纳入病历',
      value: enrolled,
      unit: '份',
      icon: 'stack',
      iconTone: enrolled > 0 ? 'brand' : 'neutral',
      cardTone: enrolled > 0 ? 'info' : 'neutral',
    },
    {
      key: 'confirmed_cases',
      label: '有问题病历',
      value: confirmedCases,
      unit: '份',
      icon: 'issue',
      iconTone: confirmedCases > 0 ? 'danger' : 'neutral',
      cardTone: confirmedCases > 0 ? 'danger' : 'neutral',
    },
    {
      key: 'new_issues',
      label: '当日新增',
      value: newIssues,
      unit: '项',
      icon: 'running',
      iconTone: newIssues > 0 ? 'danger' : 'neutral',
      cardTone: newIssues > 0 ? 'danger' : 'neutral',
    },
    {
      key: 'persisting_issues',
      label: '持续问题',
      value: persistingIssues,
      unit: '项',
      icon: 'history',
      iconTone: persistingIssues > 0 ? 'warning' : 'neutral',
      cardTone: persistingIssues > 0 ? 'warning' : 'neutral',
    },
    {
      key: 'rectified_issues',
      label: '当日整改',
      value: rectifiedIssues,
      unit: '项',
      icon: 'success',
      iconTone: rectifiedIssues > 0 ? 'success' : 'neutral',
      cardTone: rectifiedIssues > 0 ? 'success' : 'neutral',
    },
  ]

  if (!props.confirmedResultsOnly) {
    list.push({
      key: 'uncompleted_or_abnormal',
      label: '未完成及异常',
      value: abnormal,
      unit: '项',
      icon: 'tech_error',
      iconTone: abnormal > 0 ? 'warning' : 'neutral',
      cardTone: abnormal > 0 ? 'warning' : 'neutral',
    })
  }

  return list
})

const sourceUnavailableBanner = computed(() => {
  if (props.overview?.source_unavailable !== true) return ''
  return (
    String(props.overview?.source_error_message || '').trim() ||
    '独立在院数据源暂不可用，当前未回退出院库，运行质控指标暂不可用。'
  )
})

const hideMetricsForUnavailableSource = computed(
  () =>
    props.overview?.source_unavailable === true &&
    props.overview?.has_official_daily_batch !== true &&
    Number(props.overview?.counts?.enrolled_cases ?? 0) === 0,
)

const taskStatusPresentation = computed(() => {
  const status = String(props.overview?.task_status || '').trim().toLowerCase()
  if (status === 'source_unavailable' || (props.overview?.source_unavailable === true && !props.overview?.has_official_daily_batch)) {
    return { label: '数据源不可用', statusClass: 'mq-status--danger' }
  }
  if (status === 'completed' || status === 'ready' || status === 'succeeded') {
    return { label: '本轮已完成', statusClass: 'mq-status--success' }
  }
  if (status === 'running' || status === 'in_progress' || status === 'queued') {
    return { label: '质控执行中', statusClass: 'mq-status--info' }
  }
  if (status === 'partial_failed' || status === 'partial') {
    return {
      label: props.confirmedResultsOnly ? '部分结果已更新' : '部分异常完成',
      statusClass: 'mq-status--warning',
    }
  }
  if (status === 'failed' || status === 'error') {
    return {
      label: props.confirmedResultsOnly ? '暂未生成新结果' : '执行异常',
      statusClass: 'mq-status--danger',
    }
  }
  return { label: status ? status : '待执行', statusClass: '' }
})

const triggerModeLabel = computed(() => {
  const mode = String(props.overview?.trigger_mode || '').trim().toLowerCase()
  if (mode === 'scheduled') return '凌晨自动批量'
  if (mode === 'manual') return '手动复查'
  return ''
})

// 只合并已知的重复系统通知，保留其他来源和执行异常的原始提示。
const trialNotices = new Set([
  '包含隔离试评队列（HIGH），统计与正式在院队列严格分开。',
  '当前包含高可信推定在院（HIGH）试评病历，仅用于隔离试评，不计入正式质控评分与科室排名。',
])
const warnings = computed(() => [...new Set(
  (props.overview?.data_warnings || []).map((item) => item.trim()).filter(Boolean),
)])
const showTrialNotice = computed(() =>
  Boolean(props.overview?.trial_only_notice) || warnings.value.some((text) => trialNotices.has(text)),
)
const visibleWarnings = computed(() => warnings.value.filter((text) => !trialNotices.has(text)))

const failedScheduledRetryAttempt = computed(() => {
  const attempt = props.overview?.latest_scheduled_attempt
  const attemptStatus = String(attempt?.task_status || '').trim().toLowerCase()
  const isFailedRetry =
    props.overview?.has_failed_scheduled_retry === true ||
    (Boolean(attempt) &&
      (attemptStatus === 'failed' || attemptStatus === 'error') &&
      attempt?.is_official_batch === false)
  if (!isFailedRetry) return null
  return (
    attempt ?? {
      qc_date: props.overview?.qc_date ?? null,
      task_status: 'failed',
      is_official_batch: false,
      overrode_official_batch: false,
      attempted_at: null,
      error_summary: null,
    }
  )
})

const recheckSummary = computed(() => {
  const raw = props.overview?.latest_recheck_summary
  if (!raw) return null
  const completedCases = Math.max(0, Number(raw.completed_cases ?? raw.updated_cases ?? 0))
  const failedCases = Math.max(0, Number(raw.failed_cases ?? 0))
  const resolvedToZeroCases = Math.max(0, Number(raw.resolved_to_zero_cases ?? 0))
  const rectifiedCases = Math.max(0, Number(raw.rectified_cases ?? 0))
  const latestAttemptStatus = String(raw.latest_attempt_status || '').trim().toLowerCase()
  const latestValidAt = raw.latest_valid_recheck_at ?? raw.latest_recheck_at ?? null
  const latestAttemptAt = raw.latest_attempt_at ?? null
  if (completedCases <= 0 && failedCases <= 0 && latestAttemptStatus !== 'failed') {
    return null
  }
  return {
    completedCases,
    failedCases,
    resolvedToZeroCases,
    rectifiedCases,
    latestAttemptStatus,
    latestValidAt,
    latestAttemptAt,
  }
})

/* ---------- 凌晨定时配置弹窗 ---------- */
const scheduleModalOpen = ref(false)
const scheduleLoading = ref(false)
const scheduleSaving = ref(false)
const scheduleNotice = ref('')
const scheduleNoticeTone = ref<'info' | 'error'>('info')
const scheduleDetail = ref<RunningQcScheduleConfig | null>(null)
const scheduleForm = reactive({
  enabled: false,
  timezone: 'Asia/Shanghai',
  evaluation_cutoff_time: '00:00',
  run_time: '02:00',
})

const canEditSchedule = computed(() => {
  if (!props.canManageSchedule) return false
  if (scheduleDetail.value && scheduleDetail.value.can_edit === false) return false
  return true
})

const scheduleReadonlyReason = computed(
  () => scheduleDetail.value?.readonly_reason || props.readonlyScheduleHint,
)

function applyScheduleToForm(config?: RunningQcScheduleConfig | null) {
  scheduleForm.enabled = Boolean(config?.enabled)
  scheduleForm.timezone = config?.timezone || 'Asia/Shanghai'
  scheduleForm.evaluation_cutoff_time = config?.evaluation_cutoff_time || '00:00'
  scheduleForm.run_time = config?.run_time || '02:00'
}

async function openScheduleModal() {
  scheduleModalOpen.value = true
  scheduleNotice.value = ''
  scheduleNoticeTone.value = 'info'
  scheduleDetail.value = props.overview?.schedule ?? null
  applyScheduleToForm(scheduleDetail.value)
  if (!props.canViewSchedule) return
  scheduleLoading.value = true
  try {
    const res = await fetchRunningQcSchedule()
    if (res.success && res.data) {
      scheduleDetail.value = res.data
      applyScheduleToForm(res.data)
    } else if (!scheduleDetail.value && res.message) {
      scheduleNoticeTone.value = 'error'
      scheduleNotice.value = res.message
    }
  } finally {
    scheduleLoading.value = false
  }
}

async function saveScheduleConfig() {
  if (!canEditSchedule.value || scheduleSaving.value) return
  scheduleSaving.value = true
  scheduleNotice.value = ''
  try {
    const existingMaxRecords = Number(scheduleDetail.value?.max_records ?? 0)
    const res = await updateRunningQcSchedule({
      enabled: scheduleForm.enabled,
      timezone: scheduleForm.timezone || 'Asia/Shanghai',
      evaluation_cutoff_time: scheduleForm.evaluation_cutoff_time || '00:00',
      run_time: scheduleForm.run_time || '02:00',
      ...(existingMaxRecords > 1000 ? { max_records: existingMaxRecords } : {}),
    })
    if (!res.success || !res.data) {
      scheduleNoticeTone.value = 'error'
      scheduleNotice.value = res.message || '保存定时配置失败'
      return
    }
    scheduleDetail.value = res.data
    applyScheduleToForm(res.data)
    scheduleNoticeTone.value = 'info'
    scheduleNotice.value = '凌晨定时配置已更新。'
    emit('schedule-updated', res.data)
  } finally {
    scheduleSaving.value = false
  }
}

/* ---------- 规则说明只读弹窗 ---------- */
const RULE_GROUP_OPTIONS = [
  { value: 'ALL', label: '全部' },
  { value: 'A', label: 'A组' },
  { value: 'B', label: 'B组' },
  { value: 'C', label: 'C组' },
  { value: 'D', label: 'D组' },
  { value: 'E', label: 'E组（仅终末）' },
] as const

const rulesModalOpen = ref(false)
const rulesLoading = ref(false)
const rulesError = ref('')
const rulesMatrix = ref<RunningRulesMatrixResponse | null>(null)
const activeRuleGroup = ref<string>('ALL')

const filteredMatrixItems = computed<RunningRuleMatrixItem[]>(() => {
  const items = rulesMatrix.value?.items ?? []
  if (activeRuleGroup.value === 'ALL') return items
  return items.filter((item) => String(item.group || '').toUpperCase() === activeRuleGroup.value)
})

const executableRuleCount = computed(
  () => (rulesMatrix.value?.items ?? []).filter((item) => item.executable_in_running).length,
)
const terminalOnlyRuleCount = computed(
  () =>
    (rulesMatrix.value?.items ?? []).filter(
      (item) => item.running_status === 'terminal_only' || item.group === 'E',
    ).length,
)
const blockedRuleCount = computed(
  () => (rulesMatrix.value?.items ?? []).filter((item) => item.running_status === 'blocked').length,
)

function ruleStatusLabel(status: string): string {
  switch (status) {
    case 'adapted':
      return '运行可执行'
    case 'adapted_with_contract':
      return '契约适配可执行'
    case 'blocked':
      return '数据/链路待补齐'
    case 'terminal_only':
      return '仅终末（排除）'
    default:
      return status || '待核实'
  }
}

function ruleStatusClass(status: string): string {
  switch (status) {
    case 'adapted':
      return 'mq-status--success'
    case 'adapted_with_contract':
      return 'mq-status--info'
    case 'blocked':
      return 'mq-status--warning'
    default:
      return ''
  }
}

async function openRulesMatrixModal() {
  rulesModalOpen.value = true
  activeRuleGroup.value = 'ALL'
  if (rulesMatrix.value) return
  rulesLoading.value = true
  rulesError.value = ''
  try {
    const res = await fetchRunningRulesMatrix()
    if (res.success && res.data) {
      rulesMatrix.value = res.data
    } else {
      rulesError.value = res.message || '读取55条规则适配矩阵失败'
    }
  } finally {
    rulesLoading.value = false
  }
}
</script>

<style scoped src="../../styles/running-qc-workbench.css"></style>
