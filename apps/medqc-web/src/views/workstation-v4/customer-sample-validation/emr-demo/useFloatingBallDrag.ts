import { computed, getCurrentInstance, onBeforeUnmount, onMounted, ref } from 'vue'

export type FloatingBallSide = 'left' | 'right'

export interface UseFloatingBallDragOptions {
  ballSize?: number
  edgeMargin?: number
  topOffset?: number
  bottomMargin?: number
  panelWidth?: number
  panelHeight?: number
  toastWidth?: number
  toastHeight?: number
  gap?: number
  dragThresholdPx?: number
  getViewport?: () => { width: number; height: number }
  onToggleClick?: () => void
}

export function useFloatingBallDrag(options: UseFloatingBallDragOptions = {}) {
  const ballSize = options.ballSize ?? 58
  const edgeMargin = options.edgeMargin ?? 18
  const topOffset = options.topOffset ?? 70
  const bottomMargin = options.bottomMargin ?? 22
  const panelWidth = options.panelWidth ?? 404
  const panelHeight = options.panelHeight ?? 610
  const toastWidth = options.toastWidth ?? 288
  const toastHeight = options.toastHeight ?? 140
  const gap = options.gap ?? 14
  const dragThresholdPx = options.dragThresholdPx ?? 5
  const getViewport =
    options.getViewport ||
    (() => ({
      width: typeof window !== 'undefined' ? window.innerWidth : 1440,
      height: typeof window !== 'undefined' ? window.innerHeight : 900,
    }))

  const side = ref<FloatingBallSide>('right')
  const dragging = ref(false)
  const snapping = ref(true)
  const viewport = ref(getViewport())

  function clampY(rawY: number, height = viewport.value.height): number {
    const maxY = Math.max(topOffset, height - ballSize - bottomMargin)
    return Math.max(topOffset, Math.min(maxY, rawY))
  }

  function edgeXForSide(targetSide: FloatingBallSide, width = viewport.value.width): number {
    if (targetSide === 'left') return edgeMargin
    return Math.max(edgeMargin, width - ballSize - edgeMargin)
  }

  const x = ref(edgeXForSide('right', viewport.value.width))
  const y = ref(clampY(Math.round(viewport.value.height * 0.56), viewport.value.height))

  let pointerSession: {
    pointerId: number
    startX: number
    startY: number
    originX: number
    originY: number
    moved: boolean
  } | null = null

  function syncViewport() {
    const next = getViewport()
    viewport.value = next
    x.value = edgeXForSide(side.value, next.width)
    y.value = clampY(y.value, next.height)
  }

  function resetPosition() {
    const next = getViewport()
    viewport.value = next
    side.value = 'right'
    snapping.value = true
    x.value = edgeXForSide('right', next.width)
    y.value = clampY(Math.round(next.height * 0.56), next.height)
  }

  function snapToNearestEdge() {
    const next = getViewport()
    viewport.value = next
    const centerX = x.value + ballSize / 2
    side.value = centerX < next.width / 2 ? 'left' : 'right'
    x.value = edgeXForSide(side.value, next.width)
    y.value = clampY(y.value, next.height)
    snapping.value = true
  }

  function handlePointerDown(event: PointerEvent) {
    const target = event.currentTarget as HTMLElement | null
    if (target && typeof target.setPointerCapture === 'function') {
      try {
        target.setPointerCapture(event.pointerId)
      } catch {
        // ignore synthetic events without active pointer capture
      }
    }
    snapping.value = false
    dragging.value = false
    pointerSession = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: x.value,
      originY: y.value,
      moved: false,
    }
  }

  function handlePointerMove(event: PointerEvent) {
    if (!pointerSession || event.pointerId !== pointerSession.pointerId) return
    const dx = event.clientX - pointerSession.startX
    const dy = event.clientY - pointerSession.startY
    if (!pointerSession.moved && Math.hypot(dx, dy) > dragThresholdPx) {
      pointerSession.moved = true
      dragging.value = true
    }
    if (!pointerSession.moved) return
    const next = getViewport()
    viewport.value = next
    const maxX = Math.max(8, next.width - ballSize - 8)
    x.value = Math.max(8, Math.min(maxX, pointerSession.originX + dx))
    y.value = clampY(pointerSession.originY + dy, next.height)
  }

  function handlePointerUp(event: PointerEvent) {
    if (!pointerSession || event.pointerId !== pointerSession.pointerId) return
    const wasMoved = pointerSession.moved
    pointerSession = null
    dragging.value = false
    if (wasMoved) {
      snapToNearestEdge()
      return
    }
    snapping.value = true
    options.onToggleClick?.()
  }

  function handlePointerCancel(event: PointerEvent) {
    if (!pointerSession || event.pointerId !== pointerSession.pointerId) return
    pointerSession = null
    dragging.value = false
    snapToNearestEdge()
  }

  const panelPosition = computed(() => {
    const vw = viewport.value.width
    const vh = viewport.value.height
    const resolvedWidth = Math.min(panelWidth, Math.max(300, vw - 32))
    const resolvedHeight = Math.min(panelHeight, Math.max(320, vh - topOffset - 18))
    const rawLeft =
      side.value === 'right' ? x.value - resolvedWidth - gap : x.value + ballSize + gap
    const left = Math.max(16, Math.min(Math.max(16, vw - resolvedWidth - 16), rawLeft))
    const rawTop = y.value - Math.round(resolvedHeight * 0.45)
    const top = Math.max(topOffset - 4, Math.min(Math.max(topOffset - 4, vh - resolvedHeight - 16), rawTop))
    return {
      left,
      top,
      width: resolvedWidth,
      height: resolvedHeight,
    }
  })

  const toastPosition = computed(() => {
    const vw = viewport.value.width
    const vh = viewport.value.height
    const resolvedWidth = Math.min(toastWidth, Math.max(240, vw - 32))
    const rawLeft =
      side.value === 'right' ? x.value - resolvedWidth - 12 : x.value + ballSize + 12
    const left = Math.max(16, Math.min(Math.max(16, vw - resolvedWidth - 16), rawLeft))
    const rawTop = y.value - 24
    const top = Math.max(topOffset, Math.min(Math.max(topOffset, vh - toastHeight - 18), rawTop))
    return {
      left,
      top,
      width: resolvedWidth,
    }
  })

  if (getCurrentInstance()) {
    onMounted(() => {
      if (typeof window !== 'undefined') {
        window.addEventListener('resize', syncViewport)
      }
    })

    onBeforeUnmount(() => {
      if (typeof window !== 'undefined') {
        window.removeEventListener('resize', syncViewport)
      }
    })
  }

  return {
    x,
    y,
    side,
    dragging,
    snapping,
    panelPosition,
    toastPosition,
    syncViewport,
    resetPosition,
    snapToNearestEdge,
    handlePointerDown,
    handlePointerMove,
    handlePointerUp,
    handlePointerCancel,
  }
}
