<script setup lang="ts">
import { computed } from 'vue'
import { doctorStatus } from './mdtVerificationLabels'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'

const props = defineProps<{ draft: MdtDraft }>()
const content = computed(() => props.draft.content_json)
const notes: Record<string, string> = {
  citation_unverified: '引文待核',
  number_unverified: '数值待核',
  wording_unverified: '措辞待核',
  directive_unverified: '指令待核',
}
type Line = { label?: string; block: MdtBlock } | { label: string; block?: undefined }
const lines = (items: MdtBlock[]): Line[] => items.map((block) => ({ block }))
// 按服务端顺序逐块展示，不重算待确认状态，不删减诊断或讨论依据。
const sections = computed(() => {
  const d = content.value
  const groups: Array<{ title: string; rows: Line[]; part?: string }> = [
    { title: '一句话病情', rows: lines([d.title]), part: 'cover' },
    { title: '1 · 病情概要', rows: lines(d.summary) },
    { title: '2 · 诊疗经过', rows: lines(d.course) },
    { title: '3 · 关键检查检验', rows: lines(d.key_findings), part: 'reports' },
    {
      title: '3a · 数据异常提示',
      rows: d.data_alerts.map((block) => ({
        block,
        label: block.is_error ? '疑为记录错误' : '病情变化',
      })),
    },
    { title: '4 · 诊断与鉴别', rows: lines(d.diagnoses) },
    { title: '5 · 当前治疗与反应', rows: lines(d.treatment), part: 'orders' },
    { title: '6 · 既往会诊意见', rows: lines(d.prior_consults) },
    {
      title: '7 · 难点与拟讨论问题',
      rows: [
        ...d.issues.flatMap((issue) => [
          {
            label: [
              issue.point_index + '．' + d.discussion_points[issue.point_index - 1].text,
              ...issue.ask_departments,
            ].join(' · '),
            block: issue.conflict,
          },
          ...lines(issue.evidence),
        ]),
        ...d.extra_hints.map((block) => ({ block, label: 'AI 提示 · 可能还需讨论' })),
      ],
    },
    {
      title: '7a · 用药风险提示',
      rows: d.rule_hints.map((block) => ({ block, label: block.applicable ? '需关注' : '不适用' })),
    },
    {
      title: '8 · 各科关注点',
      rows: d.dept_focus.flatMap<Line>((group) =>
        group.items.length
          ? group.items.map((block) => ({ label: [group.dept, block.check].join(' · '), block }))
          : [{ label: [group.dept, group.empty_reason || '未列出专科要点'].join(' · ') }],
      ),
    },
  ]
  return groups
})
</script>
<template>
  <article
    class="mdt-block mdt-draft"
    aria-label="只读草稿"
  >
    <div class="mq-soft mdt-notice">
      <strong>AI 辅助生成，以原始病历为准，待审核</strong>
      <span>待确认 {{ draft.stats_json.pending_count }} 句 · 未阅异常
        {{ draft.stats_json.unread_alerts }} 项</span>
      <p
        v-if="draft.source_outdated"
        class="mdt-warning"
      >
        病历资料已更新，请重新核对取材范围。
      </p>
    </div>
    <p
      v-for="warning in content.warnings"
      :key="warning"
      class="mdt-warning"
    >
      {{ warning }}
    </p>
    <section
      v-for="section in sections"
      :key="section.title"
      class="mdt-block mdt-clue"
    >
      <h3>{{ section.title }}</h3>
      <div
        v-for="{ block, label } in section.rows"
        :key="block?.block_id || label"
      >
        <strong v-if="label">{{ label }}</strong>
        <p v-if="block">
          <small v-if="block.source">{{ block.source }} · </small>
          <small v-if="block.inferred">AI 归纳 · </small>{{ block.text }}
          <span
            v-if="doctorStatus[block.verification_status]"
            class="mq-status"
          >{{ doctorStatus[block.verification_status] }}</span>
          <span
            v-else-if="notes[block.verification_status]"
            class="mq-status mq-status--warning"
          >{{ notes[block.verification_status] }}</span>
        </p>
        <p
          v-for="note in block?.verification_notes"
          :key="note"
          class="mdt-warning"
        >
          {{ note }}
        </p>
      </div>
      <p
        v-if="!section.rows.length"
        class="mq-field__hint"
      >
        本稿未列出相关条目。
      </p>
      <template v-if="section.part === 'cover'">
        <p>拟请科室 · {{ content.departments.join('、') || '未指定' }}</p>
        <p
          v-for="(question, index) in content.discussion_points"
          :key="index"
        >
          讨论点 {{ index + 1 }} · {{ question.text }}
        </p>
      </template>
      <template v-if="section.part === 'reports'">
        <small v-if="content.exams.length || content.labs.length">以下直接取自检查、检验系统，未经模型改写。</small>
        <p
          v-for="exam in content.exams"
          :key="exam.fact_id"
        >
          {{ formatPaddedQcTaskDateTime(exam.report_time) }} · {{ exam.exam_name }} ·
          {{ exam.conclusion }}
        </p>
        <div
          v-if="content.labs.length"
          class="mdt-table"
          tabindex="0"
          role="region"
          aria-label="检验趋势"
        >
          <table>
            <thead>
              <tr>
                <th>报告时间</th>
                <th>项目</th>
                <th>结果</th>
                <th>单位</th>
                <th>异常标志</th>
                <th>参考范围</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="lab in content.labs"
                :key="lab.fact_id"
              >
                <td>{{ formatPaddedQcTaskDateTime(lab.report_time) }}</td>
                <td>{{ lab.item_name || lab.item_code }}</td>
                <td>{{ lab.value }}</td>
                <td>{{ lab.unit }}</td>
                <td>{{ lab.abnormal_indicator }}</td>
                <td>{{ lab.reference_range }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <template v-if="section.part === 'orders' && content.orders.length">
        <strong>在用长期医嘱</strong>
        <p
          v-for="order in content.orders"
          :key="order.fact_id"
        >
          {{ formatPaddedQcTaskDateTime(order.prescribed_datetime) }} · {{ order.drug_name }}
          {{ order.dose }} {{ order.unit }} {{ order.route }} {{ order.frequency }}
        </p>
      </template>
    </section>
    <section class="mdt-block mdt-clue">
      <h3>9 · 资料缺口</h3>
      <p>质控缺口 · {{ content.gaps.qc.join('、') || '本稿未列出' }}</p>
      <p>科室清单 · {{ content.gaps.department_checklist.join('、') || '本稿未列出' }}</p>
    </section>
  </article>
</template>
