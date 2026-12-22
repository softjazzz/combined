<template>
  <Modal
    :open="open"
    title="生成前材料与指令确认"
    wrap-class-name="mq-modal"
    :width="820"
    :confirm-loading="generating"
    ok-text="确认并生成草稿"
    cancel-text="取消"
    destroy-on-close
    @update:open="emit('update:open', $event)"
    @ok="handleConfirm"
  >
    <div
      v-if="loading"
      class="pregen-loading"
      data-testid="pregen-loading"
    >
      <Spin />
      <span>正在预检分来源病历材料、诊断锁定状态与出院处方…</span>
    </div>

    <div
      v-else-if="prepareData"
      class="pregen-body"
      data-testid="pregen-modal-body"
    >
      <div
        v-if="prepareData.has_saved_session"
        class="pregen-alert pregen-alert--warn"
        data-testid="pregen-saved-session-notice"
      >
        <strong>检测到本病例已有已暂存草稿（修订 #{{ prepareData.draft_revision || 1 }}）：</strong>
        <p>
          点击「确认并生成草稿」后将弹出覆盖确认弹窗，不会静默覆盖原有手稿；您也可关闭此窗后直接点击「恢复暂存草稿」。
        </p>
      </div>
      <!-- 1. 分来源材料缺口预检 -->
      <section class="pregen-section">
        <div class="pregen-section__head">
          <h4>1. 分来源材料覆盖与缺口预检</h4>
          <Button
            size="small"
            @click="emit('refresh-prepare')"
          >
            重新读取现有资料
          </Button>
        </div>
        <div
          v-if="prepareData.coverage?.sources?.length"
          class="pregen-sources"
        >
          <div
            v-for="src in prepareData.coverage.sources"
            :key="src.source_key"
            class="pregen-source-item mq-soft"
            :data-testid="`pregen-source-${src.source_key}`"
          >
            <span class="pregen-source-name">{{ src.label }}</span>
            <span :class="['mq-status', statusClass(src.status)]">
              {{ src.status_label }}
            </span>
            <span
              v-if="src.basis"
              class="pregen-source-basis"
            >{{ src.basis }}</span>
          </div>
        </div>
        <div
          v-if="prepareData.blockers?.length"
          class="pregen-alert pregen-alert--danger"
          data-testid="pregen-blockers"
        >
          <strong>阻断提醒（生成后需处理方可审核）：</strong>
          <p
            v-for="item in prepareData.blockers"
            :key="item"
          >
            {{ item }}
          </p>
        </div>
        <div
          v-if="prepareData.coverage?.summary_warnings?.length"
          class="pregen-alert pregen-alert--warn"
        >
          <p
            v-for="warn in prepareData.coverage.summary_warnings"
            :key="warn"
          >
            {{ warn }}
          </p>
        </div>
      </section>

      <!-- 2. 诊断核对（锁定只读 vs 解锁可核定） & 处方预检 -->
      <section class="pregen-section">
        <h4>2. 诊断锁定状态与处方预检</h4>
        <div class="pregen-dx-grid">
          <div
            v-for="dxField in diagnosisFields"
            :key="dxField.key"
            class="pregen-dx-card mq-inset"
            :data-testid="`pregen-dx-${dxField.key}`"
          >
            <div class="pregen-dx-card__head">
              <strong>{{ dxField.title }}</strong>
              <span
                :class="['mq-status', dxField.locked ? 'mq-status--info' : 'mq-status--warning']"
              >
                {{ dxField.locked ? '来源已锁定 · 只读' : '未锁定 · 可预核定' }}
              </span>
            </div>
            <p
              v-if="dxField.locked"
              class="pregen-locked-text"
            >
              {{ dxField.text || '（来源为空）' }}
            </p>
            <p
              v-if="dxField.locked"
              class="pregen-muted"
            >
              锁定诊断不可由生成前覆盖改写；如与临床实际不符，请在院内 HIS 更正或在草稿页记录差异备注。
            </p>
            <Input.TextArea
              v-else
              v-model:value="dxOverrides[dxField.key]"
              :aria-label="`生成前核定${dxField.title}`"
              :auto-size="{ minRows: 2, maxRows: 5 }"
              :maxlength="2000"
              :placeholder="`可在此预先核定${dxField.title}（留空则进入草稿后再核定）`"
              :data-testid="`pregen-dx-input-${dxField.key}`"
            />
          </div>
        </div>

        <div
          class="pregen-rx-box mq-soft"
          data-testid="pregen-rx-status"
        >
          <strong>出院带药处方预检：</strong>
          <span :class="['mq-status', rxStatusMeta.cls]">{{ rxStatusMeta.label }}</span>
          <span class="pregen-muted">{{ rxStatusMeta.desc }}</span>
        </div>
      </section>

      <!-- 3. 科室风格与起草模型 -->
      <section class="pregen-section">
        <h4>3. 科室写法风格与起草模型</h4>
        <div class="pregen-row">
          <label class="pregen-select">
            <span>科室风格</span>
            <select
              v-model="styleProfileKey"
              data-testid="pregen-style-select"
            >
              <option value="">默认标准写法</option>
              <option
                v-for="style in styleOptions"
                :key="style.key"
                :value="style.key"
              >
                {{ style.display_name }}{{ style.is_default ? '（推荐）' : '' }}
              </option>
            </select>
          </label>
          <label class="pregen-select">
            <span>起草模型</span>
            <select
              v-model="localModel"
              data-testid="pregen-model-select"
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
      </section>

      <!-- 4. 严格分栏：写作指令 vs 医生明确确认补充事实 -->
      <section class="pregen-section pregen-split">
        <div
          class="pregen-pane mq-inset"
          data-testid="pregen-writing-instructions-pane"
        >
          <div class="pregen-pane__head">
            <strong>写作指令（仅控风格与侧重）</strong>
            <span class="mq-status mq-status--info">禁止新增临床事实</span>
          </div>
          <p class="pregen-muted">
            仅用于指示篇幅详略、条理结构或关注重点（如“按时间顺序精简合并每日查房”），不会作为新病史或医嘱写入依据。
          </p>
          <Input.TextArea
            v-model:value="writingInstructions"
            aria-label="写作指令"
            :auto-size="{ minRows: 3, maxRows: 6 }"
            :maxlength="500"
            placeholder="例如：诊疗经过按入院、检查、治疗、转归分段表述，语言简明。"
            data-testid="pregen-writing-instructions-input"
          />
        </div>

        <div
          class="pregen-pane mq-inset"
          data-testid="pregen-supplements-pane"
        >
          <div class="pregen-pane__head">
            <strong>医生明确确认补充事实</strong>
            <span class="mq-status mq-status--warning">逐条确认 · 仅限本人输入本身</span>
          </div>
          <p class="pregen-muted">
            用于补充尚未回传或口头交待的明确事实（或标注为“待确认意向”）。模型自行扩展的新药名/剂量/执行状态绝不继承医生确认。
          </p>
          <div class="supplement-builder">
            <div class="supplement-builder__controls">
              <select
                v-model="newSupplementCategory"
                aria-label="补充类别"
                data-testid="pregen-supplement-category"
              >
                <option value="doctor_confirmed_fact">医生明确确认事实</option>
                <option value="pending_intent">待确认意向（如拟/考虑）</option>
              </select>
              <select
                v-model="newSupplementField"
                aria-label="补充归属章节"
                data-testid="pregen-supplement-field"
              >
                <option value="course">诊疗经过</option>
                <option value="condition">出院情况</option>
                <option value="advice">出院医嘱</option>
                <option value="entry">入院情况</option>
              </select>
            </div>
            <div class="supplement-builder__input">
              <Input.TextArea
                v-model:value="newSupplementText"
                aria-label="补充事实内容"
                :auto-size="{ minRows: 2, maxRows: 4 }"
                :maxlength="300"
                placeholder="输入经主管医师明确确认的具体事实或待确认意向…"
                data-testid="pregen-supplement-input"
              />
              <Button
                size="small"
                type="primary"
                ghost
                :disabled="!newSupplementText.trim()"
                data-testid="pregen-add-supplement-btn"
                @click="addSupplement"
              >
                确认添加此条
              </Button>
            </div>
          </div>

          <ul
            v-if="supplements.length"
            class="supplement-list"
            data-testid="pregen-supplement-list"
          >
            <li
              v-for="(item, idx) in supplements"
              :key="`${item.category}-${idx}`"
              class="supplement-item mq-soft"
            >
              <div class="supplement-item__meta">
                <span
                  :class="[
                    'mq-status',
                    item.category === 'doctor_confirmed_fact' ? 'mq-status--success' : 'mq-status--warning',
                  ]"
                >
                  {{ item.category === 'doctor_confirmed_fact' ? '医生确认事实' : '待确认意向' }}
                </span>
                <span class="pregen-muted">{{ fieldTitle(item.field_key) }}</span>
                <button
                  type="button"
                  class="remove-btn"
                  @click="removeSupplement(idx)"
                >
                  移除
                </button>
              </div>
              <p class="supplement-item__text">{{ item.text }}</p>
            </li>
          </ul>
        </div>
      </section>
    </div>
  </Modal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Button, Input, Modal, Spin } from 'ant-design-vue'
import {
  normalizeStyleOptions,
  SECTION_TITLES,
  type ConfirmedSupplementInput,
  type DischargeModel,
  type MaterialSourceStatus,
  type PrepareResult,
  type ProseFieldKey,
} from '@/services/discharge-records'

const props = withDefaults(
  defineProps<{
    open: boolean
    loading?: boolean
    generating?: boolean
    prepareData?: PrepareResult | null
    selectedModel?: DischargeModel | ''
    modelOptions: { value: DischargeModel | ''; label: string }[]
  }>(),
  {
    loading: false,
    generating: false,
    prepareData: null,
    selectedModel: '',
  },
)

const emit = defineEmits<{
  'update:open': [value: boolean]
  'refresh-prepare': []
  confirm: [
    payload: {
      model?: DischargeModel
      style_profile_key?: string
      writing_instructions?: string
      confirmed_supplements: ConfirmedSupplementInput[]
      draft_diagnosis_overrides?: Record<string, string>
    },
  ]
}>()

const localModel = ref<DischargeModel | ''>(props.selectedModel || '')
const styleProfileKey = ref('')
const writingInstructions = ref('')
const dxOverrides = ref<Record<string, string>>({})
const supplements = ref<ConfirmedSupplementInput[]>([])
const newSupplementCategory = ref<'doctor_confirmed_fact' | 'pending_intent'>('doctor_confirmed_fact')
const newSupplementField = ref<ProseFieldKey>('course')
const newSupplementText = ref('')

watch(
  () => props.selectedModel,
  (val) => {
    localModel.value = val || ''
  },
)

const normalizedStyles = computed(() => normalizeStyleOptions(props.prepareData?.available_styles))
const styleOptions = computed(() => normalizedStyles.value.options)

watch(
  () => props.prepareData,
  (data) => {
    if (!data) return
    const { activeKey } = normalizeStyleOptions(data.available_styles)
    styleProfileKey.value = data.default_style_key || activeKey || ''
    const nextOverrides: Record<string, string> = {}
    for (const f of data.fields || []) {
      if ((f.key === 'admission_dx' || f.key === 'discharge_dx') && !f.locked) {
        nextOverrides[f.key] = f.text || ''
      }
    }
    dxOverrides.value = nextOverrides
  },
  { immediate: true },
)

const diagnosisFields = computed(() =>
  (props.prepareData?.fields || []).filter(
    (f) => f.key === 'admission_dx' || f.key === 'discharge_dx',
  ),
)

const rxStatusMeta = computed(() => {
  const rx = props.prepareData?.verification?.prescription
  if (rx === 'available') {
    return {
      cls: 'mq-status--success',
      label: '有效处方已获取',
      desc: '将自动锁定装配至「出院带药」结构化核对区，绝不与出院医嘱混写。',
    }
  }
  if (rx === 'empty') {
    return {
      cls: 'mq-status--info',
      label: '未见出院处方',
      desc: '生成后需医生在带药核对区确认是否确无出院带药并填写核实依据。',
    }
  }
  return {
    cls: 'mq-status--danger',
    label: '处方不可用或查询异常',
    desc: '当前不能确认无带药，请先核实 HIS 处方同步或重新取材。',
  }
})

function statusClass(status: MaterialSourceStatus) {
  if (status === 'available') return 'mq-status--success'
  if (status === 'empty_confirmed') return 'mq-status--info'
  if (status === 'query_failed' || status === 'unauthorized') return 'mq-status--danger'
  if (status === 'pending_report' || status === 'unknown_coverage') return 'mq-status--warning'
  return ''
}

function fieldTitle(key?: string) {
  return (key && SECTION_TITLES[key]) || '全文参考'
}

function addSupplement() {
  const text = newSupplementText.value.trim()
  if (!text) return
  supplements.value = [
    ...supplements.value,
    {
      category: newSupplementCategory.value,
      field_key: newSupplementField.value,
      text,
      confirmed_at: new Date().toISOString(),
    },
  ]
  newSupplementText.value = ''
}

function removeSupplement(index: number) {
  supplements.value = supplements.value.filter((_, idx) => idx !== index)
}

function handleConfirm() {
  const overrides: Record<string, string> = {}
  for (const field of diagnosisFields.value) {
    if (field.locked) continue
    const val = (dxOverrides.value[field.key] || '').trim()
    if (val && val !== (field.text || '').trim()) {
      overrides[field.key] = val
    }
  }
  emit('confirm', {
    model: localModel.value || undefined,
    style_profile_key: styleProfileKey.value || undefined,
    writing_instructions: writingInstructions.value.trim() || undefined,
    confirmed_supplements: [...supplements.value],
    draft_diagnosis_overrides: Object.keys(overrides).length ? overrides : undefined,
  })
}
</script>

<style scoped>
.pregen-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 40px 16px;
  color: var(--mq-text-secondary);
}
.pregen-body {
  display: flex;
  flex-direction: column;
  gap: 16px;
  max-height: 70vh;
  overflow-y: auto;
  padding-right: 4px;
}
.pregen-section h4 {
  margin: 0 0 8px;
  font-size: var(--mq-font-14);
  font-weight: 600;
  color: var(--mq-text-primary);
}
.pregen-section__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.pregen-section__head h4 {
  margin: 0;
}
.pregen-sources {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 8px;
}
.pregen-source-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 10px;
  border-radius: 10px;
}
.pregen-source-name {
  font-size: var(--mq-font-13);
  font-weight: 600;
}
.pregen-source-basis {
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}
.pregen-alert {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: var(--mq-font-12);
}
.pregen-alert p {
  margin: 2px 0;
}
.pregen-alert--danger {
  background: var(--mq-danger-bg);
  color: var(--mq-danger-text);
}
.pregen-alert--warn {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
}
.pregen-dx-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px;
}
.pregen-dx-card {
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--mq-border);
}
.pregen-dx-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 6px;
}
.pregen-locked-text {
  margin: 4px 0;
  white-space: pre-wrap;
  font-size: var(--mq-font-13);
  color: var(--mq-text-primary);
}
.pregen-rx-box {
  margin-top: 10px;
  padding: 8px 12px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--mq-font-13);
}
.pregen-row {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.pregen-select {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: var(--mq-font-13);
}
.pregen-select select {
  min-height: 34px;
  min-width: 180px;
  padding: 0 10px;
  border: 1px solid var(--mq-border-strong);
  border-radius: 8px;
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
}
.pregen-split {
  display: grid;
  grid-template-columns: 1fr 1.25fr;
  gap: 12px;
}
.pregen-pane {
  padding: 12px;
  border-radius: 12px;
  border: 1px solid var(--mq-border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pregen-pane__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  font-size: var(--mq-font-13);
}
.pregen-muted {
  margin: 0;
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  line-height: 1.5;
}
.supplement-builder {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.supplement-builder__controls {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.supplement-builder__controls select {
  min-height: 30px;
  padding: 0 8px;
  border: 1px solid var(--mq-border-strong);
  border-radius: 6px;
  background: var(--mq-bg-surface);
  font-size: var(--mq-font-12);
}
.supplement-builder__input {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
}
.supplement-list {
  list-style: none;
  margin: 4px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.supplement-item {
  padding: 8px 10px;
  border-radius: 8px;
}
.supplement-item__meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.supplement-item__text {
  margin: 0;
  font-size: var(--mq-font-12);
  white-space: pre-wrap;
}
.remove-btn {
  margin-left: auto;
  border: 0;
  background: transparent;
  color: var(--mq-danger-text);
  font-size: var(--mq-font-12);
  cursor: pointer;
}
@media (max-width: 760px) {
  .pregen-split {
    grid-template-columns: 1fr;
  }
}
</style>
