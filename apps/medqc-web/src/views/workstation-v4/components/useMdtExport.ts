import { computed, ref, shallowRef, watch } from 'vue'
import {
  exportMdt,
  MdtPrepareError,
  parseMdtExportJsonResult,
  type MdtExportFormat,
  type MdtExportJsonSection,
  type PanoramaCaseRef,
} from '@/services/mdt-material-service'
import { downloadFile } from '@/utils/file-processor'
import type { useMdtReview } from './useMdtReview'

const SECTION_HEADING_PREFIX: Record<string, string[]> = {
  '1': ['一、', '1 '],
  '2': ['二、', '2 '],
  '3': ['三、', '3 '],
  '4': ['四、', '4 '],
  '5': ['五、', '5 '],
  '6': ['六、', '6 '],
}

function selectExportSection(
  sections: MdtExportJsonSection[],
  sectionId: string,
): MdtExportJsonSection | undefined {
  const num = Number(sectionId)
  const byIndex = sections.find((sec) => sec.section_index === num)
  if (byIndex) return byIndex
  const prefixes = SECTION_HEADING_PREFIX[sectionId] || []
  const byHeading = sections.find((sec) => prefixes.some((p) => (sec.heading || '').startsWith(p)))
  if (byHeading) return byHeading
  if (Number.isInteger(num) && num >= 1 && num <= sections.length) {
    return sections[num - 1]
  }
  return undefined
}

function formatOfficialSectionText(
  sec: MdtExportJsonSection,
  declaration: string,
  watermark: string,
): string {
  const lines: string[] = [sec.heading]
  for (const para of sec.paragraphs || []) {
    if (para && para.trim()) lines.push(para)
  }
  for (const tbl of sec.tables || []) {
    if (tbl.caption) lines.push('', tbl.caption)
    if (tbl.headers?.length) lines.push(tbl.headers.join('\t'))
    for (const row of tbl.rows || []) {
      lines.push(row.join('\t'))
    }
  }
  const footer = [declaration, watermark, '仅限本次会诊讨论 · 非电子签名']
    .map((s) => (s || '').trim())
    .filter(Boolean)
    .join(' · ')
  if (footer) lines.push('', footer)
  return lines.join('\n')
}

export function useMdtExport(
  props: { caseRef: PanoramaCaseRef },
  review: ReturnType<typeof useMdtReview>,
) {
  const { draft, busy, conflict, current, forbidden } = review
  const withAiAppendix = ref(false)
  const exporting = shallowRef<{ format: MdtExportFormat }>()
  const exportFailure = ref('')
  const copied = ref(false)
  const copiedSectionLabel = ref('')
  const exportReason = computed(() => {
    const d = draft.value
    if (!d) return ''
    if (d.history_only) return '当前仅可查看已授权的历史材料，不能复制或导出。'
    if (d.status === 'archived') return '已归档，禁止复制与导出。'
    if (d.pending_director) return '待主任复签，暂不可复制与导出。'
    if (d.status !== 'reviewed') return '审核通过前禁止复制与导出。'
    if (!d.review_enabled || d.permissions.can_export !== true) return '当前账号无导出权限。'
    if (conflict.value) return '请重新加载后再导出。'
    return ''
  })
  const exportDisabled = computed(() =>
    Boolean(!draft.value || exportReason.value || busy.value || exporting.value),
  )

  function clearFeedback() {
    exportFailure.value = ''
    copied.value = false
    copiedSectionLabel.value = ''
  }
  watch(withAiAppendix, clearFeedback)
  // 换稿、撤权、切换临床来源及提交归档时立即作废请求，附录选择不跨版本。
  watch(
    [draft, busy, conflict],
    () => {
      exporting.value = undefined
      withAiAppendix.value = false
      clearFeedback()
    },
    { flush: 'sync' },
  )

  async function runExport(format: MdtExportFormat) {
    const d = draft.value
    if (!d || exportDisabled.value || !current()) return
    const request = (exporting.value = { format })
    const active = () => exporting.value === request && draft.value === d && current()
    clearFeedback()
    try {
      const result = await exportMdt(
        props.caseRef,
        d.material_id,
        d.revision,
        format,
        withAiAppendix.value,
      )
      if (!active() || exportReason.value) return
      if (format === 'text') {
        if (typeof result !== 'string' || !result.trim()) throw new Error()
        await navigator.clipboard.writeText(result)
        if (active()) copied.value = true
      } else {
        if (!(result instanceof Blob) || !result.size) throw new Error()
        downloadFile(result, 'MDT讨论材料.' + format)
      }
    } catch (e) {
      if (!active() || forbidden(e)) return
      if (e instanceof MdtPrepareError && e.status === 409) {
        conflict.value = true
        return
      }
      exportFailure.value =
        format === 'text'
          ? '复制失败，请检查网络和剪贴板权限后重试。'
          : '导出失败，请重试。'
    } finally {
      if (exporting.value === request) exporting.value = undefined
    }
  }

  /**
   * 分章复制：严格复用服务端正式签署导出投影（含权限、修订号、签署态、院外/远程脱敏与审计）。
   * 服务端拒绝、版本冲突、权限撤销或网络异常时绝不回退复制浏览器本地正文。
   */
  async function copySection(sectionId: string, label: string) {
    const d = draft.value
    if (!d || exportDisabled.value || !current()) return
    const request = (exporting.value = { format: 'json' })
    const active = () => exporting.value === request && draft.value === d && current()
    clearFeedback()
    try {
      const raw = await exportMdt(
        props.caseRef,
        d.material_id,
        d.revision,
        'json',
        withAiAppendix.value,
      )
      const payload = await parseMdtExportJsonResult(raw)
      if (!active() || exportReason.value) return
      const sec = selectExportSection(payload.sections, sectionId)
      if (!sec) {
        throw new MdtPrepareError('导出内容中未找到对应章节，请重试。')
      }
      const officialText = formatOfficialSectionText(sec, payload.declaration, payload.watermark)
      await navigator.clipboard.writeText(officialText)
      if (active()) {
        copiedSectionLabel.value = label || sec.heading
      }
    } catch (e) {
      if (!active() || forbidden(e)) return
      if (e instanceof MdtPrepareError && e.status === 409) {
        conflict.value = true
        return
      }
      exportFailure.value = '分章复制失败，未通过服务端正式导出校验，请重试。'
    } finally {
      if (exporting.value === request) exporting.value = undefined
    }
  }

  return {
    withAiAppendix,
    exporting,
    exportFailure,
    copied,
    copiedSectionLabel,
    exportReason,
    exportDisabled,
    runExport,
    copySection,
  }
}
