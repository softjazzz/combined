<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, shallowRef, ref } from 'vue'
import {
  getMdtJob,
  getMdtDraft,
  type MdtJob,
  type MdtDraft,
  type PanoramaCaseRef,
} from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'
import type { MdtSelection } from './useMdtGeneration'
import MdtDraftPreview from './MdtDraftPreview.vue'

const props = defineProps<{
  selection: MdtSelection
  historyOnly: boolean
  caseRef: PanoramaCaseRef
  sourceUnchanged: () => boolean
  handleError: (error: unknown) => boolean
}>()
const emit = defineEmits<{ back: []; close: []; history: []; review: [id: string] }>()
const stages: Record<string, string> = {
  S1: '准备病例',
  S2: '核对异常线索',
  S3: '整理文书',
  S4: '抽取事实',
  S5: '撰写草稿',
  S6: '核对篇幅与清单',
  S7: '校验依据',
}
const errors: Record<string, string> = {
  source_changed: '取材范围已变化，请重新核对资料。',
  access_revoked: '当前授权已失效。',
  privacy_blocked: '隐私保护检查未通过，请核对输入。',
  model_unavailable: '模型服务暂不可用。',
  extraction_failed: '文书抽取未完成。',
  invalid_draft: '草稿结构不完整。',
  lease_expired: '任务中断且重试次数已用尽。',
}
const job = shallowRef<MdtJob>()
const draft = shallowRef<MdtDraft>()
const error = ref('')
const failed = computed(() => job.value?.status === 'failed')
let timer: ReturnType<typeof setTimeout> | undefined
let active = true
function current() {
  return active && props.sourceUnchanged()
}

// 不将缺少主要结构或统计的部分响应当作完整草稿展示。
function isComplete(detail: MdtDraft) {
  const d = detail.content_json
  return Boolean(
    detail.stats_json &&
      d?.title?.text &&
      d.summary?.length &&
      d.course?.length &&
      d.diagnoses?.length &&
      d.issues?.length &&
      d.issues.length === d.discussion_points?.length &&
      d.issues.every(
        (item) =>
          d.discussion_points[item.point_index - 1]?.text &&
          item.conflict?.text &&
          Array.isArray(item.evidence) &&
          Array.isArray(item.ask_departments),
      ) &&
      [
        d.key_findings,
        d.data_alerts,
        d.treatment,
        d.prior_consults,
        d.extra_hints,
        d.rule_hints,
        d.dept_focus,
        d.gaps?.qc,
        d.gaps?.department_checklist,
        d.departments,
        d.labs,
        d.exams,
        d.orders,
      ].every(Array.isArray),
  )
}

async function poll() {
  if (!current()) return
  error.value = ''
  const { material_id, job_id, status } = props.selection
  try {
    if (status !== 'draft' && job.value?.status !== 'succeeded') {
      const result = await getMdtJob(props.caseRef, job_id)
      if (!current()) return
      if (result.job_id !== job_id || result.material_id !== material_id) throw new Error()
      job.value = result
      if (result.status === 'failed') return
      if (result.status === 'queued' || result.status === 'running') {
        timer = setTimeout(poll, 2500)
        return
      }
      if (result.status !== 'succeeded') throw new Error()
    }
    const detail = await getMdtDraft(props.caseRef, material_id)
    if (!current()) return
    if (
      detail.material_id !== material_id ||
      (!detail.review_enabled && detail.status !== 'draft') ||
      !isComplete(detail)
    )
      throw new Error()
    if (detail.history_only !== undefined && detail.history_only !== props.historyOnly) {
      emit('history')
      return
    }
    draft.value = detail
  } catch (e) {
    if (current() && !props.handleError(e)) {
      error.value =
        job.value?.status === 'succeeded' || status === 'draft'
          ? '暂时无法读取完整草稿。'
          : '暂时无法读取进度。'
    }
  }
}
onMounted(poll)
onBeforeUnmount(() => {
  active = false
  clearTimeout(timer)
})
</script>

<template>
  <div class="mdt-body mdt-task">
    <div class="mdt-row">
      <h3>
        {{
          selection.mode === 'live'
            ? '在院实时'
            : selection.mode === 'replay'
              ? '出院回放'
              : '出院后复盘'
        }}
        · 截至 {{ formatPaddedQcTaskDateTime(selection.cutoff_time) }}
      </h3>
      <span
        v-if="draft"
        class="mq-status mq-status--warning"
      >第 {{ draft.version }} 版 ·
        {{
          draft.status === 'archived'
            ? '已归档'
            : draft.status === 'reviewed'
              ? '已审核'
              : draft.pending_director
                ? '待二审'
                : '草稿待审核'
        }}</span>
    </div>
    <section
      v-if="draft?.review_enabled"
      class="mq-soft mdt-block mdt-ready-card"
    >
      <h3>{{ draft.content_json.title.text }}</h3>
      <p class="mdt-ready-stats">
        待确认 {{ draft.stats_json.pending_count }} 句 · 未阅异常
        {{ draft.stats_json.unread_alerts }} 项
      </p>
      <div class="mdt-ready-actions">
        <button
          class="mq-btn mq-btn--primary"
          type="button"
          @click="$emit('review', draft.material_id)"
        >
          {{ !historyOnly && draft.status === 'draft' ? '进入审核' : '查看材料' }}
        </button>
      </div>
    </section>
    <MdtDraftPreview
      v-else-if="draft"
      :draft="draft"
    />
    <section
      v-else
      class="mq-soft mdt-block mdt-progress"
      aria-live="polite"
    >
      <div
        v-if="error"
        class="mdt-row"
        role="alert"
      >
        {{ error }}<button
          type="button"
          class="mq-btn"
          @click="poll"
        >
          重新读取
        </button>
      </div>
      <p
        v-else-if="failed"
        class="mdt-warning"
        role="alert"
      >
        生成失败 · {{ errors[job?.error_code || ''] || '任务未完成，请重新核对后再试。' }}
      </p>
      <template v-else-if="job && job.status !== 'succeeded'">
        <div class="mdt-row">
          <h3>
            {{ job.status === 'queued' ? '排队中' : '生成中' }}
            {{ job.stage ? ' · ' + (stages[job.stage] || job.stage) : '' }}
          </h3>
          <strong>{{ job.percent }}%</strong>
        </div>
        <progress
          max="100"
          :value="job.percent"
          aria-label="生成进度"
        />
        <p v-if="job.stage === 'S4' && job.total_batches">
          已完成 {{ job.completed_batches }} / {{ job.total_batches }} 批
        </p>
        <small>关闭后任务继续，可从「最近任务」查看进度。</small>
      </template>
      <p v-else>
        {{ job || selection.status === 'draft' ? '正在读取草稿…' : '正在读取进度…' }}
      </p>
    </section>
  </div>
  <footer class="mdt-footer mdt-footer--task">
    <div class="mdt-row">
      <button
        type="button"
        :class="draft?.review_enabled ? 'mdt-link-btn' : 'mq-btn'"
        @click="$emit('back')"
      >
        {{ historyOnly ? '返回历史材料' : failed ? '返回设置重试' : '返回设置' }}
      </button>
      <button
        type="button"
        class="mq-btn"
        @click="$emit('close')"
      >
        关闭
      </button>
    </div>
  </footer>
</template>
