<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Modal as AModal } from 'ant-design-vue'
import MqIcon from '@/components/icons/MqIcon.vue'
import type { MdtBlock, MdtDraft, PanoramaCaseRef } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from './utils/qcTaskTime'
import MdtMaterialBody, { mdtSections } from './components/MdtMaterialBody.vue'
import MdtReviewPanel from './components/MdtReviewPanel.vue'
import { useMdtExport } from './components/useMdtExport'
import { useMdtReview } from './components/useMdtReview'

const props = defineProps<{ caseRef: PanoramaCaseRef; materialId: string }>()
const emit = defineEmits<{ back: []; regenerate: [draft: MdtDraft, hint: string] }>()
const review = useMdtReview(props)
const {
  draft,
  loading,
  failure,
  busy,
  conflict,
  error,
  dialog,
  editing,
  input,
  evidence,
  comparison,
  editable,
  signReason,
  canArchive,
  canRegenerate,
  canEvidence,
  canCompare,
  canDelete,
  close,
  load,
  edit,
  confirmIssue,
  confirmSection,
  acknowledge,
  commit,
  readEvidence,
  readComparison,
} = review
const { withAiAppendix, exporting, exportFailure, copied, exportReason, exportDisabled, runExport } =
  useMdtExport(props, review)
const exportLabels = { text: '复制纯文本', docx: 'Word', pdf: 'PDF' } as const
const declaration = computed(() => {
  const d = draft.value
  if (d?.status === 'draft') return 'AI 辅助生成，以原始病历为准，待审核'
  return d?.review_declaration || 'AI 辅助生成，以原始病历为准'
})
const modes = { live: '在院实时', replay: '回放', post_discharge: '出院后复盘材料' }
const scenes = { internal: '院内', remote: '远程', external: '院外' }
const statuses = { draft: '草稿 · 待审核', reviewed: '已审核', archived: '已归档' }
const sections = computed(() => (draft.value ? mdtSections(draft.value) : []))
const directory = computed(() =>
  sections.value.map(({ id, title, blocks }) => ({
    id,
    title,
    count:
      blocks.filter((block) => block.verification_issues?.length).length +
      (id === '3a' ? (draft.value?.stats_json.unread_alerts ?? 0) : 0),
  })),
)
const metrics = computed(() => {
  const d = draft.value
  if (!d) return []
  const { intensive_docs, light_docs, reference_count, pending_count } = d.stats_json
  const gaps = d.content_json.gaps
  return [
    { label: '参考文书', count: intensive_docs + light_docs, unit: '份' },
    { label: '引用', count: reference_count, unit: '条' },
    { label: '待确认', count: pending_count, unit: '句' },
    { label: '资料缺口', count: gaps.qc.length + gaps.department_checklist.length, unit: '项' },
  ]
})
const body = ref<InstanceType<typeof MdtMaterialBody>>()
const panel = ref<InstanceType<typeof MdtReviewPanel>>()
const active = ref('1')
const side = ref<'contents' | 'panel'>()
const fromQueue = ref(false)
const nav = ref<HTMLElement>()
const switcher = ref<HTMLElement>()
function closeSide() {
  if (!side.value) return
  side.value = undefined
  switcher.value
    ?.querySelector<HTMLButtonElement>('[aria-expanded="true"]')
    ?.focus({ preventScroll: true })
}
async function toggleSide(name: 'contents' | 'panel') {
  if (side.value === name) return closeSide()
  side.value = name
  await nextTick()
  if (name === 'panel') panel.value?.focusQueue()
  else nav.value?.querySelector<HTMLButtonElement>('[aria-current]')?.focus()
}
watch(draft, (d) => {
  if (!d) {
    side.value = undefined
    active.value = '1'
    fromQueue.value = false
  }
})
async function locate(section: string, blockId?: string) {
  active.value = section
  side.value = undefined
  fromQueue.value = true
  await nextTick()
  body.value?.focusSection(section, blockId)
}
async function fromDirectory(section: string) {
  active.value = section
  side.value = undefined
  await nextTick()
  body.value?.focusSection(section)
}
async function returnToQueue() {
  side.value = 'panel'
  fromQueue.value = false
  await nextTick()
  panel.value?.focusQueue()
}
function regenerate(hint?: MdtBlock) {
  if (draft.value && canRegenerate.value && !busy.value && !conflict.value && review.current())
    emit('regenerate', draft.value, hint?.block_id ?? '')
}
const signLabel = computed(() =>
  draft.value?.pending_director
    ? '主任复签'
    : draft.value?.require_director_review
      ? '提交初审'
      : '审核通过',
)
const modalTitle = computed(() =>
  dialog.value
    ? {
        evidence: '查看原文',
        edit: '修改此句',
        delete: '删除此句',
        sign: signLabel.value,
        archive: '归档材料',
      }[dialog.value]
    : '',
)
function cancel() {
  if (busy.value) return
  if (dialog.value === 'delete' && !conflict.value) dialog.value = 'edit'
  else close()
}
</script>

<template>
  <main class="mq-page review-page">
    <header class="mq-page-head">
      <div class="mq-page-head__copy">
        <div class="mq-page-eyebrow">
          AI 病历速读 · MDT 讨论材料
        </div>
        <h1 class="mq-page-title">
          MDT 讨论材料
        </h1>
      </div>
      <div class="mq-page-head__actions">
        <span
          v-if="draft"
          class="mq-status"
          :class="{
            'mq-status--warning': draft.status === 'draft',
            'mq-status--success': draft.status === 'reviewed',
          }"
          role="status"
        >
          {{ draft.pending_director ? '待科主任二审' : statuses[draft.status] }}
        </span>
        <button
          type="button"
          class="mq-btn"
          @click="emit('back')"
        >
          <MqIcon
            name="back"
            :size="16"
          />返回速读
        </button>
        <template v-if="draft">
          <button
            v-for="(label, format) in exportLabels"
            :key="format"
            type="button"
            class="mq-btn"
            :disabled="exportDisabled"
            :aria-busy="exporting?.format === format"
            aria-describedby="mdt-export-hint"
            @click="runExport(format)"
          >
            <MqIcon
              :name="format === 'text' ? 'copy' : 'download'"
              :size="16"
            />{{ label }}
          </button>
          <button
            v-if="draft.status === 'draft'"
            type="button"
            class="mq-btn mq-btn--primary"
            :disabled="busy || !!signReason"
            @click="dialog = 'sign'"
          >
            {{ signLabel }}
          </button>
          <button
            v-else-if="canArchive"
            type="button"
            class="mq-btn"
            :disabled="busy"
            @click="dialog = 'archive'"
          >
            归档材料
          </button>
        </template>
      </div>
    </header>
    <div
      v-if="loading"
      class="mq-card mq-card--padded"
      role="status"
    >
      正在读取材料和审核进度…
    </div>
    <div
      v-else-if="failure"
      class="mq-card mq-card--padded"
      role="alert"
    >
      {{ failure }}
      <button
        v-if="failure.includes('重试')"
        class="mq-btn"
        @click="load"
      >
        重试
      </button>
    </div>
    <template v-else-if="draft">
      <div class="review-meta review-export">
        <span id="mdt-export-hint">
          {{ exportReason || (draft.scene === 'internal'
            ? '院内材料含敏感信息，请勿外传。'
            : scenes[draft.scene] + '材料将脱敏，请在外发前复核。') }}
        </span>
        <template v-if="!exportReason">
          <label class="review-appendix">
            <input
              v-model="withAiAppendix"
              type="checkbox"
              :disabled="exportDisabled"
            >
            附录含未采纳的 AI 提示和用药风险
          </label>
          <strong v-if="withAiAppendix">附录仅供讨论，不作为诊疗依据。</strong>
        </template>
        <strong
          v-if="exportFailure"
          role="alert"
        >{{ exportFailure }}</strong>
        <span
          v-else-if="exporting || copied"
          role="status"
        >{{ exporting ? '正在准备' + exportLabels[exporting.format] + '…' : '纯文本已复制。' }}</span>
      </div>
      <section
        class="review-hero"
        aria-label="当前病例"
      >
        <div class="review-copy">
          <div>
            {{ modes[draft.mode] }} · 截至 {{ formatPaddedQcTaskDateTime(draft.cutoff_time) }} /
            {{ scenes[draft.scene] }}{{ draft.length === 'standard' ? '标准' : '精简' }}版 V{{
              draft.version
            }}
          </div>
          <h2>{{ draft.content_json.title.text }}</h2>
          <div
            v-for="(point, index) in draft.content_json.discussion_points"
            :key="index"
            class="review-question"
          >
            <span class="mq-mono">{{ String(index + 1).padStart(2, '0') }}</span>
            <span>{{ point.text }}
              <small v-if="point.origin !== 'doctor'">{{
                point.origin === 'ai' ? '来自补充建议' : '来自会诊申请'
              }}</small></span>
          </div>
          <div class="departments">
            拟请科室 · {{ draft.content_json.departments.join('、') || '未指定' }}
          </div>
        </div>
        <dl class="review-metrics">
          <div
            v-for="metric in metrics"
            :key="metric.label"
          >
            <dt>{{ metric.label }}</dt>
            <dd>
              {{ metric.count }}<small>{{ metric.unit }}</small>
            </dd>
          </div>
        </dl>
      </section>
      <div class="review-meta">
        <span>{{ declaration }} · 仅限本次会诊讨论</span>
        <span
          v-if="draft.status === 'draft'"
          class="compact-signature"
        >{{
          signReason || '请核对本版材料后签署。'
        }}</span>
        <strong v-if="draft.source_outdated">病历已有更新，本版材料保持不变。</strong>
        <button
          v-if="draft.source_outdated && canRegenerate"
          class="mq-btn"
          :disabled="busy || conflict"
          @click="regenerate()"
        >
          重新生成新版本
        </button>
      </div>
      <div
        v-if="(conflict || error) && !dialog"
        class="mq-card review-message"
        role="alert"
      >
        {{ conflict ? '版本冲突，材料已更新。请重新加载后再操作。' : error }}
        <button
          v-if="conflict"
          class="mq-btn"
          @click="load"
        >
          重新加载
        </button>
      </div>

      <div
        ref="switcher"
        class="review-switch"
        @keydown.esc="closeSide"
      >
        <button
          class="mq-btn"
          :aria-expanded="side === 'contents'"
          @click="toggleSide('contents')"
        >
          <MqIcon name="stack" />材料目录
        </button>
        <button
          class="mq-btn"
          :aria-expanded="side === 'panel'"
          @click="toggleSide('panel')"
        >
          <MqIcon name="task" />核查清单
        </button>
        <button
          v-if="fromQueue"
          class="mq-btn mq-btn--primary"
          @click="returnToQueue"
        >
          返回清单
        </button>
      </div>
      <div
        class="review-layout"
        @keydown.esc="closeSide"
      >
        <nav
          ref="nav"
          class="mq-card review-directory"
          aria-label="材料目录"
          :class="{ 'side-open': side === 'contents' }"
        >
          <h2>目录</h2>
          <button
            v-for="section in directory"
            :key="section.id"
            :aria-current="active === section.id ? 'location' : undefined"
            :class="{ 'has-issue': section.count }"
            @click="fromDirectory(section.id)"
          >
            <span class="mq-mono">{{ section.id.padStart(2, '0') }}</span>
            <span>{{ section.title }}</span>
            <strong
              v-if="section.count"
              :aria-label="'待处理 ' + section.count + ' 项'"
            >{{
              section.count
            }}</strong>
          </button>
          <div
            class="directory-summary"
            aria-live="polite"
          >
            待确认 {{ draft.stats_json.pending_count }} 句<br>未阅异常
            {{ draft.stats_json.unread_alerts }} 项
          </div>
          <button
            v-if="fromQueue"
            class="mq-btn return-queue"
            @click="returnToQueue"
          >
            返回清单
          </button>
        </nav>
        <MdtMaterialBody
          ref="body"
          :draft="draft"
          :readonly="!editable"
          :busy="busy"
          :can-evidence="canEvidence"
          @edit="edit"
          @confirm="confirmIssue"
          @confirm-section="confirmSection"
          @evidence="readEvidence"
          @acknowledge="acknowledge"
          @adopt="regenerate"
        />
        <MdtReviewPanel
          ref="panel"
          :class="{ 'side-open': side === 'panel' }"
          :draft="draft"
          :sections="sections"
          :sign-reason="signReason"
          :can-compare="!!canCompare"
          :comparison="comparison"
          @locate="locate"
          @compare="readComparison"
        />
      </div>

      <a-modal
        :open="!!dialog"
        wrap-class-name="mq-modal mdt-review-modal"
        :footer="null"
        :mask-closable="false"
        :closable="!busy"
        :keyboard="!busy"
        @cancel="cancel"
      >
        <template #title>
          <div class="review-modal-title">
            <MqIcon name="doc" />{{ modalTitle }}
          </div>
        </template>
        <div
          v-if="dialog"
          class="review-dialog"
        >
          <template v-if="dialog === 'evidence'">
            <p class="mq-field__hint">
              仅显示本版取材范围内的授权片段。
            </p>
            <p
              v-if="evidence?.loading"
              role="status"
            >
              正在读取原文…
            </p>
            <p
              v-else-if="evidence?.error"
              role="alert"
            >
              {{ evidence.error }}<button
                class="mq-btn"
                @click="readEvidence()"
              >
                重试
              </button>
            </p>
            <div
              v-else-if="evidence?.data?.length"
              class="evidence-list"
            >
              <section
                v-for="(item, index) in evidence.data"
                :key="index"
                class="mq-soft evidence-entry"
              >
                <template v-if="item.available">
                  <strong>{{ item.source }} · {{ formatPaddedQcTaskDateTime(item.time) }}</strong>
                  <p v-if="item.quote">
                    {{ item.before }}<mark>{{ item.quote }}</mark>{{ item.after }}
                  </p>
                  <p v-else>
                    未找到对应原句。
                  </p>
                </template>
                <span v-else>未找到对应原句。</span>
              </section>
            </div>
            <p v-else>
              未找到对应原句。
            </p>
            <button
              class="mq-btn"
              @click="cancel"
            >
              关闭
            </button>
          </template>
          <template v-else>
            <template v-if="dialog === 'edit'">
              <label class="mq-field">
                <span class="mq-field__label">请根据原始记录核实并改写，保存后将重新校验。</span>
                <textarea
                  v-model="input"
                  class="mq-input"
                  aria-label="修改此句"
                  rows="5"
                  :disabled="busy || conflict"
                />
              </label>
              <button
                v-if="canDelete"
                class="delete-link"
                :disabled="busy"
                @click="dialog = 'delete'"
              >
                删除此句
              </button>
            </template>
            <template v-else-if="dialog === 'delete'">
              <div class="mq-soft evidence-entry">
                {{ editing?.text }}
              </div>
              <p>删除后将重新校验本版材料，确认删除此句？</p>
            </template>
            <template v-else>
              <div class="mq-soft evidence-entry">
                V{{ draft.version }} · {{ draft.content_json.title.text }}
                <p v-if="dialog === 'sign'">
                  {{ declaration }} · 仅限本次会诊讨论
                </p>
              </div>
              <p>
                {{
                  dialog === 'archive'
                    ? '归档后本版仅可查看，不可再编辑、签署或导出。'
                    : draft.require_director_review && !draft.pending_director
                      ? '初审后将锁定本版正文，须由另一位获授权科主任复签。'
                      : '请确认已核对原始病历和全部讨论点。签署后，本版正文将锁定。'
                }}
              </p>
            </template>
            <div
              v-if="conflict"
              role="alert"
              class="review-message"
            >
              版本冲突，材料已更新。重新加载将放弃本次未保存的修改。
              <button
                class="mq-btn"
                @click="load"
              >
                重新加载
              </button>
            </div>
            <div
              v-else-if="error"
              role="alert"
              class="review-message"
            >
              {{ error }}
            </div>
            <div class="review-dialog-actions">
              <button
                class="mq-btn"
                :disabled="busy"
                @click="cancel"
              >
                取消
              </button>
              <button
                class="mq-btn mq-btn--primary"
                :disabled="busy || conflict || (dialog === 'edit' && !input.trim())"
                @click="commit"
              >
                {{
                  busy
                    ? '正在提交…'
                    : dialog === 'edit'
                      ? '保存'
                      : dialog === 'delete'
                        ? '确认删除'
                        : dialog === 'archive'
                          ? '确认归档'
                          : '确认签署'
                }}
              </button>
            </div>
          </template>
        </div>
      </a-modal>
    </template>
  </main>
</template>
<style scoped src="./styles/mdt-review.css"></style>
