<template>
  <section
    class="running-qc-workbench"
    aria-label="运行病历质控工作台"
    data-testid="running-qc-workbench-section"
  >
    <!-- V7.1 胶囊控件聚合筛选卡 -->
    <div class="mq-card running-qc-filter-card">
      <div
        class="running-qc-filter-grid"
        aria-label="运行病历筛选条件"
      >
        <div class="running-qc-filter-item running-qc-filter-item--date">
          <span class="running-qc-filter-label">质控日期</span>
          <Select
            v-model:value="filters.qcDate"
            aria-label="质控日期筛选"
            :options="qcDateOptions"
            placeholder="最近有效运行日"
            allow-clear
            @change="applyFilters"
          />
        </div>

        <div class="running-qc-filter-item">
          <span class="running-qc-filter-label">科室</span>
          <Select
            :value="readonlyDepartmentMode && lockedDepartment ? lockedDepartment : filters.department"
            aria-label="运行质控科室筛选"
            :disabled="readonlyDepartmentMode"
            :options="departmentSelectOptions"
            show-search
            allow-clear
            placeholder="全部科室"
            @update:value="(val) => { if (!readonlyDepartmentMode) filters.department = String(val ?? '') }"
            @change="applyFilters"
          />
        </div>

        <div
          v-if="!isDoctorOnly"
          class="running-qc-filter-item running-qc-filter-item--narrow"
        >
          <span class="running-qc-filter-label">主管医生</span>
          <Select
            v-model:value="filters.doctor"
            aria-label="主管医生筛选"
            :options="doctorSelectOptions"
            show-search
            allow-clear
            placeholder="全部医生"
            @change="applyFilters"
          />
        </div>

        <div class="running-qc-filter-item running-qc-filter-item--keyword">
          <span class="running-qc-filter-label">患者检索</span>
          <Input
            v-model:value="filters.keyword"
            aria-label="患者姓名住院号床号检索"
            placeholder="姓名 / 住院号 / 床号"
            allow-clear
            @press-enter="applyFilters"
            @change="handleKeywordInputChange"
          />
        </div>

        <div class="running-qc-filter-item running-qc-filter-item--narrow">
          <span class="running-qc-filter-label">问题状态</span>
          <Select
            v-model:value="filters.issueStatus"
            aria-label="问题状态筛选"
            :options="issueStatusOptions"
            @change="applyFilters"
          />
        </div>

        <div class="running-qc-filter-actions">
          <button
            type="button"
            class="mq-btn"
            data-testid="running-qc-advanced-toggle"
            :aria-expanded="showAdvancedFilters"
            @click="showAdvancedFilters = !showAdvancedFilters"
          >
            {{ showAdvancedFilters ? '收起筛选' : '更多筛选' }}{{ extraFilterCount ? ' (' + extraFilterCount + ')' : '' }}
          </button>
          <button
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="loading"
            data-testid="running-qc-filter-query"
            @click="applyFilters"
          >
            查询
          </button>
          <button
            type="button"
            class="mq-btn"
            :disabled="loading"
            data-testid="running-qc-filter-reset"
            @click="resetFilters"
          >
            重置
          </button>
        </div>
      </div>

      <!-- 低频筛选仅折叠展示，已选条件继续生效。 -->
      <div
        v-if="showAdvancedFilters"
        class="running-qc-advanced-filters"
        data-testid="running-qc-advanced-filters"
      >
        <div class="running-qc-filter-item running-qc-filter-item--rule">
          <span class="running-qc-filter-label">质控规则</span>
          <Select
            v-model:value="filters.ruleId"
            aria-label="质控规则筛选"
            :options="ruleSelectOptions"
            show-search
            allow-clear
            placeholder="全部规则"
            @change="applyFilters"
          />
        </div>

        <div class="running-qc-filter-item running-qc-filter-item--narrow">
          <span class="running-qc-filter-label">在院状态</span>
          <Select
            v-model:value="filters.rosterStatus"
            aria-label="在院状态分层筛选"
            :options="ROSTER_STATUS_FILTER_OPTIONS"
            @change="applyFilters"
          />
        </div>

        <div
          class="running-qc-filter-item"
          style="flex: 0 1 260px"
        >
          <span class="running-qc-filter-label">入院日期范围（可选）</span>
          <RangePicker
            :value="filters.admissionRange || undefined"
            allow-clear
            :allow-empty="[true, true]"
            value-format="YYYY-MM-DD"
            format="YYYY-MM-DD"
            :placeholder="['开始日期', '结束日期']"
            @update:value="handleAdmissionRangeChange"
          />
        </div>

        <div
          class="running-qc-filter-item"
          style="flex: 0 1 200px"
        >
          <span class="running-qc-filter-label">住院天数区间（天）</span>
          <div class="running-qc-los-inputs">
            <InputNumber
              v-model:value="filters.minLosDays"
              class="running-qc-los-input"
              :min="0"
              placeholder="最少"
              aria-label="最少住院天数"
            />
            <span>至</span>
            <InputNumber
              v-model:value="filters.maxLosDays"
              class="running-qc-los-input"
              :min="0"
              placeholder="最多"
              aria-label="最多住院天数"
            />
          </div>
        </div>

        <span class="running-qc-advanced-filters__note">
          留空可查看全部住院天数的病历。
        </span>
      </div>
    </div>

    <!-- 手动复查反馈提示条 -->
    <div
      v-if="recheckBanner.text"
      ref="recheckNotice"
      class="running-qc-banner"
      :class="recheckBanner.tone === 'error' ? 'running-qc-banner--danger' : recheckBanner.tone === 'warning' ? 'running-qc-banner--warning' : 'running-qc-banner--info'"
      :role="recheckBanner.tone === 'error' ? 'alert' : 'status'"
      data-testid="running-qc-recheck-banner"
    >
      <span class="running-qc-banner__badge">手动复查</span>
      <span class="running-qc-banner__body">{{ recheckBanner.text }}</span>
      <button
        class="running-qc-link-btn"
        type="button"
        aria-label="关闭复查提示"
        @click="recheckBanner.text = ''"
      >
        关闭
      </button>
    </div>

    <!-- 高可读性病历结果列表 -->
    <div class="mq-card running-qc-list-card">
      <div class="running-qc-list-head">
        <div class="running-qc-list-head__left">
          <h2 class="running-qc-list-head__title">
            {{ isDoctorOnly ? '我的病历' : readonlyDepartmentMode ? '科室病历' : '病历列表' }}
          </h2>
          <span
            class="running-qc-list-head__count"
            data-testid="running-qc-total-count"
          >
            共 {{ pageData.total }} 份 · 本页 {{ pageData.items.length }} 份
          </span>
          <span
            v-if="selectedKeys.length > 0"
            class="running-qc-selection-pill"
            role="status"
          >
            已选 {{ selectedKeys.length }} 份
            <button
              type="button"
              class="running-qc-link-btn"
              data-testid="running-qc-clear-selection"
              @click="clearSelection"
            >
              清空
            </button>
          </span>
        </div>

        <div class="running-qc-list-head__right">
          <label
            v-if="isDoctorOnly || readonlyDepartmentMode"
            class="running-qc-issues-only"
          >
            <input
              type="checkbox"
              :checked="filters.issueStatus === 'has_issues'"
              data-testid="running-qc-issues-only"
              @change="toggleIssuesOnly"
            >
            只看有问题病历
          </label>
          <button
            type="button"
            class="mq-btn"
            :disabled="loading"
            data-testid="running-qc-filter-refresh"
            @click="refreshRecords"
          >
            刷新
          </button>
          <button
            v-if="!readonlyDepartmentMode"
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="selectedItems.length === 0 || recheckSubmitting"
            data-testid="running-qc-batch-recheck"
            @click="openRecheckModal(selectedItems)"
          >
            批量手动复查{{ selectedItems.length > 0 ? ` (${selectedItems.length})` : '' }}
          </button>
        </div>
      </div>

      <Alert
        v-if="loadError"
        type="error"
        :message="loadError"
        show-icon
      >
        <template #action>
          <Button
            size="small"
            data-testid="running-qc-retry-records"
            @click="refreshRecords"
          >
            重试
          </Button>
        </template>
      </Alert>

      <Spin
        v-else
        :spinning="loading"
        tip="正在加载运行病历质控结果…"
      >
        <div
          v-if="pageData.items.length > 0"
          class="running-qc-table-wrap"
        >
          <table
            class="running-qc-table"
            data-testid="running-qc-records-table"
          >
            <thead>
              <tr>
                <th class="running-qc-col-check">
                  <input
                    type="checkbox"
                    aria-label="全选本页运行病历"
                    :checked="allCurrentSelected"
                    :indeterminate.prop="someCurrentSelected && !allCurrentSelected"
                    @change="toggleSelectAll"
                  >
                </th>
                <th class="running-qc-col-patient">
                  床号 / 患者与在院状态
                </th>
                <th class="running-qc-col-dept">
                  科室 / 医生与住院
                </th>
                <th class="running-qc-col-issues">
                  问题与跨日动态
                </th>
                <th class="running-qc-col-time">
                  最近质控时间
                </th>
                <th class="running-qc-col-actions">
                  操作
                </th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in pageData.items"
                :key="recordKeyOf(row)"
                :data-running-record-key="recordKeyOf(row)"
              >
                <td class="running-qc-col-check">
                  <input
                    type="checkbox"
                    :aria-label="`选择运行病历 ${row.patient_name || row.visit_id}`"
                    :checked="selectedKeySet.has(recordKeyOf(row))"
                    @change="toggleRowSelection(row)"
                  >
                </td>

                <td class="running-qc-col-patient">
                  <div class="running-qc-cell-stack">
                    <div class="running-qc-patient-head">
                      <span
                        class="running-qc-bed-tag"
                        :class="{ 'running-qc-bed-tag--unsynced': !row.bed_reliable || !row.bed_no }"
                        :title="row.bed_reliable && row.bed_no ? `可靠床号 ${row.bed_no}` : '床号暂未同步或未确认'"
                        data-testid="running-qc-bed-cell"
                      >
                        {{ row.bed_reliable && row.bed_no ? `${row.bed_no}床` : '未同步' }}
                      </span>
                      <span class="running-qc-patient-name">{{ row.patient_name || '患者信息待核实' }}</span>
                      <span
                        v-if="row.sex || row.age != null"
                        class="running-qc-patient-demographics"
                      >
                        {{ [row.sex, row.age != null && row.age !== '' ? `${row.age}岁` : ''].filter(Boolean).join(' · ') }}
                      </span>
                    </div>
                    <div class="running-qc-patient-sub">
                      <span class="mq-mono">住院号 {{ row.inpat_no || row.visit_id }}</span>
                      <span
                        class="mq-status"
                        :class="rosterStatusClass(row.roster_status)"
                        data-testid="running-qc-roster-badge"
                      >
                        {{ getRosterStatusPresentation(row.roster_status).label }}
                      </span>
                      <span
                        v-if="row.is_trial"
                        class="running-qc-pill running-qc-pill--info"
                      >
                        试评隔离
                      </span>
                    </div>
                  </div>
                </td>

                <td class="running-qc-col-dept">
                  <div class="running-qc-cell-stack">
                    <span class="running-qc-dept-name">
                      {{ row.department || '未分科室' }}
                      <template v-if="row.attending_doctor">
                        · {{ row.attending_doctor }}
                      </template>
                    </span>
                    <span class="running-qc-dept-sub">
                      入院 {{ formatAdmissionShort(row.admission_date || row.admission_datetime) }}
                      <template v-if="row.los_days != null">
                        · 住院 {{ row.los_days }} 天
                      </template>
                    </span>
                  </div>
                </td>

                <td class="running-qc-col-issues">
                  <div class="running-qc-cell-stack">
                    <div class="running-qc-issue-summary">
                      <span
                        v-if="executionStatusOf(row)"
                        class="running-qc-pill"
                        :class="executionStatusOf(row)!.pillClass"
                        data-testid="running-qc-exec-status"
                      >
                        {{ executionStatusOf(row)!.label }}
                      </span>
                      <span
                        v-if="isMaterialIncomplete(row) && row.qc_status !== 'failed'"
                        class="running-qc-pill running-qc-pill--warning"
                        data-testid="running-qc-material-status"
                      >
                        有资料待核
                      </span>
                      <span
                        v-if="row.current_issue_count > 0"
                        class="running-qc-pill running-qc-pill--danger"
                        data-testid="running-qc-defect-status"
                      >
                        确定问题 {{ row.current_issue_count }}
                      </span>
                      <span
                        v-else-if="isCleanPass(row)"
                        class="running-qc-pill running-qc-pill--success"
                        data-testid="running-qc-defect-status"
                      >
                        无确定问题
                      </span>
                      <span
                        v-else-if="row.qc_status === 'partial_failed'"
                        class="running-qc-pill"
                        data-testid="running-qc-defect-status"
                      >
                        已评项无确定问题
                      </span>
                      <span
                        v-if="row.new_issue_count > 0"
                        class="running-qc-pill running-qc-pill--danger"
                      >
                        新增 {{ row.new_issue_count }}
                      </span>
                      <span
                        v-if="row.persisting_issue_count > 0"
                        class="running-qc-pill running-qc-pill--warning"
                      >
                        持续 {{ row.persisting_issue_count }}
                      </span>
                      <span
                        v-if="row.rectified_issue_count > 0"
                        class="running-qc-pill running-qc-pill--success"
                      >
                        当日已整改 {{ row.rectified_issue_count }}
                      </span>
                      <span
                        v-if="!confirmedResultsOnly && row.unverifiable_issue_count > 0"
                        class="running-qc-pill running-qc-pill--warning"
                      >
                        暂无法复核 {{ row.unverifiable_issue_count }}
                      </span>
                      <span
                        v-if="!confirmedResultsOnly && row.abnormal_count > 0"
                        class="running-qc-pill running-qc-pill--warning"
                      >
                        异常 {{ row.abnormal_count }}
                      </span>
                      <span
                        v-if="validRecheckOf(row)"
                        class="running-qc-pill running-qc-pill--info"
                        :title="
                          validRecheckOf(row)!.rechecked_at
                            ? `有效手动复查于 ${formatRunningQcTimestamp(validRecheckOf(row)!.rechecked_at)}，仅作最新状态参考，不改动当日冻结统计`
                            : '有效手动复查最新状态，不改动当日冻结统计'
                        "
                        data-testid="running-qc-latest-recheck-badge"
                      >
                        {{ validRecheckOf(row)!.status_label }}
                      </span>
                      <span
                        v-if="recheckWarnings(validRecheckOf(row))"
                        class="running-qc-pill running-qc-pill--warning"
                        data-testid="running-qc-recheck-rule-warning"
                      >
                        {{ recheckWarnings(validRecheckOf(row)) }}
                      </span>
                      <span
                        v-if="failedRecheckAttemptOf(row)"
                        class="running-qc-pill"
                        :class="failedRecheckAttemptOf(row)!.pillClass"
                        :title="failedRecheckAttemptOf(row)!.tooltip"
                        data-testid="running-qc-recheck-attempt-failed-badge"
                      >
                        {{ failedRecheckAttemptOf(row)!.label }}
                      </span>
                    </div>
                  </div>
                </td>

                <td class="running-qc-col-time">
                  <div class="running-qc-cell-stack">
                    <span class="running-qc-time-primary">
                      {{ formatRunningQcTimestamp(row.latest_qc_time) }}
                    </span>
                    <span
                      v-if="row.evaluation_cutoff"
                      class="running-qc-time-sub"
                    >
                      截至 {{ formatCutoffShort(row.evaluation_cutoff) }}
                    </span>
                  </div>
                </td>

                <td class="running-qc-col-actions">
                  <div class="running-qc-row-actions">
                    <button
                      type="button"
                      class="running-qc-row-btn running-qc-row-btn--primary"
                      data-testid="running-qc-open-result"
                      @click="emit('open-result', row, buildActionContext(row))"
                    >
                      查看结果
                    </button>
                    <button
                      type="button"
                      class="running-qc-row-btn"
                      data-testid="running-qc-open-record"
                      @click="emit('open-record', row, buildActionContext(row))"
                    >
                      查看病历
                    </button>
                    <button
                      type="button"
                      class="running-qc-row-btn"
                      data-testid="running-qc-open-tracking"
                      @click="openTrackingDrawer(row)"
                    >
                      整改追踪
                    </button>
                    <button
                      v-if="!readonlyDepartmentMode"
                      type="button"
                      class="running-qc-row-btn"
                      data-testid="running-qc-row-recheck"
                      @click="openRecheckModal([row])"
                    >
                      手动复查
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <Empty
          v-else
          :image="Empty.PRESENTED_IMAGE_SIMPLE"
          description="暂无符合当前条件的运行病历质控记录"
        />
      </Spin>

      <footer
        v-if="pageData.total > 0"
        class="running-qc-pagination"
      >
        <Pagination
          :current="pageData.page"
          :page-size="pageData.page_size"
          :total="pageData.total"
          :disabled="loading"
          :show-total="(total: number) => `共 ${total} 份`"
          :page-size-options="WORKSTATION_LIST_PAGE_SIZE_OPTIONS"
          :locale="WORKSTATION_LIST_PAGINATION_LOCALE"
          show-size-changer
          show-quick-jumper
          show-less-items
          size="small"
          @change="handlePageChange"
        />
      </footer>
    </div>

    <!-- 手动复查确认与状态拦截弹窗（统一使用 mq-modal） -->
    <Modal
      v-model:open="recheckModalOpen"
      :closable="!recheckSubmitting"
      :mask-closable="!recheckSubmitting"
      :keyboard="!recheckSubmitting"
      :footer="null"
      :width="560"
      wrap-class-name="mq-modal"
      destroy-on-close
    >
      <div data-testid="running-qc-recheck-modal">
        <div class="running-qc-modal-head">
          <MqIconTile
            :name="recheckEligibility.eligible.length > 0 ? 'running' : 'failed'"
            :tone="recheckEligibility.eligible.length > 0 ? 'brand' : 'danger'"
            :size="42"
            :icon-size="22"
          />
          <div class="running-qc-modal-head__copy">
            <h3 class="running-qc-modal-head__title">
              {{ recheckEligibility.eligible.length > 0 ? '确认发起手动运行质控复查' : '所选病历暂不可发起运行质控' }}
            </h3>
            <p class="running-qc-modal-head__desc">
              逐份沿用原定时任务的规则。无可用记录时使用默认范围。已出院、疑似离院或在院状态冲突的病历将跳过。
            </p>
          </div>
        </div>

        <div class="mq-soft running-qc-modal-summary">
          <div v-if="recheckEligibility.eligible.length > 0">
            可执行手动复查：<strong>{{ recheckEligibility.eligible.length }}</strong> 份在院病历
            <ul
              style="margin: var(--mq-space-2) 0 0; padding-left: 18px; color: var(--mq-ink-2)"
              data-testid="running-qc-recheck-eligible-list"
            >
              <li
                v-for="item in recheckEligibility.eligible"
                :key="recordKeyOf(item)"
              >
                {{ item.patient_name || item.visit_id }}（{{ item.inpat_no || item.visit_id }} ·
                {{ item.department || '未分科室' }} ·
                {{ getRosterStatusPresentation(item.roster_status).label }}）
              </li>
            </ul>
          </div>
          <div
            v-if="recheckEligibility.hasTrialCases && recheckEligibility.eligible.length > 0"
            class="running-qc-banner running-qc-banner--info"
          >
            <span class="running-qc-banner__badge">试评隔离</span>
            <span class="running-qc-banner__body">
              包含推定在院试评病历，复查结果将标记为隔离试评，不计入正式质控评分与科室排名。
            </span>
          </div>
          <div
            v-if="recheckEligibility.blocked.length > 0"
            class="running-qc-banner running-qc-banner--danger"
            data-testid="running-qc-recheck-blocked-notice"
          >
            <span class="running-qc-banner__badge">已自动拦截 {{ recheckEligibility.blocked.length }} 份</span>
            <div class="running-qc-banner__body">
              以下病历不会提交运行质控：
              <ul class="running-qc-blocked-list">
                <li
                  v-for="entry in recheckEligibility.blocked"
                  :key="recordKeyOf(entry.item)"
                >
                  {{ entry.item.patient_name || entry.item.visit_id }}（{{ entry.item.visit_id }} ·
                  {{ getRosterStatusPresentation(entry.item.roster_status).label }}）：{{ entry.reason }}
                </li>
              </ul>
            </div>
          </div>
        </div>

        <div
          v-if="recheckRetry"
          class="running-qc-banner running-qc-banner--warning"
          role="alert"
          data-testid="running-qc-recheck-retry"
        >
          提交结果尚未确认。请在此继续上次提交，系统会核对已保存的结果。若关闭窗口，请先查看任务记录。
        </div>
        <div class="running-qc-modal-footer">
          <button
            type="button"
            class="mq-btn"
            :disabled="recheckSubmitting"
            @click="recheckModalOpen = false"
          >
            取消
          </button>
          <button
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="recheckEligibility.eligible.length === 0 || recheckSubmitting"
            data-testid="running-qc-recheck-confirm"
            @click="confirmManualRecheck"
          >
            {{
              recheckSubmitting
                ? '正在提交复查…'
                : recheckRetry ? '继续上次提交' : `确认复查 ${recheckEligibility.eligible.length} 份`
            }}
          </button>
        </div>
      </div>
    </Modal>

    <!-- 跨日整改追踪抽屉 -->
    <Drawer
      :open="trackingDrawerOpen"
      placement="right"
      width="min(760px, 100vw)"
      destroy-on-close
      @close="closeTrackingDrawer"
    >
      <template #title>
        <div
          v-if="trackingTarget"
          class="running-qc-patient-head"
        >
          <span>跨日整改追踪 · {{ trackingTarget.patient_name || trackingTarget.visit_id }}</span>
          <span class="mq-mono">（{{ trackingTarget.inpat_no || trackingTarget.visit_id }}）</span>
          <span
            class="mq-status"
            :class="rosterStatusClass(trackingData?.roster_status || trackingTarget.roster_status)"
          >
            {{ getRosterStatusPresentation(trackingData?.roster_status || trackingTarget.roster_status).label }}
          </span>
          <span
            v-if="trackingData?.is_trial || trackingTarget.is_trial"
            class="running-qc-pill running-qc-pill--info"
          >
            试评隔离
          </span>
        </div>
      </template>

      <div
        class="running-qc-tracking"
        data-testid="running-qc-tracking-drawer"
      >
        <Alert
          v-if="trackingError"
          type="error"
          :message="trackingError"
          show-icon
        />

        <Spin
          :spinning="trackingLoading"
          tip="正在加载跨日整改追踪…"
        >
          <template v-if="trackingData">
            <div
              v-if="trackingData.snapshot_available === false"
              class="running-qc-banner running-qc-banner--warning"
              role="alert"
              data-testid="running-qc-tracking-snapshot-missing"
            >
              <span class="running-qc-banner__badge">历史快照缺失</span>
              <span class="running-qc-banner__body">
                {{ trackingData.snapshot_notice || '所选质控日缺少该病历的冻结快照，无法回看当日历史状态，未以最新结果替代。' }}
              </span>
            </div>

            <div
              v-if="trackingData.is_historical_view && trackingData.selected_qc_date"
              class="running-qc-banner running-qc-banner--info"
              data-testid="running-qc-tracking-historical-banner"
            >
              <span class="running-qc-banner__badge">历史日回看 · {{ trackingData.selected_qc_date }}</span>
              <span class="running-qc-banner__body">
                以下汇总与主列表仅反映截至 {{ trackingData.selected_qc_date }} 冻结批次状态；
                {{ trackingData.selected_qc_date }} 之后的新增或进展变化已单独列于下方分区，不计入当日。
              </span>
            </div>

            <div
              data-testid="running-qc-tracking-asof-section"
              class="running-qc-cell-stack"
            >
              <h3
                v-if="trackingData.selected_qc_date"
                class="running-qc-list-head__title"
              >
                {{
                  trackingData.is_historical_view
                    ? `截至所选质控日（${trackingData.selected_qc_date}）状态`
                    : `当前质控日（${trackingData.selected_qc_date}）跨日状态`
                }}
              </h3>

              <div class="mq-soft running-qc-tracking__summary">
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">{{ trackingData.is_historical_view ? '当日未闭环' : '当前未闭环' }}</span>
                  <strong class="running-qc-tracking__stat-value">{{ trackingData.summary.current_open }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">当日新增</span>
                  <strong class="running-qc-tracking__stat-value">{{ trackingData.summary.new_count }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">历史持续</span>
                  <strong class="running-qc-tracking__stat-value">{{ trackingData.summary.persisting_count }}</strong>
                </div>
                <div class="running-qc-tracking__stat">
                  <span class="running-qc-tracking__stat-label">已整改</span>
                  <strong class="running-qc-tracking__stat-value">{{ trackingData.summary.rectified_count }}</strong>
                </div>
                <div
                  v-if="!confirmedResultsOnly"
                  class="running-qc-tracking__stat"
                >
                  <span class="running-qc-tracking__stat-label">暂无法复核</span>
                  <strong class="running-qc-tracking__stat-value">{{ trackingData.summary.unverifiable_count }}</strong>
                </div>
              </div>

              <div class="running-qc-banner running-qc-banner--info">
                <span class="running-qc-banner__badge">跨日口径</span>
                <span class="running-qc-banner__body">
                  同一持续存在问题跨日复核仅记首次扣分，绝不跨日重复累计扣分；超时后补写文书会标为已整改并保留历史超时标注。
                </span>
              </div>

              <div
                class="mq-segmented mq-segmented--sm"
                role="group"
                aria-label="按追踪状态筛选"
              >
                <button
                  v-for="tab in trackingTabs"
                  :key="tab.value"
                  type="button"
                  class="mq-segmented__item"
                  :class="{ 'is-active': trackingStatusFilter === tab.value }"
                  @click="trackingStatusFilter = tab.value"
                >
                  {{ tab.label }}
                </button>
              </div>

              <div class="running-qc-tracking__list">
                <article
                  v-for="track in filteredTracks"
                  :key="`${track.track_id || track.rule_id}-${track.issue_object_key || ''}`"
                  class="running-qc-track-card"
                  data-testid="running-qc-track-card"
                >
                  <div class="running-qc-track-card__head">
                    <div class="running-qc-track-card__title">
                      <span class="mq-mono">{{ track.rule_id }}</span>
                      <span>{{ track.rule_name || '运行质控规则' }}</span>
                    </div>
                    <div class="running-qc-issue-summary">
                      <span
                        class="mq-status"
                        :class="trackStatusClass(track.status)"
                      >
                        {{ trackStatusLabel(track.status) }}
                      </span>
                      <span
                        v-if="track.status === 'persisting'"
                        class="running-qc-pill running-qc-pill--warning"
                      >
                        <template v-if="track.consecutive_days > 0">
                          连续检出 {{ track.consecutive_days }} 个质控日 ·
                        </template>
                        不重复扣分
                      </span>
                      <span
                        v-if="
                          track.historical_timeliness_defect &&
                            (track.status === 'rectified' || track.missing_doc_resolved)
                        "
                        class="running-qc-pill running-qc-pill--warning"
                        data-testid="running-qc-historical-timeliness-badge"
                      >
                        曾超时已补写（保留历史超时记录）
                      </span>
                    </div>
                  </div>

                  <p class="running-qc-track-card__summary">
                    {{ track.issue_summary || '请点击列表「查看结果」核对详细依据与原文定位。' }}
                  </p>

                  <div
                    v-if="track.status === 'unverifiable'"
                    class="running-qc-banner running-qc-banner--warning"
                  >
                    <span class="running-qc-banner__body">
                      暂无法复核（未自动视为已整改）：{{ track.unverifiable_reason || formatRunningQcResultStatus(track.latest_result_status) }}
                    </span>
                  </div>

                  <div class="running-qc-track-card__meta">
                    <span v-if="track.source_document">来源文书：{{ track.source_document }}</span>
                    <span>首次发现：{{ formatRunningQcTimestamp(track.first_seen_at) || track.first_seen_date || '—' }}</span>
                    <span>最近复核：{{ formatRunningQcTimestamp(track.last_checked_at) || track.last_checked_date || '—' }}</span>
                    <span v-if="track.rectified_at">整改确认：{{ formatRunningQcTimestamp(track.rectified_at) }}</span>
                  </div>
                </article>

                <Empty
                  v-if="filteredTracks.length === 0"
                  :image="Empty.PRESENTED_IMAGE_SIMPLE"
                  :description="
                    trackingData.snapshot_available === false
                      ? '所选质控日缺少冻结快照，无法展示当日明细'
                      : trackingData.is_historical_view && trackingData.selected_qc_date
                        ? `截至 ${trackingData.selected_qc_date} 冻结批次，当前分类暂无确定问题记录`
                        : '当前分类暂无问题追踪记录'
                  "
                />
              </div>
            </div>

            <div
              v-if="trackingData.is_historical_view && visibleSubsequentTracks.length > 0"
              class="running-qc-cell-stack"
              data-testid="running-qc-tracking-subsequent-section"
            >
              <h3 class="running-qc-list-head__title">
                {{ trackingData.selected_qc_date }} 之后的后续变化（截至 {{ trackingData.latest_qc_date || '最新批次' }}，不计入所选日）
              </h3>
              <div class="running-qc-tracking__list">
                <article
                  v-for="sub in visibleSubsequentTracks"
                  :key="`sub-${sub.track_id || sub.rule_id}-${sub.issue_object_key || ''}`"
                  class="running-qc-track-card"
                  data-testid="running-qc-subsequent-track-card"
                >
                  <div class="running-qc-track-card__head">
                    <div class="running-qc-track-card__title">
                      <span class="mq-mono">{{ sub.rule_id }}</span>
                      <span>{{ sub.rule_name || '运行质控规则' }}</span>
                    </div>
                    <div class="running-qc-issue-summary">
                      <span class="running-qc-pill running-qc-pill--info">
                        {{ sub.change_label || '所选日后变化' }}
                      </span>
                      <span
                        class="mq-status"
                        :class="trackStatusClass(sub.status)"
                      >
                        最新状态：{{ trackStatusLabel(sub.status) }}
                      </span>
                    </div>
                  </div>
                  <p class="running-qc-track-card__summary">
                    {{ sub.issue_summary || '该变化发生在所选质控日之后，仅作后续跟踪参考。' }}
                  </p>
                  <div class="running-qc-track-card__meta">
                    <span v-if="sub.source_document">来源文书：{{ sub.source_document }}</span>
                    <span>首次发现：{{ sub.first_seen_date || formatRunningQcTimestamp(sub.first_seen_at) || '—' }}</span>
                    <span>最新复核：{{ sub.last_checked_date || formatRunningQcTimestamp(sub.last_checked_at) || '—' }}</span>
                    <span v-if="sub.rectified_at">整改确认：{{ formatRunningQcTimestamp(sub.rectified_at) }}</span>
                  </div>
                </article>
              </div>
            </div>

            <div v-if="trackingData.history_runs.length > 0">
              <h3
                class="running-qc-list-head__title"
                style="margin-bottom: var(--mq-space-2)"
              >
                历次运行快照（{{ trackingData.history_runs.length }} 次）
              </h3>
              <div class="running-qc-history-list">
                <div
                  v-for="run in trackingData.history_runs"
                  :key="run.run_id || `${run.qc_date}-${run.evaluation_cutoff || ''}`"
                  class="running-qc-history-row"
                  data-testid="running-qc-history-run"
                >
                  <div>
                    <strong>{{ run.qc_date }}</strong>
                    <span
                      v-if="run.is_selected_date"
                      class="running-qc-pill running-qc-pill--info"
                      style="margin-left: var(--mq-space-2)"
                    >
                      当前所选日
                    </span>
                    <span
                      v-else-if="run.period_relation === 'after'"
                      class="running-qc-pill"
                      style="margin-left: var(--mq-space-2)"
                    >
                      后续批次
                    </span>
                    <span style="margin-left: var(--mq-space-2)">
                      截止 {{ formatRunningQcTimestamp(run.evaluation_cutoff) }}
                    </span>
                    <span
                      v-if="run.trigger_mode"
                      style="margin-left: var(--mq-space-2)"
                    >
                      {{ run.trigger_mode === 'scheduled' ? '凌晨定时' : '手动复查' }}
                    </span>
                  </div>
                  <div class="running-qc-issue-summary">
                    <span class="running-qc-pill">确定问题 {{ run.current_issue_count ?? 0 }}</span>
                    <span class="running-qc-pill running-qc-pill--danger">新增 {{ run.new_issue_count ?? 0 }}</span>
                    <span class="running-qc-pill running-qc-pill--warning">持续 {{ run.persisting_issue_count ?? 0 }}</span>
                    <span class="running-qc-pill running-qc-pill--success">当日已整改 {{ run.rectified_issue_count ?? 0 }}</span>
                    <span
                      v-if="!confirmedResultsOnly && (run.unverifiable_issue_count ?? 0) > 0"
                      class="running-qc-pill running-qc-pill--warning"
                    >
                      暂无法复核 {{ run.unverifiable_issue_count }}
                    </span>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </Spin>
      </div>
    </Drawer>
  </section>
</template>

<script setup lang="ts">
import {
  Alert,
  Button,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Modal,
  Pagination,
  RangePicker,
  Select,
  Spin,
} from 'ant-design-vue'
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { createTraceId } from '@/utils/trace'
import MqIconTile from '@/components/icons/MqIconTile.vue'
import {
  evaluateManualRecheckEligibility,
  fetchRunningQcRecords,
  fetchRunningRecordTracking,
  fetchRunningRulesMatrix,
  formatRunningQcResultStatus,
  formatRunningQcTimestamp,
  getRosterStatusPresentation,
  getRunningExecutionStatusPresentation,
  isRunningRecordCleanPass,
  isRunningRecordMaterialIncomplete,
  resolveRunningRecordKey,
  submitRunningManualJob,
  type RunningIssueTrackItem,
  type RunningQcRecordsPage,
  type RunningQcRecordsQuery,
  type RunningRecordActionContext,
  type RunningRecheckRuleCounts,
  type RunningRecordItem,
  type RunningRecordTrackingResponse,
} from '@/services/running-qc-service'
import { normalizeWorkstationDateRange } from '../../utils/workstationFilterPresentation'
import {
  WORKSTATION_LIST_PAGE_SIZE,
  WORKSTATION_LIST_PAGE_SIZE_OPTIONS,
  WORKSTATION_LIST_PAGINATION_LOCALE,
} from '../../utils/workstationListPagination'

const props = withDefaults(
  defineProps<{
    sourceId?: string
    confirmedResultsOnly?: boolean
    readonlyDepartmentMode?: boolean
    lockedDepartment?: string
    isDoctorOnly?: boolean
    refreshToken?: number
  }>(),
  {
    sourceId: '',
    confirmedResultsOnly: false,
    readonlyDepartmentMode: false,
    lockedDepartment: '',
    isDoctorOnly: false,
    refreshToken: 0,
  },
)

const emit = defineEmits<{
  'open-result': [item: RunningRecordItem, context?: RunningRecordActionContext]
  'open-record': [item: RunningRecordItem, context?: RunningRecordActionContext]
  'filters-changed': [payload: { qc_date?: string; department?: string; doctor?: string }]
  'selection-changed': [items: RunningRecordItem[]]
  'recheck-completed': []
}>()

const ROSTER_STATUS_FILTER_OPTIONS = [
  { value: '', label: '全部状态' },
  { value: 'VERIFIED', label: '权威在院' },
  { value: 'HIGH', label: '推定试评' },
  { value: 'NEW', label: '新入院' },
  { value: 'POSSIBLE', label: '疑似在院' },
  { value: 'LEAVING', label: '疑似离院' },
  { value: 'OUT', label: '已出院' },
  { value: 'CONFLICT', label: '状态冲突' },
]

const issueStatusOptions = computed(() => [
  { value: '', label: '全部状态' },
  { value: 'has_issues', label: '存在确定问题' },
  { value: 'new', label: '当日新增' },
  { value: 'persisting', label: '持续存在' },
  { value: 'rectified', label: '当日已整改' },
  { value: 'incomplete', label: '未完成/部分完成' },
  { value: 'material_gap', label: '有资料待核' },
  ...(!props.confirmedResultsOnly ? [{ value: 'unverifiable', label: '暂无法复核' }] : []),
  { value: 'clean', label: '无确定问题（完整执行）' },
])

const filters = reactive<{
  qcDate: string | undefined
  department: string | undefined
  doctor: string | undefined
  keyword: string
  issueStatus: string
  ruleId: string | undefined
  rosterStatus: string
  admissionRange: [string, string] | null
  minLosDays: number | null
  maxLosDays: number | null
}>({
  qcDate: undefined,
  department: undefined,
  doctor: undefined,
  keyword: '',
  issueStatus: '',
  ruleId: undefined,
  rosterStatus: '',
  admissionRange: null,
  minLosDays: null,
  maxLosDays: null,
})

const showAdvancedFilters = ref(false)
const extraFilterCount = computed(() => [
  filters.ruleId,
  filters.rosterStatus,
  filters.admissionRange?.some(Boolean),
  filters.minLosDays != null || filters.maxLosDays != null,
].filter(Boolean).length)
const loading = ref(false)
const loadError = ref('')
const currentPage = ref(1)
const pageSize = ref(WORKSTATION_LIST_PAGE_SIZE)
const pageData = ref<RunningQcRecordsPage>({
  items: [],
  total: 0,
  page: 1,
  page_size: WORKSTATION_LIST_PAGE_SIZE,
  qc_date: null,
  evaluation_cutoff: null,
  data_cutoff_time: null,
  available_dates: [],
  departments: [],
  doctors: [],
})

const ruleCatalogOptions = ref<Array<{ value: string; label: string }>>([])
const selectedKeys = ref<string[]>([])
const selectedByKey = ref<Record<string, RunningRecordItem>>({})
let recordsAbortController: AbortController | undefined
let recordsSequence = 0

const selectedKeySet = computed(() => new Set(selectedKeys.value))
const selectedItems = computed(() =>
  selectedKeys.value
    .map((key) => selectedByKey.value[key])
    .filter((item): item is RunningRecordItem => Boolean(item)),
)

const allCurrentSelected = computed(
  () =>
    pageData.value.items.length > 0 &&
    pageData.value.items.every((item) => selectedKeySet.value.has(recordKeyOf(item))),
)
const someCurrentSelected = computed(() =>
  pageData.value.items.some((item) => selectedKeySet.value.has(recordKeyOf(item))),
)

const qcDateOptions = computed(() =>
  pageData.value.available_dates.map((date) => ({ value: date, label: date })),
)
const departmentSelectOptions = computed(() =>
  pageData.value.departments.map((dept) => ({ value: dept, label: dept })),
)
const doctorSelectOptions = computed(() =>
  pageData.value.doctors.map((doctor) => ({ value: doctor, label: doctor })),
)
const ruleSelectOptions = computed(() => {
  if (ruleCatalogOptions.value.length > 0) return ruleCatalogOptions.value
  const seen = new Set<string>()
  for (const row of pageData.value.items) {
    for (const ruleId of row.rule_ids_with_issues || []) {
      if (ruleId) seen.add(ruleId)
    }
  }
  return [...seen].sort().map((ruleId) => ({ value: ruleId, label: ruleId }))
})

function recordKeyOf(row: RunningRecordItem): string {
  return resolveRunningRecordKey(row)
}

function buildActionContext(row: RunningRecordItem): RunningRecordActionContext {
  const effectiveQcDate = filters.qcDate || pageData.value.qc_date || row.qc_date || null
  const latestQcDate =
    pageData.value.latest_qc_date ||
    pageData.value.available_dates[0] ||
    pageData.value.qc_date ||
    null
  const isHistoricalView = Boolean(
    pageData.value.is_historical_view ||
      (effectiveQcDate && latestQcDate && effectiveQcDate.slice(0, 10) < latestQcDate.slice(0, 10)),
  )
  return {
    qcDate: effectiveQcDate,
    latestQcDate,
    isHistoricalView,
    // 历史日回看由服务端按权威 qc_date 定位冻结批次，绝不盲传可能错配的 latest_job_id
    jobId: isHistoricalView ? null : row.latest_job_id || null,
  }
}

function validRecheckOf(row: RunningRecordItem) {
  const valid = row.latest_valid_recheck
  if (valid && valid.has_update !== false) {
    const st = String(valid.status || 'completed').trim().toLowerCase()
    if (st === 'completed') return valid
  }
  const compat = row.latest_recheck_status
  if (compat?.has_update === true) {
    const st = String(compat.status || 'completed').trim().toLowerCase()
    if (st !== 'failed' && st !== 'error') return compat
  }
  return null
}

function recheckWarnings(counts: RunningRecheckRuleCounts | null, includeGaps = false) {
  if (!counts) return ''
  const warnings: string[] = []
  if (!props.confirmedResultsOnly) {
    if ((counts.technical_error_rule_count ?? 0) > 0) warnings.push(`技术异常 ${counts.technical_error_rule_count} 项`)
    if (includeGaps && (counts.data_gap_rule_count ?? 0) > 0) warnings.push(`数据不足 ${counts.data_gap_rule_count} 项`)
  }
  if ((counts.uncovered_rule_count ?? 0) > 0) warnings.push(`未复查 ${counts.uncovered_rule_count} 项`)
  return warnings.join('、')
}

function failedRecheckAttemptOf(
  row: RunningRecordItem,
): { label: string; pillClass: string; tooltip: string } | null {
  const attempt = row.latest_recheck_attempt
  if (attempt) {
    const st = String(attempt.status || '').trim().toLowerCase()
    if (st === 'failed' || st === 'error' || st === 'partial_failed') {
      const rawLabel = String(attempt.status_label || '').trim()
      const label =
        st === 'partial_failed'
          ? rawLabel && rawLabel.includes('失败')
            ? rawLabel
            : '最近手动复查部分失败'
          : rawLabel && rawLabel.includes('失败')
            ? rawLabel
            : '最近手动复查失败'
      const timeText = attempt.attempted_at
        ? `尝试于 ${formatRunningQcTimestamp(attempt.attempted_at)}`
        : '最近一次手动复查未完成'
      const reasonText =
        !props.confirmedResultsOnly && attempt.error_reason ? `：${attempt.error_reason}` : ''
      return {
        label,
        pillClass: st === 'partial_failed' ? 'running-qc-pill--warning' : 'running-qc-pill--danger',
        tooltip: `${timeText}${reasonText}（未计入已完成复查，不覆盖前次有效结果）`,
      }
    }
  }
  const compat = row.latest_recheck_status
  if (compat && !compat.has_update) {
    const st = String(compat.status || '').trim().toLowerCase()
    if (st === 'failed' || st === 'error' || st === 'partial_failed') {
      const rawLabel = String(compat.status_label || '').trim()
      const label = rawLabel && rawLabel.includes('失败') ? rawLabel : '最近手动复查失败'
      const timeText = compat.attempted_at
        ? `尝试于 ${formatRunningQcTimestamp(compat.attempted_at)}`
        : '最近一次手动复查未完成'
      return {
        label,
        pillClass: st === 'partial_failed' ? 'running-qc-pill--warning' : 'running-qc-pill--danger',
        tooltip: `${timeText}（未计入已完成复查，不覆盖前次有效结果）`,
      }
    }
  }
  return null
}

function executionStatusOf(row: RunningRecordItem) {
  return getRunningExecutionStatusPresentation(row)
}

function isMaterialIncomplete(row: RunningRecordItem): boolean {
  return isRunningRecordMaterialIncomplete(row)
}

function isCleanPass(row: RunningRecordItem): boolean {
  return isRunningRecordCleanPass(row)
}

function rosterStatusClass(status?: string | null): string {
  const tone = getRosterStatusPresentation(status).tone
  if (tone === 'neutral') return ''
  return `mq-status--${tone}`
}

function formatAdmissionShort(value?: string | null): string {
  const text = String(value || '').trim()
  if (!text) return '—'
  const match = text.match(/^(\d{4}-\d{2}-\d{2})/u)
  return match ? match[1] : text.slice(0, 10)
}

function formatCutoffShort(value?: string | null): string {
  const formatted = formatRunningQcTimestamp(value)
  return formatted === '—' ? '' : formatted.slice(5)
}

function buildQueryParams(page = currentPage.value, nextSize = pageSize.value): RunningQcRecordsQuery {
  const [admissionStart, admissionEnd] = filters.admissionRange || []
  const dept =
    props.readonlyDepartmentMode && props.lockedDepartment
      ? props.lockedDepartment
      : filters.department
  return {
    source_id: props.sourceId || undefined,
    qc_date: filters.qcDate || undefined,
    department: dept || undefined,
    doctor: props.isDoctorOnly ? undefined : filters.doctor || undefined,
    keyword: filters.keyword.trim() || undefined,
    issue_status: filters.issueStatus || undefined,
    rule_id: filters.ruleId || undefined,
    roster_status: filters.rosterStatus || undefined,
    admission_start: admissionStart || undefined,
    admission_end: admissionEnd || undefined,
    min_los_days:
      typeof filters.minLosDays === 'number' && Number.isFinite(filters.minLosDays)
        ? filters.minLosDays
        : undefined,
    max_los_days:
      typeof filters.maxLosDays === 'number' && Number.isFinite(filters.maxLosDays)
        ? filters.maxLosDays
        : undefined,
    page,
    page_size: nextSize,
  }
}

async function loadRecords(page = 1, nextSize = pageSize.value) {
  const seq = ++recordsSequence
  recordsAbortController?.abort()
  const controller = new AbortController()
  recordsAbortController = controller
  loading.value = true
  loadError.value = ''
  try {
    const res = await fetchRunningQcRecords(buildQueryParams(page, nextSize), {
      signal: controller.signal,
    })
    if (seq !== recordsSequence || res.aborted) return
    if (!res.success || !res.data) {
      loadError.value = res.message || '加载运行病历质控列表失败'
      return
    }
    pageData.value = res.data
    currentPage.value = res.data.page || page
    pageSize.value = res.data.page_size || nextSize
    if (!filters.qcDate && res.data.qc_date) {
      filters.qcDate = res.data.qc_date
    }
    pruneStaleSelections()
  } finally {
    if (seq === recordsSequence) {
      loading.value = false
    }
  }
}

async function loadRuleCatalog() {
  const res = await fetchRunningRulesMatrix()
  if (!res.success || !res.data?.items) return
  ruleCatalogOptions.value = res.data.items
    .filter((item) => item.running_status !== 'terminal_only' && item.group !== 'E')
    .map((item) => ({
      value: item.rule_id,
      label: `${item.rule_id} ${item.rule_name || item.qc_point || ''}`.trim(),
    }))
}

function emitFilterScope() {
  emit('filters-changed', {
    qc_date: filters.qcDate || undefined,
    department:
      props.readonlyDepartmentMode && props.lockedDepartment
        ? props.lockedDepartment
        : filters.department || undefined,
    doctor: props.isDoctorOnly ? undefined : filters.doctor || undefined,
  })
}

function applyFilters() {
  recheckBanner.text = ''
  clearSelection()
  currentPage.value = 1
  emitFilterScope()
  void loadRecords(1, pageSize.value)
}

function toggleIssuesOnly() {
  filters.issueStatus = filters.issueStatus === 'has_issues' ? '' : 'has_issues'
  applyFilters()
}

function handleKeywordInputChange(event: Event) {
  if (event.type === 'click' && filters.keyword === '') {
    applyFilters()
  }
}

function handleAdmissionRangeChange(value: unknown) {
  filters.admissionRange = normalizeWorkstationDateRange(value)
}

function resetFilters() {
  filters.qcDate = undefined
  filters.department = props.readonlyDepartmentMode ? props.lockedDepartment : undefined
  filters.doctor = undefined
  filters.keyword = ''
  filters.issueStatus = ''
  filters.ruleId = undefined
  filters.rosterStatus = ''
  filters.admissionRange = null
  filters.minLosDays = null
  filters.maxLosDays = null
  applyFilters()
}

function refreshRecords() {
  void loadRecords(currentPage.value, pageSize.value)
}

function handlePageChange(page: number, nextSize?: number) {
  const resolvedSize =
    typeof nextSize === 'number' && nextSize > 0 ? nextSize : pageSize.value
  const sizeChanged = resolvedSize !== pageSize.value
  clearSelection()
  pageSize.value = resolvedSize
  currentPage.value = sizeChanged ? 1 : page
  void loadRecords(currentPage.value, resolvedSize)
}

function pruneStaleSelections() {
  if (selectedKeys.value.length === 0) return
  const currentByKey = new Map(pageData.value.items.map((item) => [recordKeyOf(item), item]))
  const nextKeys = selectedKeys.value.filter((key) => currentByKey.has(key))
  const nextMap: Record<string, RunningRecordItem> = {}
  for (const key of nextKeys) {
    const item = currentByKey.get(key)
    if (item) nextMap[key] = item
  }
  selectedKeys.value = nextKeys
  selectedByKey.value = nextMap
  emit('selection-changed', selectedItems.value)
}

function toggleRowSelection(row: RunningRecordItem) {
  const key = recordKeyOf(row)
  if (!key) return
  const nextKeys = selectedKeySet.value.has(key)
    ? selectedKeys.value.filter((item) => item !== key)
    : [...selectedKeys.value, key]
  const nextMap = { ...selectedByKey.value }
  if (selectedKeySet.value.has(key)) {
    delete nextMap[key]
  } else {
    nextMap[key] = row
  }
  selectedKeys.value = nextKeys
  selectedByKey.value = nextMap
  emit('selection-changed', selectedItems.value)
}

function toggleSelectAll() {
  if (allCurrentSelected.value) {
    clearSelection()
    return
  }
  const nextKeys: string[] = []
  const nextMap: Record<string, RunningRecordItem> = {}
  for (const item of pageData.value.items) {
    const key = recordKeyOf(item)
    if (!key) continue
    nextKeys.push(key)
    nextMap[key] = item
  }
  selectedKeys.value = nextKeys
  selectedByKey.value = nextMap
  emit('selection-changed', selectedItems.value)
}

function clearSelection() {
  selectedKeys.value = []
  selectedByKey.value = {}
  emit('selection-changed', [])
}

/* ---------- 手动单份/批量复查 ---------- */
const recheckModalOpen = ref(false)
const recheckSubmitting = ref(false)
const recheckRetry = ref(false)
let recheckRequestId = ''
let submittedDay = ''
const hospitalDay = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai' })
const recheckTargetItems = ref<RunningRecordItem[]>([])
const recheckNotice = ref<HTMLElement | null>(null)
const recheckBanner = reactive<{ tone: 'info' | 'warning' | 'error'; text: string }>({
  tone: 'info',
  text: '',
})

watch(() => recheckBanner.text, (text) => {
  if (text) recheckNotice.value?.scrollIntoView?.({ block: 'nearest' })
}, { flush: 'post' })

const recheckEligibility = computed(() =>
  evaluateManualRecheckEligibility(recheckTargetItems.value),
)

function openRecheckModal(items: RunningRecordItem[]) {
  if (props.readonlyDepartmentMode || items.length === 0) return
  recheckBanner.text = ''
  recheckRetry.value = false
  recheckRequestId = createTraceId('running_recheck')
  recheckTargetItems.value = items.slice()
  recheckModalOpen.value = true
}

function openSelectedRecheckModal() {
  if (selectedItems.value.length === 0) return
  openRecheckModal(selectedItems.value)
}

defineExpose({
  openSelectedRecheckModal,
  clearSelection,
})

async function confirmManualRecheck() {
  const { eligible, blocked } = recheckEligibility.value
  if (eligible.length === 0 || recheckSubmitting.value) return
  // 服务端按业务日识别重复提交，跨日须先核对原任务。
  const today = hospitalDay.format(new Date())
  if (recheckRetry.value && submittedDay !== today) {
    recheckModalOpen.value = false
    recheckBanner.tone = 'warning'
    recheckBanner.text = '已跨日，请先查看上次任务记录，再决定是否重新复查。'
    return
  }
  const requestId = recheckRequestId
  submittedDay = today
  recheckSubmitting.value = true
  try {
    const res = await submitRunningManualJob({
      request_id: requestId,
      source_id: props.sourceId || undefined,
      record_refs: eligible.map((item) => ({
        institute_id: item.institute_id,
        patient_id: item.patient_id,
        visit_id: item.visit_id,
      })),
    })
    if (requestId !== recheckRequestId) return
    if (!res.success && res.status === 503) {
      recheckRetry.value = true
      return
    }
    recheckModalOpen.value = false
    if (!res.success || !res.data) {
      recheckBanner.tone = 'error'
      recheckBanner.text = res.message || '发起手动复查失败，请稍后重试。'
      return
    }
    // 旧接口在执行失败时也会返回“执行完成”，展示仅使用结构化回执。
    const { accepted_count: accepted, completed_count: completed } = res.data
    const rejected = blocked.length + (res.data.rejected_count ?? res.data.rejected?.length ?? 0)
    const status = res.data.status
    const progress = completed != null && accepted != null ? `，完成 ${completed}/${accepted} 份` : ''
    if (status === 'rejected' || accepted === 0) {
      recheckBanner.tone = 'error'
      recheckBanner.text = '未受理，请核对所选病历。'
    } else if (status === 'failed' || (accepted != null && completed === 0)) {
      recheckBanner.tone = 'error'
      recheckBanner.text = `执行失败${progress}，请查看任务记录后重试。`
    } else if (status === 'partial_failed' || (accepted != null && completed != null && completed < accepted)) {
      recheckBanner.tone = 'warning'
      recheckBanner.text = `部分完成${progress}，请在任务记录中核对未完成病历。`
    } else if (status === 'completed' && completed != null && completed === accepted) {
      recheckBanner.tone = rejected ? 'warning' : 'info'
      recheckBanner.text = `已完成 ${completed}/${accepted} 份。`
    } else {
      recheckBanner.tone = 'warning'
      recheckBanner.text = '尚未确认复查结果，请查看任务记录。'
    }
    if (completed != null && completed > 0) {
      const count = res.data.evaluated_rule_count
      const single = res.data.results?.length === 1 ? res.data.results[0] : undefined
      const warnings = recheckWarnings(res.data, true)
      if (count != null) {
        const scope = single?.rule_scope_source === 'default' ? '按默认范围' : ''
        const original = single?.original_rule_count
        const basis = original == null ? scope : `原定时任务 ${original} 项，`
        recheckBanner.text += ` ${basis}共复查 ${count} 项。`
      }
      if (warnings) {
        if (recheckBanner.tone === 'info') recheckBanner.tone = 'warning'
        recheckBanner.text += ` ${warnings}。`
        if (!props.confirmedResultsOnly && (single?.technical_error_rule_count ?? res.data.technical_error_rule_count ?? 0) > 0 && single?.technical_error_labels?.length) {
          const labels = single.technical_error_labels
          recheckBanner.text += ` 异常规则为${labels.slice(0, 2).join('、')}${labels.length > 2 ? '等' : ''}，可点击该行「手动复查」重试。`
        }
      }
      recheckBanner.text += ' 当日冻结统计保持不变。'
    }
    if (rejected > 0) recheckBanner.text += ` 未受理 ${rejected} 份。`
    clearSelection()
    emit('recheck-completed')
    void loadRecords(currentPage.value, pageSize.value)
  } finally {
    recheckSubmitting.value = false
  }
}

/* ---------- 跨日整改追踪抽屉 ---------- */
const trackingDrawerOpen = ref(false)
const trackingLoading = ref(false)
const trackingError = ref('')
const trackingTarget = ref<RunningRecordItem | null>(null)
const trackingData = ref<RunningRecordTrackingResponse | null>(null)
const trackingStatusFilter = ref<'all' | 'new' | 'persisting' | 'rectified' | 'unverifiable'>('all')
let trackingAbortController: AbortController | undefined

const trackingTabs = computed(() => [
  { value: 'all' as const, label: '全部' },
  { value: 'new' as const, label: '当日新增' },
  { value: 'persisting' as const, label: '历史持续' },
  { value: 'rectified' as const, label: '已整改' },
  ...(!props.confirmedResultsOnly ? [{ value: 'unverifiable' as const, label: '暂无法复核' }] : []),
])

const filteredTracks = computed<RunningIssueTrackItem[]>(() => {
  const tracks = trackingData.value?.tracks ?? []
  const visible = props.confirmedResultsOnly
    ? tracks.filter((item) => item.status !== 'unverifiable')
    : tracks
  if (trackingStatusFilter.value === 'all') return visible
  return visible.filter((item) => item.status === trackingStatusFilter.value)
})

const visibleSubsequentTracks = computed<RunningIssueTrackItem[]>(() => {
  const items = trackingData.value?.subsequent_tracks ?? []
  return props.confirmedResultsOnly
    ? items.filter((item) => item.status !== 'unverifiable')
    : items
})

function trackStatusLabel(status: string): string {
  switch (status) {
    case 'new':
      return '当日新增'
    case 'persisting':
      return '历史持续'
    case 'rectified':
      return '已整改'
    case 'unverifiable':
      return '暂无法复核'
    default:
      return status || '待确认'
  }
}

function trackStatusClass(status: string): string {
  switch (status) {
    case 'new':
      return 'mq-status--danger'
    case 'persisting':
      return 'mq-status--warning'
    case 'rectified':
      return 'mq-status--success'
    case 'unverifiable':
      return 'mq-status--warning'
    default:
      return ''
  }
}

async function openTrackingDrawer(row: RunningRecordItem) {
  trackingAbortController?.abort()
  const controller = new AbortController()
  trackingAbortController = controller
  trackingTarget.value = row
  trackingData.value = null
  trackingError.value = ''
  trackingStatusFilter.value = 'all'
  trackingDrawerOpen.value = true
  trackingLoading.value = true
  try {
    const res = await fetchRunningRecordTracking(
      {
        visit_id: row.visit_id,
        institute_id: row.institute_id,
        patient_id: row.patient_id,
        source_id: row.source_id || props.sourceId || undefined,
        qc_date: filters.qcDate || pageData.value.qc_date || undefined,
      },
      { signal: controller.signal },
    )
    if (res.aborted) return
    if (!res.success || !res.data) {
      trackingError.value = res.message || '读取跨日整改追踪失败'
      return
    }
    trackingData.value = res.data
  } finally {
    if (trackingAbortController === controller) {
      trackingLoading.value = false
    }
  }
}

function closeTrackingDrawer() {
  trackingAbortController?.abort()
  trackingDrawerOpen.value = false
}

watch(
  () => [props.sourceId, props.refreshToken] as const,
  ([sourceId], previous) => {
    if (sourceId !== previous?.[0]) {
      recheckRequestId = ''
      recheckModalOpen.value = false
      recheckTargetItems.value = []
      recheckBanner.text = ''
    }
    clearSelection()
    void loadRecords(1, pageSize.value)
  },
  { immediate: true },
)

void loadRuleCatalog()

onBeforeUnmount(() => {
  clearSelection()
  recordsAbortController?.abort()
  trackingAbortController?.abort()
})
</script>

<style scoped src="../../styles/running-qc-workbench.css"></style>
