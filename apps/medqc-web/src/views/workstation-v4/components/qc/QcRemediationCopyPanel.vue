<template>
  <section
    v-if="shouldShowPanel"
    class="qc-remediation-copy"
    :class="{
      'qc-remediation-copy--compact': compact,
      'qc-remediation-copy--dense': dense,
      'qc-remediation-copy--data-gap': isDataGapMode,
      'qc-remediation-copy--guidance': payload?.mode === 'guidance_only',
    }"
    data-testid="qc-remediation-copy-panel"
  >
    <div v-if="loading" class="qc-rc-state" data-testid="qc-remediation-copy-loading">
      正在加载修改建议与核对依据…
    </div>

    <div v-else-if="loadError" class="qc-rc-error" data-testid="qc-remediation-copy-error">
      <span>{{ loadError }}</span>
      <button type="button" class="qc-rc-link-btn" @click="fetchPayload">重试</button>
    </div>

    <template v-else-if="payload && payload.enabled && payload.available && payload.mode !== 'none'">
      <header class="qc-rc-head">
        <span class="qc-rc-title">
          {{ isDataGapMode ? '资料核实指引' : '修改与复制辅助' }}
        </span>
        <span v-if="badgeLabel" class="qc-rc-badge" :data-mode="payload.mode">
          {{ badgeLabel }}
        </span>
        <span
          v-if="materialSourceLabel"
          class="qc-rc-source-tag"
          data-testid="qc-remediation-copy-material-source"
        >
          {{ materialSourceLabel }}
        </span>
      </header>

      <!-- data_gap 状态：仅展示已有资料证明、尚缺资料、核实位置与依据，绝不提供草稿或复制按钮 -->
      <div
        v-if="isDataGapMode"
        class="qc-rc-data-gap"
        data-testid="qc-remediation-copy-data-gap"
      >
        <p
          v-if="payload.data_gap_guidance?.coverage_unproven_notice"
          class="qc-rc-notice qc-rc-notice--warn"
          data-testid="qc-remediation-copy-coverage-notice"
        >
          {{ payload.data_gap_guidance.coverage_unproven_notice }}
        </p>

        <div
          v-if="payload.data_gap_guidance?.proved_facts?.length"
          class="qc-rc-gap-section"
        >
          <strong class="qc-rc-section-label">已有资料可证明</strong>
          <ul class="qc-rc-list">
            <li
              v-for="(item, index) in payload.data_gap_guidance.proved_facts"
              :key="`proved-${index}`"
            >
              {{ item }}
            </li>
          </ul>
        </div>

        <div
          v-if="payload.data_gap_guidance?.missing_items?.length"
          class="qc-rc-gap-section"
        >
          <strong class="qc-rc-section-label">尚缺核实资料</strong>
          <ul class="qc-rc-list">
            <li
              v-for="(item, index) in payload.data_gap_guidance.missing_items"
              :key="`missing-${index}`"
            >
              {{ item }}
            </li>
          </ul>
        </div>

        <div
          v-if="payload.data_gap_guidance?.verify_locations?.length"
          class="qc-rc-gap-section"
        >
          <strong class="qc-rc-section-label">建议核实位置</strong>
          <ul class="qc-rc-list">
            <li
              v-for="(item, index) in payload.data_gap_guidance.verify_locations"
              :key="`verify-${index}`"
            >
              {{ item }}
            </li>
          </ul>
        </div>

        <p v-if="payload.guidance" class="qc-rc-guidance-text">
          {{ payload.guidance }}
        </p>

        <div
          v-if="payload.evidence_links.length"
          class="qc-rc-evidence-block"
          data-testid="qc-remediation-copy-evidence"
        >
          <strong class="qc-rc-section-label">{{ evidenceActionLabel }}</strong>
          <div class="qc-rc-evidence-chips">
            <button
              v-for="(ev, idx) in payload.evidence_links"
              :key="`gap-ev-${ev.source_ref || idx}-${idx}`"
              type="button"
              class="qc-rc-evidence-chip"
              :class="{ 'is-active': expandedEvidenceIndex === idx }"
              data-testid="qc-remediation-copy-evidence-btn"
              @click="handleEvidenceClick(ev, idx)"
            >
              {{ formatEvidenceLabel(ev, idx) }}
            </button>
          </div>
          <div
            v-if="activeEvidence"
            class="qc-rc-evidence-detail"
            data-testid="qc-remediation-copy-evidence-detail"
          >
            <div class="qc-rc-evidence-detail-meta">
              <span>{{ activeEvidence.source_label || activeEvidence.source_type || '来源依据' }}</span>
              <span v-if="activeEvidence.record_time">{{ activeEvidence.record_time }}</span>
              <span v-if="activeEvidence.field_path">{{ activeEvidence.field_path }}</span>
            </div>
            <p v-if="activeEvidence.excerpt" class="qc-rc-evidence-excerpt">
              {{ activeEvidence.excerpt }}
            </p>
          </div>
        </div>
      </div>

      <!-- non_compliant 状态：状态优先，展示修改位置、修改建议、查看依据及受控 A/B/C/D 交互 -->
      <div v-else class="qc-rc-body">
        <dl class="qc-rc-summary-grid">
          <div v-if="payload.target_location" class="qc-rc-summary-row">
            <dt>修改位置</dt>
            <dd data-testid="qc-remediation-copy-location">{{ payload.target_location }}</dd>
          </div>
          <div
            v-if="payload.guidance && !repeatedContentGuidance"
            class="qc-rc-summary-row"
          >
            <dt>修改建议</dt>
            <dd data-testid="qc-remediation-copy-guidance">{{ payload.guidance }}</dd>
          </div>
        </dl>

        <!-- 依据入口（查看依据 / 核对时间依据） -->
        <div
          v-if="payload.evidence_links.length"
          class="qc-rc-evidence-block"
          data-testid="qc-remediation-copy-evidence"
        >
          <strong class="qc-rc-section-label">{{ evidenceActionLabel }}</strong>
          <div class="qc-rc-evidence-chips">
            <button
              v-for="(ev, idx) in payload.evidence_links"
              :key="`ev-${ev.source_ref || idx}-${idx}`"
              type="button"
              class="qc-rc-evidence-chip"
              :class="{ 'is-active': expandedEvidenceIndex === idx }"
              data-testid="qc-remediation-copy-evidence-btn"
              @click="handleEvidenceClick(ev, idx)"
            >
              {{ formatEvidenceLabel(ev, idx) }}
            </button>
          </div>
          <div
            v-if="activeEvidence"
            class="qc-rc-evidence-detail"
            data-testid="qc-remediation-copy-evidence-detail"
          >
            <div class="qc-rc-evidence-detail-meta">
              <span>{{ activeEvidence.source_label || activeEvidence.source_type || '来源依据' }}</span>
              <span v-if="activeEvidence.record_time">{{ activeEvidence.record_time }}</span>
              <span v-if="activeEvidence.field_path">{{ activeEvidence.field_path }}</span>
            </div>
            <p v-if="activeEvidence.excerpt" class="qc-rc-evidence-excerpt">
              {{ activeEvidence.excerpt }}
            </p>
          </div>
        </div>

        <!-- C 组片段提示 -->
        <p
          v-if="snippetOnlyNotice"
          class="qc-rc-notice qc-rc-notice--info"
          data-testid="qc-remediation-copy-snippet-notice"
        >
          {{ snippetOnlyNotice }}
        </p>

        <!-- 规则安全警示 -->
        <ul
          v-if="payload.warnings.length"
          class="qc-rc-warnings"
          data-testid="qc-remediation-copy-warnings"
        >
          <li v-for="(warning, idx) in payload.warnings" :key="`warn-${idx}`">
            {{ warning }}
          </li>
        </ul>

        <!-- 已核实事实（含疑义字段提示，不自动纠正） -->
        <div
          v-if="payload.verified_facts.length"
          class="qc-rc-facts"
          data-testid="qc-remediation-copy-facts"
        >
          <strong class="qc-rc-section-label">已核实资料</strong>
          <dl class="qc-rc-fact-list">
            <div
              v-for="fact in payload.verified_facts"
              :key="fact.key"
              class="qc-rc-fact-row"
              :class="{ 'is-doubtful': fact.doubtful }"
            >
              <dt>
                <span>{{ fact.label }}</span>
                <span
                  v-if="fact.doubtful"
                  class="qc-rc-doubt-tag"
                  data-testid="qc-remediation-copy-doubt-tag"
                >
                  待核对
                </span>
              </dt>
              <dd>
                <span class="qc-rc-fact-value">{{ fact.value }}</span>
                <span
                  v-if="fact.source_label || fact.record_time"
                  class="qc-rc-fact-source"
                >
                  {{ [fact.source_label, fact.record_time].filter(Boolean).join(' ') }}
                </span>
                <span v-if="fact.doubtful && fact.doubt_reason" class="qc-rc-doubt-reason">
                  {{ fact.doubt_reason }}
                </span>
              </dd>
            </div>
          </dl>
        </div>

        <!-- 差异对照表（05-02-01 / 06-01-01 / 12-01-02 / 04-02-08 冲突对照） -->
        <div
          v-if="payload.comparison_rows.length"
          class="qc-rc-compare"
          data-testid="qc-remediation-copy-comparison"
        >
          <strong class="qc-rc-section-label">文书对照</strong>
          <div class="qc-rc-compare-table-wrap">
            <table class="qc-rc-compare-table">
              <thead>
                <tr>
                  <th>核对项</th>
                  <th>{{ comparisonHeaders.left }}</th>
                  <th>{{ comparisonHeaders.right }}</th>
                  <th v-if="comparisonHeaders.third">{{ comparisonHeaders.third }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(row, idx) in payload.comparison_rows"
                  :key="`cmp-${idx}`"
                  :class="{ 'is-conflict': row.conflict }"
                >
                  <td>
                    <span>{{ row.field_label }}</span>
                    <span v-if="row.conflict" class="qc-rc-conflict-tag">存在差异</span>
                  </td>
                  <td>{{ row.left_value || '未见记录' }}</td>
                  <td>{{ row.right_value || '未见记录' }}</td>
                  <td v-if="comparisonHeaders.third">{{ row.third_value || '未见记录' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- 可选候选条目（08-01-02 逐药选择 / 06-02-03 标本选择 / 12-01-01 病例特点选择） -->
        <div
          v-if="payload.candidates.length && payload.selection_mode && payload.selection_mode !== 'none'"
          class="qc-rc-candidates"
          data-testid="qc-remediation-copy-candidates"
        >
          <div class="qc-rc-candidates-head">
            <strong class="qc-rc-section-label">
              {{ payload.selection_mode === 'single' ? '请选择 1 项待复制条目' : '请选择待复制条目' }}
            </strong>
            <div
              v-if="payload.selection_mode === 'multiple' && payload.candidates.length > 1"
              class="qc-rc-candidates-bulk"
            >
              <button
                type="button"
                class="qc-rc-link-btn"
                data-testid="qc-remediation-copy-select-all"
                @click="selectAllCandidates"
              >
                全选
              </button>
              <button
                type="button"
                class="qc-rc-link-btn"
                data-testid="qc-remediation-copy-clear-all"
                @click="clearCandidates"
              >
                清空
              </button>
            </div>
          </div>

          <div class="qc-rc-candidate-list">
            <label
              v-for="candidate in payload.candidates"
              :key="candidate.id"
              class="qc-rc-candidate-item"
              :class="{ 'is-selected': isCandidateSelected(candidate.id) }"
              :data-testid="`qc-remediation-copy-candidate-${candidate.id}`"
            >
              <input
                v-if="payload.selection_mode === 'single'"
                type="radio"
                :name="`qc-rc-cand-${instanceId}`"
                :value="candidate.id"
                :checked="isCandidateSelected(candidate.id)"
                @change="selectSingleCandidate(candidate.id)"
              />
              <input
                v-else-if="payload.selection_mode === 'multiple'"
                type="checkbox"
                :value="candidate.id"
                :checked="isCandidateSelected(candidate.id)"
                @change="toggleMultiCandidate(candidate.id)"
              />
              <div class="qc-rc-candidate-content">
                <div class="qc-rc-candidate-title">
                  <strong>{{ candidate.label }}</strong>
                  <span
                    v-if="candidate.source_label || candidate.record_time"
                    class="qc-rc-candidate-source"
                  >
                    {{ [candidate.source_label, candidate.record_time].filter(Boolean).join(' ') }}
                  </span>
                </div>
                <p v-if="candidate.summary" class="qc-rc-candidate-summary">
                  {{ candidate.summary }}
                </p>
                <div v-if="candidate.fields?.length" class="qc-rc-candidate-fields">
                  <span
                    v-for="field in candidate.fields"
                    :key="`${candidate.id}-${field.key}`"
                    class="qc-rc-candidate-field"
                    :class="{ 'is-doubtful': field.doubtful }"
                  >
                    {{ field.label }}：{{ field.value }}
                    <em v-if="field.doubtful" class="qc-rc-doubt-inline">
                      （待核对{{ field.doubt_reason ? `：${field.doubt_reason}` : '' }}）
                    </em>
                  </span>
                </div>
                <ul v-if="candidate.warnings?.length" class="qc-rc-candidate-warnings">
                  <li v-for="(warn, wIdx) in candidate.warnings" :key="`cw-${wIdx}`">
                    {{ warn }}
                  </li>
                </ul>
              </div>
            </label>
          </div>
        </div>

        <!-- B 组医师核对确认控件（03-01-05 逐条会诊意见状态 / 医师理由与计划录入） -->
        <div
          v-if="payload.confirm_fields.length"
          class="qc-rc-confirm"
          data-testid="qc-remediation-copy-confirm-fields"
        >
          <strong class="qc-rc-section-label">医师核对与补充</strong>
          <div
            v-for="field in payload.confirm_fields"
            :key="field.key"
            class="qc-rc-confirm-field"
            :data-testid="`qc-remediation-copy-field-${field.key}`"
          >
            <label class="qc-rc-confirm-label">
              <span>{{ field.label }}</span>
              <span v-if="field.required !== false" class="qc-rc-required">必填</span>
            </label>
            <p v-if="field.source_text" class="qc-rc-confirm-source">
              {{ field.source_text }}
            </p>

            <template v-if="field.kind === 'opinion_status'">
              <div class="qc-rc-option-group" role="radiogroup" :aria-label="field.label">
                <label
                  v-for="option in opinionOptions(field)"
                  :key="`${field.key}-${option.value}`"
                  class="qc-rc-option-pill"
                  :class="{ 'is-selected': interactiveState.fieldValues[field.key] === option.value }"
                >
                  <input
                    type="radio"
                    :name="`qc-rc-field-${instanceId}-${field.key}`"
                    :value="option.value"
                    :checked="interactiveState.fieldValues[field.key] === option.value"
                    @change="setFieldValue(field.key, option.value)"
                  />
                  <span>{{ option.label }}</span>
                </label>
              </div>
              <input
                v-if="needsOpinionReason(field)"
                type="text"
                class="qc-rc-input"
                :value="interactiveState.fieldReasons[field.key] || ''"
                :placeholder="field.reason_placeholder || '请填写未采纳原因'"
                :data-testid="`qc-remediation-copy-reason-${field.key}`"
                @input="setFieldReason(field.key, ($event.target as HTMLInputElement).value)"
              />
            </template>

            <template v-else-if="field.kind === 'select'">
              <select
                class="qc-rc-select"
                :value="interactiveState.fieldValues[field.key] || ''"
                :data-testid="`qc-remediation-copy-select-${field.key}`"
                @change="setFieldValue(field.key, ($event.target as HTMLSelectElement).value)"
              >
                <option value="">{{ field.placeholder || '请选择' }}</option>
                <option
                  v-for="option in field.options || []"
                  :key="`${field.key}-${option.value}`"
                  :value="option.value"
                >
                  {{ option.label }}
                </option>
              </select>
            </template>

            <template v-else>
              <textarea
                rows="2"
                class="qc-rc-textarea"
                :value="interactiveState.fieldValues[field.key] || ''"
                :placeholder="field.placeholder || `请结合本次诊疗实际填写${field.label}`"
                :data-testid="`qc-remediation-copy-input-${field.key}`"
                @input="setFieldValue(field.key, ($event.target as HTMLTextAreaElement).value)"
              />
            </template>
          </div>
        </div>

        <!-- 不可复制说明（当 A/B/C 组因冲突/无新增资料/无快照/无窗内意见等原因被阻断时展示） -->
        <p
          v-if="!payload.can_copy && isCopyCapableMode && blockedMessage"
          class="qc-rc-notice qc-rc-notice--blocked"
          data-testid="qc-remediation-copy-blocked"
        >
          {{ blockedMessage }}
        </p>

        <!-- 被阻断规则若附带核实指引（如 08-02-02 窗内无明确上级医师意见），一并展示已有/缺失/核实位置 -->
        <div
          v-if="!payload.can_copy && payload.data_gap_guidance"
          class="qc-rc-data-gap"
          data-testid="qc-remediation-copy-blocked-guidance"
        >
          <p
            v-if="payload.data_gap_guidance.coverage_unproven_notice"
            class="qc-rc-notice qc-rc-notice--warn"
          >
            {{ payload.data_gap_guidance.coverage_unproven_notice }}
          </p>
          <div
            v-if="payload.data_gap_guidance.proved_facts?.length"
            class="qc-rc-gap-section"
          >
            <strong class="qc-rc-section-label">已有资料可证明</strong>
            <ul class="qc-rc-list">
              <li
                v-for="(item, index) in payload.data_gap_guidance.proved_facts"
                :key="`blocked-proved-${index}`"
              >
                {{ item }}
              </li>
            </ul>
          </div>
          <div
            v-if="payload.data_gap_guidance.missing_items?.length"
            class="qc-rc-gap-section"
          >
            <strong class="qc-rc-section-label">尚缺核实资料</strong>
            <ul class="qc-rc-list">
              <li
                v-for="(item, index) in payload.data_gap_guidance.missing_items"
                :key="`blocked-missing-${index}`"
              >
                {{ item }}
              </li>
            </ul>
          </div>
          <div
            v-if="payload.data_gap_guidance.verify_locations?.length"
            class="qc-rc-gap-section"
          >
            <strong class="qc-rc-section-label">建议核实位置</strong>
            <ul class="qc-rc-list">
              <li
                v-for="(item, index) in payload.data_gap_guidance.verify_locations"
                :key="`blocked-verify-${index}`"
              >
                {{ item }}
              </li>
            </ul>
          </div>
        </div>

        <!-- 可复制区域的实时预览与一键复制按钮（仅 can_copy === true 且非 D 组时显示） -->
        <div
          v-if="showCopySection"
          class="qc-rc-copy-box"
          data-testid="qc-remediation-copy-action-box"
        >
          <div class="qc-rc-preview-head">
            <strong class="qc-rc-section-label">待复制文字预览</strong>
            <span class="qc-rc-preview-hint">仅写入剪贴板，不写回病历系统</span>
          </div>

          <pre
            v-if="assembled.text"
            class="qc-rc-preview-text"
            data-testid="qc-remediation-copy-preview"
          >{{ assembled.text }}</pre>

          <ul
            v-if="assembled.missingRequirements.length"
            class="qc-rc-missing-list"
            data-testid="qc-remediation-copy-missing"
          >
            <li v-for="(req, idx) in assembled.missingRequirements" :key="`req-${idx}`">
              {{ req }}
            </li>
          </ul>

          <div class="qc-rc-actions">
            <button
              type="button"
              class="qc-rc-copy-btn"
              :disabled="!assembled.ready"
              data-testid="qc-remediation-copy-btn"
              @click="handleCopy"
            >
              {{ copyButtonLabel }}
            </button>
          </div>

          <p
            v-if="copyNotice"
            class="qc-rc-copy-feedback"
            :class="{ 'is-error': copyFailed }"
            role="status"
            data-testid="qc-remediation-copy-notice"
          >
            {{ copyNotice }}
          </p>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRemediationCopySetting } from '@/composables/useRemediationCopySetting'
import {
  requestLuxian0609RemediationCopy,
  type Luxian0609RemediationCopyPayload,
  type RemediationCopyConfirmField,
  type RemediationCopyConfirmFieldOption,
  type RemediationCopyEvidenceLink,
} from '@/services/luxian-remediation-copy-service'
import type { SingleRecordQcEvidence } from '@/views/workstation-v4/customer-sample-validation/single-record-result-model'
import {
  assembleRemediationCopyText,
  copyRemediationTextToClipboard,
  createInitialInteractiveState,
  DEFAULT_CLIPBOARD_NOTICE,
  DEFAULT_SNIPPET_ONLY_NOTICE,
  defaultCopyButtonLabelForMode,
  isRemediationCopyEligibleStatus,
  isRemediationCopyRule,
  modeBadgeLabel,
  normalizeLuxianRuleId,
  normalizeRemediationStatus,
  resolveCopyBlockedMessage,
} from './remediationCopyModel'

export interface QcRemediationCopyContext {
  instituteId?: string
  patientId?: string
  visitId?: string
  jobId?: string
  recordRef?: string
  resultView?: 'latest' | 'previous_valid' | 'job'
}

const props = withDefaults(
  defineProps<{
    ruleId?: string
    visibleGuidance?: string
    status?: string
    recordContext?: QcRemediationCopyContext
    compact?: boolean
    dense?: boolean
  }>(),
  {
    ruleId: '',
    visibleGuidance: '',
    status: '',
    recordContext: undefined,
    compact: false,
    dense: false,
  },
)

const emit = defineEmits<{
  (event: 'locate-evidence', evidence: SingleRecordQcEvidence): void
}>()

const instanceId = Math.random().toString(36).slice(2, 9)
const setting = useRemediationCopySetting()

const payload = ref<Luxian0609RemediationCopyPayload | null>(null)
const repeatedContentGuidance = computed(() =>
  payload.value?.mode === 'guidance_only' &&
  payload.value.guidance === props.visibleGuidance &&
  payload.value.verified_facts.some(fact => fact.key === 'content_review'),
)
const loading = ref(false)
const loadError = ref('')
const expandedEvidenceIndex = ref<number | null>(null)
const copyNotice = ref('')
const copyFailed = ref(false)

const interactiveState = reactive<{
  selectedCandidateIds: string[]
  fieldValues: Record<string, string>
  fieldReasons: Record<string, string>
}>({
  selectedCandidateIds: [],
  fieldValues: {},
  fieldReasons: {},
})

let fetchSeq = 0
let abortController: AbortController | null = null

const normalizedRuleId = computed(() => normalizeLuxianRuleId(props.ruleId))
const normalizedStatus = computed(() => normalizeRemediationStatus(props.status))

const hasRequestContext = computed(() => {
  const ctx = props.recordContext
  if (!ctx) return false
  const hasCoords = Boolean(
    String(ctx.instituteId || '').trim() &&
      String(ctx.patientId || '').trim() &&
      String(ctx.visitId || '').trim(),
  )
  const hasJobRef = Boolean(String(ctx.jobId || '').trim() && String(ctx.recordRef || '').trim())
  return hasCoords || hasJobRef
})

const isRuleAndStatusEligible = computed(
  () =>
    isRemediationCopyRule(normalizedRuleId.value) &&
    isRemediationCopyEligibleStatus(normalizedStatus.value) &&
    hasRequestContext.value,
)

const shouldShowPanel = computed(() => {
  if (!setting.enabled.value) return false
  if (!isRuleAndStatusEligible.value) return false
  if (loading.value || loadError.value) return true
  if (!payload.value) return false
  return Boolean(payload.value.enabled && payload.value.available && payload.value.mode !== 'none')
})

const isDataGapMode = computed(() => {
  if (!payload.value) return false
  return (
    payload.value.mode === 'data_gap_verify' ||
    normalizeRemediationStatus(payload.value.status) === 'data_gap'
  )
})

const isCopyCapableMode = computed(() => {
  const mode = payload.value?.mode
  return mode === 'copy_supplement' || mode === 'verify_then_copy' || mode === 'copy_verified_facts'
})

const showCopySection = computed(() => {
  if (!payload.value) return false
  if (isDataGapMode.value) return false
  if (!isCopyCapableMode.value) return false
  return Boolean(payload.value.can_copy)
})

const badgeLabel = computed(() => modeBadgeLabel(payload.value?.mode))

const materialSourceLabel = computed(() => {
  const src = payload.value?.material_source
  if (src === 'frozen_job_snapshot') return '基于本次任务冻结资料'
  if (src === 'saved_result_only') return '基于已保存质控结果'
  return ''
})

const evidenceActionLabel = computed(
  () => payload.value?.guidance_action_label?.trim() || '查看依据',
)

const activeEvidence = computed<RemediationCopyEvidenceLink | null>(() => {
  if (expandedEvidenceIndex.value === null || !payload.value) return null
  return payload.value.evidence_links[expandedEvidenceIndex.value] || null
})

const snippetOnlyNotice = computed(() => {
  if (!payload.value) return ''
  if (payload.value.snippet_only_notice?.trim()) return payload.value.snippet_only_notice.trim()
  if (payload.value.mode === 'copy_verified_facts') return DEFAULT_SNIPPET_ONLY_NOTICE
  return ''
})

const blockedMessage = computed(() => resolveCopyBlockedMessage(payload.value?.copy_blocked_reason))

const comparisonHeaders = computed(() => {
  const first = payload.value?.comparison_rows?.[0]
  return {
    left: first?.left_label || '记录一',
    right: first?.right_label || '记录二',
    third: first?.third_label || '',
  }
})

const copyButtonLabel = computed(() => {
  const custom = payload.value?.copy_button_label?.trim()
  if (custom) return custom
  return defaultCopyButtonLabelForMode(payload.value?.mode) || '复制'
})

const assembled = computed(() => {
  if (!payload.value) {
    return { ready: false, text: '', missingRequirements: [] as string[] }
  }
  return assembleRemediationCopyText(payload.value, interactiveState)
})

function resetInteractiveFromPayload(data: Luxian0609RemediationCopyPayload) {
  const initial = createInitialInteractiveState(data)
  interactiveState.selectedCandidateIds = initial.selectedCandidateIds
  interactiveState.fieldValues = initial.fieldValues
  interactiveState.fieldReasons = initial.fieldReasons
  expandedEvidenceIndex.value = null
  copyNotice.value = ''
  copyFailed.value = false
}

function isCandidateSelected(id: string): boolean {
  return interactiveState.selectedCandidateIds.includes(id)
}

function selectSingleCandidate(id: string) {
  interactiveState.selectedCandidateIds = [id]
  copyNotice.value = ''
}

function toggleMultiCandidate(id: string) {
  if (interactiveState.selectedCandidateIds.includes(id)) {
    interactiveState.selectedCandidateIds = interactiveState.selectedCandidateIds.filter(
      (entry) => entry !== id,
    )
  } else {
    interactiveState.selectedCandidateIds = [...interactiveState.selectedCandidateIds, id]
  }
  copyNotice.value = ''
}

function selectAllCandidates() {
  interactiveState.selectedCandidateIds = (payload.value?.candidates || []).map((item) => item.id)
  copyNotice.value = ''
}

function clearCandidates() {
  interactiveState.selectedCandidateIds = []
  copyNotice.value = ''
}

function opinionOptions(field: RemediationCopyConfirmField): RemediationCopyConfirmFieldOption[] {
  if (Array.isArray(field.options) && field.options.length > 0) {
    return field.options
  }
  return [
    { value: 'executed', label: '已执行' },
    { value: 'scheduled', label: '已安排' },
    { value: 'not_adopted', label: '未采纳及原因' },
  ]
}

function needsOpinionReason(field: RemediationCopyConfirmField): boolean {
  const trigger = field.reason_required_when || 'not_adopted'
  return interactiveState.fieldValues[field.key] === trigger
}

function setFieldValue(key: string, value: string) {
  interactiveState.fieldValues[key] = value
  copyNotice.value = ''
}

function setFieldReason(key: string, reason: string) {
  interactiveState.fieldReasons[key] = reason
  copyNotice.value = ''
}

function formatEvidenceLabel(ev: RemediationCopyEvidenceLink, idx: number): string {
  const parts = [ev.source_label || ev.source_type || `依据 ${idx + 1}`, ev.record_time].filter(
    Boolean,
  )
  return parts.join(' ')
}

function handleEvidenceClick(ev: RemediationCopyEvidenceLink, idx: number) {
  expandedEvidenceIndex.value = expandedEvidenceIndex.value === idx ? null : idx
  if (ev.source_ref) {
    emit('locate-evidence', {
      source_ref: ev.source_ref,
      source_type: ev.source_type,
      source_label: ev.source_label,
      field_path: ev.field_path,
      record_time: ev.record_time,
      evidence_excerpt: ev.excerpt,
    })
  }
}

async function handleCopy() {
  if (!showCopySection.value || !assembled.value.ready) return
  const ok = await copyRemediationTextToClipboard(assembled.value.text)
  if (ok) {
    copyFailed.value = false
    copyNotice.value = payload.value?.clipboard_notice?.trim() || DEFAULT_CLIPBOARD_NOTICE
  } else {
    copyFailed.value = true
    copyNotice.value = '未能自动写入剪贴板，请手动选中上方预览文字复制；复制不会写回病历系统。'
  }
}

async function fetchPayload() {
  const seq = ++fetchSeq
  abortController?.abort()
  abortController = null
  payload.value = null
  loadError.value = ''
  copyNotice.value = ''
  copyFailed.value = false

  if (!isRuleAndStatusEligible.value) {
    loading.value = false
    return
  }

  if (!setting.loaded.value) {
    await setting.load()
    if (seq !== fetchSeq) return
  }

  if (!setting.enabled.value) {
    loading.value = false
    return
  }

  const ctx = props.recordContext || {}
  const controller = new AbortController()
  abortController = controller
  loading.value = true

  try {
    const result = await requestLuxian0609RemediationCopy(
      {
        rule_id: normalizedRuleId.value,
        ...(ctx.instituteId ? { institute_id: String(ctx.instituteId).trim() } : {}),
        ...(ctx.patientId ? { patient_id: String(ctx.patientId).trim() } : {}),
        ...(ctx.visitId ? { visit_id: String(ctx.visitId).trim() } : {}),
        ...(ctx.jobId ? { job_id: String(ctx.jobId).trim() } : {}),
        ...(ctx.recordRef ? { record_ref: String(ctx.recordRef).trim() } : {}),
        ...(ctx.resultView ? { result_view: ctx.resultView } : {}),
      },
      { signal: controller.signal },
    )
    if (seq !== fetchSeq || controller.signal.aborted) return
    if (result.success && result.data) {
      payload.value = result.data
      resetInteractiveFromPayload(result.data)
      return
    }
    loadError.value = result.message || '未能加载修改建议辅助内容，请稍后重试。'
  } catch {
    if (seq === fetchSeq && !controller.signal.aborted) {
      loadError.value = '未能加载修改建议辅助内容，请稍后重试。'
    }
  } finally {
    if (abortController === controller) abortController = null
    if (seq === fetchSeq) loading.value = false
  }
}

watch(
  () => [
    setting.enabled.value,
    normalizedRuleId.value,
    normalizedStatus.value,
    props.recordContext?.instituteId,
    props.recordContext?.patientId,
    props.recordContext?.visitId,
    props.recordContext?.jobId,
    props.recordContext?.recordRef,
    props.recordContext?.resultView,
  ],
  () => {
    void fetchPayload()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  fetchSeq += 1
  abortController?.abort()
  abortController = null
})
</script>

<style scoped>
.qc-remediation-copy {
  display: grid;
  gap: 10px;
  margin-top: 6px;
  padding: 12px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  border-radius: 10px;
  background: #ffffff;
  color: #1d1d1f;
  font-size: 13px;
  line-height: 20px;
}

.qc-remediation-copy--dense,
.qc-remediation-copy--compact {
  gap: 8px;
  padding: 10px;
}

.qc-remediation-copy--data-gap {
  background: #fffdf7;
  border-color: rgba(180, 83, 9, 0.22);
}

.qc-rc-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.qc-rc-title {
  font-size: 13px;
  font-weight: 600;
  color: #1e293b;
}

.qc-rc-badge {
  padding: 1px 8px;
  border-radius: 999px;
  background: rgba(10, 108, 255, 0.1);
  color: #0a5fd6;
  font-size: 11px;
  font-weight: 600;
  line-height: 18px;
}

.qc-rc-badge[data-mode='data_gap_verify'] {
  background: rgba(217, 119, 6, 0.14);
  color: #9a3412;
}

.qc-rc-badge[data-mode='guidance_only'] {
  background: rgba(71, 85, 105, 0.12);
  color: #334155;
}

.qc-rc-badge[data-mode='copy_verified_facts'] {
  background: rgba(13, 148, 136, 0.12);
  color: #0f766e;
}

.qc-rc-source-tag {
  margin-left: auto;
  font-size: 11px;
  color: #64748b;
}

.qc-rc-state {
  color: #64748b;
  font-size: 12px;
}

.qc-rc-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: #b42318;
  font-size: 12px;
}

.qc-rc-link-btn {
  padding: 0;
  border: 0;
  background: transparent;
  color: #0a6cff;
  font-size: 12px;
  cursor: pointer;
}

.qc-rc-link-btn:hover {
  text-decoration: underline;
}

.qc-rc-body,
.qc-rc-data-gap {
  display: grid;
  gap: 10px;
}

.qc-rc-summary-grid {
  display: grid;
  gap: 6px;
  margin: 0;
}

.qc-rc-summary-row {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr);
  gap: 8px;
}

.qc-rc-summary-row dt {
  color: #64748b;
  font-size: 12px;
  font-weight: 600;
}

.qc-rc-summary-row dd {
  margin: 0;
  color: #1e293b;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.qc-rc-section-label {
  display: block;
  margin-bottom: 4px;
  color: #475569;
  font-size: 12px;
  font-weight: 600;
}

.qc-rc-list {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 3px;
}

.qc-rc-guidance-text {
  margin: 0;
  color: #334155;
}

.qc-rc-notice {
  margin: 0;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 18px;
}

.qc-rc-notice--info {
  background: #f0f9ff;
  border: 1px solid rgba(2, 132, 199, 0.22);
  color: #0369a1;
}

.qc-rc-notice--warn,
.qc-rc-notice--blocked {
  background: #fff7ed;
  border: 1px solid rgba(217, 119, 6, 0.28);
  color: #9a3412;
}

.qc-rc-warnings {
  margin: 0;
  padding: 8px 10px 8px 24px;
  border-radius: 8px;
  background: #fef2f2;
  border: 1px solid rgba(185, 28, 28, 0.2);
  color: #991b1b;
  font-size: 12px;
  display: grid;
  gap: 4px;
}

.qc-rc-evidence-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.qc-rc-evidence-chip {
  padding: 3px 9px;
  border: 1px solid rgba(10, 108, 255, 0.28);
  border-radius: 999px;
  background: #f5f9ff;
  color: #0a5fd6;
  font-size: 12px;
  cursor: pointer;
}

.qc-rc-evidence-chip.is-active,
.qc-rc-evidence-chip:hover {
  background: #e6f0ff;
  border-color: #0a6cff;
}

.qc-rc-evidence-detail {
  margin-top: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid rgba(15, 23, 42, 0.08);
  font-size: 12px;
}

.qc-rc-evidence-detail-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  color: #64748b;
  margin-bottom: 4px;
}

.qc-rc-evidence-excerpt {
  margin: 0;
  color: #1e293b;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.qc-rc-fact-list {
  margin: 0;
  display: grid;
  gap: 6px;
}

.qc-rc-fact-row {
  display: grid;
  grid-template-columns: 92px minmax(0, 1fr);
  gap: 8px;
  padding: 6px 8px;
  border-radius: 8px;
  background: #f8fafc;
}

.qc-rc-fact-row.is-doubtful {
  background: #fffbeb;
  border: 1px solid rgba(217, 119, 6, 0.28);
}

.qc-rc-fact-row dt {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  color: #475569;
  font-size: 12px;
  font-weight: 600;
}

.qc-rc-fact-row dd {
  margin: 0;
  display: grid;
  gap: 2px;
}

.qc-rc-fact-value {
  color: #0f172a;
  overflow-wrap: anywhere;
}

.qc-rc-fact-source {
  color: #64748b;
  font-size: 11px;
}

.qc-rc-doubt-tag,
.qc-rc-conflict-tag {
  padding: 0 5px;
  border-radius: 4px;
  background: #fef3c7;
  color: #b45309;
  font-size: 11px;
  font-weight: 600;
}

.qc-rc-doubt-reason,
.qc-rc-doubt-inline {
  color: #b45309;
  font-size: 11px;
  font-style: normal;
}

.qc-rc-compare-table-wrap {
  overflow-x: auto;
}

.qc-rc-compare-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.qc-rc-compare-table th,
.qc-rc-compare-table td {
  padding: 6px 8px;
  border: 1px solid rgba(15, 23, 42, 0.1);
  text-align: left;
  vertical-align: top;
}

.qc-rc-compare-table th {
  background: #f8fafc;
  color: #475569;
  font-weight: 600;
}

.qc-rc-compare-table tr.is-conflict td {
  background: #fff7ed;
}

.qc-rc-candidates-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.qc-rc-candidates-bulk {
  display: flex;
  gap: 8px;
}

.qc-rc-candidate-list {
  display: grid;
  gap: 6px;
}

.qc-rc-candidate-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid rgba(15, 23, 42, 0.1);
  border-radius: 8px;
  background: #f8fafc;
  cursor: pointer;
}

.qc-rc-candidate-item.is-selected {
  border-color: rgba(10, 108, 255, 0.45);
  background: #f5f9ff;
}

.qc-rc-candidate-content {
  display: grid;
  gap: 4px;
  min-width: 0;
  flex: 1;
}

.qc-rc-candidate-title {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
}

.qc-rc-candidate-source {
  font-size: 11px;
  color: #64748b;
}

.qc-rc-candidate-summary {
  margin: 0;
  color: #334155;
  font-size: 12px;
}

.qc-rc-candidate-fields {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 10px;
  font-size: 12px;
}

.qc-rc-candidate-field.is-doubtful {
  color: #9a3412;
}

.qc-rc-candidate-warnings {
  margin: 0;
  padding-left: 16px;
  color: #b45309;
  font-size: 11px;
}

.qc-rc-confirm {
  display: grid;
  gap: 8px;
}

.qc-rc-confirm-field {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  border-radius: 8px;
  background: #f8fafc;
}

.qc-rc-confirm-label {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: #1e293b;
}

.qc-rc-required {
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(185, 28, 28, 0.1);
  color: #b91c1c;
  font-size: 10px;
}

.qc-rc-confirm-source {
  margin: 0;
  color: #475569;
  font-size: 12px;
}

.qc-rc-option-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.qc-rc-option-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border: 1px solid rgba(15, 23, 42, 0.16);
  border-radius: 999px;
  background: #ffffff;
  font-size: 12px;
  cursor: pointer;
}

.qc-rc-option-pill.is-selected {
  border-color: #0a6cff;
  background: #edf5ff;
  color: #0a5fd6;
  font-weight: 600;
}

.qc-rc-input,
.qc-rc-select,
.qc-rc-textarea {
  width: 100%;
  box-sizing: border-box;
  padding: 6px 8px;
  border: 1px solid rgba(15, 23, 42, 0.18);
  border-radius: 6px;
  background: #ffffff;
  color: #0f172a;
  font: inherit;
  font-size: 12px;
}

.qc-rc-copy-box {
  display: grid;
  gap: 8px;
  padding: 10px;
  border: 1px dashed rgba(10, 108, 255, 0.32);
  border-radius: 8px;
  background: #f6f9ff;
}

.qc-rc-preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
}

.qc-rc-preview-hint {
  font-size: 11px;
  color: #64748b;
}

.qc-rc-preview-text {
  margin: 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: #ffffff;
  border: 1px solid rgba(15, 23, 42, 0.08);
  color: #0f172a;
  font-family: inherit;
  font-size: 13px;
  line-height: 20px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.qc-rc-missing-list {
  margin: 0;
  padding-left: 18px;
  color: #b45309;
  font-size: 12px;
}

.qc-rc-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.qc-rc-copy-btn {
  padding: 6px 14px;
  border: 1px solid #0a6cff;
  border-radius: 8px;
  background: #0a6cff;
  color: #ffffff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.qc-rc-copy-btn:hover:not(:disabled) {
  background: #0958d9;
}

.qc-rc-copy-btn:disabled {
  background: #cbd5e1;
  border-color: #cbd5e1;
  color: #64748b;
  cursor: not-allowed;
}

.qc-rc-copy-feedback {
  margin: 0;
  padding: 6px 9px;
  border-radius: 6px;
  background: #ecfdf3;
  border: 1px solid rgba(22, 163, 74, 0.25);
  color: #166534;
  font-size: 12px;
}

.qc-rc-copy-feedback.is-error {
  background: #fef2f2;
  border-color: rgba(185, 28, 28, 0.25);
  color: #b42318;
}
</style>
