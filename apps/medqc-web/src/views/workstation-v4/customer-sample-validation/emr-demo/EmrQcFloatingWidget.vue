<template>
  <div class="emr-floating-root">
    <!-- 旁侧非打扰提醒气泡 -->
    <div
      v-if="toast"
      class="emr-floating-toast"
      :class="{
        'is-emerald': toast.kind === 'appeal_approved',
        'is-amber': toast.kind === 'urge',
      }"
      :style="{
        left: `${drag.toastPosition.value.left}px`,
        top: `${drag.toastPosition.value.top}px`,
        width: `${drag.toastPosition.value.width}px`,
      }"
      data-testid="emr-floating-toast"
      role="status"
      aria-live="polite"
    >
      <div class="emr-floating-toast__row">
        <span class="emr-floating-toast__icon" aria-hidden="true">
          <BellRing :size="15" />
        </span>
        <div class="emr-floating-toast__content">
          <div class="emr-floating-toast__head">
            <strong>{{ toast.title }}</strong>
            <button
              type="button"
              class="emr-floating-toast__close"
              aria-label="关闭提醒气泡"
              @click="emit('dismiss-toast')"
            >
              &times;
            </button>
          </div>
          <p class="emr-floating-toast__body">{{ toast.body }}</p>
          <div class="emr-floating-toast__actions">
            <button
              type="button"
              class="emr-pill-btn is-primary"
              data-testid="emr-floating-toast-open"
              @click="emit('open-toast', toast)"
            >
              立即处理
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 紧凑悬浮窗 -->
    <section
      v-if="open"
      class="emr-floating-panel"
      :class="{ 'is-dragging': panelDragging }"
      :style="{
        left: `${resolvedPanelPosition.left}px`,
        top: `${resolvedPanelPosition.top}px`,
        width: `${resolvedPanelPosition.width}px`,
        height: `${resolvedPanelPosition.height}px`,
      }"
      data-testid="emr-floating-panel"
      aria-label="EMR 质控助手悬浮窗"
      @click="emit('close-console-menu')"
    >
      <header
        class="emr-floating-panel__head"
        title="按住标题栏可自由拖动悬浮窗"
        @pointerdown="handlePanelDragStart"
        @pointermove="handlePanelDragMove"
        @pointerup="handlePanelDragEnd"
        @pointercancel="handlePanelDragEnd"
      >
        <span class="emr-floating-panel__grabber" aria-hidden="true" />
        <div class="emr-floating-panel__brand">
          <span class="emr-floating-panel__icon" aria-hidden="true">
            <ShieldCheck :size="18" />
          </span>
          <div class="min-w-0">
            <div class="emr-floating-panel__title">
              <span>病案质控助手</span>
              <span class="emr-floating-panel__pill">EMR 插件</span>
            </div>
            <div class="emr-floating-panel__sub">{{ subSummaryText }}</div>
          </div>
        </div>
        <button
          type="button"
          class="emr-floating-panel__collapse"
          data-testid="emr-floating-collapse"
          aria-label="收起为悬浮球"
          title="收起为悬浮球"
          @pointerdown.stop
          @click="emit('update:open', false)"
        >
          <Minus :size="15" />
        </button>
      </header>

      <div
        v-if="isPreviousValidView"
        class="emr-floating-panel__history-bar"
        data-testid="emr-previous-valid-banner"
      >
        <span>当前展示上一次有效质控结果</span>
        <button type="button" class="emr-link-btn" @click="emit('return-latest')">返回最新</button>
      </div>

      <div class="emr-floating-panel__overview">
        <div class="emr-overview-cell">
          <strong class="is-danger" data-testid="emr-metric-open">{{ metrics.openCount }}</strong>
          <span>待处理</span>
        </div>
        <div class="emr-overview-cell">
          <strong class="is-warning" data-testid="emr-metric-appealing">{{ metrics.appealingCount }}</strong>
          <span>申诉中</span>
        </div>
        <div class="emr-overview-cell">
          <strong class="is-success" data-testid="emr-metric-closed">{{ metrics.closedCount }}</strong>
          <span>已闭环</span>
        </div>
        <div class="emr-overview-cell">
          <strong class="is-primary" data-testid="emr-metric-unread">{{ metrics.unreadCount }}</strong>
          <span>未读</span>
        </div>
      </div>

      <div class="emr-floating-panel__tabs-wrap">
        <nav class="emr-floating-panel__tabs" role="tablist" aria-label="质控悬浮窗页签">
          <button
            type="button"
            role="tab"
            class="emr-tab-btn"
            :class="{ 'is-active': activeTab === 'issues' }"
            :aria-selected="activeTab === 'issues'"
            data-testid="emr-tab-issues"
            @click="emit('update:activeTab', 'issues')"
          >
            <span>问题</span>
            <span
              class="emr-tab-badge"
              :class="{ 'is-danger-soft': metrics.openCount > 0 }"
            >{{ metrics.totalIssues }}</span>
          </button>
          <button
            type="button"
            role="tab"
            class="emr-tab-btn"
            :class="{ 'is-active': activeTab === 'progress' }"
            :aria-selected="activeTab === 'progress'"
            data-testid="emr-tab-progress"
            @click="emit('update:activeTab', 'progress')"
          >
            <span>申诉整改</span>
            <span
              class="emr-tab-badge"
              :class="{ 'is-amber-soft': handledIssues.length > 0 }"
            >{{ handledIssues.length }}</span>
          </button>
          <button
            type="button"
            role="tab"
            class="emr-tab-btn"
            :class="{ 'is-active': activeTab === 'notifications' }"
            :aria-selected="activeTab === 'notifications'"
            data-testid="emr-tab-notifications"
            @click="emit('update:activeTab', 'notifications')"
          >
            <span>提醒</span>
            <span
              class="emr-tab-badge"
              :class="{ 'is-alert': metrics.unreadCount > 0 }"
            >{{ metrics.unreadCount }}</span>
          </button>
        </nav>
      </div>

      <div class="emr-floating-panel__body">
        <div v-if="resultState === 'loading'" class="emr-empty-card" data-testid="emr-state-loading">
          <strong>正在读取当前病历质控结果…</strong>
          <p>左侧病历文书可先行浏览。</p>
        </div>

        <div
          v-else-if="resultState === 'technical_error'"
          class="emr-empty-card"
          data-testid="emr-state-technical-error"
        >
          <strong>最近一次质控资料准备未完成</strong>
          <p>{{ errorMessage || '左侧仍可浏览当前病历文书；可切换查看上一次有效质控结果。' }}</p>
          <p
            v-if="previousLookupNotice"
            class="emr-inline-form__error"
            data-testid="emr-previous-lookup-notice"
            role="status"
          >
            {{ previousLookupNotice }}
          </p>
          <button
            v-if="hasPreviousValid"
            type="button"
            class="emr-pill-btn is-primary"
            data-testid="emr-load-previous-valid"
            @click="emit('load-previous-valid')"
          >
            查看上一次有效质控结果
          </button>
        </div>

        <div
          v-else-if="resultState === 'not_found'"
          class="emr-empty-card"
          data-testid="emr-state-not-found"
        >
          <strong>当前病历尚未生成质控结果</strong>
          <p>请返回客户样本验证页执行质控后，即可在此体验问题定位、申诉与提醒闭环。</p>
        </div>

        <!-- Tab 1: 质控问题 -->
        <template v-else-if="activeTab === 'issues'">
          <div v-if="!issues.length" class="emr-empty-card" data-testid="emr-state-zero-issues">
            <CheckCircle2 :size="24" class="emr-empty-card__success-icon" />
            <strong>当前病历未检出待处理质控问题</strong>
            <p>已核查规则均未发现确定不合规项，可正常归档。</p>
          </div>
          <template v-else>
            <div class="emr-filter-strip" role="group" aria-label="问题状态筛选">
              <button
                v-for="opt in filterOptions"
                :key="opt.key"
                type="button"
                class="emr-filter-pill"
                :class="{ 'is-active': issueFilter === opt.key }"
                :data-testid="`emr-filter-${opt.key}`"
                @click="issueFilter = opt.key"
              >
                {{ opt.label }}
              </button>
            </div>

            <div v-if="!filteredIssues.length" class="emr-empty-card">
              <strong>当前筛选下暂无问题</strong>
              <p>切换其他状态筛选查看全部质控问题。</p>
            </div>

            <article
              v-for="issue in filteredIssues"
              :key="issue.ruleId"
              class="emr-card"
              :class="{ 'is-rejected': issue.status === 'appeal_rejected' }"
              data-testid="emr-issue-card"
            >
              <div class="emr-card__head">
                <div class="emr-card__tags">
                  <span class="emr-doc-tag">{{ issue.sourceDocument }}</span>
                </div>
                <span class="emr-status-tag" :class="`is-${issue.status}`">
                  {{ statusLabel(issue.status) }}
                </span>
              </div>

              <h3 class="emr-card__title">{{ issue.title }}</h3>
              <p class="emr-card__summary">{{ issue.conclusion }}</p>

              <div
                v-if="issue.status === 'appeal_rejected' && issue.appealReviewComment"
                class="emr-callout is-rejected"
              >
                <strong>质控驳回意见：</strong>{{ issue.appealReviewComment }}
              </div>
              <div
                v-else-if="issue.status === 'appealing' && issue.appealReason"
                class="emr-callout is-appealing"
              >
                <strong>已提交申诉：</strong>{{ issue.appealReason }}
              </div>
              <div
                v-else-if="issue.status === 'appeal_approved' && issue.appealReviewComment"
                class="emr-callout is-approved"
              >
                <strong>审批意见：</strong>{{ issue.appealReviewComment }}
              </div>
              <div
                v-else-if="issue.status === 'rectified' && issue.rectifyNote"
                class="emr-callout is-rectified"
              >
                <strong>整改说明：</strong>{{ issue.rectifyNote }}
              </div>

              <template v-if="hasExtraDetails(issue)">
                <button
                  type="button"
                  class="emr-detail-toggle"
                  :class="{ 'is-open': expandedDetails.has(issue.ruleId) }"
                  @click="toggleDetail(issue.ruleId)"
                >
                  <ChevronRight :size="12" class="emr-detail-toggle__chevron" aria-hidden="true" />
                  <span>{{ expandedDetails.has(issue.ruleId) ? '收起建议与依据' : '查看建议与依据' }}</span>
                </button>
                <div v-if="expandedDetails.has(issue.ruleId)" class="emr-detail-box">
                  <div v-if="issue.suggestion">
                    <strong>处理建议：</strong>{{ issue.suggestion }}
                  </div>
                  <div v-if="issue.evidences.length > 1" class="emr-evidence-chips">
                    <button
                      v-for="(ev, idx) in issue.evidences"
                      :key="`${ev.source_ref}-${idx}`"
                      type="button"
                      class="emr-chip-btn"
                      data-testid="emr-evidence-chip"
                      @click="emit('locate-evidence', ev)"
                    >
                      {{ evidenceChipLabel(ev, idx) }}
                    </button>
                  </div>
                </div>
              </template>

              <div class="emr-card__actions">
                <div
                  v-if="issue.isDischargeMedicationRule || issue.evidences.length > 0"
                  class="emr-card__locate-row"
                  :class="{ 'is-dual': issue.isDischargeMedicationRule }"
                >
                  <template v-if="issue.isDischargeMedicationRule">
                    <button
                      type="button"
                      class="emr-action-btn is-locate"
                      data-testid="emr-locate-discharge-record"
                      @click="emit('open-discharge-record', issue.rawItem)"
                    >
                      <Crosshair :size="12" aria-hidden="true" />
                      <span>出院原文</span>
                    </button>
                    <button
                      type="button"
                      class="emr-action-btn is-rx"
                      data-testid="emr-open-discharge-prescription"
                      @click="emit('open-discharge-prescription', issue.rawItem)"
                    >
                      <FileText :size="12" aria-hidden="true" />
                      <span>带药处方</span>
                    </button>
                  </template>
                  <button
                    v-else
                    type="button"
                    class="emr-action-btn is-locate"
                    data-testid="emr-locate-rule"
                    @click="emit('locate-rule', issue.rawItem)"
                  >
                    <Crosshair :size="12" aria-hidden="true" />
                    <span>定位原文</span>
                  </button>
                </div>

                <div
                  class="emr-card__decision-row"
                  :class="{
                    'is-single': !(issue.status === 'open' || issue.status === 'appeal_rejected'),
                  }"
                >
                  <template v-if="issue.status === 'open' || issue.status === 'appeal_rejected'">
                    <button
                      type="button"
                      class="emr-action-btn is-success"
                      data-testid="emr-open-rectify"
                      @click="openInlineForm(issue, 'rectify')"
                    >
                      <Check :size="12" aria-hidden="true" />
                      <span>标记已整改</span>
                    </button>
                    <button
                      type="button"
                      class="emr-action-btn is-neutral"
                      data-testid="emr-open-appeal"
                      @click="openInlineForm(issue, 'appeal')"
                    >
                      <MessageSquareText :size="12" aria-hidden="true" />
                      <span>{{ issue.status === 'appeal_rejected' ? '再次申诉' : '发起申诉' }}</span>
                    </button>
                  </template>
                  <button
                    v-else
                    type="button"
                    class="emr-action-btn is-neutral"
                    data-testid="emr-withdraw-action"
                    @click="emit('withdraw-action', issue.ruleId)"
                  >
                    <Undo2 :size="12" aria-hidden="true" />
                    <span>撤回操作</span>
                  </button>
                </div>
              </div>

              <!-- 内联紧凑表单 -->
              <form
                v-if="activeForm && activeForm.ruleId === issue.ruleId"
                class="emr-inline-form"
                data-testid="emr-inline-form"
                @submit.prevent="submitInlineForm"
              >
                <div class="emr-inline-form__head">
                  <span>{{ activeForm.mode === 'appeal' ? '填写申诉理由' : '填写整改说明' }}</span>
                  <button type="button" class="emr-link-btn" @click="closeInlineForm">取消</button>
                </div>
                <div v-if="activeForm.mode === 'appeal'" class="emr-evidence-chips">
                  <button
                    v-for="reason in EMR_DEMO_QUICK_APPEAL_REASONS"
                    :key="reason"
                    type="button"
                    class="emr-chip-btn"
                    @click="formText = reason"
                  >
                    {{ reason }}
                  </button>
                </div>
                <textarea
                  v-model="formText"
                  class="emr-inline-form__textarea"
                  rows="2"
                  maxlength="500"
                  :placeholder="
                    activeForm.mode === 'appeal'
                      ? '请简述申诉依据（至少 4 个字）…'
                      : '简述已在病历中补充或修订的内容…'
                  "
                  data-testid="emr-inline-form-input"
                />
                <p v-if="formError" class="emr-inline-form__error" role="alert">
                  {{ formError }}
                </p>
                <div class="emr-inline-form__foot">
                  <button
                    type="submit"
                    class="emr-pill-btn is-primary"
                    data-testid="emr-inline-form-submit"
                  >
                    {{ activeForm.mode === 'appeal' ? '提交申诉' : '确认已整改' }}
                  </button>
                </div>
              </form>
            </article>
          </template>
        </template>

        <!-- Tab 2: 申诉与整改 -->
        <template v-else-if="activeTab === 'progress'">
          <div v-if="!handledIssues.length" class="emr-empty-card" data-testid="emr-progress-empty">
            <strong>尚无申诉或整改记录</strong>
            <p>在「质控问题」中对任意缺陷发起申诉或标记已整改，即可在此查看处理时间线与快捷模拟审批。</p>
          </div>
          <article
            v-for="issue in handledIssues"
            :key="issue.ruleId"
            class="emr-card"
            data-testid="emr-progress-card"
          >
            <div class="emr-card__head">
              <div>
                <span class="emr-doc-tag">{{ issue.sourceDocument }}</span>
                <h3 class="emr-card__title" style="margin-top: 5px">{{ issue.title }}</h3>
              </div>
              <span class="emr-status-tag" :class="`is-${issue.status}`">
                {{ statusLabel(issue.status) }}
              </span>
            </div>

            <ol class="emr-timeline">
              <li v-for="ev in issue.timeline" :key="ev.id" class="emr-timeline__item">
                <span
                  class="emr-timeline__dot"
                  :class="{
                    'is-reject': ev.action === 'appeal_reject',
                    'is-approve': ev.action === 'appeal_approve' || ev.action === 'rectify_submit',
                  }"
                />
                <div class="emr-timeline__meta">
                  <strong>{{ timelineActorLabel(ev.actor) }} · {{ timelineActionLabel(ev.action) }}</strong>
                  <span>{{ formatShortTime(ev.createdAt) }}</span>
                </div>
                <div class="emr-timeline__detail">{{ ev.detail }}</div>
              </li>
            </ol>

            <div v-if="issue.status === 'appealing'" class="emr-card__actions">
              <div class="emr-card__decision-row">
                <button
                  type="button"
                  class="emr-action-btn is-success"
                  data-testid="emr-quick-approve"
                  @click="emit('simulate-approve', issue.ruleId)"
                >
                  模拟通过
                </button>
                <button
                  type="button"
                  class="emr-action-btn is-danger"
                  data-testid="emr-quick-reject"
                  @click="emit('simulate-reject', issue.ruleId)"
                >
                  模拟驳回
                </button>
              </div>
            </div>
          </article>
        </template>

        <!-- Tab 3: 消息提醒 -->
        <template v-else>
          <div class="emr-notif-toolbar">
            <span class="emr-muted-caption">
              共 {{ notifications.length }} 条，{{ metrics.unreadCount }} 条未读
            </span>
            <button
              type="button"
              class="emr-link-btn"
              :disabled="metrics.unreadCount === 0"
              data-testid="emr-mark-all-read"
              @click="emit('mark-all-notifications-read')"
            >
              全部标为已读
            </button>
          </div>

          <div v-if="!notifications.length" class="emr-empty-card">
            <strong>暂无质控通知</strong>
            <p>可通过底部「模拟质控端反馈」模拟下发质控催办或驳回提醒。</p>
          </div>

          <button
            v-for="notif in notifications"
            :key="notif.id"
            type="button"
            class="emr-notif-card"
            :class="{ 'is-unread': !notif.read }"
            data-testid="emr-notification-item"
            @click="handleNotificationClick(notif)"
          >
            <div class="emr-notif-card__head">
              <span class="emr-notif-badge" :class="`is-${notif.kind}`">
                {{ notificationKindLabel(notif.kind) }}
              </span>
              <span class="emr-notif-card__time">{{ formatShortTime(notif.createdAt) }}</span>
            </div>
            <strong class="emr-notif-card__title">{{ notif.title }}</strong>
            <span class="emr-notif-card__body">{{ notif.body }}</span>
            <span v-if="notif.ruleId" class="emr-notif-card__cta">
              查看并定位原文 →
            </span>
          </button>
        </template>
      </div>

      <div
        v-if="consoleMenuOpen"
        class="emr-demo-console-menu"
        data-testid="emr-demo-console-menu"
        @click.stop
      >
        <div class="emr-demo-console-menu__head">
          <strong>单屏演示 · 模拟质控端反馈</strong>
          <span>无需切账号，一键触发红点提醒与闭环流转</span>
        </div>
        <div class="emr-demo-console-menu__list">
          <button
            type="button"
            class="emr-demo-console-item"
            data-testid="emr-demo-action-reject"
            @click="emit('console-action', 'reject')"
          >
            <span class="emr-demo-console-item__dot is-rose">驳</span>
            <span class="emr-demo-console-item__copy">
              <strong>模拟质控端：驳回申诉</strong>
              <small>发送驳回通知，更新角标并弹出旁侧气泡</small>
            </span>
          </button>
          <button
            type="button"
            class="emr-demo-console-item"
            data-testid="emr-demo-action-approve"
            @click="emit('console-action', 'approve')"
          >
            <span class="emr-demo-console-item__dot is-emerald">通</span>
            <span class="emr-demo-console-item__copy">
              <strong>模拟质控端：审批通过申诉</strong>
              <small>通过待审申诉并将该问题转为“申诉通过”</small>
            </span>
          </button>
          <button
            type="button"
            class="emr-demo-console-item"
            data-testid="emr-demo-action-urge"
            @click="emit('console-action', 'urge')"
          >
            <span class="emr-demo-console-item__dot is-amber">催</span>
            <span class="emr-demo-console-item__copy">
              <strong>模拟质控端：下发限期催办</strong>
              <small>推送未读整改催办提醒到悬浮球</small>
            </span>
          </button>
          <button
            type="button"
            class="emr-demo-console-item"
            data-testid="emr-demo-action-collapse-ping"
            @click="emit('console-action', 'collapse-ping')"
          >
            <span class="emr-demo-console-item__dot is-blue">球</span>
            <span class="emr-demo-console-item__copy">
              <strong>收起悬浮窗并触发圆球提醒</strong>
              <small>展示医生查看病历时的非打扰提醒形态</small>
            </span>
          </button>
          <div class="emr-demo-console-divider" />
          <button
            type="button"
            class="emr-demo-console-reset"
            data-testid="emr-demo-action-reset"
            @click="emit('console-action', 'reset')"
          >
            <RotateCcw :size="13" aria-hidden="true" />
            <span>重置本病历演示状态</span>
          </button>
        </div>
      </div>

      <footer class="emr-floating-panel__foot" @click.stop>
        <span>演示态 · 不入库</span>
        <button
          type="button"
          class="emr-link-btn"
          data-testid="emr-demo-console-toggle"
          @click="emit('toggle-console-menu')"
        >
          模拟质控端反馈 {{ consoleMenuOpen ? '▴' : '▾' }}
        </button>
      </footer>
    </section>

    <!-- 可拖拽贴边吸附 3D 悬浮球 -->
    <button
      type="button"
      class="emr-floating-ball"
      :class="{
        'is-snapping': drag.snapping.value,
        'is-dragging': drag.dragging.value,
        'is-clean': resultState === 'ready' && metrics.attentionCount === 0,
      }"
      :style="{ left: `${drag.x.value}px`, top: `${drag.y.value}px` }"
      data-testid="emr-floating-ball"
      aria-label="展开或收起质控助手悬浮窗"
      title="点击展开或收起 · 按住可拖拽并左右贴边吸附"
      @pointerdown="drag.handlePointerDown"
      @pointermove="drag.handlePointerMove"
      @pointerup="drag.handlePointerUp"
      @pointercancel="drag.handlePointerCancel"
    >
      <ShieldCheck :size="30" class="emr-floating-ball__icon" aria-hidden="true" />
      <span class="emr-floating-ball__label">质控</span>
      <span
        v-if="metrics.attentionCount > 0"
        class="emr-floating-ball__badge"
        data-testid="emr-floating-ball-badge"
      >
        {{ metrics.attentionCount > 99 ? '99+' : metrics.attentionCount }}
      </span>
    </button>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  BellRing,
  Check,
  CheckCircle2,
  ChevronRight,
  Crosshair,
  FileText,
  MessageSquareText,
  Minus,
  RotateCcw,
  ShieldCheck,
  Undo2,
} from 'lucide-vue-next'
import './emr-demo.css'
import type {
  SingleRecordQcEvidence,
  SingleRecordQcResultItem,
} from '../single-record-result-model'
import {
  EMR_DEMO_DEFAULT_RECTIFY_NOTE,
  EMR_DEMO_QUICK_APPEAL_REASONS,
  type EmrDemoIssueFilter,
  type EmrDemoIssueStatus,
  type EmrDemoIssueView,
  type EmrDemoMetrics,
  type EmrDemoNotification,
  type EmrDemoNotificationKind,
  type EmrDemoTabKey,
  type EmrDemoTimelineAction,
  type EmrDemoTimelineActor,
  type EmrDemoToastPayload,
} from './emrDemoTypes'
import { useFloatingBallDrag } from './useFloatingBallDrag'

const props = withDefaults(
  defineProps<{
    open: boolean
    activeTab: EmrDemoTabKey
    consoleMenuOpen?: boolean
    issues: EmrDemoIssueView[]
    metrics: EmrDemoMetrics
    notifications: EmrDemoNotification[]
    toast?: EmrDemoToastPayload | null
    resultState: 'ready' | 'not_found' | 'technical_error' | 'loading'
    errorMessage?: string
    previousLookupNotice?: string
    hasPreviousValid?: boolean
    isPreviousValidView?: boolean
    expectedRuleCount?: number
  }>(),
  {
    consoleMenuOpen: false,
    toast: null,
    errorMessage: '',
    previousLookupNotice: '',
    hasPreviousValid: false,
    isPreviousValidView: false,
    expectedRuleCount: 0,
  },
)

const emit = defineEmits<{
  (event: 'update:open', value: boolean): void
  (event: 'update:activeTab', value: EmrDemoTabKey): void
  (event: 'toggle-console-menu'): void
  (event: 'close-console-menu'): void
  (event: 'console-action', action: 'reject' | 'approve' | 'urge' | 'collapse-ping' | 'reset'): void
  (event: 'locate-rule', item: SingleRecordQcResultItem): void
  (event: 'locate-evidence', evidence: SingleRecordQcEvidence): void
  (event: 'open-discharge-prescription', item: SingleRecordQcResultItem): void
  (event: 'open-discharge-record', item: SingleRecordQcResultItem): void
  (event: 'submit-appeal', ruleId: string, reason: string): void
  (event: 'submit-rectification', ruleId: string, note: string): void
  (event: 'withdraw-action', ruleId: string): void
  (event: 'simulate-approve', ruleId: string): void
  (event: 'simulate-reject', ruleId: string): void
  (event: 'mark-notification-read', id: string): void
  (event: 'mark-all-notifications-read'): void
  (event: 'dismiss-toast'): void
  (event: 'open-toast', toast: EmrDemoToastPayload): void
  (event: 'load-previous-valid'): void
  (event: 'return-latest'): void
}>()

const drag = useFloatingBallDrag({
  onToggleClick: () => emit('update:open', !props.open),
})

const customPanelCoords = ref<{ left: number; top: number } | null>(null)
const panelDragging = ref(false)
let panelDragSession: {
  pointerId: number
  startX: number
  startY: number
  originLeft: number
  originTop: number
} | null = null

const resolvedPanelPosition = computed(() => {
  const base = drag.panelPosition.value
  if (!customPanelCoords.value) return base
  const vw = typeof window !== 'undefined' ? window.innerWidth : 1440
  const vh = typeof window !== 'undefined' ? window.innerHeight : 900
  const maxLeft = Math.max(16, vw - base.width - 16)
  const maxTop = Math.max(56, vh - base.height - 16)
  return {
    ...base,
    left: Math.max(16, Math.min(maxLeft, customPanelCoords.value.left)),
    top: Math.max(56, Math.min(maxTop, customPanelCoords.value.top)),
  }
})

function handlePanelDragStart(event: PointerEvent) {
  if (event.button !== 0) return
  const target = event.currentTarget as HTMLElement | null
  if (target && typeof target.setPointerCapture === 'function') {
    try {
      target.setPointerCapture(event.pointerId)
    } catch {
      // ignore synthetic events
    }
  }
  const current = resolvedPanelPosition.value
  panelDragging.value = true
  panelDragSession = {
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    originLeft: current.left,
    originTop: current.top,
  }
}

function handlePanelDragMove(event: PointerEvent) {
  if (!panelDragSession || event.pointerId !== panelDragSession.pointerId) return
  const base = drag.panelPosition.value
  const vw = typeof window !== 'undefined' ? window.innerWidth : 1440
  const vh = typeof window !== 'undefined' ? window.innerHeight : 900
  const maxLeft = Math.max(16, vw - base.width - 16)
  const maxTop = Math.max(56, vh - base.height - 16)
  customPanelCoords.value = {
    left: Math.max(16, Math.min(maxLeft, panelDragSession.originLeft + (event.clientX - panelDragSession.startX))),
    top: Math.max(56, Math.min(maxTop, panelDragSession.originTop + (event.clientY - panelDragSession.startY))),
  }
}

function handlePanelDragEnd(event: PointerEvent) {
  if (!panelDragSession || event.pointerId !== panelDragSession.pointerId) return
  panelDragSession = null
  panelDragging.value = false
}

watch(
  () => drag.dragging.value,
  (isBallDragging) => {
    if (isBallDragging) {
      customPanelCoords.value = null
    }
  },
)

const issueFilter = ref<EmrDemoIssueFilter>('all')
const activeForm = ref<{ ruleId: string; mode: 'appeal' | 'rectify' } | null>(null)
const formText = ref('')
const formError = ref('')
const expandedDetails = ref(new Set<string>())

const filterOptions: Array<{ key: EmrDemoIssueFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'open', label: '待处理' },
  { key: 'appealing', label: '申诉中' },
  { key: 'closed', label: '已闭环' },
]

watch(
  () => props.issues.map((item) => item.ruleId).join('|'),
  () => {
    activeForm.value = null
    formText.value = ''
    formError.value = ''
    issueFilter.value = 'all'
    expandedDetails.value = new Set<string>()
  },
)

const subSummaryText = computed(() => {
  if (props.resultState === 'loading') return '正在读取质控结果…'
  if (props.resultState === 'not_found') return '尚未执行质控'
  if (props.resultState === 'technical_error') return '资料准备未完成'
  const base = `待处理 ${props.metrics.openCount} · 申诉中 ${props.metrics.appealingCount} · 未读 ${props.metrics.unreadCount}`
  return props.expectedRuleCount > 0 ? `核查 ${props.expectedRuleCount} 项 · ${base}` : base
})

const filteredIssues = computed(() =>
  props.issues.filter((item) => {
    if (issueFilter.value === 'open') {
      return item.status === 'open' || item.status === 'appeal_rejected'
    }
    if (issueFilter.value === 'appealing') return item.status === 'appealing'
    if (issueFilter.value === 'closed') {
      return item.status === 'rectified' || item.status === 'appeal_approved'
    }
    return true
  }),
)

const handledIssues = computed(() => props.issues.filter((item) => item.status !== 'open'))

function statusLabel(status: EmrDemoIssueStatus): string {
  const labels: Record<EmrDemoIssueStatus, string> = {
    open: '待处理',
    appeal_rejected: '申诉驳回',
    appealing: '申诉中',
    rectified: '已整改',
    appeal_approved: '申诉通过',
  }
  return labels[status]
}

function notificationKindLabel(kind: EmrDemoNotificationKind): string {
  const labels: Record<EmrDemoNotificationKind, string> = {
    qc_result: '质控提醒',
    appeal_rejected: '申诉驳回',
    appeal_approved: '申诉通过',
    urge: '整改催办',
  }
  return labels[kind]
}

function timelineActorLabel(actor: EmrDemoTimelineActor): string {
  return actor === 'qc_reviewer' ? '质控端（模拟）' : '临床医师'
}

function timelineActionLabel(action: EmrDemoTimelineAction): string {
  const labels: Record<EmrDemoTimelineAction, string> = {
    appeal_submit: '发起申诉',
    appeal_approve: '审批通过',
    appeal_reject: '驳回申诉',
    rectify_submit: '标记已整改',
    withdraw: '撤回处理',
  }
  return labels[action]
}

function formatShortTime(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '刚刚'
  const hh = String(date.getHours()).padStart(2, '0')
  const mm = String(date.getMinutes()).padStart(2, '0')
  return `${hh}:${mm}`
}

function hasExtraDetails(issue: EmrDemoIssueView): boolean {
  return Boolean(issue.suggestion) || issue.evidences.length > 1
}

function toggleDetail(ruleId: string) {
  const next = new Set(expandedDetails.value)
  if (next.has(ruleId)) next.delete(ruleId)
  else next.add(ruleId)
  expandedDetails.value = next
}

function evidenceChipLabel(ev: SingleRecordQcEvidence, index: number): string {
  const base = String(ev.source_label || ev.source_type || `依据 ${index + 1}`).trim()
  if (ev.evidence_role === 'opinion') return `${base}（意见）`
  if (ev.evidence_role === 'execution') return `${base}（执行）`
  return base
}

function openInlineForm(issue: EmrDemoIssueView, mode: 'appeal' | 'rectify') {
  activeForm.value = { ruleId: issue.ruleId, mode }
  formError.value = ''
  formText.value =
    mode === 'appeal'
      ? issue.appealReason || ''
      : issue.rectifyNote || EMR_DEMO_DEFAULT_RECTIFY_NOTE
  if (issue.isDischargeMedicationRule) {
    emit('open-discharge-record', issue.rawItem)
  } else if (issue.evidences.length > 0) {
    emit('locate-rule', issue.rawItem)
  }
}

function closeInlineForm() {
  activeForm.value = null
  formText.value = ''
  formError.value = ''
}

function submitInlineForm() {
  if (!activeForm.value) return
  const { ruleId, mode } = activeForm.value
  const value = formText.value.trim()
  if (mode === 'appeal' && value.length < 4) {
    formError.value = '请填写至少 4 个字的申诉理由'
    return
  }
  if (mode === 'appeal') {
    emit('submit-appeal', ruleId, value)
  } else {
    emit('submit-rectification', ruleId, value)
  }
  closeInlineForm()
}

function handleNotificationClick(notif: EmrDemoNotification) {
  emit('mark-notification-read', notif.id)
  if (notif.ruleId) {
    const target = props.issues.find((item) => item.ruleId === notif.ruleId)
    emit('update:activeTab', 'issues')
    issueFilter.value = 'all'
    if (target) {
      if (target.isDischargeMedicationRule) {
        emit('open-discharge-record', target.rawItem)
      } else if (target.evidences.length > 0) {
        emit('locate-rule', target.rawItem)
      }
    }
  }
}

defineExpose({
  resetBallPosition: () => {
    customPanelCoords.value = null
    drag.resetPosition()
  },
})
</script>
