<template>
  <aside
    class="facts-rail"
    aria-label="患者资料"
    data-testid="patient-facts-rail"
  >
    <!-- 紧凑单行玻璃资料覆盖条（承载全部 7 态来源契约 + 刷新 + 展开患者资料抽屉） -->
    <div
      class="facts-ribbon"
      data-testid="material-coverage-bar"
    >
      <div class="facts-ribbon__left">
        <span class="facts-ribbon__title">住院资料</span>
        <span
          v-if="shortRefreshedAt"
          class="facts-time"
          :title="`最近查询 ${coverage?.refreshed_at || ''}（仅供参考，不代表院内实时齐全）`"
          data-testid="coverage-refreshed-at"
        >
          {{ shortRefreshedAt }}
        </span>
      </div>

      <div class="facts-ribbon__pills">
        <template v-if="coverage?.sources?.length">
          <div
            v-for="src in coverage.sources"
            :key="src.source_key"
            class="facts-src-pill"
            :class="sourceToneClass(src.status)"
            :title="formatSourceTooltip(src)"
            :aria-label="`${src.label}：${formatFullSourceValue(src)}`"
            :data-testid="`coverage-source-${src.source_key}`"
          >
            <span class="facts-src-pill__name">{{ compactSourceLabel(src) }}</span>
            <em
              :class="sourceToneClass(src.status)"
              :data-source-key="src.source_key"
              :data-source-status="src.status"
            >
              {{ formatSourceValue(src) }}
            </em>
          </div>
        </template>
        <span
          v-else
          class="facts-empty"
        >
          {{ department || '当前住院资料' }}已读取
        </span>
      </div>

      <div class="facts-ribbon__actions">
        <button
          type="button"
          class="facts-btn"
          :disabled="!canRefresh || loadingCoverage"
          data-testid="refresh-cdm-btn"
          @click="emit('refresh-cdm')"
        >
          {{ loadingCoverage ? '读取中…' : '重新读取' }}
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
        <button
          type="button"
          class="facts-btn facts-btn--toggle"
          :class="{ 'is-open': drawerOpen }"
          data-testid="toggle-facts-drawer-btn"
          @click="drawerOpen = !drawerOpen"
        >
          {{ drawerOpen ? '收起资料 ▴' : `诊断/趋势/补充${supplementBadge} ▾` }}
        </button>
      </div>
    </div>

    <div
      v-if="hisSimNotice || diffNotice"
      class="facts-banners"
    >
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
    </div>

    <!-- 可展开三栏玻璃资料面板（诊断 / 检验趋势 / 医生补充） -->
    <div
      v-show="drawerOpen"
      class="facts-drawer"
    >
      <!-- 1. 出院诊断概览 -->
      <section class="facts-card mq-inset">
        <h4>
          <span>出院诊断</span>
          <span class="facts-blk__r">
            <span class="facts-tag">{{ dischargeDxLocked ? '诊断登记 · 已锁定' : '草稿待核定' }}</span>
          </span>
        </h4>
        <ol
          v-if="dischargeDxList.length"
          class="facts-dxl"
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
        >
          尚未获取结构化出院诊断
        </p>
        <button
          v-if="dischargeDxList.length > 4 || admissionDxList.length > 0"
          type="button"
          class="facts-link"
          @click="emit('locate-section', 'discharge_dx')"
        >
          <template v-if="dischargeDxList.length > 4">
            另 {{ dischargeDxList.length - 4 }} 条 ·
          </template>
          入院诊断 {{ admissionDxList.length }} 条
        </button>
        <div class="facts-sub">
          主要诊断排第 1 位。如需修改原始诊断，请回 HIS 更正后重新读取。
        </div>
      </section>

      <!-- 2. 检验趋势 -->
      <section class="facts-card mq-inset">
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
          <div class="facts-trends-list">
            <div
              v-for="item in labTrends.items.slice(0, 3)"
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
                <button
                  v-if="canInsertTrend"
                  type="button"
                  class="facts-link facts-trend__ins"
                  @click="emit('insert-trend', { fieldKey: 'course', text: item.insert_text })"
                >
                  插入经过
                </button>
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
            </div>
          </div>
          <button
            v-if="labTrends.items.length > 3"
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

      <!-- 3. 医生补充事实 -->
      <section class="facts-card mq-inset">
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
    admissionDxText?: string
    dischargeDxText?: string
    dischargeDxLocked?: boolean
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
    admissionDxText: '',
    dischargeDxText: '',
    dischargeDxLocked: false,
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

const drawerOpen = ref(false)
const hisSimNotice = ref('')
const addingSupplement = ref(false)
const newCategory = ref<'doctor_confirmed_fact' | 'pending_intent'>('doctor_confirmed_fact')
const newField = ref<ProseFieldKey>('advice')
const newText = ref('')
const supplementBadge = computed(() =>
  props.confirmedSupplements.length ? ` (${props.confirmedSupplements.length})` : '',
)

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
const visibleDischargeDx = computed(() => dischargeDxList.value.slice(0, 4))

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

const COMPACT_SOURCE_LABELS: Record<string, string> = {
  admission_record: '入院/首程',
  admission_and_first_course: '入院/首程',
  progress_notes: '病程查房',
  course_records: '病程查房',
  diagnoses: '诊断',
  lab_reports: '检验',
  pathology_reports: '病理',
  exam_reports: '影像',
  imaging_reports: '影像',
  discharge_prescriptions: '出院带药',
}

function compactSourceLabel(src: MaterialCoverageSource): string {
  const byKey = COMPACT_SOURCE_LABELS[src.source_key]
  if (byKey) return byKey
  const raw = (src.label || '').trim()
  if (raw.includes('入院') && raw.includes('首')) return '入院/首程'
  if (raw.includes('查房') || raw.includes('病程')) return '病程查房'
  if (raw.includes('诊断')) return '诊断'
  if (raw.includes('检验')) return '检验'
  if (raw.includes('病理')) return '病理'
  if (raw.includes('影像') || raw.includes('检查')) return '影像'
  if (raw.includes('带药') || raw.includes('处方')) return '出院带药'
  return raw
}

function formatFullSourceValue(src: MaterialCoverageSource) {
  const label = src.status_label || defaultStatusLabel(src.status)
  if (src.status === 'available' && typeof src.count === 'number' && src.count > 0) {
    return `${src.count} 条 · ${label}`
  }
  return label
}

function formatSourceTooltip(src: MaterialCoverageSource) {
  const head = `${src.label}：${formatFullSourceValue(src)}`
  return src.basis ? `${head}（${src.basis}）` : head
}

function formatSourceValue(src: MaterialCoverageSource) {
  const label = src.status_label || defaultStatusLabel(src.status)
  if (src.status === 'available' && typeof src.count === 'number' && src.count > 0) {
    return `${src.count}条`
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
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.facts-ribbon {
  display: flex;
  align-items: center;
  gap: 8px 10px;
  min-height: 38px;
  padding: 5px 12px;
  border-radius: 13px;
  background: var(--mq-glass-fill, rgba(255, 255, 255, 0.78));
  backdrop-filter: blur(20px) saturate(160%);
  -webkit-backdrop-filter: blur(20px) saturate(160%);
  border: 1px solid var(--mq-glass-rim, rgba(255, 255, 255, 0.92));
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.9),
    0 2px 10px rgba(15, 23, 42, 0.04);
  min-width: 0;
}
.facts-ribbon__left {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.facts-ribbon__title {
  font-size: 12px;
  font-weight: 700;
  color: var(--mq-text-primary, #0f172a);
  white-space: nowrap;
}
.facts-ribbon__pills {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
}
.facts-src-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 23px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.04);
  border: 1px solid rgba(15, 23, 42, 0.06);
  font-size: 11px;
  white-space: nowrap;
  flex-shrink: 0;
}
.facts-src-pill.is-warn {
  background: var(--mq-warning-bg, rgba(217, 119, 6, 0.09));
  border-color: rgba(217, 119, 6, 0.22);
}
.facts-src-pill.is-err {
  background: var(--mq-danger-bg, rgba(220, 38, 38, 0.09));
  border-color: rgba(220, 38, 38, 0.22);
}
.facts-src-pill__name {
  color: var(--mq-text-secondary, #475569);
}
.facts-src-pill em {
  font-style: normal;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}
.facts-src-pill em.is-ok {
  color: var(--mq-text-primary, #0f172a);
}
.facts-src-pill em.is-warn {
  color: var(--mq-warning-text, #b45309);
}
.facts-src-pill em.is-err {
  color: var(--mq-danger-text, #c8202f);
}
.facts-src-pill em.is-muted {
  color: var(--mq-text-tertiary, #64748b);
  font-weight: 500;
}
.facts-ribbon__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.facts-btn {
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid rgba(15, 23, 42, 0.11);
  background: rgba(255, 255, 255, 0.88);
  color: var(--mq-text-primary, #0f172a);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: all 0.15s ease;
}
.facts-btn:hover:not(:disabled) {
  border-color: rgba(10, 108, 255, 0.35);
  color: var(--mq-brand-600, #0a6cff);
}
.facts-btn--ghost {
  background: rgba(15, 23, 42, 0.04);
  border-color: transparent;
  color: var(--mq-text-secondary, #475569);
}
.facts-btn--toggle {
  color: var(--mq-brand-600, #0a6cff);
  border-color: rgba(10, 108, 255, 0.22);
  background: rgba(10, 108, 255, 0.06);
}
.facts-btn--toggle.is-open {
  background: var(--mq-brand-600, #0a6cff);
  color: #ffffff;
  border-color: var(--mq-brand-600, #0a6cff);
}
.facts-btn--primary {
  background: var(--mq-brand-600, #0a6cff);
  color: #ffffff;
  border-color: var(--mq-brand-600, #0a6cff);
}
.facts-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.facts-banners {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.facts-banner {
  padding: 6px 12px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.5;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.facts-banner--info {
  background: rgba(10, 108, 255, 0.08);
  border: 1px solid rgba(10, 108, 255, 0.18);
  color: var(--mq-brand-700, #0052d4);
}
.facts-banner--warn {
  background: var(--mq-warning-bg, #fff7e8);
  border: 1px solid var(--mq-warning-border, #f3d49b);
  color: var(--mq-warning-text, #b45309);
}
.facts-banner__close {
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 11.5px;
  font-weight: 600;
  text-decoration: underline;
  cursor: pointer;
  padding: 0;
  white-space: nowrap;
}
.facts-drawer {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  padding: 10px;
  border-radius: 14px;
  background: var(--mq-glass-fill, rgba(255, 255, 255, 0.82));
  backdrop-filter: blur(20px) saturate(160%);
  border: 1px solid var(--mq-glass-rim, rgba(255, 255, 255, 0.92));
  box-shadow: var(--mq-glass-shadow, 0 8px 24px rgba(15, 23, 42, 0.06));
  max-height: 230px;
  overflow-y: auto;
}
.facts-card {
  padding: 10px 12px;
  border-radius: 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.facts-card h4 {
  margin: 0;
  font-size: 12px;
  font-weight: 700;
  color: var(--mq-text-secondary, #475569);
  display: flex;
  align-items: center;
  gap: 6px;
}
.facts-blk__r {
  margin-left: auto;
  font-weight: 500;
}
.facts-tag {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.06);
  color: var(--mq-text-secondary, #475569);
}
.facts-time {
  font-size: 11px;
  color: var(--mq-text-tertiary, #64748b);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.facts-dxl {
  margin: 0;
  padding-left: 1.45em;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--mq-text-primary, #0f172a);
}
.facts-dxl li::marker {
  color: var(--mq-text-tertiary, #64748b);
  font-variant-numeric: tabular-nums;
}
.facts-dxl li:first-child {
  font-weight: 600;
}
.facts-link {
  align-self: flex-start;
  border: 0;
  background: transparent;
  color: var(--mq-brand-600, #0a6cff);
  font-size: 11.5px;
  font-weight: 500;
  padding: 0;
  cursor: pointer;
}
.facts-link:hover {
  text-decoration: underline;
}
.facts-sub {
  font-size: 11px;
  color: var(--mq-text-tertiary, #64748b);
  line-height: 1.5;
  margin: 0;
}
.facts-empty {
  margin: 0;
  font-size: 12px;
  color: var(--mq-text-tertiary, #64748b);
  line-height: 1.5;
}
.facts-empty--warn {
  color: var(--mq-warning-text, #b45309);
}
.facts-trends-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.facts-trend {
  padding-top: 6px;
  border-top: 1px solid rgba(15, 23, 42, 0.06);
}
.facts-trend:first-child {
  border-top: 0;
  padding-top: 0;
}
.facts-trend__top {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.facts-trend__nm {
  font-weight: 600;
  color: var(--mq-text-primary, #0f172a);
  font-size: 12.5px;
}
.facts-trend__v {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--mq-text-secondary, #475569);
  font-variant-numeric: tabular-nums;
}
.facts-trend__layers {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 3px;
  font-size: 11px;
}
.facts-trend__layers > span {
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.05);
  color: var(--mq-text-secondary, #475569);
}
.facts-trend__dir.is-good {
  background: var(--mq-success-bg, #eefaf2);
  color: var(--mq-success-text, #15803d);
}
.facts-trend__ins {
  margin-left: auto;
}
.facts-trend__svg {
  display: block;
  width: 100%;
  height: 20px;
  margin-top: 3px;
}
.facts-sup-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.facts-sup-form__row {
  display: flex;
  gap: 6px;
}
.facts-sup-form select,
.facts-sup-form input {
  height: 26px;
  border: 1px solid rgba(15, 23, 42, 0.14);
  border-radius: 7px;
  padding: 0 8px;
  font-size: 11.5px;
  background: #ffffff;
  color: var(--mq-text-primary, #0f172a);
  min-width: 0;
  flex: 1;
}
.facts-sup-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.facts-sup-item {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 8px;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(15, 23, 42, 0.06);
  font-size: 11.5px;
}
.facts-sup-item__k {
  font-size: 10.5px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--mq-success-bg, #eefaf2);
  color: var(--mq-success-text, #15803d);
  align-self: start;
  white-space: nowrap;
}
.facts-sup-item__k.is-intent {
  background: var(--mq-warning-bg, #fff7e8);
  color: var(--mq-warning-text, #b45309);
}
.facts-sup-item__txt {
  color: var(--mq-text-primary, #0f172a);
  line-height: 1.45;
}
.facts-sup-item__sub {
  grid-column: 2;
  color: var(--mq-text-tertiary, #64748b);
  font-size: 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.facts-sup-item__rm {
  border: 0;
  background: transparent;
  color: var(--mq-danger-text, #c8202f);
  font-size: 11px;
  cursor: pointer;
  padding: 0;
}
@media (max-width: 1320px) {
  .facts-ribbon {
    flex-wrap: wrap;
    padding: 6px 10px;
  }
  .facts-ribbon__actions {
    margin-left: auto;
  }
}
@media (max-width: 1100px) {
  .facts-ribbon {
    flex-wrap: wrap;
  }
  .facts-drawer {
    grid-template-columns: 1fr;
    max-height: none;
  }
}
</style>
