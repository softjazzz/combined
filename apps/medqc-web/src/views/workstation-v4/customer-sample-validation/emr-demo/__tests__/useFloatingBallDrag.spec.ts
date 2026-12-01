import { describe, expect, it, vi } from 'vitest'
import { useFloatingBallDrag } from '../useFloatingBallDrag'

function makePointerEvent(
  clientX: number,
  clientY: number,
  pointerId = 1,
): PointerEvent {
  return {
    clientX,
    clientY,
    pointerId,
    currentTarget: null,
  } as unknown as PointerEvent
}

describe('useFloatingBallDrag', () => {
  it('treats movement within 5px as a click toggle rather than a drag', () => {
    const onToggleClick = vi.fn()
    const drag = useFloatingBallDrag({
      getViewport: () => ({ width: 1280, height: 720 }),
      onToggleClick,
    })

    const initialX = drag.x.value
    expect(drag.side.value).toBe('right')
    expect(drag.y.value).toBe(76)
    drag.handlePointerDown(makePointerEvent(1220, 400))
    drag.handlePointerMove(makePointerEvent(1223, 402))
    drag.handlePointerUp(makePointerEvent(1223, 402))

    expect(onToggleClick).toHaveBeenCalledTimes(1)
    expect(drag.x.value).toBe(initialX)
    expect(drag.side.value).toBe('right')
  })

  it('drags past threshold, snaps magnetically to left edge, and positions panel on the right of the ball', () => {
    const onToggleClick = vi.fn()
    const drag = useFloatingBallDrag({
      getViewport: () => ({ width: 1280, height: 720 }),
      onToggleClick,
    })

    drag.handlePointerDown(makePointerEvent(1220, 400))
    drag.handlePointerMove(makePointerEvent(220, 320))
    expect(drag.dragging.value).toBe(true)

    drag.handlePointerUp(makePointerEvent(220, 320))
    expect(onToggleClick).not.toHaveBeenCalled()
    expect(drag.dragging.value).toBe(false)
    expect(drag.snapping.value).toBe(true)
    expect(drag.side.value).toBe('left')
    expect(drag.x.value).toBe(18)

    // 左贴边时悬浮窗应展开在球体右侧，且不超出 1280x720 可视区
    expect(drag.panelPosition.value.left).toBeGreaterThan(drag.x.value)
    expect(drag.panelPosition.value.left + drag.panelPosition.value.width).toBeLessThanOrEqual(
      1280 - 16,
    )
    expect(drag.panelPosition.value.top).toBeGreaterThanOrEqual(66)
    expect(drag.panelPosition.value.top + drag.panelPosition.value.height).toBeLessThanOrEqual(
      720 - 16,
    )
  })

  it('clamps ball and panel safely when viewport shrinks', () => {
    let vw = 1440
    let vh = 900
    const drag = useFloatingBallDrag({
      getViewport: () => ({ width: vw, height: vh }),
    })

    vw = 1024
    vh = 600
    drag.syncViewport()

    expect(drag.x.value).toBe(1024 - 88 - 18)
    expect(drag.y.value).toBeLessThanOrEqual(600 - 88 - 22)
    expect(drag.panelPosition.value.width).toBe(272)
    expect(drag.panelPosition.value.left).toBeGreaterThanOrEqual(16)
    expect(drag.panelPosition.value.top + drag.panelPosition.value.height).toBeLessThanOrEqual(
      600 - 16,
    )
  })
})
