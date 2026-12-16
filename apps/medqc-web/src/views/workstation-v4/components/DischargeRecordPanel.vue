<template>
  <section
    class="discharge"
    aria-label="出院记录起草"
    @copy="guardCopy"
    @cut="guardCopy"
  >
    <header class="toolbar">
      <strong>标准出院记录</strong>
      <span
        v-if="draft"
        class="mq-status mq-status--info"
      >
        {{ draft.mode === 'replay' ? '已出院回放' : '在院拟出院' }}
      </span>
      <span v-if="draft">
        {{ draft.method }}
        <template v-if="draft.generation"> · {{ (draft.generation.elapsed_ms / 1000).toFixed(1) }} 秒</template>
      </span>
      <span class="spacer" />
      <Button
        v-if="draft"
        :disabled="busy"
        :loading="regenerating"
        @click="confirmReset = true"
      >
        重新生成
      </Button>
      <template v-if="output">
        <Button @click="copyText">
          复制纯文本
        </Button>
        <Button @click="downloadReviewed(output, 'docx')">
          Word
        </Button>
        <Button @click="downloadReviewed(output, 'pdf')">
          PDF
        </Button>
      </template>
    </header>
    <div class="notice">
      AI 辅助生成，仅供参考，须经主管医师审核确认。仅在本次病历窗口保留，关闭后清空。
    </div>
    <Alert
      v-if="error"
      type="error"
      :message="error"
      show-icon
    />
    <div
      v-if="!draft"
      class="empty"
    >
      <Spin v-if="busy" />
      <strong>{{ busy ? '正在核对登记、文书和出院处方…' : '从本次住院材料起草' }}</strong>
      <p>自动识别在院与已出院场景，排除原出院记录。死亡及特殊模板请另行书写。</p>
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
      <Button
        v-if="!busy"
        type="primary"
        @click="generate"
      >
        {{ error ? '重试' : '生成草稿' }}
      </Button>
    </div>
    <div
      v-else
      class="workspace"
    >
      <main
        ref="paper"
        class="paper mq-card"
      >
        <div class="dates">
          <span>{{ draft.department || '科室未提供' }}</span>
          <span>入院 {{ draft.admission || '未取得' }}</span>
          <span>出院 {{ draft.discharge || '尚未登记' }} {{ draft.discharge_source }}</span>
        </div>
        <section
          v-for="field in draft.fields"
          :key="field.key"
          class="field"
          :data-section="field.key"
          :class="{ active: current?.key === field.key }"
          @focusin="current = field"
        >
          <div class="field-head">
            <strong>{{ field.title }}</strong>
            <span
              v-if="field.key === 'medication' && !field.locked"
              class="changed"
            >{{ medicationLabel }}</span>
            <span
              v-else-if="values[field.key] !== field.text"
              class="changed"
            >人工编辑</span>
            <span
              v-else-if="field.key === 'advice' && adviceAllBlocked"
              class="mq-status mq-status--warning"
              data-testid="advice-blocked-badge"
            >{{ adviceBlocked ? '已拦截自动生成 · 需补录' : '模型医嘱已全部拦截 · 请对照补录' }}</span>
            <span
              v-else-if="field.ai_written"
              class="mq-status mq-status--info"
            >AI 改写 · 请核对原句</span>
            <span
              v-else-if="!field.text"
              class="changed"
            >{{ field.key === 'discharge_dx' && draft.mode === 'inpatient' ? '待医生核定' : '需补录' }}</span>
            <button
              class="source"
              type="button"
              @click="focus(field)"
            >
              {{ field.source || (field.evidence.length ? field.evidence.length + ' 条依据' : '核对来源') }}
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
            class="text"
          >
            {{ field.text }}
          </p>
          <p
            v-else-if="field.key === 'medication'"
            class="changed"
          >
            {{ decision === 'none' ? '无出院带药（医生已明确选择）' : '暂未取得可用处方，请在自检区核实' }}
            <button
              class="source"
              type="button"
              @click="switchTab('check', true)"
            >
              查看带药核对项
            </button>
          </p>
          <Input.TextArea
            v-else
            :value="values[field.key]"
            :aria-label="field.title"
            :disabled="busy || !draft.can_review"
            :maxlength="20000"
            :auto-size="{ minRows: 2, maxRows: 14 }"
            placeholder="未提取到明确依据，请核对后补录"
            @update:value="edit(field.key, $event)"
          />
        </section>
      </main>
      <aside
        ref="sidebar"
        class="review mq-card"
      >
        <div class="tab-bar">
          <div class="mq-segmented">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              type="button"
              class="mq-segmented__item"
              :class="{ 'is-active': view === tab.key }"
              @click="switchTab(tab.key)"
            >
              {{ tab.label }}{{ tab.key === 'check' && problems.length ? ' · ' + problems.length : '' }}
            </button>
          </div>
        </div>
        <div
          v-if="view === 'check'"
          class="checks"
        >
          <h3>{{ output ? '已审核' : '审核前核对' }}</h3>
          <template v-if="draft.verification">
            <section class="review-item">
              <strong>出院带药</strong>
              <template v-if="draft.verification.prescription === 'available'">
                <p>有效处方已锁定，请核对以下明细。</p>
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
            <section class="review-item">
              <strong>出院决定 · 病程线索</strong>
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
              <p>请核实决定人和前提条件。患方申请不能代替上级医师意见。</p>
            </section>
            <section
              v-if="draft.verification.diagnoses.length"
              class="review-item"
            >
              <strong>入院诊断对照</strong>
              <div
                v-for="candidate in draft.verification.diagnoses"
                :key="candidate.title + candidate.document_id"
              >
                <span :class="{ changed: candidate.differs }">
                  {{ candidate.title }} · {{ candidate.differs ? '与生成稿有差异' : '与生成稿一致' }}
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
            </section>
            <section
              v-if="adviceAdmission"
              class="review-item"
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
                    {{ item.reason }}
                  </p>
                </div>
                <details
                  v-for="(candidate, idx) in adviceAdmission.candidates"
                  :key="`${candidate.document_id}-${idx}`"
                  :open="idx === 0"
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
              </template>
            </section>
          </template>
          <section
            v-if="eventTimeline.length"
            class="review-item"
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
              诊疗经过已修改，当前专项事件状态待重新运行自检确认。
            </p>
            <div class="timeline-list">
              <div
                v-for="item in eventTimeline"
                :key="item.event_key || `${item.document_id}-${item.event}-${item.date}`"
                class="timeline-item mq-soft"
                :data-testid="courseTimelineStale ? 'event-timeline-item-stale' : `event-timeline-item-${item.status}`"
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
                  <span
                    v-if="courseTimelineStale"
                    class="mq-status mq-status--warning"
                  >待复检</span>
                  <span
                    v-else
                    :class="['mq-status', eventStatusClass(item.status)]"
                  >{{ eventStatusLabel(item.status) }}</span>
                </div>
                <p
                  v-if="item.title && item.title !== item.event"
                  class="timeline-title"
                >
                  {{ item.title }}
                </p>
                <p
                  v-if="!courseTimelineStale && item.note"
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
                  v-if="courseTimelineStale ? Boolean(item.document_id) : (item.status === 'missing' || item.status === 'ambiguous' || item.status === 'conflict')"
                  class="inline-actions"
                >
                  <Button
                    v-if="item.document_id"
                    size="small"
                    data-testid="event-locate-btn"
                    @click="openSourceDocument(item.document_id, item.document_type)"
                  >
                    定位原文
                  </Button>
                  <Button
                    v-if="!courseTimelineStale && (item.status === 'missing' || item.status === 'conflict') && canEditCourse"
                    size="small"
                    type="primary"
                    ghost
                    :disabled="busy"
                    data-testid="event-append-course-btn"
                    @click="appendEventToCourse(item)"
                  >
                    一键补入诊疗经过
                  </Button>
                </div>
              </div>
            </div>
          </section>
          <section
            v-if="checked && !problems.length && !pendingDiagnosis"
            ref="taskList"
            class="review-item"
          >
            <strong>请逐项确认 · {{ acknowledged.length }}/{{ Object.keys(checked.tasks).length }}</strong>
            <div
              v-for="(text, key) in checked.tasks"
              :key="key"
              class="review-task"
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
          <p v-if="draft.deadline">
            按出院后 24 小时计算，原文书完成期限为 {{ draft.deadline }}。
          </p>
          <p
            v-if="pendingDiagnosis"
            class="changed"
          >
            在院拟稿 · 出院诊断待核定，请核对病程依据并填写后再审核。
          </p>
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
          <p>请逐栏核对诊断顺序、诊疗措施、病情变化和转归，确认手术、抢救、输血、病理、危急值及转科等事件无遗漏。</p>
          <p>请核对末次查房、出院意见、带药四要素和复诊安排。正式文书完成时限请以院内系统为准。</p>
        </div>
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
            <h3>{{ current.title }} · 生成依据</h3>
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
          <section
            v-if="documentIndex.length"
            class="doc-locator"
            data-testid="document-index-section"
          >
            <div class="section-head">
              <h3>按需定位原文</h3>
              <span class="muted-note">{{ filteredDocumentIndex.length }}/{{ documentIndex.length }} 份</span>
            </div>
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
          </section>
        </template>
      </aside>
    </div>
    <footer
      v-if="draft"
      class="toolbar"
    >
      <span v-if="!draft.can_review">只读预览 · 仅本人名下病历的主管医生可审核导出</span>
      <span
        v-else-if="output"
        class="mq-status mq-status--success"
      >本稿已审核，修改后须重新确认</span>
      <template v-else>
        <Button
          v-if="!checked || problems.length || pendingDiagnosis"
          type="primary"
          :loading="busy"
          @click="runCheck"
        >
          运行自检
        </Button>
        <Checkbox
          v-else
          v-model:checked="confirmed"
          :disabled="busy || !allChecked"
        >
          我已逐栏核实原始材料、人工修改及全部提示，确认本稿内容
        </Checkbox>
        <span class="spacer" />
        <Button
          v-if="checked && !problems.length && !pendingDiagnosis"
          type="primary"
          :loading="busy"
          :disabled="!confirmed || !allChecked"
          @click="review"
        >
          审核并准备导出
        </Button>
      </template>
    </footer>
    <Modal
      v-model:open="confirmReset"
      title="重新生成出院记录"
      wrap-class-name="mq-modal"
      ok-text="重新生成"
      cancel-text="保留当前稿"
      @ok="generate"
    >
      <p class="mq-soft">
        成功后将替换当前稿，并清空本次编辑和审核结果。生成失败保留当前稿。
      </p>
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
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { Alert, Button, Checkbox, Input, message, Modal, Spin } from 'ant-design-vue'
import { extractApiErrorMessageFromError } from '@/utils/api-envelope'
import {
  checkDraft, downloadReviewed, generateDraft, reviewDraft, type CheckRequest, type CheckResult,
  type DischargeCase, type DischargeDraft, type DischargeModel, type DocumentIndexItem,
  type DraftField, type EventTimelineItem, type Evidence, type ReviewOutput,
} from '@/services/discharge-records'
import type { EditableMedicalRecordDocument } from '../customer-sample-validation/types'

const ADVICE_BLOCKED_TEXT = '末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录'

const props = defineProps<{ identity: DischargeCase; documents: EditableMedicalRecordDocument[] }>()
const emit = defineEmits<{
  'open-document': [payload: { documentId: string; documentType?: string }]
}>()
const draft = ref<DischargeDraft>()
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
const acknowledged = ref<string[]>([])
const taskList = ref<HTMLElement>()
const problemList = ref<HTMLElement>()
const admissionLocked = computed(() => draft.value?.fields.find(f => f.key === 'admission_dx')?.locked)
const courseLocked = computed(() => draft.value?.fields.find(f => f.key === 'course')?.locked)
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
  const draftAdviceText = draft.value?.fields.find(f => f.key === 'advice')?.text?.trim() || ''
  if (!draftAdviceText) {
    return { cls: 'mq-status--warning', label: `候选 ${candidateCount} 条 · 待补录`, allBlocked: false }
  }
  return { cls: 'mq-status--success', label: `已准入 · ${candidateCount} 条线索`, allBlocked: false }
})
const adviceAllBlocked = computed(() => Boolean(adviceAdmission.value && adviceAdmissionBadge.value.allBlocked))
const currentEvidence = computed(() => {
  const field = current.value
  if (!field) return []
  if (field.key === 'advice' && adviceAdmission.value?.admitted && adviceAdmission.value.candidates.length) {
    const shown = new Set(adviceAdmission.value.candidates.map(c => `${c.document_id}\0${c.quote}`))
    return field.evidence.filter(fact => !shown.has(`${fact.document_id}\0${fact.quote}`))
  }
  return field.evidence
})
const eventTimeline = computed<EventTimelineItem[]>(() => eventTimelineSource.value?.items ?? [])
const courseTimelineStale = computed(() =>
  Boolean(eventTimelineSource.value && (values.value.course ?? '') !== eventTimelineSource.value.course),
)
const eventCounts = computed(() => ({
  covered: eventTimeline.value.filter(i => i.status === 'covered').length,
  ambiguous: eventTimeline.value.filter(i => i.status === 'ambiguous').length,
  conflict: eventTimeline.value.filter(i => i.status === 'conflict').length,
  missing: eventTimeline.value.filter(i => i.status === 'missing').length,
}))
const documentIndex = computed<DocumentIndexItem[]>(() => draft.value?.verification?.document_index ?? [])
const docKeyword = ref('')
const docCategory = ref('')
const expandedDocId = ref('')
const documentCategories = computed(() => [...new Set(documentIndex.value.map(i => i.category?.trim()).filter(Boolean) as string[])])
const filteredDocumentIndex = computed(() => {
  const kw = docKeyword.value.trim().toLowerCase()
  const cat = docCategory.value
  return documentIndex.value.filter(item =>
    (!cat || item.category === cat) &&
    (!kw || [item.title, item.category, item.excerpt, item.time, item.document_type, item.day > 0 ? `第${item.day}天` : '']
      .some(text => text?.toLowerCase().includes(kw))))
})
const busy = ref(false)
const error = ref('')
const issues = ref<string[]>([])
const confirmReset = ref(false)
const view = ref('check')
const paper = ref<HTMLElement>()
const sidebar = ref<HTMLElement>()
const medicationLabel = computed(() => {
  if (draft.value?.verification?.prescription === 'unavailable') return '需重新取材'
  if (decision.value === 'none') return reason.value.trim() ? '已确认无带药' : '需填写核实依据'
  return '待核实'
})

function fieldStatus(field: DraftField) {
  if (field.key === 'medication' && !field.locked) return medicationLabel.value
  if (field.key === 'advice' && adviceBlocked.value && !values.value[field.key]?.trim()) return '已拦截 · 需补录'
  if (!values.value[field.key]?.trim()) return '需补录'
  if (values.value[field.key] !== field.text) return '人工编辑'
  return field.source || field.evidence.length + ' 条依据'
}
const edited = computed(() => draft.value?.fields.some(field => field.text !== values.value[field.key]))
const reminders = computed(() => draft.value?.reminders?.filter(text => !text.endsWith('缺失或含占位符')) || [])
const controller = new AbortController()
onBeforeUnmount(() => controller.abort())
const tabs = computed(() => [
  { key: 'check', label: '自检' }, { key: 'source', label: '依据' },
  ...(draft.value?.mode === 'replay' ? [{ key: 'original', label: '原件对照' }] : []),
])
const originals = computed(() => props.documents.filter(d => d.document_type === 'discharge_record' && d.content))
const pendingDiagnosis = computed(() => checked.value?.pending?.includes('discharge_dx') ||
  (draft.value?.mode === 'inpatient' && draft.value.fields.some(field =>
    field.key === 'discharge_dx' && !field.locked && !values.value.discharge_dx?.trim())))
const problems = computed(() => {
  const data = draft.value
  if (!data) return []
  const messages = new Set([...data.blockers, ...issues.value])
  for (const field of data.fields) {
    if (values.value[field.key]?.trim()) continue
    if (field.key === 'discharge_dx' && pendingDiagnosis.value) continue
    const missing = field.title + '缺失或含占位符'
    if (field.key === 'medication' && !field.locked) {
      // 具体处方阻断项已包含缺失原因，不再重复展示空栏提示。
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

const allChecked = computed(() => checked.value && !problems.value.length && !pendingDiagnosis.value &&
  Object.keys(checked.value.tasks).every(k => acknowledged.value.includes(k)))

const EVENT_STATUS_META: Record<EventTimelineItem['status'], { cls: string; label: string }> = {
  covered: { cls: 'mq-status--success', label: '已覆盖' },
  ambiguous: { cls: 'mq-status--warning', label: '归属待确认' },
  conflict: { cls: 'mq-status--danger', label: '事实冲突' },
  missing: { cls: 'mq-status--danger', label: '疑似遗漏' },
}
const eventStatusClass = (status: EventTimelineItem['status']) => EVENT_STATUS_META[status].cls
const eventStatusLabel = (status: EventTimelineItem['status']) => EVENT_STATUS_META[status].label

function findRawDocument(documentId: string, documentType?: string) {
  if (!documentId) return undefined
  const matchesId = (doc: EditableMedicalRecordDocument) =>
    doc.document_id === documentId ||
    doc.source_document_id === documentId ||
    doc.key === documentId ||
    Boolean(doc.source_document_aliases?.some(alias => alias.source_document_id === documentId))
  if (documentType) {
    const exact = props.documents.find(doc => doc.document_type === documentType && matchesId(doc))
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

function appendEventToCourse(item: EventTimelineItem) {
  if (busy.value || !canEditCourse.value) return
  const datePart = (item.date || item.time || '').trim().slice(0, 10)
  const dayPart = item.day > 0 ? `（住院第${item.day}天）` : ''
  const rawSummary = (item.quote || item.title || item.event || '').replace(/\s+/g, ' ').trim()
  const clippedSummary = rawSummary.length > 160 ? `${rawSummary.slice(0, 160)}…` : rawSummary
  // 将日期与事件类别固定在独立首分句，避免摘要内含分号或他日日期导致时间线核验判为歧义。
  const body = item.event
    ? (clippedSummary && clippedSummary !== item.event ? `${item.event}，${clippedSummary}` : item.event)
    : clippedSummary
  const snippet = `${datePart}${dayPart}${body}`.trim()
  if (!snippet) return
  const existing = values.value.course || ''
  if (existing.includes(snippet)) {
    message.info('诊疗经过已包含该事件摘要')
    return
  }
  const trimmed = existing.trimEnd()
  const nextCourse = trimmed
    ? `${trimmed}${/[。；;！？!?\n]$/.test(trimmed) ? '\n' : '。\n'}${snippet}`
    : snippet
  edit('course', nextCourse)
}

function sourceText(fact: Evidence) {
  return props.documents.find(d => d.document_type === fact.document_type &&
    (d.document_id === fact.document_id || d.source_document_id === fact.document_id) &&
    d.content?.includes(fact.quote))?.content
}

function locate(field: DraftField) {
  const target = Array.from(paper.value?.querySelectorAll<HTMLElement>('[data-section]') || [])
    .find(element => element.dataset.section === field.key)
  target?.scrollIntoView({ block: 'nearest' })
  focus(field)
}

function switchTab(tab: string, reveal = false) {
  view.value = tab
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

function edit(key: string, text: string) {
  if (busy.value) return
  setDecision('pending')
  values.value[key] = text
}

function setDecision(next: CheckRequest['medication_decision']) {
  if (busy.value || !draft.value?.can_review) return
  resetReview()
  decision.value = next
  reason.value = ''
  if (draft.value.verification?.prescription === 'empty') {
    values.value.medication = next === 'none' ? '无出院带药' : ''
  }
}

function setReason(value: string) {
  resetReview()
  reason.value = value
}

function toggleTask(key: string) {
  confirmed.value = false
  output.value = undefined
  acknowledged.value = acknowledged.value.includes(key)
    ? acknowledged.value.filter(item => item !== key)
    : [...acknowledged.value, key]
}

function request(): CheckRequest {
  return { ...props.identity, version: draft.value!.version, values: { ...values.value },
    medication_decision: decision.value, none_reason: reason.value }
}

async function runCheck() {
  if (!draft.value?.can_review || busy.value) return
  resetReview()
  view.value = 'check'
  busy.value = true
  try {
    const result = await checkDraft(request(), controller.signal)
    checked.value = result
    issues.value = result.issues
    if (result.event_timeline) {
      eventTimelineSource.value = { course: values.value.course ?? '', items: result.event_timeline }
    }
    await nextTick()
    const target = problems.value.length ? problemList.value : taskList.value
    target?.scrollIntoView?.({ block: 'nearest' })
  } catch (e) {
    error.value = extractApiErrorMessageFromError(e, '自检失败，请重新核实材料')
  } finally {
    busy.value = false
  }
}

async function generate() {
  if (busy.value) return
  confirmReset.value = false
  error.value = ''
  regenerating.value = Boolean(draft.value)
  busy.value = true
  try {
    const result = await generateDraft(props.identity, controller.signal, model.value || undefined)
    if (controller.signal.aborted) return
    decision.value = 'pending'
    reason.value = ''
    docKeyword.value = ''
    docCategory.value = ''
    expandedDocId.value = ''
    resetReview()
    view.value = 'check'
    const nextValues = Object.fromEntries(result.fields.map(f => [f.key, f.text]))
    values.value = nextValues
    eventTimelineSource.value = {
      course: nextValues.course ?? '',
      items: result.verification?.event_timeline ?? [],
    }
    current.value = result.fields.find(f => f.key === 'course')
    draft.value = result
  } catch (e) {
    error.value = extractApiErrorMessageFromError(e, '生成失败，请重试') + (draft.value ? '（已保留当前稿）' : '')
  } finally {
    regenerating.value = false
    busy.value = false
  }
}

async function review() {
  if (!draft.value?.can_review || busy.value || !allChecked.value || !confirmed.value || !checked.value) return
  busy.value = true
  view.value = 'check'
  try {
    const result = await reviewDraft(request(), checked.value.check_id, [...acknowledged.value], controller.signal)
    resetReview()
    issues.value = result.issues
    output.value = result.output
  } catch (e) {
    resetReview()
    error.value = extractApiErrorMessageFromError(e, '审核失败，请核对当前病历')
  } finally {
    busy.value = false
  }
}

function guardCopy(event: ClipboardEvent) {
  if (!output.value) event.preventDefault()
}

async function copyText() {
  if (!output.value) return
  try {
    await navigator.clipboard.writeText(output.value.text)
    message.success('已复制审核稿')
  } catch {
    message.warning('无法访问剪贴板，请下载审核稿')
  }
}
</script>

<style scoped>
.discharge { display: flex; flex: 1; flex-direction: column; min-height: 0; gap: 12px; padding: 0 20px 16px; color: var(--mq-text-primary); }
.toolbar, .field-head, .dates { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px; }
.toolbar > strong { font-size: 18px; }
.spacer { flex: 1; }
.notice, .dates, article div, .toolbar > span { color: var(--mq-text-secondary); font-size: 13px; }
.empty { display: grid; flex: 1; gap: 16px; justify-items: center; align-content: center; }
.model-choice { display: inline-flex; align-items: center; gap: 12px; }
.model-choice select { background: var(--mq-glass-bg-strong); color: var(--mq-text-primary); min-height: 36px; min-width: 190px; padding: 0 10px; border: 1px solid var(--mq-border); border-radius: 8px; }
.empty strong { font-size: 20px; }
.workspace { display: grid; grid-template-columns: minmax(0, 1.85fr) minmax(315px, 1fr); gap: 16px; min-height: 0; flex: 1; }
.paper, .review { padding: 20px; overflow: auto; line-height: 1.7; overflow-wrap: anywhere; }
.field, article { border-top: 1px solid var(--mq-border); padding: 12px 0; }
.dates, .field-head { margin-bottom: 8px; }
.active strong, .source, summary { color: var(--mq-brand-600); }
.source, summary { cursor: pointer; min-height: 36px; }
.source { background: transparent; font-size: 13px; margin-left: auto; border: 0; }
.review h3 { font-size: 16px; margin: 6px 0 12px; }
.tab-bar { position: sticky; top: -20px; z-index: 2; background: var(--mq-glass-bg-strong); margin: -20px -20px 0; padding: 14px 20px 10px; backdrop-filter: var(--mq-glass-blur); }
.rx-lines { max-height: 9em; overflow: auto; padding: 8px; background: var(--mq-bg-muted); border-radius: 8px; }
.review-item, .problem { scroll-margin-top: 68px; }
.text { white-space: pre-wrap; margin-bottom: 4px; }
.changed { color: var(--mq-warning-text); }
.review-item { padding: 12px 0; border-top: 1px solid var(--mq-border); }
.review-item p, .review-item textarea, .review-task { margin: 6px 0; }
.review-item details { margin-top: 6px; }
.index { margin-bottom: 16px; }
.index button { width: 100%; border: 0; border-bottom: 1px solid var(--mq-border); background: transparent; min-height: 38px; display: flex; align-items: center; justify-content: space-between; cursor: pointer; color: var(--mq-text-secondary); font-size: 13px; }
.index button:hover { color: var(--mq-brand-600); background: var(--mq-brand-tint-6); }
.problem { background: var(--mq-danger-bg); color: var(--mq-danger-text); border-radius: 12px; padding: 12px; margin-bottom: 12px; }
.problem p { margin: 4px 0 0; }
.section-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 10px; }
.muted-note { color: var(--mq-text-tertiary); font-size: var(--mq-font-12); margin: 4px 0; }
.advice-notice { margin: 0 0 8px; padding: 8px 12px; border-radius: var(--mq-radius-control); background: var(--mq-warning-bg); border: 1px solid var(--mq-warning-border); color: var(--mq-warning-text); font-size: var(--mq-font-13); }
.inline-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 6px; }
.timeline-list { display: flex; flex-direction: column; gap: 8px; margin-top: 8px; }
.timeline-item { padding: 10px 12px; border-radius: var(--mq-radius-control); }
.timeline-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 8px; }
.timeline-meta { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: var(--mq-font-13); }
.timeline-day { font-family: var(--mq-font-mono); font-size: var(--mq-font-12); color: var(--mq-text-secondary); }
.timeline-title { font-size: var(--mq-font-13); color: var(--mq-text-secondary); margin: 4px 0 2px; }
.timeline-quote { font-size: var(--mq-font-12); color: var(--mq-text-secondary); margin: 4px 0 0; white-space: pre-wrap; }
.source-candidates { margin: 8px 0 12px; }
.source-candidates h4 { font-size: var(--mq-font-14); margin: 8px 0 4px; color: var(--mq-text-primary); }
.doc-locator { margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--mq-border); display: flex; flex-direction: column; gap: 8px; }
.doc-locator h3 { margin: 0; }
.doc-locator__search { min-height: 36px; }
.doc-locator__cats { display: flex; flex-wrap: wrap; gap: 6px; }
.doc-cat-chip { min-height: 28px; padding: 2px 10px; border-radius: var(--mq-radius-tag); border: 1px solid var(--mq-border-strong); background: var(--mq-bg-subtle); color: var(--mq-text-secondary); font-size: var(--mq-font-12); cursor: pointer; }
.doc-cat-chip:hover { color: var(--mq-brand-600); border-color: var(--mq-brand-200); }
.doc-cat-chip.is-active { background: var(--mq-brand-50); color: var(--mq-brand-600); border-color: var(--mq-brand-200); font-weight: 600; }
.doc-index-item { padding: 10px 12px; border-radius: var(--mq-radius-control); }
.doc-index-item.is-expanded { border-color: var(--mq-brand-200); }
.doc-index-trigger { width: 100%; border: 0; padding: 0; background: transparent; text-align: left; cursor: pointer; color: inherit; display: flex; flex-direction: column; gap: 4px; }
.doc-index-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: var(--mq-font-13); }
.doc-index-meta { display: flex; align-items: center; gap: 8px; font-size: var(--mq-font-12); color: var(--mq-text-tertiary); font-family: var(--mq-font-mono); }
.doc-index-excerpt { margin: 2px 0 0; font-size: var(--mq-font-12); color: var(--mq-text-secondary); }
.doc-index-actions { display: flex; justify-content: flex-end; margin-top: 4px; }
.doc-index-content { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--mq-border); font-size: var(--mq-font-13); }
@media (max-width: 1180px) {
  .workspace { grid-template-columns: minmax(0, 1.45fr) minmax(320px, 1fr); gap: 12px; }
}
@media (max-width: 900px) {
  .workspace { display: block; overflow: auto; }
  .paper, .review { overflow: visible; }
  .review { margin-top: 12px; }
  .tab-bar { top: 0; }
  .discharge { padding-inline: 12px; }
}
</style>
