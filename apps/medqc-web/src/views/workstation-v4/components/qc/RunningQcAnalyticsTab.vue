<template>
  <section
    class="rqa-shell"
    aria-label="运行病历质控每日统计分析"
    data-testid="running-qc-analytics-tab"
  >
    <!-- 顶部控制与时间筛选卡 -->
    <div class="mq-card rqa-toolbar-card">
      <div class="rqa-toolbar-row">
        <div class="rqa-toolbar-left">
          <div
            class="mq-segmented mq-segmented--sm"
            role="group"
            aria-label="统计周期快速切换"
          >
            <button
              v-for="item in PRESET_OPTIONS"
              :key="item.value"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': preset === item.value }"
              :data-testid="`rqa-preset-${item.value}`"
              @click="selectPreset(item.value)"
            >
              {{ item.label }}
            </button>
          </div>

          <Select
            v-if="preset === 'date'"
            v-model:value="selectedDate"
            aria-label="选择历史业务日期"
            style="width: 152px"
            :options="availableDateOptions"
            placeholder="选择日期"
            @change="loadAll"
          />

          <RangePicker
            v-if="preset === 'custom'"
            :value="customRange || undefined"
            value-format="YYYY-MM-DD"
            format="YYYY-MM-DD"
            allow-clear
            :placeholder="['开始日期', '结束日期']"
            @update:value="handleCustomRangeChange"
          />

          <Select
            v-if="!isDoctorOnly"
            :value="readonlyDepartmentMode && lockedDepartment ? lockedDepartment : activeDepartment || undefined"
            aria-label="科室筛选"
            style="width: 160px"
            :disabled="readonlyDepartmentMode"
            :options="departmentFilterOptions"
            allow-clear
            show-search
            placeholder="全部已核实科室"
            @update:value="handleDepartmentSelect"
          />

          <Select
            v-if="!isDoctorOnly"
            :value="activeDoctor || undefined"
            aria-label="主管医生筛选"
            style="width: 150px"
            :options="doctorFilterOptions"
            allow-clear
            show-search
            placeholder="全部主管医生"
            @change="handleDoctorSelect"
          />
        </div>

        <div class="rqa-toolbar-right">
          <div
            class="mq-segmented mq-segmented--sm"
            role="group"
            aria-label="正式统计与试评队列切换"
          >
            <button
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': cohortMode === 'formal' }"
              data-testid="rqa-cohort-formal"
              @click="switchCohort('formal')"
            >
              正式统计 ({{ dashboard?.trial_isolation.formal_case_count ?? '—' }})
            </button>
            <button
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': cohortMode === 'trial' }"
              data-testid="rqa-cohort-trial"
              @click="switchCohort('trial')"
            >
              试评隔离 ({{ dashboard?.trial_isolation.trial_case_count ?? '—' }})
            </button>
          </div>

          <button
            type="button"
            class="mq-btn"
            data-testid="rqa-toggle-definitions"
            @click="showDefinitions = !showDefinitions"
          >
            {{ showDefinitions ? '收起口径说明' : '口径说明' }}
          </button>

          <button
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="exporting || loading"
            data-testid="rqa-export-excel"
            @click="handleExportExcel"
          >
            {{ exporting ? '正在生成报表…' : '导出每日报表 (Excel)' }}
          </button>

          <button
            type="button"
            class="mq-btn"
            :disabled="loading"
            data-testid="rqa-refresh"
            @click="loadAll"
          >
            刷新
          </button>
        </div>
      </div>

      <div
        v-if="dashboard"
        class="rqa-meta-line"
      >
        <span>
          统计范围：<strong>{{ dashboard.scope.start_date }}</strong>
          <template v-if="dashboard.scope.start_date !== dashboard.scope.end_date">
            至 <strong>{{ dashboard.scope.end_date }}</strong>（{{ dashboard.overview.days_with_data }} 个有效运行日）
          </template>
        </span>
        <span>锚点业务日：<strong>{{ dashboard.scope.anchor_date }}</strong></span>
        <span>冻结评价截止：<strong>{{ formatRunningQcTimestamp(dashboard.scope.evaluation_cutoff) }}</strong></span>
        <span>数据更新截止：<strong>{{ formatRunningQcTimestamp(dashboard.scope.data_cutoff_time) }}</strong></span>
      </div>

      <div
        v-if="dashboard?.trial_isolation.notice"
        class="rqa-banner"
        :class="cohortMode === 'trial' ? 'rqa-banner--warning' : 'rqa-banner--info'"
        data-testid="rqa-cohort-banner"
      >
        <span class="rqa-banner__badge">
          {{ cohortMode === 'trial' ? '试评隔离警示' : '正式口径保护' }}
        </span>
        <span class="rqa-banner__body">{{ dashboard.trial_isolation.notice }}</span>
      </div>

      <div
        v-if="exportNotice"
        class="rqa-banner"
        :class="exportError ? 'rqa-banner--warning' : 'rqa-banner--info'"
        role="status"
      >
        <span class="rqa-banner__body">{{ exportNotice }}</span>
      </div>

      <!-- 简短口径说明面板 -->
      <div
        v-if="showDefinitions && dashboard"
        class="rqa-defs-grid"
        data-testid="rqa-metric-definitions"
      >
        <div
          v-for="(def, key) in dashboard.metric_definitions"
          :key="key"
          class="rqa-def-card"
        >
          <strong>{{ def.label }}</strong>
          <template v-if="key !== 'duration_metrics'">
            <div>分子：{{ def.numerator }}</div>
            <div>分母：{{ def.denominator }}</div>
          </template>
          <div>公式：{{ def.formula }}</div>
          <div>说明：{{ def.note }}</div>
        </div>
      </div>
    </div>

    <!-- 逐级下钻面包屑（保留筛选条件与返回位置） -->
    <nav
      v-if="drillCrumbs.length > 1"
      class="rqa-breadcrumb"
      aria-label="统计下钻路径"
      data-testid="rqa-drill-breadcrumb"
    >
      <div class="rqa-breadcrumb__trail">
        <template
          v-for="(crumb, idx) in drillCrumbs"
          :key="crumb.key"
        >
          <span
            v-if="idx > 0"
            class="rqa-breadcrumb__sep"
          >→</span>
          <button
            type="button"
            class="rqa-breadcrumb__crumb"
            :class="{ 'is-current': idx === drillCrumbs.length - 1 }"
            :disabled="idx === drillCrumbs.length - 1"
            @click="jumpToCrumb(idx)"
          >
            {{ crumb.label }}
          </button>
        </template>
      </div>
      <div class="rqa-toolbar-right">
        <button
          type="button"
          class="mq-btn"
          data-testid="rqa-drill-back"
          @click="popDrillStep"
        >
          返回上一级
        </button>
        <button
          type="button"
          class="mq-btn"
          data-testid="rqa-drill-reset"
          @click="resetDrillOnly"
        >
          回到当前总览
        </button>
      </div>
    </nav>

    <Alert
      v-if="loadError"
      type="error"
      :message="loadError"
      show-icon
    />

    <Spin
      v-else
      :spinning="loading"
      tip="正在汇总运行病历质控每日统计…"
    >
      <template v-if="dashboard">
        <!-- 模块 1：全院每日质控概览（含昨日同口径对比与区间四维口径） -->
        <section
          class="rqa-kpi-grid"
          :aria-label="scopeName + '每日质控概览'"
          data-testid="rqa-overview-kpis"
        >
          <article class="rqa-kpi-card">
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">在院 / 应质控病历</span>
              <MqIconTile
                name="stack"
                tone="brand"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ overview.inpatient_cases }}</strong>
              <span class="rqa-kpi-card__sub">应质控 {{ overview.should_qc_cases }} 份</span>
              <span
                v-if="yc.has_baseline"
                class="rqa-delta"
              >较前一日 {{ formatAnalyticsDelta(yc.inpatient_cases_delta) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              已完成 {{ overview.completed_cases }}
              <template v-if="!confirmedResultsOnly">
                · 部分 {{ overview.partial_completed_cases }} · 失败 {{ overview.failed_cases }}
              </template>
            </div>
          </article>

          <article class="rqa-kpi-card rqa-kpi-card--info">
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">任务执行覆盖率</span>
              <MqIconTile
                name="fp_qc"
                tone="success"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ formatAnalyticsPercent(overview.qc_coverage_rate) }}</strong>
              <span
                v-if="yc.has_baseline"
                class="rqa-delta"
              >{{ formatAnalyticsDelta(yc.qc_coverage_rate_delta, true) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              完整执行 / 应质控 <b>{{ overview.completed_cases }}/{{ overview.should_qc_cases }}</b>
            </div>
          </article>

          <button
            type="button"
            class="rqa-kpi-card rqa-kpi-card--clickable"
            :class="{ 'rqa-kpi-card--danger': overview.confirmed_issue_cases > 0 }"
            data-testid="rqa-kpi-issue-cases"
            @click="focusDrilldownState('open')"
          >
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">确定问题病历及占比</span>
              <MqIconTile
                name="issue"
                tone="danger"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ overview.confirmed_issue_cases }}</strong>
              <span class="rqa-kpi-card__sub">{{ formatAnalyticsPercent(overview.confirmed_issue_case_rate) }}</span>
              <span
                v-if="yc.has_baseline"
                class="rqa-delta"
                :class="(yc.confirmed_issue_cases_delta ?? 0) > 0 ? 'rqa-delta--up-bad' : (yc.confirmed_issue_cases_delta ?? 0) < 0 ? 'rqa-delta--down-good' : ''"
              >{{ formatAnalyticsDelta(yc.confirmed_issue_cases_delta) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              有问题 / 有效评价
              <b>{{ overview.confirmed_issue_cases }}/{{ overview.effective_evaluated_cases }}</b>
              · 共 {{ overview.confirmed_issue_total }} 项
            </div>
          </button>

          <button
            type="button"
            class="rqa-kpi-card rqa-kpi-card--clickable"
            :class="{ 'rqa-kpi-card--danger': overview.today_new_issues > 0 }"
            data-testid="rqa-kpi-new-issues"
            @click="focusDrilldownState('new')"
          >
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">当日新增问题</span>
              <MqIconTile
                name="running"
                tone="danger"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ overview.today_new_issues }}</strong>
              <span
                v-if="yc.has_baseline"
                class="rqa-delta"
                :class="(yc.today_new_issues_delta ?? 0) > 0 ? 'rqa-delta--up-bad' : (yc.today_new_issues_delta ?? 0) < 0 ? 'rqa-delta--down-good' : ''"
              >{{ formatAnalyticsDelta(yc.today_new_issues_delta) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              跨日持续问题不重复计入新增
            </div>
          </button>

          <button
            type="button"
            class="rqa-kpi-card rqa-kpi-card--clickable"
            :class="{ 'rqa-kpi-card--warning': overview.persisting_issues > 0 }"
            data-testid="rqa-kpi-persisting-issues"
            @click="focusDrilldownState('persisting')"
          >
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">持续未整改问题</span>
              <MqIconTile
                name="data_gap"
                tone="warning"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ overview.persisting_issues }}</strong>
              <span
                v-if="yc.has_baseline"
                class="rqa-delta"
              >{{ formatAnalyticsDelta(yc.persisting_issues_delta) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              锚点日未整改存量 {{ overview.confirmed_issue_total }} 项
            </div>
          </button>

          <button
            type="button"
            class="rqa-kpi-card rqa-kpi-card--clickable"
            :class="{ 'rqa-kpi-card--success': overview.today_rectified_issues > 0 }"
            data-testid="rqa-kpi-rectified-issues"
            @click="focusDrilldownState('rectified')"
          >
            <div class="rqa-kpi-card__top">
              <span class="rqa-kpi-card__label">当日已整改 / 整改率</span>
              <MqIconTile
                name="fp_qc"
                tone="success"
                :size="30"
                :icon-size="16"
              />
            </div>
            <div class="rqa-kpi-card__value-row">
              <strong class="rqa-kpi-card__value">{{ overview.today_rectified_issues }}</strong>
              <span class="rqa-kpi-card__sub">{{ formatAnalyticsPercent(overview.rectification_rate) }}</span>
            </div>
            <div class="rqa-kpi-card__sub">
              可复核分母 {{ overview.reviewable_issues }} 项
              <template v-if="!confirmedResultsOnly">
                · 暂无法复核 {{ overview.unverifiable_issues }} 项
              </template>
            </div>
          </button>
        </section>

        <section
          v-if="!confirmedResultsOnly"
          class="mq-card rqa-range-strip"
          aria-label="规则项判定情况"
          data-testid="rqa-rule-results"
        >
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">合规或确认缺陷的规则项占比</span>
            <strong class="rqa-range-strip__value">{{ formatAnalyticsPercent(overview.rule_decided_rate ?? null) }}</strong>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">（合规＋确认缺陷）/ 已返回七态项</span>
            <span class="rqa-range-strip__value">
              {{ overview.rule_returned_count == null ? '—' : `${overview.rule_decided_count ?? '—'}/${overview.rule_returned_count}` }}
            </span>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">数据不足（项）</span>
            <span class="rqa-range-strip__value">{{ ruleTotals?.S04_data_gap ?? '—' }}</span>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">技术异常（项）</span>
            <span class="rqa-range-strip__value">{{ ruleTotals?.S07_technical_error ?? '—' }}</span>
          </div>
        </section>

        <!-- 区间四维口径条（多日视图下明确区分存量、新增、去重、整改） -->
        <section
          v-if="overview.is_multi_day"
          class="mq-card rqa-range-strip"
          aria-label="区间统计四维口径"
          data-testid="rqa-range-summary-strip"
        >
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">期末日未整改存量（日均 {{ overview.range_summary.avg_daily_open_issues }}）</span>
            <strong class="rqa-range-strip__value">{{ overview.range_summary.daily_stock_open_issues }} 项</strong>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">区间新增问题（按期次不重复计）</span>
            <strong class="rqa-range-strip__value">{{ overview.range_summary.range_new_issues }} 项</strong>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">区间去重确定问题数</span>
            <strong class="rqa-range-strip__value">{{ overview.range_summary.range_dedup_issues }} 项</strong>
          </div>
          <div class="rqa-range-strip__item">
            <span class="rqa-range-strip__label">区间已整改 / 可复核整改率</span>
            <strong class="rqa-range-strip__value">
              {{ overview.range_summary.range_rectified_issues }} 项 · {{ formatAnalyticsPercent(overview.range_summary.range_rectification_rate) }}
            </strong>
          </div>
        </section>

        <!-- 模块 5 & 6：趋势分析 + 整改时长分析 -->
        <div class="rqa-two-col">
          <section
            class="mq-card rqa-panel"
            aria-label="多维趋势分析"
            data-testid="rqa-trends-panel"
          >
            <div class="rqa-panel__head">
              <div>
                <h3 class="rqa-panel__title">
                  趋势分析
                </h3>
                <span class="rqa-panel__hint">
                  {{ activeDepartment ? `当前科室：${displayDept(activeDepartment)}` : scopeName }} · {{ cohortMode === 'trial' ? '试评趋势' : '按每日正式批次趋势' }}
                </span>
              </div>
              <div
                class="mq-segmented mq-segmented--sm"
                role="group"
                aria-label="趋势指标切换"
              >
                <button
                  v-for="m in TREND_METRICS"
                  :key="m.value"
                  type="button"
                  class="mq-segmented__item"
                  :class="{ 'is-active': activeTrendMetric === m.value }"
                  @click="activeTrendMetric = m.value"
                >
                  {{ m.label }}
                </button>
              </div>
            </div>

            <div
              v-if="trendSeries.length > 0"
              class="rqa-chart-wrap"
            >
              <svg
                class="rqa-chart-svg"
                viewBox="0 0 640 220"
                role="img"
                aria-label="运行病历质控趋势折线图"
              >
                <line
                  v-for="y in [26, 74, 122, 170]"
                  :key="y"
                  x1="44"
                  :y1="y"
                  x2="616"
                  :y2="y"
                  class="rqa-chart-grid"
                />
                <text
                  v-for="tick in chartYTicks"
                  :key="tick.y"
                  x="38"
                  :y="tick.y + 4"
                  text-anchor="end"
                  class="rqa-chart-label"
                >
                  {{ tick.label }}
                </text>
                <polyline
                  v-for="line in chartLines"
                  :key="line.key"
                  :points="line.points"
                  :class="line.lineClass"
                />
                <g
                  v-for="pt in chartXLabels"
                  :key="pt.label"
                >
                  <text
                    :x="pt.x"
                    y="198"
                    text-anchor="middle"
                    class="rqa-chart-label"
                  >
                    {{ pt.label }}
                  </text>
                </g>
              </svg>
              <div class="rqa-chart-legend">
                <span
                  v-for="line in chartLines"
                  :key="line.key"
                  class="rqa-legend-item"
                >
                  <i
                    class="rqa-legend-dot"
                    :class="line.dotClass"
                  />
                  {{ line.label }}（最新 {{ line.latestDisplay }}）
                </span>
              </div>
            </div>
            <Empty
              v-else
              :image="Empty.PRESENTED_IMAGE_SIMPLE"
              description="暂无多日趋势数据"
            />
          </section>

          <section
            class="mq-card rqa-panel"
            aria-label="整改时长分析"
            data-testid="rqa-aging-panel"
          >
            <div class="rqa-panel__head">
              <div>
                <h3 class="rqa-panel__title">
                  整改时长分析
                </h3>
                <span class="rqa-panel__hint">
                  按首次发现日期统计当前未整改 {{ dashboard.aging.total_open_issues }} 项（点击直钻）
                </span>
              </div>
              <button
                v-if="activeAgingBucket"
                type="button"
                class="mq-btn"
                @click="selectAgingBucket('')"
              >
                清除时长筛选
              </button>
            </div>

            <div class="rqa-aging-grid">
              <button
                v-for="bucket in dashboard.aging.buckets"
                :key="bucket.bucket"
                type="button"
                class="rqa-aging-card"
                :class="[
                  bucket.bucket === 'over_7d' ? 'rqa-aging-card--over' : bucket.bucket === 'days_4_7' ? 'rqa-aging-card--mid' : '',
                  { 'is-active': activeAgingBucket === bucket.bucket },
                ]"
                :data-testid="`rqa-aging-${bucket.bucket}`"
                @click="selectAgingBucket(bucket.bucket)"
              >
                <div class="rqa-aging-card__head">
                  <span>{{ bucket.label }}</span>
                  <span class="rqa-panel__hint">{{ formatAnalyticsPercent(bucket.ratio) }}</span>
                </div>
                <strong class="rqa-aging-card__count">{{ bucket.issue_count }} 项</strong>
                <span class="rqa-panel__hint">涉及 {{ bucket.patient_count }} 例患者</span>
                <div class="rqa-aging-bar">
                  <div
                    class="rqa-aging-bar__fill"
                    :style="{ width: `${Math.round((bucket.ratio ?? 0) * 100)}%` }"
                  />
                </div>
              </button>
            </div>
          </section>
        </div>

        <!-- 模块 2、3、4：科室统计排名 / 医生个人统计 / 规则及高频问题 TOP10 -->
        <section
          class="mq-card rqa-panel"
          aria-label="多维统计分析明细表"
          data-testid="rqa-dimension-panel"
        >
          <div class="rqa-panel__head">
            <div
              class="mq-segmented mq-segmented--sm"
              role="group"
              aria-label="统计维度切换"
            >
              <button
                v-if="!isDoctorOnly"
                type="button"
                class="mq-segmented__item"
                :class="{ 'is-active': activeDimension === 'departments' }"
                data-testid="rqa-dim-departments"
                @click="activeDimension = 'departments'"
              >
                科室统计及排名 ({{ dashboard.departments.length }})
              </button>
              <button
                type="button"
                class="mq-segmented__item"
                :class="{ 'is-active': activeDimension === 'doctors' }"
                data-testid="rqa-dim-doctors"
                @click="activeDimension = 'doctors'"
              >
                医生个人统计 ({{ dashboard.doctors.length }})
              </button>
              <button
                type="button"
                class="mq-segmented__item"
                :class="{ 'is-active': activeDimension === 'rules' }"
                data-testid="rqa-dim-rules"
                @click="activeDimension = 'rules'"
              >
                规则及高频问题 TOP10 ({{ dashboard.rules.length }})
              </button>
            </div>
            <span class="rqa-panel__hint">
              点击表头可排序，点击任意行直接下钻并保留当前日期与队列条件
            </span>
          </div>

          <!-- 科室排名表 -->
          <div
            v-if="activeDimension === 'departments' && !isDoctorOnly"
            class="rqa-table-wrap"
            data-testid="rqa-departments-table"
          >
            <table class="rqa-table">
              <thead>
                <tr>
                  <th>排名</th>
                  <th>科室</th>
                  <th>
                    <button
                      type="button"
                      class="rqa-sort-btn"
                      :class="{ 'is-active': deptSortKey === 'qc_cases' }"
                      @click="toggleDeptSort('qc_cases')"
                    >
                      质控病历数
                    </button>
                  </th>
                  <th>
                    <button
                      type="button"
                      class="rqa-sort-btn"
                      :class="{ 'is-active': deptSortKey === 'issue_cases' }"
                      @click="toggleDeptSort('issue_cases')"
                    >
                      问题病历数
                    </button>
                  </th>
                  <th>
                    <button
                      type="button"
                      class="rqa-sort-btn"
                      :class="{ 'is-active': deptSortKey === 'issue_rate' }"
                      @click="toggleDeptSort('issue_rate')"
                    >
                      问题率
                    </button>
                  </th>
                  <th>
                    <button
                      type="button"
                      class="rqa-sort-btn"
                      :class="{ 'is-active': deptSortKey === 'confirmed_issue_total' }"
                      @click="toggleDeptSort('confirmed_issue_total')"
                    >
                      问题总数
                    </button>
                  </th>
                  <th>新增</th>
                  <th>持续</th>
                  <th>已整改</th>
                  <th>
                    <button
                      type="button"
                      class="rqa-sort-btn"
                      :class="{ 'is-active': deptSortKey === 'rectification_rate' }"
                      @click="toggleDeptSort('rectification_rate')"
                    >
                      整改率
                    </button>
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in sortedDepartments"
                  :key="row.entity_key"
                  class="is-clickable"
                  :data-testid="`rqa-dept-row-${row.entity_key}`"
                  @click="drillToDepartment(row.entity_key)"
                >
                  <td class="mq-mono">
                    #{{ row.rank }}
                  </td>
                  <td><strong>{{ row.department }}</strong></td>
                  <td>{{ row.qc_cases }}</td>
                  <td>{{ row.issue_cases }}</td>
                  <td>{{ formatAnalyticsPercent(row.issue_rate) }}</td>
                  <td><strong>{{ row.confirmed_issue_total }}</strong></td>
                  <td><span class="rqa-pill rqa-pill--danger">{{ row.new_issues }}</span></td>
                  <td><span class="rqa-pill rqa-pill--warning">{{ row.persisting_issues }}</span></td>
                  <td><span class="rqa-pill rqa-pill--success">{{ row.rectified_issues }}</span></td>
                  <td>
                    {{ formatAnalyticsPercent(row.rectification_rate) }}
                    <span
                      v-if="!confirmedResultsOnly && row.unverifiable_issues > 0"
                      class="rqa-panel__hint"
                    >（暂无法复核 {{ row.unverifiable_issues }}）</span>
                  </td>
                </tr>
                <tr
                  v-if="dashboard.unverified_department"
                  class="is-clickable is-unverified"
                  data-testid="rqa-dept-row-unverified"
                  @click="drillToDepartment(dashboard.unverified_department.entity_key)"
                >
                  <td><span class="rqa-pill rqa-pill--warning">不入排名</span></td>
                  <td><strong>{{ dashboard.unverified_department.department }}</strong></td>
                  <td>{{ dashboard.unverified_department.qc_cases }}</td>
                  <td>{{ dashboard.unverified_department.issue_cases }}</td>
                  <td>{{ formatAnalyticsPercent(dashboard.unverified_department.issue_rate) }}</td>
                  <td>{{ dashboard.unverified_department.confirmed_issue_total }}</td>
                  <td>{{ dashboard.unverified_department.new_issues }}</td>
                  <td>{{ dashboard.unverified_department.persisting_issues }}</td>
                  <td>{{ dashboard.unverified_department.rectified_issues }}</td>
                  <td>{{ formatAnalyticsPercent(dashboard.unverified_department.rectification_rate) }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- 医生个人统计表 -->
          <div
            v-else-if="activeDimension === 'doctors'"
            class="rqa-table-wrap"
            data-testid="rqa-doctors-table"
          >
            <table class="rqa-table">
              <thead>
                <tr>
                  <th>主管医生</th>
                  <th>所属科室</th>
                  <th>管床患者数</th>
                  <th>问题病历数</th>
                  <th>问题率</th>
                  <th>新增 / 持续 / 已整改</th>
                  <th>整改率</th>
                  <th>高频缺陷 TOP3</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in dashboard.doctors"
                  :key="row.entity_key"
                  class="is-clickable"
                  :data-testid="`rqa-doctor-row-${row.entity_key}`"
                  @click="drillToDoctor(row.entity_key)"
                >
                  <td><strong>{{ row.doctor }}</strong></td>
                  <td>{{ (row.departments || []).join('、') || '—' }}</td>
                  <td>{{ row.qc_cases }}</td>
                  <td>{{ row.issue_cases }}</td>
                  <td>{{ formatAnalyticsPercent(row.issue_rate) }}</td>
                  <td>
                    <span class="rqa-pill rqa-pill--danger">新 {{ row.new_issues }}</span>
                    <span
                      class="rqa-pill rqa-pill--warning"
                      style="margin-left: 4px"
                    >持 {{ row.persisting_issues }}</span>
                    <span
                      class="rqa-pill rqa-pill--success"
                      style="margin-left: 4px"
                    >改 {{ row.rectified_issues }}</span>
                  </td>
                  <td>{{ formatAnalyticsPercent(row.rectification_rate) }}</td>
                  <td>
                    <div class="rqa-chip-list">
                      <span
                        v-for="def in row.top_defects"
                        :key="def.rule_id"
                        class="rqa-pill"
                      >
                        {{ def.rule_id }} ({{ def.count }})
                      </span>
                      <span
                        v-if="!row.top_defects.length"
                        class="rqa-panel__hint"
                      >无</span>
                    </div>
                  </td>
                </tr>
                <tr
                  v-if="dashboard.unverified_doctor"
                  class="is-clickable is-unverified"
                  data-testid="rqa-doctor-row-unverified"
                  @click="drillToDoctor(dashboard.unverified_doctor.entity_key)"
                >
                  <td>
                    <strong>{{ dashboard.unverified_doctor.doctor }}</strong>
                    <span
                      class="rqa-pill rqa-pill--warning"
                      style="margin-left: 6px"
                    >不入归责</span>
                  </td>
                  <td>—</td>
                  <td>{{ dashboard.unverified_doctor.qc_cases }}</td>
                  <td>{{ dashboard.unverified_doctor.issue_cases }}</td>
                  <td>{{ formatAnalyticsPercent(dashboard.unverified_doctor.issue_rate) }}</td>
                  <td>
                    新 {{ dashboard.unverified_doctor.new_issues }} / 持 {{ dashboard.unverified_doctor.persisting_issues }} / 改 {{ dashboard.unverified_doctor.rectified_issues }}
                  </td>
                  <td>{{ formatAnalyticsPercent(dashboard.unverified_doctor.rectification_rate) }}</td>
                  <td>—</td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- 规则及高频问题分析表 -->
          <div
            v-else
            class="rqa-table-wrap"
            data-testid="rqa-rules-table"
          >
            <table class="rqa-table">
              <thead>
                <tr>
                  <th>排名</th>
                  <th>规则编号 / 原始质控点</th>
                  <th>文书类型</th>
                  <th>适用且有效评价</th>
                  <th>确定问题(S02)</th>
                  <th>涉及患者</th>
                  <th>问题发生率</th>
                  <th>较上周期</th>
                  <th>涉及科室分布</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="rule in dashboard.rules"
                  :key="rule.rule_id"
                  class="is-clickable"
                  :data-testid="`rqa-rule-row-${rule.rule_id}`"
                  @click="drillToRule(rule.rule_id)"
                >
                  <td>
                    <span
                      class="rqa-pill"
                      :class="rule.is_top10 ? 'rqa-pill--danger' : ''"
                    >
                      {{ rule.is_top10 ? `TOP${rule.rank}` : `#${rule.rank}` }}
                    </span>
                  </td>
                  <td>
                    <div class="mq-mono">
                      {{ rule.rule_id }}
                    </div>
                    <strong>{{ rule.qc_point || rule.rule_name }}</strong>
                  </td>
                  <td>{{ rule.source_document }}</td>
                  <td>{{ rule.applicable_evaluated_count }}</td>
                  <td><strong>{{ rule.confirmed_defect_count }}</strong></td>
                  <td>{{ rule.affected_patient_count }}</td>
                  <td>{{ formatAnalyticsPercent(rule.defect_rate) }}</td>
                  <td>
                    <span
                      class="rqa-delta"
                      :class="(rule.delta_confirmed_defect_count ?? 0) > 0 ? 'rqa-delta--up-bad' : (rule.delta_confirmed_defect_count ?? 0) < 0 ? 'rqa-delta--down-good' : ''"
                    >
                      {{ formatAnalyticsDelta(rule.delta_confirmed_defect_count) }}
                    </span>
                  </td>
                  <td>
                    <div class="rqa-chip-list">
                      <span
                        v-for="d in rule.department_distribution.slice(0, 4)"
                        :key="`${rule.rule_id}-${d.department}`"
                        class="rqa-pill"
                      >
                        {{ d.department }} {{ d.confirmed_defect_count }}
                      </span>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- 逐级下钻患者与具体问题明细 -->
        <RunningQcAnalyticsDrilldownPanel
          :data="drilldownData"
          :loading="drilldownLoading"
          :error="drilldownError"
          :issue-state="drillIssueState"
          :selected-visit-id="selectedPatientVisitId"
          :confirmed-results-only="confirmedResultsOnly"
          @update:issue-state="handleDrillStateChange"
          @select-patient="handleSelectDrillPatient"
          @open-result="handleOpenIssueResult"
          @open-record="handleOpenIssueRecord"
        />
      </template>
    </Spin>
  </section>
</template>

<script setup lang="ts">
import { Alert, Empty, RangePicker, Select, Spin } from 'ant-design-vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import {
  exportRunningQcAnalyticsExcel,
  fetchRunningQcAnalyticsDashboard,
  fetchRunningQcAnalyticsDrilldown,
  formatAnalyticsDelta,
  formatAnalyticsPercent,
  type RunningAgingBucketKey,
  type RunningAnalyticsDashboard,
  type RunningAnalyticsDrilldownIssue,
  type RunningAnalyticsDrilldownPatient,
  type RunningAnalyticsDrilldownResponse,
  type RunningAnalyticsEntityRow,
  type RunningAnalyticsPreset,
  type RunningCohortMode,
} from '@/services/running-qc-analytics-service'
import {
  formatRunningQcTimestamp,
  type RunningRecordActionContext,
  type RunningRecordItem,
} from '@/services/running-qc-service'
import { downloadBlob } from '../../customer-sample-validation/batchExport'
import RunningQcAnalyticsDrilldownPanel from './RunningQcAnalyticsDrilldownPanel.vue'

const props = defineProps<{
  sourceId?: string
  confirmedResultsOnly: boolean
  readonlyDepartmentMode: boolean
  lockedDepartment: string
  isDoctorOnly: boolean
  initialQcDate?: string
  initialCohort?: RunningCohortMode
  refreshToken?: number
}>()

const emit = defineEmits<{
  (e: 'open-result', item: RunningRecordItem, context?: RunningRecordActionContext): void
  (e: 'open-record', item: RunningRecordItem, context?: RunningRecordActionContext): void
}>()

const PRESET_OPTIONS: Array<{ value: RunningAnalyticsPreset; label: string }> = [
  { value: 'latest', label: '最近凌晨' },
  { value: 'date', label: '历史日期' },
  { value: '7d', label: '近7天' },
  { value: '30d', label: '近30天' },
  { value: 'this_month', label: '本月' },
  { value: 'last_month', label: '上月' },
  { value: 'custom', label: '自定义' },
]

const TREND_METRICS = [
  { value: 'issue_rate', label: '问题病历占比' },
  { value: 'new_vs_rectified', label: '新增 vs 已整改' },
  { value: 'persisting', label: '持续未整改' },
  { value: 'rectification_rate', label: '整改率' },
] as const

type TrendMetricKey = (typeof TREND_METRICS)[number]['value']
type DeptSortKey = 'qc_cases' | 'issue_cases' | 'issue_rate' | 'confirmed_issue_total' | 'rectification_rate'

const preset = ref<RunningAnalyticsPreset>(props.initialQcDate ? 'date' : 'latest')
const selectedDate = ref<string>(props.initialQcDate || '')
const customRange = ref<[string, string] | null>(null)
const cohortMode = ref<RunningCohortMode>(props.initialCohort ?? 'formal')
const activeDepartment = ref<string>(props.readonlyDepartmentMode ? props.lockedDepartment : '')
const activeDoctor = ref<string>('')
const activeRuleId = ref<string>('')
const activeAgingBucket = ref<RunningAgingBucketKey | ''>('')
const selectedPatientVisitId = ref<string>('')
const selectedPatientName = ref<string>('')
const drillIssueState = ref<'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all'>('open')

const activeDimension = ref<'departments' | 'doctors' | 'rules'>(
  props.isDoctorOnly ? 'doctors' : 'departments',
)
const activeTrendMetric = ref<TrendMetricKey>('issue_rate')
const deptSortKey = ref<DeptSortKey>('issue_rate')
const deptSortDesc = ref(true)
const showDefinitions = ref(false)

const loading = ref(false)
const loadError = ref('')
const dashboard = ref<RunningAnalyticsDashboard | null>(null)

const drilldownLoading = ref(false)
const drilldownError = ref('')
const drilldownData = ref<RunningAnalyticsDrilldownResponse | null>(null)

const exporting = ref(false)
const exportNotice = ref('')
const exportError = ref(false)

let dashAbort: AbortController | undefined
let drillAbort: AbortController | undefined

const overview = computed(() => dashboard.value!.overview)
// 七态明细不全时汇总表可能含占位零值，只有后端确认分母后才展示。
const ruleTotals = computed(() => overview.value.rule_returned_count == null ? null : overview.value.seven_state_totals)
const yc = computed(() => dashboard.value!.overview.yesterday_comparison)
const trendSeries = computed(() => dashboard.value?.trends.daily_series ?? [])

const availableDateOptions = computed(() =>
  (dashboard.value?.available_dates ?? []).map((d) => ({ value: d, label: d })),
)
const departmentFilterOptions = computed(() =>
  (dashboard.value?.available_departments ?? []).map((d) => ({ value: d, label: d })),
)
const doctorFilterOptions = computed(() =>
  (dashboard.value?.available_doctors ?? []).map((d) => ({ value: d, label: d })),
)

const sortedDepartments = computed<RunningAnalyticsEntityRow[]>(() => {
  const rows = [...(dashboard.value?.departments ?? [])]
  const key = deptSortKey.value
  const dir = deptSortDesc.value ? -1 : 1
  rows.sort((a, b) => {
    const va = a[key] ?? -1
    const vb = b[key] ?? -1
    return (Number(va) - Number(vb)) * dir
  })
  return rows
})

interface DrillCrumb {
  key: string
  label: string
}

const scopeName = computed(() => {
  if (props.isDoctorOnly) return '本人范围'
  if (props.readonlyDepartmentMode) return props.lockedDepartment || '本科室'
  return '全院'
})

const drillCrumbs = computed<DrillCrumb[]>(() => {
  const list: DrillCrumb[] = [{ key: 'root', label: scopeName.value }]
  if (activeDepartment.value && !props.readonlyDepartmentMode && !props.isDoctorOnly) {
    list.push({ key: 'dept', label: `科室：${displayDept(activeDepartment.value)}` })
  }
  if (activeDoctor.value && !props.isDoctorOnly) {
    list.push({ key: 'doctor', label: `医生：${displayDoctor(activeDoctor.value)}` })
  }
  if (activeRuleId.value) {
    list.push({ key: 'rule', label: `规则：${activeRuleId.value}` })
  }
  if (activeAgingBucket.value) {
    const bLabel =
      dashboard.value?.aging.buckets.find((b) => b.bucket === activeAgingBucket.value)?.label ||
      activeAgingBucket.value
    list.push({ key: 'aging', label: `整改时长：${bLabel}` })
  }
  if (selectedPatientVisitId.value) {
    list.push({
      key: 'patient',
      label: `患者：${selectedPatientName.value || selectedPatientVisitId.value}`,
    })
  }
  return list
})

function displayDept(val: string): string {
  return val === '__UNVERIFIED__' ? '未核实科室归属' : val
}

function displayDoctor(val: string): string {
  return val === '__UNVERIFIED__' ? '未核实主管医生' : val
}

function buildCommonQuery() {
  return {
    source_id: props.sourceId || undefined,
    preset: preset.value,
    qc_date: preset.value === 'date' ? selectedDate.value || undefined : undefined,
    start_date: preset.value === 'custom' ? customRange.value?.[0] : undefined,
    end_date: preset.value === 'custom' ? customRange.value?.[1] : undefined,
    cohort_mode: cohortMode.value,
    department:
      props.readonlyDepartmentMode && props.lockedDepartment
        ? props.lockedDepartment
        : activeDepartment.value || undefined,
    doctor: props.isDoctorOnly ? undefined : activeDoctor.value || undefined,
    rule_id: activeRuleId.value || undefined,
  }
}

async function loadDashboard() {
  exportNotice.value = ''
  dashAbort?.abort()
  dashAbort = new AbortController()
  loading.value = true
  loadError.value = ''
  try {
    const res = await fetchRunningQcAnalyticsDashboard(buildCommonQuery(), {
      signal: dashAbort.signal,
    })
    if (res.aborted) return
    if (res.success && res.data) {
      dashboard.value = res.data
      if (preset.value === 'date' && !selectedDate.value && res.data.available_dates.length > 0) {
        selectedDate.value = res.data.available_dates[0]
      }
    } else {
      loadError.value = res.message || '加载运行病历质控统计分析失败'
    }
  } finally {
    loading.value = false
  }
}

async function loadDrilldown() {
  drillAbort?.abort()
  drillAbort = new AbortController()
  drilldownLoading.value = true
  drilldownError.value = ''
  try {
    const res = await fetchRunningQcAnalyticsDrilldown(
      {
        ...buildCommonQuery(),
        issue_state: drillIssueState.value,
        aging_bucket: activeAgingBucket.value || undefined,
        page: 1,
        page_size: 100,
      },
      { signal: drillAbort.signal },
    )
    if (res.aborted) return
    if (res.success && res.data) {
      drilldownData.value = res.data
      if (
        selectedPatientVisitId.value &&
        !res.data.patients.some((p) => p.visit_id === selectedPatientVisitId.value)
      ) {
        selectedPatientVisitId.value = ''
        selectedPatientName.value = ''
      }
    } else {
      drilldownError.value = res.message || '加载下钻明细失败'
    }
  } finally {
    drilldownLoading.value = false
  }
}

function loadAll() {
  void loadDashboard()
  void loadDrilldown()
}

function selectPreset(next: RunningAnalyticsPreset) {
  preset.value = next
  if (next === 'date' && !selectedDate.value && dashboard.value?.available_dates.length) {
    selectedDate.value = dashboard.value.available_dates[0]
  }
  if (next !== 'custom' || customRange.value) {
    loadAll()
  }
}

function handleCustomRangeChange(value: unknown) {
  if (Array.isArray(value) && value.length === 2 && value[0] && value[1]) {
    customRange.value = [String(value[0]), String(value[1])]
    loadAll()
  } else {
    customRange.value = null
  }
}

function switchCohort(mode: RunningCohortMode) {
  if (cohortMode.value === mode) return
  cohortMode.value = mode
  loadAll()
}

function handleDepartmentSelect(val: unknown) {
  if (props.readonlyDepartmentMode) return
  activeDepartment.value = val ? String(val) : ''
  activeDoctor.value = ''
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  loadAll()
}

function handleDoctorSelect(value: unknown) {
  activeDoctor.value = value ? String(value) : ''
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  loadAll()
}

function toggleDeptSort(key: DeptSortKey) {
  if (deptSortKey.value === key) {
    deptSortDesc.value = !deptSortDesc.value
  } else {
    deptSortKey.value = key
    deptSortDesc.value = true
  }
}

function drillToDepartment(deptKey: string) {
  if (props.readonlyDepartmentMode || props.isDoctorOnly) return
  activeDepartment.value = deptKey
  activeDoctor.value = ''
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  activeDimension.value = 'doctors'
  loadAll()
}

function drillToDoctor(docKey: string) {
  if (props.isDoctorOnly) return
  activeDoctor.value = docKey
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  loadAll()
}

function drillToRule(ruleId: string) {
  activeRuleId.value = activeRuleId.value === ruleId ? '' : ruleId
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  loadAll()
}

function selectAgingBucket(bucket: RunningAgingBucketKey | '') {
  activeAgingBucket.value = activeAgingBucket.value === bucket ? '' : bucket
  if (activeAgingBucket.value) {
    drillIssueState.value = 'open'
  }
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  void loadDrilldown()
}

function focusDrilldownState(
  st: 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all',
) {
  drillIssueState.value = st
  if (st !== 'open') {
    activeAgingBucket.value = ''
  }
  void loadDrilldown()
}

function handleDrillStateChange(
  st: 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable' | 'all',
) {
  drillIssueState.value = st
  if (st !== 'open') {
    activeAgingBucket.value = ''
  }
  void loadDrilldown()
}

function handleSelectDrillPatient(patient: RunningAnalyticsDrilldownPatient | null) {
  selectedPatientVisitId.value = patient?.visit_id || ''
  selectedPatientName.value = patient?.patient_name || ''
}

function popDrillStep() {
  if (selectedPatientVisitId.value) {
    selectedPatientVisitId.value = ''
    selectedPatientName.value = ''
    return
  }
  if (activeAgingBucket.value) {
    activeAgingBucket.value = ''
    void loadDrilldown()
    return
  }
  if (activeRuleId.value) {
    activeRuleId.value = ''
    loadAll()
    return
  }
  if (activeDoctor.value && !props.isDoctorOnly) {
    activeDoctor.value = ''
    loadAll()
    return
  }
  if (activeDepartment.value && !props.readonlyDepartmentMode && !props.isDoctorOnly) {
    activeDepartment.value = ''
    activeDimension.value = 'departments'
    loadAll()
  }
}

function resetDrillOnly() {
  selectedPatientVisitId.value = ''
  selectedPatientName.value = ''
  activeAgingBucket.value = ''
  activeRuleId.value = ''
  if (!props.isDoctorOnly) activeDoctor.value = ''
  if (!props.readonlyDepartmentMode && !props.isDoctorOnly) {
    activeDepartment.value = ''
    activeDimension.value = 'departments'
  }
  loadAll()
}

function jumpToCrumb(index: number) {
  const target = drillCrumbs.value[index]
  if (!target) return
  if (target.key === 'root') {
    resetDrillOnly()
    return
  }
  if (target.key === 'dept') {
    activeDoctor.value = ''
    activeRuleId.value = ''
    activeAgingBucket.value = ''
    selectedPatientVisitId.value = ''
    selectedPatientName.value = ''
    loadAll()
    return
  }
  if (target.key === 'doctor') {
    activeRuleId.value = ''
    activeAgingBucket.value = ''
    selectedPatientVisitId.value = ''
    selectedPatientName.value = ''
    loadAll()
    return
  }
  if (target.key === 'rule') {
    activeAgingBucket.value = ''
    selectedPatientVisitId.value = ''
    selectedPatientName.value = ''
    void loadDrilldown()
    return
  }
  if (target.key === 'aging') {
    selectedPatientVisitId.value = ''
    selectedPatientName.value = ''
  }
}

function toRunningRecordItem(issue: RunningAnalyticsDrilldownIssue): RunningRecordItem {
  return {
    record_key: `${issue.institute_id}|${issue.patient_id}|${issue.visit_id}`,
    institute_id: issue.institute_id,
    patient_id: issue.patient_id,
    visit_id: issue.visit_id,
    source_id: props.sourceId || 'independent_cdm',
    qc_date: issue.qc_date,
    bed_no: issue.bed_no,
    bed_reliable: Boolean(issue.bed_no),
    patient_name: issue.patient_name,
    inpat_no: issue.inpat_no,
    department: issue.department_display,
    attending_doctor: issue.doctor_display,
    roster_status: issue.roster_status,
    verified_inpatient: !issue.is_trial,
    is_trial: issue.is_trial,
    qc_status: 'completed',
    current_issue_count: 1,
    new_issue_count: issue.issue_state === 'new' ? 1 : 0,
    persisting_issue_count: issue.issue_state === 'persisting' ? 1 : 0,
    rectified_issue_count: issue.issue_state === 'rectified' ? 1 : 0,
    unverifiable_issue_count: issue.issue_state === 'unverifiable' ? 1 : 0,
    abnormal_count: 0,
    rule_ids_with_issues: [issue.rule_id],
  }
}

function buildIssueActionContext(issue: RunningAnalyticsDrilldownIssue): RunningRecordActionContext {
  const effectiveQcDate = issue.qc_date || dashboard.value?.scope.anchor_date || null
  const latestQcDate = dashboard.value?.available_dates?.[0] || dashboard.value?.scope.anchor_date || null
  const isHistoricalView = Boolean(
    effectiveQcDate && latestQcDate && effectiveQcDate.slice(0, 10) < latestQcDate.slice(0, 10),
  )
  return {
    qcDate: effectiveQcDate,
    latestQcDate,
    isHistoricalView,
    jobId: null,
  }
}

function handleOpenIssueResult(issue: RunningAnalyticsDrilldownIssue) {
  emit('open-result', toRunningRecordItem(issue), buildIssueActionContext(issue))
}

function handleOpenIssueRecord(issue: RunningAnalyticsDrilldownIssue) {
  emit('open-record', toRunningRecordItem(issue), buildIssueActionContext(issue))
}

async function handleExportExcel() {
  if (exporting.value) return
  exporting.value = true
  exportNotice.value = ''
  exportError.value = false
  try {
    const sourceDashboard = dashAbort
    const res = await exportRunningQcAnalyticsExcel(buildCommonQuery())
    if (sourceDashboard !== dashAbort) return
    if (!res.success || !res.data) {
      exportError.value = true
      exportNotice.value = res.message || '导出每日报表失败'
      return
    }
    downloadBlob(res.data, res.filename || '运行病历质控每日报表.xlsx')
    exportNotice.value = `已开始下载 8 工作表报表：${res.filename || '运行病历质控每日报表.xlsx'}`
  } finally {
    exporting.value = false
  }
}

// 简洁纯 SVG 趋势图计算
const chartGeometry = computed(() => {
  const pts = trendSeries.value
  const left = 48
  const right = 612
  const top = 26
  const bottom = 170
  const spanX = Math.max(1, pts.length - 1)
  const xOf = (idx: number) => (pts.length <= 1 ? (left + right) / 2 : left + ((right - left) * idx) / spanX)

  const metric = activeTrendMetric.value
  const isPct = metric === 'issue_rate' || metric === 'rectification_rate'
  let maxVal = isPct ? 1 : 1
  if (!isPct) {
    for (const p of pts) {
      if (metric === 'new_vs_rectified') {
        maxVal = Math.max(maxVal, p.new_issues, p.rectified_issues)
      } else {
        maxVal = Math.max(maxVal, p.persisting_issues, p.confirmed_issue_total)
      }
    }
    maxVal = Math.max(4, Math.ceil(maxVal * 1.15))
  }
  const yOf = (val: number | null) => {
    const clamped = Math.max(0, Math.min(maxVal, Number(val ?? 0)))
    return bottom - ((bottom - top) * clamped) / maxVal
  }
  const buildPolyline = (getter: (p: (typeof pts)[number]) => number | null) =>
    pts.map((p, idx) => `${xOf(idx).toFixed(1)},${yOf(getter(p)).toFixed(1)}`).join(' ')

  const lines: Array<{
    key: string
    label: string
    points: string
    lineClass: string
    dotClass: string
    latestDisplay: string
  }> = []

  const last = pts[pts.length - 1]
  if (metric === 'issue_rate') {
    lines.push({
      key: 'issue_rate',
      label: '问题病历占比',
      points: buildPolyline((p) => p.confirmed_issue_case_rate ?? 0),
      lineClass: 'rqa-chart-line--danger',
      dotClass: 'rqa-legend-dot--danger',
      latestDisplay: formatAnalyticsPercent(last?.confirmed_issue_case_rate),
    })
  } else if (metric === 'rectification_rate') {
    lines.push({
      key: 'rectification_rate',
      label: '可复核整改率',
      points: buildPolyline((p) => p.rectification_rate ?? 0),
      lineClass: 'rqa-chart-line--success',
      dotClass: 'rqa-legend-dot--success',
      latestDisplay: formatAnalyticsPercent(last?.rectification_rate),
    })
  } else if (metric === 'new_vs_rectified') {
    lines.push(
      {
        key: 'new',
        label: '当日新增问题',
        points: buildPolyline((p) => p.new_issues),
        lineClass: 'rqa-chart-line--danger',
        dotClass: 'rqa-legend-dot--danger',
        latestDisplay: `${last?.new_issues ?? 0}项`,
      },
      {
        key: 'rectified',
        label: '当日已整改问题',
        points: buildPolyline((p) => p.rectified_issues),
        lineClass: 'rqa-chart-line--success',
        dotClass: 'rqa-legend-dot--success',
        latestDisplay: `${last?.rectified_issues ?? 0}项`,
      },
    )
  } else {
    lines.push(
      {
        key: 'persisting',
        label: '持续未整改问题',
        points: buildPolyline((p) => p.persisting_issues),
        lineClass: 'rqa-chart-line--warning',
        dotClass: 'rqa-legend-dot--warning',
        latestDisplay: `${last?.persisting_issues ?? 0}项`,
      },
      {
        key: 'total',
        label: '未整改存量总数',
        points: buildPolyline((p) => p.confirmed_issue_total),
        lineClass: 'rqa-chart-line--primary',
        dotClass: 'rqa-legend-dot--brand',
        latestDisplay: `${last?.confirmed_issue_total ?? 0}项`,
      },
    )
  }

  const yTicks = [0, 0.33, 0.67, 1].map((ratio) => {
    const val = maxVal * ratio
    return {
      y: bottom - (bottom - top) * ratio,
      label: isPct ? `${Math.round(val * 100)}%` : String(Math.round(val)),
    }
  })

  const xLabels = pts.map((p, idx) => ({
    x: xOf(idx),
    label: p.qc_date.slice(5),
  }))

  return { lines, yTicks, xLabels }
})

const chartLines = computed(() => chartGeometry.value.lines)
const chartYTicks = computed(() => chartGeometry.value.yTicks)
const chartXLabels = computed(() => chartGeometry.value.xLabels)

watch(
  [() => props.initialQcDate, () => props.initialCohort],
  ([nextDate, nextCohort]) => {
    if (nextDate) {
      cohortMode.value = nextCohort ?? 'formal'
      preset.value = 'date'
      selectedDate.value = nextDate
      loadAll()
    }
  },
)

watch(
  () => [props.sourceId, props.refreshToken],
  () => {
    loadAll()
  },
)

onMounted(() => {
  loadAll()
})

onBeforeUnmount(() => {
  dashAbort?.abort()
  drillAbort?.abort()
})
</script>

<style scoped src="../../styles/running-qc-analytics.css" />
