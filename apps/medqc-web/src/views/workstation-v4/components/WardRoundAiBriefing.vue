<template>
  <section
    class="wr-pomr-shell"
    :class="{ 'wr-pomr-shell--collapsed': !loading && briefing?.status !== 'ready' }"
    aria-label="AI 查房前要点"
  >
    <div
      v-if="loading"
      class="wr-ai-loading"
      role="status"
    >
      <span
        class="wr-ai-spinner"
        aria-hidden="true"
      />
      <span>正在综合阅读病历与检验检查变化，下方原始事实已可先行核对…</span>
    </div>

    <div
      v-if="!loading && fallbackNotice"
      class="wr-alert wr-alert--warning wr-alert--actionable"
      role="status"
    >
      <span>{{ fallbackNotice }}</span>
      <button
        type="button"
        class="wr-btn wr-btn--sm"
        data-testid="wr-retry-briefing"
        @click="$emit('refresh')"
      >
        重新提炼
      </button>
    </div>

    <div
      v-if="loading || briefing?.status === 'ready'"
      class="wr-pomr-workbench"
    >
      <div class="wr-pomr-main mq-card">
        <header class="wr-pomr-head">
          <div class="wr-pomr-head__left">
            <h3 class="wr-pomr-head__title">
              查房手卡 · 临床问题
            </h3>
            <span
              v-if="briefing?.status === 'ready'"
              class="wr-count-badge"
            >{{ problems.length }}</span>
            <span
              v-if="!loading && briefing?.status === 'ready' && unifiedModeText"
              class="wr-mode-desc"
            >{{ unifiedModeText }}</span>
            <span
              v-if="!loading && briefing?.status === 'ready' && briefing.source_count"
              class="wr-mode-desc"
            >· 基于 {{ briefing.source_count }} 条记录</span>
          </div>
          <div
            v-if="loading || (briefing && briefing.status !== 'empty')"
            class="wr-pomr-head__actions"
          >
            <div
              v-if="briefing?.status === 'ready'"
              class="wr-sub-seg"
              role="tablist"
              aria-label="查房内容视图"
            >
              <button
                type="button"
                role="tab"
                class="wr-sub-seg__btn"
                :class="{ 'is-active': activeSubTab === 'focus' }"
                :aria-selected="activeSubTab === 'focus'"
                @click="activeSubTab = 'focus'"
              >
                重点关注 ({{ problems.length }})
              </button>
              <button
                type="button"
                role="tab"
                class="wr-sub-seg__btn"
                :class="{ 'is-active': activeSubTab === 'todo' }"
                :aria-selected="activeSubTab === 'todo'"
                @click="activeSubTab = 'todo'"
              >
                待跟进与必查 ({{ todoTotalCount }})
              </button>
            </div>
            <div
              class="wr-mode-seg"
              role="group"
              aria-label="AI 思考模式"
            >
              <button
                v-for="opt in modeOptions"
                :key="opt.value"
                type="button"
                class="wr-mode-seg__btn"
                :class="{ 'is-active': selectedMode === opt.value }"
                :aria-pressed="selectedMode === opt.value"
                :title="opt.hint"
                @click="onSelectMode(opt.value)"
              >
                {{ opt.label }}
              </button>
            </div>
            <button
              v-if="!loading && briefing && briefing.status !== 'empty'"
              type="button"
              class="wr-btn wr-btn--sm"
              @click="$emit('refresh')"
            >
              重新提炼
            </button>
          </div>
        </header>

        <div class="wr-pomr-scroll">
          <!-- 重点关注子视图（纯白半透明概览指标 + POMR 双栏问题卡 + 关键检验表） -->
          <div
            v-show="activeSubTab === 'focus'"
            class="wr-sub-pane"
          >
            <div
              v-if="briefing?.status === 'ready' && (overviewKpis.length || clinicalChanges.length)"
              class="wr-overview-glass mq-inset"
            >
              <p
                v-if="clinicalChanges.length"
                class="wr-overview-glass__summary"
              >
                <strong>本次概览：</strong>{{ clinicalChanges.slice(0, 2).map((c) => c.summary).join('；') }}
              </p>
              <div
                v-if="overviewKpis.length"
                class="wr-kpi-row"
              >
                <button
                  v-for="(kpi, kIdx) in overviewKpis"
                  :key="kIdx"
                  type="button"
                  class="wr-kpi-card"
                  @click="kpi.documentId && $emit('open', kpi.documentId)"
                >
                  <div class="wr-kpi-card__top">
                    <span>{{ kpi.label }}</span>
                    <span
                      v-if="kpi.tag"
                      class="wr-tag"
                      :class="kpi.tagCls"
                    >{{ kpi.tag }}</span>
                  </div>
                  <div class="wr-kpi-card__val">
                    {{ kpi.value }}
                  </div>
                </button>
              </div>
            </div>

            <section
              v-if="briefing?.status === 'ready' && problems.length"
              aria-label="本次查房重点"
              class="wr-problem-list"
            >
              <article
                v-for="(item, idx) in visibleProblems"
                :key="idx"
                class="wr-problem-card"
                :class="{
                  'is-selected': selectedProblemIdx === idx,
                  'wr-problem-card--critical': item.pinned_critical || item.status === '危急',
                }"
                @click="selectProblem(idx)"
              >
                <div class="wr-problem-card__top">
                  <div class="wr-problem-card__title-wrap">
                    <span class="wr-problem-card__num">{{ String(idx + 1).padStart(2, '0') }}</span>
                    <h4 class="wr-problem-card__title">
                      {{ item.title }}
                    </h4>
                    <span
                      class="wr-tag"
                      :class="problemStatusClass(item)"
                    >{{ item.pinned_critical ? '危急置顶' : item.status }}</span>
                  </div>
                  <div
                    v-if="citationIndicesOf(item).length"
                    class="wr-cite-group"
                    @click.stop
                  >
                    <button
                      v-for="cIdx in citationIndicesOf(item)"
                      :key="cIdx"
                      type="button"
                      class="wr-cite-btn"
                      :class="{ 'is-active': activeCitationIndex === cIdx }"
                      :title="citationTooltip(cIdx)"
                      @click="selectCitation(cIdx, item.evidence_quote || item.current_situation, idx)"
                    >
                      [{{ cIdx }}]
                    </button>
                  </div>
                </div>

                <div class="wr-problem-card__cols">
                  <div class="wr-problem-col">
                    <div class="wr-problem-col__label">
                      <span>当前情况</span>
                    </div>
                    <p class="wr-problem-col__text">
                      {{ item.current_situation || '见关联病历原文' }}
                    </p>
                    <p
                      v-if="item.change_summary"
                      class="wr-problem-col__delta"
                    >
                      较前变化：{{ item.change_summary }}
                    </p>
                  </div>
                  <div class="wr-problem-col wr-problem-col--check">
                    <div class="wr-problem-col__label">
                      <span>{{ readonly ? '当时床旁核实（历史参考）' : '床旁核实' }}</span>
                      <span
                        v-if="item.check_type"
                        class="wr-tag wr-tag--neutral"
                      >{{ item.check_type }}</span>
                    </div>
                    <label
                      v-if="!readonly && item.bedside_check"
                      class="wr-check-row"
                      :class="{ 'is-done': checkedMap[idx] }"
                      @click.stop
                    >
                      <input
                        v-model="checkedMap[idx]"
                        type="checkbox"
                      >
                      <span>{{ item.bedside_check }}</span>
                    </label>
                    <p
                      v-else
                      class="wr-problem-col__text"
                    >
                      {{ item.bedside_check || (readonly ? '详见原始病历与当时查房记录' : '结合床旁查体与原始记录确认') }}
                    </p>
                  </div>
                </div>
              </article>
              <div
                v-if="problems.length > DEFAULT_VISIBLE_COUNTS.problems"
                class="wr-section-expand"
              >
                <button
                  type="button"
                  class="wr-section-expand__btn"
                  :aria-expanded="expandedSections.problems"
                  @click="toggleSection('problems')"
                >
                  {{
                    expandedSections.problems
                      ? `收起（仅显示前 ${DEFAULT_VISIBLE_COUNTS.problems} 项）`
                      : `展开剩余 ${problems.length - DEFAULT_VISIBLE_COUNTS.problems} 项`
                  }}
                </button>
              </div>
            </section>

            <section
              v-if="briefing?.status === 'ready' && briefing.lab_trends?.length"
              aria-label="关键检验变化"
              class="wr-panel-box"
            >
              <div class="wr-sub-section-head">
                <h4>关键检验变化</h4>
                <span>结构化前后值对比（{{ briefing.lab_trends.length }} 项）</span>
              </div>
              <table class="wr-lab-table">
                <thead>
                  <tr>
                    <th>指标</th>
                    <th>前值</th>
                    <th>本次</th>
                    <th>变化</th>
                    <th>标识</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="(lab, lIdx) in briefing.lab_trends"
                    :key="lIdx"
                    @click="lab.document_id && $emit('open', lab.document_id)"
                  >
                    <td>{{ lab.name }}</td>
                    <td>{{ lab.previous }}</td>
                    <td class="wr-lab-val">
                      {{ lab.current }} {{ lab.unit }}
                    </td>
                    <td>{{ lab.delta }}</td>
                    <td :class="labFlagClass(lab.flag)">
                      {{ lab.flag || '-' }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </section>
          </div>

          <!-- 待跟进与必查子视图（v-show 保持全部 DOM 契约在线） -->
          <div
            v-show="activeSubTab === 'todo'"
            class="wr-sub-pane"
          >
            <p
              v-if="briefing?.status === 'ready' && !todoTotalCount"
              class="wr-sub wr-empty-sub"
            >
              当前时间窗内暂无额外的待跟进计划、未解决问题或补充追问。
            </p>

            <section
              v-if="briefing?.status === 'ready' && planFollowup.length"
              aria-label="上次计划落实"
              class="wr-panel-box"
            >
              <div class="wr-sub-section-head">
                <h4>上次计划与会诊落实</h4>
                <span>{{ planFollowup.length }} 项</span>
              </div>
              <div class="wr-compact-list">
                <div
                  v-for="(item, pIdx) in visiblePlanFollowup"
                  :key="pIdx"
                  class="wr-compact-row"
                >
                  <div class="wr-compact-row__main">
                    <div class="wr-compact-row__head">
                      <strong>{{ item.plan }}</strong>
                      <span
                        class="wr-tag"
                        :class="planStatusClass(item.status)"
                      >{{ item.status }}</span>
                    </div>
                    <p
                      v-if="item.detail"
                      class="wr-compact-row__sub"
                    >
                      {{ item.detail }}
                    </p>
                  </div>
                  <div
                    v-if="citationIndicesOf(item).length"
                    class="wr-cite-group"
                  >
                    <button
                      v-for="cIdx in citationIndicesOf(item)"
                      :key="cIdx"
                      type="button"
                      class="wr-cite-btn"
                      :class="{ 'is-active': activeCitationIndex === cIdx }"
                      :title="citationTooltip(cIdx)"
                      @click="selectCitation(cIdx, item.detail || item.plan)"
                    >
                      [{{ cIdx }}]
                    </button>
                  </div>
                </div>
              </div>
              <div
                v-if="planFollowup.length > DEFAULT_VISIBLE_COUNTS.planFollowup"
                class="wr-section-expand"
              >
                <button
                  type="button"
                  class="wr-section-expand__btn"
                  :aria-expanded="expandedSections.planFollowup"
                  @click="toggleSection('planFollowup')"
                >
                  {{
                    expandedSections.planFollowup
                      ? `收起（仅显示前 ${DEFAULT_VISIBLE_COUNTS.planFollowup} 项）`
                      : `展开剩余 ${planFollowup.length - DEFAULT_VISIBLE_COUNTS.planFollowup} 项`
                  }}
                </button>
              </div>
            </section>

            <section
              v-if="briefing?.status === 'ready' && clinicalChanges.length"
              aria-label="核心病情变化"
              class="wr-panel-box"
            >
              <div class="wr-sub-section-head">
                <h4>核心病情变化</h4>
                <span>{{ clinicalChanges.length }} 项</span>
              </div>
              <div class="wr-compact-list">
                <div
                  v-for="(item, cIdx) in visibleClinicalChanges"
                  :key="cIdx"
                  class="wr-compact-row"
                >
                  <div class="wr-compact-row__main">
                    <div class="wr-compact-row__head">
                      <span
                        v-if="item.trend"
                        class="wr-tag"
                        :class="trendTagClass(item.trend)"
                      >{{ item.trend }}</span>
                      <span>{{ item.summary }}</span>
                    </div>
                  </div>
                  <div
                    v-if="citationIndicesOf(item).length"
                    class="wr-cite-group"
                  >
                    <button
                      v-for="n in citationIndicesOf(item)"
                      :key="n"
                      type="button"
                      class="wr-cite-btn"
                      :class="{ 'is-active': activeCitationIndex === n }"
                      :title="citationTooltip(n)"
                      @click="selectCitation(n, item.summary)"
                    >
                      [{{ n }}]
                    </button>
                  </div>
                </div>
              </div>
              <div
                v-if="clinicalChanges.length > DEFAULT_VISIBLE_COUNTS.clinicalChanges"
                class="wr-section-expand"
              >
                <button
                  type="button"
                  class="wr-section-expand__btn"
                  :aria-expanded="expandedSections.clinicalChanges"
                  @click="toggleSection('clinicalChanges')"
                >
                  {{
                    expandedSections.clinicalChanges
                      ? `收起（仅显示前 ${DEFAULT_VISIBLE_COUNTS.clinicalChanges} 项）`
                      : `展开剩余 ${clinicalChanges.length - DEFAULT_VISIBLE_COUNTS.clinicalChanges} 项`
                  }}
                </button>
              </div>
            </section>

            <section
              v-if="briefing?.status === 'ready' && unresolvedIssues.length"
              aria-label="未解决问题"
              class="wr-panel-box"
            >
              <div class="wr-sub-section-head">
                <h4>未解决问题与待核实事项</h4>
                <span>{{ unresolvedIssues.length }} 项</span>
              </div>
              <div class="wr-compact-list">
                <div
                  v-for="(item, uIdx) in visibleUnresolvedIssues"
                  :key="uIdx"
                  class="wr-compact-row"
                >
                  <div class="wr-compact-row__main">
                    <div class="wr-compact-row__head">
                      <span>{{ item.issue }}</span>
                    </div>
                  </div>
                  <div
                    v-if="citationIndicesOf(item).length"
                    class="wr-cite-group"
                  >
                    <button
                      v-for="n in citationIndicesOf(item)"
                      :key="n"
                      type="button"
                      class="wr-cite-btn"
                      :class="{ 'is-active': activeCitationIndex === n }"
                      :title="citationTooltip(n)"
                      @click="selectCitation(n, item.issue)"
                    >
                      [{{ n }}]
                    </button>
                  </div>
                </div>
              </div>
              <div
                v-if="unresolvedIssues.length > DEFAULT_VISIBLE_COUNTS.unresolvedIssues"
                class="wr-section-expand"
              >
                <button
                  type="button"
                  class="wr-section-expand__btn"
                  :aria-expanded="expandedSections.unresolvedIssues"
                  @click="toggleSection('unresolvedIssues')"
                >
                  {{
                    expandedSections.unresolvedIssues
                      ? `收起（仅显示前 ${DEFAULT_VISIBLE_COUNTS.unresolvedIssues} 项）`
                      : `展开剩余 ${unresolvedIssues.length - DEFAULT_VISIBLE_COUNTS.unresolvedIssues} 项`
                  }}
                </button>
              </div>
            </section>

            <section
              v-if="briefing?.status === 'ready' && extraQuestions.length"
              aria-label="AI 个性化床旁追问"
              class="wr-panel-box"
            >
              <div class="wr-sub-section-head">
                <h4>{{ readonly ? '当时补充核实（历史参考）' : '补充床旁核实' }}</h4>
                <span>{{ extraQuestions.length }} 项</span>
              </div>
              <div class="wr-compact-list">
                <div
                  v-for="(item, qIdx) in visibleExtraQuestions"
                  :key="qIdx"
                  class="wr-compact-row"
                >
                  <div class="wr-compact-row__main">
                    <strong>{{ item.question }}</strong>
                    <p
                      v-if="item.target"
                      class="wr-compact-row__sub"
                    >
                      核对目的：{{ item.target }}
                    </p>
                  </div>
                  <div
                    v-if="citationIndicesOf(item).length"
                    class="wr-cite-group"
                  >
                    <button
                      v-for="n in citationIndicesOf(item)"
                      :key="n"
                      type="button"
                      class="wr-cite-btn"
                      :class="{ 'is-active': activeCitationIndex === n }"
                      :title="citationTooltip(n)"
                      @click="selectCitation(n, item.question)"
                    >
                      [{{ n }}]
                    </button>
                  </div>
                </div>
              </div>
              <div
                v-if="extraQuestions.length > DEFAULT_VISIBLE_COUNTS.extraQuestions"
                class="wr-section-expand"
              >
                <button
                  type="button"
                  class="wr-section-expand__btn"
                  :aria-expanded="expandedSections.extraQuestions"
                  @click="toggleSection('extraQuestions')"
                >
                  {{
                    expandedSections.extraQuestions
                      ? `收起（仅显示前 ${DEFAULT_VISIBLE_COUNTS.extraQuestions} 项）`
                      : `展开剩余 ${extraQuestions.length - DEFAULT_VISIBLE_COUNTS.extraQuestions} 项`
                  }}
                </button>
              </div>
            </section>
          </div>
        </div>
      </div>

      <section
        v-if="briefing?.status === 'ready'"
        class="wr-evidence-pane mq-card"
        aria-label="病历原文证据预览"
      >
        <div class="wr-evidence-pane__head">
          <div
            v-if="canShowLiveTimeline"
            class="wr-right-tabs"
            role="tablist"
            aria-label="右侧病历核对视图"
          >
            <button
              type="button"
              role="tab"
              class="wr-right-tabs__btn"
              :class="{ 'is-active': rightTab === 'evidence' }"
              :aria-selected="rightTab === 'evidence'"
              data-testid="wr-right-tab-evidence"
              @click="rightTab = 'evidence'"
            >
              原文依据
            </button>
            <button
              type="button"
              role="tab"
              class="wr-right-tabs__btn"
              :class="{ 'is-active': rightTab === 'timeline' }"
              :aria-selected="rightTab === 'timeline'"
              data-testid="wr-right-tab-timeline"
              @click="rightTab = 'timeline'"
            >
              疗程时间轴
            </button>
            <button
              type="button"
              role="tab"
              class="wr-right-tabs__btn"
              :class="{ 'is-active': rightTab === 'calendar' }"
              :aria-selected="rightTab === 'calendar'"
              data-testid="wr-right-tab-calendar"
              @click="rightTab = 'calendar'"
            >
              近7天日历
            </button>
          </div>
          <h3
            v-else
            class="wr-evidence-pane__title"
          >
            <MqIcon
              name="doc"
              :size="15"
            />
            <span>病历原文依据</span>
          </h3>
          <div
            v-if="rightTab === 'evidence'"
            class="wr-evidence-pane__head-right"
          >
            <div
              class="wr-fs-seg"
              role="group"
              aria-label="原文字号"
            >
              <button
                v-for="sz in ([14, 16, 18] as const)"
                :key="sz"
                type="button"
                class="wr-fs-seg__btn"
                :class="{ 'is-active': evFontSize === sz }"
                @click="evFontSize = sz"
              >
                {{ sz }}
              </button>
            </div>
            <button
              v-if="activeCitation?.document_id"
              type="button"
              class="wr-btn wr-btn--sm ai-src-btn"
              @click="$emit('open', activeCitation.document_id)"
            >
              查看完整病历 ↗
            </button>
          </div>
        </div>

        <div
          v-if="rightTab !== 'evidence' && canShowLiveTimeline"
          class="wr-evidence-pane__body"
        >
          <WardRoundTimelineCalendar
            :key="`${instituteId || ''}||${patientId || ''}||${visitId || ''}`"
            :visit-id="visitId || ''"
            :institute-id="instituteId || ''"
            :patient-id="patientId || ''"
            :mode="rightTab === 'calendar' ? 'calendar' : 'timeline'"
            @open="$emit('open', $event)"
          />
        </div>

        <div
          v-else-if="activeCitation"
          class="wr-evidence-pane__body"
          :style="{ '--ev-fs': `${evFontSize}px` }"
        >
          <div class="wr-white-paper">
            <div class="wr-white-paper__head">
              <h4 class="wr-evidence-doc-title">
                <span class="wr-evidence-doc-index">[{{ activeCitation.index }}]</span>
                <span>{{ activeCitation.label || activeCitation.title }}</span>
              </h4>
              <p class="wr-evidence-doc-meta">
                {{ formatWardRoundTime(activeCitation.time) }}
              </p>
            </div>

            <div class="wr-evidence-quote-box">
              <template
                v-for="(seg, sIdx) in highlightedSegments"
                :key="sIdx"
              >
                <mark
                  v-if="seg.hl"
                  class="wr-quote-hl"
                >{{ seg.text }}</mark>
                <template v-else>
                  {{ seg.text }}
                </template>
              </template>
            </div>
          </div>

          <div
            v-if="allCitations.length > 1"
            class="wr-evidence-index-list"
            aria-label="本页引用索引"
          >
            <div class="wr-evidence-index-list__title">
              本页关联证据（{{ allCitations.length }}）
            </div>
            <button
              v-for="c in allCitations"
              :key="c.index"
              type="button"
              class="wr-evidence-index-item"
              :class="{ 'is-active': activeCitationIndex === c.index }"
              @click="selectCitation(c.index)"
            >
              <span class="wr-evidence-doc-index">[{{ c.index }}]</span>
              <span class="wr-evidence-index-item__name">{{ c.label || c.title }}</span>
              <span class="wr-evidence-index-item__time">{{ formatWardRoundShortTime(c.time) }}</span>
            </button>
          </div>
        </div>
        <div
          v-else
          class="wr-evidence-pane__body"
        >
          <p class="wr-sub">
            点击左侧临床问题卡片或 [1] 编号，在此核对对应原文摘录。
          </p>
        </div>

        <div
          v-if="rightTab === 'evidence' && allCitations.length > 0"
          class="wr-evidence-pane__foot"
        >
          <div
            v-if="allCitations.length > 1"
            class="wr-ev-pills"
          >
            <button
              v-for="c in allCitations.slice(0, 8)"
              :key="c.index"
              type="button"
              class="wr-ev-pill"
              :class="{ 'is-on': activeCitationIndex === c.index }"
              @click="selectCitation(c.index)"
            >
              [{{ c.index }}]
            </button>
          </div>
          <div class="wr-ev-pager">
            <button
              type="button"
              class="wr-btn wr-btn--sm"
              :disabled="activeCitationIndex <= 1"
              @click="stepCitation(-1)"
            >
              &lt; 上一处
            </button>
            <span class="wr-evidence-pager-count">{{ activeCitationIndex }} / {{ allCitations.length }}</span>
            <button
              type="button"
              class="wr-btn wr-btn--sm"
              :disabled="activeCitationIndex >= allCitations.length"
              @click="stepCitation(1)"
            >
              下一处 &gt;
            </button>
          </div>
        </div>
      </section>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import WardRoundTimelineCalendar from './WardRoundTimelineCalendar.vue'
import {
  formatWardRoundShortTime,
  formatWardRoundTime,
  type AiBriefingMode,
  type RoundAiBedsideQuestion,
  type RoundAiBriefing,
  type RoundAiCitation,
  type RoundAiFocusItem,
  type RoundAiProblem,
  type RoundSource,
} from '@/services/ward-round-service'

const props = withDefaults(
  defineProps<{
    briefing?: RoundAiBriefing
    loading: boolean
    selectedMode?: AiBriefingMode
    readonly?: boolean
    visitId?: string
    instituteId?: string
    patientId?: string
  }>(),
  {
    briefing: undefined,
    selectedMode: 'auto',
    readonly: false,
    visitId: '',
    instituteId: '',
    patientId: '',
  },
)

const hasCaseCoords = computed(() => Boolean(props.visitId && props.instituteId && props.patientId))
// 历史查房回放（readonly=true）下隐藏全量时间轴与近7天日历，杜绝时间穿越泄露后续记录
const canShowLiveTimeline = computed(() => hasCaseCoords.value && !props.readonly)
const rightTab = ref<'evidence' | 'timeline' | 'calendar'>('evidence')

watch(
  () => [props.instituteId, props.patientId, props.visitId, props.readonly],
  () => {
    rightTab.value = 'evidence'
  },
)

const emit = defineEmits<{
  open: [documentId: string]
  refresh: []
  'change-mode': [mode: AiBriefingMode]
}>()

const modeOptions: { value: AiBriefingMode; label: string; hint: string }[] = [
  { value: 'auto', label: '智能', hint: '重症、危急或多源复杂病例自动开启深度思考，其余走快速分析' },
  { value: 'deep', label: '深度', hint: '开启深度思考，临床综合推理更细致（约 20 秒）' },
  { value: 'fast', label: '快速', hint: '关闭深度思考，快速生成查房要点（约 6 秒）' },
]

const DEFAULT_VISIBLE_COUNTS = {
  problems: 5,
  planFollowup: 4,
  clinicalChanges: 4,
  unresolvedIssues: 4,
  extraQuestions: 4,
} as const

type ExpandableSectionKey = keyof typeof DEFAULT_VISIBLE_COUNTS

const selectedProblemIdx = ref(0)
const activeCitationIndex = ref(1)
const activeHighlightQuote = ref('')
const checkedMap = reactive<Record<number, boolean>>({})
const expandedSections = reactive<Record<ExpandableSectionKey, boolean>>({
  problems: false,
  planFollowup: false,
  clinicalChanges: false,
  unresolvedIssues: false,
  extraQuestions: false,
})

function toggleSection(key: ExpandableSectionKey) {
  expandedSections[key] = !expandedSections[key]
}

function onSelectMode(mode: AiBriefingMode) {
  if (mode === props.selectedMode) return
  emit('change-mode', mode)
}

function sourceCitationKey(src: {
  source_id?: string
  table?: string
  document_id?: string
  time?: string
  role?: string
  label?: string
  title?: string
}): string {
  const factKey = (src.source_id || src.label || src.title || '').trim()
  return [factKey, src.table || '', src.document_id || '', src.time || '', src.role || ''].join('|')
}

function itemRefKeys(item: { source_ids?: string[]; sources?: RoundSource[] }): Set<string> {
  const sids = (item.source_ids ?? []).map((s) => s.trim()).filter(Boolean)
  if (sids.length) return new Set(sids)
  return new Set((item.sources ?? []).map((s) => sourceCitationKey(s)))
}

function isSubset(sub: Set<string>, sup: Set<string>): boolean {
  if (!sub.size) return false
  for (const val of sub) {
    if (!sup.has(val)) return false
  }
  return true
}

function hasOverlap(a: Set<string>, b: Set<string>): boolean {
  for (const val of a) {
    if (b.has(val)) return true
  }
  return false
}

interface LegacyQuestionMatch {
  byFocusIdx: Map<number, RoundAiBedsideQuestion>
  consumedQuestionIndices: Set<number>
}

function matchLegacyBedsideQuestions(
  focusList: RoundAiFocusItem[],
  questions: RoundAiBedsideQuestion[],
): LegacyQuestionMatch {
  const matchedByFocus = new Map<number, Array<{ qIdx: number; q: RoundAiBedsideQuestion }>>()
  const focusTitles = focusList.map((f) => (f.title || '').trim())
  const focusKeys = focusList.map((f) => itemRefKeys(f))

  questions.forEach((q, qIdx) => {
    const qKeys = itemRefKeys(q)
    if (!qKeys.size) return
    const qTarget = (q.target || '').trim()
    // 1) 目标明确指向某个/多个焦点标题时，仅当唯一命中且来源归属该焦点才配对；
    //    目标与来源冲突或同名歧义时一律独立展示，禁止回退到按来源配给其他焦点。
    const targetNameHits = focusTitles
      .map((t, idx) => (qTarget && t && qTarget === t ? idx : -1))
      .filter((idx) => idx >= 0)
    if (targetNameHits.length) {
      if (targetNameHits.length === 1 && isSubset(qKeys, focusKeys[targetNameHits[0]])) {
        const list = matchedByFocus.get(targetNameHits[0]) ?? []
        list.push({ qIdx, q })
        matchedByFocus.set(targetNameHits[0], list)
      }
      return
    }

    // 2) 仅当目标未明确指向任何焦点标题时，允许按来源唯一归属配对
    const overlapHits = focusKeys
      .map((fKeys, idx) => (hasOverlap(qKeys, fKeys) ? idx : -1))
      .filter((idx) => idx >= 0)
    if (overlapHits.length === 1 && isSubset(qKeys, focusKeys[overlapHits[0]])) {
      const list = matchedByFocus.get(overlapHits[0]) ?? []
      list.push({ qIdx, q })
      matchedByFocus.set(overlapHits[0], list)
    }
  })

  const byFocusIdx = new Map<number, RoundAiBedsideQuestion>()
  const consumedQuestionIndices = new Set<number>()
  for (const [idx, list] of matchedByFocus.entries()) {
    if (list.length === 1) {
      byFocusIdx.set(idx, list[0].q)
      consumedQuestionIndices.add(list[0].qIdx)
    }
  }
  return { byFocusIdx, consumedQuestionIndices }
}

const legacyMatch = computed<LegacyQuestionMatch | null>(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready' || b.clinical_problems?.length) return null
  return matchLegacyBedsideQuestions(b.round_focus ?? [], b.bedside_questions ?? [])
})

const problems = computed<RoundAiProblem[]>(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  if (b.clinical_problems?.length) return b.clinical_problems
  const focusList = b.round_focus ?? []
  const matched = legacyMatch.value?.byFocusIdx ?? new Map<number, RoundAiBedsideQuestion>()
  return focusList.map((f, idx) => {
    const linked = matched.get(idx)
    return {
      title: f.title,
      status: f.pinned_critical ? '危急' : '待核实',
      current_situation: f.reason,
      change_summary: '',
      bedside_check: linked?.question || '',
      check_type: linked?.check_type || '核对',
      evidence_quote: '',
      source_ids: f.source_ids ?? [],
      sources: f.sources ?? [],
      citation_indices: f.citation_indices,
      pinned_critical: f.pinned_critical,
    }
  })
})

const extraQuestions = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  const qs = b.bedside_questions ?? []
  if (!qs.length) return []

  // 旧格式路径直接使用已消费追问索引，精确保留同文案不同来源的未消费追问
  if (legacyMatch.value) {
    return qs.filter((q, qIdx) => Boolean(q.question) && !legacyMatch.value!.consumedQuestionIndices.has(qIdx))
  }

  // POMR / 后端已归并路径：按「追问文案 + 目标不冲突 + 来源子集」执行 1 对 1 消费匹配，避免同文案不同证据追问被误隐藏
  const consumed = new Set<number>()
  const problemTitles = new Set(problems.value.map((p) => (p.title || '').trim()).filter(Boolean))
  for (const p of problems.value) {
    const check = (p.bedside_check || '').trim()
    if (!check) continue
    const pTitle = (p.title || '').trim()
    const pKeys = itemRefKeys(p)
    const hitIdx = qs.findIndex((q, qIdx) => {
      if (consumed.has(qIdx)) return false
      if ((q.question || '').trim() !== check) return false
      const qTarget = (q.target || '').trim()
      if (qTarget && problemTitles.has(qTarget) && qTarget !== pTitle) return false
      const qKeys = itemRefKeys(q)
      if (!qKeys.size) return !pKeys.size
      return isSubset(qKeys, pKeys)
    })
    if (hitIdx >= 0) consumed.add(hitIdx)
  }
  return qs.filter((q, qIdx) => Boolean(q.question) && !consumed.has(qIdx))
})

const planFollowup = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  return b.plan_followup ?? []
})

const clinicalChanges = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  return b.clinical_changes ?? []
})

const unresolvedIssues = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  return (b.unresolved_issues ?? []).filter((item) => Boolean(item.issue?.trim()))
})

const visibleProblems = computed(() =>
  expandedSections.problems
    ? problems.value
    : problems.value.slice(0, DEFAULT_VISIBLE_COUNTS.problems),
)

const visiblePlanFollowup = computed(() =>
  expandedSections.planFollowup
    ? planFollowup.value
    : planFollowup.value.slice(0, DEFAULT_VISIBLE_COUNTS.planFollowup),
)

const visibleClinicalChanges = computed(() =>
  expandedSections.clinicalChanges
    ? clinicalChanges.value
    : clinicalChanges.value.slice(0, DEFAULT_VISIBLE_COUNTS.clinicalChanges),
)

const visibleUnresolvedIssues = computed(() =>
  expandedSections.unresolvedIssues
    ? unresolvedIssues.value
    : unresolvedIssues.value.slice(0, DEFAULT_VISIBLE_COUNTS.unresolvedIssues),
)

const visibleExtraQuestions = computed(() =>
  expandedSections.extraQuestions
    ? extraQuestions.value
    : extraQuestions.value.slice(0, DEFAULT_VISIBLE_COUNTS.extraQuestions),
)

const activeSubTab = ref<'focus' | 'todo'>('focus')
const evFontSize = ref<14 | 16 | 18>(16)

const todoTotalCount = computed(
  () =>
    planFollowup.value.length +
    unresolvedIssues.value.length +
    clinicalChanges.value.length +
    extraQuestions.value.length,
)

const overviewKpis = computed(() => {
  const labs = props.briefing?.lab_trends ?? []
  return labs.slice(0, 3).map((lab) => {
    const flag = (lab.flag || '').toUpperCase()
    const isHigh = flag.includes('H') || flag.includes('↑') || flag.includes('高')
    const isLow = flag.includes('L') || flag.includes('↓') || flag.includes('低')
    return {
      label: lab.name,
      value: `${lab.current}${lab.unit ? ` ${lab.unit}` : ''}`,
      tag: lab.delta || lab.flag || '',
      tagCls: isHigh ? 'wr-tag--danger' : isLow ? 'wr-tag--warn' : 'wr-tag--blue',
      documentId: lab.document_id || '',
    }
  })
})

const allCitations = computed<RoundAiCitation[]>(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready') return []
  if (b.citations?.length) return b.citations
  const list: RoundAiCitation[] = []
  const seen = new Map<string, number>()
  const collect = (sources?: RoundSource[]) => {
    for (const src of sources ?? []) {
      const key = sourceCitationKey(src)
      if (seen.has(key)) continue
      const idx = list.length + 1
      seen.set(key, idx)
      list.push({
        index: idx,
        source_id: src.source_id || '',
        document_id: src.document_id || '',
        table: src.table || '',
        title: src.title || '',
        label: src.label || src.title || '',
        time: src.time || '',
        role: src.role,
        snippet: src.snippet || `${src.label || src.title}（点击上方“查看完整病历”核对原文）`,
      })
    }
  }
  for (const p of problems.value) collect(p.sources)
  for (const c of b.clinical_changes ?? []) collect(c.sources)
  for (const f of b.plan_followup ?? []) collect(f.sources)
  for (const u of b.unresolved_issues ?? []) collect(u.sources)
  for (const q of b.bedside_questions ?? []) collect(q.sources)
  return list
})

const citationKeyToIndex = computed(() => {
  const map = new Map<string, number>()
  for (const c of allCitations.value) {
    map.set(sourceCitationKey(c), c.index)
  }
  return map
})

function citationIndicesOf(item: { citation_indices?: number[]; sources?: RoundSource[] }): number[] {
  if (item.citation_indices?.length) return item.citation_indices
  const idxs: number[] = []
  for (const src of item.sources ?? []) {
    const idx = citationKeyToIndex.value.get(sourceCitationKey(src))
    if (idx && !idxs.includes(idx)) idxs.push(idx)
  }
  return idxs
}

const activeCitation = computed(() =>
  allCitations.value.find((c) => c.index === activeCitationIndex.value) ?? allCitations.value[0],
)

const highlightedSegments = computed(() => {
  const cite = activeCitation.value
  const text = cite?.snippet || `${cite?.label || cite?.title || '病历记录'}（点击“查看完整病历”核对完整文书）`
  const quote = activeHighlightQuote.value.trim()
  if (!quote || quote.length < 4) return [{ text, hl: false }]
  const pos = text.indexOf(quote)
  if (pos >= 0) {
    return [
      { text: text.slice(0, pos), hl: false },
      { text: text.slice(pos, pos + quote.length), hl: true },
      { text: text.slice(pos + quote.length), hl: false },
    ].filter((seg) => seg.text)
  }
  // 回退按标点拆分找最长命中的临床短句高亮
  const clauses = quote
    .split(/[，。；、,.;：:]/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 4)
    .sort((a, b) => b.length - a.length)
  for (const clause of clauses) {
    const p = text.indexOf(clause)
    if (p >= 0) {
      return [
        { text: text.slice(0, p), hl: false },
        { text: text.slice(p, p + clause.length), hl: true },
        { text: text.slice(p + clause.length), hl: false },
      ].filter((seg) => seg.text)
    }
  }
  return [{ text, hl: false }]
})

watch(
  () => props.briefing,
  () => {
    selectedProblemIdx.value = 0
    for (const k of Object.keys(checkedMap)) delete checkedMap[Number(k)]
    expandedSections.problems = false
    expandedSections.planFollowup = false
    expandedSections.clinicalChanges = false
    expandedSections.unresolvedIssues = false
    expandedSections.extraQuestions = false
    const firstProb = problems.value[0]
    const firstIdxs = firstProb ? citationIndicesOf(firstProb) : []
    activeCitationIndex.value = firstIdxs[0] || (allCitations.value[0]?.index ?? 1)
    activeHighlightQuote.value = firstProb?.evidence_quote || firstProb?.current_situation || ''
  },
  { immediate: true },
)

function selectProblem(idx: number) {
  selectedProblemIdx.value = idx
  const p = problems.value[idx]
  if (!p) return
  const idxs = citationIndicesOf(p)
  if (idxs.length) activeCitationIndex.value = idxs[0]
  activeHighlightQuote.value = p.evidence_quote || p.current_situation || ''
}

function selectCitation(cIdx: number, quote = '', problemIdx?: number) {
  rightTab.value = 'evidence'
  activeCitationIndex.value = cIdx
  activeHighlightQuote.value = quote
  if (problemIdx !== undefined) selectedProblemIdx.value = problemIdx
}

function stepCitation(delta: number) {
  const next = activeCitationIndex.value + delta
  if (next >= 1 && next <= allCitations.value.length) {
    activeCitationIndex.value = next
    activeHighlightQuote.value = ''
  }
}

function citationTooltip(cIdx: number): string {
  const c = allCitations.value.find((item) => item.index === cIdx)
  if (!c) return `证据 [${cIdx}]`
  return `[${cIdx}] ${c.label || c.title} ${formatWardRoundTime(c.time)}`
}

const unifiedModeText = computed(() => {
  const b = props.briefing
  if (!b || b.status !== 'ready' || !b.thinking_mode) return ''
  const req = b.requested_mode || props.selectedMode || 'auto'
  const actualLabel = b.thinking_mode === 'deep' ? '深度分析' : '快速分析'
  if (b.fallback_from_deep) return '深度思考超时 · 已自动回退快速分析'
  if (req === 'auto') {
    const suffix = b.thinking_mode === 'deep' && b.thinking_reason ? `（${b.thinking_reason}）` : ''
    return `智能选择 · 本次采用${actualLabel}${suffix}`
  }
  return b.thinking_mode === 'deep'
    ? `深度思考 · ${b.thinking_reason || '手动深度分析'}`
    : '快速模式'
})

const fallbackNotice = computed(() => {
  if (!props.briefing || props.briefing.status === 'ready') return ''
  switch (props.briefing.status) {
    case 'empty':
      return '窗口内暂无可供 AI 提炼的增量病历材料。'
    case 'unavailable':
      return 'AI 查房提炼暂未启用，下方确定性查房底板可正常使用。'
    case 'busy':
      return 'AI 提炼队列繁忙，可稍后点击“重新提炼”，下方确定性底板不受影响。'
    case 'stale':
      return '查房资料已更新，请刷新后重新生成 AI 要点。'
    default:
      return 'AI 提炼本次未能完成，已自动保留下方确定性底板，可点击“重新提炼”重试。'
  }
})

function problemStatusClass(item: RoundAiProblem): string {
  if (item.pinned_critical || item.status === '危急' || item.status === '加重') return 'wr-tag--danger'
  if (item.status === '改善') return 'wr-tag--success'
  if (item.status === '新增') return 'wr-tag--blue'
  if (item.status === '待核实') return 'wr-tag--warn'
  return 'wr-tag--neutral'
}

function planStatusClass(status: string): string {
  if (status === '已见落实线索') return 'wr-tag--success'
  if (status === '仅见开立医嘱，待核实执行' || status === '未见落实记录') return 'wr-tag--warn'
  return 'wr-tag--neutral'
}

function trendTagClass(trend: string): string {
  if (trend === '改善') return 'wr-tag--success'
  if (trend === '加重') return 'wr-tag--danger'
  if (trend === '新增') return 'wr-tag--blue'
  return 'wr-tag--neutral'
}

function labFlagClass(flag?: string): string {
  const f = (flag || '').toUpperCase()
  if (f.includes('H') || f.includes('↑') || f.includes('高')) return 'wr-lab-flag--high'
  if (f.includes('L') || f.includes('↓') || f.includes('低')) return 'wr-lab-flag--low'
  return ''
}
</script>

<style scoped src="../styles/ward-round.css"></style>
