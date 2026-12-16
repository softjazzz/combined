import { computed, ref, shallowRef, watch } from 'vue'
import {
  exportMdt,
  MdtPrepareError,
  type MdtExportFormat,
  type PanoramaCaseRef,
} from '@/services/mdt-material-service'
import { downloadFile } from '@/utils/file-processor'
import type { useMdtReview } from './useMdtReview'

export function useMdtExport(
  props: { caseRef: PanoramaCaseRef },
  review: ReturnType<typeof useMdtReview>,
) {
  const { draft, busy, conflict, current, forbidden } = review
  const withAiAppendix = ref(false)
  const exporting = shallowRef<{ format: MdtExportFormat }>()
  const exportFailure = ref('')
  const copied = ref(false)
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
  return { withAiAppendix, exporting, exportFailure, copied, exportReason, exportDisabled, runExport }
}
