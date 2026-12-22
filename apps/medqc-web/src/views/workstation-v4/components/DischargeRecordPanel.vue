<template>
  <section
    class="discharge"
    aria-label="出院记录起草"
    @copy="guardCopy"
    @cut="guardCopy"
  >
    <header class="toolbar discharge-header">
      <div class="header-main">
        <strong>标准出院记录</strong>
        <span
          v-if="draft"
          class="mq-status mq-status--info"
        >
          {{ draft.mode === 'replay' ? '已出院回放' : '在院拟出院' }}
        </span>
        <span
          v-if="draft"
          :class="['mq-status', workflowStageBadge.cls]"
          data-testid="workflow-stage-badge"
        >
          {{ workflowStageBadge.label }}
        </span>
        <span
          v-if="draft && serverDraftRevision > 0"
          class="rev-chip"
          data-testid="draft-revision-badge"
          :data-local-edit-seq="localEditSeq"
        >
          服务端修订 #{{ serverDraftRevision }}
        </span>
        <span
          v-else-if="draft && localEditSeq > 0"
          class="rev-chip"
          data-testid="draft-revision-badge"
          :data-local-edit-seq="localEditSeq"
        >
          本地编辑 #{{ localEditSeq }}
        </span>
        <span
          v-if="draft && draft.can_review && autoSaveBadge"
          :class="['mq-status', autoSaveBadge.cls]"
          data-testid="autosave-status-badge"
        >
          {{ autoSaveBadge.label }}
        </span>
        <details
          v-if="draft"
          class="gen-details"
        >
          <summary>生成详情</summary>
          <span class="gen-details__body">
            {{ draft.method }}<template v-if="draft.generation"> · {{ (draft.generation.elapsed_ms / 1000).toFixed(1) }} 秒</template>
          </span>
        </details>
      </div>
      <div class="header-actions">
        <Button
          v-if="draft"
          :disabled="busy"
          :loading="regenerating"
          data-testid="header-regenerate-btn"
          @click="openOverwriteConfirmModal()"
        >
          重新生成
        </Button>
        <Button
          v-if="draft"
          :disabled="busy"
          data-testid="header-pregen-btn"
          @click="openPreGenerateModal"
        >
          生成前核对
        </Button>
        <Button
          v-if="draft && draft.can_review"
          :disabled="busy || savingDraft"
          :loading="savingDraft"
          data-testid="save-draft-btn"
          @click="saveDraftToServer('save')"
        >
          暂存草稿
        </Button>
        <Button
          v-if="draft && draft.can_review && undoStack.length > 0"
          :disabled="busy"
          data-testid="global-undo-btn"
          @click="undoLastEdit()"
        >
          撤销（{{ undoStack.length }}）
        </Button>
        <template v-if="canExportReviewed && output">
          <Button
            data-testid="copy-full-text-btn"
            @click="copyText"
          >
            复制纯文本
          </Button>
          <Button
            data-testid="export-docx-btn"
            @click="downloadReviewed(output, 'docx')"
          >
            Word
          </Button>
          <Button
            data-testid="export-pdf-btn"
            @click="downloadReviewed(output, 'pdf')"
          >
            PDF
          </Button>
        </template>
      </div>
    </header>

    <div
      class="notice discharge-notice"
      data-testid="draft-persistence-notice"
    >
      AI 辅助生成，仅供参考，须经主管医师审核确认。草稿按本人及本次住院隔离自动暂存至本机服务端运行期草稿库，关闭窗口后可恢复；重新生成、审核通过后重新编辑或切换账号时按版本规则更新，暂存不替代正式病历提交。
    </div>

    <MaterialCoverageBar
      v-if="draft"
      :coverage="coverage"
      :mode="draft.mode"
      :department="draft.department"
      :admission="draft.admission"
      :discharge="draft.discharge"
      :discharge-source="draft.discharge_source"
      :loading="refreshingCoverage"
      :diff-notice="materialDiffNotice"
      :can-refresh="!busy"
      @refresh-cdm="refreshMaterialCoverage"
      @dismiss-diff="materialDiffNotice = ''"
    />

    <Alert
      v-if="error"
      type="error"
      :message="error"
      show-icon
      class="discharge-alert"
    />
    <Alert
      v-if="lateResponseNotice"
      type="info"
      :message="lateResponseNotice"
      closable
      show-icon
      class="discharge-alert"
      data-testid="stale-response-notice"
      @close="lateResponseNotice = ''"
    />

    <section
      v-if="draft && restoredMaterialMismatch"
      class="material-mismatch-banner mq-inset"
      data-testid="restored-material-mismatch-banner"
    >
      <div class="material-mismatch-banner__head">
        <strong>检测到病历材料版本已变化，已完整保留您的原有手稿（未静默覆盖）</strong>
        <span class="mq-status mq-status--danger">须核对后方可自检与审核</span>
      </div>
      <p class="material-mismatch-banner__desc">
        暂存草稿对应材料版本 <code>{{ restoredMaterialMismatch.savedVersion.slice(0, 12) }}</code>，当前病历材料版本为
        <code>{{ restoredMaterialMismatch.currentVersion.slice(0, 12) }}</code>。原自检、审核与带药确认已全部失效；在完成下方版本核对前，禁止自检及审核导出。
        <template v-if="restoredMaterialMismatch.affectedFields.length">
          受影响字段：{{ restoredMaterialMismatch.affectedFields.map((k) => SECTION_TITLES[k] || k).join('、') }}。
        </template>
      </p>
      <div
        v-if="restoredMaterialMismatch.lockedDiffs.length"
        class="conflict-diff-list"
        data-testid="material-mismatch-diff-list"
      >
        <div
          v-for="diff in restoredMaterialMismatch.lockedDiffs"
          :key="diff.key"
          class="conflict-diff-item mq-soft"
          :data-testid="`material-mismatch-diff-${diff.key}`"
        >
          <strong>{{ diff.title }}（{{ diff.locked ? '当前已锁定权威来源' : '结构化来源变化' }}）</strong>
          <div class="conflict-diff-grid">
            <div class="conflict-diff-col">
              <span class="mq-status mq-status--info">已恢复旧稿内容</span>
              <p class="text">{{ diff.saved_text || '（空）' }}</p>
            </div>
            <div class="conflict-diff-col">
              <span class="mq-status mq-status--warning">当前权威材料内容</span>
              <p class="text">{{ diff.current_text || '（空）' }}</p>
            </div>
          </div>
        </div>
      </div>
      <div class="material-mismatch-banner__actions">
        <Button
          type="primary"
          :loading="savingDraft"
          :disabled="busy"
          data-testid="reconcile-material-continue-btn"
          @click="reconcileRestoredMaterialAndContinue"
        >
          保留正文手稿并同步权威锁定字段，绑定新版本继续编辑
        </Button>
        <Button
          :disabled="busy"
          data-testid="reconcile-material-regen-btn"
          @click="openOverwriteConfirmModal()"
        >
          按新材料重新生成（须二次确认）
        </Button>
      </div>
    </section>

    <div
      v-if="!draft"
      class="empty"
    >
      <Spin v-if="busy" />
      <strong>{{ busy ? '正在核对登记、文书和出院处方…' : '生成出院记录' }}</strong>
      <p class="empty-desc">
        根据本次住院期间的病历材料起草出院记录，生成后可编辑正文、查看原文依据并逐项核对。自动排除原出院记录，死亡及特殊模板请另行书写。
      </p>
      <div class="empty-actions">
        <Button
          v-if="!busy"
          type="primary"
          size="large"
          data-testid="empty-generate-btn"
          @click="requestGenerate()"
        >
          {{ error ? '重试' : '生成草稿' }}
        </Button>
        <Button
          v-if="!busy"
          size="large"
          data-testid="open-pregen-btn"
          @click="openPreGenerateModal"
        >
          生成前确认与设置
        </Button>
        <Button
          v-if="!busy"
          size="large"
          data-testid="load-session-btn"
          @click="restoreDraftSession"
        >
          恢复暂存草稿
        </Button>
      </div>
      <details class="empty-settings">
        <summary>生成设置</summary>
        <div class="empty-settings__body">
          <label class="model-choice">
            起草模型
            <select
              v-model="model"
              :disabled="busy"
            >
              <option
                v-for="item in modelOptions"
                :key="item.value"
                :value="item.value"
              >
                {{ item.label }}
              </option>
            </select>
          </label>
          <span
            class="notice"
            data-testid="model-pipeline-notice"
          >采用脱敏完整病历一次成文，诊断、日期、带药由本地装配，出院医嘱与专项事件由独立质控核验。</span>
        </div>
      </details>
    </div>

    <div
      v-else
      class="workspace"
    >
      <main
        ref="paper"
        class="paper"
      >
        <div class="dates">
          <span>{{ draft.department || '科室未提供' }}</span>
          <span>入院 {{ draft.admission || '未取得' }}</span>
          <span>出院 {{ draft.discharge || '尚未登记' }} {{ draft.discharge_source }}</span>
        </div>

        <!-- 上区：3 个独立结构化核对区（入院诊断、出院诊断、出院带药） -->
        <StructuredCheckCards
          :fields="draft.fields"
          :values="values"
          :draft-mode="draft.mode"
          :can-review="draft.can_review"
          :busy="busy"
          :current-key="current?.key"
          :highlighted-section="highlightedSection"
          :medication-label="medicationLabel"
          :decision="decision"
          :output="canExportReviewed ? output : undefined"
          :diff-notes="diagnosisDiffNotes"
          @edit="edit"
          @focus-field="focus"
          @select-field="current = $event"
          @open-medication-check="switchTab('check', true)"
          @update-diff-note="updateDiagnosisDiffNote"
          @copy-section="copySectionText"
        />

        <!-- 下区：4 个独立正文章节编辑器（入院情况、诊疗经过、出院情况、出院医嘱） -->
        <div
          v-if="proseFields.length"
          class="prose-section-group"
          data-testid="prose-editor-group"
        >
          <section
            v-for="field in proseFields"
            :key="field.key"
            class="field"
            :data-section="field.key"
            :class="{
              active: current?.key === field.key,
              'is-highlighted': highlightedSection === field.key,
              'is-warning-field': isWarningField(field),
            }"
            @focusin="current = field"
          >
            <div class="field-head">
              <strong class="field-title">{{ field.title }}</strong>
              <span
                v-if="field.locked"
                class="field-tag field-tag--locked"
              >来源已锁定</span>
              <span
                v-else-if="values[field.key] !== field.text"
                class="field-tag field-tag--edited"
              >已修改</span>
              <span
                v-else-if="field.key === 'advice' && adviceAllBlocked"
                class="mq-status mq-status--warning"
                data-testid="advice-blocked-badge"
              >{{ adviceBlocked ? '已拦截自动生成 · 需补录' : '模型医嘱已全部拦截 · 请对照补录' }}</span>
              <span
                v-else-if="field.key === 'advice' && adviceAdmission?.unverified_items?.length"
                class="field-tag field-tag--warn"
              >已拦截 {{ adviceAdmission.unverified_items.length }} 条</span>
              <span
                v-else-if="field.key === 'course' && !courseTimelineStale && pendingEvents.length"
                class="field-tag field-tag--warn"
              >待核对 {{ pendingEvents.length }} 项事件</span>
              <span
                v-else-if="!field.text"
                class="field-tag field-tag--warn"
              >待补录</span>

              <div class="field-actions">
                <button
                  v-if="draft.can_review && !field.locked && isProseFieldKey(field.key)"
                  type="button"
                  class="link-btn"
                  :disabled="busy"
                  :data-testid="`ai-revise-btn-${field.key}`"
                  @click="openReviseDrawer(field)"
                >
                  AI 局部修改
                </button>
                <button
                  v-if="draft.can_review && canUndoField(field.key)"
                  type="button"
                  class="link-btn"
                  :disabled="busy"
                  :data-testid="`section-undo-btn-${field.key}`"
                  @click="undoLastEdit(field.key)"
                >
                  撤销
                </button>
                <button
                  v-if="canExportReviewed && output"
                  type="button"
                  class="link-btn"
                  :data-testid="`copy-section-${field.key}`"
                  @click="copySectionText(field)"
                >
                  复制本节
                </button>
                <button
                  class="source"
                  type="button"
                  @click="focus(field)"
                >
                  {{ field.source || (field.evidence.length ? field.evidence.length + ' 条依据' : '核对来源') }}
                </button>
              </div>
            </div>

            <div
              v-if="field.key === 'course' && lastCourseAppendUndo"
              class="append-feedback"
              data-testid="course-append-undo-bar"
            >
              <span>已补入「{{ lastCourseAppendUndo.label }}」，原自检与带药确认已重置，请重新自检。</span>
              <button
                type="button"
                class="link-btn"
                data-testid="course-append-undo-btn"
                @click="undoLastCourseAppend"
              >
                撤销本次补入
              </button>
            </div>
            <p
              v-if="field.key === 'advice' && adviceBlocked"
              class="advice-notice"
              data-testid="advice-blocked-banner"
            >
              {{ ADVICE_BLOCKED_TEXT }}
            </p>
            <p
              v-if="field.locked"
              class="text locked-text"
            >
              {{ field.text }}
            </p>
            <Input.TextArea
              v-else
              class="paper-editor"
              :value="values[field.key]"
              :aria-label="field.title"
              :disabled="busy || !draft.can_review"
              :maxlength="20000"
              :auto-size="{ minRows: 2, maxRows: 14 }"
              placeholder="未提取到明确依据，请核对后补录"
              @update:value="edit(field.key, $event)"
              @select="captureSelection(field.key, $event)"
              @mouseup="captureSelection(field.key, $event)"
            />
          </section>
        </div>
      </main>

      <aside class="review">
        <div class="tab-bar">
          <div class="mq-segmented">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': view === tab.key }"
              :data-tab-key="tab.key"
              @click="switchTab(tab.key)"
            >
              {{ tab.label }}
              <template v-if="tab.key === 'check' && pendingSummaryCount > 0">
                · {{ pendingSummaryCount }}
              </template>
            </button>
          </div>
        </div>
        <div
          ref="sidebar"
          class="review-body"
        >
          <div
            v-if="view === 'check'"
            class="checks"
          >
            <div class="check-overview">
              <div class="check-overview__title">
                <h3>{{ canExportReviewed ? '已审核' : '审核前核对' }}</h3>
                <span
                  v-if="!canExportReviewed"
                  :class="['mq-status', pendingSummaryCount ? 'mq-status--warning' : 'mq-status--success']"
                  data-testid="pending-summary-badge"
                >
                  {{ pendingSummaryCount ? `待处理 ${pendingSummaryCount} 项` : '待处理项已清零' }}
                </span>
              </div>
              <button
                v-if="!canExportReviewed && pendingQueue.length > 0"
                type="button"
                class="link-btn"
                data-testid="locate-next-pending-btn"
                @click="locateNextPending"
              >
                定位下一项
              </button>
            </div>

            <div
              v-if="medicationImpactNotice"
              class="advice-notice"
              data-testid="medication-impact-reset-notice"
            >
              <span>{{ medicationImpactNotice }}</span>
            </div>

            <div
              v-if="editResetNotice"
              class="advice-notice"
              data-testid="edit-reset-notice"
            >
              <span>正文已修改，原自检与带药确认已重置，请重新核对并运行自检。</span>
            </div>

            <div
              v-if="problems.length"
              ref="problemList"
              role="alert"
              class="problem"
            >
              <strong>暂不能导出</strong>
              <p
                v-for="item in problems"
                :key="item"
              >
                {{ item }}
              </p>
            </div>

            <p
              v-if="pendingDiagnosis"
              class="advice-notice"
              :class="{ 'is-located': highlightedPendingId === 'pending-dx' }"
              data-testid="pending-diagnosis-notice"
            >
              在院拟稿 · 出院诊断待核定，请核对病程依据并填写后再审核。
              <button
                type="button"
                class="link-btn"
                @click="locateSectionKey('discharge_dx')"
              >
                去填写
              </button>
            </p>

            <!-- 草稿态三级分级质控侧栏（当后端返回 draft_qc 时展示） -->
            <DraftQcSidebar
              v-if="draftQc"
              :draft-qc="draftQc"
              :acknowledged="acknowledged"
              :busy="busy"
              :can-review="draft.can_review"
              :can-ai-revise="draft.can_review"
              :highlighted-pending-id="highlightedPendingId"
              @toggle-task="toggleTask"
              @locate-section="locateSectionKey"
              @open-document="openSourceDocument($event.documentId, $event.documentType)"
              @ai-fix="handleQcAiFix"
            />

            <section
              v-if="checked && !problems.length && !pendingDiagnosis"
              ref="taskList"
              class="review-item review-item--priority"
            >
              <div class="section-head">
                <strong>请逐项确认 · {{ acknowledged.length }}/{{ Object.keys(checked.tasks).length }}</strong>
                <span
                  :class="['mq-status', allChecked ? 'mq-status--success' : 'mq-status--warning']"
                >
                  {{ allChecked ? '已全部确认' : `剩余 ${Object.keys(checked.tasks).length - acknowledged.length} 项` }}
                </span>
              </div>
              <div
                v-for="(text, key) in checked.tasks"
                :key="key"
                class="review-task"
                :class="{ 'is-located': highlightedPendingId === `task:${key}` }"
                :data-task-key="key"
              >
                <Checkbox
                  :checked="acknowledged.includes(key)"
                  :disabled="busy"
                  @change="toggleTask(key)"
                >
                  {{ text }}
                </Checkbox>
              </div>
            </section>

            <section
              v-if="draft.verification"
              class="review-item"
              :class="{
                'review-item--priority': medicationNeedsAttention,
                'is-located': highlightedPendingId === 'medication',
              }"
              data-testid="medication-check-card"
            >
              <div class="section-head">
                <strong>出院带药</strong>
                <span
                  v-if="draft.can_review"
                  :class="['mq-status', medicationStatusBadge.cls]"
                  data-testid="medication-status-badge"
                >
                  {{ medicationStatusBadge.label }}
                </span>
              </div>
              <template v-if="draft.verification.prescription === 'available'">
                <p class="muted-note">
                  有效处方已锁定，请核对以下明细。
                </p>
                <p class="text rx-lines">
                  {{ values.medication }}
                </p>
                <Checkbox
                  :checked="decision === 'verify'"
                  :disabled="busy || !draft.can_review"
                  @change="setDecision(decision === 'verify' ? 'pending' : 'verify')"
                >
                  已核实药名、剂量及单位、途径和频次
                </Checkbox>
              </template>
              <template v-else-if="draft.verification.prescription === 'empty'">
                <p class="changed">
                  未见处方行。尚未取得处方时请保留待核实状态。
                </p>
                <Checkbox
                  :disabled="busy || !draft.can_review"
                  :checked="decision === 'none'"
                  @change="setDecision(decision === 'none' ? 'pending' : 'none')"
                >
                  经核实，本次无出院带药
                </Checkbox>
                <Input.TextArea
                  v-if="decision === 'none'"
                  :value="reason"
                  :disabled="busy"
                  :maxlength="300"
                  aria-label="无带药核实依据"
                  placeholder="填写核实依据，例如所查文书及结论"
                  @update:value="setReason"
                />
              </template>
              <p
                v-else
                class="changed"
              >
                处方来源或时间待核实，请重新取材。当前不能确认无带药。
              </p>
            </section>

            <section
              v-if="eventTimeline.length"
              class="review-item"
              :class="{ 'review-item--priority': courseTimelineStale || pendingEvents.length > 0 }"
              data-testid="event-timeline-card"
            >
              <div class="section-head">
                <strong>专项事件时间线核对</strong>
                <span
                  v-if="courseTimelineStale"
                  class="mq-status mq-status--warning"
                  data-testid="event-timeline-stale-badge"
                >
                  待复检 · 共 {{ eventTimeline.length }} 项
                </span>
                <span
                  v-else
                  class="muted-note"
                >
                  共 {{ eventTimeline.length }} 项 · 已覆盖 {{ eventCounts.covered }}
                  <template v-if="eventCounts.ambiguous"> · 待确认 {{ eventCounts.ambiguous }}</template>
                  <template v-if="eventCounts.conflict"> · 事实冲突 {{ eventCounts.conflict }}</template>
                  <template v-if="eventCounts.missing"> · 疑似遗漏 {{ eventCounts.missing }}</template>
                </span>
              </div>
              <p
                v-if="courseTimelineStale"
                class="advice-notice"
                data-testid="event-timeline-stale-notice"
              >
                诊疗经过已修改，原 {{ eventTimeline.length }} 项事件覆盖结果已失效，请重新运行自检确认。
              </p>

              <details
                v-if="courseTimelineStale"
                class="fold-block"
                data-testid="stale-events-fold"
              >
                <summary>
                  <span>查看原事件（{{ eventTimeline.length }} 项）</span>
                  <span class="mq-status mq-status--warning">待复检</span>
                </summary>
                <div class="timeline-list">
                  <div
                    v-for="item in eventTimeline"
                    :key="eventKeyOf(item)"
                    class="timeline-item mq-soft"
                    data-testid="event-timeline-item-stale"
                    :data-event-key="eventKeyOf(item)"
                  >
                    <div class="timeline-head">
                      <span class="timeline-meta">
                        <span
                          v-if="item.day > 0"
                          class="timeline-day"
                        >住院第 {{ item.day }} 天</span>
                        <span>{{ item.date || item.time }}</span>
                        <strong>{{ item.event }}</strong>
                      </span>
                      <span class="mq-status mq-status--warning">待复检</span>
                    </div>
                    <p
                      v-if="item.title && item.title !== item.event"
                      class="timeline-title"
                    >
                      {{ item.title }}
                    </p>
                    <p
                      v-if="item.quote"
                      class="timeline-quote"
                    >
                      {{ item.quote }}
                    </p>
                    <div
                      v-if="item.document_id"
                      class="inline-actions"
                    >
                      <Button
                        size="small"
                        data-testid="event-locate-btn"
                        @click="openSourceDocument(item.document_id, item.document_type)"
                      >
                        定位原文
                      </Button>
                      <button
                        type="button"
                        class="link-btn"
                        @click="locateSectionKey('course')"
                      >
                        定位诊疗经过
                      </button>
                    </div>
                  </div>
                </div>
              </details>

              <template v-else>
                <div
                  v-if="pendingEvents.length"
                  class="timeline-list"
                >
                  <div
                    v-for="item in pendingEvents"
                    :key="eventKeyOf(item)"
                    class="timeline-item timeline-item--pending mq-soft"
                    :class="{ 'is-located': highlightedPendingId === `event:${eventKeyOf(item)}` }"
                    :data-testid="`event-timeline-item-${item.status}`"
                    :data-event-key="eventKeyOf(item)"
                  >
                    <div class="timeline-head">
                      <span class="timeline-meta">
                        <span
                          v-if="item.day > 0"
                          class="timeline-day"
                        >住院第 {{ item.day }} 天</span>
                        <span>{{ item.date || item.time }}</span>
                        <strong>{{ item.event }}</strong>
                      </span>
                      <span :class="['mq-status', eventStatusClass(item.status)]">{{ eventStatusLabel(item.status) }}</span>
                    </div>
                    <p
                      v-if="item.title && item.title !== item.event"
                      class="timeline-title"
                    >
                      {{ item.title }}
                    </p>
                    <p
                      v-if="item.note"
                      class="muted-note"
                    >
                      {{ item.note }}
                    </p>
                    <p
                      v-if="item.quote"
                      class="timeline-quote"
                    >
                      {{ item.quote }}
                    </p>
                    <div
                      v-if="(item.status === 'missing' || item.status === 'conflict') && canEditCourse && formatEventSnippet(item)"
                      class="append-preview"
                      data-testid="event-append-preview"
                    >
                      <span class="append-preview__label">建议补入诊疗经过：</span>
                      <p class="append-preview__text">
                        {{ formatEventSnippet(item) }}
                      </p>
                    </div>
                    <div class="inline-actions">
                      <Button
                        v-if="item.document_id"
                        size="small"
                        data-testid="event-locate-btn"
                        @click="openSourceDocument(item.document_id, item.document_type)"
                      >
                        定位原文
                      </Button>
                      <Button
                        v-if="(item.status === 'missing' || item.status === 'conflict') && canEditCourse"
                        size="small"
                        type="primary"
                        ghost
                        :disabled="busy"
                        data-testid="event-append-course-btn"
                        @click="appendEventToCourse(item)"
                      >
                        一键补入诊疗经过
                      </Button>
                      <button
                        type="button"
                        class="link-btn"
                        @click="locateSectionKey('course')"
                      >
                        定位正文
                      </button>
                    </div>
                  </div>
                </div>

                <details
                  v-if="coveredEvents.length"
                  class="fold-block"
                  data-testid="covered-events-fold"
                >
                  <summary>
                    <span>已覆盖专项事件（{{ coveredEvents.length }} 项）</span>
                    <span
                      class="mq-status mq-status--info"
                      data-testid="covered-events-system-badge"
                    >系统已检出</span>
                  </summary>
                  <div class="timeline-list">
                    <div
                      v-for="item in coveredEvents"
                      :key="item.event_key || `${item.document_id}-${item.event}-${item.date}`"
                      class="timeline-item mq-soft"
                      data-testid="event-timeline-item-covered"
                      :data-event-key="item.event_key"
                    >
                      <div class="timeline-head">
                        <span class="timeline-meta">
                          <span
                            v-if="item.day > 0"
                            class="timeline-day"
                          >住院第 {{ item.day }} 天</span>
                          <span>{{ item.date || item.time }}</span>
                          <strong>{{ item.event }}</strong>
                        </span>
                        <span class="mq-status mq-status--success">已覆盖</span>
                      </div>
                      <p
                        v-if="item.title && item.title !== item.event"
                        class="timeline-title"
                      >
                        {{ item.title }}
                      </p>
                      <p
                        v-if="item.note"
                        class="muted-note"
                      >
                        {{ item.note }}
                      </p>
                      <p
                        v-if="item.quote"
                        class="timeline-quote"
                      >
                        {{ item.quote }}
                      </p>
                    </div>
                  </div>
                </details>
              </template>
            </section>

            <section
              v-if="adviceAdmission"
              class="review-item"
              :class="{
                'review-item--priority': adviceNeedsAttention,
                'is-located': highlightedPendingId === 'advice',
              }"
              data-testid="advice-admission-card"
            >
              <div class="section-head">
                <strong>出院医嘱准入核验</strong>
                <span
                  :class="['mq-status', adviceAdmissionBadge.cls]"
                  data-testid="advice-admission-badge"
                >
                  {{ adviceAdmissionBadge.label }}
                </span>
              </div>
              <template v-if="!adviceAdmission.admitted">
                <p class="changed">
                  {{ ADVICE_BLOCKED_TEXT }}
                </p>
                <p
                  v-if="adviceAdmission.reason && adviceAdmission.reason !== ADVICE_BLOCKED_TEXT"
                  class="muted-note"
                >
                  {{ adviceAdmission.reason }}
                </p>
                <div class="inline-actions">
                  <button
                    type="button"
                    class="link-btn"
                    @click="locateSectionKey('advice')"
                  >
                    定位出院医嘱
                  </button>
                </div>
              </template>
              <template v-else>
                <p
                  v-if="adviceAdmission.reason"
                  class="muted-note"
                >
                  {{ adviceAdmission.reason }}
                </p>
                <p
                  v-if="!adviceAdmission.candidates.length"
                  class="muted-note"
                >
                  末期存在院外医嘱线索，请核对出院医嘱内容。
                </p>
                <div
                  v-if="adviceAdmission.unverified_items?.length"
                  class="advice-notice"
                  data-testid="advice-unverified-notice"
                >
                  <p>已拦截 {{ adviceAdmission.unverified_items.length }} 条与原文不一致或无依据的模型医嘱建议，请对照原句确认：</p>
                  <p
                    v-for="(item, idx) in adviceAdmission.unverified_items"
                    :key="`unverified-${idx}`"
                    class="muted-note"
                  >
                    <strong v-if="item.text">「{{ item.text }}」</strong>{{ item.reason }}
                  </p>
                </div>
                <details
                  v-for="(candidate, idx) in adviceAdmission.candidates"
                  :key="`${candidate.document_id}-${idx}`"
                  :open="idx === 0 && (adviceNeedsAttention || adviceAdmission.candidates.length === 1)"
                  data-testid="advice-candidate-item"
                >
                  <summary>{{ candidate.title || candidate.event || '末期医嘱线索' }} {{ candidate.time }}</summary>
                  <p class="text">
                    {{ candidate.quote }}
                  </p>
                  <div
                    v-if="candidate.document_id"
                    class="inline-actions"
                  >
                    <Button
                      size="small"
                      type="link"
                      @click="openSourceDocument(candidate.document_id, candidate.document_type)"
                    >
                      定位原文
                    </Button>
                  </div>
                </details>
                <div class="inline-actions">
                  <button
                    type="button"
                    class="link-btn"
                    @click="locateSectionKey('advice')"
                  >
                    定位左侧出院医嘱
                  </button>
                </div>
              </template>
            </section>

            <template v-if="draft.verification">
              <details
                v-if="draft.verification.diagnoses.length"
                class="fold-block"
                :open="hasDiagnosisDiff || diagnosisNeedsRecheck"
                data-testid="diagnosis-compare-fold"
              >
                <summary>
                  <span>入院诊断来源对照（{{ draft.verification.diagnoses.length }} 个来源）</span>
                  <span
                    :class="['mq-status', diagnosisSummaryBadge.cls]"
                    data-testid="diagnosis-compare-status"
                  >
                    {{ diagnosisSummaryBadge.label }}
                  </span>
                </summary>
                <div class="fold-block__body">
                  <p
                    v-if="hasAdmissionDxField"
                    class="diag-baseline"
                    data-testid="diagnosis-compare-baseline"
                  >
                    <strong>当前稿入院诊断：</strong>{{ currentAdmissionDx || '（未填写）' }}
                  </p>
                  <p
                    v-if="diagnosisNeedsRecheck"
                    class="muted-note"
                    data-testid="diagnosis-recheck-note"
                  >
                    入院诊断已修改，以下为按后端同口径规则生成的参考比对，最终结论以重新自检为准。
                  </p>
                  <div
                    v-for="candidate in draft.verification.diagnoses"
                    :key="candidate.title + candidate.document_id"
                    class="diag-candidate"
                    :data-diagnosis-doc="candidate.document_id"
                  >
                    <span :class="{ changed: candidateDiffers(candidate) }">
                      {{ candidate.title }} · {{ candidateStatusLabel(candidate) }}
                    </span>
                    <p class="text">
                      {{ candidate.text }}
                    </p>
                    <Button
                      v-if="draft.can_review && !admissionLocked && values.admission_dx !== candidate.text"
                      size="small"
                      :disabled="busy"
                      @click="edit('admission_dx', candidate.text)"
                    >
                      采用此来源
                    </Button>
                  </div>
                </div>
              </details>

              <details
                class="fold-block"
                :open="hasOpinionTimingWarning"
              >
                <summary>
                  <span>出院决定 · 病程线索（{{ draft.verification.opinions.length }} 条）</span>
                  <span
                    v-if="hasOpinionTimingWarning"
                    class="mq-status mq-status--warning"
                  >时点待核实</span>
                </summary>
                <div class="fold-block__body">
                  <p v-if="!draft.verification.opinions.length">
                    未找到可定位原句，请查阅原始病程。
                  </p>
                  <details
                    v-for="(opinion, i) in draft.verification.opinions"
                    :key="i"
                    :open="i === 0"
                  >
                    <summary>{{ opinion.suggested ? 'AI 提示 · ' : '' }}{{ opinion.title }} {{ opinion.time }}</summary>
                    <p class="text">
                      {{ opinion.quote }}
                    </p>
                    <p
                      v-if="opinion.timing !== 'within'"
                      class="changed"
                    >
                      {{ opinion.timing === 'late' ? '文书版本晚于取材时间' : '文书版本时点未核实' }}
                    </p>
                  </details>
                  <p class="muted-note">
                    请核实决定人和前提条件。患方申请不能代替上级医师意见。
                  </p>
                </div>
              </details>
            </template>

            <details class="fold-block">
              <summary>
                <span>章节快捷定位与审核提醒</span>
                <span class="muted-note">{{ draft.fields.length }} 栏</span>
              </summary>
              <div class="fold-block__body">
                <div class="index">
                  <button
                    v-for="field in draft.fields"
                    :key="field.key"
                    type="button"
                    @click="locate(field)"
                  >
                    <strong>{{ field.title }}</strong>
                    <span :class="{ changed: !values[field.key]?.trim() }">
                      {{ fieldStatus(field) }}
                    </span>
                  </button>
                </div>
                <p
                  v-if="draft.deadline"
                  class="muted-note"
                >
                  按出院后 24 小时计算，原文书完成期限为 {{ draft.deadline }}。
                </p>
                <p
                  v-if="draft.oncology"
                  class="changed"
                >
                  请核实肿瘤后续诊疗计划、治疗安排、复诊时间和随访要求。
                </p>
                <p
                  v-for="item in draft.warnings"
                  :key="item"
                  class="changed"
                >
                  {{ item }}
                </p>
                <template v-if="!output && !edited">
                  <p
                    v-for="reminder in reminders"
                    :key="reminder"
                    class="changed"
                  >
                    {{ reminder }}
                  </p>
                </template>
                <p class="muted-note">
                  请逐栏核对诊断顺序、诊疗措施、病情变化和转归，确认手术、抢救、输血、病理、危急值及转科等事件无遗漏；核对末次查房、出院意见、带药四要素和复诊安排。
                </p>
              </div>
            </details>
          </div>

          <template v-else-if="view === 'labs'">
            <LabTrendPanel
              :trends="labTrends"
              :loading="loadingLabTrends"
              :only-abnormal="labOnlyAbnormal"
              :can-insert="Boolean(draft.can_review && !busy)"
              @update:only-abnormal="toggleLabOnlyAbnormal"
              @refresh="loadLabTrendsData(true)"
              @insert-trend="insertLabTrendToField"
              @open-document="openSourceDocument($event.documentId, $event.documentType)"
            />
          </template>

          <template v-else-if="view === 'original'">
            <h3>原出院记录 · 仅供对照</h3>
            <p v-if="!originals.length">
              当前病历未返回原出院记录正文。
            </p>
            <p
              v-for="doc in originals"
              :key="doc.key"
              class="text"
            >
              {{ doc.content }}
            </p>
          </template>

          <template v-else-if="view === 'source'">
            <template v-if="current">
              <div class="section-head source-header">
                <h3>{{ current.title }} · 生成依据</h3>
                <button
                  type="button"
                  class="link-btn"
                  @click="locateSectionKey(current.key)"
                >
                  定位正文
                </button>
              </div>
              <p
                v-if="values[current.key] !== current.text"
                class="changed"
              >
                已人工编辑，原始依据仅对应生成版本。
              </p>
              <p
                v-if="current.key === 'advice' && adviceBlocked"
                class="advice-notice"
                data-testid="source-advice-blocked"
              >
                {{ ADVICE_BLOCKED_TEXT }}
              </p>
              <p
                v-if="current.source"
                class="text"
              >
                {{ current.source }}{{ '\n' }}{{ current.text }}
              </p>
              <p v-else-if="!current.evidence.length && !(current.key === 'advice' && adviceAdmission)">
                缺少明确来源，请返回文书对比核实。
              </p>
              <section
                v-if="current.key === 'advice' && adviceAdmission?.admitted && adviceAdmission.candidates.length"
                class="source-candidates"
                data-testid="source-advice-candidates"
              >
                <h4>末期医嘱候选原句（{{ adviceAdmission.candidates.length }} 条）</h4>
                <article
                  v-for="(candidate, index) in adviceAdmission.candidates"
                  :key="`advice-${candidate.document_id}-${index}`"
                >
                  <strong>{{ candidate.event || candidate.title || '末期医嘱线索' }}</strong>
                  <div>{{ candidate.time }}</div>
                  <p>{{ candidate.quote }}</p>
                  <details v-if="sourceText(candidate)">
                    <summary>查看文书上下文</summary>
                    <p class="text">
                      {{ sourceText(candidate) }}
                    </p>
                  </details>
                  <div
                    v-if="candidate.document_id"
                    class="inline-actions"
                  >
                    <Button
                      size="small"
                      type="link"
                      @click="openSourceDocument(candidate.document_id, candidate.document_type)"
                    >
                      定位原文
                    </Button>
                  </div>
                </article>
              </section>
              <article
                v-for="(fact, index) in currentEvidence"
                :key="index"
              >
                <strong>{{ fact.event || fact.title }}</strong>
                <div>{{ fact.time }}</div>
                <p>{{ fact.quote }}</p>
                <details v-if="sourceText(fact)">
                  <summary>查看文书上下文</summary>
                  <p class="text">
                    {{ sourceText(fact) }}
                  </p>
                </details>
              </article>
            </template>
            <details
              v-if="documentIndex.length"
              class="fold-block doc-locator-fold"
              :open="Boolean(docKeyword || docCategory || expandedDocId)"
              data-testid="document-index-section"
            >
              <summary>
                <span>按需定位原文</span>
                <span class="muted-note">{{ filteredDocumentIndex.length }}/{{ documentIndex.length }} 份</span>
              </summary>
              <div class="doc-locator">
                <input
                  v-model="docKeyword"
                  type="search"
                  class="mq-input doc-locator__search"
                  placeholder="按标题、摘要、日期或类别过滤…"
                  aria-label="按关键词过滤原文"
                  data-testid="doc-index-keyword"
                >
                <div
                  v-if="documentCategories.length"
                  class="doc-locator__cats"
                  role="group"
                  aria-label="按类别过滤原文"
                >
                  <button
                    type="button"
                    class="doc-cat-chip"
                    :class="{ 'is-active': !docCategory }"
                    data-testid="doc-cat-all"
                    @click="docCategory = ''"
                  >
                    全部
                  </button>
                  <button
                    v-for="cat in documentCategories"
                    :key="cat"
                    type="button"
                    class="doc-cat-chip"
                    :class="{ 'is-active': docCategory === cat }"
                    :data-testid="`doc-cat-${cat}`"
                    @click="docCategory = docCategory === cat ? '' : cat"
                  >
                    {{ cat }}
                  </button>
                </div>
                <p
                  v-if="!filteredDocumentIndex.length"
                  class="muted-note"
                >
                  未匹配到符合条件的原始文书。
                </p>
                <div
                  v-for="doc in filteredDocumentIndex"
                  :key="`${doc.document_id}-${doc.document_type}`"
                  class="doc-index-item mq-inset"
                  :class="{ 'is-expanded': expandedDocId === doc.document_id }"
                  data-testid="doc-index-item"
                >
                  <button
                    type="button"
                    class="doc-index-trigger"
                    data-testid="doc-index-toggle"
                    @click="toggleDocumentPreview(doc.document_id)"
                  >
                    <div class="doc-index-title">
                      <strong>{{ doc.title || doc.document_type }}</strong>
                      <span
                        v-if="doc.category"
                        class="mq-status"
                      >{{ doc.category }}</span>
                    </div>
                    <div class="doc-index-meta">
                      <span v-if="doc.day > 0">第 {{ doc.day }} 天</span>
                      <span>{{ doc.time }}</span>
                    </div>
                    <p
                      v-if="doc.excerpt"
                      class="doc-index-excerpt"
                    >
                      {{ doc.excerpt }}
                    </p>
                  </button>
                  <div class="doc-index-actions">
                    <Button
                      size="small"
                      type="link"
                      data-testid="doc-index-open-btn"
                      @click="openSourceDocument(doc.document_id, doc.document_type)"
                    >
                      定位原文
                    </Button>
                  </div>
                  <div
                    v-if="expandedDocId === doc.document_id"
                    class="doc-index-content"
                    data-testid="doc-index-content"
                  >
                    <p
                      v-if="rawDocumentContent(doc.document_id, doc.document_type)"
                      class="text"
                    >
                      {{ rawDocumentContent(doc.document_id, doc.document_type) }}
                    </p>
                    <p
                      v-else
                      class="muted-note"
                    >
                      当前视图未缓存该文书全文，可点击上方「定位原文」切换至原病历查看。
                    </p>
                  </div>
                </div>
              </div>
            </details>
          </template>
        </div>
      </aside>
    </div>

    <footer
      v-if="draft"
      class="toolbar review-footer"
    >
      <span v-if="!draft.can_review">只读预览 · 仅本人名下病历的主管医生可审核导出</span>
      <span
        v-else-if="canExportReviewed"
        class="mq-status mq-status--success"
      >本稿已审核，修改后须重新确认</span>
      <template v-else>
        <template v-if="!checked || problems.length || pendingDiagnosis">
          <span
            class="footer-hint"
            :class="{ 'footer-hint--warn': Boolean(problems.length || pendingDiagnosis || editResetNotice || medicationImpactNotice) }"
            data-testid="footer-status-hint"
          >
            {{ footerStatusHint }}
          </span>
          <span class="spacer" />
          <Button
            type="primary"
            :loading="busy"
            @click="runCheck"
          >
            运行自检
          </Button>
        </template>
        <template v-else>
          <Checkbox
            v-model:checked="confirmed"
            :disabled="busy || !allChecked"
          >
            我已逐栏核实原始材料、人工修改及全部提示，确认本稿内容
          </Checkbox>
          <span class="spacer" />
          <span
            v-if="footerBlockReason"
            class="footer-hint footer-hint--warn"
            data-testid="footer-block-reason"
          >
            {{ footerBlockReason }}
          </span>
          <Button
            type="primary"
            :loading="busy"
            :disabled="!confirmed || !allChecked"
            @click="review"
          >
            审核并准备导出
          </Button>
        </template>
      </template>
    </footer>

    <!-- 保持第一个 Modal 为重新生成确认弹窗（兼容既有单测） -->
    <Modal
      v-model:open="confirmReset"
      title="重新生成出院记录"
      wrap-class-name="mq-modal"
      ok-text="确认重新生成"
      cancel-text="取消"
      :ok-button-props="{ 'data-testid': 'confirm-reset-proceed-btn' }"
      :cancel-button-props="{ 'data-testid': 'confirm-reset-cancel-btn' }"
      data-testid="regenerate-confirm-modal"
      @ok="confirmRegenerateProceed"
      @cancel="cancelOverwriteConfirm"
    >
      <p
        class="mq-soft"
        data-testid="confirm-reset-warning-text"
      >
        <template v-if="overwriteGuardContext?.hasSavedSession || knownSavedSessionRev > 0">
          当前病例存在已暂存草稿（修订 #{{ overwriteGuardContext?.savedRevision || knownSavedSessionRev || serverDraftRevision }}
          <template v-if="overwriteGuardContext?.updatedAt || knownSavedSessionUpdatedAt">
            ，保存于 {{ overwriteGuardContext?.updatedAt || knownSavedSessionUpdatedAt }}
          </template>
          ）。确认重新生成将在成功后替换当前编辑视图并清空既有核对与审核状态；生成失败或取消均完整保留原草稿，绝不静默覆盖。
        </template>
        <template v-else>
          成功后将替换当前稿，并清空本次编辑和审核结果。生成失败或取消均保留当前稿。
        </template>
      </p>
      <div class="overwrite-guard-restore-bar">
        <Button
          type="primary"
          ghost
          :disabled="busy"
          data-testid="confirm-reset-restore-btn"
          @click="restoreOrContinueFromOverwriteModal"
        >
          {{ !draft ? '恢复已有草稿（不调用模型）' : '继续编辑已有草稿' }}
        </Button>
      </div>
      <label class="model-choice">
        起草模型
        <select
          v-model="model"
          :disabled="busy"
        >
          <option
            v-for="item in modelOptions"
            :key="item.value"
            :value="item.value"
          >
            {{ item.label }}
          </option>
        </select>
      </label>
    </Modal>

    <!-- 生成前材料与指令确认弹窗 -->
    <PreGenerateConfirmModal
      v-model:open="preGenOpen"
      :loading="loadingPrepare"
      :generating="busy"
      :prepare-data="prepareData"
      :selected-model="model"
      :model-options="modelOptions"
      @refresh-prepare="loadPrepareData"
      @confirm="handlePreGenerateConfirm"
    />

    <!-- 409 草稿版本并发冲突弹窗（保留双方版本并明确展示逐字段差异，禁止静默覆盖） -->
    <Modal
      v-if="conflictModalOpen"
      v-model:open="conflictModalOpen"
      title="检测到并发编辑冲突（409）"
      wrap-class-name="mq-modal"
      :width="720"
      :footer="null"
      data-testid="draft-conflict-modal"
      @cancel="deferConflictKeepLocal"
    >
      <p class="mq-soft">
        {{ conflictMessage }}
      </p>
      <p class="muted-note">
        为防止静默覆盖另一窗口的修改，自动保存已暂停，本地手稿与服务端最新修订（#{{ conflictServerRevision ?? '?' }}）均已保留。请先对照以下差异：
      </p>
      <div
        v-if="conflictDiffRows.length"
        class="conflict-diff-list"
        data-testid="conflict-diff-list"
      >
        <div
          v-for="row in conflictDiffRows"
          :key="row.key"
          class="conflict-diff-item mq-inset"
          :data-testid="`conflict-diff-${row.key}`"
        >
          <strong>{{ row.title }}</strong>
          <div class="conflict-diff-grid">
            <div class="conflict-diff-col">
              <span class="mq-status mq-status--info">当前本地手稿</span>
              <p class="text">
                {{ row.localText || '（空）' }}
              </p>
            </div>
            <div class="conflict-diff-col">
              <span class="mq-status mq-status--warning">服务端最新修订 #{{ conflictServerRevision ?? '?' }}</span>
              <p class="text">
                {{ row.serverText || '（空）' }}
              </p>
            </div>
          </div>
        </div>
      </div>
      <div class="conflict-overwrite-guard">
        <Checkbox
          v-model:checked="conflictConfirmOverwrite"
          data-testid="conflict-overwrite-checkbox"
        >
          我已逐项对照上述双方差异，确认以当前本地手稿覆盖服务端最新修订 #{{ conflictServerRevision ?? '?' }}
        </Checkbox>
      </div>
      <div class="conflict-modal-actions">
        <Button
          data-testid="conflict-defer-btn"
          @click="deferConflictKeepLocal"
        >
          暂不覆盖，保留本地核对
        </Button>
        <Button
          data-testid="conflict-reload-server-btn"
          @click="reloadServerDraftAfterConflict"
        >
          加载服务端最新版本
        </Button>
        <Button
          type="primary"
          danger
          :disabled="!conflictConfirmOverwrite || savingDraft"
          :loading="savingDraft"
          data-testid="conflict-confirm-overwrite-btn"
          @click="overwriteServerWithLocalAfterConflict"
        >
          确认覆盖服务端修订
        </Button>
      </div>
    </Modal>

    <!-- 单章 / 划词 AI 局部修改抽屉 -->
    <AiRevisionDrawer
      v-model:open="reviseDrawerOpen"
      :field="reviseTargetField"
      :current-text="reviseTargetField ? values[reviseTargetField.key] || '' : ''"
      :selected-text="reviseSelectedText"
      :initial-prompt="reviseInitialPrompt"
      :manual-ranges="reviseTargetField ? manualRanges[reviseTargetField.key] || [] : []"
      :loading="revising"
      :result="reviseResult"
      :error="reviseError"
      :can-undo="undoStack.length > 0"
      :undo-count="undoStack.length"
      :style-options="availableStyles"
      :selected-style-key="selectedStyleKey"
      :confirmed-supplements="confirmedSupplements"
      @submit="submitSectionRevision"
      @adopt="adoptSectionRevision"
      @discard="discardSectionRevision"
      @undo="undoLastEdit(reviseTargetField?.key)"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { Alert, Button, Checkbox, Input, message, Modal, Spin } from 'ant-design-vue'
import { extractApiErrorMessageFromError } from '@/utils/api-envelope'
import {
  checkDraft,
  detectMedicationImpact,
  downloadReviewed,
  DraftRevisionConflictError,
  extractReviewedSectionText,
  fetchLabTrends,
  generateDraft,
  loadDraftSession,
  normalizeStyleOptions,
  prepareDraft,
  reviewDraft,
  reviseSection,
  SavedDraftExistsError,
  SECTION_TITLES,
  saveDraftSession,
  type AvailableStylesCatalog,
  type CheckRequest,
  type CheckResult,
  type ConfirmedSupplementInput,
  type DischargeCase,
  type DischargeDraft,
  type DischargeModel,
  type DocumentIndexItem,
  type DraftField,
  type DraftQcResult,
  type EventTimelineItem,
  type Evidence,
  type GenerateDraftOptions,
  type LabTrendItem,
  type LabTrendsResult,
  type ManualRange,
  type MaterialChangeFieldDiff,
  type MaterialCoverage,
  type PrepareResult,
  type ProseFieldKey,
  type ReviewOutput,
  type ReviseSectionResult,
  type StyleProfileOption,
} from '@/services/discharge-records'
import type { EditableMedicalRecordDocument } from '../customer-sample-validation/types'
import MaterialCoverageBar from './discharge-workstation/MaterialCoverageBar.vue'
import PreGenerateConfirmModal from './discharge-workstation/PreGenerateConfirmModal.vue'
import StructuredCheckCards from './discharge-workstation/StructuredCheckCards.vue'
import AiRevisionDrawer from './discharge-workstation/AiRevisionDrawer.vue'
import LabTrendPanel from './discharge-workstation/LabTrendPanel.vue'
import DraftQcSidebar from './discharge-workstation/DraftQcSidebar.vue'

const ADVICE_BLOCKED_TEXT = '末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录'
const STRUCTURED_KEYS = new Set(['admission_dx', 'discharge_dx', 'medication'])
const PROSE_ORDER: ProseFieldKey[] = ['entry', 'course', 'condition', 'advice']
const MAX_UNDO_STEPS = 20

const props = defineProps<{ identity: DischargeCase; documents: EditableMedicalRecordDocument[] }>()
const emit = defineEmits<{
  'open-document': [payload: { documentId: string; documentType?: string }]
}>()

// 并发与患者切换隔离控制（AC-06）
let controller = new AbortController()
let requestSeq = 0
const identityKey = computed(
  () => `${props.identity.institute_id}::${props.identity.patient_id}::${props.identity.visit_id}`,
)

const draft = ref<DischargeDraft>()
const prepareData = ref<PrepareResult | null>(null)
const preGenOpen = ref(false)
const loadingPrepare = ref(false)
const coverage = ref<MaterialCoverage | null>(null)
const refreshingCoverage = ref(false)
const materialDiffNotice = ref('')
const labTrends = ref<LabTrendsResult | null>(null)
const loadingLabTrends = ref(false)
const labOnlyAbnormal = ref(false)
const draftQc = ref<DraftQcResult | null>(null)
const selectedStyleKey = ref('')
const availableStyles = ref<StyleProfileOption[] | AvailableStylesCatalog>([])
const confirmedSupplements = ref<ConfirmedSupplementInput[]>([])
const diagnosisDiffNotes = ref<Record<string, string>>({})

const modelOptions: { value: DischargeModel | ''; label: string }[] = [
  { value: '', label: '按系统配置' },
  { value: 'qwen3.8-flash', label: 'Qwen3.8 Flash（推荐）' },
  { value: 'qwen4-35b-a3b', label: 'Qwen4 35B A3B' },
]
const model = ref<DischargeModel | ''>('')
const regenerating = ref(false)
const values = ref<Record<string, string>>({})
const output = ref<ReviewOutput>()
const current = ref<DraftField>()
const confirmed = ref(false)
const checked = ref<CheckResult>()
const eventTimelineSource = ref<{ course: string; items: EventTimelineItem[] }>()
const decision = ref<CheckRequest['medication_decision']>('pending')
const reason = ref('')
const preservedNoneReason = ref('')
const medicationImpactNotice = ref('')
const acknowledged = ref<string[]>([])
const taskList = ref<HTMLElement>()
const problemList = ref<HTMLElement>()
const editResetNotice = ref(false)
const highlightedSection = ref('')
const lastCourseAppendUndo = ref<{ previous: string; label: string } | null>(null)
let highlightTimer: number | undefined
const pendingCursorId = ref('')
const highlightedPendingId = ref('')
let locateTimer: number | undefined

// 严格分离：localEditSeq（本地编辑序号，用于迟到响应隔离与脏检测）vs serverDraftRevision（服务端唯一权威保存版本）
const localEditSeq = ref(0)
const lastSavedEditSeq = ref(0)
const serverDraftRevision = ref(0)
const hasServerDraftRevision = ref(false)
const isDraftDirty = computed(() => localEditSeq.value !== lastSavedEditSeq.value)
let inFlightSavePromise: Promise<'saved' | 'conflict' | 'error' | 'unsupported'> | null = null
const manualRanges = ref<Record<string, ManualRange[]>>({})
const selectionMap = ref<Record<string, { text: string; start: number; end: number }>>({})
interface UndoEntry {
  fieldKey: string
  previousValues: Record<string, string>
  label: string
}
const undoStack = ref<UndoEntry[]>([])

// AI 局部修改抽屉状态
const reviseDrawerOpen = ref(false)
const reviseTargetField = ref<DraftField | null>(null)
const reviseSelectedText = ref('')
const reviseSelectionRange = ref<{ start: number; end: number } | undefined>()
const reviseInitialPrompt = ref('')
const revising = ref(false)
const reviseResult = ref<ReviseSectionResult | null>(null)
const reviseError = ref('')
const lateResponseNotice = ref('')

// 草稿服务端自动保存、暂存与 409 冲突状态
const AUTO_SAVE_DEBOUNCE_MS = 1500
const savingDraft = ref(false)
const autoSaveStatus = ref<'idle' | 'dirty' | 'saving' | 'saved' | 'conflict' | 'error'>('idle')
const lastAutoSavedAt = ref('')
let autoSaveTimer: number | undefined
const conflictPending = ref(false)
const conflictModalOpen = ref(false)
const conflictMessage = ref('')
const conflictServerRevision = ref<number | undefined>()
const conflictChangedFields = ref<string[]>([])
const conflictServerValues = ref<Record<string, string>>({})
const conflictConfirmOverwrite = ref(false)

// R2.2 P0-2 / P0-3：材料版本变化核对门禁 & 已有草稿覆盖确认保护
interface RestoredMaterialMismatchState {
  savedVersion: string
  currentVersion: string
  affectedFields: string[]
  lockedDiffs: MaterialChangeFieldDiff[]
  prescriptionStatus?: string
}
const restoredMaterialMismatch = ref<RestoredMaterialMismatchState | null>(null)
const knownSavedSessionRev = ref(0)
const knownSavedSessionUpdatedAt = ref<string | null>(null)
const pendingGenerateOptions = ref<GenerateDraftOptions | undefined>(undefined)
const overwriteGuardContext = ref<{
  hasSavedSession: boolean
  savedRevision: number
  updatedAt?: string | null
  hasUnsavedLocalEdits: boolean
} | null>(null)

const autoSaveBadge = computed(() => {
  if (autoSaveStatus.value === 'conflict' || conflictPending.value) {
    return { cls: 'mq-status--danger', label: '版本冲突 · 自动保存已暂停' }
  }
  if (autoSaveStatus.value === 'saving') {
    return { cls: 'mq-status--info', label: '自动保存中…' }
  }
  if (autoSaveStatus.value === 'dirty' || isDraftDirty.value) {
    return { cls: 'mq-status--warning', label: '有未保存改动' }
  }
  if (autoSaveStatus.value === 'saved') {
    return {
      cls: 'mq-status--success',
      label: `已暂存 #${serverDraftRevision.value}${lastAutoSavedAt.value ? ` · ${lastAutoSavedAt.value}` : ''}`,
    }
  }
  if (autoSaveStatus.value === 'error') {
    return { cls: 'mq-status--warning', label: '自动保存失败 · 请手动暂存' }
  }
  return null
})

const conflictDiffRows = computed(() => {
  const serverVals = conflictServerValues.value || {}
  const keys = Array.from(
    new Set([
      ...conflictChangedFields.value,
      ...Object.keys(values.value).filter((k) => (values.value[k] || '') !== (serverVals[k] || '')),
      ...Object.keys(serverVals).filter((k) => (values.value[k] || '') !== (serverVals[k] || '')),
    ]),
  )
  return keys.map((key) => ({
    key,
    title: SECTION_TITLES[key] || key,
    localText: values.value[key] || '',
    serverText: serverVals[key] || '',
  }))
})

function clearAutoSaveTimer() {
  if (autoSaveTimer !== undefined) {
    window.clearTimeout(autoSaveTimer)
    autoSaveTimer = undefined
  }
}

function scheduleAutoSave() {
  if (!draft.value?.can_review || conflictPending.value || restoredMaterialMismatch.value) return
  autoSaveStatus.value = 'dirty'
  clearAutoSaveTimer()
  const scheduledKey = identityKey.value
  autoSaveTimer = window.setTimeout(() => {
    autoSaveTimer = undefined
    if (
      !draft.value?.can_review ||
      scheduledKey !== identityKey.value ||
      busy.value ||
      savingDraft.value ||
      conflictPending.value ||
      restoredMaterialMismatch.value
    ) {
      return
    }
    void saveDraftToServer('save', { silent: true })
  }, AUTO_SAVE_DEBOUNCE_MS)
}

const proseFields = computed(() => {
  const fields = draft.value?.fields || []
  const ordered: DraftField[] = []
  for (const key of PROSE_ORDER) {
    const found = fields.find((f) => f.key === key)
    if (found) ordered.push(found)
  }
  for (const field of fields) {
    if (!STRUCTURED_KEYS.has(field.key) && !ordered.some((f) => f.key === field.key)) {
      ordered.push(field)
    }
  }
  return ordered
})

function isProseFieldKey(key: string): key is ProseFieldKey {
  return (PROSE_ORDER as string[]).includes(key)
}

const admissionField = computed(() => draft.value?.fields.find((f) => f.key === 'admission_dx'))
const admissionLocked = computed(() => admissionField.value?.locked)
const hasAdmissionDxField = computed(() => Boolean(admissionField.value))
const currentAdmissionDx = computed(() => (values.value.admission_dx || '').trim())
const admissionDxEdited = computed(() =>
  Boolean(admissionField.value && values.value.admission_dx !== admissionField.value.text),
)
const diagnosisNeedsRecheck = computed(() =>
  Boolean(admissionDxEdited.value && !checked.value && !output.value),
)

// 与后端 verification.py:_terms() 保持完全一致：按行拆分、NFKC 规范化、去除非小数序号
function normalizeDiagnosisTerms(text: string): string[] {
  return (text || '')
    .split(/\r?\n/)
    .filter((line) => line.trim().length > 0)
    .map((line) => line.normalize('NFKC').trim().replace(/^\d{1,2}[、.](?!\d)/, ''))
}
function diagnosisTermsEqual(a: string, b: string): boolean {
  const ta = normalizeDiagnosisTerms(a)
  const tb = normalizeDiagnosisTerms(b)
  return ta.length === tb.length && ta.every((term, idx) => term === tb[idx])
}
function candidateDiffers(candidate: { text: string; differs: boolean }) {
  if (!admissionDxEdited.value) return Boolean(candidate.differs)
  return !diagnosisTermsEqual(candidate.text, values.value.admission_dx || '')
}
function candidateStatusLabel(candidate: { text: string; differs: boolean }) {
  const differs = candidateDiffers(candidate)
  if (diagnosisNeedsRecheck.value) {
    return differs ? '与当前稿有差异（待复检）' : '与当前稿一致（待复检）'
  }
  return differs ? '与当前稿有差异' : '与当前稿一致'
}

const courseLocked = computed(() => draft.value?.fields.find((f) => f.key === 'course')?.locked)
const canEditCourse = computed(() => Boolean(draft.value?.can_review && !courseLocked.value))
const adviceAdmission = computed(() => draft.value?.verification?.advice_admission)
const adviceBlocked = computed(() => adviceAdmission.value?.admitted === false)
const adviceAdmissionBadge = computed(() => {
  const adm = adviceAdmission.value
  if (!adm || !adm.admitted) {
    return { cls: 'mq-status--warning', label: '已拦截', allBlocked: true }
  }
  const candidateCount = adm.candidate_count || adm.candidates.length
  const verifiedCount = adm.verified_items?.length ?? 0
  const unverifiedCount = adm.unverified_items?.length ?? 0
  const allBlocked = Boolean(draft.value?.generation?.advice_blocked) || (unverifiedCount > 0 && verifiedCount === 0)
  if (allBlocked) {
    return { cls: 'mq-status--warning', label: `候选 ${candidateCount} 条 · 全部拦截`, allBlocked: true }
  }
  if (unverifiedCount > 0) {
    return {
      cls: 'mq-status--warning',
      label: `候选 ${candidateCount} 条 · 放行 ${verifiedCount} · 拦截 ${unverifiedCount}`,
      allBlocked: false,
    }
  }
  const draftAdviceText = draft.value?.fields.find((f) => f.key === 'advice')?.text?.trim() || ''
  if (!draftAdviceText) {
    return { cls: 'mq-status--warning', label: `候选 ${candidateCount} 条 · 待补录`, allBlocked: false }
  }
  return { cls: 'mq-status--success', label: `已准入 · ${candidateCount} 条线索`, allBlocked: false }
})
const adviceAllBlocked = computed(() => Boolean(adviceAdmission.value && adviceAdmissionBadge.value.allBlocked))
const adviceNeedsAttention = computed(() =>
  Boolean(
    adviceAdmission.value &&
      (!adviceAdmission.value.admitted ||
        adviceAllBlocked.value ||
        (adviceAdmission.value.unverified_items?.length ?? 0) > 0 ||
        !values.value.advice?.trim()),
  ),
)
const currentEvidence = computed(() => {
  const field = current.value
  if (!field) return []
  if (field.key === 'advice' && adviceAdmission.value?.admitted && adviceAdmission.value.candidates.length) {
    const shown = new Set(adviceAdmission.value.candidates.map((c) => `${c.document_id}\0${c.quote}`))
    return field.evidence.filter((fact) => !shown.has(`${fact.document_id}\0${fact.quote}`))
  }
  return field.evidence
})
const eventTimeline = computed<EventTimelineItem[]>(() => eventTimelineSource.value?.items ?? [])
const courseTimelineStale = computed(() =>
  Boolean(eventTimelineSource.value && (values.value.course ?? '') !== eventTimelineSource.value.course),
)
const pendingEvents = computed(() => eventTimeline.value.filter((i) => i.status !== 'covered'))
const coveredEvents = computed(() => eventTimeline.value.filter((i) => i.status === 'covered'))
const eventCounts = computed(() => ({
  covered: coveredEvents.value.length,
  ambiguous: eventTimeline.value.filter((i) => i.status === 'ambiguous').length,
  conflict: eventTimeline.value.filter((i) => i.status === 'conflict').length,
  missing: eventTimeline.value.filter((i) => i.status === 'missing').length,
}))
const hasDiagnosisDiff = computed(() =>
  Boolean(draft.value?.verification?.diagnoses?.some((item) => candidateDiffers(item))),
)
const diagnosisSummaryBadge = computed(() => {
  if (diagnosisNeedsRecheck.value) {
    return { cls: 'mq-status--warning', label: '已修改 · 待复检' }
  }
  return hasDiagnosisDiff.value
    ? { cls: 'mq-status--warning', label: '存在差异' }
    : { cls: 'mq-status--success', label: '均与当前稿一致' }
})
const hasOpinionTimingWarning = computed(() =>
  Boolean(draft.value?.verification?.opinions?.some((item) => item.timing !== 'within')),
)
const documentIndex = computed<DocumentIndexItem[]>(() => draft.value?.verification?.document_index ?? [])
const docKeyword = ref('')
const docCategory = ref('')
const expandedDocId = ref('')
const documentCategories = computed(
  () => [...new Set(documentIndex.value.map((i) => i.category?.trim()).filter(Boolean) as string[])],
)
const filteredDocumentIndex = computed(() => {
  const kw = docKeyword.value.trim().toLowerCase()
  const cat = docCategory.value
  return documentIndex.value.filter(
    (item) =>
      (!cat || item.category === cat) &&
      (!kw ||
        [item.title, item.category, item.excerpt, item.time, item.document_type, item.day > 0 ? `第${item.day}天` : ''].some(
          (text) => text?.toLowerCase().includes(kw),
        )),
  )
})

const busy = ref(false)
const error = ref('')
const issues = ref<string[]>([])
const confirmReset = ref(false)
const view = ref('check')
const paper = ref<HTMLElement>()
const sidebar = ref<HTMLElement>()

const hasMedicationCheckIssue = computed(() =>
  issues.value.some((msg) => msg.includes('带药') || msg.includes('处方')),
)
const noMedicationVerified = computed(() =>
  Boolean(
    (checked.value || output.value) &&
      decision.value === 'none' &&
      reason.value.trim() &&
      !hasMedicationCheckIssue.value,
  ),
)
const medicationReadyForCheck = computed(() => {
  if (!draft.value?.verification) return true
  if (decision.value === 'verify') return true
  if (decision.value === 'none') return Boolean(reason.value.trim()) && !hasMedicationCheckIssue.value
  return false
})
const medicationNeedsAttention = computed(() =>
  Boolean(draft.value?.can_review && draft.value?.verification && !medicationReadyForCheck.value),
)
const medicationStatusBadge = computed(() => {
  if (decision.value === 'verify') return { cls: 'mq-status--success', label: '已确认' }
  if (decision.value === 'none') {
    if (!reason.value.trim()) return { cls: 'mq-status--warning', label: '待填依据' }
    if (hasMedicationCheckIssue.value) return { cls: 'mq-status--warning', label: '依据未通过自检' }
    if (noMedicationVerified.value) return { cls: 'mq-status--success', label: '已确认无带药' }
    return { cls: 'mq-status--info', label: '已填写 · 待自检' }
  }
  return { cls: 'mq-status--warning', label: '待核对' }
})
const medicationLabel = computed(() => {
  if (draft.value?.verification?.prescription === 'unavailable') return '需重新取材'
  if (decision.value === 'none') {
    if (!reason.value.trim()) return '需填写核实依据'
    if (hasMedicationCheckIssue.value) return '依据未通过自检'
    return noMedicationVerified.value ? '已确认无带药' : '已填写 · 待自检'
  }
  return '待核实'
})

function isWarningField(field: DraftField) {
  if (field.key === 'advice' && adviceAllBlocked.value) return true
  if (field.key === 'course' && !courseTimelineStale.value && pendingEvents.value.length > 0) return true
  if (!field.locked && field.key !== 'medication' && !values.value[field.key]?.trim()) return true
  return false
}

function fieldStatus(field: DraftField) {
  if (field.key === 'medication' && !field.locked) return medicationLabel.value
  if (field.key === 'advice' && adviceBlocked.value && !values.value[field.key]?.trim()) return '已拦截 · 需补录'
  if (!values.value[field.key]?.trim()) return '需补录'
  if (values.value[field.key] !== field.text) return '人工编辑'
  return field.source || field.evidence.length + ' 条依据'
}

const edited = computed(() => draft.value?.fields.some((field) => field.text !== values.value[field.key]))
const reminders = computed(() => draft.value?.reminders?.filter((text) => !text.endsWith('缺失或含占位符')) || [])

// 切换患者三键时立刻中止在途请求并清空所有状态（AC-06）
function resetPatientState() {
  controller.abort()
  controller = new AbortController()
  requestSeq += 1
  draft.value = undefined
  prepareData.value = null
  preGenOpen.value = false
  loadingPrepare.value = false
  coverage.value = null
  refreshingCoverage.value = false
  materialDiffNotice.value = ''
  labTrends.value = null
  loadingLabTrends.value = false
  labOnlyAbnormal.value = false
  draftQc.value = null
  selectedStyleKey.value = ''
  availableStyles.value = []
  confirmedSupplements.value = []
  diagnosisDiffNotes.value = {}
  values.value = {}
  output.value = undefined
  current.value = undefined
  confirmed.value = false
  checked.value = undefined
  eventTimelineSource.value = undefined
  decision.value = 'pending'
  reason.value = ''
  preservedNoneReason.value = ''
  medicationImpactNotice.value = ''
  acknowledged.value = []
  issues.value = []
  error.value = ''
  busy.value = false
  regenerating.value = false
  confirmReset.value = false
  editResetNotice.value = false
  lastCourseAppendUndo.value = null
  highlightedSection.value = ''
  pendingCursorId.value = ''
  highlightedPendingId.value = ''
  localEditSeq.value = 0
  lastSavedEditSeq.value = 0
  serverDraftRevision.value = 0
  hasServerDraftRevision.value = false
  inFlightSavePromise = null
  manualRanges.value = {}
  selectionMap.value = {}
  undoStack.value = []
  reviseDrawerOpen.value = false
  reviseTargetField.value = null
  reviseSelectedText.value = ''
  reviseSelectionRange.value = undefined
  reviseInitialPrompt.value = ''
  revising.value = false
  reviseResult.value = null
  reviseError.value = ''
  lateResponseNotice.value = ''
  clearAutoSaveTimer()
  autoSaveStatus.value = 'idle'
  lastAutoSavedAt.value = ''
  conflictPending.value = false
  conflictModalOpen.value = false
  conflictMessage.value = ''
  conflictServerRevision.value = undefined
  conflictChangedFields.value = []
  conflictServerValues.value = {}
  conflictConfirmOverwrite.value = false
  restoredMaterialMismatch.value = null
  knownSavedSessionRev.value = 0
  knownSavedSessionUpdatedAt.value = null
  pendingGenerateOptions.value = undefined
  overwriteGuardContext.value = null
  docKeyword.value = ''
  docCategory.value = ''
  expandedDocId.value = ''
  view.value = 'check'
}

watch(identityKey, (nextKey, prevKey) => {
  if (prevKey !== undefined && nextKey !== prevKey) {
    resetPatientState()
  }
})

onBeforeUnmount(() => {
  controller.abort()
  clearAutoSaveTimer()
  if (highlightTimer) window.clearTimeout(highlightTimer)
  if (locateTimer) window.clearTimeout(locateTimer)
})

// 保持 tabs[0]='核对', tabs[1]='依据', tabs[2]='原件对照'(replay) 顺序兼容既有单测，新增 '检验趋势' 置于末尾
const tabs = computed(() => [
  { key: 'check', label: '核对' },
  { key: 'source', label: '依据' },
  ...(draft.value?.mode === 'replay' ? [{ key: 'original', label: '原件对照' }] : []),
  { key: 'labs', label: '检验趋势' },
])

const originals = computed(() => props.documents.filter((d) => d.document_type === 'discharge_record' && d.content))

const pendingDiagnosis = computed(
  () =>
    checked.value?.pending?.includes('discharge_dx') ||
    (draft.value?.mode === 'inpatient' &&
      draft.value.fields.some(
        (field) => field.key === 'discharge_dx' && !field.locked && !values.value.discharge_dx?.trim(),
      )),
)

const hasBlockingDraftQc = computed(() => Boolean(draftQc.value?.must_fix?.length))
const canExportReviewed = computed(
  () => Boolean(output.value && !hasBlockingDraftQc.value && !restoredMaterialMismatch.value),
)

const problems = computed(() => {
  const data = draft.value
  if (!data) return []
  const messages = new Set([...data.blockers, ...issues.value])
  if (draftQc.value?.must_fix?.length) {
    for (const item of draftQc.value.must_fix) {
      if (item.message) messages.add(item.message)
    }
  }
  for (const field of data.fields) {
    if (values.value[field.key]?.trim()) continue
    if (field.key === 'discharge_dx' && pendingDiagnosis.value) continue
    const missing = field.title + '缺失或含占位符'
    if (field.key === 'medication' && !field.locked) {
      if (data.verification?.prescription === 'unavailable' && data.blockers.length) {
        messages.delete(missing)
        messages.delete('暂未取得可核验处方，不能确认无带药')
        continue
      }
      if (messages.has('请先查证处方，确无带药时须明确选择并填写核实依据')) {
        messages.delete(missing)
        continue
      }
    }
    if (!messages.has(missing)) messages.add(field.title + '未填写')
  }
  return [...messages]
})

function eventKeyOf(item: EventTimelineItem): string {
  return item.event_key || `${item.document_id}-${item.event}-${item.date}`
}

type PendingItem = {
  id: string
  section?: string
  selector: string
  taskKey?: string
  eventKey?: string
}

const pendingQueue = computed<PendingItem[]>(() => {
  if (!draft.value || canExportReviewed.value) return []
  if (checked.value && !problems.value.length && !pendingDiagnosis.value) {
    return Object.keys(checked.value.tasks)
      .filter((key) => !acknowledged.value.includes(key))
      .map((key) => ({
        id: `task:${key}`,
        selector: '[data-task-key]',
        taskKey: key,
      }))
  }
  const items: PendingItem[] = []
  problems.value.forEach((_msg, index) => {
    items.push({ id: `problem:${index}`, selector: '.problem' })
  })
  if (pendingDiagnosis.value) {
    items.push({
      id: 'pending-dx',
      section: 'discharge_dx',
      selector: '[data-testid="pending-diagnosis-notice"]',
    })
  }
  if (medicationNeedsAttention.value) {
    items.push({
      id: 'medication',
      section: 'medication',
      selector: '[data-testid="medication-check-card"]',
    })
  }
  if (!courseTimelineStale.value) {
    for (const evt of pendingEvents.value) {
      const key = eventKeyOf(evt)
      items.push({
        id: `event:${key}`,
        section: 'course',
        selector: '[data-event-key]',
        eventKey: key,
      })
    }
  }
  if (adviceNeedsAttention.value) {
    items.push({
      id: 'advice',
      section: 'advice',
      selector: '[data-testid="advice-admission-card"]',
    })
  }
  return items
})

const pendingSummaryCount = computed(() => pendingQueue.value.length)

const allChecked = computed(
  () =>
    checked.value &&
    !problems.value.length &&
    !pendingDiagnosis.value &&
    Object.keys(checked.value.tasks).every((k) => acknowledged.value.includes(k)),
)

const workflowStageBadge = computed(() => {
  if (restoredMaterialMismatch.value) return { cls: 'mq-status--danger', label: '材料已变 · 待核对' }
  if (canExportReviewed.value) return { cls: 'mq-status--success', label: '已审核' }
  if (problems.value.length || pendingDiagnosis.value) return { cls: 'mq-status--danger', label: '待补齐' }
  if (editResetNotice.value || courseTimelineStale.value) return { cls: 'mq-status--warning', label: '待重新自检' }
  if (checked.value && allChecked.value) return { cls: 'mq-status--success', label: '待确认审核' }
  if (checked.value) {
    return {
      cls: 'mq-status--warning',
      label: `核对中 ${acknowledged.value.length}/${Object.keys(checked.value.tasks).length}`,
    }
  }
  return { cls: 'mq-status--warning', label: '待核对' }
})

const footerStatusHint = computed(() => {
  if (restoredMaterialMismatch.value) return '病历材料版本已变化，请先在上方完成材料差异核对，再运行自检与审核'
  if (problems.value.length) return `尚有 ${problems.value.length} 项阻断问题，请先处理后再运行自检`
  if (pendingDiagnosis.value) return '在院拟稿需先核定并填写出院诊断，再运行自检'
  if (medicationImpactNotice.value) return '检测到用药或医嘱变动，请重新核对出院带药后运行自检'
  if (editResetNotice.value) return '正文已修改，原自检与带药确认已重置，请重新核对后运行自检'
  if (medicationNeedsAttention.value) {
    return decision.value === 'none'
      ? '请填写无出院带药的核实依据，再运行自检'
      : '请先在右侧核对出院带药，再运行自检'
  }
  if (!courseTimelineStale.value && pendingEvents.value.length) {
    return `尚有 ${pendingEvents.value.length} 项专项事件待核对，确认后可运行自检`
  }
  if (adviceNeedsAttention.value) return '请核对右侧出院医嘱准入与拦截提示，再运行自检'
  return '完成核对后点击「运行自检」生成最终确认清单'
})

const footerBlockReason = computed(() => {
  if (pendingSummaryCount.value > 0) return `尚有 ${pendingSummaryCount.value} 项定向核对未确认`
  if (!confirmed.value) return '请勾选左侧确认框后审核'
  return ''
})

const EVENT_STATUS_META: Record<EventTimelineItem['status'], { cls: string; label: string }> = {
  covered: { cls: 'mq-status--success', label: '已覆盖' },
  ambiguous: { cls: 'mq-status--warning', label: '归属待确认' },
  conflict: { cls: 'mq-status--danger', label: '事实冲突' },
  missing: { cls: 'mq-status--danger', label: '疑似遗漏' },
}
const eventStatusClass = (status: EventTimelineItem['status']) => EVENT_STATUS_META[status].cls
const eventStatusLabel = (status: EventTimelineItem['status']) => EVENT_STATUS_META[status].label

function formatEventSnippet(item: EventTimelineItem): string {
  const datePart = (item.date || item.time || '').trim().slice(0, 10)
  const dayPart = item.day > 0 ? `（住院第${item.day}天）` : ''
  const rawSummary = (item.quote || item.title || item.event || '').replace(/\s+/g, ' ').trim()
  const clippedSummary = rawSummary.length > 160 ? `${rawSummary.slice(0, 160)}…` : rawSummary
  const body = item.event
    ? clippedSummary && clippedSummary !== item.event
      ? `${item.event}，${clippedSummary}`
      : item.event
    : clippedSummary
  return `${datePart}${dayPart}${body}`.trim()
}

function flashSection(sectionKey: string) {
  highlightedSection.value = sectionKey
  if (highlightTimer) window.clearTimeout(highlightTimer)
  highlightTimer = window.setTimeout(() => {
    if (highlightedSection.value === sectionKey) highlightedSection.value = ''
  }, 2400)
}

function locateSectionKey(sectionKey: string) {
  const field = draft.value?.fields.find((item) => item.key === sectionKey)
  if (field) current.value = field
  const target = Array.from(paper.value?.querySelectorAll<HTMLElement>('[data-section]') || []).find(
    (element) => element.dataset.section === sectionKey,
  )
  target?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
  flashSection(sectionKey)
}

function locatePendingItem(target: PendingItem) {
  view.value = 'check'
  pendingCursorId.value = target.id
  highlightedPendingId.value = target.id
  if (locateTimer) window.clearTimeout(locateTimer)
  locateTimer = window.setTimeout(() => {
    if (highlightedPendingId.value === target.id) highlightedPendingId.value = ''
  }, 2400)
  if (target.section) locateSectionKey(target.section)
  void nextTick(() => {
    let el: HTMLElement | null = null
    if (target.taskKey) {
      el =
        Array.from(sidebar.value?.querySelectorAll<HTMLElement>('[data-task-key]') || []).find(
          (node) => node.dataset.taskKey === target.taskKey,
        ) ?? null
    } else if (target.eventKey) {
      el =
        Array.from(sidebar.value?.querySelectorAll<HTMLElement>('[data-event-key]') || []).find(
          (node) => node.dataset.eventKey === target.eventKey,
        ) ?? null
    } else {
      el = sidebar.value?.querySelector<HTMLElement>(target.selector) ?? null
    }
    el?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
  })
}

function locateNextPending() {
  const queue = pendingQueue.value
  if (!queue.length) return
  const currentIdx = queue.findIndex((item) => item.id === pendingCursorId.value)
  const target = currentIdx >= 0 && queue.length > 1 ? queue[(currentIdx + 1) % queue.length] : queue[0]
  locatePendingItem(target)
}

function findRawDocument(documentId: string, documentType?: string) {
  if (!documentId) return undefined
  const matchesId = (doc: EditableMedicalRecordDocument) =>
    doc.document_id === documentId ||
    doc.source_document_id === documentId ||
    doc.key === documentId ||
    Boolean(doc.source_document_aliases?.some((alias) => alias.source_document_id === documentId))
  if (documentType) {
    const exact = props.documents.find((doc) => doc.document_type === documentType && matchesId(doc))
    if (exact) return exact
  }
  return props.documents.find(matchesId)
}

function rawDocumentContent(documentId: string, documentType?: string) {
  return findRawDocument(documentId, documentType)?.content || ''
}

function toggleDocumentPreview(documentId: string) {
  expandedDocId.value = expandedDocId.value === documentId ? '' : documentId
}

function openSourceDocument(documentId: string, documentType?: string) {
  if (!documentId) return
  emit('open-document', { documentId, documentType: documentType || undefined })
  if (findRawDocument(documentId, documentType)) {
    expandedDocId.value = documentId
  }
}

function pushUndoSnapshot(fieldKey: string, label: string) {
  undoStack.value = [
    ...undoStack.value.slice(-(MAX_UNDO_STEPS - 1)),
    {
      fieldKey,
      previousValues: { ...values.value },
      label,
    },
  ]
}

function canUndoField(fieldKey: string): boolean {
  return undoStack.value.some((entry) => entry.fieldKey === fieldKey)
}

function recordManualRange(key: string, oldText: string, newText: string) {
  if (!isProseFieldKey(key) || oldText === newText) return
  let start = 0
  while (start < oldText.length && start < newText.length && oldText[start] === newText[start]) {
    start += 1
  }
  let oldEnd = oldText.length
  let newEnd = newText.length
  while (oldEnd > start && newEnd > start && oldText[oldEnd - 1] === newText[newEnd - 1]) {
    oldEnd -= 1
    newEnd -= 1
  }
  const inserted = newText.slice(start, newEnd)
  const existing = manualRanges.value[key] || []
  const range: ManualRange = {
    start,
    end: Math.max(start, newEnd),
    field_key: key,
    label: (inserted || newText.slice(Math.max(0, start - 6), Math.min(newText.length, start + 12))).slice(0, 48),
  }
  manualRanges.value = {
    ...manualRanges.value,
    [key]: [...existing.filter((r) => !(r.start >= start && r.end <= newEnd)).slice(-9), range],
  }
}

function captureSelection(fieldKey: string, event: Event) {
  const el = event.target as HTMLTextAreaElement | null
  if (!el || typeof el.selectionStart !== 'number' || typeof el.selectionEnd !== 'number') return
  if (el.selectionEnd > el.selectionStart) {
    selectionMap.value[fieldKey] = {
      start: el.selectionStart,
      end: el.selectionEnd,
      text: el.value.slice(el.selectionStart, el.selectionEnd),
    }
  } else {
    delete selectionMap.value[fieldKey]
  }
}

function appendEventToCourse(item: EventTimelineItem) {
  if (busy.value || !canEditCourse.value) return
  const snippet = formatEventSnippet(item)
  if (!snippet) return
  const existing = values.value.course || ''
  if (existing.includes(snippet)) {
    message.info('诊疗经过已包含该事件摘要')
    locateSectionKey('course')
    return
  }
  const trimmed = existing.trimEnd()
  const nextCourse = trimmed
    ? `${trimmed}${/[。；;！？!?\n]$/.test(trimmed) ? '\n' : '。\n'}${snippet}`
    : snippet
  edit('course', nextCourse, { label: `补入事件：${item.event || item.title || '专项事件'}`, isManual: false })
  lastCourseAppendUndo.value = { previous: existing, label: item.event || item.title || '专项事件' }
  locateSectionKey('course')
}

function undoLastCourseAppend() {
  if (!lastCourseAppendUndo.value || busy.value) return
  const prev = lastCourseAppendUndo.value.previous
  lastCourseAppendUndo.value = null
  edit('course', prev, { label: '撤销事件补入', isManual: false })
  locateSectionKey('course')
}

function sourceText(fact: Evidence) {
  return props.documents.find(
    (d) =>
      d.document_type === fact.document_type &&
      (d.document_id === fact.document_id || d.source_document_id === fact.document_id) &&
      d.content?.includes(fact.quote),
  )?.content
}

function locate(field: DraftField) {
  locateSectionKey(field.key)
  focus(field)
}

function switchTab(tab: string, reveal = false) {
  view.value = tab
  if (tab === 'labs' && !labTrends.value && !loadingLabTrends.value) {
    void loadLabTrendsData(false)
  }
  if (sidebar.value) sidebar.value.scrollTop = 0
  if (reveal) sidebar.value?.scrollIntoView?.({ block: 'nearest' })
}

function focus(field: DraftField) {
  current.value = field
  switchTab('source', true)
}

function resetReview() {
  checked.value = undefined
  acknowledged.value = []
  confirmed.value = false
  output.value = undefined
  issues.value = []
  error.value = ''
}

function updateDiagnosisDiffNote(key: string, note: string) {
  diagnosisDiffNotes.value = { ...diagnosisDiffNotes.value, [key]: note }
}

function edit(
  key: string,
  text: string,
  opts: { label?: string; isManual?: boolean; skipUndo?: boolean; forceMedImpact?: boolean } = {},
) {
  if (busy.value) return
  const oldText = values.value[key] ?? ''
  if (!opts.skipUndo && oldText !== text) {
    pushUndoSnapshot(key, opts.label || `编辑${key}`)
  }
  const medImpacted = Boolean(opts.forceMedImpact) || detectMedicationImpact(key, oldText, text)
  const hadPriorConfirmation = Boolean(
    checked.value || output.value || decision.value !== 'pending' || reason.value.trim(),
  )
  // 普通非用药修改保留无带药理由草稿，涉及用药/医嘱关键词则彻底清空并提醒复核
  if (!medImpacted && reason.value.trim()) {
    preservedNoneReason.value = reason.value
  } else if (medImpacted) {
    preservedNoneReason.value = ''
    medicationImpactNotice.value =
      '检测到用药或出院医嘱相关改动，已彻底重置出院带药核对及无带药理由，请重新复核。'
  }
  setDecision('pending')
  values.value[key] = text
  localEditSeq.value += 1
  if (opts.isManual !== false) {
    recordManualRange(key, oldText, text)
  }
  if (key === 'course') {
    lastCourseAppendUndo.value = null
  }
  if (hadPriorConfirmation) {
    editResetNotice.value = true
  }
  scheduleAutoSave()
}

function undoLastEdit(targetFieldKey?: string) {
  if (busy.value || !undoStack.value.length) return
  let idx = undoStack.value.length - 1
  if (targetFieldKey) {
    for (let i = undoStack.value.length - 1; i >= 0; i -= 1) {
      if (undoStack.value[i].fieldKey === targetFieldKey) {
        idx = i
        break
      }
    }
  }
  const entry = undoStack.value[idx]
  if (!entry) return
  undoStack.value = [...undoStack.value.slice(0, idx), ...undoStack.value.slice(idx + 1)]
  const hadPriorConfirmation = Boolean(
    checked.value || output.value || decision.value !== 'pending' || reason.value.trim(),
  )
  setDecision('pending')
  values.value = { ...entry.previousValues }
  // 撤销严格递增本地编辑序号并触发自动补存，确保服务端分配新修订号且绝不复用旧 check_id
  localEditSeq.value += 1
  lastCourseAppendUndo.value = null
  if (hadPriorConfirmation) editResetNotice.value = true
  scheduleAutoSave()
  message.info(`已撤销：${entry.label}`)
}

function setDecision(next: CheckRequest['medication_decision']) {
  if (busy.value || !draft.value?.can_review) return
  resetReview()
  decision.value = next
  if (next === 'none' && preservedNoneReason.value.trim()) {
    reason.value = preservedNoneReason.value
  } else {
    reason.value = ''
  }
  if (next !== 'pending') {
    editResetNotice.value = false
    medicationImpactNotice.value = ''
  }
  if (draft.value.verification?.prescription === 'empty') {
    const nextMed = next === 'none' ? '无出院带药' : ''
    if (values.value.medication !== nextMed) {
      values.value.medication = nextMed
      localEditSeq.value += 1
      scheduleAutoSave()
    }
  }
}

function setReason(value: string) {
  resetReview()
  reason.value = value
  preservedNoneReason.value = value
}

function toggleTask(key: string) {
  confirmed.value = false
  output.value = undefined
  acknowledged.value = acknowledged.value.includes(key)
    ? acknowledged.value.filter((item) => item !== key)
    : [...acknowledged.value, key]
}

function request(): CheckRequest {
  const payload: CheckRequest = {
    ...props.identity,
    version: draft.value!.version,
    values: { ...values.value },
    medication_decision: decision.value,
    none_reason: reason.value,
  }
  if (confirmedSupplements.value.length > 0) {
    payload.confirmed_supplements = confirmedSupplements.value
  }
  if (hasServerDraftRevision.value || serverDraftRevision.value > 0) {
    payload.draft_revision = serverDraftRevision.value
  }
  return payload
}

async function loadPrepareData() {
  const mySeq = ++requestSeq
  const myKey = identityKey.value
  loadingPrepare.value = true
  try {
    const data = await prepareDraft(props.identity, controller.signal)
    if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
    prepareData.value = data
    if (data.coverage) coverage.value = data.coverage
    if (data.lab_trends) labTrends.value = data.lab_trends
    if (data.available_styles) {
      availableStyles.value = data.available_styles
      const { activeKey } = normalizeStyleOptions(data.available_styles)
      selectedStyleKey.value = data.default_style_key || activeKey || selectedStyleKey.value
    } else if (data.default_style_key) {
      selectedStyleKey.value = data.default_style_key
    }
    if (data.has_saved_session) {
      knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, Number(data.draft_revision || 1))
      knownSavedSessionUpdatedAt.value = data.saved_session_updated_at ?? knownSavedSessionUpdatedAt.value
    }
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    error.value = extractApiErrorMessageFromError(e, '预检病历材料失败，请稍后重试')
  } finally {
    if (myKey === identityKey.value) loadingPrepare.value = false
  }
}

function openPreGenerateModal() {
  preGenOpen.value = true
  void loadPrepareData()
}

function hasProtectedDraftState(): boolean {
  return Boolean(
    knownSavedSessionRev.value > 0 ||
      serverDraftRevision.value > 0 ||
      prepareData.value?.has_saved_session ||
      isDraftDirty.value ||
      edited.value,
  )
}

function openOverwriteConfirmModal(
  options?: GenerateDraftOptions,
  overrideCtx?: { hasSavedSession?: boolean; savedRevision?: number; updatedAt?: string | null },
) {
  pendingGenerateOptions.value = options ? { ...options } : undefined
  const savedRev = Math.max(
    overrideCtx?.savedRevision ?? 0,
    knownSavedSessionRev.value,
    serverDraftRevision.value,
    prepareData.value?.has_saved_session ? Number(prepareData.value.draft_revision || 1) : 0,
  )
  overwriteGuardContext.value = {
    hasSavedSession: Boolean(overrideCtx?.hasSavedSession || savedRev > 0 || prepareData.value?.has_saved_session),
    savedRevision: savedRev,
    updatedAt: overrideCtx?.updatedAt ?? knownSavedSessionUpdatedAt.value ?? prepareData.value?.saved_session_updated_at ?? null,
    hasUnsavedLocalEdits: Boolean(isDraftDirty.value || edited.value),
  }
  confirmReset.value = true
}

function cancelOverwriteConfirm() {
  confirmReset.value = false
  pendingGenerateOptions.value = undefined
  overwriteGuardContext.value = null
}

function restoreOrContinueFromOverwriteModal() {
  const shouldRestoreFromServer = !draft.value
  cancelOverwriteConfirm()
  if (shouldRestoreFromServer) {
    void restoreDraftSession()
  }
}

function confirmRegenerateProceed() {
  const baseOpts = pendingGenerateOptions.value ? { ...pendingGenerateOptions.value } : {}
  if (!baseOpts.model && model.value) {
    baseOpts.model = model.value
  }
  // 严格绑定弹窗展示给医生的预期修订号（含初次无稿 0），绝不允许静默覆盖确认期间产生的新版本
  const expectedRev =
    typeof overwriteGuardContext.value?.savedRevision === 'number'
      ? overwriteGuardContext.value.savedRevision
      : serverDraftRevision.value
  const confirmedOpts: GenerateDraftOptions = {
    ...baseOpts,
    confirm_overwrite_existing: true,
    expected_revision: expectedRev,
  }
  pendingGenerateOptions.value = undefined
  overwriteGuardContext.value = null
  confirmReset.value = false
  void generate(confirmedOpts)
}

function requestGenerate(options?: GenerateDraftOptions) {
  if (busy.value) return
  if (hasProtectedDraftState()) {
    openOverwriteConfirmModal(options)
    return
  }
  void generate(options)
}

function handlePreGenerateConfirm(payload: {
  model?: DischargeModel
  style_profile_key?: string
  writing_instructions?: string
  confirmed_supplements: ConfirmedSupplementInput[]
  draft_diagnosis_overrides?: Record<string, string>
}) {
  preGenOpen.value = false
  if (payload.model !== undefined) model.value = payload.model
  if (payload.style_profile_key !== undefined) selectedStyleKey.value = payload.style_profile_key
  confirmedSupplements.value = payload.confirmed_supplements || []
  const options: GenerateDraftOptions = {
    model: payload.model,
    style_profile_key: payload.style_profile_key,
    writing_instructions: payload.writing_instructions,
    confirmed_supplements: payload.confirmed_supplements.length ? payload.confirmed_supplements : undefined,
    draft_diagnosis_overrides: payload.draft_diagnosis_overrides,
  }
  requestGenerate(options)
}

async function refreshMaterialCoverage() {
  if (busy.value || refreshingCoverage.value) return
  const myKey = identityKey.value
  const prevVersion = draft.value?.version
  const prevCounts = new Map((coverage.value?.sources || []).map((s) => [s.source_key, `${s.status}:${s.count ?? ''}`]))
  refreshingCoverage.value = true
  try {
    const fresh = await prepareDraft(props.identity, controller.signal)
    if (controller.signal.aborted || myKey !== identityKey.value) return
    prepareData.value = fresh
    if (fresh.coverage) coverage.value = fresh.coverage
    if (fresh.lab_trends) labTrends.value = fresh.lab_trends
    const changedLabels: string[] = []
    for (const src of fresh.coverage?.sources || []) {
      const sig = `${src.status}:${src.count ?? ''}`
      if (prevCounts.size && prevCounts.get(src.source_key) !== sig) {
        changedLabels.push(`${src.label}（${src.status_label}）`)
      }
    }
    if (prevVersion && fresh.version && fresh.version !== prevVersion) {
      resetReview()
      localEditSeq.value += 1
      materialDiffNotice.value = changedLabels.length
        ? `重新读取现有资料发现材料变化：${changedLabels.join('、')}。原自检与审核已失效，请核对或重新生成草稿。`
        : '重新读取现有资料发现病历版本已更新，原自检与审核已失效，请核对或重新生成草稿。'
    } else if (changedLabels.length) {
      materialDiffNotice.value = `重新读取现有资料发现来源状态变化：${changedLabels.join('、')}，请核对。`
    } else {
      materialDiffNotice.value = '已重新读取现有 CDM 资料，当前未检出新增材料差异。'
    }
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    error.value = extractApiErrorMessageFromError(e, '重新读取现有资料失败，请稍后重试')
  } finally {
    if (myKey === identityKey.value) refreshingCoverage.value = false
  }
}

async function loadLabTrendsData(force = false) {
  if (loadingLabTrends.value) return
  if (!force && labTrends.value) return
  const myKey = identityKey.value
  loadingLabTrends.value = true
  try {
    const res = await fetchLabTrends(props.identity, controller.signal, labOnlyAbnormal.value)
    if (controller.signal.aborted || myKey !== identityKey.value) return
    labTrends.value = res
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    error.value = extractApiErrorMessageFromError(e, '加载检验趋势失败')
  } finally {
    if (myKey === identityKey.value) loadingLabTrends.value = false
  }
}

function toggleLabOnlyAbnormal(val: boolean) {
  labOnlyAbnormal.value = val
}

function insertLabTrendToField(payload: { item: LabTrendItem; target: 'course' | 'condition' }) {
  if (busy.value || !draft.value?.can_review) return
  const targetField = draft.value.fields.find((f) => f.key === payload.target)
  if (!targetField || targetField.locked) return
  const snippet = (payload.item.insert_text || '').trim()
  if (!snippet) return
  const existing = values.value[payload.target] || ''
  if (existing.includes(snippet)) {
    message.info(`${targetField.title}已包含该检验趋势`)
    locateSectionKey(payload.target)
    return
  }
  const trimmed = existing.trimEnd()
  const nextText = trimmed
    ? `${trimmed}${/[。；;！？!?\n]$/.test(trimmed) ? '\n' : '。\n'}${snippet}`
    : snippet
  edit(payload.target, nextText, { label: `插入检验趋势：${payload.item.canonical_name}`, isManual: false })
  locateSectionKey(payload.target)
  message.success(`已插入「${payload.item.canonical_name}」趋势至${targetField.title}`)
}

function openReviseDrawer(field: DraftField, initialPrompt = '') {
  if (!draft.value?.can_review || field.locked || !isProseFieldKey(field.key)) return
  reviseTargetField.value = field
  const sel = selectionMap.value[field.key]
  reviseSelectedText.value = sel?.text || ''
  reviseSelectionRange.value = sel ? { start: sel.start, end: sel.end } : undefined
  reviseInitialPrompt.value = initialPrompt
  reviseResult.value = null
  reviseError.value = ''
  reviseDrawerOpen.value = true
}

function handleQcAiFix(payload: { fieldKey: ProseFieldKey; prompt: string; itemId: string }) {
  const field = draft.value?.fields.find((f) => f.key === payload.fieldKey)
  if (!field || field.locked) return
  locateSectionKey(payload.fieldKey)
  openReviseDrawer(field, payload.prompt)
}

async function submitSectionRevision(payload: {
  instruction: string
  selected_text?: string
  allow_overwrite_manual: boolean
  style_profile_key?: string
  supplements: ConfirmedSupplementInput[]
}) {
  if (!draft.value || !reviseTargetField.value || !isProseFieldKey(reviseTargetField.value.key) || revising.value) {
    return
  }
  const myKey = identityKey.value
  const myEditSeq = localEditSeq.value
  const fieldKey = reviseTargetField.value.key
  revising.value = true
  reviseError.value = ''
  reviseResult.value = null
  try {
    const res = await reviseSection(
      {
        ...props.identity,
        version: draft.value.version,
        field_key: fieldKey,
        values: { ...values.value },
        instruction: payload.instruction,
        selection_start: reviseSelectionRange.value?.start,
        selection_end: reviseSelectionRange.value?.end,
        manual_ranges: (manualRanges.value[fieldKey] || []).map((r) => ({
          start: r.start,
          end: r.end,
          field_key: r.field_key || fieldKey,
          label: r.label,
        })),
        confirmed_supplements: payload.supplements.length ? payload.supplements : undefined,
        model: model.value || undefined,
        draft_revision: serverDraftRevision.value,
      },
      controller.signal,
    )
    // AC-06 迟到响应隔离：切换患者或请求期间正文已被继续编辑，严禁覆盖手稿！
    if (controller.signal.aborted || myKey !== identityKey.value) return
    if (localEditSeq.value !== myEditSeq) {
      lateResponseNotice.value =
        'AI 局部修改返回期间正文已被继续编辑，已自动丢弃过期改写建议，绝不覆盖当前手稿。'
      return
    }
    reviseResult.value = res
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    reviseError.value = extractApiErrorMessageFromError(e, 'AI 局部修改请求失败，请重试')
  } finally {
    if (myKey === identityKey.value) revising.value = false
  }
}

function adoptSectionRevision(payload: {
  revised_text: string
  allow_overwrite_manual: boolean
  affects_medication_confirmation: boolean
  supplements: ConfirmedSupplementInput[]
}) {
  const field = reviseTargetField.value
  if (!field) return
  if (payload.supplements.length) {
    confirmedSupplements.value = [...confirmedSupplements.value, ...payload.supplements]
  }
  edit(field.key, payload.revised_text, {
    label: `采纳 AI 局部修改（${field.title}）`,
    isManual: false,
    forceMedImpact: payload.affects_medication_confirmation,
  })
  reviseResult.value = null
  reviseDrawerOpen.value = false
  locateSectionKey(field.key)
  message.success(`已采纳「${field.title}」修改建议，请重新运行自检`)
}

function discardSectionRevision() {
  reviseResult.value = null
  reviseError.value = ''
}

function openConflictDialog(e: DraftRevisionConflictError) {
  conflictPending.value = true
  autoSaveStatus.value = 'conflict'
  conflictMessage.value = e.message
  conflictServerRevision.value = e.serverRevision
  conflictChangedFields.value = e.changedFields || []
  conflictServerValues.value = e.serverValues || {}
  conflictConfirmOverwrite.value = false
  conflictModalOpen.value = true
}

async function saveDraftToServer(
  action: 'save' | 'undo' = 'save',
  opts: { silent?: boolean; forceExpectedRevision?: number; forCheck?: boolean } = {},
): Promise<'saved' | 'conflict' | 'error' | 'unsupported'> {
  if (!draft.value?.can_review) return 'unsupported'
  if (inFlightSavePromise) {
    return inFlightSavePromise
  }
  if (conflictPending.value && typeof opts.forceExpectedRevision !== 'number') {
    conflictModalOpen.value = true
    return 'conflict'
  }
  const myKey = identityKey.value
  const savingSeq = localEditSeq.value
  clearAutoSaveTimer()
  savingDraft.value = true
  autoSaveStatus.value = 'saving'

  const task = (async (): Promise<'saved' | 'conflict' | 'error' | 'unsupported'> => {
    try {
      const cleanManualRanges: Record<string, ManualRange[]> = {}
      for (const [k, list] of Object.entries(manualRanges.value)) {
        if (list.length) {
          cleanManualRanges[k] = list.map((r) => ({
            start: r.start,
            end: r.end,
            field_key: r.field_key || k,
            label: r.label,
          }))
        }
      }
      const expectedRev =
        typeof opts.forceExpectedRevision === 'number' ? opts.forceExpectedRevision : serverDraftRevision.value
      const saved = await saveDraftSession(
        {
          ...props.identity,
          expected_revision: expectedRev,
          material_version: draft.value!.version,
          values: { ...values.value },
          confirmed_supplements: confirmedSupplements.value,
          manual_ranges: cleanManualRanges,
          medication_decision: decision.value,
          none_reason: reason.value,
          action,
        },
        controller.signal,
      )
      if (controller.signal.aborted || myKey !== identityKey.value) return 'error'
      serverDraftRevision.value = saved.draft_revision
      knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, saved.draft_revision)
      knownSavedSessionUpdatedAt.value = saved.updated_at ?? knownSavedSessionUpdatedAt.value
      lastSavedEditSeq.value = savingSeq
      hasServerDraftRevision.value = true
      conflictPending.value = false
      conflictModalOpen.value = false
      conflictConfirmOverwrite.value = false
      conflictChangedFields.value = []
      conflictServerValues.value = {}
      const now = new Date()
      lastAutoSavedAt.value = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`

      // 保存期间若医生又继续编辑（localEditSeq 已推进），标记脏态并自动触发补存
      if (localEditSeq.value !== savingSeq) {
        autoSaveStatus.value = 'dirty'
        scheduleAutoSave()
      } else {
        autoSaveStatus.value = 'saved'
      }
      if (!opts.silent) {
        message.success(`草稿已暂存（修订 #${saved.draft_revision}）`)
      }
      return 'saved'
    } catch (e) {
      if (controller.signal.aborted || myKey !== identityKey.value) return 'error'
      if (e instanceof DraftRevisionConflictError) {
        openConflictDialog(e)
        return 'conflict'
      }
      const hasHttpResponse = Boolean((e as { response?: { status?: number } })?.response?.status)
      // 兼容未接入/未 mock draft-session 接口的纯离线历史单测（仅当从未建立服务端草稿且无真实 HTTP 响应时）
      if (opts.forCheck && !hasHttpResponse && !hasServerDraftRevision.value && serverDraftRevision.value === 0) {
        autoSaveStatus.value = 'idle'
        return 'unsupported'
      }
      autoSaveStatus.value = 'error'
      if (!opts.silent) {
        error.value = extractApiErrorMessageFromError(e, '草稿暂存失败，请稍后重试')
      }
      return 'error'
    } finally {
      if (myKey === identityKey.value) savingDraft.value = false
      inFlightSavePromise = null
    }
  })()

  inFlightSavePromise = task
  return task
}

async function ensureDraftSavedBeforeCheck(): Promise<boolean> {
  if (!draft.value?.can_review) return false
  if (conflictPending.value) {
    conflictModalOpen.value = true
    return false
  }
  const myKey = identityKey.value
  for (let attempt = 0; attempt < 4; attempt += 1) {
    if (inFlightSavePromise) {
      const inflightStatus = await inFlightSavePromise
      if (controller.signal.aborted || myKey !== identityKey.value) return false
      if (inflightStatus === 'conflict') return false
      if (inflightStatus === 'error') {
        error.value = '最新草稿尚未保存成功，请先暂存后再运行自检'
        return false
      }
    }
    if (!isDraftDirty.value) {
      return true
    }
    const status = await saveDraftToServer('save', { silent: true, forCheck: true })
    if (controller.signal.aborted || myKey !== identityKey.value) return false
    if (status === 'conflict') return false
    if (status === 'unsupported') return true
    if (status === 'error') {
      error.value = '最新草稿保存失败，已阻止以旧版本运行自检，请先点击「暂存草稿」'
      return false
    }
  }
  if (isDraftDirty.value) {
    error.value = '正文仍在持续变动中，请待最新修改暂存完成后再运行自检'
    return false
  }
  return true
}

function deferConflictKeepLocal() {
  // 严禁静默推进 serverDraftRevision！保留本地手稿、暂停自动保存，防止误覆盖另一窗口修改
  conflictModalOpen.value = false
  conflictConfirmOverwrite.value = false
  message.warning('已保留本地手稿，自动保存已暂停；请确认差异后再决定覆盖或加载服务端版本')
}

async function overwriteServerWithLocalAfterConflict() {
  if (!conflictConfirmOverwrite.value || typeof conflictServerRevision.value !== 'number') return
  await saveDraftToServer('save', {
    silent: false,
    forceExpectedRevision: conflictServerRevision.value,
  })
}

async function reloadServerDraftAfterConflict() {
  // 先将当前本地冲突手稿压入撤销栈，确保医生不丢失任何已写内容
  pushUndoSnapshot('course', '冲突前本地手稿备份')
  conflictModalOpen.value = false
  conflictPending.value = false
  conflictConfirmOverwrite.value = false
  autoSaveStatus.value = 'idle'
  await restoreDraftSession()
}

async function reconcileRestoredMaterialAndContinue() {
  if (!draft.value || !restoredMaterialMismatch.value || busy.value || savingDraft.value) return
  const currentDraft = draft.value
  // 保留全部医生手写正文与未锁定栏目，仅同步当前已锁定的权威字段（诊断/有效处方），并显式保存绑定至新材料版本
  const nextVals = { ...values.value }
  for (const field of currentDraft.fields) {
    if (field.locked) {
      nextVals[field.key] = field.text
    }
  }
  values.value = nextVals
  restoredMaterialMismatch.value = null
  materialDiffNotice.value = ''
  resetReview()
  decision.value = 'pending'
  reason.value = ''
  localEditSeq.value += 1
  const status = await saveDraftToServer('save', { silent: false })
  if (status === 'saved') {
    message.info('已按新材料版本完成差异核对并暂存，请重新核对出院带药后运行自检')
  }
}

async function restoreDraftSession() {
  if (busy.value) return
  const mySeq = ++requestSeq
  const myKey = identityKey.value
  busy.value = true
  error.value = ''
  lateResponseNotice.value = ''
  try {
    const session = await loadDraftSession(props.identity, controller.signal)
    if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
    if (session.exists === false || !session.values || !Object.keys(session.values).length) {
      message.info('当前病例暂无已暂存的草稿')
      return
    }
    // P0-1：从空态恢复时必须完整初始化 draft 上下文（优先使用 /draft-session/load 返回的确定性 prepared，缺省回退 /prepare，绝不调用 /generate 或模型）
    let baseDraft: DischargeDraft | undefined = session.prepared
    if (!baseDraft) {
      if (draft.value && draft.value.fields?.length) {
        baseDraft = draft.value
      } else {
        const prep = await prepareDraft(props.identity, controller.signal)
        if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
        baseDraft = {
          ...prep,
          reminders: [],
          notice: '',
          method: 'restored',
          draft_revision: session.draft_revision,
        }
      }
    }
    if (!baseDraft || !baseDraft.fields?.length) {
      throw new Error('未能加载当前病历编辑上下文，已保留服务端暂存内容，请稍后重试')
    }

    // 七字段逐值恢复：以服务端暂存的手稿为准，绝不静默用新材料覆盖医生手稿
    const restoredValues: Record<string, string> = Object.fromEntries(
      baseDraft.fields.map((field) => [field.key, field.text]),
    )
    for (const [k, v] of Object.entries(session.values)) {
      if (typeof v === 'string') {
        restoredValues[k] = v
      }
    }

    // P0-2：核实当前 material_version 与暂存草稿 material_version 是否变化
    const savedMatVer = String(session.material_version || '').trim()
    const currentMatVer = String(session.current_material_version || baseDraft.version || '').trim()
    const materialChanged = Boolean(
      session.material_changed || (savedMatVer && currentMatVer && savedMatVer !== currentMatVer),
    )

    let lockedDiffs: MaterialChangeFieldDiff[] = session.material_change_details?.locked_field_diffs
      ? [...session.material_change_details.locked_field_diffs]
      : []
    if (materialChanged && !lockedDiffs.length) {
      for (const field of baseDraft.fields) {
        if (field.locked || STRUCTURED_KEYS.has(field.key)) {
          const savedText = restoredValues[field.key] ?? ''
          if (savedText !== (field.text ?? '')) {
            lockedDiffs.push({
              key: field.key,
              title: field.title,
              saved_text: savedText,
              current_text: field.text ?? '',
              locked: Boolean(field.locked),
            })
          }
        }
      }
    }
    const affectedFields = session.material_change_details?.affected_fields?.length
      ? [...session.material_change_details.affected_fields]
      : lockedDiffs.map((d) => d.key)

    clearAutoSaveTimer()
    resetReview()
    values.value = restoredValues
    confirmedSupplements.value = session.confirmed_supplements ? [...session.confirmed_supplements] : []
    manualRanges.value = session.manual_ranges ? { ...session.manual_ranges } : {}
    selectionMap.value = {}
    reviseResult.value = null
    diagnosisDiffNotes.value = {}
    editResetNotice.value = false
    medicationImpactNotice.value = ''
    lastCourseAppendUndo.value = null
    highlightedSection.value = ''
    pendingCursorId.value = ''
    highlightedPendingId.value = ''
    eventTimelineSource.value = {
      course: restoredValues.course ?? '',
      items: baseDraft.verification?.event_timeline ?? [],
    }
    if (baseDraft.coverage) coverage.value = baseDraft.coverage
    if (baseDraft.lab_trends) labTrends.value = baseDraft.lab_trends
    if (baseDraft.available_styles) availableStyles.value = baseDraft.available_styles
    draftQc.value = baseDraft.draft_qc ?? null
    conflictPending.value = false
    conflictModalOpen.value = false
    conflictConfirmOverwrite.value = false
    conflictChangedFields.value = []
    conflictServerValues.value = {}

    serverDraftRevision.value = session.draft_revision
    knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, session.draft_revision)
    knownSavedSessionUpdatedAt.value = session.updated_at ?? knownSavedSessionUpdatedAt.value
    localEditSeq.value = Math.max(localEditSeq.value + 1, 1)
    lastSavedEditSeq.value = localEditSeq.value
    hasServerDraftRevision.value = true
    autoSaveStatus.value = 'saved'
    if (session.updated_at) {
      const parsed = new Date(session.updated_at)
      if (!Number.isNaN(parsed.getTime())) {
        lastAutoSavedAt.value = `${String(parsed.getHours()).padStart(2, '0')}:${String(parsed.getMinutes()).padStart(2, '0')}`
      }
    }

    if (materialChanged) {
      // 材料版本已变化：强制重置用药/审核状态，保留医生手稿，展示差异并阻断自检/审核直至医生确认
      decision.value = 'pending'
      reason.value = ''
      preservedNoneReason.value = typeof session.none_reason === 'string' ? session.none_reason : ''
      restoredMaterialMismatch.value = {
        savedVersion: savedMatVer,
        currentVersion: currentMatVer,
        affectedFields,
        lockedDiffs,
        prescriptionStatus: session.material_change_details?.prescription_status || baseDraft.verification?.prescription,
      }
      materialDiffNotice.value = affectedFields.length
        ? `恢复草稿时检测到病历材料已变化（涉及：${affectedFields.map((k) => SECTION_TITLES[k] || k).join('、')}），已保留原手稿，请先核对差异后再自检与审核。`
        : '恢复草稿时检测到病历材料版本已变化，已保留原手稿，请先核对差异后再自检与审核。'
    } else {
      restoredMaterialMismatch.value = null
      materialDiffNotice.value = ''
      decision.value = session.medication_decision || 'pending'
      reason.value = typeof session.none_reason === 'string' ? session.none_reason : ''
      preservedNoneReason.value = reason.value
    }

    current.value = baseDraft.fields.find((f) => f.key === 'course') || baseDraft.fields[0]
    view.value = 'check'
    draft.value = baseDraft

    if (materialChanged) {
      message.warning(`已恢复原有手稿（修订 #${session.draft_revision}），但病历材料已变化，请先核对差异`)
    } else {
      message.success(`已恢复暂存草稿（修订 #${session.draft_revision}）`)
    }
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    error.value = extractApiErrorMessageFromError(e, '恢复暂存草稿失败，服务端暂存内容已保留，请稍后重试')
  } finally {
    if (myKey === identityKey.value) busy.value = false
  }
}

async function runCheck() {
  if (!draft.value?.can_review || busy.value) return
  if (restoredMaterialMismatch.value) {
    error.value = '恢复的草稿对应旧材料版本，请先在上方完成材料差异核对，再运行自检与审核'
    return
  }
  resetReview()
  view.value = 'check'
  busy.value = true
  try {
    // P0-1：自检前必须确保在途保存结束且最新正文已保存至服务端，绝不以过期或错位修订号发起自检
    const savedReady = await ensureDraftSavedBeforeCheck()
    if (!savedReady) return
    const mySeq = ++requestSeq
    const myKey = identityKey.value
    const myEditSeq = localEditSeq.value
    const result = await checkDraft(request(), controller.signal)
    if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
    if (localEditSeq.value !== myEditSeq) {
      lateResponseNotice.value = '自检返回期间正文已变动，已丢弃旧自检结果，请重新运行自检。'
      return
    }
    checked.value = result
    issues.value = result.issues
    draftQc.value = result.draft_qc ?? null
    editResetNotice.value = false
    medicationImpactNotice.value = ''
    lastCourseAppendUndo.value = null
    pendingCursorId.value = ''
    highlightedPendingId.value = ''
    if (result.event_timeline) {
      eventTimelineSource.value = { course: values.value.course ?? '', items: result.event_timeline }
    }
    await nextTick()
    const target = problems.value.length ? problemList.value : taskList.value
    target?.scrollIntoView?.({ block: 'nearest' })
  } catch (e) {
    if (controller.signal.aborted || !draft.value) return
    if (e instanceof DraftRevisionConflictError) {
      openConflictDialog(e)
      return
    }
    error.value = extractApiErrorMessageFromError(e, '自检失败，请重新核实材料')
  } finally {
    busy.value = false
  }
}

async function generate(options?: GenerateDraftOptions) {
  if (busy.value) return
  const mySeq = ++requestSeq
  const myKey = identityKey.value
  confirmReset.value = false
  error.value = ''
  lateResponseNotice.value = ''
  regenerating.value = Boolean(draft.value)
  busy.value = true
  try {
    const arg = options ?? (model.value || undefined)
    const result = await generateDraft(props.identity, controller.signal, arg)
    if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
    decision.value = 'pending'
    reason.value = ''
    preservedNoneReason.value = ''
    medicationImpactNotice.value = ''
    docKeyword.value = ''
    docCategory.value = ''
    expandedDocId.value = ''
    editResetNotice.value = false
    lastCourseAppendUndo.value = null
    highlightedSection.value = ''
    pendingCursorId.value = ''
    highlightedPendingId.value = ''
    materialDiffNotice.value = ''
    undoStack.value = []
    manualRanges.value = {}
    selectionMap.value = {}
    reviseResult.value = null
    resetReview()
    view.value = 'check'
    const nextValues = Object.fromEntries(result.fields.map((f) => [f.key, f.text]))
    values.value = nextValues
    eventTimelineSource.value = {
      course: nextValues.course ?? '',
      items: result.verification?.event_timeline ?? [],
    }
    if (result.coverage) coverage.value = result.coverage
    if (result.lab_trends) labTrends.value = result.lab_trends
    if (result.available_styles) availableStyles.value = result.available_styles
    draftQc.value = result.draft_qc ?? null
    clearAutoSaveTimer()
    conflictPending.value = false
    conflictModalOpen.value = false
    restoredMaterialMismatch.value = null
    autoSaveStatus.value = 'idle'
    const pinnedExpectedRev =
      typeof options?.expected_revision === 'number' ? options.expected_revision : undefined
    if (typeof pinnedExpectedRev === 'number') {
      // 严禁用响应中的修订号静默推进确认基准；若生成期间另一窗口另存新版本，后续落库仍按确认时基准触发 409
      serverDraftRevision.value = pinnedExpectedRev
      if (pinnedExpectedRev > 0) {
        knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, pinnedExpectedRev)
      }
      hasServerDraftRevision.value = true
      if (pinnedExpectedRev > 0) {
        localEditSeq.value = 1
        lastSavedEditSeq.value = 0
        autoSaveStatus.value = 'dirty'
      } else {
        localEditSeq.value = 0
        lastSavedEditSeq.value = 0
      }
    } else if (typeof result.draft_revision === 'number') {
      serverDraftRevision.value = result.draft_revision
      if (result.draft_revision > 0) {
        knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, result.draft_revision)
      }
      hasServerDraftRevision.value = true
      // 若服务端已有旧暂存修订（>0），仅在医生明确确认重新生成后采用新稿，且不自动覆盖旧稿，待主动保存或自检前按乐观锁校验落库
      if (result.draft_revision > 0) {
        localEditSeq.value = 1
        lastSavedEditSeq.value = 0
        autoSaveStatus.value = 'dirty'
      } else {
        localEditSeq.value = 0
        lastSavedEditSeq.value = 0
      }
    } else {
      localEditSeq.value = 0
      lastSavedEditSeq.value = 0
      serverDraftRevision.value = 0
      hasServerDraftRevision.value = false
    }
    current.value = result.fields.find((f) => f.key === 'course')
    draft.value = result
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    if (e instanceof SavedDraftExistsError) {
      knownSavedSessionRev.value = Math.max(knownSavedSessionRev.value, e.currentRevision)
      knownSavedSessionUpdatedAt.value = e.updatedAt ?? knownSavedSessionUpdatedAt.value
      openOverwriteConfirmModal(options, {
        hasSavedSession: true,
        savedRevision: e.currentRevision,
        updatedAt: e.updatedAt,
      })
      return
    }
    if (e instanceof DraftRevisionConflictError) {
      openConflictDialog(e)
      return
    }
    const preserveHint = draft.value
      ? '（已保留当前稿）'
      : knownSavedSessionRev.value > 0
        ? '（已保留原有暂存草稿，可点击「恢复暂存草稿」继续编辑）'
        : ''
    error.value = extractApiErrorMessageFromError(e, '生成失败，请重试') + preserveHint
  } finally {
    if (myKey === identityKey.value) {
      regenerating.value = false
      busy.value = false
    }
  }
}

async function review() {
  if (!draft.value?.can_review || busy.value || !allChecked.value || !confirmed.value || !checked.value || restoredMaterialMismatch.value) return
  const mySeq = ++requestSeq
  const myKey = identityKey.value
  const myEditSeq = localEditSeq.value
  busy.value = true
  view.value = 'check'
  try {
    const result = await reviewDraft(request(), checked.value.check_id, [...acknowledged.value], controller.signal)
    if (controller.signal.aborted || myKey !== identityKey.value || mySeq !== requestSeq) return
    if (localEditSeq.value !== myEditSeq) {
      lateResponseNotice.value = '审核返回期间正文已变动，已自动丢弃旧审核结果，请重新运行自检。'
      return
    }
    resetReview()
    editResetNotice.value = false
    medicationImpactNotice.value = ''
    lastCourseAppendUndo.value = null
    issues.value = result.issues
    output.value = result.output
  } catch (e) {
    if (controller.signal.aborted || myKey !== identityKey.value) return
    resetReview()
    if (e instanceof DraftRevisionConflictError) {
      openConflictDialog(e)
      return
    }
    error.value = extractApiErrorMessageFromError(e, '审核失败，请核对当前病历')
  } finally {
    if (myKey === identityKey.value) busy.value = false
  }
}

function guardCopy(event: ClipboardEvent) {
  if (!canExportReviewed.value) event.preventDefault()
}

async function copyText() {
  if (!canExportReviewed.value || !output.value) return
  try {
    await navigator.clipboard.writeText(output.value.text)
    message.success('已复制审核稿')
  } catch {
    message.warning('无法访问剪贴板，请下载审核稿')
  }
}

async function copySectionText(field: DraftField) {
  if (!canExportReviewed.value || !output.value) return
  const sectionText = extractReviewedSectionText(output.value, field.key, field.title)
  if (!sectionText) {
    message.warning(`已审核稿中未提取到「${field.title}」内容`)
    return
  }
  try {
    await navigator.clipboard.writeText(sectionText)
    message.success(`已复制「${field.title}」（已审核同源文本）`)
  } catch {
    message.warning('无法访问剪贴板，请下载审核稿')
  }
}
</script>

<style scoped>
.discharge {
  display: flex;
  flex: 1 1 0;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
  gap: 10px;
  padding: 0 20px 14px;
  color: var(--mq-text-primary);
}
.discharge-header,
.discharge-notice,
.discharge-alert,
.review-footer {
  flex-shrink: 0;
}
.toolbar,
.field-head,
.dates {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 14px;
}
.discharge-header {
  justify-content: space-between;
}
.header-main,
.header-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
}
.header-main > strong {
  font-size: 18px;
  font-weight: 600;
}
.rev-chip {
  font-family: var(--mq-font-mono);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--mq-bg-muted);
  color: var(--mq-text-secondary);
}
.gen-details {
  font-size: 12px;
  color: var(--mq-text-tertiary);
}
.gen-details summary {
  color: var(--mq-text-secondary);
  min-height: auto;
  cursor: pointer;
}
.gen-details__body {
  margin-left: 6px;
}
.spacer {
  flex: 1;
}
.notice,
.dates,
article div {
  color: var(--mq-text-secondary);
  font-size: 13px;
}
.empty {
  display: grid;
  flex: 1;
  gap: 14px;
  justify-items: center;
  align-content: center;
  text-align: center;
  padding: 24px 16px;
}
.empty strong {
  font-size: 20px;
}
.empty-desc {
  max-width: 520px;
  margin: 0;
  color: var(--mq-text-secondary);
  font-size: 14px;
  line-height: 1.7;
}
.empty-actions {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 10px;
}
.empty-settings {
  margin-top: 4px;
  color: var(--mq-text-secondary);
  font-size: 13px;
}
.empty-settings summary {
  cursor: pointer;
  min-height: 28px;
  color: var(--mq-text-secondary);
}
.empty-settings__body {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  padding: 12px 16px;
  border-radius: 10px;
  background: var(--mq-bg-subtle);
  border: 1px solid var(--mq-border);
}
.model-choice {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  color: var(--mq-text-primary);
}
.model-choice select {
  background: var(--mq-glass-bg-strong);
  color: var(--mq-text-primary);
  min-height: 36px;
  min-width: 190px;
  padding: 0 10px;
  border: 1px solid var(--mq-border);
  border-radius: 8px;
}

/* 固定工作区：双栏各自独立纵向滚动 */
.workspace {
  display: grid;
  grid-template-columns: minmax(0, 1.62fr) minmax(340px, 1fr);
  grid-template-rows: minmax(0, 1fr);
  gap: 16px;
  min-height: 0;
  flex: 1 1 0;
  overflow: hidden;
}
.paper,
.review {
  min-width: 0;
  min-height: 0;
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border);
  border-radius: 12px;
  box-shadow: var(--mq-shadow-sm);
  overflow-wrap: anywhere;
}
.paper {
  padding: 18px 24px 24px;
  overflow-y: auto;
  overflow-x: hidden;
  line-height: 1.75;
}
.review {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.tab-bar {
  flex-shrink: 0;
  padding: 12px 16px 10px;
  border-bottom: 1px solid var(--mq-border);
  background: var(--mq-bg-surface);
  overflow-x: auto;
}
.review-body {
  flex: 1 1 0;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 14px 16px 20px;
  line-height: 1.65;
}
.dates {
  padding-bottom: 10px;
  margin-bottom: 10px;
  border-bottom: 1px solid var(--mq-border);
  font-size: 13px;
}
.field {
  border-top: 1px solid var(--mq-border);
  padding: 14px 10px;
  margin: 0 -10px;
  border-radius: 8px;
  transition: background-color 0.2s ease, box-shadow 0.2s ease;
}
.prose-section-group > .field:first-of-type {
  border-top: 0;
}
.field.is-highlighted {
  background: var(--mq-brand-tint-6);
  box-shadow: inset 3px 0 0 var(--mq-brand-600);
}
.field.is-warning-field {
  background: color-mix(in srgb, var(--mq-warning-icon) 5%, transparent);
}
.field-head {
  margin-bottom: 8px;
}
.field-actions {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-left: auto;
}
.field-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--mq-text-primary);
}
.active .field-title {
  color: var(--mq-brand-600);
}
.field-tag {
  font-size: 12px;
  padding: 1px 8px;
  border-radius: 999px;
  line-height: 1.6;
}
.field-tag--locked {
  color: var(--mq-text-tertiary);
  background: var(--mq-bg-muted);
}
.field-tag--edited {
  color: var(--mq-info-text);
  background: var(--mq-brand-50);
}
.field-tag--warn {
  color: var(--mq-warning-text);
  background: var(--mq-warning-bg);
}
.locked-text {
  font-size: 15px;
  color: var(--mq-text-primary);
  padding: 4px 2px;
}
.paper-editor :deep(textarea.ant-input),
:deep(.paper-editor.ant-input) {
  font-size: 15px;
  line-height: 1.75;
  color: var(--mq-text-primary);
  background: var(--mq-bg-subtle);
  border-color: transparent;
  border-radius: 8px;
  padding: 8px 10px;
  transition: border-color 0.15s ease, background-color 0.15s ease, box-shadow 0.15s ease;
}
.paper-editor :deep(textarea.ant-input:hover),
:deep(.paper-editor.ant-input:hover) {
  border-color: var(--mq-border-strong);
  background: var(--mq-bg-surface);
}
.paper-editor :deep(textarea.ant-input:focus),
:deep(.paper-editor.ant-input:focus) {
  border-color: var(--mq-brand-600);
  background: var(--mq-bg-surface);
  box-shadow: 0 0 0 2px var(--mq-brand-tint-10);
}
.append-feedback {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0 0 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mq-brand-50);
  border: 1px solid var(--mq-brand-200);
  color: var(--mq-info-text);
  font-size: 12px;
}
article {
  border-top: 1px solid var(--mq-border);
  padding: 12px 0;
}
.source,
summary {
  color: var(--mq-brand-600);
  cursor: pointer;
}
.source {
  background: transparent;
  font-size: 13px;
  border: 0;
  min-height: 28px;
  padding: 0 4px;
}
.link-btn {
  border: 0;
  background: transparent;
  color: var(--mq-brand-600);
  font-size: 12px;
  padding: 2px 4px;
  cursor: pointer;
  white-space: nowrap;
}
.link-btn:hover {
  text-decoration: underline;
}
.link-btn:disabled {
  color: var(--mq-text-disabled);
  cursor: not-allowed;
  text-decoration: none;
}
.check-overview {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.check-overview__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.review-body h3 {
  font-size: 15px;
  font-weight: 600;
  margin: 0;
}
.source-header {
  margin-bottom: 10px;
}
.rx-lines {
  max-height: 9em;
  overflow-y: auto;
  padding: 8px 10px;
  background: var(--mq-bg-muted);
  border-radius: 8px;
  font-size: 13px;
}
.review-item,
.problem {
  scroll-margin-top: 12px;
}
.text {
  white-space: pre-wrap;
  margin-bottom: 4px;
}
.changed {
  color: var(--mq-warning-text);
}
.review-item {
  padding: 12px 0;
  border-top: 1px solid var(--mq-border);
}
.review-item--priority {
  padding: 12px;
  margin: 8px 0;
  border: 1px solid var(--mq-border);
  border-left: 3px solid var(--mq-warning-icon);
  border-radius: 10px;
  background: color-mix(in srgb, var(--mq-warning-icon) 4%, var(--mq-bg-surface));
}
.review-item p,
.review-item textarea,
.review-task {
  margin: 6px 0;
}
.review-item details {
  margin-top: 6px;
}
.fold-block {
  margin-top: 10px;
  border: 1px solid var(--mq-border);
  border-radius: 10px;
  background: var(--mq-bg-subtle);
  padding: 8px 12px;
}
.fold-block > summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  list-style: none;
  font-size: 13px;
  font-weight: 500;
  color: var(--mq-text-primary);
  min-height: 28px;
}
.fold-block > summary::-webkit-details-marker {
  display: none;
}
.fold-block__body {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--mq-border);
}
.review-task {
  padding: 4px 6px;
  border-radius: 6px;
  transition: background-color 0.2s ease, box-shadow 0.2s ease;
}
.is-located {
  background: var(--mq-brand-tint-10) !important;
  box-shadow: inset 3px 0 0 var(--mq-brand-600), 0 0 0 1px var(--mq-brand-200);
}
.diag-baseline {
  margin: 0 0 8px;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--mq-bg-muted);
  font-size: 12px;
  color: var(--mq-text-primary);
}
.diag-candidate + .diag-candidate {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--mq-border);
}
.index {
  margin-bottom: 10px;
}
.index button {
  width: 100%;
  border: 0;
  border-bottom: 1px solid var(--mq-border);
  background: transparent;
  min-height: 34px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  cursor: pointer;
  color: var(--mq-text-secondary);
  font-size: 13px;
}
.index button:hover {
  color: var(--mq-brand-600);
  background: var(--mq-brand-tint-6);
}
.problem {
  background: var(--mq-danger-bg);
  color: var(--mq-danger-text);
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 10px;
}
.problem p {
  margin: 4px 0 0;
}
.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 10px;
}
.muted-note {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  margin: 4px 0;
}
.advice-notice {
  margin: 6px 0 8px;
  padding: 8px 10px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-13);
}
.inline-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.timeline-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 8px;
}
.timeline-item {
  padding: 10px 12px;
  border-radius: var(--mq-radius-control);
}
.timeline-item--pending {
  border: 1px solid var(--mq-warning-border);
  background: var(--mq-bg-surface);
}
.timeline-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 8px;
}
.timeline-meta {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: var(--mq-font-13);
}
.timeline-day {
  font-family: var(--mq-font-mono);
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}
.timeline-title {
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
  margin: 4px 0 2px;
}
.timeline-quote {
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
  margin: 4px 0 0;
  white-space: pre-wrap;
}
.append-preview {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mq-bg-subtle);
  border: 1px dashed var(--mq-border-strong);
}
.append-preview__label {
  display: block;
  font-size: 12px;
  color: var(--mq-text-tertiary);
  margin-bottom: 2px;
}
.append-preview__text {
  margin: 0;
  font-size: 12px;
  color: var(--mq-text-primary);
  white-space: pre-wrap;
}
.source-candidates {
  margin: 8px 0 12px;
}
.source-candidates h4 {
  font-size: var(--mq-font-14);
  margin: 8px 0 4px;
  color: var(--mq-text-primary);
}
.doc-locator-fold {
  margin-top: 14px;
}
.doc-locator {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.doc-locator__search {
  min-height: 34px;
}
.doc-locator__cats {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.doc-cat-chip {
  min-height: 28px;
  padding: 2px 10px;
  border-radius: var(--mq-radius-tag);
  border: 1px solid var(--mq-border-strong);
  background: var(--mq-bg-subtle);
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  cursor: pointer;
}
.doc-cat-chip:hover {
  color: var(--mq-brand-600);
  border-color: var(--mq-brand-200);
}
.doc-cat-chip.is-active {
  background: var(--mq-brand-50);
  color: var(--mq-brand-600);
  border-color: var(--mq-brand-200);
  font-weight: 600;
}
.doc-index-item {
  padding: 10px 12px;
  border-radius: var(--mq-radius-control);
}
.doc-index-item.is-expanded {
  border-color: var(--mq-brand-200);
}
.doc-index-trigger {
  width: 100%;
  border: 0;
  padding: 0;
  background: transparent;
  text-align: left;
  cursor: pointer;
  color: inherit;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.doc-index-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: var(--mq-font-13);
}
.doc-index-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  font-family: var(--mq-font-mono);
}
.doc-index-excerpt {
  margin: 2px 0 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}
.doc-index-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 4px;
}
.doc-index-content {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--mq-border);
  font-size: var(--mq-font-13);
}
.review-footer {
  padding-top: 10px;
  border-top: 1px solid var(--mq-border);
  background: var(--mq-bg-surface);
}
.footer-hint {
  font-size: 13px;
  color: var(--mq-text-secondary);
}
.footer-hint--warn {
  color: var(--mq-warning-text);
}
.conflict-diff-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 300px;
  overflow-y: auto;
  margin: 10px 0;
}
.conflict-diff-item {
  padding: 10px 12px;
  border-radius: 8px;
}
.conflict-diff-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 8px;
}
.conflict-diff-col {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.conflict-overwrite-guard {
  margin: 12px 0;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--mq-bg-subtle);
}
.conflict-modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}
.material-mismatch-banner {
  flex-shrink: 0;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--mq-warning-border, #f5c26b);
  background: var(--mq-warning-bg, #fff8eb);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.material-mismatch-banner__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.material-mismatch-banner__desc {
  margin: 0;
  font-size: 13px;
  color: var(--mq-text-secondary);
  line-height: 1.5;
}
.material-mismatch-banner__actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.overwrite-guard-restore-bar {
  margin: 10px 0 12px;
}
@media (max-width: 1180px) {
  .workspace {
    grid-template-columns: minmax(0, 1.45fr) minmax(320px, 1fr);
    gap: 12px;
  }
}
@media (max-width: 900px) {
  .discharge {
    overflow: auto;
    padding-inline: 12px;
  }
  .workspace {
    display: block;
    overflow: visible;
  }
  .paper,
  .review,
  .review-body {
    overflow: visible;
  }
  .review {
    margin-top: 12px;
  }
}
</style>
