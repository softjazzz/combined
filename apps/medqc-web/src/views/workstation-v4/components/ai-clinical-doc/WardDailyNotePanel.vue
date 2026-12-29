<template>
  <section
    class="wa-daily-note"
    aria-label="今日病程记录起草"
    data-testid="wa-daily-note-panel"
  >
    <div class="wa-note-toolbar">
      <div
        class="mq-segmented mq-segmented--sm"
        role="tablist"
        aria-label="病程记录类型"
      >
        <button
          type="button"
          role="tab"
          class="mq-segmented__item"
          :class="{ 'is-active': noteType === 'daily_course' }"
          :aria-selected="noteType === 'daily_course'"
          data-testid="wa-note-type-daily"
          @click="switchNoteType('daily_course')"
        >
          日常病程记录
        </button>
        <button
          type="button"
          role="tab"
          class="mq-segmented__item"
          :class="{ 'is-active': noteType === 'senior_round' }"
          :aria-selected="noteType === 'senior_round'"
          data-testid="wa-note-type-senior"
          @click="switchNoteType('senior_round')"
        >
          上级医师查房记录
        </button>
      </div>
      <button
        v-if="!prepareLoading && !prepareError"
        type="button"
        class="mq-btn mq-btn--primary wa-btn-sm"
        :disabled="generateDisabled"
        data-testid="wa-generate-note-btn"
        @click="handleGenerate"
      >
        <MqIcon
          name="ai_brief"
          :size="14"
        />
        {{ generating ? '生成中…' : draft ? '按新补充更新' : '生成今日病程' }}
      </button>
    </div>

    <div
      v-if="prepareLoading"
      class="wa-empty-box"
      role="status"
      data-testid="wa-note-prepare-loading"
    >
      正在读取今日病历与草稿…
    </div>

    <div
      v-else-if="prepareError"
      class="wa-banner wa-banner--danger"
      role="alert"
      data-testid="wa-note-prepare-error"
    >
      <MqIcon
        name="tech_error"
        :size="16"
      />
      <span class="wa-banner__msg">{{ prepareError }}</span>
      <button
        type="button"
        class="mq-btn wa-btn-xs"
        @click="loadPrepare()"
      >
        重试
      </button>
    </div>

    <div
      v-else
      class="wa-steps"
    >
      <div
        v-if="materialChangedNotice"
        class="wa-banner wa-banner--warning"
        style="margin-bottom: 10px"
        role="alert"
        data-testid="wa-material-changed-banner"
      >
        <MqIcon
          name="pending"
          :size="16"
        />
        <span class="wa-banner__msg">{{ materialChangedNotice }}</span>
      </div>

      <div
        v-if="actionError"
        class="wa-banner wa-banner--danger"
        style="margin-bottom: 10px"
        role="alert"
        data-testid="wa-note-action-error"
      >
        <MqIcon
          name="tech_error"
          :size="16"
        />
        <span class="wa-banner__msg">{{ actionError }}</span>
        <button
          v-if="hasConflictError"
          type="button"
          class="mq-btn wa-btn-xs"
          @click="loadPrepare()"
        >
          重新加载最新草稿
        </button>
      </div>

      <!-- 步骤 1：AI 已取材（可逐条勾选） -->
      <div class="wa-step is-done">
        <div class="wa-step__rail">
          <span class="wa-step__no">1</span>
          <span class="wa-step__line" />
        </div>
        <div class="wa-step__content">
          <div class="wa-step__head">
            <button
              type="button"
              class="mq-btn wa-btn-ghost wa-btn-xs"
              data-testid="wa-toggle-note-sources"
              :disabled="!sources.length"
              :aria-expanded="showSources"
              @click="showSources = !showSources"
            >
              {{ showSources ? '收起取材' : '核对取材' }} · 已选 {{ selectedSourceIds.length }}/{{ sources.length }} 条
            </button>
            <div
              v-if="showSources"
              style="display: flex; gap: 6px"
            >
              <button
                type="button"
                class="mq-btn wa-btn-ghost wa-btn-xs"
                :disabled="!sources.length || generating || rewriting"
                @click="selectAllSources(true)"
              >
                全选
              </button>
              <button
                type="button"
                class="mq-btn wa-btn-ghost wa-btn-xs"
                :disabled="!selectedSourceIds.length || generating || rewriting"
                @click="selectAllSources(false)"
              >
                清空
              </button>
            </div>
          </div>

          <div
            v-if="sources.length"
            v-show="showSources"
            class="mq-inset wa-source-scroll"
            data-testid="wa-note-source-list"
          >
            <label
              v-for="src in sources"
              :key="src.source_id"
              class="wa-src-item"
              :data-testid="`wa-note-src-${src.source_id}`"
            >
              <input
                type="checkbox"
                :disabled="generating || rewriting"
                :checked="selectedSourceIds.includes(src.source_id)"
                @change="toggleSource(src.source_id)"
              >
              <div>
                <div class="wa-src-item__title">{{ src.snippet || src.title }}</div>
                <div class="wa-desc">
                  {{ src.category_label }} · {{ formatWardShortTime(src.time) }}
                  <span v-if="src.is_late_sync"> · 迟到同步</span>
                </div>
              </div>
              <span class="mq-mono wa-desc">{{ formatWardCitationBadge(src, true) }}</span>
            </label>
          </div>
          <div
            v-else
            class="mq-soft wa-empty-box"
          >
            尚无可用病历，请补充今日床旁情况。
          </div>
        </div>
      </div>

      <!-- 步骤 2：医生今日补充 + 上级查房智能门禁 -->
      <div class="wa-step is-done">
        <div class="wa-step__rail">
          <span class="wa-step__no">2</span>
          <span class="wa-step__line" />
        </div>
        <div class="wa-step__content">
          <div class="wa-step__head">
            <div>
              <h3 class="wa-sub-title">
                医生今日补充
              </h3>
            </div>
            <span class="wa-desc">{{ hasStructuredVitals ? '体征请结合床旁复核' : '请据实补充体征与查体' }}</span>
          </div>

          <!-- 上级医师查房智能门禁 -->
          <template v-if="noteType === 'senior_round'">
            <div
              v-if="seniorAvailability.found"
              class="wa-banner"
              style="margin-bottom: 10px"
              data-testid="wa-senior-verified-banner"
            >
              <MqIcon
                name="success"
                :size="16"
              />
              <span class="wa-banner__msg">
                <strong>已核验今日上级查房事实</strong>：{{ seniorAvailability.physician_name }}
                <template v-if="seniorAvailability.physician_title">（{{ seniorAvailability.physician_title }}）</template>
                <template v-if="seniorAvailability.record_time"> · {{ formatWardShortTime(seniorAvailability.record_time) }}</template>
                — {{ seniorAvailability.excerpt }}
              </span>
              <span class="mq-status mq-status--success">可直接生成</span>
            </div>

            <div
              v-else
              class="mq-soft wa-senior-gate"
              data-testid="wa-senior-gate-box"
            >
              <input
                v-model="seniorDoctorName"
                :disabled="generating || rewriting"
                type="text"
                class="mq-input"
                placeholder="查房上级医师姓名/职称（必填）"
                aria-label="查房上级医师姓名与职称"
                data-testid="wa-senior-name-input"
                @input="rememberInput"
              >
              <input
                v-model="seniorDoctorOpinion"
                :disabled="generating || rewriting"
                type="text"
                class="mq-input"
                placeholder="上级医师核心意见（必填，须由医师据实填报）"
                aria-label="上级医师核心意见"
                data-testid="wa-senior-opinion-input"
                @input="rememberInput"
              >
              <div class="wa-desc wa-senior-gate__note">
                未见今日上级查房记录，请据实填写查房医师与意见后再生成。
              </div>
            </div>
          </template>

          <textarea
            v-model="doctorSupplement"
            :disabled="generating || rewriting"
            rows="3"
            class="mq-input"
            placeholder="用几句话补充今日床旁情况、查体发现与诊疗判断…"
            aria-label="医生今日补充"
            data-testid="wa-doctor-supplement"
            @input="rememberInput"
          />

          <div class="wa-phrases">
            <button
              v-for="phrase in QUICK_PHRASES"
              :key="phrase"
              type="button"
              class="wa-chip"
              :disabled="generating || rewriting"
              @click="appendPhrase(phrase)"
            >
              + {{ phrase }}
            </button>
          </div>
        </div>
      </div>

      <!-- 步骤 3：病程草稿、溯源/编辑分离、局部改写、5 重巡检与明日计划入待办 -->
      <div
        ref="draftSection"
        class="wa-step wa-result-step"
        :class="{ 'is-done': Boolean(draft) }"
      >
        <div class="wa-step__rail">
          <span class="wa-step__no">3</span>
          <span class="wa-step__line" />
        </div>
        <div class="wa-step__content">
          <div class="wa-step__head">
            <div>
              <h3 class="wa-sub-title">
                病程草稿与依据核验
              </h3>
              <div class="wa-desc">
                {{
                  draft
                    ? '点击角标核对原文'
                    : '仅生成草稿，不写回正式病历'
                }}
              </div>
            </div>

            <div
              v-if="draft"
              style="display: flex; flex-wrap: wrap; gap: 6px"
            >
              <button
                type="button"
                class="mq-btn wa-btn-xs"
                data-testid="wa-draft-toggle-edit"
                @click="toggleEditMode"
              >
                <PenLine :size="13" />
                {{ isEditing ? '返回溯源视图' : '手动编辑' }}
              </button>
              <button
                type="button"
                class="mq-btn wa-btn-xs"
                :disabled="rewriting || generating"
                data-testid="wa-draft-rewrite-concise"
                @click="handleRewrite('concise')"
              >
                <MqIcon
                  name="ai_brief"
                  :size="13"
                />
                局部精简改写
              </button>
              <button
                type="button"
                class="mq-btn wa-btn-xs"
                :disabled="rewriting || generating"
                data-testid="wa-draft-rewrite-evolution"
                @click="handleRewrite('evolution')"
              >
                突出病情演变
              </button>
              <button
                type="button"
                class="mq-btn wa-btn-xs"
                :disabled="rewriting || generating"
                data-testid="wa-draft-rewrite-plan"
                @click="handleRewrite('plan_clarity')"
              >
                理顺诊疗计划
              </button>
              <button
                type="button"
                class="mq-btn wa-btn-xs"
                data-testid="wa-draft-copy"
                @click="copyDraft"
              >
                <MqIcon
                  name="copy"
                  :size="13"
                />
                复制
              </button>
            </div>
          </div>

          <div
            v-if="generating || rewriting"
            class="mq-inset wa-empty-box"
            role="status"
            data-testid="wa-note-generating"
          >
            {{
              rewriting
                ? '正在改写并核对草稿…'
                : `正在整合 ${selectedSourceIds.length} 条勾选取材与您的补充，并执行 5 项辅助核对…`
            }}
          </div>

          <template v-else-if="draft">
            <!-- 手动编辑态（严格与溯源阅读态分离，防丢字） -->
            <div
              v-if="isEditing"
              data-testid="wa-draft-edit-mode"
            >
              <textarea
                v-model="editableDraftText"
                rows="8"
                class="mq-input"
                aria-label="手动编辑病程草稿正文"
                data-testid="wa-draft-editor"
                @input="onManualDraftInput"
              />
              <div
                class="wa-note-toolbar"
                style="margin-top: 6px"
              >
                <span class="wa-desc">
                  {{
                    savingDraft
                      ? '正在自动暂存草稿…'
                      : saveStatusText || `已暂存（版本 v${draft.revision}），切换溯源视图不会丢失手动修改`
                  }}
                </span>
                <button
                  type="button"
                  class="mq-btn wa-btn-xs"
                  :disabled="savingDraft"
                  data-testid="wa-draft-save-btn"
                  @click="persistDraftNow()"
                >
                  立即保存草稿
                </button>
              </div>
            </div>

            <!-- 溯源阅读态 -->
            <div
              v-else
              data-testid="wa-draft-read-mode"
            >
              <div
                v-if="manualDirtyFromStructured"
                class="wa-banner"
                style="margin-bottom: 10px"
                data-testid="wa-draft-manual-preserved-banner"
              >
                <span class="wa-banner__msg">已保留您的手动编辑正文（版本 v{{ draft.revision }}）；如需继续修改或复制最新手改文本，请切回「手动编辑」。</span>
              </div>

              <div class="wa-draft-box">
                <h4>{{ draft.draft_title || '今日病程记录（草稿）' }}</h4>
                <template v-if="draft.paragraphs.length">
                  <p
                    v-for="(para, pIdx) in draft.paragraphs"
                    :key="pIdx"
                    class="wa-draft-para"
                  >
                    <span>{{ para.text }}</span>
                    <button
                      v-for="cid in para.citation_ids"
                      :key="cid"
                      type="button"
                      class="wa-cite"
                      :class="{ 'is-active': activeCitationId === cid }"
                      :data-testid="`wa-cite-${cid}`"
                      @click="toggleCitation(cid)"
                    >
                      {{ citationBadgeFor(cid) }}
                    </button>
                    <span
                      v-if="para.needs_verify"
                      class="wa-flag"
                      :title="para.verify_reason || '需医生核实'"
                    >
                      待核实{{ para.verify_reason ? `：${para.verify_reason}` : '' }}
                    </span>
                  </p>
                </template>
                <p
                  v-else
                  class="wa-draft-para"
                  style="white-space: pre-wrap"
                >
                  {{ editableDraftText || draft.draft_text }}
                </p>
              </div>

              <!-- 原文证据浮卡 -->
              <div
                v-if="activeCitation"
                class="wa-evi"
                data-testid="wa-citation-evidence"
              >
                <span class="wa-cite is-active">{{ formatWardCitationBadge(activeCitation) }}</span>
                <div>
                  <div>{{ activeCitation.snippet || activeCitation.title }}</div>
                  <div class="wa-desc">
                    {{ activeCitation.category_label }} · {{ formatWardShortTime(activeCitation.time) }} · 只读原文依据
                  </div>
                </div>
                <button
                  v-if="activeCitation.document_id"
                  type="button"
                  class="mq-btn wa-btn-ghost wa-btn-xs"
                  @click="$emit('open-document', { documentId: activeCitation.document_id, documentType: activeCitation.table })"
                >
                  查看原文
                </button>
              </div>
            </div>

            <!-- 5 项辅助核对状态条 -->
            <div
              class="wa-qa-strip"
              aria-label="病程草稿五项辅助核对"
              data-testid="wa-quality-checks-strip"
            >
              <span
                class="mq-status"
                :class="qc.copy_warning ? 'mq-status--warning' : 'mq-status--info'"
                data-testid="wa-qc-copy"
              >
                防机械复制 相似度 {{ Math.round((qc.copy_similarity_ratio || 0) * 100) }}%
              </span>
              <span
                class="mq-status"
                :class="qc.relative_date_warnings.length ? 'mq-status--warning' : 'mq-status--info'"
                :title="qc.relative_date_warnings.join('；')"
                data-testid="wa-qc-relative-date"
              >
                {{
                  qc.relative_date_warnings.length
                    ? `相对日期提示 ${qc.relative_date_warnings.length} 处`
                    : '相对日期基础核对通过'
                }}
              </span>
              <span
                class="mq-status"
                :class="qc.order_execution_warnings.length ? 'mq-status--warning' : 'mq-status--info'"
                :title="qc.order_execution_warnings.join('；')"
                data-testid="wa-qc-order-exec"
              >
                {{
                  qc.order_execution_warnings.length
                    ? `医嘱执行表述需核实 (${qc.order_execution_warnings.length})`
                    : '未检出无依据的已执行表述（执行情况以护理单为准）'
                }}
              </span>
              <span
                class="mq-status"
                :class="qc.fabricated_vitals_warnings.length ? 'mq-status--warning' : 'mq-status--info'"
                :title="qc.fabricated_vitals_warnings.join('；')"
                data-testid="wa-qc-vitals"
              >
                {{
                  qc.fabricated_vitals_warnings.length
                    ? `体征核实提醒 (${qc.fabricated_vitals_warnings.length})`
                    : '体征数值基础核对通过（仍须医师复核）'
                }}
              </span>
              <span
                class="mq-status"
                :class="qc.invalid_citations_removed.length ? 'mq-status--warning' : 'mq-status--info'"
                data-testid="wa-qc-citations"
              >
                {{
                  qc.invalid_citations_removed.length
                    ? `已过滤 ${qc.invalid_citations_removed.length} 条非勾选引用`
                    : '引用映射基础核对通过'
                }}
              </span>
            </div>

            <!-- 明日计划确认入待办 -->
            <div
              v-if="draft.extracted_plans.length"
              style="margin-top: 14px"
              data-testid="wa-extracted-plans"
            >
              <div class="wa-step__head">
                <h4 class="wa-sub-title">
                  从草稿提取的诊疗计划
                </h4>
                <span class="wa-desc">核实日期后可加入「我的待办」</span>
              </div>
              <div class="mq-inset">
                <div
                  v-for="(plan, idx) in draft.extracted_plans"
                  :key="`${plan.content}-${idx}`"
                  class="wa-plan-row"
                  :data-testid="`wa-plan-row-${idx}`"
                >
                  <div>
                    <div>{{ plan.content }}</div>
                    <div class="wa-desc">
                      {{ WARD_TODO_CATEGORY_LABELS[plan.category] || plan.category }}
                      <template v-if="plan.suggested_due_date && !plan.needs_date_confirmation">
                        · 建议日期 {{ plan.suggested_due_date }}
                      </template>
                      <template v-else>
                        · 日期未明确，请自选待办日期
                      </template>
                    </div>
                  </div>
                  <div class="wa-plan-actions">
                    <input
                      v-if="planNeedsDate(plan) && !isPlanAdded(plan.content)"
                      v-model="planSelectedDates[idx]"
                      type="date"
                      class="mq-input wa-plan-date-input"
                      aria-label="选择计划待办日期"
                      :data-testid="`wa-plan-date-${idx}`"
                    >
                    <span
                      v-if="isPlanAdded(plan.content)"
                      class="mq-status mq-status--success"
                    >
                      {{ planAddedLabel(plan, idx) }}
                    </span>
                    <button
                      v-else
                      type="button"
                      class="mq-btn wa-btn-ghost wa-btn-xs"
                      :disabled="addingPlanIdx === idx || (planNeedsDate(plan) && !planDueDate(plan, idx))"
                      :data-testid="`wa-add-plan-${idx}`"
                      @click="confirmPlanToTodo(plan, idx)"
                    >
                      <MqIcon
                        name="add"
                        :size="13"
                      />
                      确认加入待办
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <div
            v-else
            class="mq-soft wa-empty-box"
            data-testid="wa-note-empty-hint"
          >
            请核对原始病历及护理单，复核体征、查体和医嘱执行情况。
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, toRef, watch } from 'vue'
import { PenLine } from 'lucide-vue-next'
import { useWardNoteSession } from './useWardNoteSession'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import {
  createWardTodos,
  formatWardCitationBadge,
  formatWardShortTime,
  generateWardDailyNote,
  getActiveWardClinicalSourceId,
  prepareWardDailyNote,
  rewriteWardDailyNote,
  saveWardDailyNoteDraft,
  WARD_TODO_CATEGORY_LABELS,
  WardAssistantApiError,
  type WardDailyNoteCitation,
  type WardDailyNoteDraft,
  type WardDailyNoteSourceItem,
  type WardDailyNoteType,
  type WardExtractedPlanItem,
  type WardRewriteAction,
  type WardRosterPatient,
  type WardSeniorRoundAvailability,
} from '@/services/ward-assistant-service'

const QUICK_PHRASES = ['生命体征平稳', '切口愈合良好', '昨夜已排气', '饮食睡眠可', '继续当前治疗', '明日复查电解质'] as const
const MATERIAL_CHANGED_MSG = '病历材料已更新，请重新核对勾选取材后再生成'

const props = defineProps<{ patient: WardRosterPatient; existingTodoTexts?: readonly string[]; sourceRevision?: number }>()
const emit = defineEmits<{ 'open-document': [payload: PanoramaOpenDocumentPayload]; 'todos-added': [count: number]; notify: [message: string] }>()

const noteSession = useWardNoteSession(toRef(props, 'sourceRevision'))
const showSources = ref(false)
const draftSection = ref<HTMLElement | null>(null)
const noteType = ref<WardDailyNoteType>('daily_course')
const prepareLoading = ref(false)
const prepareError = ref('')
const hasStructuredVitals = ref(false)
const noteDate = ref('')
const catalogVersion = ref('')
const sources = shallowRef<WardDailyNoteSourceItem[]>([])
const selectedSourceIds = ref<string[]>([])
const doctorSupplement = ref('')
const seniorAvailability = ref<WardSeniorRoundAvailability>({ found: false, physician_name: '', physician_title: '', record_time: '', excerpt: '' })
const seniorDoctorName = ref('')
const seniorDoctorOpinion = ref('')

const draft = shallowRef<WardDailyNoteDraft | null>(null)
const isEditing = ref(false)
const editableDraftText = ref('')
const lastStructuredDraftText = ref('')
const activeCitationId = ref<string | null>(null)

const generating = ref(false)
const rewriting = ref(false)
const savingDraft = ref(false)
const saveStatusText = ref('')
const actionError = ref('')
const materialChangedNotice = ref('')
const hasConflictError = ref(false)
const addingPlanIdx = ref<number | null>(null)
const confirmedPlanTexts = ref<string[]>([])
const confirmedPlanDates = reactive<Record<string, string>>({})
const planSelectedDates = reactive<Record<number, string>>({})

let prepareController: AbortController | null = null
let generateController: AbortController | null = null
let rewriteController: AbortController | null = null
let prepareSeq = 0
let saveDebounceTimer: ReturnType<typeof setTimeout> | null = null
let boundCaseRef: { institute_id: string; patient_id: string; visit_id: string } | null = null
let boundClinicalSourceId = ''
let boundActor = ''
let inputKey = ''

// 只在医生主动编辑时缓存，不让切换患者时的清空、异步回填覆盖别的输入。
function rememberInput() {
  if (!inputKey || noteSession.actor.value !== boundActor || getActiveWardClinicalSourceId() !== boundClinicalSourceId) return
  noteSession.pending.set(inputKey, {
    supplement: doctorSupplement.value,
    seniorName: seniorDoctorName.value,
    seniorOpinion: seniorDoctorOpinion.value,
    selectedIds: [...selectedSourceIds.value],
    catalogVersion: catalogVersion.value,
  })
}

function restoreInput() {
  if (!boundCaseRef || boundActor !== noteSession.actor.value) return
  inputKey = noteSession.keyFor(boundCaseRef, boundClinicalSourceId, noteDate.value, noteType.value)
  const cached = noteSession.pending.get(inputKey)
  if (!cached) return
  doctorSupplement.value = cached.supplement
  if (!seniorAvailability.value.found) {
    seniorDoctorName.value = cached.seniorName
    seniorDoctorOpinion.value = cached.seniorOpinion
  }
  const valid = new Set(sources.value.map((s) => s.source_id))
  selectedSourceIds.value = cached.selectedIds.filter(id => valid.has(id))
  if (cached.catalogVersion !== catalogVersion.value || selectedSourceIds.value.length !== cached.selectedIds.length) {
    materialChangedNotice.value = MATERIAL_CHANGED_MSG
    showSources.value = true
  }
}

function showGeneratedDraft() {
  noteSession.pending.delete(inputKey)
  showSources.value = false
  const seq = prepareSeq
  void nextTick(() => {
    if (seq === prepareSeq) draftSection.value?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
  })
}

const seniorGateBlocked = computed(() => noteType.value === 'senior_round' && !seniorAvailability.value.found && (!seniorDoctorName.value.trim() || !seniorDoctorOpinion.value.trim()))
const generateDisabled = computed(() => generating.value || rewriting.value || prepareLoading.value || seniorGateBlocked.value)
const manualDirtyFromStructured = computed(() => Boolean(draft.value) && editableDraftText.value.trim() !== '' && editableDraftText.value !== lastStructuredDraftText.value)
const qc = computed(() => draft.value?.quality_checks ?? { invalid_citations_removed: [], order_execution_warnings: [], copy_similarity_ratio: 0, copy_sentence_coverage: 0, copy_warning: false, relative_date_warnings: [], fabricated_vitals_warnings: [] })

const activeCitation = computed<WardDailyNoteCitation | null>(() => {
  if (!activeCitationId.value || !draft.value) return null
  const found = draft.value.citations.find((c) => c.source_id === activeCitationId.value)
  if (found) return found
  const src = sources.value.find((s) => s.source_id === activeCitationId.value)
  return src ? { source_id: src.source_id, index: src.display_index ?? src.citation_index, display_index: src.display_index, display_label: src.display_label, title: src.title, category_label: src.category_label, time: src.time, snippet: src.snippet, document_id: src.document_id, table: src.table } : null
})

function citationBadgeFor(sourceId: string): string {
  const fromDraft = draft.value?.citations.find((c) => c.source_id === sourceId)
  if (fromDraft) return formatWardCitationBadge(fromDraft)
  const fromSrc = sources.value.find((s) => s.source_id === sourceId)
  return fromSrc ? formatWardCitationBadge(fromSrc) : '1'
}

function toggleCitation(sourceId: string) { activeCitationId.value = activeCitationId.value === sourceId ? null : sourceId }
function toggleSource(sourceId: string) {
  selectedSourceIds.value = selectedSourceIds.value.includes(sourceId) ? selectedSourceIds.value.filter((id) => id !== sourceId) : [...selectedSourceIds.value, sourceId]
  rememberInput()
}
function selectAllSources(checked: boolean) {
  selectedSourceIds.value = checked ? sources.value.map((s) => s.source_id) : []
  rememberInput()
}
function appendPhrase(phrase: string) {
  const cur = doctorSupplement.value.replace(/[。；\s]+$/, '')
  doctorSupplement.value = cur ? `${cur}；${phrase}。` : `${phrase}。`
  rememberInput()
}

function flushPendingDraftSaveSync() {
  if (!saveDebounceTimer) return
  clearTimeout(saveDebounceTimer)
  saveDebounceTimer = null
  if (!draft.value || !boundCaseRef || !boundClinicalSourceId || noteSession.actor.value !== boundActor) return
  void saveWardDailyNoteDraft({
    ...boundCaseRef, clinical_source_id: boundClinicalSourceId, note_type: noteType.value, note_date: noteDate.value || draft.value.note_date || undefined,
    expected_revision: draft.value.revision, selected_source_ids: [...selectedSourceIds.value], doctor_supplement: doctorSupplement.value,
    draft_title: draft.value.draft_title, draft_text: editableDraftText.value, paragraphs: draft.value.paragraphs,
    citations: draft.value.citations, extracted_plans: draft.value.extracted_plans, quality_checks: draft.value.quality_checks, senior_round_fact: draft.value.senior_round_fact,
  }).catch(() => {})
}

function switchNoteType(nextType: WardDailyNoteType) {
  if (noteType.value === nextType) return
  flushPendingDraftSaveSync()
  noteType.value = nextType
  void loadPrepare()
}

function clearPlanSelectedDates() { for (const k of Object.keys(planSelectedDates)) delete planSelectedDates[Number(k)] }
function planNeedsDate(plan: WardExtractedPlanItem): boolean { return Boolean(plan.needs_date_confirmation || !plan.suggested_due_date) }
function planDueDate(plan: WardExtractedPlanItem, idx: number): string {
  return planNeedsDate(plan) ? (planSelectedDates[idx] || '').trim() : (planSelectedDates[idx] || plan.suggested_due_date || '').trim()
}

function applyLoadedDraft(nextDraft: WardDailyNoteDraft | null) {
  draft.value = nextDraft
  activeCitationId.value = null
  clearPlanSelectedDates()
  if (nextDraft) {
    if (nextDraft.catalog_version) catalogVersion.value = nextDraft.catalog_version
    const structuredText = nextDraft.paragraphs.length ? nextDraft.paragraphs.map((p) => p.text).join('\n') : nextDraft.draft_text || ''
    editableDraftText.value = nextDraft.draft_text || structuredText
    lastStructuredDraftText.value = structuredText
    if (nextDraft.doctor_supplement) doctorSupplement.value = nextDraft.doctor_supplement
    if (Array.isArray(nextDraft.selected_source_ids)) {
      const validIds = new Set(sources.value.map((s) => s.source_id))
      selectedSourceIds.value = nextDraft.selected_source_ids.filter((id) => validIds.has(id))
    }
    if (nextDraft.senior_round_fact?.physician_name) seniorDoctorName.value = nextDraft.senior_round_fact.physician_name
    if (nextDraft.senior_round_fact?.opinion) seniorDoctorOpinion.value = nextDraft.senior_round_fact.opinion
  } else {
    editableDraftText.value = ''
    lastStructuredDraftText.value = ''
  }
}

function resetLocalState() {
  inputKey = ''
  showSources.value = false
  noteDate.value = ''
  if (saveDebounceTimer) { clearTimeout(saveDebounceTimer); saveDebounceTimer = null }
  generateController?.abort(); rewriteController?.abort()
  generating.value = false; rewriting.value = false; savingDraft.value = false; addingPlanIdx.value = null
  boundCaseRef = null; boundClinicalSourceId = ''; prepareError.value = ''; actionError.value = ''; materialChangedNotice.value = ''
  hasConflictError.value = false; saveStatusText.value = ''; catalogVersion.value = ''; sources.value = []; selectedSourceIds.value = []
  doctorSupplement.value = ''; seniorDoctorName.value = ''; seniorDoctorOpinion.value = ''
  seniorAvailability.value = { found: false, physician_name: '', physician_title: '', record_time: '', excerpt: '' }
  draft.value = null; isEditing.value = false; editableDraftText.value = ''; lastStructuredDraftText.value = ''
  activeCitationId.value = null; confirmedPlanTexts.value = []; clearPlanSelectedDates()
  for (const k of Object.keys(confirmedPlanDates)) delete confirmedPlanDates[k]
}

async function refreshMaterialCatalogPreservingInput(reqSeq: number, reqNoteType: WardDailyNoteType) {
  const savedSupplement = doctorSupplement.value
  const savedSeniorName = seniorDoctorName.value
  const savedSeniorOpinion = seniorDoctorOpinion.value
  const savedSelected = new Set(selectedSourceIds.value)
  try {
    const res = await prepareWardDailyNote({
      institute_id: props.patient.institute_id, patient_id: props.patient.patient_id, visit_id: props.patient.visit_id, note_type: reqNoteType,
    })
    if (reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    if (res.note_date !== noteDate.value) {
      // 跨日后重新按新日期准备取材，旧日输入不得带入。
      await loadPrepare()
      return
    }
    hasStructuredVitals.value = Boolean(res.has_structured_vitals)
    noteDate.value = res.note_date || noteDate.value
    catalogVersion.value = res.catalog_version || ''
    sources.value = Array.isArray(res.sources) ? res.sources : []
    const retained = sources.value.filter((s) => savedSelected.has(s.source_id)).map((s) => s.source_id)
    selectedSourceIds.value = retained
    showSources.value = true
    if (res.senior_round_availability) seniorAvailability.value = res.senior_round_availability
  } catch {
    // 刷新失败时仍保留医生补充与材料变更提示
  } finally {
    if (reqSeq === prepareSeq && noteType.value === reqNoteType) {
      doctorSupplement.value = savedSupplement
      seniorDoctorName.value = savedSeniorName
      seniorDoctorOpinion.value = savedSeniorOpinion
    }
  }
}

async function loadPrepare() {
  const { institute_id, patient_id, visit_id } = props.patient
  const seq = ++prepareSeq
  prepareController?.abort()
  const localController = new AbortController()
  prepareController = localController
  resetLocalState()
  if (!buildCaseRecordKey(institute_id, patient_id, visit_id)) {
    prepareLoading.value = false
    prepareError.value = '住院信息不完整，请重新选择患者。'
    return
  }
  boundActor = noteSession.actor.value
  boundCaseRef = { institute_id, patient_id, visit_id }
  boundClinicalSourceId = getActiveWardClinicalSourceId()
  prepareLoading.value = true
  try {
    const res = await prepareWardDailyNote({ institute_id, patient_id, visit_id, note_type: noteType.value }, { signal: localController.signal })
    if (seq !== prepareSeq || localController.signal.aborted) return
    hasStructuredVitals.value = Boolean(res.has_structured_vitals)
    noteDate.value = res.note_date || ''
    catalogVersion.value = res.catalog_version || ''
    sources.value = Array.isArray(res.sources) ? res.sources : []
    selectedSourceIds.value = sources.value.filter((s) => s.default_selected !== false).map((s) => s.source_id)
    seniorAvailability.value = res.senior_round_availability ?? { found: false, physician_name: '', physician_title: '', record_time: '', excerpt: '' }
    applyLoadedDraft(res.draft)
    restoreInput()
  } catch (err) {
    if (seq !== prepareSeq || localController.signal.aborted) return
    prepareError.value = err instanceof WardAssistantApiError ? err.message : '读取今日病程取材失败，请稍后重试'
  } finally {
    if (seq === prepareSeq) prepareLoading.value = false
  }
}

async function handleGenerate() {
  if (generateDisabled.value) return
  if (saveDebounceTimer) { clearTimeout(saveDebounceTimer); saveDebounceTimer = null }
  const reqSeq = prepareSeq
  const reqNoteType = noteType.value
  actionError.value = ''; materialChangedNotice.value = ''; hasConflictError.value = false
  generateController?.abort(); rewriteController?.abort()
  const localController = new AbortController()
  generateController = localController
  generating.value = true
  try {
    const generated = await generateWardDailyNote(
      {
        institute_id: props.patient.institute_id, patient_id: props.patient.patient_id, visit_id: props.patient.visit_id,
        note_type: reqNoteType, note_date: noteDate.value || undefined, selected_source_ids: [...selectedSourceIds.value],
        doctor_supplement: doctorSupplement.value, expected_revision: draft.value?.revision,
        expected_catalog_version: catalogVersion.value || undefined,
        senior_doctor_name: reqNoteType === 'senior_round' && !seniorAvailability.value.found ? seniorDoctorName.value.trim() : undefined,
        senior_doctor_opinion: reqNoteType === 'senior_round' && !seniorAvailability.value.found ? seniorDoctorOpinion.value.trim() : undefined,
      },
      { signal: localController.signal },
    )
    if (localController.signal.aborted || reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    isEditing.value = false
    applyLoadedDraft(generated)
    showGeneratedDraft()
    emit('notify', '今日病程草稿已生成，请核实后使用')
  } catch (err) {
    if (localController.signal.aborted || reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    if (err instanceof WardAssistantApiError && err.status === 409 && err.code === 'material_catalog_changed') {
      materialChangedNotice.value = MATERIAL_CHANGED_MSG
      emit('notify', MATERIAL_CHANGED_MSG)
      await refreshMaterialCatalogPreservingInput(reqSeq, reqNoteType)
    } else if (err instanceof WardAssistantApiError && err.status === 409) {
      hasConflictError.value = true
      actionError.value = '草稿已在其他窗口更新（版本冲突），请先重新加载最新草稿后再生成。'
    } else if (err instanceof WardAssistantApiError && err.code === 'senior_round_fact_required') {
      actionError.value = '系统今日未见上级医师查房记录，请先据实填写查房医师与核心意见。'
    } else {
      actionError.value = err instanceof WardAssistantApiError ? err.message : '生成今日病程失败，请稍后重试'
    }
  } finally {
    if (generateController === localController) generating.value = false
  }
}

async function handleRewrite(action: WardRewriteAction) {
  if (!draft.value || rewriting.value || generating.value) return
  if (saveDebounceTimer) { clearTimeout(saveDebounceTimer); saveDebounceTimer = null }
  const reqSeq = prepareSeq
  const reqNoteType = noteType.value
  actionError.value = ''; materialChangedNotice.value = ''; hasConflictError.value = false
  rewriteController?.abort()
  const localController = new AbortController()
  rewriteController = localController
  rewriting.value = true
  try {
    const manualDirty = manualDirtyFromStructured.value
    const updated = await rewriteWardDailyNote(
      {
        institute_id: props.patient.institute_id, patient_id: props.patient.patient_id, visit_id: props.patient.visit_id,
        note_type: reqNoteType, note_date: noteDate.value || draft.value.note_date || undefined, action,
        draft_title: draft.value.draft_title || undefined, draft_text: editableDraftText.value || draft.value.draft_text,
        paragraphs: manualDirty ? undefined : draft.value.paragraphs, selected_source_ids: [...selectedSourceIds.value],
        doctor_supplement: doctorSupplement.value, expected_revision: draft.value.revision,
        expected_catalog_version: catalogVersion.value || undefined,
        senior_doctor_name: reqNoteType === 'senior_round' && !seniorAvailability.value.found ? seniorDoctorName.value.trim() : undefined,
        senior_doctor_opinion: reqNoteType === 'senior_round' && !seniorAvailability.value.found ? seniorDoctorOpinion.value.trim() : undefined,
      },
      { signal: localController.signal },
    )
    if (localController.signal.aborted || reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    isEditing.value = false
    applyLoadedDraft(updated)
    showGeneratedDraft()
    emit('notify', '草稿已更新，请核实后使用')
  } catch (err) {
    if (localController.signal.aborted || reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    if (err instanceof WardAssistantApiError && err.status === 409 && err.code === 'material_catalog_changed') {
      materialChangedNotice.value = MATERIAL_CHANGED_MSG
      emit('notify', MATERIAL_CHANGED_MSG)
      await refreshMaterialCatalogPreservingInput(reqSeq, reqNoteType)
    } else if (err instanceof WardAssistantApiError && err.status === 409) {
      hasConflictError.value = true
      actionError.value = '草稿已在其他窗口更新（版本冲突），请先重新加载最新草稿后再改写。'
    } else {
      actionError.value = err instanceof WardAssistantApiError ? err.message : '局部改写失败，请稍后重试'
    }
  } finally {
    if (rewriteController === localController) rewriting.value = false
  }
}

function toggleEditMode() {
  if (!draft.value) return
  if (!isEditing.value && !editableDraftText.value) editableDraftText.value = draft.value.draft_text || ''
  isEditing.value = !isEditing.value
}

function onManualDraftInput() {
  saveStatusText.value = '有未保存修改…'
  if (saveDebounceTimer) clearTimeout(saveDebounceTimer)
  saveDebounceTimer = setTimeout(() => { void persistDraftNow() }, 800)
}

async function persistDraftNow() {
  if (!draft.value) return
  if (saveDebounceTimer) { clearTimeout(saveDebounceTimer); saveDebounceTimer = null }
  const reqSeq = prepareSeq
  const reqNoteType = noteType.value
  savingDraft.value = true; actionError.value = ''; hasConflictError.value = false
  try {
    const saved = await saveWardDailyNoteDraft({
      ...(boundCaseRef ?? { institute_id: props.patient.institute_id, patient_id: props.patient.patient_id, visit_id: props.patient.visit_id }),
      clinical_source_id: boundClinicalSourceId || undefined, note_type: reqNoteType, note_date: noteDate.value || draft.value.note_date || undefined,
      expected_revision: draft.value.revision, selected_source_ids: [...selectedSourceIds.value], doctor_supplement: doctorSupplement.value,
      draft_title: draft.value.draft_title, draft_text: editableDraftText.value, paragraphs: draft.value.paragraphs,
      citations: draft.value.citations, extracted_plans: draft.value.extracted_plans, quality_checks: draft.value.quality_checks, senior_round_fact: draft.value.senior_round_fact,
    })
    if (reqSeq !== prepareSeq || noteType.value !== reqNoteType || !draft.value) return
    draft.value = { ...draft.value, ...saved }
    saveStatusText.value = `已保存（版本 v${saved.revision}）`
  } catch (err) {
    if (reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    if (err instanceof WardAssistantApiError && err.status === 409) {
      hasConflictError.value = true
      actionError.value = '草稿已在其他窗口更新（版本冲突），请先重新加载最新草稿后再保存。'
      saveStatusText.value = '版本冲突，未覆盖'
    } else {
      actionError.value = err instanceof WardAssistantApiError ? err.message : '保存草稿失败'
    }
  } finally {
    if (reqSeq === prepareSeq && noteType.value === reqNoteType) savingDraft.value = false
  }
}

async function copyDraft() {
  const text = (editableDraftText.value || draft.value?.draft_text || '').trim()
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    emit('notify', '病程草稿已复制（仅草稿，请核实后使用）')
  } catch {
    emit('notify', '当前浏览器不支持剪贴板写入，请手动复制')
  }
}

function isPlanAdded(content: string): boolean {
  const norm = content.trim()
  return confirmedPlanTexts.value.includes(norm) || Boolean(props.existingTodoTexts?.some((t) => t.trim() === norm))
}

function planAddedLabel(plan: WardExtractedPlanItem, idx: number): string {
  const norm = plan.content.trim()
  const actualDate =
    confirmedPlanDates[norm] ||
    planDueDate(plan, idx) ||
    (!plan.needs_date_confirmation ? plan.suggested_due_date || '' : '')
  return actualDate ? `已加入待办（${actualDate}）` : '已加入待办'
}

async function confirmPlanToTodo(plan: WardExtractedPlanItem, idx: number) {
  if (isPlanAdded(plan.content)) return
  const dueDate = planDueDate(plan, idx)
  if (planNeedsDate(plan) && !dueDate) return
  const reqSeq = prepareSeq
  const reqNoteType = noteType.value
  addingPlanIdx.value = idx
  actionError.value = ''
  try {
    await createWardTodos([
      {
        institute_id: props.patient.institute_id, patient_id: props.patient.patient_id, visit_id: props.patient.visit_id,
        category: plan.category || 'review', source_type: 'daily_note_plan', content: plan.content,
        due_date: dueDate || undefined, ...(dueDate ? {} : { due_preset: 'tomorrow' as const }),
      },
    ])
    if (reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    const norm = plan.content.trim()
    confirmedPlanTexts.value = [...confirmedPlanTexts.value, norm]
    if (dueDate) confirmedPlanDates[norm] = dueDate
    emit('todos-added', 1)
    emit('notify', dueDate ? `已加入待办（${dueDate}，跨天保留）` : '已加入待办（跨天保留）')
  } catch (err) {
    if (reqSeq !== prepareSeq || noteType.value !== reqNoteType) return
    actionError.value = err instanceof WardAssistantApiError ? err.message : '加入待办失败'
  } finally {
    if (reqSeq === prepareSeq && noteType.value === reqNoteType) addingPlanIdx.value = null
  }
}

watch(
  [
    () => buildCaseRecordKey(props.patient.institute_id, props.patient.patient_id, props.patient.visit_id),
    () => props.sourceRevision,
    noteSession.actor,
  ],
  (_next, prev) => {
    if (prev !== undefined) flushPendingDraftSaveSync()
    void loadPrepare()
  },
  { immediate: true, flush: 'sync' },
)

onBeforeUnmount(() => {
  flushPendingDraftSaveSync()
  prepareSeq += 1
  prepareController?.abort(); generateController?.abort(); rewriteController?.abort()
  if (saveDebounceTimer) clearTimeout(saveDebounceTimer)
})
</script>

<style scoped src="../../styles/ward-assistant.css"></style>

<style scoped>
.wa-daily-note {
  min-width: 0;
  container-type: inline-size;
  overflow-wrap: anywhere;
}

.wa-note-toolbar {
  gap: 6px;
  margin-bottom: 8px;
}

.wa-step {
  gap: 8px;
}

.wa-step__content {
  padding-bottom: 8px;
}

.wa-step__head {
  margin-bottom: 6px;
}

.wa-source-scroll {
  max-height: min(32vh, 320px);
  overflow-y: auto;
}

.wa-qa-strip .mq-status,
.wa-plan-actions .mq-status {
  max-width: 100%;
  white-space: normal;
  height: auto;
}

@container (max-width: 540px) {
  .wa-step {
    display: block;
  }

  .wa-step__rail {
    display: none;
  }

  .wa-senior-gate,
  .wa-plan-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }

  .wa-note-toolbar .mq-segmented__item {
    padding-inline: 8px;
  }
}
</style>
