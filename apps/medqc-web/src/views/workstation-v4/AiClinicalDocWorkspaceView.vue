<template>
  <div
    class="mq-page ai-doc-page"
    :class="isWorkspaceActive ? 'ai-doc-page--workspace' : 'ai-doc-page--hub'"
    data-testid="ai-clinical-doc-page"
  >
    <!-- ==================== 状态一：独立工作台首页 ==================== -->
    <template v-if="!isWorkspaceActive">
      <header class="mq-page-head">
        <div class="mq-page-head__copy">
          <span class="mq-page-eyebrow">智能临床辅助</span>
          <h1 class="mq-page-title">
            AI临床文书
          </h1>
          <p class="ai-doc-subtitle">
            基于患者病历，智能生成临床文书草稿。
          </p>
        </div>
        <div class="mq-page-head__actions">
          <span class="ai-doc-head-pill">
            <AiClinicalDocIcon
              name="sparkles"
              :size="15"
            />
            临床辅助起草 · 须医师审阅
          </span>
        </div>
      </header>

      <section
        class="ai-doc-grid"
        aria-label="AI临床文书功能入口"
        data-testid="ai-doc-card-grid"
      >
        <article
          v-for="tool in CLINICAL_DOC_TOOLS"
          :key="tool.key"
          class="mq-card ai-doc-card"
          :class="`ai-doc-card--${tool.key}`"
          :data-testid="`ai-doc-card-${tool.key}`"
        >
          <div class="ai-doc-card__top">
            <span
              class="ai-doc-card__icon-tile"
              aria-hidden="true"
            >
              <AiClinicalDocIcon
                :name="tool.icon"
                :size="24"
              />
            </span>
            <span class="ai-doc-card__badge">{{ tool.badge }}</span>
          </div>

          <div class="ai-doc-card__copy">
            <h2 class="ai-doc-card__title">
              {{ tool.title }}
            </h2>
            <p class="ai-doc-card__desc">
              {{ tool.description }}
            </p>
          </div>

          <ul class="mq-soft ai-doc-card__points">
            <li
              v-for="point in tool.points"
              :key="point"
              class="ai-doc-card__point"
            >
              <span
                class="ai-doc-card__dot"
                aria-hidden="true"
              />
              <span>{{ point }}</span>
            </li>
          </ul>

          <div class="ai-doc-card__footer">
            <button
              type="button"
              class="mq-btn ai-doc-card__cta"
              :data-testid="`ai-doc-start-${tool.key}`"
              @click="openPickerForTool(tool.key)"
            >
              <span>{{ tool.ctaLabel }}</span>
              <span
                class="ai-doc-card__cta-arrow"
                aria-hidden="true"
              >
                <ArrowRight :size="16" />
              </span>
            </button>
          </div>
        </article>
      </section>

      <!-- 在院患者速览区（桌面紧凑列表，零手工录入，直达查房/MDT/出院） -->
      <AiClinicalDocInpatientOverview
        :is-starred="cockpitSession.isStarred"
        :ready="clinicalSourceReady"
        @toggle-star="cockpitSession.toggleStar($event)"
        @open-tool="handleOverviewOpenTool"
        @records-loaded="handleInpatientRecordsLoaded"
      />

      <section
        class="mq-card ai-doc-compliance"
        aria-label="草稿隔离与临床审阅说明"
        data-testid="ai-doc-compliance-bar"
      >
        <div class="ai-doc-compliance__group">
          <span
            class="ai-doc-compliance__dot"
            aria-hidden="true"
          />
          <div>
            <strong class="ai-doc-compliance__title">按账号与住院记录严格隔离</strong>
            <p class="ai-doc-compliance__text">
              草稿与历史版本按当前登录账号及患者住院三键隔离保存，选定具体住院记录后自动加载或恢复本人已有草稿与版本。
            </p>
          </div>
        </div>
        <div class="ai-doc-compliance__group">
          <span
            class="ai-doc-compliance__dot ai-doc-compliance__dot--safety"
            aria-hidden="true"
          />
          <div>
            <strong class="ai-doc-compliance__title">医师审阅确认边界</strong>
            <p class="ai-doc-compliance__text">
              AI 生成内容仅供临床参考，须由主管医师结合原始病历审阅确认，不自动写入正式病历。
            </p>
          </div>
        </div>
      </section>
    </template>

    <!-- ==================== 状态二：已选定患者住院的独立作业台 ==================== -->
    <template v-else>
      <header
        class="mq-card ai-doc-context-bar"
        data-testid="ai-doc-context-bar"
      >
        <div class="ai-doc-context-bar__left">
          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-toggle-rail"
            :aria-expanded="railOpen"
            @click="railOpen = !railOpen"
          >
            {{ railOpen ? '收起在院列表' : '在院患者' }}
            <span
              v-if="inpatientRailRecords.length"
              class="ai-doc-rail-count"
            >{{ inpatientRailRecords.length }}</span>
          </button>

          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            :class="{ 'is-starred': cockpitSession.isStarred(activeCaseKey) }"
            :aria-pressed="cockpitSession.isStarred(activeCaseKey)"
            data-testid="ai-doc-context-star"
            @click="cockpitSession.toggleStar(activeCaseKey)"
          >
            {{ cockpitSession.isStarred(activeCaseKey) ? '★ 已关注' : '☆ 重点关注' }}
          </button>

          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-back-hub"
            @click="returnToHub"
          >
            <ArrowLeft :size="15" />
            返回工作台
          </button>

          <span
            class="ai-doc-context-sep"
            aria-hidden="true"
          />

          <div
            class="ai-doc-patient-chip"
            data-testid="ai-doc-patient-summary"
          >
            <span
              class="ai-doc-patient-chip__avatar"
              aria-hidden="true"
            >
              {{ patientAvatar }}
            </span>
            <div class="ai-doc-patient-chip__meta">
              <strong
                class="ai-doc-patient-chip__name"
                data-testid="ai-doc-patient-name"
              >
                {{ patientDisplayName }}
              </strong>
              <span
                class="ai-doc-patient-chip__detail"
                data-testid="ai-doc-patient-detail"
              >
                {{ patientSummaryLine }}
              </span>
              <span
                v-if="patientDatesLine"
                class="ai-doc-patient-chip__dates"
              >
                {{ patientDatesLine }}
              </span>
              <span
                v-if="patientStatusLabel"
                class="mq-status"
                :class="patientStatusClass"
              >
                {{ patientStatusLabel }}
              </span>
            </div>
          </div>
        </div>

        <div class="ai-doc-context-bar__right">
          <div
            class="mq-segmented mq-segmented--sm"
            role="tablist"
            aria-label="切换临床文书类型"
          >
            <button
              v-for="tool in CLINICAL_DOC_TOOLS"
              :key="tool.key"
              type="button"
              role="tab"
              class="mq-segmented__item"
              :class="{ 'is-active': activeTool === tool.key }"
              :aria-selected="activeTool === tool.key"
              :data-testid="`ai-doc-switch-${tool.key}`"
              @click="switchActiveTool(tool.key)"
            >
              {{ tool.title }}
            </button>
          </div>

          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-reselect-patient"
            @click="openPickerForTool(activeTool)"
          >
            <UserRoundSearch :size="15" />
            重新选择患者
          </button>

          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-view-documents"
            @click="openDocumentDrawer()"
          >
            <FileText :size="15" />
            原始病历
          </button>
        </div>
      </header>

      <div
        class="ai-doc-safety-strip"
        role="note"
        data-testid="ai-doc-review-notice"
      >
        <span>AI 生成内容须由医生审阅确认，不自动写入正式病历；切换患者或住院记录将自动清空并隔离当前草稿与结果。</span>
        <span
          class="ai-doc-safety-strip__keys"
          data-testid="ai-doc-bound-keys"
        >
          院区 {{ activeIdentity.institute_id }} · 患者 {{ activeIdentity.patient_id }} · 住院 {{ activeIdentity.visit_id }}
        </span>
      </div>

      <!-- 主体区域：左侧可折叠在院快切栏 + 右侧当前文书面板 -->
      <div
        class="ai-doc-workspace-body"
        :class="{ 'has-rail': railOpen }"
      >
        <aside
          v-if="railOpen"
          class="mq-card ai-doc-inpatient-rail"
          aria-label="在院患者快速切换"
          data-testid="ai-doc-inpatient-rail"
        >
          <div class="ai-doc-inpatient-rail__head">
            <strong>在院患者 ({{ sortedRailRecords.length }})</strong>
            <button
              type="button"
              class="mq-btn ai-doc-action-btn"
              @click="railOpen = false"
            >
              收起
            </button>
          </div>
          <div
            v-if="railLoading"
            class="ai-doc-inpatient-rail__state"
          >
            加载在院患者…
          </div>
          <div
            v-else-if="!sortedRailRecords.length"
            class="ai-doc-inpatient-rail__state"
          >
            暂无在院患者，可点右上角「重新选择患者」。
          </div>
          <ul
            v-else
            class="ai-doc-inpatient-rail__list"
          >
            <li
              v-for="rec in sortedRailRecords"
              :key="railRecordKey(rec)"
              class="ai-doc-inpatient-rail__item"
              :class="{ 'is-active': railRecordKey(rec) === activeCaseKey }"
            >
              <button
                type="button"
                class="ai-doc-inpatient-rail__star"
                :aria-pressed="cockpitSession.isStarred(railRecordKey(rec))"
                @click.stop="cockpitSession.toggleStar(railRecordKey(rec))"
              >
                {{ cockpitSession.isStarred(railRecordKey(rec)) ? '★' : '☆' }}
              </button>
              <button
                type="button"
                class="ai-doc-inpatient-rail__btn"
                :data-testid="`ai-doc-rail-switch-${rec.visitId}`"
                @click="handleRailSwitchPatient(rec)"
              >
                <span class="ai-doc-inpatient-rail__name">{{ rec.name || '未命名' }}</span>
                <span class="ai-doc-inpatient-rail__sub">
                  {{ [rec.department, rec.visitId].filter(Boolean).join(' · ') }}
                </span>
              </button>
            </li>
          </ul>
        </aside>

        <div class="ai-doc-workspace-main">
          <!-- 等待临床数据源初始化完成后再挂载生成子面板，防止 F5 刷新/深链接竞态触发 409 -->
          <section
            v-if="!clinicalSourceReady"
            class="ai-doc-stage ai-doc-stage--loading"
            role="status"
            data-testid="ai-doc-source-loading"
          >
            <div class="mq-card mq-card--padded ai-doc-mdt-state">
              <HospitalLoading label="正在核对临床数据源与病历环境…" />
            </div>
          </section>

          <!-- 出院记录生成面板（完整复用 DischargeRecordPanel） -->
          <section
            v-else-if="activeTool === 'discharge'"
            class="ai-doc-stage ai-doc-stage--discharge"
            data-testid="ai-doc-stage-discharge"
          >
            <DischargeRecordPanel
              :key="activeCaseKey"
              :identity="activeIdentity"
              :documents="patientDocuments"
              :patient-meta="activePatientMeta"
              :incoming-supplements="activeDischargeHandoff"
              strict-authoritative-identity
              auto-bootstrap
              @open-document="handleOpenDocument"
              @identity-state="handleDischargeIdentityState"
              @consume-incoming-supplements="cockpitSession.clearDischargeHandoff(activeCaseKey)"
              @dismiss-incoming-supplements="cockpitSession.clearDischargeHandoff(activeCaseKey)"
            />
          </section>

          <!-- 查房要点生成面板（完整复用 WardRoundPanel + 驾驶舱增强与接力） -->
          <section
            v-else-if="activeTool === 'ward-round'"
            class="ai-doc-stage ai-doc-stage--ward-round"
            data-testid="ai-doc-stage-ward-round"
          >
            <WardRoundPanel
              :key="activeCaseKey"
              :visit-id="activeIdentity.visit_id"
              :institute-id="activeIdentity.institute_id"
              :patient-id="activeIdentity.patient_id"
              :verified-plan-ids="cockpitSession.getVerifiedPlanIds(activeCaseKey)"
              :mdt-followup-items="activeWardRoundHandoff"
              allow-verify
              enable-handoff
              @open-document="handleOpenDocument"
              @toggle-verify="cockpitSession.togglePlanVerified(activeCaseKey, $event)"
              @send-to-mdt="handleWardRoundSendToMdt"
              @send-to-discharge="handleWardRoundSendToDischarge"
              @dismiss-mdt-followups="cockpitSession.clearWardRoundHandoff(activeCaseKey)"
            />
          </section>

          <!-- MDT 要点生成与内嵌审核面板（完整复用 MdtSetupModal + MdtMaterialView） -->
          <section
            v-else-if="activeTool === 'mdt'"
            class="ai-doc-stage ai-doc-stage--mdt"
            data-testid="ai-doc-stage-mdt"
          >
            <MdtMaterialView
              v-if="activeMdtMaterialId"
              :key="`${activeCaseKey}::${activeMdtMaterialId}`"
              :case-ref="activeIdentity"
              :material-id="activeMdtMaterialId"
              enable-handoff
              @back="handleMdtReviewBack"
              @regenerate="handleMdtRegenerate"
              @carry-to-ward-round="handleMdtCarryToWardRound"
              @carry-to-discharge="handleMdtCarryToDischarge"
            />

            <div
              v-else
              class="mq-card mq-card--padded ai-doc-mdt-shell"
              data-testid="ai-doc-mdt-shell"
            >
              <div class="ai-doc-mdt-shell__head">
                <div class="ai-doc-mdt-shell__lead">
                  <span
                    class="ai-doc-mdt-shell__icon"
                    aria-hidden="true"
                  >
                    <AiClinicalDocIcon
                      name="mdt"
                      :size="22"
                    />
                  </span>
                  <div>
                    <h2 class="mq-card__title">
                      MDT 要点与多学科讨论材料
                    </h2>
                    <p class="mq-card__desc">
                      基于当前住院完整病历配置取材时点、讨论点与拟请科室，生成后可直接在工作台内审核、编辑、核对原文依据并导出。
                    </p>
                  </div>
                </div>

                <div class="ai-doc-mdt-shell__actions">
                  <button
                    type="button"
                    class="mq-btn"
                    :disabled="mdtVersionsLoading"
                    data-testid="ai-doc-mdt-refresh-versions"
                    @click="loadMdtVersions()"
                  >
                    刷新版本
                  </button>
                  <button
                    type="button"
                    class="mq-btn mq-btn--primary"
                    :disabled="mdtVersionsLoading && !mdtVersionsError"
                    data-testid="ai-doc-open-mdt-setup"
                    @click="openMdtSetup()"
                  >
                    配置并生成 MDT 要点
                  </button>
                </div>
              </div>

              <div class="mq-inset ai-doc-mdt-versions">
                <div class="ai-doc-mdt-versions__head">
                  <h3 class="ai-doc-mdt-versions__title">
                    本次住院 MDT 材料版本
                  </h3>
                  <span class="mq-status">
                    共 {{ mdtVersions.length }} 个版本
                  </span>
                </div>

                <div
                  v-if="mdtVersionsLoading"
                  class="ai-doc-mdt-state mq-soft"
                  role="status"
                  data-testid="ai-doc-mdt-versions-loading"
                >
                  <span>正在读取本次住院的 MDT 材料版本…</span>
                </div>

                <div
                  v-else-if="mdtVersionsError"
                  class="ai-doc-mdt-state ai-doc-mdt-state--warning"
                  role="alert"
                  data-testid="ai-doc-mdt-versions-error"
                >
                  <span>{{ mdtVersionsError }}</span>
                  <button
                    type="button"
                    class="mq-btn ai-doc-action-btn"
                    @click="loadMdtVersions()"
                  >
                    重试
                  </button>
                </div>

                <div
                  v-else-if="!mdtVersions.length"
                  class="ai-doc-mdt-state mq-soft"
                  role="status"
                  data-testid="ai-doc-mdt-versions-empty"
                >
                  <span>当前住院尚无已生成的 MDT 讨论材料，请点击右上角「配置并生成 MDT 要点」开始取材与起草。</span>
                  <button
                    type="button"
                    class="mq-btn mq-btn--primary ai-doc-action-btn"
                    @click="openMdtSetup()"
                  >
                    立即开始
                  </button>
                </div>

                <div
                  v-else
                  class="ai-doc-mdt-versions__list"
                  data-testid="ai-doc-mdt-versions-list"
                >
                  <div
                    v-for="item in mdtVersions"
                    :key="item.material_id"
                    class="ai-doc-mdt-version-row"
                    :data-testid="`ai-doc-mdt-version-${item.material_id}`"
                  >
                    <div class="ai-doc-mdt-version-row__meta">
                      <span class="ai-doc-mdt-version-row__ver">第 {{ item.version }} 版</span>
                      <span class="mq-status">{{ formatMdtModeLabel(item.mode) }}</span>
                      <span
                        class="mq-status"
                        :class="mdtStatusClass(item.status)"
                      >
                        {{ formatMdtStatusLabel(item) }}
                      </span>
                      <span class="ai-doc-mdt-version-row__time">
                        截至 {{ formatPaddedQcTaskDateTime(item.cutoff_time) }}
                      </span>
                    </div>

                    <button
                      v-if="item.review_enabled && ['draft', 'reviewed', 'archived'].includes(item.status)"
                      type="button"
                      class="mq-btn mq-btn--primary ai-doc-action-btn"
                      :data-testid="`ai-doc-mdt-review-${item.material_id}`"
                      @click="handleOpenMdtReview(item.material_id)"
                    >
                      {{ item.status === 'draft' ? '进入审核' : '查看材料' }}
                    </button>
                    <button
                      v-else
                      type="button"
                      class="mq-btn ai-doc-action-btn"
                      @click="openMdtSetup()"
                    >
                      在准备弹窗中查看
                    </button>
                  </div>
                </div>
              </div>
            </div>

            <MdtSetupModal
              v-if="mdtSetupOpen && activeCaseKey"
              :key="`${activeCaseKey}::${mdtModalInstance}`"
              :open="mdtSetupOpen"
              :case-ref="activeIdentity"
              :regeneration="mdtRegeneration"
              :initial-discussion-points="pendingMdtDiscussionPoints"
              @update:open="handleMdtSetupOpenChange"
              @review="handleOpenMdtReview"
            />
          </section>
        </div>
      </div>
    </template>

    <!-- 患者与住院选择弹窗 -->
    <AiClinicalDocPatientPicker
      :open="pickerOpen"
      :target-tool-label="pickerToolMeta.title"
      :target-tool-icon="pickerToolMeta.icon"
      :current-case-key="activeCaseKey"
      @update:open="pickerOpen = $event"
      @select="handlePatientSelected"
    />

    <!-- 原始病历只读抽屉（响应三大生成组件 @open-document 事件） -->
    <a-drawer
      :open="docDrawerOpen"
      width="min(1280px, 96vw)"
      :title="`原始病历 · ${patientDisplayName}（住院号 ${activeIdentity.visit_id || '—'}）`"
      :body-style="{ display: 'flex', flexDirection: 'column', minHeight: 0, padding: '12px 16px' }"
      @close="docDrawerOpen = false"
    >
      <HospitalLoading
        v-if="docsLoading"
        label="正在读取原始病历文书"
        fill
      />
      <div
        v-else-if="docsError"
        class="ai-doc-mdt-state ai-doc-mdt-state--warning"
        role="alert"
      >
        <span>{{ docsError }}</span>
        <button
          type="button"
          class="mq-btn ai-doc-action-btn"
          @click="loadDocumentsForActiveCase()"
        >
          重试
        </button>
      </div>
      <QCRecordCompareWorkbench
        v-else-if="isWorkspaceActive"
        ref="docWorkbenchRef"
        :key="activeCaseKey"
        :provided-documents="patientDocuments"
        :visit-id="activeIdentity.visit_id"
        :institute-id="activeIdentity.institute_id"
        :patient-id="activeIdentity.patient_id"
        :admission-time="resolvedPatientMeta.admission || undefined"
        :discharge-time="resolvedPatientMeta.discharge || undefined"
        :issues="[]"
        :feedback-available="false"
        source-view="current"
        document-only
        hide-panorama-toggle
        fill-available-height
      />
    </a-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Drawer as ADrawer } from 'ant-design-vue'
import { ArrowLeft, ArrowRight, FileText, UserRoundSearch } from 'lucide-vue-next'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { ApiService } from '@/services/apiService'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import type { AuthorizedPatientIdentity } from '@/services/discharge-records'
import {
  listMdtVersions,
  MdtPrepareError,
  type MdtDraft,
  type MdtMode,
  type MdtVersion,
} from '@/services/mdt-material-service'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import {
  clinicalSourceForRequest,
  isClinicalSourceModeInitialized,
  onClinicalSourceChange,
} from '@/utils/clinical-source'
import AiClinicalDocIcon, {
  type ClinicalDocIconName,
} from './components/ai-clinical-doc/AiClinicalDocIcon.vue'
import AiClinicalDocInpatientOverview from './components/ai-clinical-doc/AiClinicalDocInpatientOverview.vue'
import AiClinicalDocPatientPicker from './components/ai-clinical-doc/AiClinicalDocPatientPicker.vue'
import {
  stableHandoffId,
  useClinicalCockpitSession,
  type DischargeHandoffSupplement,
} from './components/ai-clinical-doc/useClinicalCockpitSession'
import type { PanelIdentityStatePayload } from './components/DischargeRecordPanel.vue'
import type { MdtRegeneration } from './components/useMdtReviewWindow'
import type { EditableMedicalRecordDocument } from './customer-sample-validation/types'
import { normalizeRecord } from './normalize'
import type { PatientRecord } from './types'
import { buildCaseRecordKey } from './utils/caseRecordKey'
import { formatPaddedQcTaskDateTime } from './utils/qcTaskTime'
import { WORKSTATION_LIST_PAGE_SIZE } from './utils/workstationListPagination'

const DischargeRecordPanel = defineAsyncComponent(
  () => import('./components/DischargeRecordPanel.vue'),
)
const WardRoundPanel = defineAsyncComponent(() => import('./components/WardRoundPanel.vue'))
const MdtSetupModal = defineAsyncComponent(() => import('./components/MdtSetupModal.vue'))
const MdtMaterialView = defineAsyncComponent(() => import('./MdtMaterialView.vue'))
const QCRecordCompareWorkbench = defineAsyncComponent(
  () => import('./semantic-rules/components/QCRecordCompareWorkbench.vue'),
)

export type ClinicalDocToolKey = 'mdt' | 'ward-round' | 'discharge'

interface ClinicalDocToolMeta {
  key: ClinicalDocToolKey
  icon: ClinicalDocIconName
  title: string
  badge: string
  description: string
  ctaLabel: string
  points: readonly string[]
}

const CLINICAL_DOC_TOOLS: readonly ClinicalDocToolMeta[] = [
  {
    key: 'mdt',
    icon: 'mdt',
    title: 'MDT要点',
    badge: '多学科协作',
    description: '基于患者病历自动汇总多学科讨论背景、诊疗经过、关键检验检查与待讨论议题。',
    ctaLabel: '生成MDT要点',
    points: [
      '支持在院实时、出院回放与出院后复盘取材范围',
      '关联原始病历依据，支持逐句审核、修改与多格式导出',
      '严格校验科室准入权限与患者住院三键隔离',
    ],
  },
  {
    key: 'ward-round',
    icon: 'ward-round',
    title: '查房要点',
    badge: '床旁查房',
    description: '提炼窗口期内病情变化、危急值提示、上次查房交代及床旁待核实问题，辅助高效查房。',
    ctaLabel: '生成查房要点',
    points: [
      '支持自上次查房及近 24 / 48 / 72 小时时间窗切换',
      '同步展示检验趋势、临床问题与原始病历引用定位',
      '提供管床医生 / 上级查房双视角与脱敏摘要复制',
    ],
  },
  {
    key: 'discharge',
    icon: 'discharge',
    title: '出院记录',
    badge: '出院文书',
    description: '结合入院记录、病程记录、检验趋势与出院处方，智能起草规范化出院记录草稿。',
    ctaLabel: '生成出院记录',
    points: [
      '自动装配诊断与带药信息，支持分段修订与差异对照',
      '内置草稿暂存与版本恢复机制，切换患者自动隔离',
      '集成出院草稿自检与原文依据定位，审核后导出',
    ],
  },
] as const

const WORKSTATION_LIST_URL = '/api/medical-records/workstation'

const route = useRoute()
const router = useRouter()

function queryString(key: string): string {
  const raw = route.query[key]
  if (typeof raw === 'string') return raw.trim()
  if (Array.isArray(raw) && typeof raw[0] === 'string') return raw[0].trim()
  return ''
}

function parseToolKey(raw: string): ClinicalDocToolKey | null {
  if (raw === 'mdt' || raw === 'ward-round' || raw === 'discharge') return raw
  return null
}

const activeTool = computed<ClinicalDocToolKey>(() => parseToolKey(queryString('tool')) ?? 'discharge')
const hasExplicitTool = computed(() => parseToolKey(queryString('tool')) !== null)

const activeIdentity = computed(() => ({
  institute_id: queryString('institute_id'),
  patient_id: queryString('patient_id'),
  visit_id: queryString('visit_id'),
}))

const activeCaseKey = computed(
  () =>
    buildCaseRecordKey(
      activeIdentity.value.institute_id,
      activeIdentity.value.patient_id,
      activeIdentity.value.visit_id,
    ) || '',
)

const isWorkspaceActive = computed(() => Boolean(hasExplicitTool.value && activeCaseKey.value))

// 临床数据源初始化门禁：F5 刷新或深链接进入时先等待临床源模式就绪，避免首屏子面板发出未就绪请求触发 409
const clinicalSourceReady = ref(isClinicalSourceModeInitialized())
let isUnmounted = false
if (!clinicalSourceReady.value) {
  void ensureClinicalSourceModeInitialized().finally(() => {
    if (!isUnmounted) {
      clinicalSourceReady.value = true
    }
  })
}

// 患者选择弹窗与会话态管床驾驶舱状态
const cockpitSession = useClinicalCockpitSession()
const pickerOpen = ref(false)
const pickerTargetTool = ref<ClinicalDocToolKey>('mdt')
const railOpen = ref(false)
const railLoading = ref(false)
const inpatientRailRecords = shallowRef<PatientRecord[]>([])
let railController: AbortController | null = null
const pendingMdtDiscussionPoints = ref<string[]>([])
const forceOpenMdtSetupOnEntry = ref(false)
const activeDischargeHandoff = computed(() => cockpitSession.getDischargeHandoff(activeCaseKey.value))
const activeWardRoundHandoff = computed(() => cockpitSession.getWardRoundHandoff(activeCaseKey.value))

function railRecordKey(rec: PatientRecord): string {
  return buildCaseRecordKey(rec.instituteId, rec.patientId, rec.visitId) || ''
}

const sortedRailRecords = computed(() =>
  [...inpatientRailRecords.value].sort(
    (a, b) =>
      Number(cockpitSession.isStarred(railRecordKey(b))) -
      Number(cockpitSession.isStarred(railRecordKey(a))),
  ),
)

function handleInpatientRecordsLoaded(list: PatientRecord[]) {
  inpatientRailRecords.value = list
}

async function ensureRailRecordsLoaded(force = false) {
  if (!force && (inpatientRailRecords.value.length || railLoading.value)) return
  railController?.abort()
  const localController = new AbortController()
  railController = localController
  railLoading.value = true
  try {
    await ensureClinicalSourceModeInitialized()
    if (localController.signal.aborted) return
    const params: Record<string, unknown> = {
      page: 1,
      page_size: 20,
      hospital_status: 'inpatient',
      qc_summary_mode: 'deferred',
    }
    const sourceId = clinicalSourceForRequest(WORKSTATION_LIST_URL)
    if (sourceId) params.source_id = sourceId
    const response = await ApiService.getRaw(WORKSTATION_LIST_URL, params, {
      signal: localController.signal,
      skipErrorToast: true,
    })
    if (localController.signal.aborted) return
    const rawOuter = response?.data
    const payload = (
      rawOuter && typeof rawOuter === 'object' && 'data' in rawOuter
        ? (rawOuter as { data: unknown }).data
        : rawOuter
    ) as Record<string, unknown> | null
    const rawList = Array.isArray(payload?.records)
      ? payload.records
      : Array.isArray(payload?.items)
        ? payload.items
        : []
    inpatientRailRecords.value = rawList
      .map((item) => normalizeRecord(item))
      .filter((rec) => Boolean(railRecordKey(rec)))
  } catch {
    // 静默降级，不影响当前主面板
  } finally {
    if (railController === localController) {
      railLoading.value = false
    }
  }
}

const stopWorkspaceSourceListener = onClinicalSourceChange(() => {
  inpatientRailRecords.value = []
  if (railOpen.value) {
    void ensureRailRecordsLoaded(true)
  }
})

function handleOverviewOpenTool(payload: { tool: ClinicalDocToolKey; record: PatientRecord }) {
  pickerTargetTool.value = payload.tool
  handlePatientSelected(payload.record)
}

function handleRailSwitchPatient(record: PatientRecord) {
  pickerTargetTool.value = activeTool.value
  handlePatientSelected(record)
}

function handleWardRoundSendToMdt(points: string[]) {
  if (!activeCaseKey.value || !points.length) return
  cockpitSession.stageMdtPoints(activeCaseKey.value, points)
  pendingMdtDiscussionPoints.value = cockpitSession.consumeMdtPoints(activeCaseKey.value)
  if (activeTool.value === 'mdt') {
    openMdtSetup()
    return
  }
  forceOpenMdtSetupOnEntry.value = true
  switchActiveTool('mdt')
}

function handleWardRoundSendToDischarge(items: DischargeHandoffSupplement[]) {
  if (!activeCaseKey.value || !items.length) return
  cockpitSession.stageDischargeSupplements(activeCaseKey.value, items)
  switchActiveTool('discharge')
}

function handleMdtCarryToWardRound(points: string[]) {
  if (!activeCaseKey.value || !points.length) return
  cockpitSession.stageWardRoundFollowups(
    activeCaseKey.value,
    points.map((text) => ({
      id: stableHandoffId('mdt-wr', text),
      text,
      sourceLabel: 'MDT 讨论方案',
    })),
  )
  switchActiveTool('ward-round')
}

function handleMdtCarryToDischarge(points: string[]) {
  if (!activeCaseKey.value || !points.length) return
  cockpitSession.stageDischargeSupplements(
    activeCaseKey.value,
    points.map((text) => ({
      id: stableHandoffId('mdt-disch', text),
      text,
      category: 'pending_intent',
      sourceLabel: 'MDT 讨论方案',
    })),
  )
  switchActiveTool('discharge')
}

watch(railOpen, (open) => {
  if (open) void ensureRailRecordsLoaded()
})
const pickerToolMeta = computed(
  () => CLINICAL_DOC_TOOLS.find((t) => t.key === pickerTargetTool.value) ?? CLINICAL_DOC_TOOLS[0],
)

// 当前病例内存元信息（严格按 caseKey 校验归属，防止跨患者串用）
const selectedRecordCache = shallowRef<{ caseKey: string; record: PatientRecord } | null>(null)
const authorizedIdentityCache = shallowRef<{
  caseKey: string
  identity: AuthorizedPatientIdentity
} | null>(null)

// 原始病历文书（供出院记录与原文取证抽屉使用）
const patientDocuments = shallowRef<EditableMedicalRecordDocument[]>([])
const docsLoading = ref(false)
const docsError = ref('')
const docDrawerOpen = ref(false)
const pendingDocument = ref<PanoramaOpenDocumentPayload | null>(null)
const docWorkbenchRef = ref<{
  focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
} | null>(null)

// MDT 状态（全部在切患者时强制重置）
const mdtSetupOpen = ref(false)
const mdtModalInstance = ref(0)
const mdtRegeneration = shallowRef<MdtRegeneration | undefined>(undefined)
const activeMdtMaterialId = ref('')
const mdtVersions = shallowRef<MdtVersion[]>([])
const mdtVersionsLoading = ref(false)
const mdtVersionsError = ref('')
const mdtAutoOpenedForCase = ref('')

let docsRequestSeq = 0
let hydrateRequestSeq = 0
let mdtVersionsRequestSeq = 0

const activeRecord = computed<PatientRecord | null>(() => {
  if (!activeCaseKey.value) return null
  return selectedRecordCache.value?.caseKey === activeCaseKey.value
    ? selectedRecordCache.value.record
    : null
})

const activeAuthorizedIdentity = computed<AuthorizedPatientIdentity | null>(() => {
  if (!activeCaseKey.value) return null
  return authorizedIdentityCache.value?.caseKey === activeCaseKey.value
    ? authorizedIdentityCache.value.identity
    : null
})

const resolvedPatientMeta = computed(() => {
  const auth = activeAuthorizedIdentity.value
  const rec = activeRecord.value
  const rawAge = auth?.age || (rec?.age ? String(rec.age) : '')
  const ageText = rawAge && /^\d+(?:\.\d+)?$/.test(rawAge) ? `${rawAge}岁` : rawAge
  return {
    name: auth?.name || rec?.name || '',
    sex: auth?.sex || rec?.sex || '',
    age: ageText,
    department: auth?.department || rec?.department || '',
    admission: auth?.admission || rec?.admissionDate || '',
    discharge: auth?.discharge || rec?.dischargeDate || '',
    hospitalizationStatus:
      auth?.hospitalization_status ||
      rec?.hospitalizationStatus ||
      (auth?.discharge || rec?.dischargeDate ? 'discharged' : ''),
  }
})

const activePatientMeta = computed(() => {
  const meta = resolvedPatientMeta.value
  return {
    name: meta.name || undefined,
    sex: meta.sex || undefined,
    age: meta.age || undefined,
    visitId: activeIdentity.value.visit_id || undefined,
    department: meta.department || undefined,
    admission: meta.admission || undefined,
    discharge: meta.discharge || undefined,
  }
})

const patientDisplayName = computed(() => resolvedPatientMeta.value.name || '当前住院患者')
const patientAvatar = computed(() => (resolvedPatientMeta.value.name || '患').slice(0, 1))

const patientSummaryLine = computed(() => {
  const meta = resolvedPatientMeta.value
  const visitText = activeIdentity.value.visit_id ? `住院号 ${activeIdentity.value.visit_id}` : ''
  return [meta.sex, meta.age, meta.department, visitText].filter(Boolean).join(' · ')
})

function formatShortDate(raw?: string): string {
  if (!raw) return ''
  const match = raw.trim().match(/^(\d{4}-\d{2}-\d{2})/)
  return match ? match[1] : raw.trim()
}

const patientDatesLine = computed(() => {
  const admit = formatShortDate(resolvedPatientMeta.value.admission)
  const disch = formatShortDate(resolvedPatientMeta.value.discharge)
  if (admit && disch) return `入 ${admit} · 出 ${disch}`
  if (admit) return `入院 ${admit}`
  return ''
})

const patientStatusLabel = computed(() => {
  const status = resolvedPatientMeta.value.hospitalizationStatus
  if (status === 'inpatient') return '在院'
  if (status === 'discharged') return '已出院'
  return ''
})

const patientStatusClass = computed(() =>
  resolvedPatientMeta.value.hospitalizationStatus === 'inpatient'
    ? 'mq-status--info'
    : 'mq-status--success',
)

function openPickerForTool(tool: ClinicalDocToolKey) {
  pickerTargetTool.value = tool
  pickerOpen.value = true
}

function returnToHub() {
  pickerOpen.value = false
  docDrawerOpen.value = false
  mdtSetupOpen.value = false
  activeMdtMaterialId.value = ''
  mdtRegeneration.value = undefined
  void router.push({ path: '/workstation-v5/ai-clinical-doc' })
}

function switchActiveTool(tool: ClinicalDocToolKey) {
  if (!activeCaseKey.value || tool === activeTool.value) return
  mdtSetupOpen.value = false
  activeMdtMaterialId.value = ''
  mdtRegeneration.value = undefined
  void router.push({
    path: '/workstation-v5/ai-clinical-doc',
    query: {
      tool,
      institute_id: activeIdentity.value.institute_id,
      patient_id: activeIdentity.value.patient_id,
      visit_id: activeIdentity.value.visit_id,
    },
  })
}

function handlePatientSelected(record: PatientRecord) {
  const nextCaseKey = buildCaseRecordKey(record.instituteId, record.patientId, record.visitId)
  if (!nextCaseKey) return
  const targetTool = pickerTargetTool.value
  pickerOpen.value = false

  // 缓存新选中的患者记录（按 caseKey 严格绑定）
  selectedRecordCache.value = { caseKey: nextCaseKey, record }
  // 若切换到同一患者且目标为 MDT，重新打开配置弹窗以便继续作业
  if (nextCaseKey === activeCaseKey.value && targetTool === 'mdt' && activeTool.value === 'mdt') {
    openMdtSetup()
    return
  }

  void router.push({
    path: '/workstation-v5/ai-clinical-doc',
    query: {
      tool: targetTool,
      institute_id: record.instituteId?.trim() || '',
      patient_id: record.patientId?.trim() || '',
      visit_id: record.visitId?.trim() || '',
    },
  })
}

function handleDischargeIdentityState(payload: PanelIdentityStatePayload) {
  if (payload.caseKey !== activeCaseKey.value) return
  if (payload.status === 'ready' && payload.identity) {
    const matchesCurrent =
      payload.identity.institute_id === activeIdentity.value.institute_id &&
      payload.identity.patient_id === activeIdentity.value.patient_id &&
      payload.identity.visit_id === activeIdentity.value.visit_id
    if (matchesCurrent) {
      authorizedIdentityCache.value = {
        caseKey: activeCaseKey.value,
        identity: payload.identity,
      }
    }
  }
}

async function hydratePatientHeaderIfNeeded(caseKey: string) {
  if (!caseKey) return
  if (selectedRecordCache.value?.caseKey === caseKey) return
  const seq = ++hydrateRequestSeq
  const targetIdentity = { ...activeIdentity.value }
  try {
    await ensureClinicalSourceModeInitialized()
    if (seq !== hydrateRequestSeq || activeCaseKey.value !== caseKey) return
    const params: Record<string, unknown> = {
      keyword: targetIdentity.visit_id,
      page: 1,
      page_size: WORKSTATION_LIST_PAGE_SIZE,
      qc_summary_mode: 'deferred',
    }
    const sourceId = clinicalSourceForRequest(WORKSTATION_LIST_URL)
    if (sourceId) params.source_id = sourceId

    const response = await ApiService.getRaw(WORKSTATION_LIST_URL, params, {
      skipErrorToast: true,
    })
    if (seq !== hydrateRequestSeq || activeCaseKey.value !== caseKey) return
    const rawData =
      response.data && typeof response.data === 'object' && 'data' in response.data
        ? (response.data as { data: unknown }).data
        : response.data
    const payload = (rawData && typeof rawData === 'object' ? rawData : {}) as Record<
      string,
      unknown
    >
    const rawList = Array.isArray(payload.records)
      ? payload.records
      : Array.isArray(payload.items)
        ? payload.items
        : []
    const matched = rawList
      .map((entry) => normalizeRecord(entry))
      .find(
        (rec) => buildCaseRecordKey(rec.instituteId, rec.patientId, rec.visitId) === caseKey,
      )
    if (matched) {
      selectedRecordCache.value = { caseKey, record: matched }
    }
  } catch {
    // 页头补全失败不阻断底层生成面板
  }
}

async function loadDocumentsForActiveCase() {
  const caseKey = activeCaseKey.value
  if (!caseKey) return
  const seq = ++docsRequestSeq
  const req = { ...activeIdentity.value }
  docsLoading.value = true
  docsError.value = ''
  try {
    const result = await loadCurrentMedicalRecord(
      req.visit_id,
      { instituteId: req.institute_id, patientId: req.patient_id },
      true,
    )
    if (seq !== docsRequestSeq || activeCaseKey.value !== caseKey) return
    if (result.success && result.data) {
      const returned = result.data as unknown as Record<string, unknown>
      const retInst = typeof returned.institute_id === 'string' ? returned.institute_id.trim() : ''
      const retPat = typeof returned.patient_id === 'string' ? returned.patient_id.trim() : ''
      const retVisit = typeof returned.visit_id === 'string' ? returned.visit_id.trim() : ''
      if (
        (retInst && retInst !== req.institute_id) ||
        (retPat && retPat !== req.patient_id) ||
        (retVisit && retVisit !== req.visit_id)
      ) {
        patientDocuments.value = []
        docsError.value = '返回文书所属患者住院标识与当前选择不一致，已停止展示。'
        return
      }
      patientDocuments.value = Array.isArray(result.data.documents) ? result.data.documents : []
      if (pendingDocument.value && docDrawerOpen.value) {
        await nextTick()
        const target = pendingDocument.value
        pendingDocument.value = null
        await docWorkbenchRef.value?.focusDocumentById?.(target.documentId, target.documentType)
      }
    } else {
      patientDocuments.value = []
      docsError.value = result.message || '读取病历文书失败，请重试。'
    }
  } catch {
    if (seq !== docsRequestSeq || activeCaseKey.value !== caseKey) return
    patientDocuments.value = []
    docsError.value = '读取病历文书失败，请重试。'
  } finally {
    if (seq === docsRequestSeq) {
      docsLoading.value = false
    }
  }
}

async function openDocumentDrawer(payload?: PanoramaOpenDocumentPayload) {
  if (!activeCaseKey.value) return
  if (payload) pendingDocument.value = payload
  docDrawerOpen.value = true
  if (!patientDocuments.value.length && !docsLoading.value) {
    await loadDocumentsForActiveCase()
  }
  if (payload) {
    await nextTick()
    if (!docsLoading.value && docWorkbenchRef.value?.focusDocumentById) {
      const focused = await docWorkbenchRef.value.focusDocumentById(
        payload.documentId,
        payload.documentType,
      )
      if (focused) pendingDocument.value = null
    }
  }
}

function handleOpenDocument(payload: PanoramaOpenDocumentPayload) {
  void openDocumentDrawer(payload)
}

// ---------- MDT 流程控制 ----------
const MDT_MODE_LABELS: Record<MdtMode, string> = {
  live: '在院实时',
  replay: '出院回放',
  post_discharge: '出院后复盘',
}

function formatMdtModeLabel(mode: MdtMode): string {
  return MDT_MODE_LABELS[mode] || mode
}

function formatMdtStatusLabel(item: MdtVersion): string {
  if (item.status === 'generating') return '生成中'
  if (item.status === 'failed') return '生成失败'
  if (item.status === 'reviewed') return '已审核'
  if (item.status === 'archived') return '已归档'
  return item.pending_director ? '待主任复签' : '草稿 · 待审核'
}

function mdtStatusClass(status: MdtVersion['status']): string {
  if (status === 'reviewed') return 'mq-status--success'
  if (status === 'failed') return 'mq-status--danger'
  if (status === 'draft' || status === 'generating') return 'mq-status--info'
  return ''
}

async function loadMdtVersions() {
  const caseKey = activeCaseKey.value
  if (!caseKey) return
  const seq = ++mdtVersionsRequestSeq
  const caseRef = { ...activeIdentity.value }
  mdtVersionsLoading.value = true
  mdtVersionsError.value = ''
  try {
    await ensureClinicalSourceModeInitialized()
    if (seq !== mdtVersionsRequestSeq || activeCaseKey.value !== caseKey) return
    const result = await listMdtVersions(caseRef)
    if (seq !== mdtVersionsRequestSeq || activeCaseKey.value !== caseKey) return
    mdtVersions.value = Array.isArray(result.materials) ? result.materials : []
  } catch (error) {
    if (seq !== mdtVersionsRequestSeq || activeCaseKey.value !== caseKey) return
    mdtVersions.value = []
    mdtVersionsError.value =
      error instanceof MdtPrepareError
        ? error.message
        : '暂无法读取本次住院的 MDT 版本记录，请稍后重试。'
  } finally {
    if (seq === mdtVersionsRequestSeq) {
      mdtVersionsLoading.value = false
    }
  }
}

function openMdtSetup(regeneration?: MdtRegeneration) {
  if (!activeCaseKey.value) return
  mdtRegeneration.value = regeneration
  activeMdtMaterialId.value = ''
  mdtModalInstance.value += 1
  mdtSetupOpen.value = true
}

function handleMdtSetupOpenChange(nextOpen: boolean) {
  mdtSetupOpen.value = nextOpen
  if (!nextOpen) {
    mdtRegeneration.value = undefined
    pendingMdtDiscussionPoints.value = []
    if (activeTool.value === 'mdt' && activeCaseKey.value) {
      void loadMdtVersions()
    }
  }
}

function handleOpenMdtReview(materialId: string) {
  if (!materialId || !activeCaseKey.value) return
  mdtSetupOpen.value = false
  mdtRegeneration.value = undefined
  activeMdtMaterialId.value = materialId
}

function handleMdtReviewBack() {
  activeMdtMaterialId.value = ''
  void loadMdtVersions()
}

function handleMdtRegenerate(draft: MdtDraft, hintId: string) {
  openMdtSetup({
    materialId: draft.material_id,
    revision: draft.revision,
    hintId,
  })
}

function resetPatientScopedState(nextCaseKey: string) {
  docsRequestSeq += 1
  hydrateRequestSeq += 1
  mdtVersionsRequestSeq += 1

  patientDocuments.value = []
  docsLoading.value = false
  docsError.value = ''
  docDrawerOpen.value = false
  pendingDocument.value = null

  if (selectedRecordCache.value?.caseKey !== nextCaseKey) {
    selectedRecordCache.value = null
  }
  if (authorizedIdentityCache.value?.caseKey !== nextCaseKey) {
    authorizedIdentityCache.value = null
  }

  mdtSetupOpen.value = false
  mdtRegeneration.value = undefined
  activeMdtMaterialId.value = ''
  mdtVersions.value = []
  mdtVersionsLoading.value = false
  mdtVersionsError.value = ''
  mdtAutoOpenedForCase.value = ''
  pendingMdtDiscussionPoints.value = []
  cockpitSession.clearCaseHandoffs(nextCaseKey)
}

// 严格监听患者住院三键变化：任意切换立即清空旧患者全部正文、生成结果、MDT状态与在途请求
watch(
  activeCaseKey,
  (nextCaseKey) => {
    resetPatientScopedState(nextCaseKey)
    if (!nextCaseKey || !hasExplicitTool.value || !clinicalSourceReady.value) return
    void hydratePatientHeaderIfNeeded(nextCaseKey)
    if (activeTool.value === 'discharge') {
      void loadDocumentsForActiveCase()
    } else if (activeTool.value === 'mdt') {
      void loadMdtVersions()
      mdtAutoOpenedForCase.value = nextCaseKey
      openMdtSetup()
    }
  },
  { immediate: true },
)

// 临床数据源在 F5 刷新或深链接场景下异步就绪后，补齐当前病例的页头、文书与 MDT 初始化
watch(clinicalSourceReady, (ready) => {
  if (!ready || !activeCaseKey.value || !hasExplicitTool.value) return
  void hydratePatientHeaderIfNeeded(activeCaseKey.value)
  if (activeTool.value === 'discharge') {
    void loadDocumentsForActiveCase()
  } else if (activeTool.value === 'mdt') {
    void loadMdtVersions()
    if (mdtAutoOpenedForCase.value !== activeCaseKey.value && !activeMdtMaterialId.value) {
      mdtAutoOpenedForCase.value = activeCaseKey.value
      openMdtSetup()
    }
  }
})

// 同一患者内切换文书类型时按需加载对应数据
watch(activeTool, (nextTool) => {
  if (!activeCaseKey.value || !hasExplicitTool.value || !clinicalSourceReady.value) return
  if (nextTool === 'discharge' && !patientDocuments.value.length && !docsLoading.value) {
    void loadDocumentsForActiveCase()
  }
  if (nextTool === 'mdt') {
    void loadMdtVersions()
    if (
      forceOpenMdtSetupOnEntry.value ||
      (mdtAutoOpenedForCase.value !== activeCaseKey.value && !activeMdtMaterialId.value)
    ) {
      forceOpenMdtSetupOnEntry.value = false
      mdtAutoOpenedForCase.value = activeCaseKey.value
      openMdtSetup()
    }
  } else {
    mdtSetupOpen.value = false
    activeMdtMaterialId.value = ''
    mdtRegeneration.value = undefined
    forceOpenMdtSetupOnEntry.value = false
    pendingMdtDiscussionPoints.value = []
  }
})

onBeforeUnmount(() => {
  isUnmounted = true
  stopWorkspaceSourceListener()
  railController?.abort()
  docsRequestSeq += 1
  hydrateRequestSeq += 1
  mdtVersionsRequestSeq += 1
})
</script>

<style scoped src="./styles/ai-clinical-doc.css"></style>
