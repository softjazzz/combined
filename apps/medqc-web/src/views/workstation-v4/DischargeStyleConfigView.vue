<template>
  <div class="style-config-page">
    <header class="page-header">
      <div>
        <h1 class="page-title">
          出院记录科室写法配置
        </h1>
        <p class="page-subtitle">
          基于国家《病历书写基本规范》叠加科室偏好与专科重点关注词，自动按科室生效，不影响既有 7 栏结构与质控核验。
        </p>
      </div>
      <div class="header-actions">
        <button
          type="button"
          class="btn btn-secondary"
          data-testid="btn-refresh"
          :disabled="loading"
          @click="loadCatalog"
        >
          刷新
        </button>
        <button
          type="button"
          class="btn btn-secondary"
          data-testid="btn-add-dept"
          :disabled="loading"
          @click="startNewDepartment"
        >
          + 新增科室
        </button>
        <button
          type="button"
          class="btn btn-primary"
          data-testid="btn-save"
          :disabled="saving || loading || !catalog"
          @click="handleSave"
        >
          {{ saving ? '保存中...' : '保存配置' }}
        </button>
      </div>
    </header>

    <div class="workspace-grid">
      <aside class="dept-sidebar">
        <div class="sidebar-group-title">
          基础配置
        </div>
        <button
          type="button"
          class="dept-item"
          :class="{ active: mode === 'default' }"
          data-testid="dept-item-default"
          @click="selectDefault"
        >
          <span class="dept-item-name">全院默认写法</span>
          <span class="status-pill status-pill-info">兜底</span>
        </button>

        <div class="sidebar-group-title">
          科室专属配置（{{ departmentKeys.length }}）
        </div>
        <div
          v-if="departmentKeys.length === 0 && mode !== 'new'"
          class="empty-hint"
        >
          暂未配置科室专属写法，可点击右上角「+ 新增科室」创建。
        </div>
        <button
          v-for="key in departmentKeys"
          :key="key"
          type="button"
          class="dept-item"
          :class="{ active: mode === 'department' && activeKey === key }"
          :data-testid="`dept-item-${key}`"
          @click="selectDepartment(key)"
        >
          <span class="dept-item-name">
            {{ catalog?.departments[key]?.display_name || key }}
          </span>
          <span
            class="status-pill"
            :class="
              catalog?.departments[key]?.enabled ? 'status-pill-success' : 'status-pill-muted'
            "
          >
            {{ catalog?.departments[key]?.enabled ? '已启用' : '已停用' }}
          </span>
        </button>
        <div
          v-if="mode === 'new'"
          class="dept-item active dept-item-draft"
        >
          <span class="dept-item-name">{{ form.display_name.trim() || '新建科室（未保存）' }}</span>
          <span class="status-pill status-pill-warn">草稿</span>
        </div>
      </aside>

      <section class="editor-panel">
        <div class="editor-topbar">
          <div>
            <h2 class="editor-title">
              {{
                mode === 'default'
                  ? '全院默认写法'
                  : mode === 'new'
                    ? '新建科室写法配置'
                    : form.display_name || activeKey
              }}
            </h2>
            <span class="revision-tag">当前版本 rev.{{ catalog?.revision ?? 0 }}</span>
          </div>
          <div class="editor-tools">
            <button
              v-if="mode !== 'default'"
              type="button"
              class="btn btn-accent"
              data-testid="btn-open-extract"
              @click="openExtractModal"
            >
              从优秀病历粘贴提炼（1-3份）
            </button>
            <button
              v-if="mode === 'department'"
              type="button"
              class="btn btn-danger"
              data-testid="btn-delete-dept"
              :disabled="saving"
              @click="handleDelete"
            >
              删除科室
            </button>
          </div>
        </div>

        <div
          v-if="extractWarnings.length > 0"
          class="warning-box"
          data-testid="extract-warnings"
        >
          <div class="warning-title">
            冷启动规范校验提示（请人工核对后再点击「保存配置」）：
          </div>
          <ul>
            <li
              v-for="(item, idx) in extractWarnings"
              :key="idx"
            >
              {{ item }}
            </li>
          </ul>
        </div>

        <div
          v-if="mode !== 'default'"
          class="meta-grid"
        >
          <label class="field-block">
            <span class="field-label">科室名称</span>
            <input
              v-model="form.display_name"
              type="text"
              maxlength="64"
              class="text-input"
              data-testid="input-dept-name"
              :disabled="mode === 'department'"
              placeholder="例如：心血管内科、重症医学科(ICU)"
            >
          </label>
          <div class="field-block toggle-block">
            <span class="field-label">启用状态</span>
            <label class="switch-label">
              <input
                v-model="form.enabled"
                type="checkbox"
                data-testid="toggle-enabled"
              >
              <span>{{ form.enabled ? '已启用（按科室自动生效）' : '已停用（回退全院默认）' }}</span>
            </label>
          </div>
        </div>

        <div
          v-if="mode !== 'default'"
          class="field-block"
        >
          <div class="field-label-row">
            <span class="field-label">科室别名（自动兼容全半角括号与空格，最多 10 个）</span>
            <span class="counter">{{ form.aliases.length }}/10</span>
          </div>
          <div class="tag-input-row">
            <input
              v-model="aliasInput"
              type="text"
              maxlength="40"
              class="text-input"
              data-testid="input-alias"
              placeholder="输入别名后回车或点添加，如：心内科、ICU"
              @keydown.enter.prevent="addAlias"
            >
            <button
              type="button"
              class="btn btn-secondary"
              data-testid="btn-add-alias"
              @click="addAlias"
            >
              添加
            </button>
          </div>
          <div
            v-if="form.aliases.length > 0"
            class="tag-list"
          >
            <span
              v-for="(alias, idx) in form.aliases"
              :key="alias"
              class="tag-chip"
            >
              {{ alias }}
              <button
                type="button"
                class="tag-remove"
                @click="removeAlias(idx)"
              >×</button>
            </span>
          </div>
        </div>

        <div class="field-block">
          <span class="field-label">篇幅详略偏好</span>
          <div class="radio-group">
            <label
              v-for="opt in DETAIL_OPTIONS"
              :key="opt.value"
              class="radio-card"
            >
              <input
                v-model="form.detail_level"
                type="radio"
                name="detail_level"
                :value="opt.value"
                :data-testid="`detail-${opt.value}`"
              >
              <span class="radio-title">{{ opt.label }}</span>
              <span class="radio-desc">{{ opt.desc }}</span>
            </label>
          </div>
        </div>

        <div class="sections-grid">
          <label
            v-for="sec in SECTION_DEFS"
            :key="sec.key"
            class="field-block"
          >
            <div class="field-label-row">
              <span class="field-label">{{ sec.label }}写法偏好</span>
              <span
                class="counter"
                :class="{ 'counter-over': form.sections[sec.key].length > sec.limit }"
              >
                {{ form.sections[sec.key].length }}/{{ sec.limit }}
              </span>
            </div>
            <textarea
              v-model="form.sections[sec.key]"
              :rows="sec.rows"
              class="text-area"
              :data-testid="`section-${sec.key}`"
              :placeholder="sec.placeholder"
            />
          </label>
        </div>

        <div class="field-block">
          <div class="field-label-row">
            <span class="field-label">专科重点关注词（长病程压缩时优先保留，最多 30 个）</span>
            <span class="counter">{{ form.focus_keywords.length }}/30</span>
          </div>
          <div class="tag-input-row">
            <input
              v-model="keywordInput"
              type="text"
              maxlength="240"
              class="text-input"
              data-testid="input-keyword"
              placeholder="输入指标或操作词（支持逗号/顿号批量添加），如：肌钙蛋白、TIMI、LVEF"
              @keydown.enter.prevent="addKeywords"
            >
            <button
              type="button"
              class="btn btn-secondary"
              data-testid="btn-add-keyword"
              @click="addKeywords"
            >
              添加
            </button>
          </div>
          <div
            v-if="form.focus_keywords.length > 0"
            class="tag-list"
          >
            <span
              v-for="(kw, idx) in form.focus_keywords"
              :key="kw"
              class="tag-chip tag-chip-brand"
            >
              {{ kw }}
              <button
                type="button"
                class="tag-remove"
                @click="removeKeyword(idx)"
              >×</button>
            </span>
          </div>
        </div>
      </section>
    </div>

    <div
      v-if="extractModalOpen"
      class="modal-backdrop"
      data-testid="extract-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3>从优秀出院记录提炼科室写法（1–3 份）</h3>
          <button
            type="button"
            class="tag-remove"
            data-testid="btn-close-extract"
            :disabled="extracting"
            @click="closeExtractModal"
          >
            ×
          </button>
        </div>
        <p class="modal-hint">
          请仅粘贴已脱敏的同科室 1–3 份优秀出院记录正文。样稿将发送至当前配置模型用于本次提炼与原文重合检查，不会落库保存。
        </p>

        <div class="extract-meta-row">
          <label class="field-block">
            <span class="field-label">
              目标科室{{ mode === 'department' ? '（已锁定当前科室）' : '（与主表单同步）' }}
            </span>
            <input
              v-model="form.display_name"
              type="text"
              maxlength="64"
              class="text-input"
              data-testid="extract-dept-name"
              :disabled="mode === 'department' || extracting"
              :readonly="mode === 'department'"
              placeholder="请输入科室名称"
            >
          </label>
          <label class="field-block">
            <span class="field-label">提炼模型</span>
            <select
              v-model="extractModel"
              class="text-input"
              data-testid="extract-model"
            >
              <option value="qwen3.8-flash">qwen3.8-flash（推荐）</option>
              <option value="qwen4-35b-a3b">qwen4-35b-a3b</option>
            </select>
          </label>
        </div>

        <div class="sample-list">
          <div
            v-for="(_, idx) in extractSamples"
            :key="idx"
            class="sample-item"
          >
            <div class="field-label-row">
              <span class="field-label">优秀样稿 {{ idx + 1 }}</span>
              <div class="sample-item-tools">
                <span class="counter">{{ extractSamples[idx].length }}/8000</span>
                <button
                  v-if="extractSamples.length > 1"
                  type="button"
                  class="link-danger"
                  @click="removeExtractSample(idx)"
                >
                  移除
                </button>
              </div>
            </div>
            <textarea
              v-model="extractSamples[idx]"
              rows="5"
              class="text-area"
              :data-testid="`extract-sample-${idx}`"
              placeholder="请粘贴一份完整的优秀出院记录正文..."
            />
          </div>
        </div>

        <div class="modal-footer">
          <button
            v-if="extractSamples.length < 3"
            type="button"
            class="btn btn-secondary"
            data-testid="btn-add-sample"
            @click="addExtractSample"
          >
            + 增加一份样稿
          </button>
          <div class="modal-footer-right">
            <button
              type="button"
              class="btn btn-secondary"
              :disabled="extracting"
              @click="closeExtractModal"
            >
              取消
            </button>
            <button
              type="button"
              class="btn btn-primary"
              data-testid="btn-run-extract"
              :disabled="extracting"
              @click="runExtract"
            >
              {{ extracting ? '提炼中...' : '开始提炼并回填' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { message } from 'ant-design-vue'
import { computed, onMounted, reactive, ref } from 'vue'
import type { DischargeModel } from '@/services/discharge-records'
import {
  deleteDepartmentStyleProfile,
  extractStyleProfile,
  fetchStyleProfiles,
  saveDefaultStyleProfile,
  upsertDepartmentStyleProfile,
  type StyleCatalogResponse,
  type StyleDetailLevel,
  type StyleSections,
} from '@/services/discharge-style-profiles'

const DETAIL_OPTIONS: { value: StyleDetailLevel; label: string; desc: string }[] = [
  { value: 'concise', label: '精炼', desc: '突出术式、核心异常与转归（如外科常规手术）' },
  { value: 'standard', label: '标准', desc: '按证据密度平衡详略（多数科室适用）' },
  { value: 'detailed', label: '详尽', desc: '保留完整指标演变与支持节点（如 ICU/复杂内科）' },
]

const SECTION_DEFS: {
  key: keyof StyleSections
  label: string
  limit: number
  rows: number
  placeholder: string
}[] = [
  {
    key: 'entry',
    label: '入院情况',
    limit: 200,
    rows: 3,
    placeholder: '留空则继承全院默认。例：以主要症状与时长起笔，保留生命体征及专科阳性体征。',
  },
  {
    key: 'course',
    label: '诊疗经过',
    limit: 350,
    rows: 4,
    placeholder: '留空则继承全院默认。例：按时间主线交代关键检查、手术/介入与疗效，避免整表粘贴正常化验。',
  },
  {
    key: 'condition',
    label: '出院情况',
    limit: 200,
    rows: 3,
    placeholder: '留空则继承全院默认。例：写明症状缓解程度、切口愈合及专科客观体征，勿仅写好转。',
  },
  {
    key: 'advice',
    label: '出院医嘱',
    limit: 200,
    rows: 3,
    placeholder: '留空则继承全院默认。例：仅基于材料按编号列复查与随访，不重复抄写带药处方。',
  },
]

const loading = ref(false)
const saving = ref(false)
const catalog = ref<StyleCatalogResponse | null>(null)
const mode = ref<'default' | 'department' | 'new'>('default')
const activeKey = ref('')
const aliasInput = ref('')
const keywordInput = ref('')
const extractWarnings = ref<string[]>([])

const form = reactive<{
  display_name: string
  aliases: string[]
  enabled: boolean
  detail_level: StyleDetailLevel
  sections: StyleSections
  focus_keywords: string[]
}>({
  display_name: '',
  aliases: [],
  enabled: true,
  detail_level: 'standard',
  sections: { entry: '', course: '', condition: '', advice: '' },
  focus_keywords: [],
})

const extractModalOpen = ref(false)
const extracting = ref(false)
const extractModel = ref<DischargeModel>('qwen3.8-flash')
const extractSamples = ref<string[]>([''])

const departmentKeys = computed(() =>
  Object.keys(catalog.value?.departments ?? {}).sort((a, b) => a.localeCompare(b, 'zh-CN')),
)

function applyDefaultToForm(cat: StyleCatalogResponse) {
  const src = cat.default_profile ?? cat.builtin_default
  form.display_name = ''
  form.aliases = []
  form.enabled = true
  form.detail_level = src.detail_level
  form.sections = {
    entry: src.sections.entry ?? '',
    course: src.sections.course ?? '',
    condition: src.sections.condition ?? '',
    advice: src.sections.advice ?? '',
  }
  form.focus_keywords = [...(src.focus_keywords ?? [])]
}

function applyDepartmentToForm(key: string, cat: StyleCatalogResponse) {
  const dept = cat.departments[key]
  if (!dept) return
  form.display_name = dept.display_name || key
  form.aliases = [...(dept.aliases ?? [])]
  form.enabled = dept.enabled
  form.detail_level = dept.detail_level
  form.sections = {
    entry: dept.sections.entry ?? '',
    course: dept.sections.course ?? '',
    condition: dept.sections.condition ?? '',
    advice: dept.sections.advice ?? '',
  }
  form.focus_keywords = [...(dept.focus_keywords ?? [])]
}

function selectDefault() {
  mode.value = 'default'
  activeKey.value = ''
  extractWarnings.value = []
  if (catalog.value) applyDefaultToForm(catalog.value)
}

function selectDepartment(key: string) {
  mode.value = 'department'
  activeKey.value = key
  extractWarnings.value = []
  if (catalog.value) applyDepartmentToForm(key, catalog.value)
}

function startNewDepartment() {
  mode.value = 'new'
  activeKey.value = ''
  extractWarnings.value = []
  form.display_name = ''
  form.aliases = []
  form.enabled = true
  form.detail_level = 'standard'
  form.sections = { entry: '', course: '', condition: '', advice: '' }
  form.focus_keywords = []
}

async function loadCatalog() {
  loading.value = true
  try {
    const data = await fetchStyleProfiles()
    catalog.value = data
    if (mode.value === 'department' && activeKey.value && data.departments[activeKey.value]) {
      applyDepartmentToForm(activeKey.value, data)
    } else if (mode.value !== 'new') {
      mode.value = 'default'
      activeKey.value = ''
      applyDefaultToForm(data)
    }
  } catch (error) {
    message.error(error instanceof Error ? error.message : '加载科室写法配置失败')
  } finally {
    loading.value = false
  }
}

function addAlias() {
  const parts = aliasInput.value
    .split(/[，,、;\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  for (const item of parts) {
    if (form.aliases.length >= 10) break
    if (!form.aliases.includes(item)) form.aliases.push(item)
  }
  aliasInput.value = ''
}

function removeAlias(idx: number) {
  form.aliases.splice(idx, 1)
}

function normalizeDeptNameClient(raw: string): string {
  return raw
    .normalize('NFKC')
    .trim()
    .toLowerCase()
    .replace(/[\s、/\\\-·•,，]+/g, '')
}

function deriveSafeProfileKey(deptName: string): string {
  return deptName.trim().replace(/[\\/]+/g, '-')
}

function addKeywords() {
  const parts = keywordInput.value
    .split(/[，,、;\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  const seen = new Set(form.focus_keywords.map((w) => w.toLowerCase()))
  const skipped: string[] = []
  for (const item of parts) {
    if (form.focus_keywords.length >= 30) break
    if (item.length < 2 || item.length > 20) {
      skipped.push(item)
      continue
    }
    const lower = item.toLowerCase()
    if (!seen.has(lower)) {
      seen.add(lower)
      form.focus_keywords.push(item)
    }
  }
  if (skipped.length > 0) {
    message.warning(`以下词条长度不在 2–20 字符内，已跳过：${skipped.join('、')}`)
  }
  keywordInput.value = ''
}

function removeKeyword(idx: number) {
  form.focus_keywords.splice(idx, 1)
}

async function handleSave() {
  if (!catalog.value) {
    message.error('配置尚未加载完成，请先点击刷新')
    return
  }
  saving.value = true
  try {
    if (mode.value === 'default') {
      const updated = await saveDefaultStyleProfile({
        detail_level: form.detail_level,
        sections: { ...form.sections },
        focus_keywords: [...form.focus_keywords],
        expected_revision: catalog.value.revision,
      })
      catalog.value = updated
      applyDefaultToForm(updated)
      message.success('全院默认写法已保存')
      return
    }

    const deptName = form.display_name.trim()
    if (!deptName) {
      message.error('请先填写科室名称')
      return
    }
    if (mode.value === 'new') {
      const targetNorm = normalizeDeptNameClient(deptName)
      const reserved = new Set(['default', 'builtin', 'extract'])
      if (reserved.has(targetNorm)) {
        message.error('科室名称不能使用保留字（default/builtin/extract）')
        return
      }
      const existingMatch = Object.values(catalog.value.departments).find((item) => {
        const tokens = [item.profile_key, item.display_name, ...(item.aliases ?? [])]
        return tokens.some((t) => normalizeDeptNameClient(t) === targetNorm)
      })
      if (existingMatch) {
        message.error(`科室「${existingMatch.display_name || existingMatch.profile_key}」已存在，请直接在左侧列表选中编辑`)
        return
      }
    }
    const targetKey = mode.value === 'department' ? activeKey.value : deriveSafeProfileKey(deptName)
    const updated = await upsertDepartmentStyleProfile(targetKey, {
      display_name: deptName,
      aliases: [...form.aliases],
      enabled: form.enabled,
      detail_level: form.detail_level,
      sections: { ...form.sections },
      focus_keywords: [...form.focus_keywords],
      expected_revision: catalog.value.revision,
    })
    catalog.value = updated
    mode.value = 'department'
    activeKey.value = targetKey
    extractWarnings.value = []
    applyDepartmentToForm(targetKey, updated)
    message.success(`科室「${deptName}」写法配置已保存`)
  } catch (error) {
    message.error(error instanceof Error ? error.message : '保存失败，请检查输入')
  } finally {
    saving.value = false
  }
}

async function handleDelete() {
  if (!catalog.value || mode.value !== 'department' || !activeKey.value) return
  saving.value = true
  try {
    const key = activeKey.value
    const updated = await deleteDepartmentStyleProfile(key, catalog.value.revision)
    catalog.value = updated
    selectDefault()
    message.success(`已删除科室「${key}」配置`)
  } catch (error) {
    message.error(error instanceof Error ? error.message : '删除失败')
  } finally {
    saving.value = false
  }
}

function currentExtractTargetDept(): string {
  if (mode.value === 'department') {
    const existing = catalog.value?.departments[activeKey.value]
    return (existing?.display_name || form.display_name || activeKey.value).trim()
  }
  return form.display_name.trim()
}

function openExtractModal() {
  if (mode.value === 'department') {
    form.display_name = currentExtractTargetDept()
  }
  extractSamples.value = ['']
  extractModalOpen.value = true
}

function addExtractSample() {
  if (extractSamples.value.length < 3) {
    extractSamples.value.push('')
  }
}

function removeExtractSample(idx: number) {
  if (extractSamples.value.length > 1) {
    extractSamples.value.splice(idx, 1)
  }
}

let extractRequestSeq = 0

function closeExtractModal() {
  if (extracting.value) return
  extractModalOpen.value = false
}

async function runExtract() {
  const deptName = currentExtractTargetDept()
  const nonEmpty = extractSamples.value.map((s) => s.trim()).filter(Boolean)
  if (!deptName) {
    message.error('请先输入目标科室名称')
    return
  }
  if (nonEmpty.length === 0) {
    message.error('请至少粘贴 1 份非空优秀出院记录样稿')
    return
  }
  const reqSeq = ++extractRequestSeq
  const targetMode = mode.value
  const targetKey = activeKey.value
  const targetDeptNorm = normalizeDeptNameClient(deptName)
  extracting.value = true
  try {
    const result = await extractStyleProfile({
      department_name: deptName,
      examples: nonEmpty,
      model: extractModel.value,
    })
    if (
      reqSeq !== extractRequestSeq ||
      mode.value !== targetMode ||
      activeKey.value !== targetKey ||
      normalizeDeptNameClient(currentExtractTargetDept()) !== targetDeptNorm
    ) {
      return
    }
    form.detail_level = result.draft.detail_level
    form.sections = {
      entry: result.draft.sections.entry ?? '',
      course: result.draft.sections.course ?? '',
      condition: result.draft.sections.condition ?? '',
      advice: result.draft.sections.advice ?? '',
    }
    form.focus_keywords = [...result.draft.focus_keywords]
    extractWarnings.value = [...result.warnings]
    extractModalOpen.value = false
    message.success('提炼完成，请核对回填内容后点击「保存配置」')
  } catch (error) {
    if (reqSeq === extractRequestSeq) {
      message.error(error instanceof Error ? error.message : '提炼失败，请稍后重试')
    }
  } finally {
    if (reqSeq === extractRequestSeq) {
      extracting.value = false
    }
  }
}

onMounted(() => {
  void loadCatalog()
})
</script>

<style scoped>
.style-config-page {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-4);
  padding: var(--mq-space-5);
  color: var(--mq-text-primary);
}

.page-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--mq-space-4);
  padding: var(--mq-space-4) var(--mq-space-5);
  background: var(--mq-glass-bg-strong);
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-card);
  box-shadow: var(--mq-shadow-sm);
}

.page-title {
  margin: 0;
  font-size: var(--mq-font-20);
  font-weight: 600;
  color: var(--mq-text-primary);
}

.page-subtitle {
  margin: var(--mq-space-1) 0 0;
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
}

.header-actions,
.editor-tools,
.modal-footer-right,
.sample-item-tools {
  display: flex;
  align-items: center;
  gap: var(--mq-space-2);
}

.workspace-grid {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  gap: var(--mq-space-4);
  align-items: start;
}

.dept-sidebar,
.editor-panel {
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border);
  border-radius: var(--mq-radius-card);
  padding: var(--mq-space-4);
  box-shadow: var(--mq-shadow-sm);
}

.dept-sidebar {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-2);
}

.sidebar-group-title {
  font-size: var(--mq-font-12);
  font-weight: 600;
  color: var(--mq-text-tertiary);
  padding: var(--mq-space-2) var(--mq-space-2) var(--mq-space-1);
}

.dept-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--mq-space-2);
  width: 100%;
  padding: var(--mq-space-2) var(--mq-space-3);
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--mq-radius-control);
  cursor: pointer;
  text-align: left;
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
}

.dept-item:hover {
  background: var(--mq-bg-muted);
}

.dept-item.active {
  background: var(--mq-brand-tint-10);
  border-color: var(--mq-brand-200);
  color: var(--mq-brand-700);
  font-weight: 600;
}

.dept-item-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.empty-hint {
  padding: var(--mq-space-3) var(--mq-space-2);
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}

.editor-panel {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-4);
}

.editor-topbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--mq-space-3);
  padding-bottom: var(--mq-space-3);
  border-bottom: 1px solid var(--mq-border);
}

.editor-title {
  margin: 0;
  font-size: var(--mq-font-16);
  font-weight: 600;
}

.revision-tag {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
}

.warning-box {
  padding: var(--mq-space-3) var(--mq-space-4);
  background: var(--mq-warning-bg);
  border: 1px solid var(--mq-warning-border);
  border-radius: var(--mq-radius-control);
  color: var(--mq-warning-text);
  font-size: var(--mq-font-13);
}

.warning-title {
  font-weight: 600;
  margin-bottom: var(--mq-space-1);
}

.warning-box ul {
  margin: 0;
  padding-left: var(--mq-space-5);
}

.meta-grid,
.extract-meta-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--mq-space-4);
}

.field-block {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-2);
}

.field-label-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.field-label {
  font-size: var(--mq-font-13);
  font-weight: 600;
  color: var(--mq-text-secondary);
}

.counter {
  font-size: var(--mq-font-12);
  color: var(--mq-text-tertiary);
  font-family: var(--mq-font-mono);
}

.counter-over {
  color: var(--mq-danger-text);
  font-weight: 600;
}

.text-input,
.text-area {
  width: 100%;
  padding: var(--mq-space-2) var(--mq-space-3);
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
  font-size: var(--mq-font-14);
  font-family: var(--mq-font-family);
}

.text-area {
  resize: vertical;
  line-height: 1.5;
}

.switch-label {
  display: inline-flex;
  align-items: center;
  gap: var(--mq-space-2);
  padding: var(--mq-space-2) 0;
  font-size: var(--mq-font-14);
  color: var(--mq-text-primary);
  cursor: pointer;
}

.radio-group {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--mq-space-3);
}

.radio-card {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-1);
  padding: var(--mq-space-3);
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-control);
  cursor: pointer;
  background: var(--mq-bg-subtle);
}

.radio-title {
  font-weight: 600;
  font-size: var(--mq-font-14);
}

.radio-desc {
  font-size: var(--mq-font-12);
  color: var(--mq-text-secondary);
}

.sections-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--mq-space-4);
}

.tag-input-row {
  display: flex;
  gap: var(--mq-space-2);
}

.tag-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--mq-space-2);
}

.tag-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--mq-space-1);
  padding: var(--mq-space-1) var(--mq-space-3);
  border-radius: var(--mq-radius-tag);
  background: var(--mq-neutral-bg);
  color: var(--mq-neutral-text);
  font-size: var(--mq-font-12);
}

.tag-chip-brand {
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
  border: 1px solid var(--mq-info-border);
}

.tag-remove {
  border: none;
  background: transparent;
  color: inherit;
  cursor: pointer;
  font-size: var(--mq-font-14);
  line-height: 1;
  padding: 0 var(--mq-space-1);
}

.status-pill {
  padding: 2px var(--mq-space-2);
  border-radius: var(--mq-radius-tag);
  font-size: var(--mq-font-12);
  flex-shrink: 0;
}

.status-pill-success {
  background: var(--mq-success-bg);
  color: var(--mq-success-text);
}

.status-pill-info {
  background: var(--mq-info-bg);
  color: var(--mq-info-text);
}

.status-pill-warn {
  background: var(--mq-warning-bg);
  color: var(--mq-warning-text);
}

.status-pill-muted {
  background: var(--mq-neutral-bg);
  color: var(--mq-neutral-text);
}

.btn {
  padding: var(--mq-space-2) var(--mq-space-4);
  border-radius: var(--mq-radius-control);
  border: 1px solid var(--mq-border-strong);
  font-size: var(--mq-font-13);
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
}

.btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.btn-primary {
  background: var(--mq-brand-600);
  border-color: var(--mq-brand-600);
  color: var(--mq-bg-surface);
}

.btn-secondary {
  background: var(--mq-bg-surface);
  color: var(--mq-text-primary);
}

.btn-accent {
  background: var(--mq-brand-50);
  border-color: var(--mq-brand-200);
  color: var(--mq-brand-700);
}

.btn-danger {
  background: var(--mq-danger-bg);
  border-color: var(--mq-danger-border);
  color: var(--mq-danger-text);
}

.link-danger {
  border: none;
  background: transparent;
  color: var(--mq-danger-text);
  font-size: var(--mq-font-12);
  cursor: pointer;
}

.modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--mq-space-5);
  background: var(--mq-bg-muted);
}

.modal-card {
  width: min(780px, 100%);
  max-height: 86vh;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-4);
  padding: var(--mq-space-5);
  background: var(--mq-bg-surface);
  border: 1px solid var(--mq-border-strong);
  border-radius: var(--mq-radius-overlay);
  box-shadow: var(--mq-shadow-md);
}

.modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.modal-header h3 {
  margin: 0;
  font-size: var(--mq-font-16);
}

.modal-hint {
  margin: 0;
  font-size: var(--mq-font-13);
  color: var(--mq-text-secondary);
}

.sample-list {
  display: flex;
  flex-direction: column;
  gap: var(--mq-space-3);
}

.modal-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding-top: var(--mq-space-2);
  border-top: 1px solid var(--mq-border);
}

@media (max-width: 1100px) {
  .workspace-grid,
  .sections-grid,
  .radio-group,
  .meta-grid {
    grid-template-columns: 1fr;
  }
}
</style>
