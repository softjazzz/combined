<template>
  <div
    class="prep-sheet"
    data-testid="in-paper-prepare-sheet"
  >
    <h2>起草前确认</h2>
    <p class="prep-lead">
      核对一次，AI 按这些信息起草。诊断和带药直接取自系统，AI 只写四段正文并标注出处。
    </p>

    <!-- 1. 本次住院资料 -->
    <div class="prep-step">
      <span class="prep-step__n">1</span>
      <div>
        <h3>
          本次住院资料
          <small v-if="coverage?.refreshed_at">截至 {{ shortRefreshedAt }}</small>
        </h3>
        <div
          v-if="coverage?.sources?.length"
          class="prep-srcgrid"
        >
          <div
            v-for="src in coverage.sources"
            :key="src.source_key"
            :class="{ 'is-warn': isWarnStatus(src.status) }"
            :title="src.basis || ''"
          >
            <b>{{ src.label }}</b>
            <span>
              <template v-if="src.status === 'available' && typeof src.count === 'number'">
                {{ src.count }} 份 · 已获取
              </template>
              <template v-else>
                {{ src.status_label || src.status }}
              </template>
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- 2. 诊断确认 -->
    <div class="prep-step">
      <span class="prep-step__n">2</span>
      <div>
        <h3>
          诊断
          <small>调整仅影响本份草稿，不修改 HIS 原始诊断</small>
        </h3>
        <div class="prep-dx2">
          <div
            v-for="dx in diagnosisCards"
            :key="dx.key"
            class="prep-dxbox"
            :data-testid="`prep-dx-${dx.key}`"
          >
            <div class="prep-dxbox__t">
              <span>{{ dx.title }} · {{ dx.lines.length }} 条</span>
              <span class="prep-dxbox__r">{{ dx.locked ? (dx.source || '诊断登记 · 已锁定') : '草稿可调整' }}</span>
            </div>

            <template v-if="dx.locked">
              <div
                v-for="(line, idx) in dx.expanded ? dx.lines : dx.lines.slice(0, 5)"
                :key="`${dx.key}-${idx}`"
                class="prep-dxrow"
              >
                <span class="prep-dxrow__no">{{ idx + 1 }}</span>
                <span class="prep-dxrow__txt">{{ line }}</span>
                <span
                  v-if="idx === 0"
                  class="prep-dxrow__main"
                >主要诊断</span>
              </div>
              <button
                v-if="dx.lines.length > 5"
                type="button"
                class="prep-more"
                @click="toggleExpand(dx.key)"
              >
                {{ dx.expanded ? '收起' : `展开其余 ${dx.lines.length - 5} 条` }}
              </button>
              <p
                v-if="!dx.lines.length"
                class="prep-note"
              >
                （未获取）
              </p>
            </template>

            <template v-else>
              <div
                v-if="editableDxLines[dx.key]?.length > 1"
                class="prep-dx-reorder"
              >
                <div
                  v-for="(line, idx) in editableDxLines[dx.key]"
                  :key="`${dx.key}-ed-${idx}`"
                  class="prep-dxrow"
                >
                  <span class="prep-dxrow__no">{{ idx + 1 }}</span>
                  <span class="prep-dxrow__txt">{{ line }}</span>
                  <span
                    v-if="idx === 0"
                    class="prep-dxrow__main"
                  >主要诊断</span>
                  <span class="prep-dxrow__mv">
                    <button
                      type="button"
                      title="上移"
                      :disabled="idx === 0"
                      @click="moveDxLine(dx.key, idx, -1)"
                    >↑</button>
                    <button
                      type="button"
                      title="下移"
                      :disabled="idx === editableDxLines[dx.key].length - 1"
                      @click="moveDxLine(dx.key, idx, 1)"
                    >↓</button>
                  </span>
                </div>
              </div>
              <textarea
                :value="dxOverrides[dx.key] ?? dx.text"
                rows="3"
                :aria-label="`起草前确认-${dx.title}`"
                :data-testid="`prep-dx-input-${dx.key}`"
                placeholder="未提取到明确诊断，请按病程核定填写（每行一条）"
                @input="updateOverride(dx.key, ($event.target as HTMLTextAreaElement).value)"
              />
            </template>
          </div>
        </div>
      </div>
    </div>

    <!-- 3. 出院带药 -->
    <div class="prep-step">
      <span class="prep-step__n">3</span>
      <div>
        <h3>出院带药</h3>
        <div
          v-if="prescriptionStatus === 'available'"
          class="prep-med prep-med--ok"
        >
          已锁定有效出院处方，起草后自动带入并进入处方四要素核对。
        </div>
        <div
          v-else-if="prescriptionStatus === 'empty'"
          class="prep-med prep-med--warn"
        >
          系统查无出院处方。起草后需由主管医师确认“本次无出院带药”并写明核实依据；若实际有带药，请先在 HIS 开具再重新读取。
        </div>
        <div
          v-else
          class="prep-med prep-med--err"
        >
          处方来源状态未知或查询失败，起草后审核前须先解决来源问题，不能直接确认无带药。
        </div>
      </div>
    </div>

    <!-- 4. 写法与补充（严格分栏，取消统一豁免） -->
    <div class="prep-step">
      <span class="prep-step__n">4</span>
      <div>
        <h3>
          写法与补充
          <small>两栏作用不同</small>
        </h3>
        <div class="prep-two">
          <div>
            <div class="prep-lbl">
              写作要求 <span class="prep-tag">只改措辞和侧重，不新增事实</span>
            </div>
            <textarea
              v-model="writingInstructions"
              rows="3"
              maxlength="500"
              data-testid="prep-writing-instructions-input"
              placeholder="例如：诊疗经过按时间顺序分段，突出抗感染过程，控制在 300 字以内"
            />
            <div class="prep-select-row">
              <label v-if="styleItems.length">
                <span>科室写法</span>
                <select
                  :value="effectiveStyleKey"
                  :disabled="busy"
                  data-testid="prep-style-select"
                  @change="emit('update:selectedStyleKey', ($event.target as HTMLSelectElement).value)"
                >
                  <option value="">默认标准写法</option>
                  <option
                    v-for="item in styleItems"
                    :key="item.key"
                    :value="item.key"
                  >
                    {{ item.display_name }}{{ item.is_default ? '（推荐）' : '' }}
                  </option>
                </select>
              </label>
              <label>
                <span>起草模型</span>
                <select
                  :value="selectedModel"
                  :disabled="busy"
                  data-testid="prep-model-select"
                  @change="emit('update:selectedModel', ($event.target as HTMLSelectElement).value as DischargeModel | '')"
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
            </div>
          </div>

          <div>
            <div class="prep-lbl">
              医生补充事实 <span class="prep-tag">逐条确认，可不附原文</span>
            </div>
            <div
              v-if="supplements.length"
              class="prep-sup-list"
              data-testid="prep-supplement-list"
            >
              <div
                v-for="(item, idx) in supplements"
                :key="`${item.category}-${idx}`"
                class="prep-sup-item"
              >
                <span
                  class="prep-sup-item__k"
                  :class="{ 'is-intent': item.category === 'pending_intent' }"
                >
                  {{ item.category === 'doctor_confirmed_fact' ? '确认事实' : '待确认意向' }}
                </span>
                <span class="prep-sup-item__txt">{{ item.text }}</span>
                <button
                  type="button"
                  class="prep-sup-item__rm"
                  @click="removeSupplement(idx)"
                >
                  移除
                </button>
              </div>
            </div>
            <div class="prep-sup-add">
              <select
                v-model="newCategory"
                aria-label="起草前补充类别"
                data-testid="prep-supplement-category"
              >
                <option value="doctor_confirmed_fact">确认事实</option>
                <option value="pending_intent">待确认意向</option>
              </select>
              <select
                v-model="newField"
                aria-label="起草前补充章节"
                data-testid="prep-supplement-field"
              >
                <option value="advice">出院医嘱</option>
                <option value="course">诊疗经过</option>
                <option value="condition">出院情况</option>
                <option value="entry">入院情况</option>
              </select>
            </div>
            <div class="prep-sup-add">
              <input
                v-model="newText"
                type="text"
                maxlength="300"
                data-testid="prep-supplement-input"
                placeholder="例如：出院后 2 周骨科门诊复查 X 线"
                @keydown.enter.prevent="addSupplement"
              >
              <button
                type="button"
                class="prep-btn"
                :disabled="!newText.trim()"
                data-testid="prep-add-supplement-btn"
                @click="addSupplement"
              >
                添加
              </button>
            </div>
            <div class="prep-note">
              “待确认意向”会保留“拟/考虑”等语气，不会被写成已执行。
            </div>
          </div>
        </div>
      </div>
    </div>

    <div
      v-if="identityBlockReason && selectedModel"
      class="prep-med prep-med--err"
      data-testid="prep-identity-block-alert"
    >
      {{ identityBlockReason }}：请先在住院登记或病案首页补全患者身份信息后再调用 AI 模型起草，或选择“直接手工填写”。
    </div>

    <div class="prep-foot">
      <span
        v-if="deadline"
        class="prep-foot__tl"
      >
        时限：出院记录须在出院后 24 小时内完成 · 截止 <b>{{ deadline }}</b>
      </span>
      <span
        v-else
        class="prep-foot__tl"
      >
        AI 生成结果仅供参考，须经主管医师逐段核对并审核。
      </span>
      <span class="prep-foot__spacer" />
      <button
        v-if="canReview"
        type="button"
        class="prep-btn prep-btn--ghost"
        :disabled="busy"
        data-testid="prep-manual-write-btn"
        @click="emit('manual-write')"
      >
        直接手工填写
      </button>
      <button
        type="button"
        class="prep-btn prep-btn--primary prep-btn--lg"
        :disabled="busy || Boolean(identityBlockReason && selectedModel)"
        data-testid="prep-confirm-generate-btn"
        @click="handleConfirmGenerate"
      >
        {{ busy ? '正在阅读资料并起草…' : '✦ 确认并起草' }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  normalizeStyleOptions,
  type AvailableStylesCatalog,
  type ConfirmedSupplementInput,
  type DischargeModel,
  type DraftField,
  type MaterialCoverage,
  type MaterialSourceStatus,
  type ProseFieldKey,
  type StyleProfileOption,
} from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    fields: DraftField[]
    values: Record<string, string>
    coverage?: MaterialCoverage | null
    prescriptionStatus?: 'available' | 'empty' | 'unavailable'
    availableStyles?: StyleProfileOption[] | AvailableStylesCatalog
    selectedStyleKey?: string
    selectedModel?: DischargeModel | ''
    modelOptions: { value: DischargeModel | ''; label: string }[]
    confirmedSupplements?: ConfirmedSupplementInput[]
    deadline?: string
    canReview?: boolean
    busy?: boolean
    identityBlockReason?: string
  }>(),
  {
    coverage: null,
    prescriptionStatus: 'unavailable',
    availableStyles: () => [],
    selectedStyleKey: '',
    selectedModel: '',
    confirmedSupplements: () => [],
    deadline: '',
    canReview: false,
    busy: false,
    identityBlockReason: '',
  },
)

const emit = defineEmits<{
  'update:selectedStyleKey': [value: string]
  'update:selectedModel': [value: DischargeModel | '']
  'update:confirmedSupplements': [value: ConfirmedSupplementInput[]]
  'manual-write': []
  generate: [
    payload: {
      model?: DischargeModel
      style_profile_key?: string
      writing_instructions?: string
      confirmed_supplements: ConfirmedSupplementInput[]
      draft_diagnosis_overrides?: Record<string, string>
    },
  ]
}>()

const expandedMap = reactive<Record<string, boolean>>({})
const dxOverrides = reactive<Record<string, string>>({})
const writingInstructions = ref('')
const supplements = ref<ConfirmedSupplementInput[]>([...props.confirmedSupplements])
const newCategory = ref<'doctor_confirmed_fact' | 'pending_intent'>('doctor_confirmed_fact')
const newField = ref<ProseFieldKey>('advice')
const newText = ref('')

watch(
  () => props.confirmedSupplements,
  (next) => {
    supplements.value = [...(next || [])]
  },
)

function splitLines(text?: string): string[] {
  const clean = (text || '').trim()
  if (!clean) return []
  const byNewline = clean.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)
  if (byNewline.length > 1) return byNewline.map((l) => l.replace(/^\d{1,2}[、.．]\s*/, ''))
  const bySemi = clean.split(/[；;]/).map((s) => s.trim()).filter(Boolean)
  if (bySemi.length > 1) return bySemi.map((l) => l.replace(/^\d{1,2}[、.．]\s*/, ''))
  return [clean.replace(/^\d{1,2}[、.．]\s*/, '')]
}

const diagnosisCards = computed(() =>
  ['admission_dx', 'discharge_dx']
    .map((key) => props.fields.find((f) => f.key === key))
    .filter((f): f is DraftField => Boolean(f))
    .map((f) => {
      const currentText = dxOverrides[f.key] ?? props.values[f.key] ?? f.text ?? ''
      return {
        key: f.key,
        title: f.title,
        locked: f.locked,
        source: f.source,
        text: currentText,
        lines: splitLines(currentText),
        expanded: Boolean(expandedMap[f.key]),
      }
    }),
)

const editableDxLines = computed(() => {
  const map: Record<string, string[]> = {}
  for (const dx of diagnosisCards.value) {
    if (!dx.locked) {
      map[dx.key] = splitLines(dxOverrides[dx.key] ?? dx.text)
    }
  }
  return map
})

const styleItems = computed(() => normalizeStyleOptions(props.availableStyles).options)
const effectiveStyleKey = computed(() =>
  styleItems.value.some((item) => item.key === props.selectedStyleKey) ? props.selectedStyleKey : '',
)

const shortRefreshedAt = computed(() => {
  const raw = (props.coverage?.refreshed_at || '').trim()
  const match = raw.match(/^\d{4}-(\d{2}-\d{2})[T ](\d{2}:\d{2})/)
  return match ? `${match[1]} ${match[2]}` : raw
})

function isWarnStatus(status: MaterialSourceStatus) {
  return status === 'unknown_coverage' || status === 'pending_report' || status === 'query_failed' || status === 'unauthorized'
}

function toggleExpand(key: string) {
  expandedMap[key] = !expandedMap[key]
}

function updateOverride(key: string, value: string) {
  dxOverrides[key] = value
}

function moveDxLine(key: string, index: number, delta: -1 | 1) {
  const lines = [...(editableDxLines.value[key] || [])]
  const nextIdx = index + delta
  if (nextIdx < 0 || nextIdx >= lines.length) return
  ;[lines[index], lines[nextIdx]] = [lines[nextIdx], lines[index]]
  dxOverrides[key] = lines.join('\n')
}

function addSupplement() {
  const text = newText.value.trim()
  if (!text) return
  const next: ConfirmedSupplementInput[] = [
    ...supplements.value,
    {
      category: newCategory.value,
      field_key: newField.value,
      text,
      confirmed_at: new Date().toISOString(),
    },
  ]
  supplements.value = next
  emit('update:confirmedSupplements', next)
  newText.value = ''
}

function removeSupplement(idx: number) {
  const next = supplements.value.filter((_, i) => i !== idx)
  supplements.value = next
  emit('update:confirmedSupplements', next)
}

function handleConfirmGenerate() {
  const overrides: Record<string, string> = {}
  for (const dx of diagnosisCards.value) {
    if (!dx.locked) {
      const val = (dxOverrides[dx.key] ?? dx.text ?? '').trim()
      if (val) overrides[dx.key] = val
    }
  }
  emit('generate', {
    model: props.selectedModel || undefined,
    style_profile_key: effectiveStyleKey.value || undefined,
    writing_instructions: writingInstructions.value.trim() || undefined,
    confirmed_supplements: [...supplements.value],
    draft_diagnosis_overrides: Object.keys(overrides).length ? overrides : undefined,
  })
}
</script>

<style scoped>
.prep-sheet {
  font-family: var(--mq-font-family, "PingFang SC", "Microsoft YaHei UI", system-ui, sans-serif);
  font-size: 13px;
  line-height: 1.6;
  color: #1b1f24;
}
.prep-sheet h2 {
  font-size: 17px;
  font-weight: 700;
  margin: 0;
  letter-spacing: -0.01em;
}
.prep-lead {
  color: #4a5260;
  margin: 4px 0 16px;
}
.prep-step {
  display: grid;
  grid-template-columns: 26px minmax(0, 1fr);
  gap: 0 10px;
  padding: 14px 0;
  border-top: 1px solid rgba(17, 24, 39, 0.08);
}
.prep-step__n {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: rgba(10, 108, 255, 0.08);
  color: #0a6cff;
  font-size: 12px;
  font-weight: 600;
  display: grid;
  place-items: center;
  margin-top: 1px;
}
.prep-step h3 {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.prep-step h3 small {
  font-weight: 400;
  color: #8a93a1;
  font-size: 12px;
}
.prep-srcgrid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 6px;
}
.prep-srcgrid > div {
  padding: 7px 10px;
  border-radius: 7px;
  background: #f7f8fa;
  font-size: 12px;
}
.prep-srcgrid > div b {
  display: block;
  font-weight: 500;
  color: #1b1f24;
}
.prep-srcgrid > div span {
  color: #8a93a1;
}
.prep-srcgrid > div.is-warn {
  background: #fff7e8;
}
.prep-srcgrid > div.is-warn span {
  color: #b45309;
}
.prep-dx2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.prep-dxbox {
  border-radius: 8px;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.08);
  padding: 8px 10px;
  min-width: 0;
}
.prep-dxbox__t {
  font-size: 12px;
  color: #8a93a1;
  margin-bottom: 6px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.prep-dxbox__r {
  margin-left: auto;
}
.prep-dxrow {
  display: flex;
  align-items: baseline;
  gap: 6px;
  padding: 3px 4px;
  border-radius: 5px;
  font-size: 13px;
}
.prep-dxrow:hover {
  background: #f7f8fa;
}
.prep-dxrow__no {
  width: 18px;
  flex-shrink: 0;
  color: #8a93a1;
  font-variant-numeric: tabular-nums;
}
.prep-dxrow__txt {
  flex: 1;
  min-width: 0;
}
.prep-dxrow__main {
  font-size: 10px;
  color: #0a6cff;
  background: rgba(10, 108, 255, 0.08);
  padding: 0 5px;
  border-radius: 3px;
  white-space: nowrap;
}
.prep-dxrow__mv {
  margin-left: auto;
  display: inline-flex;
  gap: 2px;
}
.prep-dxrow__mv button {
  border: 0;
  background: #ffffff;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.14);
  border-radius: 4px;
  width: 20px;
  height: 20px;
  font-size: 11px;
  color: #4a5260;
  padding: 0;
  cursor: pointer;
}
.prep-dxrow__mv button:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.prep-dx-reorder {
  margin-bottom: 6px;
}
.prep-more {
  border: 0;
  background: transparent;
  color: #0a6cff;
  font-size: 12px;
  padding: 4px 0 0 24px;
  cursor: pointer;
}
.prep-med {
  padding: 8px 12px;
  border-radius: 8px;
  font-size: 12.5px;
  line-height: 1.55;
}
.prep-med--ok {
  background: #eefaf2;
  color: #15803d;
}
.prep-med--warn {
  background: #fff7e8;
  color: #b45309;
}
.prep-med--err {
  background: #fff1f2;
  color: #c8202f;
}
.prep-two {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.prep-lbl {
  font-size: 12px;
  color: #4a5260;
  margin-bottom: 5px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.prep-tag {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 4px;
  background: #f7f8fa;
  color: #8a93a1;
}
.prep-sheet textarea {
  width: 100%;
  border: 1px solid rgba(17, 24, 39, 0.15);
  border-radius: 8px;
  padding: 7px 10px;
  font-size: 13px;
  font-family: inherit;
  resize: vertical;
  line-height: 1.55;
  background: #ffffff;
  color: #1b1f24;
}
.prep-select-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}
.prep-select-row label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #4a5260;
}
.prep-select-row select,
.prep-sup-add select,
.prep-sup-add input {
  height: 30px;
  border: 1px solid rgba(17, 24, 39, 0.15);
  border-radius: 7px;
  padding: 0 8px;
  background: #ffffff;
  color: #1b1f24;
  font-size: 12px;
  min-width: 0;
}
.prep-sup-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-bottom: 6px;
}
.prep-sup-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: 7px;
  background: #f7f8fa;
  font-size: 12px;
}
.prep-sup-item__k {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 4px;
  background: #eefaf2;
  color: #15803d;
  white-space: nowrap;
}
.prep-sup-item__k.is-intent {
  background: #fff7e8;
  color: #b45309;
}
.prep-sup-item__txt {
  flex: 1;
  min-width: 0;
}
.prep-sup-item__rm {
  border: 0;
  background: transparent;
  color: #c8202f;
  font-size: 11px;
  cursor: pointer;
}
.prep-sup-add {
  display: flex;
  gap: 6px;
  margin-top: 6px;
}
.prep-sup-add input {
  flex: 1;
}
.prep-note {
  font-size: 12px;
  color: #8a93a1;
  margin-top: 6px;
}
.prep-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding-top: 16px;
  border-top: 1px solid rgba(17, 24, 39, 0.08);
  margin-top: 4px;
}
.prep-foot__tl {
  font-size: 12px;
  color: #8a93a1;
}
.prep-foot__tl b {
  color: #1b1f24;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}
.prep-foot__spacer {
  flex: 1;
}
.prep-btn {
  height: 30px;
  padding: 0 12px;
  border-radius: 7px;
  border: 0;
  background: #ffffff;
  color: #1b1f24;
  font-size: 13px;
  font-weight: 500;
  box-shadow: 0 0 0 1px rgba(17, 24, 39, 0.15);
  cursor: pointer;
  white-space: nowrap;
}
.prep-btn--ghost {
  box-shadow: none;
  color: #4a5260;
}
.prep-btn--ghost:hover:not(:disabled) {
  background: #f7f8fa;
}
.prep-btn--primary {
  background: #0a6cff;
  color: #ffffff;
  box-shadow: none;
}
.prep-btn--primary:hover:not(:disabled) {
  background: #085fe0;
}
.prep-btn--lg {
  height: 36px;
  padding: 0 18px;
  font-size: 14px;
}
.prep-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
@media (max-width: 820px) {
  .prep-dx2,
  .prep-two {
    grid-template-columns: 1fr;
  }
}
</style>
