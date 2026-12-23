<template>
  <aside
    class="facts-rail"
    aria-label="患者资料"
    data-testid="patient-facts-rail"
  >
    <div class="facts-rail__head">
      <span>患者资料</span>
      <small>各文书共用</small>
    </div>

    <div class="facts-rail__body">
      <!-- 1. 诊断概览（查房模式不渲染无效出院定位按钮，按时点诚实展示入院/出院诊断） -->
      <section
        class="facts-blk"
        data-testid="facts-diagnoses-section"
      >
        <h4>
          <span>出院诊断</span>
          <span class="facts-blk__r">
            <span class="facts-tag">{{ dischargeDxLocked ? '诊断登记 · 已锁定' : (mode === 'ward-round' ? '当前参考' : '草稿待核定') }}</span>
          </span>
        </h4>
        <ol
          v-if="dischargeDxList.length"
          class="facts-dxl"
          data-testid="facts-discharge-dx-list"
        >
          <li
            v-for="(item, idx) in visibleDischargeDx"
            :key="`${idx}-${item}`"
          >
            {{ item }}
          </li>
        </ol>
        <p
          v-else
          class="facts-empty"
          data-testid="facts-discharge-dx-empty"
        >
          {{ dischargeDxEmptyText }}
        </p>
        <template v-if="mode === 'ward-round'">
          <button
            v-if="dischargeDxList.length > 4"
            type="button"
            class="facts-link"
            @click="expandDischargeDx = !expandDischargeDx"
          >
            {{ expandDischargeDx ? '收起出院诊断' : `展开其余 ${dischargeDxList.length - 4} 条出院诊断` }}
          </button>
          <div
            v-if="admissionDxList.length"
            class="facts-adm-dx"
            data-testid="facts-admission-dx-list"
          >
            <div class="facts-adm-dx__head">
              入院诊断（{{ admissionDxList.length }}）
            </div>
            <ol class="facts-dxl">
              <li
                v-for="(item, idx) in (expandAdmissionDx ? admissionDxList : admissionDxList.slice(0, 3))"
                :key="`adm-${idx}-${item}`"
              >
                {{ item }}
              </li>
            </ol>
            <button
              v-if="admissionDxList.length > 3"
              type="button"
              class="facts-link"
              @click="expandAdmissionDx = !expandAdmissionDx"
            >
              {{ expandAdmissionDx ? '收起入院诊断' : `展开其余 ${admissionDxList.length - 3} 条入院诊断` }}
            </button>
          </div>
        </template>
        <button
          v-else-if="dischargeDxList.length > 4 || admissionDxList.length > 0"
          type="button"
          class="facts-link"
          @click="emit('locate-section', 'discharge_dx')"
        >
          <template v-if="dischargeDxList.length > 4">
            另 {{ dischargeDxList.length - 4 }} 条 ·
          </template>
          入院诊断 {{ admissionDxList.length }} 条
        </button>
        <div
          v-if="dischargeDxList.length || mode !== 'ward-round'"
          class="facts-sub"
        >
          主要诊断排第 1 位。如需修改原始诊断，请回 HIS 更正后重新读取。
        </div>
      </section>

      <!-- 2. 本次住院资料（承载 7 态覆盖契约与刷新操作） -->
      <section
        class="facts-blk"
        data-testid="material-coverage-bar"
      >
        <h4>
          <span>本次住院资料</span>
          <span
            v-if="shortRefreshedAt"
            class="facts-blk__r facts-time"
            :title="`最近查询 ${coverage?.refreshed_at || ''}（仅供参考，不代表院内实时齐全）`"
            data-testid="coverage-refreshed-at"
          >
            {{ shortRefreshedAt }}
          </span>
        </h4>

        <div
          v-if="coverage?.sources?.length"
          class="facts-srcs"
        >
          <div
            v-for="src in coverage.sources"
            :key="src.source_key"
            class="facts-src-row"
            :title="src.basis || ''"
            :data-testid="`coverage-source-${src.source_key}`"
          >
            <span class="facts-src-row__name">{{ src.label }}</span>
            <em
              :class="sourceToneClass(src.status)"
              :data-source-key="src.source_key"
              :data-source-status="src.status"
            >
              {{ formatSourceValue(src) }}
            </em>
          </div>
        </div>
        <p
          v-else
          class="facts-empty"
        >
          {{ department || '当前住院资料' }}已读取
        </p>

        <div class="facts-src-actions">
          <button
            type="button"
            class="facts-btn"
            :disabled="!canRefresh || loadingCoverage"
            data-testid="refresh-cdm-btn"
            @click="emit('refresh-cdm')"
          >
            {{ loadingCoverage ? '读取中…' : '重新读取资料' }}
          </button>
          <button
            type="button"
            class="facts-btn facts-btn--ghost"
            :disabled="loadingCoverage"
            title="从院内系统更新（待现场同步验证）"
            data-testid="his-live-sync-btn"
            @click="handleHisSyncClick"
          >
            院内更新
          </button>
        </div>

        <div
          v-if="hisSimNotice"
          class="facts-banner facts-banner--info"
          role="status"
          data-testid="his-sync-sim-notice"
        >
          <span>{{ hisSimNotice }}</span>
          <button
            type="button"
            class="facts-banner__close"
            @click="hisSimNotice = ''"
          >
            知道了
          </button>
        </div>

        <div
          v-if="diffNotice"
          class="facts-banner facts-banner--warn"
          role="status"
          data-testid="material-diff-banner"
        >
          <span>{{ diffNotice }}</span>
          <button
            type="button"
            class="facts-banner__close"
            data-testid="dismiss-diff-btn"
            @click="emit('dismiss-diff')"
          >
            关闭
          </button>
        </div>
      </section>

      <!-- 3. 检验趋势（严格按真实检验结果展示，不以体征代替） -->
      <section class="facts-blk">
        <h4>
          <span>检验趋势</span>
          <span
            v-if="labTrends && labTrends.items.length"
            class="facts-blk__r facts-time"
          >
            {{ labTrends.abnormal_count }} 项异常
          </span>
        </h4>

        <template v-if="loadingLabTrends">
          <p class="facts-empty">正在读取检验趋势…</p>
        </template>
        <template v-else-if="labTrends && labTrends.items.length">
          <div
            v-for="item in labTrends.items.slice(0, 4)"
            :key="item.trend_key"
            class="facts-trend"
          >
            <div class="facts-trend__top">
              <span class="facts-trend__nm">{{ item.canonical_name }}</span>
              <span class="facts-trend__v">{{ item.numeric_change }}</span>
            </div>
            <div class="facts-trend__layers">
              <span>{{ item.reference_shift }}</span>
              <span
                class="facts-trend__dir"
                :class="{ 'is-good': item.clinical_direction.includes('正常') || item.clinical_direction.includes('回落') || item.clinical_direction.includes('改善') }"
              >
                {{ item.clinical_direction }}
              </span>
            </div>
            <svg
              v-if="sparkPath(item)"
              class="facts-trend__svg"
              viewBox="0 0 140 24"
              preserveAspectRatio="none"
            >
              <path
                :d="sparkPath(item)"
                fill="none"
                stroke="#0a6cff"
                stroke-width="1.5"
                vector-effect="non-scaling-stroke"
              />
            </svg>
            <button
              v-if="canInsertTrend"
              type="button"
              class="facts-link"
              @click="emit('insert-trend', { fieldKey: 'course', text: item.insert_text })"
            >
              插入诊疗经过
            </button>
          </div>
          <button
            v-if="labTrends.items.length > 4"
            type="button"
            class="facts-link"
            @click="emit('open-lab-tab')"
          >
            查看全部 {{ labTrends.items.length }} 项趋势 →
          </button>
        </template>
        <p
          v-else
          class="facts-empty facts-empty--warn"
        >
          {{ labEmptyReason }}
        </p>
      </section>

      <!-- 4. 医生补充事实（出院记录起草专用；查房模式隐藏以避免无用占位） -->
      <section
        v-if="mode !== 'ward-round'"
        class="facts-blk"
      >
        <h4>
          <span>医生补充</span>
          <button
            v-if="canReview"
            type="button"
            class="facts-blk__r facts-link"
            data-testid="facts-toggle-add-supplement"
            @click="addingSupplement = !addingSupplement"
          >
            {{ addingSupplement ? '收起' : '+ 添加' }}
          </button>
        </h4>

        <div
          v-if="addingSupplement && canReview"
          class="facts-sup-form"
        >
          <div class="facts-sup-form__row">
            <select
              v-model="newCategory"
              aria-label="左侧补充类别"
            >
              <option value="doctor_confirmed_fact">确认事实</option>
              <option value="pending_intent">待确认意向</option>
            </select>
            <select
              v-model="newField"
              aria-label="左侧补充归属章节"
            >
              <option value="advice">出院医嘱</option>
              <option value="course">诊疗经过</option>
              <option value="condition">出院情况</option>
              <option value="entry">入院情况</option>
            </select>
          </div>
          <div class="facts-sup-form__row">
            <input
              v-model="newText"
              type="text"
              maxlength="300"
              placeholder="输入经确认的具体事实或意向…"
              @keydown.enter.prevent="addSupplement"
            >
            <button
              type="button"
              class="facts-btn facts-btn--primary"
              :disabled="!newText.trim()"
              @click="addSupplement"
            >
              添加
            </button>
          </div>
        </div>

        <div
          v-if="confirmedSupplements.length"
          class="facts-sup-list"
        >
          <div
            v-for="(item, idx) in confirmedSupplements"
            :key="`${item.category}-${idx}`"
            class="facts-sup-item"
          >
            <span
              class="facts-sup-item__k"
              :class="{ 'is-intent': item.category === 'pending_intent' }"
            >
              {{ item.category === 'doctor_confirmed_fact' ? '确认事实' : '待确认意向' }}
            </span>
            <span class="facts-sup-item__txt">{{ item.text }}</span>
            <span class="facts-sup-item__sub">
              用于{{ sectionLabel(item.field_key) }}
              <button
                v-if="canReview"
                type="button"
                class="facts-sup-item__rm"
                @click="removeSupplement(idx)"
              >
                移除
              </button>
            </span>
          </div>
        </div>
        <p
          v-else
          class="facts-sub"
        >
          仅本人逐条确认的事实可免附原文依据；AI 自行扩写的内容仍须核对。
        </p>
      </section>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  SECTION_TITLES,
  type ConfirmedSupplementInput,
  type LabTrendItem,
  type LabTrendsResult,
  type MaterialCoverage,
  type MaterialCoverageSource,
  type MaterialSourceStatus,
  type ProseFieldKey,
} from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    mode?: 'discharge' | 'ward-round'
    admissionDxText?: string
    dischargeDxText?: string
    dischargeDxLocked?: boolean
    dischargeDxEmptyText?: string
    department?: string
    coverage?: MaterialCoverage | null
    loadingCoverage?: boolean
    diffNotice?: string
    canRefresh?: boolean
    labTrends?: LabTrendsResult | null
    loadingLabTrends?: boolean
    canInsertTrend?: boolean
    confirmedSupplements?: ConfirmedSupplementInput[]
    canReview?: boolean
  }>(),
  {
    mode: 'discharge',
    admissionDxText: '',
    dischargeDxText: '',
    dischargeDxLocked: false,
    dischargeDxEmptyText: '尚未获取结构化出院诊断',
    department: '',
    coverage: null,
    loadingCoverage: false,
    diffNotice: '',
    canRefresh: true,
    labTrends: null,
    loadingLabTrends: false,
    canInsertTrend: false,
    confirmedSupplements: () => [],
    canReview: false,
  },
)

const emit = defineEmits<{
  'locate-section': [sectionKey: string]
  'refresh-cdm': []
  'trigger-his-sync': []
  'dismiss-diff': []
  'insert-trend': [payload: { fieldKey: 'course' | 'condition'; text: string }]
  'open-lab-tab': []
  'update:confirmedSupplements': [value: ConfirmedSupplementInput[]]
}>()

const hisSimNotice = ref('')
const expandDischargeDx = ref(false)
const expandAdmissionDx = ref(false)
const addingSupplement = ref(false)
const newCategory = ref<'doctor_confirmed_fact' | 'pending_intent'>('doctor_confirmed_fact')
const newField = ref<ProseFieldKey>('advice')
const newText = ref('')

function splitDiagnosisLines(raw?: string): string[] {
  const text = (raw || '').trim()
  if (!text) return []
  const byNewline = text
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (byNewline.length > 1) {
    return byNewline.map((line) => line.replace(/^\d{1,2}[、.．]\s*/, ''))
  }
  const bySemicolon = text
    .split(/[；;]/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (bySemicolon.length > 1) {
    return bySemicolon.map((line) => line.replace(/^\d{1,2}[、.．]\s*/, ''))
  }
  return [text.replace(/^\d{1,2}[、.．]\s*/, '')]
}

const admissionDxList = computed(() => splitDiagnosisLines(props.admissionDxText))
const dischargeDxList = computed(() => splitDiagnosisLines(props.dischargeDxText))
const visibleDischargeDx = computed(() =>
  expandDischargeDx.value ? dischargeDxList.value : dischargeDxList.value.slice(0, 4),
)

const shortRefreshedAt = computed(() => {
  const raw = (props.coverage?.refreshed_at || '').trim()
  if (!raw) return ''
  const isoMatch = raw.match(/^\d{4}-(\d{2}-\d{2})[T ](\d{2}:\d{2})/)
  return isoMatch ? `截至 ${isoMatch[1]} ${isoMatch[2]}` : raw
})

const labEmptyReason = computed(() => {
  const labSrc = props.coverage?.sources?.find((s) => s.source_key === 'lab_reports')
  if (labSrc && labSrc.status !== 'available') {
    return `检验报告${labSrc.status_label || '未获取'}，暂无可对比检验趋势。`
  }
  return '暂无可合并的连续检验趋势（仅对同项目、同标本、同单位连续记录计算）。'
})

function sourceToneClass(status: MaterialSourceStatus) {
  if (status === 'available') return 'is-ok'
  if (status === 'query_failed' || status === 'unauthorized') return 'is-err'
  if (status === 'unknown_coverage' || status === 'pending_report') return 'is-warn'
  return 'is-muted'
}

function formatSourceValue(src: MaterialCoverageSource) {
  const label = src.status_label || defaultStatusLabel(src.status)
  if (src.status === 'available' && typeof src.count === 'number' && src.count > 0) {
    return `${src.count} 条 · ${label}`
  }
  return label
}

function defaultStatusLabel(status: MaterialSourceStatus) {
  const map: Record<MaterialSourceStatus, string> = {
    available: '已获取',
    empty_confirmed: '确认无记录',
    pending_report: '已送检待回报',
    unknown_coverage: '覆盖未知',
    not_integrated: '未接入',
    query_failed: '查询失败',
    unauthorized: '无访问权限',
  }
  return map[status] || status
}

function sparkPath(item: LabTrendItem): string {
  const nums = (item.points || [])
    .map((p) => (typeof p.value_num === 'number' ? p.value_num : Number(p.value_raw)))
    .filter((n) => Number.isFinite(n))
  if (nums.length < 2) return ''
  const min = Math.min(...nums)
  const max = Math.max(...nums)
  const span = max - min || 1
  return nums
    .map((val, idx) => {
      const x = Math.round((idx / (nums.length - 1)) * 140)
      const y = Math.round(20 - ((val - min) / span) * 16)
      return `${idx === 0 ? 'M' : 'L'}${x},${y}`
    })
    .join(' ')
}

function sectionLabel(key?: string) {
  return (key && SECTION_TITLES[key]) || '全文'
}

function handleHisSyncClick() {
  hisSimNotice.value =
    props.coverage?.his_live_sync?.label ||
    '从院内系统更新（待现场同步验证，当前仅模拟状态）：尚未接通院内实时同步接口，请以「重新读取资料」结果并结合 HIS 原系统核实。'
  emit('trigger-his-sync')
}

function addSupplement() {
  const text = newText.value.trim()
  if (!text) return
  emit('update:confirmedSupplements', [
    ...props.confirmedSupplements,
    {
      category: newCategory.value,
      field_key: newField.value,
      text,
      confirmed_at: new Date().toISOString(),
    },
  ])
  newText.value = ''
  addingSupplement.value = false
}

function removeSupplement(idx: number) {
  emit(
    'update:confirmedSupplements',
    props.confirmedSupplements.filter((_, i) => i !== idx),
  )
}
</script>

<style scoped>
.facts-rail {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: #ffffff;
  border-right: 1px solid rgba(17, 24, 39, 0.08);
  overflow: hidden;
}
.facts-rail__head {
  height: 44px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 16px;
  border-bottom: 1px solid rgba(17, 24, 39, 0.08);
  font-weight: 600;
  font-size: 13px;
  color: #1b1f24;
}
.facts-rail__head small {
  font-weight: 400;
  color: #8a93a1;
  font-size: 12px;
}
.facts-rail__body {
  flex: 1 1 0;
  min-height: 0;
  overflow-y: auto;
}
.facts-blk {
  padding: 14px 16px;
  border-bottom: 1px solid rgba(17, 24, 39, 0.08);
}
.facts-blk:last-child {
  border-bottom: 0;
}
.facts-blk h4 {
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: #8a93a1;
  letter-spacing: 0.04em;
  display: flex;
  align-items: center;
  gap: 6px;
}
.facts-blk__r {
  margin-left: auto;
  font-weight: 400;
  letter-spacing: 0;
}
.facts-tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #f7f8fa;
  color: #8a93a1;
}
.facts-time {
  font-size: 11px;
  color: #8a93a1;
  font-variant-numeric: tabular-nums;
}
.facts-dxl {
  margin: 0 0 4px;
  padding-left: 1.45em;
  font-size: 13px;
  line-height: 1.68;
  color: #1b1f24;
}
.facts-dxl li::marker {
  color: #8a93a1;
  font-variant-numeric: tabular-nums;
}
.facts-dxl li:first-child {
  font-weight: 600;
}
.facts-adm-dx {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--mq-border);
}
.facts-adm-dx__head {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--mq-text-secondary);
  margin-bottom: 4px;
}
.facts-link {
  border: 0;
  background: transparent;
  color: #0a6cff;
  font-size: 12px;
  padding: 0;
  cursor: pointer;
}
.facts-link:hover {
  text-decoration: underline;
}
.facts-sub {
  font-size: 11px;
  color: #8a93a1;
  line-height: 1.55;
  margin: 5px 0 0;
}
.facts-empty {
  margin: 0;
  font-size: 12px;
  color: #8a93a1;
  line-height: 1.55;
}
.facts-empty--warn {
  color: #b45309;
}
.facts-srcs {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
}
.facts-src-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.facts-src-row__name {
  color: #4a5260;
}
.facts-src-row em {
  font-style: normal;
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.facts-src-row em.is-ok {
  color: #1b1f24;
}
.facts-src-row em.is-warn {
  color: #b45309;
  font-weight: 500;
}
.facts-src-row em.is-err {
  color: #c8202f;
  font-weight: 500;
}
.facts-src-row em.is-muted {
  color: #8a93a1;
}
.facts-src-actions {
  display: flex;
  gap: 6px;
  margin-top: 10px;
}
.facts-btn {
  height: 26px;
  padding: 0 10px;
  border-radius: 6px;
  border: 0;
  background: #ffffff;
  color: #1b1f24;
  font-size: 12px;
  font-weight: 500;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.14);
  cursor: pointer;
  white-space: nowrap;
}
.facts-btn:hover:not(:disabled) {
  box-shadow: 0 0 0 1px #8a93a1;
}
.facts-btn--ghost {
  box-shadow: none;
  color: #4a5260;
  background: #f7f8fa;
}
.facts-btn--primary {
  background: #0a6cff;
  color: #ffffff;
  box-shadow: none;
}
.facts-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.facts-banner {
  margin-top: 8px;
  padding: 7px 9px;
  border-radius: 7px;
  font-size: 11.5px;
  line-height: 1.5;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.facts-banner--info {
  background: rgba(10, 108, 255, 0.07);
  color: #0a6cff;
}
.facts-banner--warn {
  background: #fff7e8;
  color: #b45309;
}
.facts-banner__close {
  align-self: flex-end;
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 11px;
  text-decoration: underline;
  cursor: pointer;
  padding: 0;
}
.facts-trend {
  padding: 9px 0;
  border-top: 1px solid rgba(17, 24, 39, 0.08);
}
.facts-trend:first-of-type {
  border-top: 0;
  padding-top: 2px;
}
.facts-trend__top {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.facts-trend__nm {
  font-weight: 500;
  color: #1b1f24;
  font-size: 13px;
}
.facts-trend__v {
  margin-left: auto;
  font-size: 12px;
  color: #4a5260;
  font-variant-numeric: tabular-nums;
}
.facts-trend__layers {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 4px;
  font-size: 11px;
}
.facts-trend__layers span {
  padding: 1px 6px;
  border-radius: 4px;
  background: #f7f8fa;
  color: #4a5260;
}
.facts-trend__dir.is-good {
  background: #eefaf2;
  color: #15803d;
}
.facts-trend__svg {
  display: block;
  width: 100%;
  height: 24px;
  margin-top: 5px;
}
.facts-sup-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 8px;
}
.facts-sup-form__row {
  display: flex;
  gap: 6px;
}
.facts-sup-form select,
.facts-sup-form input {
  height: 28px;
  border: 1px solid rgba(17, 24, 39, 0.14);
  border-radius: 6px;
  padding: 0 8px;
  font-size: 12px;
  background: #ffffff;
  color: #1b1f24;
  min-width: 0;
  flex: 1;
}
.facts-sup-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.facts-sup-item {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 8px;
  padding: 7px 9px;
  border-radius: 7px;
  background: #f7f8fa;
  font-size: 12px;
}
.facts-sup-item__k {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 4px;
  background: #eefaf2;
  color: #15803d;
  align-self: start;
  white-space: nowrap;
}
.facts-sup-item__k.is-intent {
  background: #fff7e8;
  color: #b45309;
}
.facts-sup-item__txt {
  color: #1b1f24;
  line-height: 1.45;
}
.facts-sup-item__sub {
  grid-column: 2;
  color: #8a93a1;
  font-size: 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.facts-sup-item__rm {
  border: 0;
  background: transparent;
  color: #c8202f;
  font-size: 11px;
  cursor: pointer;
  padding: 0;
}
</style>
