<template>
  <section
    class="mq-card rqa-panel"
    aria-label="运行质控逐级下钻明细"
    data-testid="running-qc-analytics-drilldown"
  >
    <div class="rqa-panel__head">
      <div>
        <h3 class="rqa-panel__title">
          患者与具体质控问题明细
        </h3>
        <span class="rqa-panel__hint">
          共 {{ data?.patient_count ?? 0 }} 例患者 · {{ data?.total ?? 0 }} 项问题（点击患者可聚焦其具体缺陷、原文证据与整改建议）
        </span>
      </div>

      <div class="rqa-toolbar-right">
        <div
          class="mq-segmented mq-segmented--sm"
          role="group"
          aria-label="问题状态筛选"
        >
          <button
            v-for="tab in visibleStateTabs"
            :key="tab.value"
            type="button"
            class="mq-segmented__item"
            :class="{ 'is-active': issueState === tab.value }"
            :data-testid="`rqa-drill-state-${tab.value}`"
            @click="emit('update:issueState', tab.value)"
          >
            {{ tab.label }}
          </button>
        </div>
        <button
          v-if="selectedVisitId"
          type="button"
          class="mq-btn"
          data-testid="rqa-drill-clear-patient"
          @click="emit('select-patient', null)"
        >
          显示全部患者
        </button>
      </div>
    </div>

    <Alert
      v-if="error"
      type="error"
      :message="error"
      show-icon
    />

    <Spin
      v-else
      :spinning="loading"
      tip="正在加载下钻患者与问题明细…"
    >
      <div
        v-if="data && data.items.length > 0"
        class="rqa-drill-split"
      >
        <div
          class="rqa-patient-list"
          aria-label="涉及患者列表"
          data-testid="rqa-drill-patients"
        >
          <button
            v-for="patient in data.patients"
            :key="`${patient.institute_id}|${patient.patient_id}|${patient.visit_id}`"
            type="button"
            class="rqa-patient-card"
            :class="{ 'is-active': selectedVisitId === patient.visit_id }"
            :data-testid="`rqa-drill-patient-${patient.visit_id}`"
            @click="emit('select-patient', patient)"
          >
            <div class="rqa-patient-card__top">
              <strong>
                {{ patient.bed_no ? `${patient.bed_no}床 · ` : '' }}{{ patient.patient_name || patient.visit_id }}
              </strong>
              <span class="rqa-pill rqa-pill--danger">
                {{ patient.issue_count }} 项
              </span>
            </div>
            <div class="rqa-patient-card__meta">
              <span class="mq-mono">{{ patient.inpat_no || patient.visit_id }}</span>
              <span> · {{ patient.department }}</span>
              <span v-if="patient.attending_doctor"> · {{ patient.attending_doctor }}</span>
            </div>
            <div class="rqa-patient-card__meta">
              距最早发现 {{ patient.max_age_days }} 天 · 涉及 {{ patient.rule_ids.length }} 条规则
            </div>
          </button>
        </div>

        <div
          class="rqa-issue-list"
          aria-label="具体质控问题与原文证据"
          data-testid="rqa-drill-issues"
        >
          <article
            v-for="issue in displayedIssues"
            :key="issue.id"
            class="rqa-issue-card"
            data-testid="rqa-drill-issue-card"
          >
            <div class="rqa-issue-card__head">
              <div>
                <span class="mq-mono">{{ issue.rule_id }}</span>
                <strong style="margin-left: 6px">{{ issue.rule_name || '运行质控点' }}</strong>
                <span
                  v-if="issue.source_document"
                  class="rqa-pill"
                  style="margin-left: 6px"
                >
                  {{ issue.source_document }}
                </span>
              </div>
              <div class="rqa-chip-list">
                <span
                  class="rqa-pill"
                  :class="statePillClass(issue.issue_state)"
                >
                  {{ stateLabel(issue.issue_state) }}
                </span>
                <span
                  v-if="issue.issue_state === 'new' || issue.issue_state === 'persisting' || issue.issue_state === 'recurred'"
                  class="rqa-pill"
                  :class="issue.aging_bucket === 'over_7d' ? 'rqa-pill--danger' : 'rqa-pill--warning'"
                >
                  {{ issue.aging_bucket_label }}（距首次发现 {{ issue.age_days }} 天）
                </span>
                <span
                  v-if="issue.consecutive_days > 0"
                  class="rqa-pill"
                >
                  连续检出 {{ issue.consecutive_days }} 个质控日
                </span>
                <span
                  v-if="issue.historical_timeliness_defect && (issue.issue_state === 'rectified' || issue.missing_doc_resolved)"
                  class="rqa-pill rqa-pill--warning"
                >
                  曾超时已补写
                </span>
              </div>
            </div>

            <div class="rqa-patient-card__meta">
              患者：<strong>{{ issue.patient_name || issue.visit_id }}</strong>（{{ issue.inpat_no || issue.visit_id }}）
              · 冻结归属：{{ issue.department_display }} / {{ issue.doctor_display }}
              · 首次发现：{{ issue.first_seen_date }}
              · 业务日：{{ issue.qc_date }}
            </div>

            <div
              v-if="issue.summary_text"
              class="rqa-issue-card__box"
            >
              <strong>问题结论：</strong>{{ issue.summary_text }}
            </div>
            <div
              v-if="issue.evidence_excerpt"
              class="rqa-issue-card__box"
              data-testid="rqa-drill-evidence"
            >
              <strong>原文证据：</strong>{{ issue.evidence_excerpt }}
            </div>
            <div
              v-if="issue.remediation_suggestion"
              class="rqa-issue-card__box"
              data-testid="rqa-drill-suggestion"
            >
              <strong>整改建议：</strong>{{ issue.remediation_suggestion }}
            </div>
            <div
              v-if="!confirmedResultsOnly && issue.issue_state === 'unverifiable' && issue.unverifiable_cause_label"
              class="rqa-banner rqa-banner--warning"
            >
              <span class="rqa-banner__badge">暂无法复核</span>
              <span class="rqa-banner__body">
                {{ issue.unverifiable_cause_label }}（系统不直接认定为已整改）
              </span>
            </div>

            <div class="rqa-issue-card__actions">
              <button
                type="button"
                class="mq-btn mq-btn--primary"
                data-testid="rqa-drill-open-result"
                @click="emit('open-result', issue)"
              >
                查看完整质控结果
              </button>
              <button
                type="button"
                class="mq-btn"
                data-testid="rqa-drill-open-record"
                @click="emit('open-record', issue)"
              >
                查看病历原文
              </button>
            </div>
          </article>
        </div>
      </div>

      <Empty
        v-else
        :image="Empty.PRESENTED_IMAGE_SIMPLE"
        description="当前下钻条件下暂无符合的问题明细"
      />
    </Spin>
  </section>
</template>

<script setup lang="ts">
import { Alert, Empty, Spin } from 'ant-design-vue'
import { computed } from 'vue'
import type {
  RunningAnalyticsDrilldownIssue,
  RunningAnalyticsDrilldownPatient,
  RunningAnalyticsDrilldownResponse,
} from '@/services/running-qc-analytics-service'

const props = defineProps<{
  data: RunningAnalyticsDrilldownResponse | null
  loading: boolean
  error: string
  issueState: 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all'
  selectedVisitId: string
  confirmedResultsOnly: boolean
}>()

const emit = defineEmits<{
  (e: 'update:issueState', val: 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all'): void
  (e: 'select-patient', patient: RunningAnalyticsDrilldownPatient | null): void
  (e: 'open-result', issue: RunningAnalyticsDrilldownIssue): void
  (e: 'open-record', issue: RunningAnalyticsDrilldownIssue): void
}>()

const visibleStateTabs = computed(() => {
  const base: Array<{
    value: 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all'
    label: string
  }> = [
    { value: 'open', label: '未整改存量' },
    { value: 'new', label: '新增问题' },
    { value: 'persisting', label: '持续未整改' },
    { value: 'rectified', label: '已整改' },
  ]
  if (!props.confirmedResultsOnly) {
    base.push({ value: 'unverifiable', label: '暂无法复核' })
  }
  return base
})

const displayedIssues = computed(() => {
  const all = props.data?.items ?? []
  if (!props.selectedVisitId) return all
  return all.filter((i) => i.visit_id === props.selectedVisitId)
})

function stateLabel(state: string): string {
  const map: Record<string, string> = {
    new: '当日新增',
    recurred: '复发新增',
    persisting: '持续未整改',
    rectified: '已整改',
    unverifiable: '暂无法复核',
  }
  return map[state] ?? state
}

function statePillClass(state: string): string {
  if (state === 'new' || state === 'recurred') return 'rqa-pill--danger'
  if (state === 'persisting' || state === 'unverifiable') return 'rqa-pill--warning'
  if (state === 'rectified') return 'rqa-pill--success'
  return ''
}
</script>

<style scoped src="../../styles/running-qc-analytics.css" />
