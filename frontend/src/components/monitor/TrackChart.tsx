import { useLayoutEffect, useMemo, useRef, useState, type PointerEvent } from 'react'
import { Download, Maximize2, Minimize2, Pencil, RotateCcw, SlidersHorizontal, TableProperties, X } from 'lucide-react'
import { useTranslation } from '@/i18n'
import { useThemeStore } from '@/store'
import { axisValue, type TrackPoint } from './trackSeries'
import TrackSummary from './TrackSummary'
import { dashes, drawPlot, formatValue, lineColor, savePlot } from './trackPlot'
import { ELAPSED, buildView, comparisonLabel, comparisonMetric, pointAt, type Card, type RunData, type Zoom } from './trackView'
import { TrackOptions } from './TrackOptions'

// A panel shares only the cursor coordinate. Pointer movement never changes
// the chart data, invalidates its canvas or triggers a network request.
export type ChartGuides = Map<number, (axis: string, x: number | null) => void>

export default function TrackChart({ card, index, guides, metrics, runs, revision, caption, resizing, focused, paused, toggleFocus, change, remove }: {
  card: Card
  index: number
  guides: ChartGuides
  metrics: string[]
  runs: RunData[]
  revision: number
  caption: string
  resizing: boolean
  focused: boolean
  paused: boolean
  toggleFocus?: () => void
  change: (card: Card) => void
  remove: () => void
}) {
  const { t } = useTranslation()
  const dark = useThemeStore(s => s.theme === 'dark')
  const canvas = useRef<HTMLCanvasElement>(null)
  const [plot, setPlot] = useState<ReturnType<typeof drawPlot>>()
  const [options, setOptions] = useState(false)
  const [zoom, setZoom] = useState<Zoom>()
  const [summary, setSummary] = useState(false)
  const [pin, setPin] = useState<{ slot: number; point: TrackPoint; owner: RunData[]; source?: object }>()
  const [pointer, updateHover] = useState<number | null>(null)
  const [linked, setLinked] = useState<number | null>(null)
  function setHover(x: number | null) { setPin(undefined); updateHover(x) }
  const [editing, setEditing] = useState(false)
  const [box, setBox] = useState<{ x: number; y: number; toX: number; toY: number }>()
  const defaultTitle = runs.find(r => r.traces.has(card.metric))?.traces.get(card.metric)?.title
  const named = card.title || defaultTitle
  const title = named || card.metric
  const cache = useMemo(() => ({}), [card, runs, zoom])
  const [hidden, setHidden] = useState<{ owner: RunData[]; slots: number[] }>()
  const display = useMemo(() => card.histogram ? { metric: card.metric, title: card.title, histogram: true } : card, [card])
  const { lines: all, axis: axisName, issues, aggregating } = useMemo(
    () => buildView(card, runs, zoom, cache), [card, runs, revision, zoom, cache],
  )
  const lines = useMemo(() => {
    if (hidden?.owner !== runs) return all
    const selected = all.filter(line => !hidden.slots.includes(line.slot))
    return selected.length ? selected : all
  }, [hidden, runs, all])
  function toggleLine(slot: number) {
    const slots = new Set(all.filter(line => !lines.includes(line)).map(line => line.slot))
    if (slots.has(slot)) slots.delete(slot)
    else slots.add(slot)
    // Clicking the last visible trace restores the complete comparison.
    setHidden(slots.size === all.length ? undefined : { owner: runs, slots: [...slots] })
    setHover(null)
  }
  const histogram = !!card.histogram
  useLayoutEffect(() => {
    setLinked(null)
    if (histogram || !axisName) return
    guides.set(index, (axis, x) => { if (axis === axisName) setLinked(x) })
    return () => { guides.delete(index) }
  }, [guides, index, axisName, histogram])
  const hover = pointer ?? (linked !== null && lines.some(({ series: s }) =>
    linked >= axisValue(s, s.points[0]) && linked <= axisValue(s, s.points[s.points.length - 1])) ? linked : null)
  const axis = axisName === ELAPSED ? t('Elapsed time (s)') : axisName || t('Sample')
  const palette = runs.length > 1 && !aggregating ? 0 : index
  const color = lineColor(palette, dark)
  // Snap to the closest actual sample across the visible curves, not just
  // the first run. Shorter runs never extend beyond their own last step.
  let primary = lines[0]
  if (hover !== null && lines.length > 1) {
    let distance = Infinity
    for (const line of lines) {
      const s = line.series
      const delta = Math.abs(axisValue(s, pointAt(line, hover)) - hover)
      if (delta < distance) { distance = delta; primary = line }
    }
  }
  const pinRun = pin?.owner === runs && (runs[pin.slot] ?? runs[0])
  const pinned = pinRun && pin.source === pinRun.traces.get(comparisonMetric(card, pinRun)) && lines.find(line => line.slot === pin.slot)
  if (pinned) primary = pinned
  const series = primary?.series
  const points = series?.points ?? []
  const focus = pinned ? pin!.point : series && hover !== null ? pointAt(primary, hover) :
    histogram && points.length ? points.reduce((best, p) => p.y > best.y ? p : best) : points[points.length - 1]
  const x = focus ? axisValue(series, focus) : 0
  const guide = pointer !== null && focus && axisName && !histogram ? x : null
  useLayoutEffect(() => {
    if (guide === null) return
    function broadcast(at: number | null) {
      guides.forEach((show, peer) => { if (peer !== index) show(axisName, at) })
    }
    broadcast(guide)
    return () => broadcast(null)
  }, [guides, index, axisName, guide])
  const labels = all.map(line => {
    const p = line === primary ? focus : !histogram && hover === null ?
      line.series.points[line.series.points.length - 1] : pointAt(line, x)
    const outside = hover !== null && (x < axisValue(line.series, line.series.points[0]) ||
      x > axisValue(line.series, line.series.points[line.series.points.length - 1]))
    let value = outside ? '—' : formatValue(p.y) + (p.sd === undefined ? '' : ' ± ' + formatValue(p.sd))
    if (!outside && p.bin) value = formatValue(p.y, 4) + '% · ' + p.bin.count
    return { ...line, p, outside, hidden: !lines.includes(line), value, at: axisValue(line.series, p) }
  })
  const visible = labels.filter(l => !l.hidden)
  const legend = !aggregating && all.length > 0 && (runs.length > 1 || all.length > 1 || all[0].slot !== 0)
  const bin = focus?.bin
  const range = bin ? formatValue(bin.from) + ' – ' + formatValue(bin.to) : ''
  const sameRunIndex = runs.length > 1 && runs.every(r => r.run === runs[0].run)
  const separateSteps = !histogram && visible.some(l => !l.outside && l.at !== x)
  const showLastSteps = separateSteps && hover === null
  const mode = histogram ? t('Histogram') : [card.logX && 'log X', card.logY && 'log Y', !aggregating && card.smoothing && 'EMA ' + card.smoothing,
    aggregating && 'μ ± σ · n=' + runs.length].filter(Boolean).join(' · ')
  const needsTimes = runs.some(r => !r.timeline && !r.error)
  const issue = issues.has('range') ? t('Range too large for a histogram') : issues.has('limit') ? t('Overview only. Raw cache limit reached.') :
    issues.has('repeated') ? t('Repeated X values. Choose a unique axis.') :
    issues.has('time') && needsTimes ? (paused ? t('Resume charts to load elapsed time.') : t('Loading history…')) :
    issues.has('time') ? t('No complete timeline. Choose step or sample.') :
    issues.has('axis') ? t('Incompatible X axes. Choose a common axis.') :
    issues.has('overlap') ? t('No shared steps') :
    issues.has('missing') && (runs.length > 1 || card.extra?.length) ? t('Metric missing in a run') :
    issues.has('log') ? t('Log scale excludes non-positive values') : ''
  function saveImage(svg = false) {
    if (series) savePlot(lines, display, palette, title,
      [aggregating ? runs.map(run => comparisonLabel(card, run)).join(' / ') : caption, card.metric, histogram ? null : axis, mode].filter(Boolean).join('   ·   '),
      caption + '-' + title, zoom, svg)
  }
  function reset(next?: Zoom) { setHover(null); setBox(undefined); setZoom(next) }
  function apply(next: Card) { reset(); setHidden(undefined); setOptions(false); change(next) }
  function coordinate(e: PointerEvent<HTMLCanvasElement>) {
    const bounds = e.currentTarget.getBoundingClientRect()
    const p = plot!
    return { x: Math.min(p.right, Math.max(p.left, e.clientX - bounds.left)),
      y: Math.min(p.bottom, Math.max(p.top, e.clientY - bounds.top)) }
  }
  function magnify() {
    const p = plot
    if (!p) return
    const left = p.valueAt(p.left * .75 + p.right * .25), right = p.valueAt(p.left * .25 + p.right * .75)
    if (right > left) reset({ left, right })
  }
  const guideX = plot?.x(x) ?? 0
  const smoothed = focus?.rawY !== undefined
  const tipWidth = (legend || aggregating ? 226 : 158) + (smoothed ? 80 : 0) + (separateSteps ? 60 : 0)
  const tipHeight = 14 + (1 + visible.length) * 20
  const tipLeft = plot && guideX > (plot.left + plot.right) / 2 ? guideX - tipWidth - 14 : guideX + 14
  const guideY = plot && focus ? plot.y(focus.y) : 0
  const tipTop = plot && guideY > (plot.top + plot.bottom) / 2 ? guideY - tipHeight - 16 : guideY + 16
  const picker = (
    <select value={card.metric} aria-label={t('Chart metric')} title={card.metric}
      onChange={event => apply({ ...card, metric: event.target.value, axis: undefined, comparisons: undefined, extra: card.extra?.filter(k => k !== event.target.value) })}>
      {!metrics.includes(card.metric) && <option value={card.metric}>{card.metric}</option>}
      {metrics.map(key => <option key={key} value={key}>{key}</option>)}
    </select>
  )
  useLayoutEffect(() => {
    const el = canvas.current
    if (resizing || !series || !el) return
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect
      if (width < 50 || height < 36) return
      const scale = Math.min(2, window.devicePixelRatio || 1)
      el.width = Math.round(width * scale)
      el.height = Math.round(height * scale)
      const ctx = el.getContext('2d')!
      ctx.scale(scale, scale)
      setPlot(drawPlot(ctx, width, height, lines, display, palette, dark, zoom))
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [lines, display, dark, palette, resizing, zoom])

  return (
    <article className="track-card" aria-label={title}>
      <div className="track-row">
        <i className="track-swatch" style={{ background: color }} />
        {editing ? (
          <input autoFocus maxLength={80} defaultValue={title} aria-label={t('Chart name')}
            className="track-name" onFocus={event => event.target.select()}
            onKeyDown={event => {
              if (event.nativeEvent.isComposing) return
              if (event.key === 'Enter') event.currentTarget.blur()
              if (event.key === 'Escape') { event.currentTarget.value = title; event.currentTarget.blur() }
            }}
            onBlur={event => {
              const name = event.currentTarget.value.trim()
              if (name !== title) change({ ...card, title: name === (defaultTitle || card.metric) ? '' : name })
              setEditing(false)
            }} />
        ) : (<>
          {!named && picker}
          <button className="track-name" title={t('Rename chart')} aria-label={t('Rename chart')} onClick={() => setEditing(true)}>
            {named && <span className="truncate">{title}</span>}<Pencil size={12} />
          </button>
        </>)}
        {zoom && <button className="track-icon active" onClick={() => reset()} title={t('Reset zoom')} aria-label={t('Reset zoom')}>
          <RotateCcw size={15} />
        </button>}
        <button className={'track-icon' + (mode || card.extra?.length ? ' active' : '')} onClick={() => setOptions(true)}
          title={t('Chart settings')} aria-label={t('Chart settings')}><SlidersHorizontal size={15} /></button>
        {toggleFocus && (
          <button className="track-icon" title={focused ? t('Restore chart grid') : t('Maximize chart')}
            aria-label={focused ? t('Restore chart grid') : t('Maximize chart')} onClick={toggleFocus}>
            {focused ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
          </button>
        )}
        <button className="track-icon" title={t('Statistics and export')} aria-label={t('Statistics and export')} onClick={() => setSummary(true)}>
          <TableProperties size={15} />
        </button>
        <button className="track-icon" title={t('Save PNG')} aria-label={t('Save PNG')} disabled={!series}
          onClick={() => saveImage()}>
          <Download size={15} />
        </button>
        <button className="track-icon" title={t('Remove chart')} aria-label={t('Remove chart')} onClick={remove}>
          <X size={15} />
        </button>
      </div>
      <div className="track-row track-subhead">
        {named ? picker : <span className="mr-auto truncate" title={mode}>
          {mode || (series && t('{{count}} samples', { count: series.count }))}
        </span>}
        {named && mode && <span className="truncate" title={mode}>{mode}</span>}
        {series && focus && <>
          {(!histogram || !legend || hover !== null) && <span className="track-position" title={axis}>{histogram ?
            (hover === null ? t('Peak bin') + ' ' : '') + range :
            <>{axis} {!showLastSteps && formatValue(x, 8)}</>}</span>}
          {!legend && <strong style={{ color: lineColor(palette + lines[0].slot, dark) }} title={String(focus.y)}>
            {visible[0].value}
          </strong>}
        </>}
      </div>
      {legend && <div className="track-legend">
        {labels.map(({ label, value, at, slot, series, outside, hidden: off }) => <span key={slot}>
          <button aria-pressed={!off} aria-label={label} title={outside || histogram ? label : label + ' · ' + axis + ' ' + at + ' · ' + value}
            onClick={() => toggleLine(slot)}>
            <svg width="17" height="10" aria-hidden="true"><path d="M0 5H17" fill="none" stroke={lineColor(palette + slot, dark)}
              strokeWidth={histogram ? 6 : 2.5} strokeDasharray={histogram ? undefined : dashes[slot].join(' ')} /></svg>
            <span className="truncate">{sameRunIndex && slot < runs.length && comparisonMetric(card, runs[slot]) === card.metric ? runs[slot].task : label}</span>{showLastSteps && <span>@{formatValue(at, 7)}</span>}<b>{off ? '—' : histogram ? 'n=' + series.count : value}</b>
          </button>
        </span>)}
      </div>}
      {series && focus ? (
        <div className="track-plot">
          {issue && <button className="track-warning" title={t('Chart settings')} onClick={() => setOptions(true)}>{issue}</button>}
          <canvas ref={canvas} tabIndex={0} role="img"
            data-histogram={histogram}
            aria-description={histogram ? undefined : t('Drag to zoom. Double-click to reset.')}
            aria-label={histogram ? [title, mode, range, ...visible.map(l => l.label + ' ' + l.value)].join(' · ') : t('{{metric}} · {{count}} samples · {{axis}} {{x}} · {{value}}', {
              metric: card.metric, count: series.count, axis, x, value: focus.y,
            }) + (legend || aggregating ? ' · ' + visible.map(l => l.label + ' ' + l.value).join(', ') : '')}
            onPointerDown={e => {
              if (histogram || e.button !== 0 || !plot) return
              e.currentTarget.setPointerCapture(e.pointerId)
              const start = coordinate(e)
              setHover(null)
              setBox({ ...start, toX: start.x, toY: start.y })
            }}
            onPointerMove={e => {
              if (!plot) return
              const pos = coordinate(e)
              if (box) setBox({ ...box, toX: pos.x, toY: pos.y })
              else setHover(plot.valueAt(pos.x))
            }}
            onPointerUp={e => {
              const p = plot
              if (!box || !p) return
              const end = coordinate(e)
              setBox(undefined)
              if (Math.abs(end.x - box.x) < 6) { setHover(p.valueAt(end.x)); return }
              const left = p.valueAt(Math.min(end.x, box.x)), right = p.valueAt(Math.max(end.x, box.x))
              if (left >= right) return
              const vertical = Math.abs(end.y - box.y) > 10
              reset({ left, right, bottom: vertical ? p.yAt(Math.max(end.y, box.y)) : undefined,
                top: vertical ? p.yAt(Math.min(end.y, box.y)) : undefined })
            }}
            onLostPointerCapture={() => setBox(undefined)} onDoubleClick={() => reset()}
            onPointerLeave={() => setHover(null)} onBlur={() => setHover(null)}
            onKeyDown={e => {
              if (!histogram && (e.key === '+' || e.key === '=')) magnify()
              else if (e.key === '-' || e.key === '0' || (e.key === 'Escape' && (zoom || box))) reset()
              else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight')
                setHover(axisValue(series, pointAt(primary, x, e.key === 'ArrowLeft' ? -1 : 1)))
              else if (e.key === 'Home') setHover(axisValue(series, points[0]))
              else if (e.key === 'End') setHover(axisValue(series, points[points.length - 1]))
              else if (e.key === 'Escape') setHover(null)
              else return
              e.preventDefault()
              e.stopPropagation()
            }} />
          {box && <div className="track-brush" style={{ left: Math.min(box.x, box.toX), width: Math.abs(box.toX - box.x),
            top: Math.abs(box.y - box.toY) > 10 ? Math.min(box.y, box.toY) : plot?.top,
            height: Math.abs(box.y - box.toY) > 10 ? Math.abs(box.y - box.toY) : plot && plot.bottom - plot.top }} />}
          {!resizing && hover !== null && plot && (
            <div className="track-guide" style={{ left: guideX }}>
              {visible.map(({ p, slot, at, outside }) => !outside &&
                (zoom?.top === undefined || p.y <= zoom.top) && (zoom?.bottom === undefined || p.y >= zoom.bottom) &&
                !histogram && <i key={slot} style={{ background: lineColor(palette + slot, dark),
                top: plot.y(p.y) - 9, left: plot.x(at) - guideX - 5 }} />)}
            </div>
          )}
          {!resizing && pointer !== null && plot && (
            <div className="track-tooltip" style={{
              width: tipWidth, left: `clamp(0px, ${tipLeft}px, 100% - ${tipWidth}px)`,
              top: `min(max(0px, ${tipTop}px), 100% - ${tipHeight}px)`,
              gridTemplateColumns: smoothed ? 'minmax(0, 1fr) auto auto' : 'minmax(0, 1fr) auto',
            }}>
              <strong style={{ gridColumn: smoothed ? 'auto' : '1 / -1' }}>
                {histogram ? range : <><span className="truncate">{axis}</span> {x}</>}
              </strong>
              {smoothed && <><span>{t('Raw')}</span><span>{t('Smoothed')}</span></>}
              {visible.map(({ label, slot, outside, p, at, value }) => <div key={slot}>
                <span><i style={{ background: lineColor(palette + slot, dark) }} />
                  <span className="truncate">{label}</span>
                  {!outside && separateSteps && <span>@{at}</span>}
                </span>
                {smoothed && <span>{outside || p.rawY === undefined ? '—' : formatValue(p.rawY)}</span>}
                <b>{value}</b>
              </div>)}
            </div>
          )}
        </div>
      ) : <div className="track-empty">{issue ?
        <button className="track-link" title={t('Chart settings')} onClick={() => setOptions(true)}>{issue}</button> :
        zoom ? t('No samples in this range') : t('Waiting for this metric…')}</div>}
      {summary && <TrackSummary card={card} runs={runs} title={title} close={() => setSummary(false)}
        save={series ? () => saveImage(true) : undefined}
        locate={(slot, x, point) => {
          setZoom(undefined)
          setHidden(undefined)
          setSummary(false)
          updateHover(x)
          const run = runs[slot] ?? runs[0]
          setPin({ slot, point: { ...point, x }, owner: runs, source: run.traces.get(comparisonMetric(card, run)) })
        }} />}
      {options && <TrackOptions card={card} metrics={metrics} runs={runs} close={() => setOptions(false)} apply={apply} />}
    </article>
  )
}
