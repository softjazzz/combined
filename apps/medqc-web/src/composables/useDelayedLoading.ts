import { computed, onScopeDispose, ref, watch, type ComputedRef } from 'vue'

export interface DelayedLoadingOptions {
  /** 延迟显现阈值（毫秒）；在此时间内完成请求则完全不显示加载态，避免局域网快接口闪烁。默认 150ms。 */
  delayMs?: number
  /** 一旦显现后的最小驻留时长（毫秒），避免刚出现 1 帧就消失的闪跳。默认 300ms。 */
  minDurationMs?: number
}

/**
 * 延迟显现 + 极短最小驻留加载状态控制器：
 * - 请求在 `delayMs`（默认 150ms）内完成：全程不展示加载组件；
 * - 超过 `delayMs` 仍未完成：显现加载组件，并在显现后至少保持 `minDurationMs`（默认 300ms）；
 * - 超过 `delayMs + minDurationMs` 后请求一结束：立即关闭，绝不额外拖延。
 */
export function useDelayedLoading(
  loading: () => boolean,
  options: DelayedLoadingOptions = {},
): ComputedRef<boolean> {
  const delayMs = Math.max(0, options.delayMs ?? 150)
  const minDurationMs = Math.max(0, options.minDurationMs ?? 300)

  const visible = ref(false)
  const shownAt = ref<number | null>(null)
  let delayTimer: ReturnType<typeof setTimeout> | undefined
  let hideTimer: ReturnType<typeof setTimeout> | undefined

  function clearTimers() {
    if (delayTimer !== undefined) {
      clearTimeout(delayTimer)
      delayTimer = undefined
    }
    if (hideTimer !== undefined) {
      clearTimeout(hideTimer)
      hideTimer = undefined
    }
  }

  function reveal() {
    delayTimer = undefined
    if (!loading()) return
    visible.value = true
    shownAt.value = Date.now()
  }

  function hideNow() {
    hideTimer = undefined
    visible.value = false
    shownAt.value = null
  }

  watch(
    loading,
    (pending) => {
      if (pending) {
        if (hideTimer !== undefined) {
          clearTimeout(hideTimer)
          hideTimer = undefined
        }
        if (visible.value) return
        if (delayMs === 0) {
          reveal()
          return
        }
        if (delayTimer === undefined) {
          delayTimer = setTimeout(reveal, delayMs)
        }
        return
      }

      if (delayTimer !== undefined) {
        clearTimeout(delayTimer)
        delayTimer = undefined
      }
      if (!visible.value) return

      const elapsed = shownAt.value !== null ? Date.now() - shownAt.value : minDurationMs
      const remaining = minDurationMs - elapsed
      if (remaining <= 0) {
        hideNow()
      } else if (hideTimer === undefined) {
        hideTimer = setTimeout(hideNow, remaining)
      }
    },
    { immediate: true, flush: 'sync' },
  )

  onScopeDispose(() => {
    clearTimers()
    visible.value = false
    shownAt.value = null
  })

  return computed(() => visible.value)
}
