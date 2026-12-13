import { useLayoutEffect, useRef, type PointerEvent } from 'react'
import { useTranslation } from '@/i18n'

interface Props {
  axis: 'width' | 'height' | 'row'
  row?: number
  label: string
  value: number
  min: number
  max: number
  reset: number
  onChange: (value: number) => void
  onDrag: (active: boolean) => void
}

interface Drag {
  pointer: number
  panel: HTMLElement
  origin: number
  initial: number
  extent: number
  next: number
  frame: number
}

// Preview the layout once per frame. Only commit the size and redraw the
// high-resolution chart canvases when the pointer is released.
export default function TrackDivider({ axis, row, label, value, min, max, reset, onChange, onDrag }: Props) {
  const drag = useRef<Drag | null>(null)
  const { t } = useTranslation()
  const vertical = axis === 'width'
  const variable = '--track-' + axis + (row ?? '')
  const clamp = (size: number) => Math.min(max, Math.max(min, Math.round(size * 10) / 10))
  const coordinate = (e: PointerEvent) => vertical ? e.clientX : e.clientY

  useLayoutEffect(() => () => {
    const current = drag.current
    if (current) {
      cancelAnimationFrame(current.frame)
      current.panel.style.setProperty(variable, current.initial + '%')
      drag.current = null
      onDrag(false)
    }
  }, [onDrag, variable])

  function finish(event: PointerEvent, cancelled = false) {
    const current = drag.current
    if (!current || current.pointer !== event.pointerId) return
    drag.current = null
    cancelAnimationFrame(current.frame)
    const delta = coordinate(event) - current.origin
    const next = cancelled || !delta ? current.initial : clamp(current.initial + delta * 100 / current.extent)
    current.panel.style.setProperty(variable, next + '%')
    onDrag(false)
    if (!cancelled && next !== current.initial) onChange(next)
  }

  return (
    <div role="separator" tabIndex={0} className={'track-divider track-divider-' + axis}
      title={label + ' · ' + t('Drag to resize, double-click to reset')} aria-label={label}
      aria-orientation={vertical ? 'vertical' : 'horizontal'}
      aria-controls={axis === 'height' ? 'monitor-charts monitor-log-output' : 'monitor-chart-grid'}
      aria-valuenow={value} aria-valuemin={min} aria-valuemax={max} aria-valuetext={Math.round(value * 10) / 10 + '%'}
      onDoubleClick={() => onChange(reset)}
      onKeyDown={event => {
        if (drag.current) {
          if (event.key === 'Escape') event.currentTarget.releasePointerCapture(drag.current.pointer)
          return
        }
        const delta = event.shiftKey ? 10 : 2
        let next: number
        if (event.key === (vertical ? 'ArrowLeft' : 'ArrowUp')) next = clamp(value - delta)
        else if (event.key === (vertical ? 'ArrowRight' : 'ArrowDown')) next = clamp(value + delta)
        else if (event.key === 'Home') next = min
        else if (event.key === 'End') next = max
        else if (event.key === 'Enter') next = reset
        else return
        event.preventDefault()
        onChange(next)
      }}
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary || drag.current) return
        const handle = event.currentTarget
        const panel = handle.closest<HTMLElement>('.track-panel')!
        const container = axis === 'height' ? panel.parentElement! : handle.parentElement!
        const extent = vertical ? container.clientWidth : container.clientHeight
        if (!extent) return
        event.preventDefault()
        handle.focus({ preventScroll: true })
        handle.setPointerCapture(event.pointerId)
        drag.current = { pointer: event.pointerId, panel, origin: coordinate(event), initial: value, extent, next: value, frame: 0 }
        onDrag(true)
      }}
      onPointerMove={event => {
        const current = drag.current
        if (!current || current.pointer !== event.pointerId) return
        current.next = clamp(current.initial + (coordinate(event) - current.origin) * 100 / current.extent)
        if (!current.frame) current.frame = requestAnimationFrame(() => {
          current.frame = 0
          current.panel.style.setProperty(variable, current.next + '%')
        })
      }}
      onPointerUp={event => finish(event)}
      onPointerCancel={event => finish(event, true)}
      onLostPointerCapture={event => finish(event, true)}
    />
  )
}
