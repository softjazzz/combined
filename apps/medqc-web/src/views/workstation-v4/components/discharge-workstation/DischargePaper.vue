<template>
  <div class="v2-paper-wrap" data-testid="discharge-paper">
    <h1 class="v2-paper__h1">出院记录</h1>

    <div class="v2-paper__meta" data-testid="paper-patient-meta">
      <div v-if="patientMeta?.name || strictAuthoritativeIdentity" data-testid="paper-meta-name">
        姓名 <b>{{ patientMeta?.name || '未提供' }}</b>
      </div>
      <div v-if="patientMeta?.sex || strictAuthoritativeIdentity" data-testid="paper-meta-sex">
        性别 <b>{{ patientMeta?.sex || '未提供' }}</b>
      </div>
      <div v-if="formattedAge || strictAuthoritativeIdentity" data-testid="paper-meta-age">
        年龄 <b>{{ formattedAge || '未提供' }}</b>
      </div>
      <div
        v-if="admissionIdentifier"
        :title="admissionIdentifier.text"
        :data-identifier-kind="admissionIdentifier.kind"
        data-testid="paper-meta-visit"
      >
        {{ admissionIdentifier.label }} <b>{{ admissionIdentifier.value }}</b>
      </div>
      <div data-testid="paper-meta-dept">
        科室 <b>{{ draft.department || patientMeta?.department || '未提供' }}</b>
      </div>
      <div data-testid="paper-meta-admission">
        入院 <b>{{ shortDate(draft.admission || patientMeta?.admission) || '未提供' }}</b>
      </div>
      <div data-testid="paper-meta-discharge">
        出院
        <b>{{
          shortDate(draft.discharge || patientMeta?.discharge) ||
          (draft.mode === 'inpatient' ? '在院未出院' : '尚未登记')
        }}</b>
      </div>
      <div v-if="stayDays > 0" data-testid="paper-meta-stay-days">
        住院天数 <b>{{ stayDays }}天</b>
      </div>
    </div>

    <!-- CSS flex + display:contents + order：视觉严格遵循临床病历标准顺序，同时保持 DOM 结构兼容原有单测契约 -->
    <div class="v2-paper__sections">
      <!-- 结构化核对区 3 栏：admission_dx (2), discharge_dx (4), medication (7) -->
      <div class="v2-group-contents" data-testid="structured-check-cards">
        <section
          v-for="field in structuredFields"
          :key="field.key"
          class="v2-sec field"
          :data-section="field.key"
          :style="{ order: CLINICAL_ORDER[field.key] ?? 9 }"
          :class="{
            'is-locked': field.locked,
            'is-focus': currentKey === field.key,
            'is-flash': highlightedSection === field.key,
          }"
          @focusin="emit('select-field', field)"
        >
          <div class="v2-sec__lb">
            <span class="v2-sec__title">{{ field.title }}</span>
            <small v-if="field.locked">{{
              field.source || (field.key === 'medication' ? '处方' : '诊断登记')
            }}</small>
            <small v-else-if="field.key === 'medication'" class="is-warn-txt">{{
              medicationLabel
            }}</small>
            <small v-else-if="!values[field.key]?.trim()" class="is-warn-txt">{{
              field.key === 'discharge_dx' && draft.mode === 'inpatient' ? '待核定' : '待补录'
            }}</small>

            <div class="v2-sec__tools">
              <button
                v-if="field.locked && field.key !== 'medication' && draft.can_review"
                type="button"
                class="v2-tool"
                :data-testid="`toggle-diff-note-${field.key}`"
                @click="toggleNote(field.key)"
              >
                {{
                  openNoteKeys[field.key]
                    ? '收起备注'
                    : diffNotes[field.key]
                      ? '差异备注'
                      : '提差异'
                }}
              </button>
              <button
                v-if="canExportReviewed && output"
                type="button"
                class="v2-tool"
                :data-testid="`copy-section-${field.key}`"
                @click="emit('copy-section', field)"
              >
                复制
              </button>
              <button
                type="button"
                class="v2-tool structured-source"
                :data-testid="`structured-source-${field.key}`"
                @click="emit('focus-field', field)"
              >
                {{
                  field.source ||
                  (field.evidence.length ? `${field.evidence.length} 条依据` : '来源')
                }}
              </button>
            </div>
          </div>

          <div class="v2-sec__bd">
            <!-- 锁定诊断或处方 -->
            <template v-if="field.locked">
              <ol
                v-if="field.key !== 'medication' && splitDxLines(field.text).length > 1"
                class="v2-dx"
                :data-testid="`locked-value-${field.key}`"
              >
                <li v-for="(line, idx) in splitDxLines(field.text)" :key="`${field.key}-${idx}`">
                  {{ line }}
                </li>
              </ol>
              <p v-else class="v2-locked-p" :data-testid="`locked-value-${field.key}`">
                {{ field.text }}
              </p>

              <div
                v-if="field.key !== 'medication' && openNoteKeys[field.key]"
                class="v2-diff-note"
                :data-testid="`diff-note-box-${field.key}`"
              >
                <span>锁定诊断原文不可直接修改，以下差异备注仅作复核留痕：</span>
                <input
                  type="text"
                  :value="diffNotes[field.key] || ''"
                  :disabled="busy || !draft.can_review"
                  :aria-label="`${field.title}差异备注`"
                  placeholder="记录与 HIS 诊断的差异说明…"
                  @input="
                    emit('update-diff-note', field.key, ($event.target as HTMLInputElement).value)
                  "
                />
              </div>
            </template>

            <!-- 未锁定出院带药 -->
            <template v-else-if="field.key === 'medication'">
              <p v-if="decision === 'none'" class="v2-med-confirmed">
                本次无出院带药
                <span>（医生已明确确认）</span>
              </p>
              <p v-else>
                <button type="button" class="v2-todo-token" @click="emit('open-medication-check')">
                  【待核实：暂未取得可用处方，请前往右侧核对】
                </button>
              </p>
            </template>

            <!-- 未锁定诊断 -->
            <Input.TextArea
              v-else
              class="v2-editor paper-editor"
              :value="values[field.key]"
              :aria-label="field.title"
              :disabled="busy || !draft.can_review"
              :maxlength="20000"
              :auto-size="{ minRows: 2, maxRows: 8 }"
              placeholder="未提取到明确诊断，请按病程核定补录"
              @update:value="emit('edit', field.key, $event)"
            />
          </div>
        </section>
      </div>

      <!-- 正文章节 4 栏：entry (1), course (3), condition (5), advice (6) -->
      <div class="v2-group-contents" data-testid="prose-editor-group">
        <section
          v-for="field in proseFields"
          :key="field.key"
          class="v2-sec field"
          :data-section="field.key"
          :style="{ order: CLINICAL_ORDER[field.key] ?? 9 }"
          :class="{
            'is-locked': field.locked,
            'is-focus': currentKey === field.key || focusedProseKey === field.key,
            'is-flash': highlightedSection === field.key,
          }"
          @focusin="handleProseFocus(field)"
          @click="handleProseFocus(field)"
        >
          <div class="v2-sec__lb">
            <span class="v2-sec__title">{{ field.title }}</span>
            <small
              v-if="field.key === 'advice' && adviceAllBlocked"
              class="is-warn-txt"
              data-testid="advice-blocked-badge"
            >
              {{ adviceBlocked ? '已拦截 · 需补录' : '全部拦截 · 请补录' }}
            </small>
            <small
              v-else-if="field.key === 'advice' && adviceUnverifiedCount > 0"
              class="is-warn-txt"
            >
              已拦截 {{ adviceUnverifiedCount }} 条
            </small>
            <small
              v-else-if="field.key === 'course' && !courseTimelineStale && pendingEventsCount > 0"
              class="is-warn-txt"
            >
              待核对 {{ pendingEventsCount }} 项事件
            </small>
            <small v-else-if="values[field.key] !== field.text" class="is-edited-txt">
              已修改
            </small>

            <div class="v2-sec__tools">
              <button
                v-if="draft.can_review && !field.locked"
                type="button"
                class="v2-tool v2-tool--ai"
                :disabled="busy"
                :data-testid="`ai-revise-btn-${field.key}`"
                @click.stop="emit('open-revise-drawer', field)"
              >
                ✦ AI 改写
              </button>
              <button
                v-if="draft.can_review && canUndoField(field.key)"
                type="button"
                class="v2-tool"
                :disabled="busy"
                :data-testid="`section-undo-btn-${field.key}`"
                @click.stop="emit('undo-field', field.key)"
              >
                撤销
              </button>
              <button
                v-if="canExportReviewed && output"
                type="button"
                class="v2-tool"
                :data-testid="`copy-section-${field.key}`"
                @click.stop="emit('copy-section', field)"
              >
                复制
              </button>
              <button type="button" class="v2-tool source" @click.stop="emit('focus-field', field)">
                {{ field.evidence.length ? `${field.evidence.length} 条依据` : '核对来源' }}
              </button>
            </div>
          </div>

          <div class="v2-sec__bd">
            <div
              v-if="field.key === 'course' && lastCourseAppendUndo"
              class="v2-inline-notice"
              data-testid="course-append-undo-bar"
            >
              <span>已补入「{{ lastCourseAppendUndo.label }}」，原自检与带药确认已重置。</span>
              <button
                type="button"
                class="v2-inline-link"
                data-testid="course-append-undo-btn"
                @click="emit('undo-course-append')"
              >
                撤销本次补入
              </button>
            </div>

            <div
              v-if="field.key === 'advice' && adviceBlocked"
              class="v2-todo-banner"
              data-testid="advice-blocked-banner"
            >
              <span>【待补充：出院医嘱】{{ adviceBlockedText }}</span>
            </div>

            <p v-if="field.locked" class="v2-locked-p">
              {{ field.text }}
            </p>
            <Input.TextArea
              v-else
              class="v2-editor paper-editor"
              :value="values[field.key]"
              :aria-label="field.title"
              :disabled="busy || !draft.can_review"
              :maxlength="20000"
              :auto-size="{ minRows: 2, maxRows: 16 }"
              :placeholder="
                field.key === 'advice'
                  ? '【待补充：出院医嘱 — 请对照末次病程补写】'
                  : '未提取到明确依据，请核对后补录'
              "
              @update:value="emit('edit', field.key, $event)"
              @select="emit('capture-selection', field.key, $event)"
              @mouseup="emit('capture-selection', field.key, $event)"
            />

            <!-- 段落级文献角标（悬停看原文摘录，点击右侧定位） -->
            <div
              v-if="field.evidence && field.evidence.length"
              class="v2-cites"
              aria-label="本段原文依据角标"
            >
              <span class="v2-cites__lbl">依据</span>
              <sup
                v-for="(ev, idx) in field.evidence.slice(0, 8)"
                :key="`${field.key}-ev-${idx}`"
                class="v2-cite"
                :title="`${ev.title || ev.document_type} ${ev.time || ''}`"
                @mouseenter="showCitePopover(ev, $event)"
                @mouseleave="scheduleHidePopover"
                @click.stop="emit('open-evidence', { field, evidence: ev })"
                >{{ idx + 1 }}</sup
              >
              <span
                v-if="field.evidence.length > 8"
                class="v2-cites__more"
                @click.stop="emit('focus-field', field)"
                >+{{ field.evidence.length - 8 }}</span
              >
            </div>

            <!-- 底部命令栏触发的就地 Diff 对比卡 -->
            <div
              v-if="inlineDiff && inlineDiff.fieldKey === field.key"
              class="v2-diffbox"
              data-testid="inline-command-diffbox"
            >
              <div class="v2-diffbox__head">
                <span>「{{ inlineDiff.instruction }}」· 仅改写本段</span>
                <span
                  v-if="
                    inlineDiff.result.requires_manual_overwrite_confirm ||
                    inlineDiff.result.touched_manual_ranges?.length
                  "
                  class="v2-diffbox__warn"
                  >将触及你的手工修改</span
                >
              </div>
              <div class="v2-diffbox__body">
                <template v-for="(seg, idx) in inlineDiff.result.diff_ops" :key="idx">
                  <del v-if="seg.op === 'delete'">{{ seg.text }}</del>
                  <ins v-else-if="seg.op === 'insert'">{{ seg.text }}</ins>
                  <span v-else>{{ seg.text }}</span>
                </template>
              </div>
              <label
                v-if="
                  inlineDiff.result.requires_manual_overwrite_confirm ||
                  inlineDiff.result.touched_manual_ranges?.length
                "
                class="v2-diffbox__guard"
              >
                <input
                  type="checkbox"
                  :checked="inlineDiffAllowManual"
                  data-testid="inline-diff-allow-manual"
                  @change="
                    emit(
                      'update:inlineDiffAllowManual',
                      ($event.target as HTMLInputElement).checked,
                    )
                  "
                />
                我确认允许覆盖上述手工修改区间
              </label>
              <div class="v2-diffbox__actions">
                <button
                  type="button"
                  class="v2-dbtn v2-dbtn--ghost"
                  data-testid="inline-diff-discard"
                  @click="emit('discard-inline-diff')"
                >
                  放弃
                </button>
                <button
                  type="button"
                  class="v2-dbtn v2-dbtn--primary"
                  :disabled="
                    (inlineDiff.result.requires_manual_overwrite_confirm ||
                      Boolean(inlineDiff.result.touched_manual_ranges?.length)) &&
                    !inlineDiffAllowManual
                  "
                  data-testid="inline-diff-adopt"
                  @click="emit('adopt-inline-diff')"
                >
                  采用
                </button>
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>

    <p class="v2-paper__footnote" data-testid="draft-persistence-notice">
      AI
      辅助生成，仅供参考，须经主管医师审核确认。草稿按本人及本次住院隔离自动暂存至本机服务端运行期草稿库，关闭窗口后可恢复；重新生成、审核通过后重新编辑或切换账号时按版本规则更新，暂存不替代正式病历提交。
    </p>

    <!-- 文献角标悬停原文浮窗 -->
    <Teleport to="body">
      <div
        v-if="hoverCite"
        class="v2-cite-pop"
        :style="{ left: `${hoverCite.left}px`, top: `${hoverCite.top}px` }"
        @mouseenter="cancelHidePopover"
        @mouseleave="scheduleHidePopover"
      >
        <div class="v2-cite-pop__head">
          <span class="v2-cite-pop__doc">{{
            hoverCite.evidence.title || hoverCite.evidence.document_type || '病历原文'
          }}</span>
          <span class="v2-cite-pop__tm">{{ hoverCite.evidence.time }}</span>
        </div>
        <blockquote>{{ hoverCite.evidence.quote || '（无摘录，点击查看来源）' }}</blockquote>
      </div>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { Input } from 'ant-design-vue'
import type {
  CheckRequest,
  DischargeDraft,
  DraftField,
  Evidence,
  ProseFieldKey,
  ReviseSectionResult,
  ReviewOutput,
} from '@/services/discharge-records'

import { resolveAdmissionIdentifierDisplay } from '../../utils/patientAdmissionIdentifier'

export interface PaperPatientMeta {
  name?: string
  sex?: string
  age?: string | number
  inpatNo?: string | null
  visitId?: string | null
  department?: string
  admission?: string
  discharge?: string
  stayDays?: number | null
}

const CLINICAL_ORDER: Record<string, number> = {
  entry: 1,
  admission_dx: 2,
  course: 3,
  discharge_dx: 4,
  condition: 5,
  advice: 6,
  medication: 7,
}

const STRUCTURED_ORDER = ['admission_dx', 'discharge_dx', 'medication']

const props = withDefaults(
  defineProps<{
    draft: DischargeDraft
    proseFields: DraftField[]
    values: Record<string, string>
    patientMeta?: PaperPatientMeta | null
    strictAuthoritativeIdentity?: boolean
    currentKey?: string
    focusedProseKey?: ProseFieldKey
    highlightedSection?: string
    medicationLabel: string
    decision: CheckRequest['medication_decision']
    canExportReviewed?: boolean
    output?: ReviewOutput
    diffNotes: Record<string, string>
    busy?: boolean
    adviceBlocked?: boolean
    adviceAllBlocked?: boolean
    adviceUnverifiedCount?: number
    adviceBlockedText?: string
    courseTimelineStale?: boolean
    pendingEventsCount?: number
    lastCourseAppendUndo?: { previous: string; label: string } | null
    canUndoField: (key: string) => boolean
    inlineDiff?: {
      fieldKey: ProseFieldKey
      instruction: string
      result: ReviseSectionResult
    } | null
    inlineDiffAllowManual?: boolean
  }>(),
  {
    patientMeta: null,
    strictAuthoritativeIdentity: false,
    currentKey: '',
    focusedProseKey: 'course',
    highlightedSection: '',
    canExportReviewed: false,
    output: undefined,
    busy: false,
    adviceBlocked: false,
    adviceAllBlocked: false,
    adviceUnverifiedCount: 0,
    adviceBlockedText: '',
    courseTimelineStale: false,
    pendingEventsCount: 0,
    lastCourseAppendUndo: null,
    inlineDiff: null,
    inlineDiffAllowManual: false,
  },
)

const emit = defineEmits<{
  edit: [key: string, value: string]
  'select-field': [field: DraftField]
  'focus-field': [field: DraftField]
  'focus-prose': [key: ProseFieldKey]
  'open-medication-check': []
  'update-diff-note': [key: string, note: string]
  'copy-section': [field: DraftField]
  'open-revise-drawer': [field: DraftField]
  'undo-field': [key: string]
  'undo-course-append': []
  'capture-selection': [key: string, event: Event]
  'open-evidence': [payload: { field: DraftField; evidence: Evidence }]
  'update:inlineDiffAllowManual': [value: boolean]
  'adopt-inline-diff': []
  'discard-inline-diff': []
}>()

const openNoteKeys = reactive<Record<string, boolean>>({})
const hoverCite = ref<{ evidence: Evidence; left: number; top: number } | null>(null)
let hidePopoverTimer: number | undefined

const structuredFields = computed(() =>
  STRUCTURED_ORDER.map((k) => props.draft.fields.find((f) => f.key === k)).filter(
    (f): f is DraftField => Boolean(f),
  ),
)

const formattedAge = computed(() => {
  const raw = props.patientMeta?.age
  if (raw === undefined || raw === null) return ''
  const text = String(raw).trim()
  if (!text) return ''
  return /^\d+(?:\.\d+)?$/.test(text) ? `${text}岁` : text
})

const stayDays = computed(() => {
  if (typeof props.patientMeta?.stayDays === 'number' && props.patientMeta.stayDays > 0) {
    return props.patientMeta.stayDays
  }
  const adm = props.draft.admission || props.patientMeta?.admission || ''
  const dis = props.draft.discharge || props.patientMeta?.discharge || ''
  if (!adm || !dis) return 0
  const t1 = Date.parse(adm.replace(' ', 'T'))
  const t2 = Date.parse(dis.replace(' ', 'T'))
  if (!Number.isFinite(t1) || !Number.isFinite(t2) || t2 < t1) return 0
  return Math.max(1, Math.round((t2 - t1) / 86400000))
})

const admissionIdentifier = computed(() =>
  resolveAdmissionIdentifierDisplay({
    inpatNo: props.patientMeta?.inpatNo,
    visitId: props.patientMeta?.visitId,
  }),
)

function shortDate(raw?: string) {
  if (!raw) return ''
  const m = raw.trim().match(/^(\d{4}-\d{2}-\d{2})/)
  return m ? m[1] : raw
}

function splitDxLines(text?: string): string[] {
  const clean = (text || '').trim()
  if (!clean) return []
  const byNewline = clean
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (byNewline.length > 1) return byNewline.map((l) => l.replace(/^\d{1,2}[、.．]\s*/, ''))
  const bySemi = clean
    .split(/[；;]/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (bySemi.length > 1) return bySemi.map((l) => l.replace(/^\d{1,2}[、.．]\s*/, ''))
  return [clean]
}

function toggleNote(key: string) {
  openNoteKeys[key] = !openNoteKeys[key]
}

function handleProseFocus(field: DraftField) {
  emit('select-field', field)
  if (
    field.key === 'entry' ||
    field.key === 'course' ||
    field.key === 'condition' ||
    field.key === 'advice'
  ) {
    emit('focus-prose', field.key)
  }
}

function showCitePopover(evidence: Evidence, event: MouseEvent) {
  if (hidePopoverTimer) window.clearTimeout(hidePopoverTimer)
  const target = event.currentTarget as HTMLElement | null
  if (!target) return
  const rect = target.getBoundingClientRect()
  const left = Math.max(12, Math.min(rect.left - 20, window.innerWidth - 360))
  const estimatedHeight = 128
  const top =
    rect.bottom + 8 + estimatedHeight < window.innerHeight - 16
      ? rect.bottom + 8
      : Math.max(12, rect.top - estimatedHeight - 8)
  hoverCite.value = { evidence, left, top }
}

function cancelHidePopover() {
  if (hidePopoverTimer) window.clearTimeout(hidePopoverTimer)
}

function scheduleHidePopover() {
  hidePopoverTimer = window.setTimeout(() => {
    hoverCite.value = null
  }, 160)
}
</script>

<style scoped>
.v2-paper-wrap {
  font-family: 'Songti SC', 'Noto Serif SC', 'Source Han Serif SC', 'SimSun', Georgia, serif;
  font-size: 15px;
  line-height: 1.95;
  color: #1b1f24;
}
.v2-paper__h1 {
  text-align: center;
  font-size: 21px;
  letter-spacing: 0.3em;
  padding-left: 0.3em;
  font-weight: 700;
  margin: 0 0 18px;
  color: #1b1f24;
}
.v2-paper__meta {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 4px 14px;
  font-family: var(--mq-font-family, 'PingFang SC', 'Microsoft YaHei UI', system-ui, sans-serif);
  font-size: 12.5px;
  color: #4a5260;
  padding-bottom: 14px;
  margin-bottom: 6px;
  border-bottom: 1.5px solid #1b1f24;
}
.v2-paper__meta > div {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.v2-paper__meta > div[data-testid='paper-meta-visit'] {
  white-space: normal;
  overflow: visible;
  text-overflow: clip;
  overflow-wrap: anywhere;
}
.v2-paper__meta b {
  font-weight: 500;
  color: #1b1f24;
  font-variant-numeric: tabular-nums;
}
.v2-paper__sections {
  display: flex;
  flex-direction: column;
}
.v2-group-contents {
  display: contents;
}
.v2-sec {
  display: grid;
  grid-template-columns: 90px minmax(0, 1fr);
  gap: 0 14px;
  padding: 12px 10px;
  margin: 0 -10px;
  border-top: 1px solid rgba(17, 24, 39, 0.08);
  border-radius: 6px;
  transition: background-color 0.2s ease;
}
.v2-sec[data-section='entry'] {
  border-top: 0;
}
.v2-sec.is-flash {
  background: rgba(10, 108, 255, 0.07);
}
.v2-sec__lb {
  font-family: var(--mq-font-family, 'PingFang SC', 'Microsoft YaHei UI', system-ui, sans-serif);
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  padding-top: 2px;
}
.v2-sec__title {
  font-weight: 600;
  font-size: 13.5px;
  line-height: 1.7;
  color: #1b1f24;
}
.v2-sec.is-focus .v2-sec__title {
  color: #0a6cff;
}
.v2-sec__lb small {
  font-weight: 400;
  font-size: 11px;
  color: #8a93a1;
  line-height: 1.4;
}
.v2-sec__lb small.is-warn-txt {
  color: #b45309;
}
.v2-sec__lb small.is-edited-txt {
  color: #0a6cff;
}
.v2-sec__tools {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  margin-top: 6px;
  opacity: 0;
  transition: opacity 0.15s ease;
}
.v2-sec:hover .v2-sec__tools,
.v2-sec:focus-within .v2-sec__tools,
.v2-sec.is-focus .v2-sec__tools {
  opacity: 1;
}
.v2-tool {
  border: 0;
  background: #ffffff;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.12);
  color: #4a5260;
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 5px;
  cursor: pointer;
  white-space: nowrap;
}
.v2-tool:hover:not(:disabled) {
  color: #0a6cff;
  box-shadow: 0 0 0 1px #0a6cff;
}
.v2-tool--ai {
  color: #0a6cff;
  background: rgba(10, 108, 255, 0.05);
  box-shadow: 0 0 0 1px rgba(10, 108, 255, 0.22);
}
.v2-sec__bd {
  min-width: 0;
}
.v2-sec.is-locked .v2-sec__bd {
  background: #f7f8fa;
  border-radius: 5px;
  padding: 4px 12px;
  margin-left: -12px;
}
.v2-dx {
  margin: 0;
  padding-left: 1.55em;
}
.v2-dx li::marker {
  color: #4a5260;
  font-variant-numeric: tabular-nums;
}
.v2-locked-p {
  margin: 0;
  white-space: pre-wrap;
}
.v2-med-confirmed {
  margin: 0;
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 13px;
  color: #1b1f24;
}
.v2-med-confirmed span {
  color: #8a93a1;
}
.v2-todo-token {
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 13px;
  color: #b45309;
  background: #fff7e8;
  border: 1px dashed #f3d49b;
  border-radius: 5px;
  padding: 3px 10px;
  cursor: pointer;
  text-align: left;
}
.v2-todo-banner {
  margin: 0 0 6px;
  padding: 6px 10px;
  border-radius: 6px;
  background: #fff7e8;
  border: 1px dashed #f3d49b;
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 12px;
  color: #b45309;
  line-height: 1.55;
}
.v2-inline-notice {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 0 0 6px;
  padding: 6px 10px;
  border-radius: 6px;
  background: #eefaf2;
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 12px;
  color: #15803d;
}
.v2-inline-link {
  border: 0;
  background: transparent;
  color: #0a6cff;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}
.v2-diff-note {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: #ffffff;
  border: 1px solid rgba(17, 24, 39, 0.1);
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 12px;
  color: #8a93a1;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.v2-diff-note input {
  height: 30px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid rgba(17, 24, 39, 0.15);
  font-size: 12.5px;
  color: #1b1f24;
  background: #f7f8fa;
}

/* 无边框纸面编辑器：平时如纸面排印，悬停/聚焦显露细框 */
.v2-editor :deep(textarea.ant-input),
:deep(.v2-editor.ant-input) {
  font-family: 'Songti SC', 'Noto Serif SC', 'Source Han Serif SC', 'SimSun', Georgia, serif;
  font-size: 15px;
  line-height: 1.95;
  color: #1b1f24;
  background: transparent;
  border: 1px solid transparent;
  border-radius: 5px;
  padding: 2px 6px;
  margin: -2px -6px;
  width: calc(100% + 12px);
  box-shadow: none;
  transition:
    border-color 0.15s ease,
    box-shadow 0.15s ease,
    background-color 0.15s ease;
}
.v2-editor :deep(textarea.ant-input:hover:not(:disabled)),
:deep(.v2-editor.ant-input:hover:not(:disabled)) {
  border-color: rgba(17, 24, 39, 0.15);
}
.v2-editor :deep(textarea.ant-input:focus),
:deep(.v2-editor.ant-input:focus) {
  border-color: rgba(10, 108, 255, 0.45);
  background: #ffffff;
  box-shadow: 0 0 0 2px rgba(10, 108, 255, 0.14);
}
.v2-editor :deep(textarea.ant-input:disabled),
:deep(.v2-editor.ant-input:disabled) {
  color: #1b1f24;
  background: transparent;
  cursor: default;
}

/* 段落级文献角标 */
.v2-cites {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
  font-family: var(--mq-font-family, system-ui, sans-serif);
}
.v2-cites__lbl {
  font-size: 11px;
  color: #8a93a1;
}
.v2-cite {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 3px;
  background: rgba(10, 108, 255, 0.08);
  color: #0a6cff;
  font-size: 10px;
  font-weight: 600;
  cursor: pointer;
  user-select: none;
  top: 0;
  transition:
    background-color 0.12s ease,
    color 0.12s ease;
}
.v2-cite:hover {
  background: #0a6cff;
  color: #ffffff;
}
.v2-cites__more {
  font-size: 11px;
  color: #0a6cff;
  cursor: pointer;
}

/* 命令栏就地 Diff 卡片 */
.v2-diffbox {
  margin-top: 10px;
  font-family: var(--mq-font-family, system-ui, sans-serif);
  background: #fbfcff;
  box-shadow: 0 0 0 1px rgba(10, 108, 255, 0.22);
  border-radius: 8px;
  padding: 10px 12px;
}
.v2-diffbox__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: #8a93a1;
}
.v2-diffbox__warn {
  color: #b45309;
  background: #fff7e8;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 11px;
}
.v2-diffbox__body {
  font-family: 'Songti SC', 'Noto Serif SC', 'SimSun', serif;
  font-size: 14px;
  line-height: 1.85;
  margin-top: 6px;
  white-space: pre-wrap;
}
.v2-diffbox__body del {
  color: #c8202f;
  background: #fff1f2;
}
.v2-diffbox__body ins {
  color: #15803d;
  background: #eefaf2;
  text-decoration: none;
}
.v2-diffbox__guard {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  font-size: 12px;
  color: #b45309;
}
.v2-diffbox__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 8px;
}
.v2-dbtn {
  height: 26px;
  padding: 0 10px;
  border-radius: 6px;
  border: 0;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.v2-dbtn--ghost {
  background: transparent;
  color: #4a5260;
}
.v2-dbtn--ghost:hover {
  background: #f2f3f5;
}
.v2-dbtn--primary {
  background: #0a6cff;
  color: #ffffff;
}
.v2-dbtn--primary:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.v2-paper__footnote {
  margin: 22px 0 0;
  padding-top: 12px;
  border-top: 1px solid rgba(17, 24, 39, 0.08);
  font-family: var(--mq-font-family, system-ui, sans-serif);
  font-size: 11.5px;
  line-height: 1.55;
  color: #8a93a1;
}
@media (max-width: 1360px) {
  .v2-sec {
    grid-template-columns: 78px minmax(0, 1fr);
  }
}
</style>

<style>
.v2-cite-pop {
  position: fixed;
  z-index: 2000;
  width: 340px;
  background: #ffffff;
  border-radius: 10px;
  padding: 12px 14px;
  box-shadow:
    0 0 0 1px rgba(17, 24, 39, 0.08),
    0 14px 36px rgba(17, 24, 39, 0.14);
  font-family: 'PingFang SC', 'Microsoft YaHei UI', system-ui, sans-serif;
  font-size: 12px;
  color: #1b1f24;
}
.v2-cite-pop__head {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.v2-cite-pop__doc {
  font-weight: 600;
}
.v2-cite-pop__tm {
  color: #8a93a1;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.v2-cite-pop blockquote {
  margin: 8px 0 0;
  padding: 6px 10px;
  border-left: 2px solid #0a6cff;
  background: rgba(10, 108, 255, 0.06);
  font-size: 12px;
  line-height: 1.65;
  border-radius: 0 4px 4px 0;
  max-height: 140px;
  overflow-y: auto;
  white-space: pre-wrap;
}
</style>
