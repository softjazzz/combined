<template>
  <section
    ref="panelRootRef"
    class="pp-shell"
    :class="{ 'pp-shell--compact': compact }"
    data-testid="patient-panorama-panel"
  >
    <!-- 骨架首次加载态 -->
    <template v-if="skeletonLoading && !skeleton">
      <div class="pp-hero" data-testid="panorama-skeleton-loading">
        <div class="pp-hero__top">
          <span class="pp-hero__badge">
            <Sparkles :size="13" aria-hidden="true" />
            AI 病历速读
          </span>
          <span class="pp-status-pill">
            <span class="pp-spinner-dot" aria-hidden="true" />
            正在读取病历骨架…
          </span>
        </div>
        <div class="pp-hero__skeleton-lines">
          <div class="pp-hero__shimmer pp-hero__shimmer--lg" />
          <div class="pp-hero__shimmer pp-hero__shimmer--md" />
          <div class="pp-hero__shimmer pp-hero__shimmer--sm" />
        </div>
      </div>
    </template>

    <!-- 骨架加载失败 / 权限拒绝 -->
    <div
      v-else-if="skeletonError && !skeleton"
      class="pp-state-box pp-state-box--error"
      role="alert"
      data-testid="panorama-skeleton-error"
    >
      <div>
        <h3 class="pp-state-box__title">无法加载 AI 病历速读</h3>
        <p class="pp-state-box__desc">{{ skeletonError }}</p>
      </div>
      <button
        type="button"
        class="pp-retry-btn"
        @click="reloadAll"
      >
        重新加载
      </button>
    </div>

    <!-- 主内容 -->
    <template v-else-if="skeleton">
      <!-- 1. V7.1 液态玻璃主卡（Hero）：状态行 + 一句话总览（或生成入口）+ 四个核心指标 -->
      <header class="pp-hero" data-testid="panorama-hero">
        <div class="pp-hero__top">
          <span class="pp-hero__badge">
            <Sparkles :size="13" aria-hidden="true" />
            AI 病历速读
          </span>
          <div class="pp-hero__controls">
            <span class="pp-status-pill" data-testid="panorama-status-pill">
              <span
                v-if="isAiGenerating"
                class="pp-spinner-dot"
                aria-hidden="true"
              />
              <span
                v-else
                class="pp-status-dot"
                :class="statusDotClass"
                aria-hidden="true"
              />
              {{ statusPillText }}
            </span>
            <button
              v-if="showForceRefreshBtn"
              type="button"
              class="pp-hero__action-btn"
              :disabled="summaryLoading"
              data-testid="panorama-force-refresh-btn"
              @click="triggerSummary(true)"
            >
              重新提炼
            </button>
          </div>
        </div>

        <div class="pp-hero__main">
          <div class="pp-hero__lead">
            <!-- 降级提示条：failed / privacy_blocked / unavailable -->
            <div
              v-if="isDegradedState"
              class="pp-hero__degraded-bar"
              data-testid="panorama-degraded-bar"
            >
              <span>{{ degradedMessage }}</span>
              <button
                v-if="effectiveSummaryStatus === 'failed'"
                type="button"
                class="pp-hero__action-btn pp-hero__action-btn--solid"
                :disabled="summaryLoading"
                data-testid="panorama-retry-summary-btn"
                @click="triggerSummary(false)"
              >
                重试提炼
              </button>
            </div>
            <p
              v-else-if="aiSummary?.one_line_summary && !summaryLoading"
              class="pp-hero__summary"
              data-testid="panorama-one-line-summary"
            >
              {{ aiSummary.one_line_summary }}
            </p>
            <div
              v-else-if="isPendingManualTrigger"
              class="pp-hero__manual-trigger"
              data-testid="panorama-manual-trigger"
            >
              <div class="pp-hero__manual-copy">
                <p class="pp-hero__manual-title">病历骨架与质控断链已就绪</p>
                <p class="pp-hero__manual-desc">生成后可看一句话总览、诊断依据和三类角色汇报稿</p>
              </div>
              <button
                type="button"
                class="pp-hero__generate-btn"
                :disabled="summaryLoading"
                data-testid="panorama-generate-btn"
                @click="triggerSummary(false)"
              >
                <Sparkles :size="15" aria-hidden="true" />
                <span>生成 AI 速读</span>
                <small>约 15 秒</small>
              </button>
            </div>
            <div v-else class="pp-hero__skeleton-lines" data-testid="panorama-summary-shimmer">
              <div class="pp-hero__shimmer pp-hero__shimmer--lg" />
              <div class="pp-hero__shimmer pp-hero__shimmer--md" />
              <div class="pp-hero__shimmer pp-hero__shimmer--sm" />
              <p v-if="showSlowHint" class="pp-hero__slow-hint">
                文书较多，AI 仍在提炼中，可先浏览下方结构化诊断、关键节点与质控断链。
              </p>
            </div>
          </div>

          <dl class="pp-hero__metrics" aria-label="病历核心指标">
            <div class="pp-hero__metric">
              <dt class="pp-hero__metric-label">住院</dt>
              <dd class="pp-hero__metric-value">
                {{ skeleton.header.hospitalization_days }}<span class="pp-hero__metric-unit">天</span>
              </dd>
            </div>
            <div class="pp-hero__metric">
              <dt class="pp-hero__metric-label">文书</dt>
              <dd class="pp-hero__metric-value">
                {{ skeleton.header.document_count }}<span class="pp-hero__metric-unit">份</span>
              </dd>
            </div>
            <div class="pp-hero__metric">
              <dt class="pp-hero__metric-label">诊断</dt>
              <dd class="pp-hero__metric-value">
                {{ diagnosisNodes.length }}<span class="pp-hero__metric-unit">个</span>
              </dd>
            </div>
            <div class="pp-hero__metric" data-testid="panorama-metric-defects">
              <dt class="pp-hero__metric-label">
                <span
                  v-if="confirmedDefectCount !== null && confirmedDefectCount > 0"
                  class="pp-hero__defect-dot"
                  aria-hidden="true"
                />
                质控断链
              </dt>
              <dd class="pp-hero__metric-value">
                <template v-if="confirmedDefectCount === null">—</template>
                <template v-else>
                  {{ confirmedDefectCount }}<span class="pp-hero__metric-unit">项</span>
                </template>
              </dd>
            </div>
          </dl>
        </div>
      </header>

      <!-- 2. 吸顶分区导航 -->
      <nav class="pp-anchors" aria-label="速读分区" data-testid="panorama-anchor-nav">
        <button
          v-for="anchor in anchorItems"
          :key="anchor.key"
          type="button"
          class="pp-anchor"
          :class="{ 'is-active': activeAnchor === anchor.key }"
          :data-testid="`panorama-anchor-${anchor.key}`"
          @click="scrollToSection(anchor.key)"
        >
          {{ anchor.label }}
          <em
            v-if="anchor.count !== null"
            class="pp-anchor__count"
            :class="{ 'is-alert': anchor.alert }"
          >{{ anchor.count }}</em>
        </button>
        <span class="pp-anchors__notice">
          <Info :size="12" aria-hidden="true" />
          {{ noticeText }}
        </span>
      </nav>

      <!-- 材料准备只依赖病例授权，未生成速读时仍可进入。 -->
      <MdtSetupModal
        v-if="skeleton.can_prepare_mdt && mdtOpen"
        :open="mdtOpen"
        :case-ref="skeleton.case_ref"
        :regeneration="regeneration"
        :window-error="windowError"
        @update:open="closeSetup"
        @review="review"
      />
      <div
        v-if="skeleton.can_prepare_mdt && (!showRoleCard || isDegradedState || isAiGenerating)"
        class="pp-mdt-strip"
      >
        <div class="pp-mdt-strip__copy">
          <span class="pp-mdt-strip__badge">MDT 会诊</span>
          <span class="pp-mdt-strip__text">可直接基于当前完整病历整理结构化多学科讨论材料，无需等待 AI 速读</span>
        </div>
        <button
          type="button"
          class="pp-mdt-strip__btn"
          data-testid="mdt-prepare"
          @click="openMdt"
        >
          MDT 讨论材料
        </button>
      </div>
      <!-- 3a. 未生成时的汇报稿占位条：告诉用户三类汇报稿在生成后可用 -->
      <div
        v-if="isPendingManualTrigger"
        class="pp-role-pending"
        data-testid="panorama-role-pending"
      >
        <span class="pp-role-pending__label">角色汇报稿</span>
        <span
          v-for="tab in ROLE_TABS"
          :key="tab.key"
          class="pp-role-pending__chip"
        >{{ tab.label }}</span>
        <span class="pp-role-pending__hint">生成 AI 速读后可用</span>
      </div>

      <!-- 3. 角色汇报卡：生成后紧跟主卡；未生成时只显示上面的占位条 -->
      <section
        v-if="showRoleCard"
        ref="roleSectionRef"
        class="pp-glass-card pp-role-card"
        data-testid="panorama-role-card"
      >
        <div class="pp-role-head">
          <div class="pp-role-tabs" role="tablist" aria-label="临床角色视角">
            <button
              v-for="tab in ROLE_TABS"
              :key="tab.key"
              type="button"
              role="tab"
              class="pp-role-tab"
              :class="{ 'is-active': activeRole === tab.key }"
              :aria-selected="activeRole === tab.key"
              :disabled="isDegradedState"
              :data-testid="`role-tab-${tab.key}`"
              @click="activeRole = tab.key"
            >
              {{ tab.label }}
            </button>
          </div>
          <button
            v-if="skeleton.can_prepare_mdt && activeRole === 'mdt' && !isDegradedState && !isAiGenerating"
            type="button"
            class="mq-btn"
            data-testid="mdt-prepare"
            @click="openMdt"
          >
            MDT 讨论材料
          </button>
          <span
            v-if="isDegradedState"
            class="pp-role-unavailable-hint"
            data-testid="panorama-role-unavailable"
          >
            角色汇报卡需 AI 提炼，当前不可用
          </span>
          <button
            type="button"
            class="pp-copy-btn"
            :disabled="!canCopyRoleReport"
            data-testid="panorama-copy-role-btn"
            @click="copyCurrentRoleReport"
          >
            <Check v-if="copied" :size="14" aria-hidden="true" />
            <Copy v-else :size="14" aria-hidden="true" />
            <span>{{ copied ? '已复制纯文本' : '复制纯文本' }}</span>
          </button>
        </div>

        <div v-if="activeRoleColumns" class="pp-role-cols" data-testid="panorama-role-columns">
          <div
            v-for="col in activeRoleColumns"
            :key="col.label"
            class="pp-role-col"
            :class="{ 'pp-role-col--risk': col.risk }"
          >
            <span class="pp-role-col__label">
              <i v-if="col.risk" class="pp-role-col__dot" aria-hidden="true" />
              {{ col.label }}
            </span>
            <p v-if="col.kind === 'text'" class="pp-role-col__text">
              {{ col.text || '暂无内容' }}
            </p>
            <ul v-else class="pp-role-points">
              <li
                v-for="(pt, pIdx) in col.points"
                :key="pIdx"
                class="pp-role-point"
              >
                <span class="pp-role-point__text">{{ pt.text }}</span>
                <button
                  v-for="docId in dedupeDocIds(pt.source_doc_ids)"
                  :key="docId"
                  type="button"
                  class="pp-doc-pill"
                  :class="docCategoryClass(docId)"
                  @click="openSourceDocument(docId)"
                >
                  <span>{{ resolveDocTitle(docId) }}</span>
                  <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                </button>
              </li>
              <li v-if="col.points.length === 0" class="pp-role-col__text">暂无内容</li>
            </ul>
          </div>
        </div>

        <div v-else-if="isAiGenerating" class="pp-role-cols" data-testid="panorama-role-shimmer">
          <div v-for="n in 3" :key="n" class="pp-role-col">
            <div class="pp-skeleton-bar" style="width: 34%" />
            <div class="pp-skeleton-bar" style="width: 92%" />
            <div class="pp-skeleton-bar" style="width: 74%" />
          </div>
        </div>
      </section>

      <!-- 4. 两栏：左「诊断演变 + 关键转折」，右「质控断链」（宽屏吸顶） -->
      <div class="pp-split">
        <div class="pp-split__main">
          <section
            ref="diagnosisSectionRef"
            class="pp-glass-card"
            data-testid="panorama-diagnosis-card"
          >
            <div class="pp-section-head">
              <h3 class="pp-section-title">诊断演变</h3>
              <span class="pp-section-meta">{{ diagnosisMetaText }}</span>
            </div>

            <ol v-if="diagnosisNodes.length > 0" class="pp-diag-list">
              <li
                v-for="(node, idx) in diagnosisNodes"
                :key="`${node.stageLabel}-${node.diagnosis}-${idx}`"
                class="pp-diag-item"
                :class="`is-${node.tone}`"
              >
                <span class="pp-diag-item__date">{{ node.shortDate || '—' }}</span>
                <span class="pp-diag-item__rail" aria-hidden="true"><i /></span>
                <div class="pp-diag-item__main">
                  <div class="pp-diag-item__line">
                    <span class="pp-diag-tag">{{ node.statusLabel || node.stageLabel }}</span>
                    <b class="pp-diag-item__name">{{ node.diagnosis }}</b>
                    <button
                      v-for="docId in node.sourceDocIds"
                      :key="docId"
                      type="button"
                      class="pp-doc-pill"
                      :class="docCategoryClass(docId)"
                      @click="openSourceDocument(docId)"
                    >
                      <span>{{ resolveDocTitle(docId) }}</span>
                      <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                    </button>
                  </div>
                  <p v-if="node.reasoning" class="pp-diag-item__reason">{{ node.reasoning }}</p>
                </div>
              </li>
            </ol>
            <div v-else class="pp-diag-empty">
              暂未从当前病历文书中提取到结构化诊断线索。
            </div>
          </section>

          <section
            ref="turningSectionRef"
            class="pp-glass-card"
            data-testid="panorama-turning-card"
          >
            <div class="pp-section-head">
              <h3 class="pp-section-title">关键转折</h3>
              <span class="pp-section-meta">{{ turningMetaText }}</span>
            </div>

            <ol v-if="turningDays.length > 0" class="pp-turning-list">
              <li
                v-for="item in turningDays"
                :key="item.dayKey"
                class="pp-turning-row"
                :class="{ 'has-defect': item.defectCount > 0, 'is-linked': linkedDayKey === item.dayKey }"
                :data-day-key="item.dayKey"
              >
                <div class="pp-day-block">
                  <small>{{ item.isUntimed ? '无日期' : 'DAY' }}</small>
                  <b>{{ item.dayNumberLabel }}</b>
                </div>
                <article class="pp-turning-card">
                  <div class="pp-turning-card__head">
                    <span class="pp-turning-card__date">{{ item.dateLabel }}</span>
                    <h4 v-if="item.headline" class="pp-turning-card__headline">
                      {{ item.headline }}
                    </h4>
                    <button
                      v-if="item.defectCount > 0"
                      type="button"
                      class="pp-defect-badge"
                      :class="{ 'is-active': linkedDayKey === item.dayKey }"
                      :data-testid="`day-defect-badge-${item.dayKey}`"
                      @click="toggleLinkByDay(item.dayKey)"
                    >
                      断链 {{ item.defectCount }}
                    </button>
                  </div>

                  <template v-if="item.mode === 'ai'">
                    <ul v-if="item.keyChanges.length > 0" class="pp-change-list">
                      <li v-for="(change, cIdx) in item.keyChanges" :key="cIdx">{{ change }}</li>
                    </ul>
                    <div v-if="item.sourceDocIds.length > 0" class="pp-doc-pills">
                      <button
                        v-for="docId in item.sourceDocIds"
                        :key="docId"
                        type="button"
                        class="pp-doc-pill"
                        :class="docCategoryClass(docId)"
                        @click="openSourceDocument(docId)"
                      >
                        <i class="pp-doc-pill__dot" aria-hidden="true" />
                        <span>{{ resolveDocTitle(docId) }}</span>
                        <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                      </button>
                    </div>
                  </template>

                  <template v-else>
                    <div
                      v-if="isAiGenerating"
                      class="pp-skeleton-bar"
                      style="width: 58%"
                      aria-hidden="true"
                    />
                    <div class="pp-doc-pills">
                      <button
                        v-for="ev in item.skeletonEvents"
                        :key="ev.event_id"
                        type="button"
                        class="pp-doc-pill"
                        :class="`pp-cat--${categoryTone(ev.category)}`"
                        :title="ev.category_label"
                        @click="openSourceDocument(ev.document_id, ev.document_type)"
                      >
                        <i class="pp-doc-pill__dot" aria-hidden="true" />
                        <span>{{ formatEventChipLabel(ev) }}</span>
                        <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                      </button>
                    </div>
                  </template>
                </article>
              </li>
            </ol>
            <div v-else class="pp-diag-empty">
              当前病历暂无可展示的时间节点。
            </div>

            <button
              v-if="skeleton.days.length > 0"
              type="button"
              class="pp-all-days-toggle"
              data-testid="panorama-all-days-toggle"
              @click="showAllDays = !showAllDays"
            >
              <span>{{ showAllDays ? '收起全部日期索引' : `展开全部 ${skeleton.days.length} 天索引（含未标注时间）` }}</span>
              <ChevronUp v-if="showAllDays" :size="14" aria-hidden="true" />
              <ChevronDown v-else :size="14" aria-hidden="true" />
            </button>

            <div
              v-if="showAllDays"
              class="pp-all-days-index"
              data-testid="panorama-all-days-index"
            >
              <div
                v-for="day in skeleton.days"
                :key="day.day_key"
                class="pp-index-day"
                :class="{ 'is-linked': linkedDayKey === day.day_key }"
                :data-index-day-key="day.day_key"
              >
                <div class="pp-index-day__head">
                  <span>{{ day.label }}（{{ day.events.length }} 份文书）</span>
                  <button
                    v-if="getDayDefectCount(day.day_key) > 0"
                    type="button"
                    class="pp-defect-badge"
                    :class="{ 'is-active': linkedDayKey === day.day_key }"
                    @click="toggleLinkByDay(day.day_key)"
                  >
                    断链 {{ getDayDefectCount(day.day_key) }}
                  </button>
                </div>
                <div class="pp-doc-pills">
                  <button
                    v-for="ev in day.events"
                    :key="ev.event_id"
                    type="button"
                    class="pp-doc-pill"
                    :class="`pp-cat--${categoryTone(ev.category)}`"
                    @click="openSourceDocument(ev.document_id, ev.document_type)"
                  >
                    <i class="pp-doc-pill__dot" aria-hidden="true" />
                    <span>{{ ev.title || ev.category_label }}</span>
                    <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                  </button>
                </div>
              </div>
            </div>
          </section>
        </div>

        <aside class="pp-split__side">
          <section
            ref="qcSectionRef"
            class="pp-glass-card pp-qc-card"
            data-testid="panorama-qc-card"
          >
            <div class="pp-section-head">
              <h3 class="pp-section-title">质控断链</h3>
              <div v-if="skeleton.qc_summary && qcDefects.length > 0" class="pp-qc-chips">
                <span class="pp-qc-chip pp-qc-chip--alert">确定问题 {{ skeleton.qc_summary.confirmed_defect_count }} 项</span>
                <span class="pp-qc-chip">已定位文书 {{ anchoredDefectCount }}</span>
                <span class="pp-qc-chip">未定位到文书 {{ missingDefectCount }}</span>
              </div>
              <span v-else-if="skeleton.qc_summary" class="pp-section-meta">已保存结果 · 只读</span>
            </div>

            <!-- 无已授权质控结果（绝不伪装成 0 缺陷） -->
            <div
              v-if="!skeleton.qc_summary"
              class="pp-qc-empty"
              data-testid="panorama-qc-unavailable"
            >
              <div class="pp-qc-empty__icon" aria-hidden="true">
                <ShieldAlert :size="20" />
              </div>
              <h4 class="pp-qc-empty__title">当前暂无已授权质控结果</h4>
              <p class="pp-qc-empty__desc">
                无权查看或尚未执行质控，不代表本病例没有问题
              </p>
            </div>

            <!-- 已执行质控且已确认断链为 0 -->
            <div
              v-else-if="qcDefects.length === 0"
              class="pp-qc-empty"
              data-testid="panorama-qc-zero"
            >
              <div class="pp-qc-empty__icon pp-qc-empty__icon--pass" aria-hidden="true">
                <ShieldCheck :size="20" />
              </div>
              <h4 class="pp-qc-empty__title">已完成质控 · 未发现已确认断链</h4>
              <p class="pp-qc-empty__desc">
                仅基于最近一次已保存质控结果，仍请结合临床人工复核
              </p>
            </div>

            <!-- 有质控断链：按文书类型分组，每项一行，点开看证据 -->
            <template v-else>
              <div
                v-for="group in defectGroups"
                :key="group.name"
                class="pp-qc-group"
              >
                <div class="pp-qc-group__head">
                  <b>{{ group.name }}</b>
                  <em>{{ group.items.length }}</em>
                </div>
                <article
                  v-for="defect in group.items"
                  :key="defect.key"
                  class="pp-defect-row"
                  :class="{
                    'is-open': expandedDefectKeys.has(defect.key),
                    'is-linked': isDefectHighlighted(defect),
                  }"
                  :data-testid="`qc-defect-card-${defect.rule_id}`"
                  @click="handleDefectCardClick(defect)"
                >
                  <div class="pp-defect-row__line">
                    <i class="pp-defect-row__mark" aria-hidden="true" />
                    <b class="pp-defect-row__title" :title="defect.shortTitle">{{ defect.shortTitle }}</b>
                    <span class="pp-defect-row__brief" :title="defect.brief">{{ expandedDefectKeys.has(defect.key) ? '' : defect.brief }}</span>
                    <button
                      v-if="!defect.isMissing && defect.primaryDocId"
                      type="button"
                      class="pp-doc-pill pp-defect-row__locate"
                      :data-testid="`locate-defect-${defect.rule_id}`"
                      @click.stop="openSourceDocument(defect.primaryDocId)"
                    >
                      <span>定位原文</span>
                      <span class="pp-doc-pill__arrow" aria-hidden="true">›</span>
                    </button>
                    <ChevronUp v-if="expandedDefectKeys.has(defect.key)" class="pp-defect-row__caret" :size="14" aria-hidden="true" />
                    <ChevronDown v-else class="pp-defect-row__caret" :size="14" aria-hidden="true" />
                  </div>
                  <div v-if="expandedDefectKeys.has(defect.key)" class="pp-defect-row__detail">
                    <p>{{ defect.finding || (defect.isMissing ? '无对应文书可定位' : '详见关联文书原文') }}</p>
                    <span class="pp-defect-row__meta">
                      规则 {{ defect.rule_id }} · {{ defect.isMissing ? '未定位到文书' : defect.anchorLabel }}
                    </span>
                  </div>
                </article>
              </div>
            </template>
          </section>
        </aside>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import {
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  Info,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from 'lucide-vue-next'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  buildPlainTextRoleReport,
  fetchPatientPanoramaSkeleton,
  formatPanoramaTimestamp,
  formatShortMonthDay,
  generatePatientPanoramaSummary,
  PANORAMA_NOTICE_TEXT,
  type PanoramaAiSummary,
  type PanoramaDayBucket,
  type PanoramaEvent,
  type PanoramaOpenDocumentPayload,
  type PanoramaQcDefect,
  type PanoramaRoleKey,
  type PanoramaSkeletonData,
  type PanoramaSourcedPoint,
  type PanoramaSummaryStatus,
} from '@/services/patient-panorama-service'
import './patient-panorama.css'
import MdtSetupModal from './MdtSetupModal.vue'
import { useMdtReviewWindow } from './useMdtReviewWindow'

const props = withDefaults(
  defineProps<{
    visitId: string
    instituteId?: string
    patientId?: string
    compact?: boolean
  }>(),
  {
    instituteId: '',
    patientId: '',
    compact: false,
  },
)

const emit = defineEmits<{
  'open-document': [payload: PanoramaOpenDocumentPayload]
}>()

const ROLE_TABS: Array<{ key: PanoramaRoleKey; label: string }> = [
  { key: 'handover', label: '交接班 · 1 分钟' },
  { key: 'chief_round', label: '主任查房' },
  { key: 'mdt', label: 'MDT 会诊' },
]

const KEY_EVENT_CATEGORIES = new Set([
  'admission',
  'surgery',
  'consultation',
  'rescue',
  'transfer',
  'discharge',
])

// 文书类别 → 来源标签前的小色块色调
const CATEGORY_TONES: Record<string, string> = {
  admission: 'admit',
  discharge: 'admit',
  surgery: 'op',
  rescue: 'rescue',
  transfer: 'transfer',
  consultation: 'consult',
  exam_lab: 'lab',
}

// 诊断状态 → 时间线样式：确诊/并发症实心蓝点，疑似空心点，已排除灰色删除线
const DIAG_STATUS_TONES: Record<string, string> = {
  confirmed: 'confirm',
  complication: 'confirm',
  suspected: 'suspect',
  ruled_out: 'ruled',
}

type AnchorKey = 'role' | 'diagnosis' | 'turning' | 'qc'

const DIAG_STATUS_LABELS: Record<string, string> = {
  suspected: '疑似',
  complication: '并发症',
  ruled_out: '已排除',
  confirmed: '确诊',
}

const DETERMINISTIC_STAGE_LABELS: Record<string, string> = {
  admission: '入院诊断',
  course: '病程诊断',
  discharge: '出院诊断',
}

const panelRootRef = ref<HTMLElement | null>(null)
const roleSectionRef = ref<HTMLElement | null>(null)
const diagnosisSectionRef = ref<HTMLElement | null>(null)
const turningSectionRef = ref<HTMLElement | null>(null)
const qcSectionRef = ref<HTMLElement | null>(null)
const skeleton = ref<PanoramaSkeletonData | null>(null)
const { mdtOpen, regeneration, windowError, setup: openMdt, closeSetup, review } = useMdtReviewWindow(
  () => skeleton.value?.can_prepare_mdt ? skeleton.value.case_ref : undefined,
)
const skeletonLoading = ref(false)
const skeletonError = ref('')

const summaryStatus = ref<PanoramaSummaryStatus>('pending')
const summaryLoading = ref(false)
const summaryErrorMessage = ref('')
const aiSummary = ref<PanoramaAiSummary | null>(null)
const generatedAt = ref<string | null>(null)
const noticeText = ref(PANORAMA_NOTICE_TEXT)

const activeRole = ref<PanoramaRoleKey>('handover')
const showAllDays = ref(false)
const linkedDayKey = ref<string | null>(null)
const linkedDefectKey = ref<string | null>(null)
const copied = ref(false)
const showSlowHint = ref(false)
const expandedDefectKeys = ref(new Set<string>())
const activeAnchor = ref<AnchorKey>('diagnosis')

let activeAbortController: AbortController | null = null
let requestEpoch = 0
let copyTimer: ReturnType<typeof setTimeout> | null = null
let slowHintTimer: ReturnType<typeof setTimeout> | null = null

function clearTimers() {
  if (copyTimer) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
  if (slowHintTimer) {
    clearTimeout(slowHintTimer)
    slowHintTimer = null
  }
}

function abortInFlight() {
  if (activeAbortController) {
    activeAbortController.abort()
    activeAbortController = null
  }
  if (slowHintTimer) {
    clearTimeout(slowHintTimer)
    slowHintTimer = null
  }
  showSlowHint.value = false
}

onBeforeUnmount(() => {
  abortInFlight()
  clearTimers()
  detachScrollSpy()
})

interface DocIndexEntry {
  title: string
  documentType: string
  dayKey: string
  dayIndex: number | null
  isUntimed: boolean
  category: string
  categoryLabel: string
}

const docIndexMap = computed(() => {
  const map = new Map<string, DocIndexEntry>()
  const days = skeleton.value?.days || []
  for (const day of days) {
    for (const ev of day.events) {
      if (!ev.document_id || map.has(ev.document_id)) continue
      map.set(ev.document_id, {
        title: ev.title || ev.category_label || '病历文书',
        documentType: ev.document_type || '',
        dayKey: day.day_key,
        dayIndex: day.day_index,
        isUntimed: day.is_untimed,
        category: ev.category || '',
        categoryLabel: ev.category_label || '',
      })
    }
  }
  return map
})

const dayBucketMap = computed(() => {
  const map = new Map<string, PanoramaDayBucket>()
  for (const day of skeleton.value?.days || []) {
    map.set(day.day_key, day)
  }
  return map
})

interface EnrichedDefect extends PanoramaQcDefect {
  key: string
  isMissing: boolean
  primaryDocId: string | null
  dayKeys: string[]
  primaryDayKey: string | null
  anchorLabel: string
  groupName: string
  shortTitle: string
  brief: string
}

// 规则名形如「CT/MRI 检查记录：CT/MRI检查前有无病程记录」，冒号前作为文书分组，冒号后作为短标题
function splitRuleName(ruleName: string, ruleId: string): { groupName: string; shortTitle: string } {
  const name = String(ruleName || '').trim()
  const match = name.match(/^([^：:]{2,24})[：:]\s*(.+)$/)
  if (match) {
    return { groupName: match[1].trim(), shortTitle: match[2].trim().replace(/[。；;]+$/, '') }
  }
  return { groupName: '其他', shortTitle: name || ruleId }
}

const qcDefects = computed<EnrichedDefect[]>(() => {
  const raw = skeleton.value?.qc_summary?.defects || []
  return raw.map((defect, idx) => {
    const docIds = (defect.source_doc_ids || []).filter(Boolean)
    const primaryDocId = docIds[0] || null
    const dayKeys: string[] = []
    for (const docId of docIds) {
      const info = docIndexMap.value.get(docId)
      if (info && !dayKeys.includes(info.dayKey)) {
        dayKeys.push(info.dayKey)
      }
    }
    const primaryInfo = primaryDocId ? docIndexMap.value.get(primaryDocId) : undefined
    const dayPrefix = primaryInfo
      ? primaryInfo.isUntimed || primaryInfo.dayIndex == null
        ? '未标注时间'
        : `D${primaryInfo.dayIndex}`
      : ''
    const anchorLabel = primaryInfo
      ? `${dayPrefix} · ${primaryInfo.title}`
      : primaryDocId
        ? '关联文书'
        : ''
    const { groupName, shortTitle } = splitRuleName(defect.rule_name, defect.rule_id)
    const finding = String(defect.finding || '').replace(/\s+/g, ' ').trim()
    return {
      ...defect,
      groupName,
      shortTitle,
      brief: finding || (docIds.length === 0 ? '未定位到文书' : '详见关联文书原文'),
      key: `${defect.rule_id}::${idx}`,
      isMissing: docIds.length === 0,
      primaryDocId,
      dayKeys,
      primaryDayKey: dayKeys[0] || null,
      anchorLabel,
    }
  })
})

const defectGroups = computed(() => {
  const groups: Array<{ name: string; items: EnrichedDefect[] }> = []
  for (const defect of qcDefects.value) {
    let group = groups.find((g) => g.name === defect.groupName)
    if (!group) {
      group = { name: defect.groupName, items: [] }
      groups.push(group)
    }
    group.items.push(defect)
  }
  return groups
})

const anchoredDefectCount = computed(() => qcDefects.value.filter((d) => !d.isMissing).length)
const missingDefectCount = computed(() => qcDefects.value.filter((d) => d.isMissing).length)

const defectsCountByDayKey = computed(() => {
  const counts = new Map<string, number>()
  for (const defect of qcDefects.value) {
    for (const dayKey of defect.dayKeys) {
      counts.set(dayKey, (counts.get(dayKey) || 0) + 1)
    }
  }
  return counts
})

function getDayDefectCount(dayKey: string): number {
  return defectsCountByDayKey.value.get(dayKey) || 0
}

const confirmedDefectCount = computed<number | null>(() => {
  if (!skeleton.value) return null
  if (!skeleton.value.qc_summary) return null
  return skeleton.value.qc_summary.confirmed_defect_count
})

const effectiveSummaryStatus = computed<PanoramaSummaryStatus>(() => summaryStatus.value)

const isPendingManualTrigger = computed(
  () => !summaryLoading.value && effectiveSummaryStatus.value === 'pending' && !aiSummary.value,
)

const isAiGenerating = computed(() => summaryLoading.value)

const isDegradedState = computed(
  () =>
    !summaryLoading.value &&
    (effectiveSummaryStatus.value === 'failed' ||
      effectiveSummaryStatus.value === 'privacy_blocked' ||
      effectiveSummaryStatus.value === 'unavailable'),
)

const showForceRefreshBtn = computed(
  () =>
    Boolean(skeleton.value?.can_force_refresh) &&
    !isDegradedState.value &&
    (effectiveSummaryStatus.value === 'cached' || effectiveSummaryStatus.value === 'ready'),
)

const statusDotClass = computed(() => {
  if (effectiveSummaryStatus.value === 'cached' || effectiveSummaryStatus.value === 'ready') {
    return 'pp-status-dot--ok'
  }
  if (effectiveSummaryStatus.value === 'failed') {
    return 'pp-status-dot--warn'
  }
  return 'pp-status-dot--muted'
})

const statusPillText = computed(() => {
  if (isAiGenerating.value) return 'AI 提炼中 · 约 10–25 秒'
  if (isPendingManualTrigger.value) return 'AI 速读未生成'
  const ts = formatPanoramaTimestamp(generatedAt.value)
  if (effectiveSummaryStatus.value === 'cached' || effectiveSummaryStatus.value === 'ready') {
    return ts ? `已生成 · ${ts}` : '已生成'
  }
  if (effectiveSummaryStatus.value === 'failed') return '降级'
  if (effectiveSummaryStatus.value === 'privacy_blocked') return '已阻断外发'
  return 'AI 未启用'
})

const degradedMessage = computed(() => {
  if (summaryErrorMessage.value) return summaryErrorMessage.value
  if (effectiveSummaryStatus.value === 'failed') {
    return 'AI 总览本次提炼失败。诊断演变已回退为结构化诊断，关键节点与质控断链照常可用。'
  }
  if (effectiveSummaryStatus.value === 'privacy_blocked') {
    return '脱敏上下文不完整，已阻断外发，本病例未送 AI 提炼。结构化诊断、关键节点与质控断链照常可用。'
  }
  return '当前环境未接入大模型或病历正文不足，已展示结构化诊断与按事件规则筛出的关键节点。'
})

interface DisplayDiagnosisNode {
  tone: string
  sortDate: string
  stageLabel: string
  diagnosis: string
  status: string
  statusLabel: string
  reasoning: string
  shortDate: string
  sourceDocIds: string[]
}

const usingAiDiagnosis = computed(
  () => Boolean(aiSummary.value && aiSummary.value.diagnosis_evolution.length > 0),
)

function deterministicTone(stageLabel: string): string {
  if (stageLabel.includes('排除')) return 'ruled'
  if (stageLabel.includes('确诊') || stageLabel.includes('出院')) return 'confirm'
  if (stageLabel.includes('拟诊') || stageLabel.includes('初步') || stageLabel.includes('疑似')) return 'suspect'
  return 'neutral'
}

// 去掉诊断前的列表序号，如「1.」「2、」「(3)」
function normalizeDiagnosisName(name: string): string {
  return String(name || '')
    .replace(/^\s*[（(]?\d{1,2}\s*[.、．)）]\s*/, '')
    .trim()
}

// 同一条目里标题相同的来源文书只保留一个（如多份“日常病程记录”）
function dedupeDocIds(ids: string[] | undefined, limit = 3): string[] {
  const seenTitles = new Set<string>()
  const result: string[] = []
  for (const raw of ids || []) {
    const id = String(raw || '').trim()
    if (!id) continue
    const title = resolveDocTitle(id)
    if (seenTitles.has(title)) continue
    seenTitles.add(title)
    result.push(id)
    if (result.length >= limit) break
  }
  return result
}

// 按首次出现日期排序；无日期的排在最后，同日期保持原顺序
function sortByDate(nodes: DisplayDiagnosisNode[]): DisplayDiagnosisNode[] {
  return nodes
    .map((node, idx) => ({ node, idx }))
    .sort((a, b) => {
      const da = a.node.sortDate
      const db = b.node.sortDate
      if (da && db && da !== db) return da < db ? -1 : 1
      if (da && !db) return -1
      if (!da && db) return 1
      return a.idx - b.idx
    })
    .map((entry) => entry.node)
}

const diagnosisNodes = computed<DisplayDiagnosisNode[]>(() => {
  if (usingAiDiagnosis.value && aiSummary.value) {
    return sortByDate(
      aiSummary.value.diagnosis_evolution.map((item) => ({
        tone: DIAG_STATUS_TONES[item.status] || 'neutral',
        sortDate: String(item.date || '').slice(0, 10),
        stageLabel: item.stage_label || '阶段诊断',
        diagnosis: item.diagnosis,
        status: item.status || '',
        statusLabel: DIAG_STATUS_LABELS[item.status] || '',
        reasoning: item.reasoning || '',
        shortDate: formatShortMonthDay(item.date),
        sourceDocIds: dedupeDocIds(item.source_doc_ids, 2),
      })),
    )
  }
  // 结构化诊断没有状态字段，按后端阶段标签推断样式；去掉序号后同名同状态的合并为一条
  const merged: DisplayDiagnosisNode[] = []
  const byKey = new Map<string, { node: DisplayDiagnosisNode; docIds: string[] }>()
  for (const item of skeleton.value?.deterministic_diagnoses || []) {
    const stageLabel = item.label || DETERMINISTIC_STAGE_LABELS[item.stage] || '结构化诊断'
    const tone = deterministicTone(stageLabel)
    const diagnosis = normalizeDiagnosisName(item.diagnosis)
    if (!diagnosis) continue
    const key = `${tone}::${diagnosis}`
    const existing = byKey.get(key)
    if (existing) {
      existing.docIds.push(...(item.source_doc_ids || []))
      existing.node.sourceDocIds = dedupeDocIds(existing.docIds, 2)
      const date = String(item.date || '').slice(0, 10)
      if (date && (!existing.node.sortDate || date < existing.node.sortDate)) {
        existing.node.sortDate = date
        existing.node.shortDate = formatShortMonthDay(item.date)
      }
      continue
    }
    const docIds = [...(item.source_doc_ids || [])]
    const node: DisplayDiagnosisNode = {
      tone,
      sortDate: String(item.date || '').slice(0, 10),
      stageLabel,
      diagnosis,
      status: '',
      statusLabel: '',
      reasoning: '',
      shortDate: formatShortMonthDay(item.date),
      sourceDocIds: dedupeDocIds(docIds, 2),
    }
    byKey.set(key, { node, docIds })
    merged.push(node)
  }
  // 后端最多给 12 条；全部显示，保证出院诊断不被截掉
  return sortByDate(merged)
})

const diagnosisMetaText = computed(() => {
  if (usingAiDiagnosis.value) {
    return '按首次出现日期排序 · 点来源回到原文'
  }
  if (isAiGenerating.value) {
    return '结构化诊断 · AI 完成后补充状态与依据'
  }
  if (isPendingManualTrigger.value) {
    return '结构化诊断 · 生成后补充状态与依据'
  }
  return '结构化诊断 · 点来源可回到原文'
})

interface TurningDayItem {
  mode: 'ai' | 'skeleton'
  dayKey: string
  isUntimed: boolean
  dayNumberLabel: string
  dateLabel: string
  headline: string
  keyChanges: string[]
  sourceDocIds: string[]
  skeletonEvents: PanoramaEvent[]
  defectCount: number
}

const turningDays = computed<TurningDayItem[]>(() => {
  const days = skeleton.value?.days || []
  const highlights = aiSummary.value?.day_highlights || []

  if (highlights.length > 0 && !summaryLoading.value) {
    return highlights.map((hl) => {
      const bucket = dayBucketMap.value.get(hl.day_key)
      const isUntimed = bucket ? bucket.is_untimed : hl.day_key === 'untimed'
      const dayNum =
        bucket && bucket.day_index != null
          ? String(bucket.day_index)
          : hl.day_key.startsWith('day-')
            ? hl.day_key.replace('day-', '')
            : '—'
      return {
        mode: 'ai',
        dayKey: hl.day_key,
        isUntimed,
        dayNumberLabel: isUntimed ? '—' : dayNum,
        dateLabel: bucket?.date || (isUntimed ? '未标注时间' : hl.day_key),
        headline: hl.headline,
        keyChanges: hl.key_changes || [],
        sourceDocIds: dedupeDocIds(hl.source_doc_ids, 3),
        skeletonEvents: [],
        defectCount: getDayDefectCount(hl.day_key),
      }
    })
  }

  // AI 未就绪或降级：筛含关键事件或质控断链的日期
  const timedDays = days.filter((d) => !d.is_untimed)
  const keyDays = timedDays.filter(
    (d) =>
      getDayDefectCount(d.day_key) > 0 ||
      d.events.some((ev) => KEY_EVENT_CATEGORIES.has(ev.category)),
  )
  const chosen = (keyDays.length > 0 ? keyDays : timedDays).slice(0, 6)
  return chosen.map((bucket) => {
    const importantEvents = bucket.events.filter(
      (ev) => KEY_EVENT_CATEGORIES.has(ev.category) || ev.defect_count > 0,
    )
    return {
      mode: 'skeleton',
      dayKey: bucket.day_key,
      isUntimed: bucket.is_untimed,
      dayNumberLabel: bucket.day_index != null ? String(bucket.day_index) : '—',
      dateLabel: bucket.date || bucket.label,
      headline: '',
      keyChanges: [],
      sourceDocIds: [],
      skeletonEvents: (importantEvents.length > 0 ? importantEvents : bucket.events).slice(0, 4),
      defectCount: getDayDefectCount(bucket.day_key),
    }
  })
})

const turningMetaText = computed(() => {
  const totalDays = skeleton.value?.header.hospitalization_days || 0
  if (aiSummary.value && aiSummary.value.day_highlights.length > 0 && !summaryLoading.value) {
    return `${totalDays} 天中选出 ${turningDays.value.length} 个关键日`
  }
  if (isPendingManualTrigger.value) {
    return '先列含关键事件的日期'
  }
  return 'AI 未就绪 · 先列含关键事件的日期'
})

type RoleColumn =
  | { kind: 'text'; label: string; text: string; risk?: boolean }
  | { kind: 'points'; label: string; points: PanoramaSourcedPoint[]; risk?: boolean }

const activeRoleColumns = computed<RoleColumn[] | null>(() => {
  const views = aiSummary.value?.role_views
  if (!views || summaryLoading.value || isDegradedState.value) return null
  if (activeRole.value === 'handover') {
    return [
      { kind: 'text', label: '当前状态', text: views.handover?.current_status || '' },
      { kind: 'points', label: '关注点', points: views.handover?.watch_points || [] },
      { kind: 'points', label: '待跟进', points: views.handover?.pending_actions || [] },
    ]
  }
  if (activeRole.value === 'chief_round') {
    return [
      { kind: 'text', label: '病情走向', text: views.chief_round?.course_trajectory || '' },
      { kind: 'text', label: '治疗反应', text: views.chief_round?.treatment_response || '' },
      { kind: 'points', label: '风险警示', points: views.chief_round?.risk_alerts || [], risk: true },
    ]
  }
  return [
    { kind: 'text', label: '病例核心摘要', text: views.mdt?.case_brief || '' },
    { kind: 'points', label: '诊疗难点', points: views.mdt?.key_dilemmas || [] },
    { kind: 'points', label: '拟请讨论问题', points: views.mdt?.discussion_points || [] },
  ]
})

// 未生成时不渲染汇报卡；生成中显示占位，降级时保留不可用提示
const showRoleCard = computed(
  () =>
    !isPendingManualTrigger.value &&
    (Boolean(activeRoleColumns.value) || isAiGenerating.value || isDegradedState.value),
)

const anchorItems = computed(() => {
  const items: Array<{ key: AnchorKey; label: string; count: number | null; alert: boolean }> = []
  if (showRoleCard.value && activeRoleColumns.value) {
    items.push({ key: 'role', label: '汇报稿', count: null, alert: false })
  }
  items.push({ key: 'diagnosis', label: '诊断', count: diagnosisNodes.value.length, alert: false })
  items.push({ key: 'turning', label: '关键转折', count: turningDays.value.length, alert: false })
  items.push({
    key: 'qc',
    label: '质控断链',
    count: confirmedDefectCount.value,
    alert: (confirmedDefectCount.value || 0) > 0,
  })
  return items
})

function sectionElement(key: AnchorKey): HTMLElement | null {
  if (key === 'role') return roleSectionRef.value
  if (key === 'diagnosis') return diagnosisSectionRef.value
  if (key === 'turning') return turningSectionRef.value
  return qcSectionRef.value
}

// 点击锚点后平滑滚动期间不让滚动监听改写高亮
let spyPausedUntil = 0
let spyDeferTimer: ReturnType<typeof setTimeout> | null = null

function scrollToSection(key: AnchorKey) {
  activeAnchor.value = key
  spyPausedUntil = Date.now() + 900
  const target = sectionElement(key)
  if (target && typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
}

// 滚动时高亮当前区块：找到最近的可滚动祖先，取顶部已越过导航线的最后一个区块
let scrollHost: HTMLElement | Window | null = null

function findScrollHost(el: HTMLElement | null): HTMLElement | Window {
  let node = el?.parentElement || null
  while (node) {
    const style = getComputedStyle(node)
    if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight) return node
    node = node.parentElement
  }
  return window
}

function updateActiveAnchor() {
  const host = scrollHost
  if (!host) return
  const pausedFor = spyPausedUntil - Date.now()
  if (pausedFor > 0) {
    // 暂停期间有滚动：暂停结束后补算一次
    if (!spyDeferTimer) {
      spyDeferTimer = setTimeout(() => {
        spyDeferTimer = null
        updateActiveAnchor()
      }, pausedFor + 20)
    }
    return
  }
  const hostTop = 'getBoundingClientRect' in host ? host.getBoundingClientRect().top : 0
  const line = hostTop + 96
  // 宽屏两栏时质控断链在右侧吸顶，顶边总在导航线之上，不参与滚动判断
  const qcEl = qcSectionRef.value
  const mainEl = diagnosisSectionRef.value
  const qcIsSideColumn = Boolean(
    qcEl && mainEl && qcEl.getBoundingClientRect().left > mainEl.getBoundingClientRect().right,
  )
  let current: AnchorKey | null = null
  for (const item of anchorItems.value) {
    if (item.key === 'qc' && qcIsSideColumn) continue
    const el = sectionElement(item.key)
    if (el && el.getBoundingClientRect().top <= line) current = item.key
  }
  activeAnchor.value = current || anchorItems.value[0]?.key || 'diagnosis'
}

function detachScrollSpy() {
  if (spyDeferTimer) {
    clearTimeout(spyDeferTimer)
    spyDeferTimer = null
  }
  if (scrollHost) {
    scrollHost.removeEventListener('scroll', updateActiveAnchor)
    scrollHost = null
  }
}

async function attachScrollSpy() {
  detachScrollSpy()
  await nextTick()
  if (!panelRootRef.value || typeof window === 'undefined') return
  scrollHost = findScrollHost(panelRootRef.value)
  scrollHost.addEventListener('scroll', updateActiveAnchor, { passive: true })
  updateActiveAnchor()
}

function categoryTone(category: string): string {
  return CATEGORY_TONES[category] || 'course'
}

function docCategoryClass(docId: string): string {
  return `pp-cat--${categoryTone(docIndexMap.value.get(docId)?.category || '')}`
}

const canCopyRoleReport = computed(
  () => Boolean(aiSummary.value?.role_views) && !summaryLoading.value && !isDegradedState.value,
)

function resolveDocTitle(docId: string): string {
  return docIndexMap.value.get(docId)?.title || '查看原文'
}

function formatEventChipLabel(ev: PanoramaEvent): string {
  const base = ev.title || ev.category_label || '病历文书'
  const clockMatch = String(ev.time || '').match(/\b(\d{2}:\d{2})\b/)
  if (clockMatch && (ev.category === 'rescue' || ev.category === 'surgery')) {
    return `${base} ${clockMatch[1]}`
  }
  return base
}

function openSourceDocument(documentId: string, explicitType?: string) {
  const id = String(documentId || '').trim()
  if (!id) return
  const docType = explicitType || docIndexMap.value.get(id)?.documentType || undefined
  emit('open-document', { documentId: id, documentType: docType })
}

function toggleLinkByDay(dayKey: string) {
  linkedDefectKey.value = null
  linkedDayKey.value = linkedDayKey.value === dayKey ? null : dayKey
}

function isDefectHighlighted(defect: EnrichedDefect): boolean {
  if (linkedDefectKey.value) {
    return linkedDefectKey.value === defect.key
  }
  if (linkedDayKey.value) {
    return defect.dayKeys.includes(linkedDayKey.value)
  }
  return false
}

function toggleDefectExpanded(key: string) {
  const next = new Set(expandedDefectKeys.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expandedDefectKeys.value = next
}

async function handleDefectCardClick(defect: EnrichedDefect) {
  toggleDefectExpanded(defect.key)
  if (defect.isMissing) return
  if (linkedDefectKey.value === defect.key) {
    linkedDefectKey.value = null
    linkedDayKey.value = null
    return
  }
  linkedDefectKey.value = defect.key
  linkedDayKey.value = defect.primaryDayKey

  if (!defect.primaryDayKey) return
  const inTurningDays = turningDays.value.some((d) => d.dayKey === defect.primaryDayKey)
  if (!inTurningDays) {
    showAllDays.value = true
  }
  await nextTick()
  const escapedDayKey =
    typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
      ? CSS.escape(defect.primaryDayKey)
      : defect.primaryDayKey.replace(/["\\]/g, '\\$&')
  const selector = inTurningDays
    ? `[data-day-key="${escapedDayKey}"]`
    : `[data-index-day-key="${escapedDayKey}"]`
  const target = (panelRootRef.value || document).querySelector(selector)
  if (target && typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }
}

async function copyCurrentRoleReport() {
  if (!canCopyRoleReport.value) return
  const text = buildPlainTextRoleReport(activeRole.value, aiSummary.value?.role_views)
  if (!text) return
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text)
    } else {
      const textarea = document.createElement('textarea')
      textarea.value = text
      textarea.setAttribute('readonly', '')
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      document.execCommand('copy')
      document.body.removeChild(textarea)
    }
    copied.value = true
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      copied.value = false
    }, 2000)
  } catch {
    copied.value = false
  }
}

async function triggerSummary(forceRefresh: boolean) {
  const visitId = String(props.visitId || '').trim()
  if (!visitId) return

  abortInFlight()
  const controller = new AbortController()
  activeAbortController = controller
  const epoch = requestEpoch

  summaryLoading.value = true
  summaryErrorMessage.value = ''
  showSlowHint.value = false
  slowHintTimer = setTimeout(() => {
    if (epoch === requestEpoch && summaryLoading.value) {
      showSlowHint.value = true
    }
  }, 12_000)

  const res = await generatePatientPanoramaSummary(
    {
      visitId,
      instituteId: props.instituteId,
      patientId: props.patientId,
      forceRefresh,
    },
    { signal: controller.signal },
  )

  if (epoch !== requestEpoch || res.aborted) return
  if (slowHintTimer) {
    clearTimeout(slowHintTimer)
    slowHintTimer = null
  }
  showSlowHint.value = false
  summaryLoading.value = false

  if (res.success && res.data) {
    summaryStatus.value = res.data.summary_status
    aiSummary.value = res.data.ai_summary
    generatedAt.value = res.data.generated_at
    noticeText.value = res.data.notice || PANORAMA_NOTICE_TEXT
    summaryErrorMessage.value = res.data.error_message || ''
  } else {
    summaryStatus.value = 'failed'
    summaryErrorMessage.value =
      res.message || 'AI 总览本次提炼失败。诊断演变已回退为结构化诊断，关键节点与质控断链照常可用。'
  }
}

async function loadCasePanorama() {
  mdtOpen.value = false
  abortInFlight()
  clearTimers()
  requestEpoch += 1
  const epoch = requestEpoch

  skeleton.value = null
  skeletonError.value = ''
  aiSummary.value = null
  generatedAt.value = null
  summaryErrorMessage.value = ''
  summaryStatus.value = 'pending'
  summaryLoading.value = false
  linkedDayKey.value = null
  linkedDefectKey.value = null
  showAllDays.value = false
  copied.value = false
  expandedDefectKeys.value = new Set()

  const visitId = String(props.visitId || '').trim()
  if (!visitId) {
    skeletonError.value = '缺少病历标识（visit_id），无法加载 AI 病历速读。'
    return
  }

  const controller = new AbortController()
  activeAbortController = controller
  skeletonLoading.value = true

  const res = await fetchPatientPanoramaSkeleton(
    {
      visitId,
      instituteId: props.instituteId,
      patientId: props.patientId,
    },
    { signal: controller.signal },
  )

  if (epoch !== requestEpoch || res.aborted) return
  skeletonLoading.value = false

  if (!res.success || !res.data) {
    skeletonError.value = res.message || '加载病历速读失败，请稍后重试。'
    return
  }

  skeleton.value = res.data
  summaryStatus.value = res.data.summary_status
  aiSummary.value = res.data.ai_summary
  generatedAt.value = res.data.generated_at || null
  // 默认展开第一条断链，给出证据样例
  const firstDefect = qcDefects.value[0]
  expandedDefectKeys.value = firstDefect ? new Set([firstDefect.key]) : new Set()
  void attachScrollSpy()
}

function reloadAll() {
  void loadCasePanorama()
}

watch(
  [() => props.visitId, () => props.instituteId, () => props.patientId],
  () => {
    void loadCasePanorama()
  },
  { immediate: true },
)
</script>
