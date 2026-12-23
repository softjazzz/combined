<template>
  <section
    class="mq-card mq-card--padded pipeline-panel"
    aria-labelledby="pipeline-title"
  >
    <div class="mq-card__head">
      <div>
        <h2
          id="pipeline-title"
          class="mq-card__title"
        >
          数据同步管理
        </h2>
        <p class="mq-card__desc">
          查看东华同步任务、日期单元和禁用计划草稿；同步服务独立运行。
        </p>
      </div>
      <a-button
        :loading="loading"
        :disabled="busy"
        @click="load"
      >
        重新加载配置
      </a-button>
    </div>
    <a-alert
      v-if="error"
      type="error"
      show-icon
      :message="error"
      role="alert"
    />
    <template v-if="configuration">
      <p
        class="pipeline-source"
        data-testid="pipeline-independent_cdm"
      >
        东华 Caché → 独立同步服务 → 独立CDM
      </p>
      <div class="pipeline-toolbar">
        <label><input
          v-model="draft.independent_enabled"
          type="checkbox"
          :disabled="busy || loading"
        >
          启用独立同步任务入口</label>
        <a-button
          :loading="saving"
          :disabled="busy || loading"
          @click="save"
        >
          保存任务入口设置
        </a-button>
        <span
          v-if="saved"
          role="status"
        >已保存；未启动同步或质控。</span>
      </div>
      <p class="pipeline-source">
        当前临床读取：<strong>{{
          configuration.runtime.clinical_read_source === 'independent_cdm'
            ? '独立CDM（已配置入口）'
            : '原业务库CDM'
        }}</strong>。
        抽取链路的选择不自动切换读取来源；读取连接由部署配置启用。PDF材料副本继续读取原登记材料。
      </p>
      <p class="pipeline-note">
        {{ configuration.runtime.read_scope }}。业务库继续保存用户、质控任务、结果和缓存。
      </p>
      <a-alert
        v-if="configuration.runtime.cdm_configuration_valid === false"
        type="error"
        show-icon
        message="独立CDM读取配置无效，请由部署人员核对URL和凭据文件；不会回退读取原业务库。"
      />
      <template v-if="selected === 'independent_cdm'">
        <div class="pipeline-independent">
          <div class="pipeline-toolbar">
            <h3>Caché → 独立同步服务 → 独立CDM</h3>
            <a-button
              :loading="checking"
              :disabled="busy || loading"
              @click="check"
            >
              检查服务与可用接口
            </a-button>
            <a-button
              :loading="refreshing"
              :disabled="busy || loading"
              @click="refresh"
            >
              刷新任务记录
            </a-button>
          </div>
          <p>
            服务连接{{
              configuration.runtime.control_configured ? '已配置' : '未配置'
            }}；API地址与访问凭据由部署配置提供，页面不保存密码。
          </p>
          <p class="pipeline-note">
            {{ catalog ? `单次最多 ${catalog.session.max_manual_days} 天，最晚 ${catalog.session.last_complete_date}（${catalog.session.timezone}）` : '日期范围与操作权限待服务检查后确认' }}。
            {{ SYNC_STATUS_UNIFIED_NOTE }}
          </p>
          <div class="pipeline-fields">
            <label data-testid="pipeline-start">
              开始日期
              <a-date-picker
                :value="startDate"
                @update:value="startDate = typeof $event === 'string' ? $event : ''"
                value-format="YYYY-MM-DD"
                :disabled-date="isDateAfterLastComplete"
                :disabled="scopeLocked"
                class="pipeline-date-picker"
              />
            </label>
            <label data-testid="pipeline-end">
              结束日期
              <a-date-picker
                :value="endDate"
                @update:value="endDate = typeof $event === 'string' ? $event : ''"
                value-format="YYYY-MM-DD"
                :disabled-date="isDateAfterLastComplete"
                :disabled="scopeLocked"
                class="pipeline-date-picker"
              />
            </label>
            <label>执行方式<select
              v-model="mode"
              :disabled="scopeLocked"
            >
              <option value="dry">只做预检</option>
              <option value="replay">抽取并发布至独立CDM</option>
            </select></label>
          </div>
          <label
            v-if="catalog"
            class="pipeline-interface-label"
          >本次来源（已批准 {{ catalog.interfaces.length }} 项）
            <a-select
              v-model:value="interfaces"
              mode="multiple"
              :disabled="scopeLocked"
              :max-tag-count="3"
              :options="catalog.interfaces.map((value) => ({ value, label: value }))"
              placeholder="选择本次抽取来源"
            />
          </label>
          <p v-else>
            尚未检查服务，请先获取批准的接口清单。
          </p>
          <label class="pipeline-confirm"><input
            v-model="confirmed"
            type="checkbox"
            :disabled="busy"
          > 已核对日期和来源；{{
            mode === 'dry' ? '本次仅预检' : '本次允许服务抽取并发布至独立CDM'
          }}
          </label>
          <div class="pipeline-toolbar">
            <a-button
              type="primary"
              :loading="submitting"
              :disabled="!canSubmit || busy"
              @click="submit"
            >
              {{
                unresolvedOperation
                  ? '使用原操作标识重试提交'
                  : mode === 'dry'
                    ? '提交预检任务'
                    : '提交同步任务'
              }}
            </a-button>
            <span v-if="!configuration.settings.independent_enabled">请先启用并保存独立链路配置。</span>
          </div>
          <p
            v-if="unresolvedOperation"
            class="pipeline-note"
          >
            上次提交尚未确认。重试将保留原范围和幂等标识；请先刷新任务记录，避免重复操作。
          </p>
          <p
            v-if="historyError"
            role="alert"
          >
            {{ historyError }}
          </p>
          <div
            v-if="jobs !== null"
            class="pipeline-history"
          >
            <p v-if="jobs.length === 0">
              服务未返回本链路任务记录。
            </p>
            <article
              v-for="item in presentedJobs"
              :key="item.job.job_id"
              class="pipeline-job"
              :data-testid="`pipeline-job-${item.job.job_id}`"
            >
              <div class="pipeline-job__head">
                <span class="pipeline-job__mode">{{ item.job.mode === 'dry' ? '预检任务' : '同步任务' }}</span>
                <span class="pipeline-job__id mq-mono">任务 {{ item.job.job_id }}</span>
                <span class="pipeline-job__time">{{ item.job.updated_at || item.job.created_at || '时间未返回' }}</span>
              </div>
              <dl class="pipeline-job__dimensions">
                <div class="pipeline-job__dimension">
                  <dt>同步执行</dt>
                  <dd>
                    <span
                      :class="statusPillClass(item.view.execution.tone)"
                      data-testid="sync-dimension-execution"
                    >{{ item.view.execution.label }}</span>
                    <span class="pipeline-job__meta">{{ item.view.execution.unitSummaryText }}</span>
                  </dd>
                </div>
                <div class="pipeline-job__dimension">
                  <dt>数据完整性</dt>
                  <dd>
                    <span
                      :class="statusPillClass(item.view.completeness.tone)"
                      data-testid="sync-dimension-completeness"
                      :title="item.view.completeness.detail"
                    >{{ item.view.completeness.compactLabel }}</span>
                    <span
                      v-if="item.view.completeness.code === 'source_limited_unverified'"
                      class="pipeline-job__meta"
                    >存在来源受限接口，未证明住院资料齐全</span>
                  </dd>
                </div>
                <div class="pipeline-job__dimension">
                  <dt>病历质控</dt>
                  <dd>
                    <span
                      :class="statusPillClass(item.view.qc.tone)"
                      data-testid="sync-dimension-qc"
                    >{{ item.view.qc.label }}</span>
                  </dd>
                </div>
              </dl>
              <p
                v-if="item.view.zeroRowsNote"
                class="pipeline-job__hint"
              >
                {{ item.view.zeroRowsNote }}
              </p>
              <p
                v-if="item.job.error?.code"
                class="pipeline-job__error"
              >
                失败原因：{{ item.job.error.code }}
              </p>
              <div class="pipeline-toolbar">
                <a-button
                  v-if="['queued', 'running', 'recovery_required'].includes(item.job.status)"
                  :disabled="busy || item.job.cancel_requested || !canRun"
                  @click="act(item.job, 'cancel')"
                >
                  {{ item.job.cancel_requested ? '取消已请求' : '取消任务' }}
                </a-button>
                <a-button
                  v-if="['failed', 'recovery_required'].includes(item.job.status)"
                  :disabled="busy || !configuration.settings.independent_enabled || !canRun"
                  @click="act(item.job, 'retry')"
                >
                  重试未完成单元
                </a-button>
                <a-button
                  :disabled="busy"
                  @click="detailId = item.job.job_id"
                >
                  查看日期单元
                </a-button>
              </div>
            </article>
          </div>
          <SyncJobDetailDrawer
            :job-id="detailId"
            :can-retry="canRun && configuration.settings.independent_enabled && !busy"
            @close="detailId = null"
            @retry="act($event, 'retry')"
          />
          <SyncScheduleDraftPanel
            v-if="catalog"
            :key="catalogGeneration"
            :catalog="catalog"
            @lock="draftLocked = $event"
          />
        </div>
      </template>
    </template>
  </section>
</template>

<script setup lang="ts">
import { DatePicker as ADatePicker } from 'ant-design-vue'
import type { Dayjs } from 'dayjs'
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { isAxiosError } from 'axios'
import { useAuthStore } from '@/stores/auth'
import SyncJobDetailDrawer from './SyncJobDetailDrawer.vue'
import SyncScheduleDraftPanel from './SyncScheduleDraftPanel.vue'
import {
  presentIndependentSyncJob,
  statusPillClass,
  SYNC_STATUS_UNIFIED_NOTE,
} from './syncStatusPresentation'
import {
  dataPipelinesApi,
  type DataPipeline,
  type DataPipelineConfiguration,
  type IndependentCatalog,
  type IndependentSyncJob,
  type IndependentSyncRequest,
} from '@/api/dataPipelines'

const emit = defineEmits<{ selection: [value: DataPipeline]; ready: [value: boolean] }>()
const auth = useAuthStore()
const configuration = ref<DataPipelineConfiguration | null>(null)
const draft = reactive({
  version: 0,
  default_pipeline: 'legacy_pg' as DataPipeline,
  independent_enabled: false,
})
const selected = ref<DataPipeline>('legacy_pg')
const loading = ref(false),
  saving = ref(false),
  checking = ref(false),
  refreshing = ref(false),
  submitting = ref(false),
  acting = ref(false)
const draftLocked = ref(false)
const busy = computed(
  () => saving.value || checking.value || submitting.value || acting.value || refreshing.value || draftLocked.value,
)
const error = ref(''),
  historyError = ref(''),
  saved = ref(false)
const catalog = ref<IndependentCatalog | null>(null)
function isDateAfterLastComplete(date: Dayjs) {
  const lastComplete = catalog.value?.session.last_complete_date
  return !!lastComplete && date.format('YYYY-MM-DD') > lastComplete
}
const detailId = ref<string | null>(null), catalogGeneration = ref(0)
const jobs = ref<IndependentSyncJob[] | null>(null)
const historyStale = ref(false)
const startDate = ref(''),
  endDate = ref(''),
  interfaces = ref<string[]>([]),
  mode = ref<'dry' | 'replay'>('dry'),
  confirmed = ref(false)
const unresolvedOperation = ref<IndependentSyncRequest | null>(null)
const scopeLocked = computed(() => busy.value || unresolvedOperation.value !== null)
let epoch = 0,
  loadId = 0
const presentedJobs = computed(() =>
  (jobs.value || []).map((job) => ({
    job,
    view: presentIndependentSyncJob(job, { stale: historyStale.value }),
  })),
)
const canSubmit = computed(() =>
  Boolean(
    configuration.value?.settings.independent_enabled &&
      catalog.value && canRun.value && dateScopeValid.value &&
      confirmed.value &&
      startDate.value &&
      endDate.value &&
      interfaces.value.length,
  ),
)
const canRun = computed(() => catalog.value?.session.permissions.includes('run') === true)
const dateScopeValid = computed(() => {
  if (!catalog.value || !startDate.value || !endDate.value) return false
  const start = Date.parse(`${startDate.value}T00:00:00Z`), end = Date.parse(`${endDate.value}T00:00:00Z`)
  return Number.isFinite(start) && Number.isFinite(end) && start <= end &&
    (end - start) / 86400000 < catalog.value.session.max_manual_days && endDate.value <= catalog.value.session.last_complete_date
})

function createSafeUuid(): string {
  const cryptoObj = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return cryptoObj.randomUUID()
  }
  const bytes = new Uint8Array(16)
  if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') {
    cryptoObj.getRandomValues(bytes)
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256)
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function select(value: DataPipeline) {
  if (value !== 'independent_cdm') return
  selected.value = value
  saved.value = false
  emit('selection', value)
}
async function load() {
  const ticket = ++loadId,
    generation = epoch
  loading.value = true
  error.value = ''
  try {
    const data = await dataPipelinesApi.configuration()
    if (generation !== epoch || ticket !== loadId) return
    configuration.value = data
    Object.assign(draft, data.settings)
    select('independent_cdm')
    emit('ready', true)
  } catch {
    if (generation === epoch && ticket === loadId) {
      configuration.value = null
      emit('ready', false)
      error.value = '链路配置读取失败，未使用默认值冒充已加载配置。请重新加载。'
    }
  } finally {
    if (generation === epoch && ticket === loadId) loading.value = false
  }
}
async function save() {
  const generation = epoch
  saving.value = true
  error.value = ''
  saved.value = false
  try {
    const loadedFixedCdmDisabled =
      configuration.value?.settings.default_pipeline === 'independent_cdm' &&
      !configuration.value?.settings.independent_enabled
    const payload = {
      ...draft,
      default_pipeline: (draft.independent_enabled || loadedFixedCdmDisabled
        ? 'independent_cdm'
        : 'legacy_pg') as DataPipeline,
    }
    const data = await dataPipelinesApi.save(payload)
    if (generation !== epoch) return
    configuration.value = data
    Object.assign(draft, data.settings)
    saved.value = true
  } catch {
    if (generation === epoch)
      error.value = '保存失败，请检查部署配置；若配置已被其他管理员修改，请重新加载。'
  } finally {
    if (generation === epoch) saving.value = false
  }
}
async function check() {
  const generation = epoch
  checking.value = true
  error.value = ''
  catalog.value = null
  catalogGeneration.value++
  detailId.value = null
  confirmed.value = false
  try {
    const data = await dataPipelinesApi.check()
    if (generation !== epoch) return
    catalog.value = data
    interfaces.value = interfaces.value.filter((value) => data.interfaces.includes(value))
  } catch {
    if (generation === epoch)
      error.value = '独立同步服务检查失败；请核对地址、凭据、批准范围及网络。未启动抽取。'
  } finally {
    if (generation === epoch) checking.value = false
  }
}
async function refresh() {
  const generation = epoch
  refreshing.value = true
  historyError.value = ''
  try {
    const data = await dataPipelinesApi.jobs()
    if (generation === epoch) {
      jobs.value = data
      historyStale.value = false
    }
  } catch {
    if (generation === epoch) {
      historyStale.value = true
      historyError.value = '任务记录读取失败；保留上次已读取状态（不作为当前成功确认依据），请重试刷新。'
    }
  } finally {
    if (generation === epoch) refreshing.value = false
  }
}
function remember(job: IndependentSyncJob) {
  historyStale.value = false
  jobs.value = [job, ...(jobs.value || []).filter((item) => item.job_id !== job.job_id)]
}
async function submit() {
  if (!canSubmit.value || busy.value) return
  const generation = epoch
  // 未确认应答时保留原始请求与ID；不能因网络重试另建一个同步任务。
  const payload = unresolvedOperation.value || {
    operation_id: createSafeUuid(),
    start_date: startDate.value,
    end_date: endDate.value,
    interfaces: [...interfaces.value],
    mode: mode.value,
    publish: mode.value === 'replay',
  }
  unresolvedOperation.value = payload
  submitting.value = true
  error.value = ''
  try {
    const job = await dataPipelinesApi.submit(payload)
    if (generation !== epoch) return
    remember(job)
    unresolvedOperation.value = null
    confirmed.value = false
  } catch (cause) {
    if (generation === epoch) {
      const status = isAxiosError(cause) ? cause.response?.status : undefined
      if (status && status >= 400 && status < 500 && status !== 408)
        unresolvedOperation.value = null
      error.value = unresolvedOperation.value
        ? '提交未确认；请先刷新任务记录，再使用原标识重试。没有自动创建质控任务。'
        : '提交被拒绝，请核对范围和权限；未自动重复提交或创建质控任务。'
    }
  } finally {
    if (generation === epoch) submitting.value = false
  }
}
async function act(job: IndependentSyncJob, action: 'cancel' | 'retry') {
  if (busy.value || !canRun.value || (action === 'retry' && !configuration.value?.settings.independent_enabled)) return
  const generation = epoch
  acting.value = true
  error.value = ''
  try {
    const data = await dataPipelinesApi.action(job.job_id, action)
    if (generation === epoch) remember(data)
  } catch {
    if (generation === epoch) error.value = '操作尚未确认；请刷新任务状态，系统未自动重复提交。'
  } finally {
    if (generation === epoch) acting.value = false
  }
}
watch(
  [startDate, endDate, interfaces, mode],
  () => {
    confirmed.value = false
  },
  { deep: true },
)
watch(
  () => `${auth.user?.id ?? ''}:${[...auth.userRoles].sort().join(',')}`,
  () => {
    epoch++
    configuration.value = null
    catalog.value = null
    jobs.value = null
    historyStale.value = false
    detailId.value = null
    draftLocked.value = false
    unresolvedOperation.value = null
    loading.value = false
    saving.value = false
    checking.value = false
    refreshing.value = false
    submitting.value = false
    acting.value = false
    error.value = '账号权限已变化，请重新加载配置。'
    emit('ready', false)
  },
)
onMounted(load)
onUnmounted(() => {
  epoch++
})
</script>

<style scoped>
.pipeline-panel {
  margin-bottom: 20px;
}
.pipeline-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 16px 0;
}
.pipeline-option {
  padding: 16px;
  border: 1px solid var(--mq-border, #e2e8f0);
  border-radius: 12px;
  background: var(--mq-surface, #fff);
  text-align: left;
  color: inherit;
  cursor: pointer;
}
.pipeline-option strong,
.pipeline-option span {
  display: block;
}
.pipeline-option span {
  margin-top: 6px;
  font-size: 13px;
  color: var(--mq-text-muted, #64748b);
}
.pipeline-option.is-active {
  border-color: var(--mq-primary, #2563eb);
  background: var(--mq-primary-soft, #eaf2ff);
}
.pipeline-toolbar {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
  margin: 14px 0;
}
.pipeline-toolbar h3 {
  margin: 0;
  margin-right: auto;
}
.pipeline-source {
  margin: 18px 0 8px;
  line-height: 1.7;
}
.pipeline-note {
  color: var(--mq-text-muted, #64748b);
  line-height: 1.7;
}
.pipeline-independent {
  border-top: 1px solid var(--mq-border, #e2e8f0);
  margin-top: 18px;
  padding-top: 12px;
}
.pipeline-fields {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
  margin: 18px 0;
}
.pipeline-fields label {
  display: grid;
  gap: 6px;
}
.pipeline-date-picker {
  min-height: 36px;
  border-radius: 8px;
}
.pipeline-fields select {
  padding: 8px;
  border: 1px solid var(--mq-border, #e2e8f0);
  border-radius: 8px;
  background: white;
}
.pipeline-interface-label {
  display: grid;
  gap: 8px;
  margin-bottom: 16px;
}
.pipeline-confirm {
  display: flex;
  gap: 8px;
  align-items: flex-start;
}
.pipeline-job {
  padding: 16px 0;
  border-top: 1px solid var(--mq-border, #e2e8f0);
  overflow-wrap: anywhere;
}
.pipeline-job > div:first-child {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
}
.pipeline-job p {
  margin: 6px 0;
}
.pipeline-job__head {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.pipeline-job__mode {
  font-weight: 600;
  color: var(--mq-text-primary);
}
.pipeline-job__id,
.pipeline-job__time {
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
}
.pipeline-job__dimensions {
  display: grid;
  gap: 8px;
  margin: 8px 0 10px;
  padding: 12px 14px;
  border-radius: var(--mq-radius-control);
  background: var(--mq-bg-subtle);
  border: 1px solid var(--mq-border);
}
.pipeline-job__dimension {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
}
.pipeline-job__dimension dt {
  margin: 0;
  color: var(--mq-text-tertiary);
  font-size: var(--mq-font-12);
  font-weight: 600;
}
.pipeline-job__dimension dd {
  margin: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.pipeline-job__meta {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-13);
  line-height: 1.5;
}
.pipeline-job__hint {
  color: var(--mq-text-secondary);
  font-size: var(--mq-font-12);
  line-height: 1.5;
}
.pipeline-job__error {
  color: var(--mq-danger-text);
  font-size: var(--mq-font-13);
  font-weight: 500;
}
@media (max-width: 760px) {
  .pipeline-options {
    grid-template-columns: 1fr;
  }
  .pipeline-job__dimension {
    grid-template-columns: 1fr;
    gap: 4px;
  }
}
</style>
