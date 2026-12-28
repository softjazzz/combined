<template>
  <div
    class="mq-page ai-doc-page"
    :class="isWorkspaceActive ? 'ai-doc-page--workspace' : 'ai-doc-page--hub'"
    data-testid="ai-clinical-doc-page"
  >
    <ClinicalDemoWardBar
      v-bind="demoWard.demoWardBarBindings.value"
      @switch-mode="demoWard.handleSwitchDemoMode"
      @change-ward="demoWard.handleChangeDemoWard"
      @change-clock="demoWard.handleChangeDemoClock"
      @advance-day="demoWard.handleAdvanceDemoDay"
      @reset="demoWard.handleResetDemoWard"
      @exit-official="demoWard.handleExitDemoWard"
    />
    <div
      v-if="demoWard.statusError.value"
      class="wa-banner wa-banner--danger"
      role="alert"
      data-testid="demo-ward-status-error"
    >
      <span class="wa-banner__msg">{{ demoWard.statusError.value }}</span>
      <button
        type="button"
        class="mq-btn wa-btn-xs"
        data-testid="demo-ward-status-retry-btn"
        @click="demoWard.retryInitStatus()"
      >
        重新核验模式
      </button>
    </div>

    <!-- 状态一：AI 临床文书 · 管床助手 V1.1 主工作台 -->
    <template v-if="!isWorkspaceActive">
      <header class="mq-page-head">
        <div class="mq-page-head__copy">
          <span class="mq-page-eyebrow">AI 临床文书 · 管床助手</span>
          <h1 class="mq-page-title">
            AI临床文书
          </h1>
          <p class="ai-doc-subtitle">
            基于患者病历，智能生成临床文书草稿。
          </p>
        </div>
        <div class="mq-page-head__actions">
          <div
            class="mq-segmented"
            role="tablist"
            aria-label="管床助手一级视图"
          >
            <button
              v-for="tab in TOP_TABS"
              :key="tab.key"
              type="button"
              role="tab"
              class="mq-segmented__item"
              :class="{ 'is-active': activeTopTab === tab.key }"
              :aria-selected="activeTopTab === tab.key"
              :data-testid="`wa-top-tab-${tab.key}`"
              @click="activeTopTab = tab.key"
            >
              {{ tab.label }}<span
                v-if="tab.key === 'todo' && todoCounts.open_all > 0"
                class="wa-num"
                style="margin-left: 4px"
                data-testid="wa-top-tab-todo-count"
              >{{ todoCounts.open_all }}</span>
            </button>
          </div>
          <button
            v-if="demoWard.demoWardAllowed.value && !demoWard.isDemoWardActive.value"
            type="button"
            class="mq-btn wa-btn-sm demo-ward-enter-btn"
            :disabled="demoWard.demoWardBusy.value"
            data-testid="demo-ward-enter-btn"
            @click="demoWard.handleEnterDemoWard"
          >
            临床演示病区
          </button>
          <button
            type="button"
            class="mq-btn mq-btn--primary wa-btn-sm"
            data-testid="wa-open-worklists-cta"
            @click="activeTopTab = 'worklists'"
          >
            <MqIcon
              name="ai_brief"
              :size="15"
            />
            生成工作清单
          </button>
        </div>
      </header>

      <div
        class="wa-banner"
        :class="bannerStatusClass"
        role="status"
        data-testid="wa-sync-banner"
      >
        <MqIcon
          :name="rosterSignalStatus === 'unavailable' ? 'tech_error' : rosterSignalStatus === 'partial' || rosterMeta.rosterCoverageStatus === 'registration_empty_with_admissions' ? 'pending' : 'history'"
          :size="15"
        />
        <span class="wa-banner__msg">{{ syncBannerMessage }}</span>
        <div
          v-if="activeTopTab === 'roster'"
          class="wa-banner__controls wa-no-print"
        >
          <div
            class="mq-segmented mq-segmented--sm"
            role="group"
            aria-label="全局动态时间窗"
          >
            <button
              v-for="w in windowOptions"
              :key="w.key"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': globalWindow === w.key }"
              :data-testid="w.testId"
              @click="setGlobalWindow(w.key)"
            >
              {{ w.label }}
            </button>
          </div>
          <button
            type="button"
            class="mq-btn wa-btn-xs"
            :disabled="markingViewed"
            data-testid="wa-mark-all-viewed-btn"
            @click="handleMarkAllViewed"
          >
            全部标为已看
          </button>
          <button
            type="button"
            class="mq-btn wa-btn-xs"
            :disabled="rosterLoading || demoWard.sourceBlocked.value"
            data-testid="wa-roster-refresh-btn"
            @click="loadRosterAndTodos()"
          >
            刷新
          </button>
        </div>
      </div>

      <!-- 视图 1：管床速览 -->
      <template v-if="activeTopTab === 'roster'">
        <section
          class="wa-kpis"
          aria-label="在院动态分源指标"
          data-testid="wa-kpi-strip"
        >
          <div
            v-for="kpi in kpiCards"
            :key="kpi.key"
            class="mq-card wa-kpi"
            :data-testid="kpi.testId"
          >
            <div class="wa-kpi__label">
              <span class="wa-kpi__label-lead">
                <MqIconTile
                  :name="kpi.icon"
                  :tone="kpi.tone"
                  :size="28"
                />
                {{ kpi.label }}
              </span>
              <span
                v-if="!kpi.loading && !kpi.available"
                class="mq-status wa-status-plain"
              >不可用</span>
            </div>
            <div
              v-if="kpi.loading"
              class="wa-kpi__value wa-kpi__value--na"
            >
              加载中
            </div>
            <div
              v-else-if="kpi.available"
              class="wa-kpi__value wa-num"
              :class="kpi.alert ? 'wa-kpi__value--alert' : kpi.value === 0 ? 'wa-kpi__value--zero' : ''"
            >
              {{ kpi.value }}<small>{{ kpi.unit }}</small>
            </div>
            <div
              v-else
              class="wa-kpi__value wa-kpi__value--na"
            >
              暂不可用
            </div>
            <div class="wa-desc">
              {{ kpi.loading ? '正在核对临床数据源…' : kpi.available ? kpi.hint : '来源缺表或查询超时，不显示假 0' }}
            </div>
          </div>
        </section>

        <section
          class="wa-split"
          aria-label="管床花名册与患者工作区"
        >
          <WardAssistantRosterPane
            v-model:sort="rosterSort"
            v-model:filter="rosterFilter"
            v-model:search-query="rosterSearch"
            v-bind="rosterPaneBindings"
            @select="handleSelectRosterPatient"
            @toggle-star="handleToggleRosterStar"
            @retry="loadRoster()"
          />
          <WardAssistantPatientWorkspace
            v-model:active-tab="activePatientTab"
            v-bind="patientWorkspaceBindings"
            @toggle-star="handleToggleRosterStar"
            @save-memo="handleSavePersonalMemo"
            @handoff-mdt="handleRosterHandoffToTool($event, 'mdt')"
            @handoff-discharge="handleRosterHandoffToTool($event, 'discharge')"
            @open-raw-docs="handleRosterOpenRawDocs"
            @open-document="handleRosterOpenDocument"
            @toggle-verify="cockpitSession.togglePlanVerified(selectedRosterCaseKey, $event)"
            @send-to-mdt="handleRosterWardRoundSendToMdt"
            @send-to-discharge="handleRosterWardRoundSendToDischarge"
            @dismiss-mdt-followups="cockpitSession.clearWardRoundHandoff(selectedRosterCaseKey)"
            @todos-added="loadRosterAndTodos()"
            @notify="showToast"
          />
        </section>

        <!-- 全量住院专项文书快捷入口（兼容已出院/历史住院检索与既有入口） -->
        <AiClinicalDocQuickToolsSection
          :tools="CLINICAL_DOC_TOOLS"
          @select-tool="openPickerForTool"
        />
      </template>

      <!-- 视图 2：我的待办 -->
      <WardTodoBoardPane
        v-else-if="activeTopTab === 'todo'"
        v-bind="todoBoardBindings"
        @refresh="loadTodos()"
        @create-todo="handleCreateTodo"
        @toggle-done="handleToggleTodoDone"
        @defer-tomorrow="handleDeferTodo"
        @delete-todo="handleDeleteTodo"
        @jump-patient="handleJumpToPatient"
      />

      <!-- 视图 3：三类工作清单 -->
      <WardWorklistsPane
        v-else
        :patients="rosterPatients"
        :window-kind="globalWindow"
        :source-revision="sourceRevision"
        @jump-patient="handleJumpToPatient"
        @notify="showToast"
        @todos-updated="loadRosterAndTodos()"
        @patients-updated="loadRoster()"
      />
    </template>

    <!-- 状态二：已选定患者住院的专项文书作业台（MDT / 出院记录 / 独立查房） -->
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
            :disabled="!effectiveClinicalReady"
            :aria-expanded="railOpen"
            @click="toggleInpatientRail"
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
            <Star
              :size="14"
              :fill="cockpitSession.isStarred(activeCaseKey) ? 'currentColor' : 'none'"
            />
            {{ cockpitSession.isStarred(activeCaseKey) ? '已关注' : '重点关注' }}
          </button>
          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-back-hub"
            @click="returnToHub"
          >
            <ArrowLeft :size="15" />返回工作台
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
            >{{ patientAvatar }}</span>
            <div class="ai-doc-patient-chip__meta">
              <strong
                class="ai-doc-patient-chip__name"
                data-testid="ai-doc-patient-name"
              >{{ patientDisplayName }}</strong>
              <span
                class="ai-doc-patient-chip__detail"
                data-testid="ai-doc-patient-detail"
              >{{ patientSummaryLine }}</span>
              <span
                v-if="patientDatesLine"
                class="ai-doc-patient-chip__dates"
              >{{ patientDatesLine }}</span>
              <span
                v-if="patientStatusLabel"
                class="mq-status"
                :class="patientStatusClass"
              >{{ patientStatusLabel }}</span>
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
            :disabled="!effectiveClinicalReady"
            @click="openPickerForTool(activeTool)"
          >
            <UserRoundSearch :size="15" />重新选择患者
          </button>
          <button
            type="button"
            class="mq-btn ai-doc-action-btn"
            data-testid="ai-doc-view-documents"
            :disabled="!effectiveClinicalReady"
            @click="openDocumentDrawer()"
          >
            <FileText :size="15" />原始病历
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
                <Star
                  :size="13"
                  :fill="cockpitSession.isStarred(railRecordKey(rec)) ? 'currentColor' : 'none'"
                />
              </button>
              <button
                type="button"
                class="ai-doc-inpatient-rail__btn"
                :data-testid="`ai-doc-rail-switch-${rec.visitId}`"
                @click="handleRailSwitchPatient(rec)"
              >
                <span class="ai-doc-inpatient-rail__name">{{ rec.name || '未命名' }}</span>
                <span class="ai-doc-inpatient-rail__sub">{{ [rec.department, rec.visitId].filter(Boolean).join(' · ') }}</span>
              </button>
            </li>
          </ul>
        </aside>

        <div class="ai-doc-workspace-main">
          <section
            v-if="!effectiveClinicalReady"
            class="ai-doc-stage ai-doc-stage--loading"
            role="status"
            data-testid="ai-doc-source-loading"
          >
            <div class="mq-card mq-card--padded ai-doc-mdt-state">
              <HospitalLoading label="正在核对临床数据源与病历环境…" />
            </div>
          </section>

          <section
            v-else-if="activeTool === 'discharge'"
            class="ai-doc-stage ai-doc-stage--discharge"
            data-testid="ai-doc-stage-discharge"
          >
            <DischargeRecordPanel
              :key="`${activeCaseKey}::${sourceRevision}`"
              v-bind="dischargePanelBindings"
              @open-document="handleOpenDocument"
              @identity-state="handleDischargeIdentityState"
              @consume-incoming-supplements="cockpitSession.clearDischargeHandoff(activeCaseKey)"
              @dismiss-incoming-supplements="cockpitSession.clearDischargeHandoff(activeCaseKey)"
            />
          </section>

          <section
            v-else-if="activeTool === 'ward-round'"
            class="ai-doc-stage ai-doc-stage--ward-round"
            data-testid="ai-doc-stage-ward-round"
          >
            <WardRoundPanel
              :key="`${activeCaseKey}::${sourceRevision}`"
              v-bind="wardRoundPanelBindings"
              @open-document="handleOpenDocument"
              @toggle-verify="cockpitSession.togglePlanVerified(activeCaseKey, $event)"
              @send-to-mdt="handleWardRoundSendToMdt"
              @send-to-discharge="handleWardRoundSendToDischarge"
              @dismiss-mdt-followups="cockpitSession.clearWardRoundHandoff(activeCaseKey)"
            />
          </section>

          <section
            v-else-if="activeTool === 'mdt'"
            class="ai-doc-stage ai-doc-stage--mdt"
            data-testid="ai-doc-stage-mdt"
          >
            <MdtMaterialView
              v-if="activeMdtMaterialId"
              :key="`${activeCaseKey}::${activeMdtMaterialId}::${sourceRevision}`"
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
                  ><AiClinicalDocIcon
                    name="mdt"
                    :size="22"
                  /></span>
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
                  <span class="mq-status">共 {{ mdtVersions.length }} 个版本</span>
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
                      >{{ formatMdtStatusLabel(item) }}</span>
                      <span class="ai-doc-mdt-version-row__time">截至 {{ formatPaddedQcTaskDateTime(item.cutoff_time) }}</span>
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
              :key="`${activeCaseKey}::${mdtModalInstance}::${sourceRevision}`"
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

    <AiClinicalDocPatientPicker
      :open="pickerOpen"
      :target-tool-label="pickerToolMeta.title"
      :target-tool-icon="pickerToolMeta.icon"
      :current-case-key="activeCaseKey"
      @update:open="pickerOpen = $event"
      @select="handlePatientSelected"
    />

    <a-drawer
      :open="docDrawerOpen"
      width="min(1280px, 96vw)"
      :title="`原始病历 · ${drawerPatientTitle}`"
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
          @click="loadDocumentsForCase(drawerTargetIdentity)"
        >
          重试
        </button>
      </div>
      <QCRecordCompareWorkbench
        v-else-if="drawerTargetCaseKey"
        ref="docWorkbenchRef"
        :key="drawerTargetCaseKey"
        v-bind="docWorkbenchBindings"
      />
    </a-drawer>

    <div
      v-if="toastMessage"
      class="wa-toast wa-no-print"
      role="status"
      data-testid="wa-toast"
    >
      {{ toastMessage }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Drawer as ADrawer } from 'ant-design-vue'
import { ArrowLeft, FileText, Star, UserRoundSearch } from 'lucide-vue-next'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import MqIcon from '@/components/icons/MqIcon.vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'
import { ApiService } from '@/services/apiService'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import type { AuthorizedPatientIdentity } from '@/services/discharge-records'
import { listMdtVersions, MdtPrepareError, type MdtDraft, type MdtVersion } from '@/services/mdt-material-service'
import type { PanoramaOpenDocumentPayload } from '@/services/patient-panorama-service'
import {
  createWardTodos,
  deleteWardTodo,
  fetchWardRoster,
  fetchWardTodos,
  formatIsoShortDate,
  formatMdtModeText as formatMdtModeLabel,
  formatMdtStatusText as formatMdtStatusLabel,
  markWardViewed,
  mdtStatusBadgeClass as mdtStatusClass,
  patchWardTodo,
  updateWardPatientState,
  useClinicalDocWorkspaceStore,
  useWardAssistantHub,
  WARD_CLINICAL_DOC_TOOLS as CLINICAL_DOC_TOOLS,
  type WardCaseRef,
  type WardRosterPatient,
} from '@/services/ward-assistant-service'
import {
  clinicalSourceForRequest,
  isClinicalSourceModeInitialized,
  onClinicalSourceChange,
  syncPageClinicalSourceFromUrl,
} from '@/utils/clinical-source'
import AiClinicalDocIcon from './components/ai-clinical-doc/AiClinicalDocIcon.vue'
import AiClinicalDocPatientPicker from './components/ai-clinical-doc/AiClinicalDocPatientPicker.vue'
import AiClinicalDocQuickToolsSection from './components/ai-clinical-doc/AiClinicalDocQuickToolsSection.vue'
import ClinicalDemoWardBar from './components/ai-clinical-doc/ClinicalDemoWardBar.vue'
import { useClinicalDemoWardController } from './components/ai-clinical-doc/useClinicalDemoWardController'
import WardAssistantPatientWorkspace from './components/ai-clinical-doc/WardAssistantPatientWorkspace.vue'
import WardAssistantRosterPane from './components/ai-clinical-doc/WardAssistantRosterPane.vue'
import WardTodoBoardPane from './components/ai-clinical-doc/WardTodoBoardPane.vue'
import WardWorklistsPane from './components/ai-clinical-doc/WardWorklistsPane.vue'
import { stableHandoffId, useClinicalCockpitSession, type DischargeHandoffSupplement } from './components/ai-clinical-doc/useClinicalCockpitSession'
import type { PanelIdentityStatePayload } from './components/DischargeRecordPanel.vue'
import type { MdtRegeneration } from './components/useMdtReviewWindow'
import type { EditableMedicalRecordDocument } from './customer-sample-validation/types'
import { normalizeRecord } from './normalize'
import type { PatientRecord } from './types'
import { buildCaseRecordKey } from './utils/caseRecordKey'
import { formatPaddedQcTaskDateTime } from './utils/qcTaskTime'
import { WORKSTATION_LIST_PAGE_SIZE } from './utils/workstationListPagination'

const DischargeRecordPanel = defineAsyncComponent(() => import('./components/DischargeRecordPanel.vue'))
const WardRoundPanel = defineAsyncComponent(() => import('./components/WardRoundPanel.vue'))
const MdtSetupModal = defineAsyncComponent(() => import('./components/MdtSetupModal.vue'))
const MdtMaterialView = defineAsyncComponent(() => import('./MdtMaterialView.vue'))
const QCRecordCompareWorkbench = defineAsyncComponent(() => import('./semantic-rules/components/QCRecordCompareWorkbench.vue'))

export type ClinicalDocToolKey = 'mdt' | 'ward-round' | 'discharge'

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
  return raw === 'mdt' || raw === 'ward-round' || raw === 'discharge' ? raw : null
}

const activeTool = computed<ClinicalDocToolKey>(() => parseToolKey(queryString('tool')) ?? 'discharge')
const hasExplicitTool = computed(() => parseToolKey(queryString('tool')) !== null)
const activeIdentity = computed(() => ({
  institute_id: queryString('institute_id'),
  patient_id: queryString('patient_id'),
  visit_id: queryString('visit_id'),
}))
const activeCaseKey = computed(() => buildCaseRecordKey(activeIdentity.value.institute_id, activeIdentity.value.patient_id, activeIdentity.value.visit_id) || '')
const isWorkspaceActive = computed(() => Boolean(hasExplicitTool.value && activeCaseKey.value))

const clinicalSourceReady = ref(isClinicalSourceModeInitialized())
let isUnmounted = false
if (!clinicalSourceReady.value) {
  void ensureClinicalSourceModeInitialized().finally(() => {
    if (!isUnmounted) clinicalSourceReady.value = true
  })
}

const toastMessage = ref('')
let toastTimer: ReturnType<typeof setTimeout> | null = null
function showToast(message: string) {
  toastMessage.value = message
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toastMessage.value = '' }, 2600)
}
function caseKeyOfPatient(p: WardCaseRef): string {
  return buildCaseRecordKey(p.institute_id, p.patient_id, p.visit_id) || `${p.institute_id}||${p.patient_id}||${p.visit_id}`
}

const demoWard = useClinicalDemoWardController({
  isWorkspaceActive,
  activeInstituteId: computed(() => activeIdentity.value.institute_id),
  returnToHub: () => returnToHub(),
  clearAllSourceCaches: () => clearAllSourceCaches(),
  clearHubCaches: () => hub.clearCaches(),
  clearCockpitSession: () => cockpitSession.clearCurrentSourceSession(),
  loadRosterAndTodos: () => {
    if (effectiveClinicalReady.value) loadRosterAndTodos()
  },
  onToast: showToast,
})

// 必须先完成临床数据源与演示模式状态核验，且未处于历史源 503 阻断态，才允许请求任何正式/演示患者数据
const effectiveClinicalReady = computed(
  () =>
    clinicalSourceReady.value &&
    demoWard.statusReady.value &&
    !demoWard.statusError.value &&
    !demoWard.sourceBlocked.value,
)

const hub = useWardAssistantHub({
  clinicalSourceReady: effectiveClinicalReady,
  isWorkspaceActive,
  caseKeyOf: caseKeyOfPatient,
  onToast: showToast,
  api: { fetchWardRoster, fetchWardTodos, markWardViewed, updateWardPatientState, createWardTodos, patchWardTodo, deleteWardTodo },
})
const {
  activeTopTab, activePatientTab, globalWindow, rosterSort, rosterFilter, rosterSearch,
  sourceRevision, loadedClinicalSourceId, rosterLoading, rosterError, rosterPatients, selectedRosterCaseKey, markingViewed,
  rosterMeta, todosLoading, todosError, todoSubmitting, todoItems, todoCounts,
  selectedRosterPatient, selectedPatientTodoTexts, lastViewedShort, kpiCards, bannerStatusClass,
  syncBannerMessage, loadRoster, loadTodos, loadRosterAndTodos, setGlobalWindow,
  handleMarkAllViewed, handleSelectRosterPatient, handleToggleRosterStar, handleSavePersonalMemo,
  handleCreateTodo, handleToggleTodoDone, handleDeferTodo, handleDeleteTodo, handleJumpToPatient,
} = hub

const TOP_TABS = [{ key: 'roster', label: '管床速览' }, { key: 'todo', label: '我的待办' }, { key: 'worklists', label: '工作清单' }] as const
const windowOptions = computed(() => [
  { key: 'since_last' as const, testId: 'wa-window-since-last', label: `自上次查看${lastViewedShort.value ? ` (${lastViewedShort.value})` : ''}` },
  { key: '24h' as const, testId: 'wa-window-24h', label: '近 24h' },
  { key: '48h' as const, testId: 'wa-window-48h', label: '近 48h' },
])

const rosterSignalStatus = computed(() => rosterMeta.signalStatus)
const rosterPaneBindings = computed(() => ({ patients: rosterPatients.value, selectedCaseKey: selectedRosterCaseKey.value, loading: rosterLoading.value, error: rosterError.value, signalStatus: rosterMeta.signalStatus, metricAvailability: rosterMeta.metricAvailability, truncated: rosterMeta.truncated, totalAuthorized: rosterMeta.totalAuthorized, cap: rosterMeta.cap, rosterCoverageStatus: rosterMeta.rosterCoverageStatus, rosterCoverageNotice: rosterMeta.rosterCoverageNotice }))
const patientWorkspaceBindings = computed(() => ({ patient: selectedRosterPatient.value, windowKind: globalWindow.value, signalStatus: rosterMeta.signalStatus, metricAvailability: rosterMeta.metricAvailability, verifiedPlanIds: cockpitSession.getVerifiedPlanIds(selectedRosterCaseKey.value), mdtFollowupItems: cockpitSession.getWardRoundHandoff(selectedRosterCaseKey.value), existingTodoTexts: selectedPatientTodoTexts.value, sourceRevision: sourceRevision.value }))
const todoBoardBindings = computed(() => ({ todos: todoItems.value, counts: todoCounts.value, patients: rosterPatients.value, loading: todosLoading.value, error: todosError.value, submitting: todoSubmitting.value, sourceRevision: sourceRevision.value, clinicalSourceId: loadedClinicalSourceId.value }))
const dischargePanelBindings = computed(() => ({ identity: activeIdentity.value, documents: patientDocuments.value, patientMeta: activePatientMeta.value, incomingSupplements: cockpitSession.getDischargeHandoff(activeCaseKey.value), strictAuthoritativeIdentity: true, autoBootstrap: true }))
const wardRoundPanelBindings = computed(() => ({ visitId: activeIdentity.value.visit_id, instituteId: activeIdentity.value.institute_id, patientId: activeIdentity.value.patient_id, verifiedPlanIds: cockpitSession.getVerifiedPlanIds(activeCaseKey.value), mdtFollowupItems: cockpitSession.getWardRoundHandoff(activeCaseKey.value), allowVerify: true, enableHandoff: true }))
const docWorkbenchBindings = computed(() => ({ providedDocuments: patientDocuments.value, visitId: drawerTargetIdentity.value.visit_id, instituteId: drawerTargetIdentity.value.institute_id, patientId: drawerTargetIdentity.value.patient_id, admissionTime: resolvedPatientMeta.value.admission || undefined, dischargeTime: resolvedPatientMeta.value.discharge || undefined, issues: [], feedbackAvailable: false, sourceView: 'current' as const, documentOnly: true, hidePanoramaToggle: true, fillAvailableHeight: true }))

function clearAllSourceCaches() {
  hub.clearCaches()
  clearDocumentsCache()
  docDrawerOpen.value = false
  drawerOverrideIdentity.value = null
  drawerOverrideName.value = ''
  inpatientRailRecords.value = []
  selectedRecordCache.value = null
  authorizedIdentityCache.value = null
  pendingMdtDiscussionPoints.value = []
  cockpitSession.clearCaseHandoffs()
}

function handleRosterHandoffToTool(patient: WardRosterPatient, tool: 'mdt' | 'discharge') {
  selectedRecordCache.value = {
    caseKey: caseKeyOfPatient(patient),
    record: { id: patient.visit_id, visitId: patient.visit_id, patientId: patient.patient_id, instituteId: patient.institute_id, name: patient.name, sex: patient.sex, age: Number(patient.age) || 0, department: patient.department, admissionDate: patient.admission_date || '', dischargeDate: '', hospitalizationStatus: 'inpatient', diagnosis: patient.diagnosis } as PatientRecord,
  }
  void router.push({ path: '/workstation-v5/ai-clinical-doc', query: { tool, institute_id: patient.institute_id, patient_id: patient.patient_id, visit_id: patient.visit_id } })
}
function handleRosterWardRoundSendToMdt(points: string[]) {
  const p = selectedRosterPatient.value
  if (!p || !points.length) return
  cockpitSession.stageMdtPoints(caseKeyOfPatient(p), points)
  forceOpenMdtSetupOnEntry.value = true
  handleRosterHandoffToTool(p, 'mdt')
}
function handleRosterWardRoundSendToDischarge(items: DischargeHandoffSupplement[]) {
  const p = selectedRosterPatient.value
  if (!p || !items.length) return
  cockpitSession.stageDischargeSupplements(caseKeyOfPatient(p), items)
  handleRosterHandoffToTool(p, 'discharge')
}

// 既有专项作业台逻辑（完全保留兼容）
const cockpitSession = useClinicalCockpitSession()
const pickerOpen = ref(false)
const pickerTargetTool = ref<ClinicalDocToolKey>('mdt')

function railRecordKey(rec: PatientRecord): string {
  return buildCaseRecordKey(rec.instituteId, rec.patientId, rec.visitId) || ''
}

const ws = useClinicalDocWorkspaceStore<
  PatientRecord,
  EditableMedicalRecordDocument,
  AuthorizedPatientIdentity,
  MdtVersion,
  MdtRegeneration
>({
  activeIdentity,
  activeCaseKey,
  activeTool,
  isWorkspaceActive,
  selectedRosterPatient,
  caseKeyOf: caseKeyOfPatient,
  recordKeyOf: railRecordKey,
  normalizeRecord,
  isStarred: (key) => cockpitSession.isStarred(key),
  clinicalSourceReady: effectiveClinicalReady,
  ensureClinicalSourceReady: ensureClinicalSourceModeInitialized,
  clinicalSourceForUrl: (url) => clinicalSourceForRequest(url),
  fetchWorkstationRaw: (url, params, cfg) => ApiService.getRaw(url, params, cfg),
  loadCurrentRecord: (visitId, ids, includeDocs) => loadCurrentMedicalRecord(visitId, ids, includeDocs) as never,
  listMdtVersions,
  isMdtPrepareError: (err): err is Error => err instanceof MdtPrepareError,
  clearCaseHandoffs: (key) => cockpitSession.clearCaseHandoffs(key),
  workstationListUrl: WORKSTATION_LIST_URL,
  workstationPageSize: WORKSTATION_LIST_PAGE_SIZE,
})

const {
  railOpen, railLoading, inpatientRailRecords, sortedRailRecords, pendingMdtDiscussionPoints,
  forceOpenMdtSetupOnEntry, selectedRecordCache, authorizedIdentityCache, patientDocuments,
  docsLoading, docsError, docDrawerOpen, drawerOverrideIdentity, drawerOverrideName,
  docWorkbenchRef, drawerTargetIdentity, drawerTargetCaseKey, mdtSetupOpen, mdtModalInstance,
  mdtRegeneration, activeMdtMaterialId, mdtVersions, mdtVersionsLoading, mdtVersionsError,
  mdtAutoOpenedForCase, ensureRailRecordsLoaded, hydratePatientHeaderIfNeeded, loadDocumentsForCase,
  openDocumentDrawer, clearDocumentsCache, loadMdtVersions, openMdtSetup, handleMdtSetupOpenChange, handleOpenMdtReview,
  resetPatientScopedState,
} = ws

const stopWorkspaceSourceListener = onClinicalSourceChange(() => {
  clearAllSourceCaches()
  if (!effectiveClinicalReady.value) return
  if (isWorkspaceActive.value) {
    if (railOpen.value) void ensureRailRecordsLoaded(true)
    if (activeCaseKey.value) {
      void hydratePatientHeaderIfNeeded(activeCaseKey.value)
      if (activeTool.value === 'discharge') void loadDocumentsForCase(activeIdentity.value)
      else if (activeTool.value === 'mdt') void loadMdtVersions()
    }
  } else {
    loadRosterAndTodos()
  }
})

// 兼容模式下同路径仅改变 ?source_id=...（如浏览器前进/后退或路由导航）时，必须同步来源并清空未提交草稿与旧缓存
watch(
  () => queryString('source_id'),
  (nextSource, prevSource) => {
    if (prevSource === undefined || nextSource === prevSource) return
    const notified = syncPageClinicalSourceFromUrl(nextSource || undefined)
    if (!notified) {
      clearAllSourceCaches()
      if (!effectiveClinicalReady.value) return
      if (isWorkspaceActive.value) {
        if (railOpen.value) void ensureRailRecordsLoaded(true)
      } else {
        loadRosterAndTodos()
      }
    }
  },
)

function handleRailSwitchPatient(record: PatientRecord) { pickerTargetTool.value = activeTool.value; handlePatientSelected(record) }
function handleWardRoundSendToMdt(points: string[]) {
  if (!activeCaseKey.value || !points.length) return
  cockpitSession.stageMdtPoints(activeCaseKey.value, points)
  pendingMdtDiscussionPoints.value = cockpitSession.consumeMdtPoints(activeCaseKey.value)
  if (activeTool.value === 'mdt') { openMdtSetup(); return }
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
  cockpitSession.stageWardRoundFollowups(activeCaseKey.value, points.map((text) => ({ id: stableHandoffId('mdt-wr', text), text, sourceLabel: 'MDT 讨论方案' })))
  switchActiveTool('ward-round')
}
function handleMdtCarryToDischarge(points: string[]) {
  if (!activeCaseKey.value || !points.length) return
  cockpitSession.stageDischargeSupplements(activeCaseKey.value, points.map((text) => ({ id: stableHandoffId('mdt-disch', text), text, category: 'pending_intent', sourceLabel: 'MDT 讨论方案' })))
  switchActiveTool('discharge')
}
function toggleInpatientRail() {
  if (!effectiveClinicalReady.value) return
  railOpen.value = !railOpen.value
}
watch(railOpen, (open) => { if (open && effectiveClinicalReady.value) void ensureRailRecordsLoaded() })

const pickerToolMeta = computed(() => CLINICAL_DOC_TOOLS.find((t) => t.key === pickerTargetTool.value) ?? CLINICAL_DOC_TOOLS[0])
const activeRecord = computed<PatientRecord | null>(() => (activeCaseKey.value && selectedRecordCache.value?.caseKey === activeCaseKey.value ? selectedRecordCache.value.record : null))
const activeAuthorizedIdentity = computed<AuthorizedPatientIdentity | null>(() => (activeCaseKey.value && authorizedIdentityCache.value?.caseKey === activeCaseKey.value ? authorizedIdentityCache.value.identity : null))
const resolvedPatientMeta = computed(() => {
  const auth = activeAuthorizedIdentity.value
  const rec = activeRecord.value
  const rawAge = auth?.age || (rec?.age ? String(rec.age) : '')
  return {
    name: auth?.name || rec?.name || '',
    sex: auth?.sex || rec?.sex || '',
    age: rawAge && /^\d+(?:\.\d+)?$/.test(rawAge) ? `${rawAge}岁` : rawAge,
    department: auth?.department || rec?.department || '',
    admission: auth?.admission || rec?.admissionDate || '',
    discharge: auth?.discharge || rec?.dischargeDate || '',
    hospitalizationStatus: auth?.hospitalization_status || rec?.hospitalizationStatus || (auth?.discharge || rec?.dischargeDate ? 'discharged' : ''),
  }
})
const activePatientMeta = computed(() => {
  const m = resolvedPatientMeta.value
  return { name: m.name || undefined, sex: m.sex || undefined, age: m.age || undefined, visitId: activeIdentity.value.visit_id || undefined, department: m.department || undefined, admission: m.admission || undefined, discharge: m.discharge || undefined }
})
const patientDisplayName = computed(() => resolvedPatientMeta.value.name || '当前住院患者')
const patientAvatar = computed(() => (resolvedPatientMeta.value.name || '患').slice(0, 1))
const patientSummaryLine = computed(() => [resolvedPatientMeta.value.sex, resolvedPatientMeta.value.age, resolvedPatientMeta.value.department, activeIdentity.value.visit_id ? `住院号 ${activeIdentity.value.visit_id}` : ''].filter(Boolean).join(' · '))
const patientDatesLine = computed(() => {
  const a = formatIsoShortDate(resolvedPatientMeta.value.admission)
  const d = formatIsoShortDate(resolvedPatientMeta.value.discharge)
  return a && d ? `入 ${a} · 出 ${d}` : a ? `入院 ${a}` : ''
})
const patientStatusLabel = computed(() => (resolvedPatientMeta.value.hospitalizationStatus === 'inpatient' ? '在院' : resolvedPatientMeta.value.hospitalizationStatus === 'discharged' ? '已出院' : ''))
const patientStatusClass = computed(() => (resolvedPatientMeta.value.hospitalizationStatus === 'inpatient' ? 'mq-status--info' : 'mq-status--success'))
const drawerPatientTitle = computed(() => `${isWorkspaceActive.value ? patientDisplayName.value : drawerOverrideName.value || selectedRosterPatient.value?.name || '当前住院患者'}（住院号 ${drawerTargetIdentity.value.visit_id || '—'}）`)

function openPickerForTool(tool: ClinicalDocToolKey) {
  if (!effectiveClinicalReady.value) return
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
  void router.push({ path: '/workstation-v5/ai-clinical-doc', query: { tool, ...activeIdentity.value } })
}
function handlePatientSelected(record: PatientRecord) {
  const nextCaseKey = buildCaseRecordKey(record.instituteId, record.patientId, record.visitId)
  if (!nextCaseKey) return
  const targetTool = pickerTargetTool.value
  pickerOpen.value = false
  selectedRecordCache.value = { caseKey: nextCaseKey, record }
  if (nextCaseKey === activeCaseKey.value && targetTool === 'mdt' && activeTool.value === 'mdt') { openMdtSetup(); return }
  void router.push({ path: '/workstation-v5/ai-clinical-doc', query: { tool: targetTool, institute_id: record.instituteId?.trim() || '', patient_id: record.patientId?.trim() || '', visit_id: record.visitId?.trim() || '' } })
}
function handleDischargeIdentityState(payload: PanelIdentityStatePayload) {
  if (payload.caseKey === activeCaseKey.value && payload.status === 'ready' && payload.identity && payload.identity.institute_id === activeIdentity.value.institute_id && payload.identity.patient_id === activeIdentity.value.patient_id && payload.identity.visit_id === activeIdentity.value.visit_id) {
    authorizedIdentityCache.value = { caseKey: activeCaseKey.value, identity: payload.identity }
  }
}
function handleOpenDocument(payload: PanoramaOpenDocumentPayload) { void openDocumentDrawer(payload) }
function handleRosterOpenRawDocs(patient: WardRosterPatient) {
  drawerOverrideIdentity.value = { institute_id: patient.institute_id, patient_id: patient.patient_id, visit_id: patient.visit_id }
  drawerOverrideName.value = patient.name
  patientDocuments.value = []
  void openDocumentDrawer()
}
function handleRosterOpenDocument(payload: PanoramaOpenDocumentPayload) {
  const p = selectedRosterPatient.value
  if (!p) return
  drawerOverrideIdentity.value = { institute_id: p.institute_id, patient_id: p.patient_id, visit_id: p.visit_id }
  drawerOverrideName.value = p.name
  patientDocuments.value = []
  void openDocumentDrawer(payload)
}
function handleMdtReviewBack() { activeMdtMaterialId.value = ''; void loadMdtVersions() }
function handleMdtRegenerate(draft: MdtDraft, hintId: string) { openMdtSetup({ materialId: draft.material_id, revision: draft.revision, hintId }) }

watch(
  activeCaseKey,
  (nextCaseKey) => {
    resetPatientScopedState(nextCaseKey)
    if (!nextCaseKey || !hasExplicitTool.value || !effectiveClinicalReady.value) return
    void hydratePatientHeaderIfNeeded(nextCaseKey)
    if (activeTool.value === 'discharge') void loadDocumentsForCase(activeIdentity.value)
    else if (activeTool.value === 'mdt') {
      const staged = cockpitSession.consumeMdtPoints(nextCaseKey)
      if (staged.length) pendingMdtDiscussionPoints.value = staged
      void loadMdtVersions()
      mdtAutoOpenedForCase.value = nextCaseKey
      openMdtSetup()
    }
  },
  { immediate: true },
)

watch(
  effectiveClinicalReady,
  (ready) => {
    if (!ready) return
    if (!isWorkspaceActive.value) { loadRosterAndTodos(); return }
    if (railOpen.value) void ensureRailRecordsLoaded(true)
    if (activeCaseKey.value) {
      void hydratePatientHeaderIfNeeded(activeCaseKey.value)
      if (activeTool.value === 'discharge') void loadDocumentsForCase(activeIdentity.value)
      else if (activeTool.value === 'mdt') {
        void loadMdtVersions()
        if (mdtAutoOpenedForCase.value !== activeCaseKey.value && !activeMdtMaterialId.value) { mdtAutoOpenedForCase.value = activeCaseKey.value; openMdtSetup() }
      }
    }
  },
)

watch(
  isWorkspaceActive,
  (workspaceActive) => {
    if (!workspaceActive && effectiveClinicalReady.value) loadRosterAndTodos()
  },
  { immediate: true },
)

watch(activeTool, (nextTool) => {
  if (!activeCaseKey.value || !hasExplicitTool.value || !effectiveClinicalReady.value) return
  if (nextTool === 'discharge' && !patientDocuments.value.length && !docsLoading.value) void loadDocumentsForCase(activeIdentity.value)
  if (nextTool === 'mdt') {
    void loadMdtVersions()
    if (forceOpenMdtSetupOnEntry.value || (mdtAutoOpenedForCase.value !== activeCaseKey.value && !activeMdtMaterialId.value)) {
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
  demoWard.dispose()
  stopWorkspaceSourceListener()
  ws.dispose()
  hub.dispose()
  if (toastTimer) clearTimeout(toastTimer)
})
</script>

<style scoped src="./styles/ai-clinical-doc.css"></style>
<style scoped src="./styles/ward-assistant.css"></style>
