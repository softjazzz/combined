import { effectScope, ref, type EffectScope } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useDelayedLoading } from '@/composables/useDelayedLoading'

describe('useDelayedLoading', () => {
  let scope: EffectScope

  beforeEach(() => {
    scope = effectScope()
    vi.useFakeTimers()
  })

  afterEach(() => {
    scope.stop()
    vi.useRealTimers()
  })

  it('快请求在 delayMs（默认 150ms）内完成时不闪烁显示加载态', () => {
    const pending = ref(true)
    const visible = scope.run(() => useDelayedLoading(() => pending.value))!

    expect(visible.value).toBe(false)
    vi.advanceTimersByTime(140)
    expect(visible.value).toBe(false)

    pending.value = false
    vi.advanceTimersByTime(500)
    expect(visible.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('超过 150ms 显现后至少驻留 300ms，避免 1 帧闪退', () => {
    const pending = ref(true)
    const visible = scope.run(() => useDelayedLoading(() => pending.value))!

    vi.advanceTimersByTime(150)
    expect(visible.value).toBe(true)

    // 显现 100ms 后请求结束，应继续驻留剩余 200ms
    vi.advanceTimersByTime(100)
    pending.value = false
    expect(visible.value).toBe(true)

    vi.advanceTimersByTime(199)
    expect(visible.value).toBe(true)

    vi.advanceTimersByTime(1)
    expect(visible.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('慢请求已展示超过 minDurationMs 后，结束时立即关闭无额外停留', () => {
    const pending = ref(true)
    const visible = scope.run(() => useDelayedLoading(() => pending.value))!

    vi.advanceTimersByTime(150 + 350)
    expect(visible.value).toBe(true)

    pending.value = false
    expect(visible.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('支持自定义路由过渡阈值（280ms）且作用域卸载时清理全部计时器', () => {
    const pending = ref(true)
    const visible = scope.run(() =>
      useDelayedLoading(() => pending.value, { delayMs: 280, minDurationMs: 300 }),
    )!

    vi.advanceTimersByTime(279)
    expect(visible.value).toBe(false)
    vi.advanceTimersByTime(1)
    expect(visible.value).toBe(true)

    pending.value = false
    expect(vi.getTimerCount()).toBe(1)
    scope.stop()
    expect(vi.getTimerCount()).toBe(0)
  })
})
