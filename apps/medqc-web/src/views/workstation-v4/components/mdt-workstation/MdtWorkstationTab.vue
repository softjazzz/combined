<template>
  <div
    class="mdt-ws-stage"
    data-testid="mdt-workstation-tab"
  >
    <!-- 左侧 280px 共享患者资料栏（原始诊断 + 8 类 7 态覆盖 + 截止时点检验趋势） -->
    <aside
      class="mdt-ws-side"
      aria-label="MDT 患者临床资料"
      data-testid="mdt-facts-rail"
    >
      <div class="mdt-ws-side__head">
        <span>患者资料</span>
        <small>按当前取材时点对齐</small>
      </div>
      <div class="mdt-ws-side__body">
        <section class="mdt-ws-blk">
          <h4>
            <span>原始诊断</span>
            <span class="mdt-ws-blk__r">程序直读 · 只读</span>
          </h4>
          <ol
            v-if="railDiagnoses.length"
            class="mdt-ws-dxl"
          >
            <li
              v-for="(dx, idx) in railDiagnoses.slice(0, 6)"
              :key="idx"
            >
              {{ dx.diagnosis_name }}
            </li>
          </ol>
          <p
            v-else
            class="mdt-ws-empty"
          >
            {{ activeDraft ? '本例截止时点暂无独立结构化诊断记录' : '生成或打开草稿后同步展示结构化诊断' }}
          </p>
        </section>

        <section
          class="mdt-ws-blk"
          data-testid="mdt-source-coverage-rail"
        >
          <h4>
            <span>本次住院资料</span>
            <span class="mdt-ws-blk__r">
              {{ activeCutoffShort ? `截至 ${activeCutoffShort}` : '7 态覆盖' }}
            </span>
          </h4>
          <div
            v-if="coverageItems.length"
            class="mdt-ws-srcs"
          >
            <div
              v-for="item in coverageItems"
              :key="item.source_key"
              class="mdt-ws-src-row"
              :title="item.basis || ''"
              :data-testid="`mdt-cov-${item.source_key}`"
              :data-status="item.status"
            >
              <span>{{ item.label }}</span>
              <em :class="coverageTone(item.status)">
                {{ formatCoverageLabel(item) }}
              </em>
            </div>
          </div>
          <p
            v-else-if="loading"
            class="mdt-ws-empty"
          >
            正在核对来源覆盖…
          </p>
          <p
            v-else
            class="mdt-ws-empty"
          >
            {{ historyOnly ? '当前仅开放历史材料只读查看' : '暂未获取来源覆盖信息' }}
          </p>
          <div class="mdt-ws-src-acts">
            <button
              type="button"
              class="mq-btn mdt-ws-btn"
              :disabled="loading || viewMode === 'progress'"
              data-testid="mdt-refresh-coverage-btn"
              @click="refreshMaterialCoverage()"
            >
              {{ viewMode === 'progress' ? '生成进行中…' : loading ? '读取中…' : '重新读取资料' }}
            </button>
          </div>
        </section>

        <section
          class="mdt-ws-blk"
          data-testid="mdt-lab-trends-rail"
        >
          <h4>
            <span>关键检验趋势</span>
            <span class="mdt-ws-blk__r">
              {{ activeCutoffShort ? `≤ ${activeCutoffShort}` : '公共趋势底座' }}
            </span>
          </h4>
          <p
            v-if="loading && !displayedTrendItems.length"
            class="mdt-ws-empty"
          >
            正在按取材时点计算检验趋势…
          </p>
          <template v-else-if="displayedTrendItems.length">
            <div
              v-for="item in displayedTrendItems.slice(0, 4)"
              :key="item.trend_key"
              class="mdt-ws-trend"
            >
              <div class="mdt-ws-trend__top">
                <span class="mdt-ws-trend__nm">{{ item.canonical_name }}</span>
                <span
                  class="mdt-ws-trend__sp"
                  :class="{ 'is-conflict': item.specimen === '来源冲突（待核）' }"
                >
                  {{ item.specimen || '未注明' }}
                </span>
                <span class="mdt-ws-trend__v">{{ item.numeric_change }}</span>
              </div>
              <div class="mdt-ws-trend__layers">
                <span>{{ item.reference_shift }}</span>
                <span>{{ item.clinical_direction }}</span>
              </div>
            </div>
          </template>
          <p
            v-else
            class="mdt-ws-empty"
          >
            {{
              trendUnavailableHint
                || '当前取值截止时点前暂未读取到可展示的结构化检验趋势'
            }}
          </p>
        </section>
      </div>
    </aside>

    <!-- 中右主体：草稿/已签署纸面审阅 OR 纸面内起草前确认 OR 进度跟踪 -->
    <div class="mdt-ws-main">
      <div
        v-if="blockedReason"
        class="mdt-ws-center-msg"
        role="alert"
        data-testid="mdt-workstation-blocked"
      >
        <div class="mdt-ws-msg-card">
          <strong>无法进入 MDT 讨论材料</strong>
          <p>{{ blockedReason }}</p>
          <button
            type="button"
            class="mq-btn mdt-ws-btn"
            @click="bootstrap()"
          >
            重新加载
          </button>
        </div>
      </div>

      <MdtMaterialView
        v-else-if="viewMode === 'review' && activeMaterialId"
        :key="activeMaterialId"
        embedded
        :case-ref="identity"
        :material-id="activeMaterialId"
        :versions="versions"
        @reconfigure="openPrepare"
        @regenerate="openRegenerate"
        @select-version="selectVersion"
        @draft-change="handleDraftChange"
      />

      <div
        v-else-if="viewMode === 'progress' && activeJob"
        class="mdt-ws-prep-layout"
      >
        <div class="mdt-ws-prep-desk">
          <article class="mdt-ws-prep-paper">
            <h2>正在生成 MDT 讨论材料</h2>
            <p class="mdt-ws-prep-lead">
              取材范围 · 截至 {{ formatPaddedQcTaskDateTime(activeJob.cutoff_time) }}
            </p>
            <div
              v-if="jobError"
              class="mdt-ws-alert"
              role="alert"
            >
              {{ jobError }}
              <button
                type="button"
                class="mq-btn mdt-ws-btn"
                @click="openPrepare()"
              >
                返回配置
              </button>
            </div>
            <div
              v-else
              class="mdt-ws-progress-box"
              role="status"
            >
              <div class="mdt-ws-progress-row">
                <strong>{{ jobStageLabel }}</strong>
                <span class="mq-mono">{{ jobState?.percent ?? 10 }}%</span>
              </div>
              <progress
                max="100"
                :value="jobState?.percent ?? 10"
                class="mdt-ws-progress-bar"
              />
              <p class="mdt-ws-empty">
                生成完成后将自动进入 A4 临床会诊纸面审阅，全程零红黄灯。
              </p>
            </div>
          </article>
        </div>
        <aside class="mdt-ws-prep-rail">
          <div class="mdt-ws-rail-head">版本记录</div>
          <div class="mdt-ws-rail-body">
            <button
              v-for="ver in versions"
              :key="ver.material_id"
              type="button"
              class="mdt-ws-ver-item"
              :disabled="!isReadableVersionStatus(ver.status)"
              @click="selectVersion(ver.material_id)"
            >
              <strong>V{{ ver.version }}</strong>
              <span>{{ versionStatusLabel(ver.status) }}</span>
            </button>
          </div>
        </aside>
      </div>

      <!-- 纸面内起草前确认（MdtPrepareSheet，取代旧弹窗） -->
      <div
        v-else
        class="mdt-ws-prep-layout"
        data-testid="mdt-prepare-sheet"
      >
        <div class="mdt-ws-prep-desk">
          <div class="mdt-ws-prep-bar">
            <span>MDT 起草前确认 · 左侧患者资料实时对照</span>
            <button
              v-if="readableVersions.length"
              type="button"
              class="mq-btn mdt-ws-btn"
              data-testid="mdt-back-latest-readable-btn"
              @click="selectVersion(readableVersions[0].material_id)"
            >
              返回最新{{ readableVersions[0].status === 'reviewed' ? '已审核版' : readableVersions[0].status === 'archived' ? '归档版' : '草稿' }} V{{ readableVersions[0].version }}
            </button>
          </div>

          <article class="mdt-ws-prep-paper">
            <template v-if="historyOnly">
              <h2>历史 MDT 材料（只读）</h2>
              <p class="mdt-ws-prep-lead">
                当前环境或账号仅开放已授权历史 MDT 材料查看，请从右侧选择版本。
              </p>
            </template>
            <template v-else-if="loading && !prepared">
              <h2>正在准备病例材料…</h2>
              <p class="mdt-ws-prep-lead">
                正在读取当前病例在授权取材范围内的文书、检验、检查与医嘱状态。
              </p>
            </template>
            <template v-else-if="scopeError && !prepared">
              <div data-testid="mdt-scope-error-card">
                <h2>目标取材范围读取失败</h2>
                <p class="mdt-ws-prep-lead">
                  {{ scopeError }}
                </p>
                <p
                  v-if="targetScope"
                  class="mdt-ws-notice"
                >
                  锁定取材范围：{{ modeLabel(targetScope.mode) }} · 截至 {{ formatPaddedQcTaskDateTime(targetScope.cutoff_time) }}。为防止旧版本修订号与最新取材范围混用，当前已禁止提交。
                </p>
                <div class="mdt-ws-q-acts">
                  <button
                    type="button"
                    class="mq-btn mq-btn--primary mdt-ws-btn--primary"
                    data-testid="mdt-retry-target-scope-btn"
                    :disabled="loading"
                    @click="retryTargetScope()"
                  >
                    重试读取目标取材范围
                  </button>
                  <button
                    type="button"
                    class="mq-btn mdt-ws-btn"
                    data-testid="mdt-switch-latest-scope-btn"
                    :disabled="loading"
                    @click="switchToLatestScope()"
                  >
                    改用最新取材范围重新准备
                  </button>
                </div>
              </div>
            </template>
            <template v-else-if="failure">
              <h2>读取病例资料失败</h2>
              <p class="mdt-ws-prep-lead">{{ failure }}</p>
              <button
                type="button"
                class="mq-btn mq-btn--primary mdt-ws-btn--primary"
                @click="bootstrap()"
              >
                重试
              </button>
            </template>
            <template v-else-if="prepared">
              <h2>起草前确认 · MDT 讨论材料</h2>
              <p class="mdt-ws-prep-lead">
                核实取材范围与拟讨论议题后生成六部分会诊单，不修改原始病历。
              </p>

              <div
                v-if="regenBase"
                class="mdt-ws-notice"
                data-testid="mdt-regen-lock-notice"
              >
                正在基于 V{{ regenBase.version }}（r{{ regenBase.revision }}）重新配置或生成新版本，已锁定并发版本基准；如期间原稿被修改将拒绝提交并提示冲突。
              </div>

              <div
                v-if="scopeStaleNotice"
                class="mdt-ws-notice"
                role="status"
                data-testid="mdt-scope-stale-notice"
              >
                {{ scopeStaleNotice }}
              </div>

              <div
                v-if="adoptNotice"
                class="mdt-ws-notice"
                role="status"
                data-testid="mdt-adopt-notice"
              >
                {{ adoptNotice }}
              </div>

              <div class="mdt-ws-step">
                <div class="mdt-ws-step__n">1</div>
                <div class="mdt-ws-step__bd">
                  <h3>
                    取材范围与 8 类临床来源覆盖
                    <small>
                      {{ modeLabel(prepared.selected.mode) }} · 截至 {{ formatPaddedQcTaskDateTime(prepared.selected.cutoff_time) }}
                    </small>
                  </h3>
                  <div
                    v-if="coverageItems.length"
                    class="mdt-ws-srcgrid"
                  >
                    <div
                      v-for="item in coverageItems"
                      :key="item.source_key"
                      :class="{ 'is-warn': item.status !== 'available' }"
                    >
                      <b>{{ item.label }}</b>
                      <span>{{ formatCoverageLabel(item) }}</span>
                    </div>
                  </div>
                </div>
              </div>

              <div class="mdt-ws-step">
                <div class="mdt-ws-step__n">2</div>
                <div class="mdt-ws-step__bd">
                  <h3>拟邀 MDT 科室 <small>点击增减参与科室</small></h3>
                  <div class="mdt-ws-chips">
                    <button
                      v-for="dept in suggestedDeptPool"
                      :key="dept"
                      type="button"
                      class="mdt-ws-chip"
                      :class="{ 'is-on': departments.includes(dept) }"
                      @click="toggleDepartment(dept)"
                    >
                      {{ dept }}
                    </button>
                  </div>
                  <div class="mdt-ws-add-dept">
                    <input
                      v-model="customDept"
                      type="text"
                      maxlength="64"
                      placeholder="输入其他科室名按回车添加…"
                      @keydown.enter.prevent="addCustomDepartment"
                    >
                    <button
                      type="button"
                      class="mq-btn mdt-ws-btn"
                      :disabled="!customDept.trim()"
                      @click="addCustomDepartment"
                    >
                      添加科室
                    </button>
                  </div>
                </div>
              </div>

              <div class="mdt-ws-step">
                <div class="mdt-ws-step__n">3</div>
                <div class="mdt-ws-step__bd">
                  <h3>本次 MDT 核心讨论议题 <small>1–5 条，医生可编辑或增删</small></h3>
                  <div
                    v-for="(q, idx) in questions"
                    :key="q.key"
                    class="mdt-ws-q-row"
                  >
                    <div class="mdt-ws-q-field">
                      <span
                        v-if="q.aiOriginal || q.requestId"
                        class="mdt-ws-origin-tag"
                      >
                        {{ q.aiOriginal ? 'AI 补充建议' : '会诊申请预填' }}
                      </span>
                      <textarea
                        v-model="q.text"
                        rows="2"
                        maxlength="500"
                        :aria-label="`讨论议题 ${idx + 1}`"
                        placeholder="请用中性临床问题表述本次需要多学科讨论的重点…"
                        @input="confirmed = false"
                      />
                    </div>
                    <button
                      v-if="questions.length > 1"
                      type="button"
                      class="mq-btn mdt-ws-btn"
                      @click="removeQuestion(q.key)"
                    >
                      移除
                    </button>
                  </div>
                  <div class="mdt-ws-q-acts">
                    <button
                      v-if="questions.length < 5"
                      type="button"
                      class="mq-btn mdt-ws-btn"
                      @click="addQuestion()"
                    >
                      + 追加议题
                    </button>
                    <button
                      type="button"
                      class="mq-btn mdt-ws-btn"
                      :disabled="suggesting || !enabled"
                      @click="suggest()"
                    >
                      {{ suggesting ? '正在整理建议…' : 'AI 补充议题建议' }}
                    </button>
                  </div>
                  <p
                    v-if="suggestionHint"
                    class="mdt-ws-empty"
                  >
                    {{ suggestionHint }}
                  </p>
                  <div
                    v-if="offers.length"
                    class="mdt-ws-offers"
                  >
                    <div
                      v-for="(item, idx) in offers"
                      :key="idx"
                      class="mdt-ws-offer-item"
                    >
                      <span>[{{ item.kind }}] {{ item.text }}</span>
                      <button
                        type="button"
                        class="mq-btn mdt-ws-btn"
                        :disabled="!canAdopt(item)"
                        @click="adopt(item)"
                      >
                        采纳
                      </button>
                    </div>
                  </div>
                </div>
              </div>

              <div class="mdt-ws-step">
                <div class="mdt-ws-step__n">4</div>
                <div class="mdt-ws-step__bd">
                  <h3>篇幅与使用场景</h3>
                  <div class="mdt-ws-opt-row">
                    <label>
                      <span>篇幅：</span>
                      <select v-model="length">
                        <option value="standard">标准版</option>
                        <option value="brief">精简版</option>
                      </select>
                    </label>
                    <label>
                      <span>场景：</span>
                      <select v-model="scene">
                        <option value="internal">院内讨论</option>
                        <option value="remote">远程会诊（脱敏）</option>
                        <option value="external">院外交流（脱敏）</option>
                      </select>
                    </label>
                  </div>
                  <label class="mdt-ws-confirm-check">
                    <input
                      v-model="confirmed"
                      type="checkbox"
                      data-testid="mdt-prep-confirm-checkbox"
                    >
                    <span>我已核对左侧病例取材范围与讨论议题，确认开始生成 MDT 讨论材料</span>
                  </label>
                </div>
              </div>

              <div
                v-if="submitHint || inputError"
                class="mdt-ws-alert"
                role="alert"
                data-testid="mdt-prep-submit-alert"
              >
                <span>{{ submitHint || inputError }}</span>
                <button
                  v-if="revisionConflict"
                  type="button"
                  class="mq-btn mdt-ws-btn"
                  data-testid="mdt-conflict-reload-btn"
                  @click="bootstrap()"
                >
                  重新加载最新版本
                </button>
              </div>

              <div class="mdt-ws-prep-foot">
                <span class="mdt-ws-empty">生成后自动进入纸面审阅 · 全程零红黄灯</span>
                <button
                  type="button"
                  class="mq-btn mq-btn--primary mdt-ws-btn--primary"
                  data-testid="mdt-prep-submit-btn"
                  :disabled="!canSubmit"
                  @click="submitAndTrack()"
                >
                  {{ submitting ? '正在提交…' : '开始生成 MDT 讨论材料' }}
                </button>
              </div>
            </template>
          </article>
        </div>

        <aside class="mdt-ws-prep-rail">
          <div class="mdt-ws-rail-head">
            <span>本病例 MDT 版本</span>
            <small>{{ versions.length }} 版</small>
          </div>
          <div class="mdt-ws-rail-body">
            <template v-if="versions.length">
              <button
                v-for="ver in versions"
                :key="ver.material_id"
                type="button"
                class="mdt-ws-ver-item"
                :disabled="!isReadableVersionStatus(ver.status)"
                @click="selectVersion(ver.material_id)"
              >
                <div>
                  <strong>V{{ ver.version }} · {{ versionStatusLabel(ver.status) }}</strong>
                  <small>{{ formatPaddedQcTaskDateTime(ver.cutoff_time) }}</small>
                </div>
                <span class="mdt-ws-ver-arrow">{{ isReadableVersionStatus(ver.status) ? '打开 ›' : '不可打开' }}</span>
              </button>
            </template>
            <p
              v-else
              class="mdt-ws-empty"
            >
              本病例尚未生成过 MDT 讨论材料。
            </p>
          </div>
        </aside>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import {
  getMdtJob,
  listMdtVersions,
  MdtPrepareError,
  prepareMdt,
  type MdtCoverageStatus,
  type MdtDraft,
  type MdtInputs,
  type MdtJob,
  type MdtMode,
  type MdtSourceCoverageItem,
  type MdtVersion,
  type PanoramaCaseRef,
  type PreparedCase,
  type PrepareRequest,
} from '@/services/mdt-material-service'
import type { LabTrendItem } from '@/services/discharge-records'
import { clinicalSourceForRequest, MDT_PREPARE_PATH } from '@/utils/clinical-source'
import { buildCaseRecordKey } from '../../utils/caseRecordKey'
import { formatPaddedQcTaskDateTime } from '../../utils/qcTaskTime'
import MdtMaterialView from '../../MdtMaterialView.vue'
import { useMdtGeneration, type MdtQuestion } from '../useMdtGeneration'

export interface MdtTabStatusPayload {
  caseKey?: string
  available: boolean
  badge: { label: string; tone: 'green' | 'blue' | 'amber' | 'neutral' } | null
  refreshing: boolean
}

const COMMON_DEPTS = ['呼吸内科', '感染科', '肿瘤内科', '胸外科', '心血管内科', '影像科', '麻醉科', '重症医学科']
const JOB_STAGES: Record<string, string> = {
  S1: '准备病例材料',
  S2: '核对异常线索',
  S3: '整理病历文书',
  S4: '抽取临床事实',
  S5: '撰写会诊草稿',
  S6: '核对篇幅与清单',
  S7: '完成依据关联',
}

const props = defineProps<{
  identity: PanoramaCaseRef
  caseKey?: string
  active?: boolean
}>()

const emit = defineEmits<{
  'status-change': [payload: MdtTabStatusPayload]
}>()

const resolvedCaseKey = computed(
  () =>
    props.caseKey ||
    buildCaseRecordKey(props.identity.institute_id, props.identity.patient_id, props.identity.visit_id),
)

const prepared = shallowRef<PreparedCase>()
const activeDraft = shallowRef<MdtDraft>()
const loading = ref(false)
const historyOnly = ref(false)
const blockedReason = ref('')
const failure = ref('')
const scopeError = ref('')
const scopeStaleNotice = ref('')
const adoptNotice = ref('')
const revisionConflict = ref(false)
const viewMode = ref<'prepare' | 'progress' | 'review'>('prepare')
const activeMaterialId = ref('')
const regenBase = shallowRef<{ materialId: string; revision: number; version: number } | undefined>()

type TargetScope = {
  mode: MdtMode
  cutoff_time: string
  anchor_type?: PrepareRequest['anchor_type']
  anchor_record_id?: string | null
}
const targetScope = shallowRef<TargetScope | undefined>()

const questions = ref<MdtQuestion[]>([{ key: 1, text: '' }])
const departments = ref<string[]>([])
const customDept = ref('')
const length = ref<MdtInputs['length']>('standard')
const scene = ref<MdtInputs['scene']>('internal')
const confirmed = ref(false)

const jobState = shallowRef<MdtJob>()
const jobError = ref('')
let pollTimer: ReturnType<typeof setTimeout> | undefined
let questionSeq = 1
let initialSource = clinicalSourceForRequest(MDT_PREPARE_PATH)
// 病例级序号与资料刷新序号解耦，避免生成中点击刷新资料误中断有效任务轮询。
let caseSeq = 0
let coverageSeq = 0
let pollSeq = 0

function isReadableVersionStatus(status: string): boolean {
  return status === 'draft' || status === 'reviewed' || status === 'archived'
}

function scopeFromDraft(draft: MdtDraft): TargetScope {
  return {
    mode: draft.mode,
    cutoff_time: draft.cutoff_time,
    ...(draft.anchor
      ? {
          anchor_type: draft.anchor.anchor_type,
          anchor_record_id: draft.anchor.anchor_record_id ?? null,
        }
      : {}),
  }
}

function matchesTargetScope(prep: PreparedCase | undefined, target: TargetScope | undefined): boolean {
  if (!prep?.source_token) return false
  if (!target) return true
  const sel = prep.selected
  if (!sel || sel.mode !== target.mode) return false
  const selMs = parseIsoMs(sel.cutoff_time)
  const tgtMs = parseIsoMs(target.cutoff_time)
  const timeMatches =
    Number.isFinite(selMs) && Number.isFinite(tgtMs)
      ? selMs === tgtMs
      : sel.cutoff_time === target.cutoff_time
  if (!timeMatches) return false
  if (target.anchor_type || target.anchor_record_id) {
    if (sel.anchor?.anchor_type !== target.anchor_type) return false
    if ((sel.anchor?.anchor_record_id ?? null) !== (target.anchor_record_id ?? null)) return false
  } else if (sel.anchor?.anchor_type || sel.anchor?.anchor_record_id) {
    return false
  }
  return true
}

function stripNonDoctorQuestions() {
  const kept = questions.value.flatMap((q) => {
    let original: MdtQuestion | undefined = q
    while (original?.aiOriginal) original = original.previous
    return original && !original.requestId ? [original] : []
  })
  questions.value = kept.length ? kept : [{ key: ++questionSeq, text: '' }]
}

function sourceUnchanged() {
  return initialSource === clinicalSourceForRequest(MDT_PREPARE_PATH)
}

function handleError(error: unknown): boolean {
  if (!(error instanceof MdtPrepareError)) return false
  if (error.status === 409 && error.code === 'mdt_revision_conflict') {
    confirmed.value = false
    revisionConflict.value = true
    submitHint.value = error.message
    return true
  }
  if (error.status === 409 && error.outdated && prepared.value) {
    confirmed.value = false
    stripNonDoctorQuestions()
    scopeStaleNotice.value =
      '提交期间病历资料已更新，已撤销旧确认并清理失效的旧会诊及 AI 派生议题（医生手工议题已保留），请核对最新资料后重新确认提交。'
    submitHint.value = '取材已变化，请重新核对资料与讨论议题后再提交。'
    const refreshScope: TargetScope = {
      mode: prepared.value.selected.mode,
      cutoff_time: prepared.value.selected.cutoff_time,
      ...(prepared.value.selected.anchor
        ? {
            anchor_type: prepared.value.selected.anchor.anchor_type,
            anchor_record_id: prepared.value.selected.anchor.anchor_record_id ?? null,
          }
        : {}),
    }
    prepared.value = undefined
    void refreshMaterialCoverage(refreshScope)
    return true
  }
  if (error.status && [401, 403, 404].includes(error.status)) {
    blockedReason.value = error.status === 404 ? '当前环境尚未开放 MDT 讨论材料功能。' : error.message
    emitStatus(false)
    return true
  }
  return false
}

const {
  enabled,
  inputError,
  offers,
  suggesting,
  submitting,
  suggestionHint,
  submitHint,
  versions,
  selection,
  resetGeneration,
  suggest,
  canAdopt,
  adopt,
  refreshVersions,
  canSubmit,
  submit,
} = useMdtGeneration({
  caseRef: () => props.identity,
  prepared,
  historyOnly,
  switchToHistory: () => {
    historyOnly.value = true
  },
  historyChanged: () => {
    blockedReason.value = 'MDT 材料访问范围已变化，请重新加载。'
  },
  questions,
  departments,
  length,
  scene,
  confirmed,
  newKey: () => ++questionSeq,
  sourceUnchanged,
  handleError,
  expectedBase: () =>
    regenBase.value
      ? { materialId: regenBase.value.materialId, revision: regenBase.value.revision }
      : undefined,
  loading,
  scopeValid: () => !scopeError.value && matchesTargetScope(prepared.value, targetScope.value),
})

const readableVersions = computed(() =>
  versions.value.filter((v) => isReadableVersionStatus(v.status)),
)

const activeJob = computed(() => selection.value)
const jobStageLabel = computed(() => {
  if (!jobState.value) return '正在提交任务…'
  const prefix = jobState.value.status === 'queued' ? '排队中' : '生成中'
  const stage = jobState.value.stage ? JOB_STAGES[jobState.value.stage] || jobState.value.stage : ''
  return stage ? `${prefix} · ${stage}` : prefix
})

const activeCutoffIso = computed(() => {
  if (viewMode.value === 'review' && activeDraft.value?.cutoff_time) {
    return activeDraft.value.cutoff_time
  }
  return prepared.value?.selected?.cutoff_time || ''
})

const activeCutoffShort = computed(() => {
  const raw = activeCutoffIso.value
  if (!raw) return ''
  const formatted = formatPaddedQcTaskDateTime(raw)
  const m = formatted.match(/^\d{4}-(\d{2}-\d{2}\s+\d{2}:\d{2})/)
  return m ? m[1] : formatted
})

function parseIsoMs(raw?: string | null): number {
  if (!raw) return Number.NaN
  return Date.parse(raw.trim().replace(' ', 'T'))
}

function buildFallbackCoverageFromDraft(draft: MdtDraft): MdtSourceCoverageItem[] {
  const avail = draft.content_json.source_availability || {}
  const missingTables = new Set(draft.content_json.missing_tables || [])
  const mapStatus = (v?: string): { status: MdtCoverageStatus; label: string } => {
    if (v === 'available') return { status: 'available', label: '已获取' }
    if (v === 'missing') return { status: 'not_integrated', label: '暂未接入' }
    if (v === 'empty') return { status: 'empty_confirmed', label: '确认无记录' }
    return { status: 'unknown_coverage', label: '覆盖未知' }
  }
  const labS = mapStatus(avail.lab)
  const ordS = mapStatus(avail.drug_order)
  // 旧历史稿缺少正式 source_coverage 时，仅依据结构化 source_table 拆分病理与影像检查，禁止文本关键词猜测；无法证明时保守标为覆盖未知。
  const exams = draft.content_json.exams || []
  const pathologyCount = exams.filter((row) => row.source_table === 'pathology_exam_report').length
  const imagingCount = exams.filter((row) => row.source_table === 'exam_item_report').length

  const pathologyItem: MdtSourceCoverageItem =
    pathologyCount > 0
      ? { source_key: 'pathology_reports', label: '病理报告', status: 'available', status_label: '已获取', count: pathologyCount }
      : missingTables.has('pathology_exam_report') || avail.exam === 'missing'
        ? { source_key: 'pathology_reports', label: '病理报告', status: 'not_integrated', status_label: '暂未接入', count: 0 }
        : avail.exam === 'empty' && exams.length === 0
          ? { source_key: 'pathology_reports', label: '病理报告', status: 'empty_confirmed', status_label: '确认无记录', count: 0 }
          : { source_key: 'pathology_reports', label: '病理报告', status: 'unknown_coverage', status_label: '覆盖未知', count: 0 }

  const examItem: MdtSourceCoverageItem =
    imagingCount > 0
      ? { source_key: 'exam_reports', label: '影像/辅助检查', status: 'available', status_label: '已获取', count: imagingCount }
      : missingTables.has('exam_item_report') || avail.exam === 'missing'
        ? { source_key: 'exam_reports', label: '影像/辅助检查', status: 'not_integrated', status_label: '暂未接入', count: 0 }
        : avail.exam === 'empty' && exams.length === 0
          ? { source_key: 'exam_reports', label: '影像/辅助检查', status: 'empty_confirmed', status_label: '确认无记录', count: 0 }
          : { source_key: 'exam_reports', label: '影像/辅助检查', status: 'unknown_coverage', status_label: '覆盖未知', count: 0 }

  return [
    { source_key: 'lab_reports', label: '检验报告', status: labS.status, status_label: labS.label, count: (draft.content_json.labs || []).length },
    pathologyItem,
    examItem,
    { source_key: 'drug_orders', label: '在用长期医嘱', status: ordS.status, status_label: ordS.label, count: (draft.content_json.orders || []).length },
  ]
}

const coverageItems = computed<MdtSourceCoverageItem[]>(() => {
  if (viewMode.value === 'review' && activeDraft.value) {
    if (activeDraft.value.source_coverage?.length) {
      return activeDraft.value.source_coverage
    }
    // 仅当当前查看版本与 prepared 处于同一取材截止时点时复用 prepared.source_coverage，避免历史版本串入最新覆盖
    if (
      prepared.value?.source_coverage?.length &&
      parseIsoMs(prepared.value.selected.cutoff_time) === parseIsoMs(activeDraft.value.cutoff_time)
    ) {
      return prepared.value.source_coverage
    }
    return buildFallbackCoverageFromDraft(activeDraft.value)
  }
  return prepared.value?.source_coverage || []
})

const railDiagnoses = computed(() => activeDraft.value?.content_json.raw_diagnoses || [])

const rawTrendBundle = computed(() => {
  if (viewMode.value === 'review' && activeDraft.value) {
    return activeDraft.value.lab_trends ?? null
  }
  return prepared.value?.lab_trends ?? null
})

const trendUnavailableHint = computed(() => {
  if (viewMode.value === 'review' && activeDraft.value && activeDraft.value.lab_trends == null) {
    return '当前历史版本未附带截止时点检验趋势，为避免混入截止后资料已暂不展示。'
  }
  if (!activeCutoffIso.value) {
    return '尚未确认取材截止时点，检验趋势暂不可用。'
  }
  return ''
})

// 仅消费服务端按当前 MDT cutoff_time 裁剪计算的趋势，再做一层截止时点兜底防御，绝不展示截止之后的化验值
const displayedTrendItems = computed<LabTrendItem[]>(() => {
  const bundle = rawTrendBundle.value
  if (!bundle?.items?.length) return []
  const cutoffMs = parseIsoMs(activeCutoffIso.value)
  if (!Number.isFinite(cutoffMs)) return []
  return bundle.items.filter((item) => {
    const pts = item.points || []
    if (!pts.length) return true
    return pts.every((pt) => {
      const t = parseIsoMs(pt.time)
      return !Number.isFinite(t) || t <= cutoffMs
    })
  })
})

const suggestedDeptPool = computed(() =>
  Array.from(new Set([...(prepared.value?.default_departments || []), ...departments.value, ...COMMON_DEPTS])),
)

function coverageTone(status: MdtCoverageStatus) {
  if (status === 'available') return 'is-ok'
  if (status === 'not_integrated' || status === 'query_failed' || status === 'unauthorized') return 'is-bad'
  if (status === 'unknown_coverage' || status === 'pending_report') return 'is-warn'
  return ''
}

function formatCoverageLabel(item: MdtSourceCoverageItem) {
  if (item.status === 'available' && item.count > 0) {
    return `已获取 ${item.count}`
  }
  return item.status_label
}

function modeLabel(mode: MdtMode) {
  return mode === 'live' ? '在院实时' : mode === 'replay' ? '出院回放' : '出院后复盘'
}

function versionStatusLabel(status: string) {
  if (status === 'draft') return '草稿'
  if (status === 'reviewed') return '已审核'
  if (status === 'archived') return '已归档'
  if (status === 'generating' || status === 'queued' || status === 'running') return '生成中（暂不可打开）'
  if (status === 'failed') return '生成失败（不可打开）'
  return '不可打开'
}

function emitStatus(available = true) {
  let badge: MdtTabStatusPayload['badge'] = null
  if (available) {
    const latest = activeDraft.value || readableVersions.value[0]
    if (viewMode.value === 'progress') {
      badge = { label: '生成中', tone: 'blue' }
    } else if (latest?.status === 'reviewed') {
      badge = { label: `已审核 V${latest.version}`, tone: 'green' }
    } else if (latest?.status === 'draft') {
      badge = { label: `草稿 V${latest.version}`, tone: 'blue' }
    } else if (historyOnly.value) {
      badge = { label: '历史只读', tone: 'neutral' }
    } else {
      badge = { label: '未起草', tone: 'neutral' }
    }
  }
  emit('status-change', { caseKey: resolvedCaseKey.value, available, badge, refreshing: loading.value })
}

function toggleDepartment(dept: string) {
  confirmed.value = false
  if (departments.value.includes(dept)) {
    departments.value = departments.value.filter((d) => d !== dept)
  } else if (departments.value.length < 20) {
    departments.value = [...departments.value, dept]
  }
}

function addCustomDepartment() {
  const val = customDept.value.trim()
  if (!val || departments.value.includes(val) || departments.value.length >= 20) return
  departments.value = [...departments.value, val]
  customDept.value = ''
  confirmed.value = false
}

function addQuestion(text = '') {
  if (questions.value.length >= 5) return
  questions.value = [...questions.value, { key: ++questionSeq, text }]
  confirmed.value = false
}

function removeQuestion(key: number) {
  if (questions.value.length <= 1) return
  questions.value = questions.value.filter((q) => q.key !== key)
  confirmed.value = false
}

function clearPoll() {
  ++pollSeq
  clearTimeout(pollTimer)
  pollTimer = undefined
}

async function pollJob(jobId: string, materialId: string, ticket: number) {
  clearTimeout(pollTimer)
  pollTimer = undefined
  const activeCase = caseSeq
  try {
    const res = await getMdtJob(props.identity, jobId)
    if (ticket !== pollSeq || activeCase !== caseSeq) return
    jobState.value = res
    if (res.status === 'failed') {
      jobError.value = '生成任务失败，请返回起草配置核对后重试。'
      return
    }
    if (res.status === 'succeeded') {
      await refreshVersions()
      if (ticket !== pollSeq || activeCase !== caseSeq) return
      activeMaterialId.value = materialId
      viewMode.value = 'review'
      regenBase.value = undefined
      targetScope.value = undefined
      scopeError.value = ''
      scopeStaleNotice.value = ''
      adoptNotice.value = ''
      revisionConflict.value = false
      emitStatus(true)
      return
    }
    pollTimer = setTimeout(() => void pollJob(jobId, materialId, ticket), 2500)
  } catch {
    if (ticket !== pollSeq || activeCase !== caseSeq) return
    jobError.value = '读取生成进度失败，请返回查看版本列表或重试。'
  }
}

async function submitAndTrack() {
  jobError.value = ''
  jobState.value = undefined
  revisionConflict.value = false
  // 严格以本次提交成功响应决定是否进入进度页，409/失败时绝不重新轮询旧任务
  const created = await submit()
  if (!created) return
  viewMode.value = 'progress'
  emitStatus(true)
  const ticket = ++pollSeq
  void pollJob(created.job_id, created.material_id, ticket)
}

function selectVersion(materialId: string) {
  const target = versions.value.find((v) => v.material_id === materialId)
  if (target && !isReadableVersionStatus(target.status)) return
  clearPoll()
  regenBase.value = undefined
  targetScope.value = undefined
  scopeError.value = ''
  scopeStaleNotice.value = ''
  adoptNotice.value = ''
  revisionConflict.value = false
  activeMaterialId.value = materialId
  viewMode.value = 'review'
  emitStatus(true)
}

function hydrateFormFromDraft(draft: MdtDraft, hintId = '') {
  regenBase.value = {
    materialId: draft.material_id,
    revision: draft.revision,
    version: draft.version,
  }
  const desiredScope = scopeFromDraft(draft)
  targetScope.value = desiredScope
  scopeError.value = ''
  scopeStaleNotice.value = ''
  revisionConflict.value = false
  submitHint.value = ''
  adoptNotice.value = ''

  const stale = Boolean(draft.source_outdated)
  const rawPoints = draft.content_json.discussion_points || []
  const keptPoints = stale ? rawPoints.filter((item) => item.origin === 'doctor') : rawPoints
  const droppedStaleCount = rawPoints.length - keptPoints.length

  const restored: MdtQuestion[] = keptPoints.map((item) => ({
    key: ++questionSeq,
    text: item.text,
    aiOriginal: item.origin === 'ai' ? item.ai_original || item.text : undefined,
    requestId: item.origin === 'consultation' ? 'prior' : undefined,
  }))

  if (stale && droppedStaleCount > 0) {
    scopeStaleNotice.value =
      '原稿依赖的病历来源已更新，已保留医生手工讨论议题，未自动带入已失效的旧会诊或 AI 派生议题，请核对后提交。'
  }

  if (hintId) {
    if (stale) {
      adoptNotice.value = '原稿所依赖病历来源已更新，暂不自动带入旧 AI 补充提示，请核对最新资料后手动确认。'
    } else {
      const hint = (draft.content_json.extra_hints || []).find((h) => h.block_id === hintId)
      if (!hint) {
        adoptNotice.value = '未找到可采纳的补充讨论提示，请核对现有讨论议题。'
      } else if (restored.some((q) => q.text.trim() === hint.text.trim())) {
        adoptNotice.value = '该补充讨论点已在当前议题列表中。'
      } else if (restored.length >= 5) {
        adoptNotice.value = '讨论点已达到 5 条上限，未能自动追加补充提示，请精简后再添加。'
      } else {
        restored.push({ key: ++questionSeq, text: hint.text, aiOriginal: hint.text })
        adoptNotice.value = '已将 AI 补充讨论点加入议题列表并保留原稿取材参数，请核对后重新生成。'
      }
    }
  }
  questions.value = restored.length ? restored : [{ key: ++questionSeq, text: '' }]
  departments.value = [...(draft.content_json.departments || [])]
  length.value = draft.length
  scene.value = draft.scene
  confirmed.value = false

  // 若历史原稿的取材范围与当前 prepared 不一致，或原稿来源已过期，必须立即清空旧 prepared 并按原稿范围重新核对，严禁混用旧 prepared 提交。
  const scopeDiffers = !matchesTargetScope(prepared.value, desiredScope)
  if (scopeDiffers || stale) {
    prepared.value = undefined
    void refreshMaterialCoverage(desiredScope)
  }
}

function retryTargetScope() {
  if (!targetScope.value) {
    void refreshMaterialCoverage({})
    return
  }
  void refreshMaterialCoverage(targetScope.value)
}

function switchToLatestScope() {
  targetScope.value = undefined
  scopeError.value = ''
  confirmed.value = false
  stripNonDoctorQuestions()
  scopeStaleNotice.value =
    '已主动切换至最新取材范围，已保留医生手工议题并清理旧来源派生议题，请核对最新资料后再提交。'
  prepared.value = undefined
  void refreshMaterialCoverage({})
}

function openPrepare(sourceDraft?: MdtDraft) {
  clearPoll()
  const base = sourceDraft || activeDraft.value
  if (base) {
    hydrateFormFromDraft(base)
  } else {
    regenBase.value = undefined
    targetScope.value = undefined
    scopeError.value = ''
    scopeStaleNotice.value = ''
    adoptNotice.value = ''
    revisionConflict.value = false
    confirmed.value = false
  }
  viewMode.value = 'prepare'
  emitStatus(true)
}

function openRegenerate(draft: MdtDraft, hintId = '') {
  clearPoll()
  hydrateFormFromDraft(draft, hintId)
  viewMode.value = 'prepare'
  emitStatus(true)
}

function handleDraftChange(draft: MdtDraft | undefined) {
  activeDraft.value = draft
  emitStatus(true)
}

async function refreshMaterialCoverage(scope?: Omit<PrepareRequest, keyof PanoramaCaseRef>) {
  if (viewMode.value === 'progress' && scope === undefined) return
  const activeCase = caseSeq
  const seq = ++coverageSeq
  const effectiveScope = scope !== undefined ? scope : targetScope.value
  if (targetScope.value && !matchesTargetScope(prepared.value, targetScope.value)) {
    prepared.value = undefined
  }
  scopeError.value = ''
  loading.value = true
  emitStatus(true)
  try {
    const res = await prepareMdt({ ...props.identity, ...(effectiveScope || {}) })
    if (seq !== coverageSeq || activeCase !== caseSeq) return
    if (res.history_only === true) {
      historyOnly.value = true
      prepared.value = undefined
    } else if (targetScope.value && !matchesTargetScope(res, targetScope.value)) {
      historyOnly.value = false
      prepared.value = undefined
      scopeError.value = '服务端返回的取材范围与历史原稿不一致，已禁止按不匹配范围提交，请重试或切换至最新取材范围。'
    } else {
      historyOnly.value = false
      prepared.value = res
      scopeError.value = ''
    }
  } catch (err) {
    if (seq === coverageSeq && activeCase === caseSeq) {
      if (targetScope.value) {
        prepared.value = undefined
      }
      if (!handleError(err) && targetScope.value) {
        scopeError.value =
          err instanceof MdtPrepareError
            ? `${err.message}（目标取材范围未就绪，已禁止提交）`
            : '读取目标取材范围失败，已禁止提交，请重试或切换至最新取材范围。'
      }
    }
  } finally {
    if (seq === coverageSeq && activeCase === caseSeq) {
      loading.value = false
      emitStatus(!blockedReason.value)
    }
  }
}

async function bootstrap() {
  const activeCase = ++caseSeq
  const seq = ++coverageSeq
  clearPoll()
  resetGeneration()
  initialSource = clinicalSourceForRequest(MDT_PREPARE_PATH)
  blockedReason.value = ''
  failure.value = ''
  scopeError.value = ''
  scopeStaleNotice.value = ''
  adoptNotice.value = ''
  revisionConflict.value = false
  historyOnly.value = false
  prepared.value = undefined
  activeDraft.value = undefined
  activeMaterialId.value = ''
  regenBase.value = undefined
  targetScope.value = undefined
  questions.value = [{ key: ++questionSeq, text: '' }]
  departments.value = []
  loading.value = true
  emitStatus(true)

  try {
    const [prepRes, verRes] = await Promise.all([
      prepareMdt({ ...props.identity }),
      Promise.resolve(listMdtVersions(props.identity)).catch(() => ({ materials: [] as MdtVersion[] })),
    ])
    if (seq !== coverageSeq || activeCase !== caseSeq) return
    if (prepRes.history_only === true) {
      historyOnly.value = true
      prepared.value = undefined
    } else {
      prepared.value = prepRes
      departments.value = [...(prepRes.default_departments || [])]
      const firstReq = prepRes.consultation_requests?.[0]
      if (firstReq?.purpose?.trim()) {
        // 自动预填会诊申请目的时必须保留 requestId，确保来源准确记录为 consultation 而非 doctor
        questions.value = [
          {
            key: ++questionSeq,
            text: firstReq.purpose.trim(),
            requestId: firstReq.record_id || 'consultation-prefill',
          },
        ]
      }
    }
    versions.value = verRes.materials || []
    const ready = versions.value.find((v) => isReadableVersionStatus(v.status))
    if (ready) {
      activeMaterialId.value = ready.material_id
      viewMode.value = 'review'
    } else {
      viewMode.value = 'prepare'
    }
    emitStatus(true)
  } catch (err) {
    if (seq !== coverageSeq || activeCase !== caseSeq) return
    if (!handleError(err)) {
      failure.value = err instanceof MdtPrepareError ? err.message : '读取病例资料失败，请重试。'
      viewMode.value = 'prepare'
      emitStatus(true)
    }
  } finally {
    if (seq === coverageSeq && activeCase === caseSeq) {
      loading.value = false
      emitStatus(!blockedReason.value)
    }
  }
}

watch(
  resolvedCaseKey,
  () => {
    if (props.identity.institute_id && props.identity.patient_id && props.identity.visit_id) {
      void bootstrap()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  ++caseSeq
  ++coverageSeq
  clearPoll()
})

defineExpose({ refreshMaterialCoverage })
</script>

<style scoped>
.mdt-ws-stage {
  height: 100%;
  min-height: 0;
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  background: var(--mq-bg-page);
  color: var(--mq-text-primary);
}
.mdt-ws-side {
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--mq-bg-surface);
  border-right: 1px solid var(--mq-border);
}
.mdt-ws-side__head {
  height: 44px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 16px;
  border-bottom: 1px solid var(--mq-border);
  font-weight: 600;
  font-size: var(--mq-font-13);
}
.mdt-ws-side__head small {
  font-weight: 400;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}
.mdt-ws-side__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.mdt-ws-blk {
  padding: 14px 16px;
  border-bottom: 1px solid var(--mq-border);
}
.mdt-ws-blk:last-child {
  border-bottom: 0;
}
.mdt-ws-blk h4 {
  margin: 0 0 8px;
  font-size: var(--mq-font-12);
  font-weight: 600;
  color: var(--mq-text-tertiary);
  display: flex;
  align-items: center;
  gap: 6px;
}
.mdt-ws-blk__r {
  margin-left: auto;
  font-weight: 400;
  font-size: 11px;
}
.mdt-ws-dxl {
  margin: 0;
  padding-left: 1.4em;
  font-size: var(--mq-font-13);
  line-height: 1.7;
}
.mdt-ws-dxl li:first-child {
  font-weight: 600;
}
.mdt-ws-empty {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  line-height: 1.5;
}
.mdt-ws-srcs {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: var(--mq-font-12);
}
.mdt-ws-src-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.mdt-ws-src-row span {
  color: var(--mq-text-secondary);
}
.mdt-ws-src-row em {
  font-style: normal;
  color: var(--mq-text-tertiary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.mdt-ws-src-row em.is-ok {
  color: var(--mq-text-primary);
}
.mdt-ws-src-row em.is-warn {
  color: var(--mq-warning-text);
  font-weight: 500;
}
.mdt-ws-src-row em.is-bad {
  color: var(--mq-danger-text);
  font-weight: 500;
}
.mdt-ws-src-acts {
  margin-top: 10px;
}
.mdt-ws-trend {
  padding: 9px 0;
  border-top: 1px solid var(--mq-border);
}
.mdt-ws-trend:first-of-type {
  border-top: 0;
  padding-top: 2px;
}
.mdt-ws-trend__top {
  display: flex;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}
.mdt-ws-trend__nm {
  font-weight: 500;
  font-size: var(--mq-font-12);
  color: var(--mq-text-primary);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mdt-ws-trend__sp {
  font-size: 11px;
  color: var(--mq-text-tertiary);
  white-space: nowrap;
  flex-shrink: 0;
}
.mdt-ws-trend__sp.is-conflict {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
  padding: 0 5px;
  border-radius: var(--mq-radius-tag);
  font-weight: 500;
}
.mdt-ws-trend__v {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--mq-text-secondary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  flex-shrink: 0;
}
.mdt-ws-trend__layers {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 4px;
  font-size: 11px;
}
.mdt-ws-trend__layers span {
  padding: 1px 6px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-bg-page);
  color: var(--mq-text-secondary);
}
.mdt-ws-main {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.mdt-ws-center-msg {
  flex: 1;
  display: grid;
  place-items: center;
  padding: 24px;
}
.mdt-ws-msg-card {
  max-width: 420px;
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-workbench-radius-card);
  padding: 24px 28px;
  text-align: center;
  box-shadow: var(--mq-workbench-shadow);
}
.mdt-ws-msg-card p {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  margin: 8px 0 16px;
}
.mdt-ws-prep-layout {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 312px;
}
.mdt-ws-prep-desk {
  min-height: 0;
  overflow-y: auto;
  padding: 0 24px 48px;
}
.mdt-ws-prep-bar {
  height: 44px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  max-width: 780px;
  margin: 0 auto;
}
.mdt-ws-prep-paper {
  max-width: 780px;
  margin: 0 auto;
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-control);
  padding: 32px 44px 38px;
  box-shadow: var(--mq-workbench-shadow);
}
.mdt-ws-prep-paper h2 {
  margin: 0;
  font-size: 18px;
}
.mdt-ws-prep-lead {
  margin: 6px 0 18px;
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
}
.mdt-ws-notice {
  margin-bottom: 14px;
  padding: 8px 12px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-12);
}
.mdt-ws-alert {
  margin-top: 12px;
  padding: 8px 12px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-danger-bg);
  color: var(--mq-danger-text);
  font-size: var(--mq-font-12);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.mdt-ws-step {
  display: grid;
  grid-template-columns: 26px 1fr;
  gap: 0 10px;
  padding: 14px 0;
  border-top: 1px solid var(--mq-border);
}
.mdt-ws-step__n {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--mq-brand-50);
  color: var(--mq-brand-600);
  font-size: var(--mq-font-12);
  font-weight: 600;
  display: grid;
  place-items: center;
}
.mdt-ws-step__bd h3 {
  margin: 0 0 8px;
  font-size: var(--mq-font-14);
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.mdt-ws-step__bd h3 small {
  font-weight: 400;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}
.mdt-ws-srcgrid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 6px;
}
.mdt-ws-srcgrid > div {
  padding: 7px 9px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-page);
  font-size: var(--mq-font-12);
}
.mdt-ws-srcgrid > div.is-warn {
  background: var(--mq-warning-bg);
}
.mdt-ws-srcgrid b {
  display: block;
  font-weight: 500;
  color: var(--mq-text-primary);
}
.mdt-ws-srcgrid span {
  font-size: 11.5px;
  color: var(--mq-text-tertiary);
}
.mdt-ws-srcgrid > div.is-warn span {
  color: var(--mq-warning-text);
}
.mdt-ws-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.mdt-ws-chip {
  border: 1px solid var(--mq-border);
  padding: 4px 10px;
  border-radius: 999px;
  font-size: var(--mq-font-12);
  background: var(--mq-bg-page);
  color: var(--mq-text-secondary);
  cursor: pointer;
}
.mdt-ws-chip.is-on {
  background: var(--mq-brand-50);
  color: var(--mq-brand-600);
  border-color: var(--mq-brand-200);
  font-weight: 500;
}
.mdt-ws-add-dept {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}
.mdt-ws-add-dept input {
  flex: 1;
  height: 30px;
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  padding: 0 10px;
  font-size: var(--mq-font-12);
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
}
.mdt-ws-q-row {
  display: flex;
  gap: 8px;
  margin-bottom: 8px;
  align-items: flex-start;
}
.mdt-ws-q-field {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.mdt-ws-origin-tag {
  align-self: flex-start;
  padding: 1px 6px;
  border-radius: var(--mq-radius-tag);
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
  font-size: 11px;
}
.mdt-ws-q-row textarea {
  width: 100%;
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  padding: 7px 10px;
  background: var(--mq-bg-page);
  color: var(--mq-text-primary);
  font-size: var(--mq-font-13);
  line-height: 1.55;
  resize: vertical;
}
.mdt-ws-q-row textarea:focus {
  background: var(--mq-bg-surface);
  border-color: var(--mq-brand-600);
  outline: none;
}
.mdt-ws-q-acts {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.mdt-ws-offers {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.mdt-ws-offer-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-page);
  font-size: var(--mq-font-12);
}
.mdt-ws-opt-row {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 10px;
  font-size: var(--mq-font-12);
}
.mdt-ws-opt-row select {
  height: 28px;
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  padding: 0 8px;
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
}
.mdt-ws-confirm-check {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-primary);
  cursor: pointer;
}
.mdt-ws-prep-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 14px;
  margin-top: 8px;
  border-top: 1px solid var(--mq-border);
}
.mdt-ws-prep-rail {
  background: var(--mq-bg-surface);
  border-left: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.mdt-ws-rail-head {
  height: 44px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px;
  border-bottom: 1px solid var(--mq-border);
  font-weight: 600;
  font-size: var(--mq-font-13);
}
.mdt-ws-rail-head small {
  font-weight: 400;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
}
.mdt-ws-rail-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.mdt-ws-ver-item {
  width: 100%;
  border: 1px solid var(--mq-border);
  background: var(--mq-bg-page);
  border-radius: var(--mq-radius-control);
  padding: 9px 11px;
  text-align: left;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  cursor: pointer;
}
.mdt-ws-ver-item:hover:not(:disabled) {
  border-color: var(--mq-brand-200);
  background: var(--mq-brand-50);
}
.mdt-ws-ver-item:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.mdt-ws-ver-item strong {
  display: block;
  font-size: var(--mq-font-12);
  color: var(--mq-text-primary);
}
.mdt-ws-ver-item small {
  font-size: 11px;
  color: var(--mq-text-tertiary);
}
.mdt-ws-ver-arrow {
  font-size: var(--mq-font-12);
  color: var(--mq-brand-600);
}
.mdt-ws-progress-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.mdt-ws-progress-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--mq-font-13);
}
.mdt-ws-progress-bar {
  width: 100%;
  height: 8px;
}
.mdt-ws-btn {
  height: 28px;
  padding: 0 11px;
  font-size: var(--mq-font-12);
  white-space: nowrap;
}
.mdt-ws-btn--primary {
  height: 34px;
  padding: 0 16px;
  font-size: var(--mq-font-13);
}
@media (max-width: 1360px) {
  .mdt-ws-stage {
    grid-template-columns: 256px minmax(0, 1fr);
  }
  .mdt-ws-prep-layout {
    grid-template-columns: minmax(0, 1fr) 288px;
  }
  .mdt-ws-srcgrid {
    grid-template-columns: repeat(2, 1fr);
  }
}
</style>
