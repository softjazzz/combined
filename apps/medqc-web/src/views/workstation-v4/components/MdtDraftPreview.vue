<script setup lang="ts">
import { computed } from 'vue'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'
import { formatPaddedQcTaskDateTime } from '../utils/qcTaskTime'

const props = defineProps<{ draft: MdtDraft }>()
const content = computed(() => props.draft.content_json)
type Line = { label?: string; block: MdtBlock } | { label: string; block?: undefined }
const lines = (items: MdtBlock[] | undefined): Line[] => (items || []).map((block) => ({ block }))

const sections = computed(() => {
  const d = content.value
  const groups: Array<{ title: string; rows: Line[]; part?: string }> = [
    { title: '一、患者基本情况', rows: lines(d.diagnoses), part: 'basic' },
    { title: '二、AI 病情摘要', rows: lines([d.title, ...(d.summary || [])]), part: 'cover' },
    { title: '三、AI 诊疗经过', rows: lines(d.course) },
    {
      title: '四、当前主要问题及 MDT 讨论重点',
      rows: [
        ...(d.issues || []).flatMap((issue) => [
          {
            label: [
              issue.point_index + '．' + (d.discussion_points?.[issue.point_index - 1]?.text || ''),
              ...(issue.ask_departments || []),
            ]
              .filter(Boolean)
              .join(' · '),
            block: issue.conflict,
          },
          ...lines(issue.evidence),
        ]),
        ...(d.extra_hints || []).map((block) => ({ block, label: 'AI 补充待讨论问题' })),
        ...(d.dept_focus || []).flatMap<Line>((group) =>
          group.items?.length
            ? group.items.map((block) => ({ label: [group.dept, block.check].join(' · '), block }))
            : [{ label: [group.dept, group.empty_reason || '相关证据见原始临床资料'].join(' · ') }],
        ),
      ],
    },
    { title: '五、原始临床资料', rows: lines(d.key_findings), part: 'raw' },
    {
      title: '六、MDT 讨论意见',
      rows: d.mdt_opinion?.text ? [{ block: d.mdt_opinion }] : [],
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
      <strong>AI 根据现有病历资料整理，仅供 MDT 讨论参考，请结合原始资料审核确认。</strong>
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
      <template v-if="section.part === 'basic' && content.raw_diagnoses?.length">
        <p
          v-for="(dx, idx) in content.raw_diagnoses"
          :key="idx"
        >
          {{ dx.diagnosis_type }}（{{ dx.diagnosis_source }}）· {{ dx.diagnosis_name }}
        </p>
      </template>
      <div
        v-for="{ block, label } in section.rows"
        :key="block?.block_id || label"
      >
        <strong v-if="label">{{ label }}</strong>
        <p v-if="block">
          {{ block.text }}
        </p>
      </div>
      <template v-if="section.part === 'cover'">
        <p>拟请科室 · {{ content.departments.join('、') || '未指定' }}</p>
      </template>
      <template v-if="section.part === 'raw'">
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
                <th>标本</th>
                <th>项目</th>
                <th>结果</th>
                <th>单位</th>
                <th>异常标志</th>
                <th>参考范围</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="lab in content.labs.slice(0, 30)"
                :key="lab.fact_id"
              >
                <td>{{ formatPaddedQcTaskDateTime(lab.report_time) }}</td>
                <td>{{ lab.specimen || '未注明' }}</td>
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
    </section>
  </article>
</template>
