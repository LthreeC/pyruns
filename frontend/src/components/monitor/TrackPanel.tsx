import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { ChevronUp, ChevronsDownUp, ChevronsUpDown, GitCompareArrows, Pause, Play, Plus, RefreshCw, TriangleAlert } from 'lucide-react'
import { ApiError, getRunTracks } from '@/api'
import { useTranslation } from '@/i18n'
import { errorMessage } from '@/utils/errors'
import { metricWarning } from '@/utils/metricWarnings'
import { appendPage, appendTimes, metricNames, SERIES_LIMIT } from './trackSeries'
import { ELAPSED, MAX_LINES, readCards, runLabel, type Card, type RunData, type RunRef } from './trackView'
import TrackChart, { type ChartGuides } from './TrackChart'
import { CurveDownload } from './TrackSummary'
import { CompareTracks } from './TrackOptions'
import TrackDivider from './TrackDivider'
import './trackPanel.css'

interface Props {
  workspace: string
  task: string
  run: number
  visible: boolean
  live: boolean
  onClose: () => void
  onResize?: (active: boolean) => void
  initialRuns?: RunRef[]
}

const MAX_CHARTS = 12
const SPLIT_KEY = 'pyruns.charts.sizes'

function readSizes(): Record<string, number> {
  try {
    const sizes = JSON.parse(localStorage.getItem(SPLIT_KEY) || '{}')
    return Object.fromEntries(Object.entries(sizes).filter(([, v]) => typeof v === 'number' && v > 0 && v < 100)) as Record<string, number>
  } catch { return {} }
}

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(value, max))
}

// A row boundary is a percentage of the whole grid. Moving one changes only
// its two neighbours. Keep enough room for the axes even on shorter screens.
function chartRows(count: number, height: number, sizes: Record<string, number>) {
  const minHeight = count > 1 ? count * 224 : 184
  const gap = Math.ceil(100 * (184 + 12) / Math.max(height, minHeight) * 10) / 10
  const stops = [0]
  const rows: string[] = []
  const style: Record<string, string> = {}
  for (let i = 1; i < count; i++) {
    const value = sizes[`rows-${count}-${i}`] || 100 * i / count
    const stop = clamp(value, stops[i - 1] + gap, 100 - gap * (count - i))
    stops.push(stop)
    style['--track-row' + i] = stop + '%'
  }
  stops.push(100)
  for (let i = 0; i < count; i++) {
    const start = i === 0 ? '0%' : 'var(--track-row' + i + ')'
    const end = i === count - 1 ? '100%' : 'var(--track-row' + (i + 1) + ')'
    const inset = (i > 0 ? 6 : 0) + (i < count - 1 ? 6 : 0)
    rows.push(`minmax(184px, calc(${end} - ${start} - ${inset}px))`)
  }
  return { style, stops, gap, minHeight, template: rows.join(' 12px ') }
}

function newRun({ task, run }: RunRef): RunData {
  return { task, run, traces: new Map(), cursor: '', live: false, error: '', more: false }
}

// One independent cursor per selected run, shared by every visible card.
// Adding or removing a comparison does not restart the other downloads.
function TrackReader({ data, enabled, live, refresh, changed, timed }: {
  data: RunData; enabled: boolean; live?: boolean; refresh: number; changed: () => void; timed: boolean
}) {
  const lastRefresh = useRef(-1)
  useEffect(() => {
    if (!enabled || !data.run) return
    if (!live && !data.live && !data.more && !data.error && lastRefresh.current === refresh && (!timed || data.timeline)) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number | undefined
    let lastPaint = 0
    let retries = 0
    async function load() {
      try {
        const page = await getRunTracks(data.task, data.run, timed && !data.timeline ? '' : data.cursor, signal, timed)
        if (signal.aborted) return
        lastRefresh.current = refresh
        retries = 0
        const follow = live ?? page.live ?? data.live
        const dirty = page.reset || data.cursor !== page.cursor || !!data.error || data.more !== page.more ||
          data.live !== follow || data.warnings?.join() !== page.warnings?.join()
        if (page.reset || data.cursor !== page.cursor) {
          appendPage(data.traces, page)
          if (timed) appendTimes(data.timeline ??= { axes: new Map() }, page)
          else data.timeline = undefined
        }
        data.warnings = page.warnings
        data.cursor = page.cursor
        data.error = ''
        data.more = page.more
        data.live = follow
        if (dirty && (!page.more || !lastPaint || performance.now() - lastPaint > 180)) {
          lastPaint = performance.now()
          changed()
        }
        if (page.more || follow) timer = window.setTimeout(load, page.more ? 0 : 1000)
      } catch (err) {
        if (signal.aborted) return
        data.error = errorMessage(err)
        data.more = false
        changed()
        const temporary = !(err instanceof ApiError) || err.status >= 500 || [408, 429].includes(err.status)
        // A first request may fail before a comparison has reported its live flag.
        // Give transient failures one retry even on finished runs. Never retry a missing run forever.
        if (temporary && ((live ?? data.live) || retries++ === 0)) timer = window.setTimeout(load, 4000)
      }
    }
    void load()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [enabled, data, live, refresh, changed, timed])
  return null
}

export default memo(function TrackPanel({ workspace, task, run, visible, live, onClose, onResize, initialRuns }: Props) {
  const { t } = useTranslation()
  const storageKey = 'pyruns.charts.v1.' + JSON.stringify([workspace, task, run])
  const [cards, setCards] = useState<Card[] | null>(() => initialRuns ? null : readCards(storageKey))
  // Keep zoom, editing and focus attached to the surviving cards on removal.
  const keys = useRef(Array.from({ length: MAX_CHARTS }, (_, i) => i))
  const [sizes, setSizes] = useState(readSizes)
  const saveSize = (name: string, value: number) => {
    const next = { ...sizes, [name]: value }
    setSizes(next)
    try { localStorage.setItem(SPLIT_KEY, JSON.stringify(next)) } catch { /* Session only. */ }
  }
  const [bounds, setBounds] = useState({ width: 1000, height: 800 })
  const [expanded, setExpanded] = useState(false)
  const [focus, setFocus] = useState<{ index: number; height?: number } | null>(null)
  const [resizing, setResizing] = useState(false)
  const resizeHeight = useCallback((active: boolean) => {
    setResizing(active)
    onResize?.(active)
  }, [onResize])
  const [paused, setPaused] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const [runs, setRuns] = useState(() => (initialRuns ?? [{ task, run }]).map(newRun))
  const guides = useMemo<ChartGuides>(() => new Map(), [runs])
  const [comparing, setComparing] = useState(false)
  const [revision, setRevision] = useState(0)
  const changed = useCallback(() => setRevision(value => value + 1), [])
  const following = (!initialRuns && live) || runs.some(item => item.live)
  const warnings = runs.flatMap(item => item.warnings?.length ? [runLabel(item) + ' · ' +
    item.warnings.map(metricWarning).join(', ')] : [])
  const failed = runs.find(item => item.error)
  const error = failed ? runLabel(failed) + ' · ' + failed.error : ''
  const catchingUp = runs.some(item => item.more)
  const panel = useRef<HTMLElement>(null)
  const grid = useRef<HTMLDivElement>(null)
  const previousScroll = useRef(0)

  function toggleFocus(index: number) {
    const scroll = grid.current?.parentElement
    if (!focus) previousScroll.current = scroll?.scrollTop || 0
    setFocus(focus ? null : { index })
  }

  useLayoutEffect(() => {
    const scroll = grid.current?.parentElement
    if (scroll) scroll.scrollTop = focus ? 0 : previousScroll.current
  }, [focus?.index])

  useLayoutEffect(() => {
    const split = panel.current!.parentElement!
    const observer = new ResizeObserver(([entry]) => setBounds(entry.contentRect))
    observer.observe(split)
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    if (!following) setPaused(false)
  }, [following])

  const metrics = useMemo(() => [...new Set(runs.flatMap(r => metricNames(r.traces)))], [runs, revision])
  const layout: Card[] = useMemo(() => cards ?? metrics.slice(0, 2).map(metric => ({ metric, title: '' })), [cards, metrics])
  const limit = MAX_LINES - Math.max(0, ...layout.map(c => c.extra?.length ?? 0))
  const save = (next: Card[]) => {
    setCards(next)
    if (!initialRuns) {
      try { localStorage.setItem(storageKey, JSON.stringify(next.map(({ comparisons, ...card }) => card))) } catch { /* Session only. */ }
    }
  }
  const available = metrics.find(metric => !layout.some(card => card.metric === metric))
  const label = runs.length > 1 ? t('{{count}} runs', { count: runs.length }) : run ? t('Run #{{run}}', { run }) : t('Charts')
  const empty = !layout.length
  const action = following ? (paused ? t('Resume charts') : t('Pause charts')) : t('Refresh charts')
  const focused = focus !== null && layout[focus.index] !== undefined
  const columns = bounds.width < 640 || focused ? 1 : 2
  const rowCount = focused ? 1 : Math.max(1, Math.ceil(layout.length / columns))
  const minWidth = clamp(Math.ceil(100 * 300 / bounds.width), 24, 50)
  const minHeight = clamp(Math.ceil(100 * 236 / bounds.height), 18, 60)
  const maxHeight = clamp(Math.floor(100 - 100 * 96 / bounds.height), minHeight, 86)
  const defaultHeight = clamp(rowCount > 1 ? 72 : 43, minHeight, maxHeight)
  const preferredHeight = focused ? focus.height ?? maxHeight : expanded ? maxHeight : sizes.height || defaultHeight
  const splitHeight = initialRuns ? 100 : clamp(preferredHeight, minHeight, maxHeight)
  const timed = layout.some(card => card.axis === ELAPSED && !card.histogram)
  const splitWidth = clamp(sizes.width || 50, minWidth, 100 - minWidth)
  const rows = chartRows(rowCount, bounds.height * splitHeight / 100 - 52, sizes)
  const large = splitHeight === maxHeight
  return (
    <section id="monitor-charts" ref={panel} aria-label={t('Metric charts')} className="track-panel"
      style={{ ...rows.style, '--track-height': splitHeight + '%', '--track-width': splitWidth + '%' } as CSSProperties}
      onKeyDown={event => {
        if ((event.target as HTMLElement).closest('dialog') !== panel.current?.closest('dialog') || event.key !== 'Escape' || resizing || event.target instanceof HTMLInputElement || event.target instanceof HTMLSelectElement) return
        event.preventDefault()
        event.stopPropagation()
        if (focused) setFocus(null)
        else if (expanded) setExpanded(false)
        else onClose()
      }}>
      {runs.map((item, i) => <TrackReader key={runLabel(item)} data={item} enabled={visible && !paused}
        live={i === 0 && !initialRuns ? live : undefined} timed={timed} refresh={refresh} changed={changed} />)}
      {comparing && <CompareTracks runs={runs} limit={limit} close={() => setComparing(false)}
        apply={refs => {
          if (refs.length !== runs.length || refs.some((ref, i) => ref.task !== runs[i].task || ref.run !== runs[i].run)) {
            setRuns(refs.map(ref => runs.find(item => item.task === ref.task && item.run === ref.run) ?? newRun(ref)))
          }
          setComparing(false)
        }} />}
      <div className="track-controls">
        <b>{label}</b>
        {!!warnings.length && <span className="track-alert" role="status" title={warnings.join('\n')}>
          <TriangleAlert size={14} />{t('Metric warning')}
        </span>}
        <span className="truncate">
          {error || (paused ? t('Paused') : catchingUp ? t('Loading history…') :
            runs.some(r => r.traces.size >= SERIES_LIMIT) ? t('Showing the first {{limit}} series', { limit: SERIES_LIMIT }) :
              t('{{count}} metrics', { count: metrics.length }))}
        </span>
        <button className="track-add" title={t('Compare runs')} aria-pressed={runs.length > 1} aria-label={t('Compare runs')}
          onClick={() => setComparing(true)}>
          <GitCompareArrows size={15} /><span>{t('Compare runs')}</span>{runs.length > 1 && <b>{runs.length}</b>}
        </button>
        <button className="track-icon" title={action} aria-label={action}
          onClick={() => { if (following) setPaused(!paused); else { setPaused(false); setRefresh(r => r + 1) } }}>
          {following ? (paused ? <Play size={15} /> : <Pause size={15} />) : <RefreshCw size={15} />}
        </button>
        <button aria-label={t('Add chart')} title={t('Add chart')} disabled={!metrics.length || layout.length >= MAX_CHARTS} className="track-add"
          onClick={() => {
            save([...layout, { metric: available ?? metrics[0], title: '' }])
            setFocus(null)
            requestAnimationFrame(() => grid.current?.lastElementChild?.scrollIntoView({ block: 'nearest' }))
          }}>
          <Plus size={15} /><span>{t('Add chart')}</span>
        </button>
        {!initialRuns && <button className="track-icon" aria-label={large ? t('Show more log') : t('Expand charts')}
          title={large ? t('Show more log') : t('Expand charts')} onClick={() => {
            if (focused) setFocus({ ...focus, height: large ? defaultHeight : maxHeight })
            else {
              if (large && sizes.height >= maxHeight) saveSize('height', 0)
              setExpanded(!large)
            }
          }}>
          {large ? <ChevronsDownUp size={16} /> : <ChevronsUpDown size={16} />}
        </button>}
        {!initialRuns && <button className="track-icon" title={t('Close charts')} aria-label={t('Close charts')} onClick={onClose}>
          <ChevronUp size={17} />
        </button>}
      </div>
      {empty ? <div className="track-empty">
        <div className="grid justify-items-center gap-2">
          {error ? t('Could not load charts') : run && !revision ? t('Loading charts…') :
            metrics.length ? t('Add a chart to display a metric.') : t('No numeric metrics yet. Try pyr.track(step=1, loss=0.4) in your script.')}
          {!!revision && !error && !metrics.length && runs.map(item =>
            <CurveDownload key={runLabel(item)} run={item} label={t('Raw curves · CSV') + ' · ' + runLabel(item)} />)}
        </div>
      </div> : (
        <div className="track-scroll">
          <div id="monitor-chart-grid" className="track-grid" ref={grid} data-columns={columns}
            style={{ minHeight: rows.minHeight, gridTemplateRows: rows.template }}>
            {layout.map((card, index) => {
              if (focused && index !== focus.index) return null
              const row = Math.floor(index / columns) + 1
              const divider = !focused && index + 1 < layout.length
              return (
                <Fragment key={keys.current[index]}>
                  <TrackChart card={card} metrics={metrics} index={index} guides={guides} resizing={resizing} focused={focused}
                    toggleFocus={layout.length > 1 ? () => toggleFocus(index) : undefined}
                    runs={runs} revision={revision} caption={task + ' · ' + label}
                    paused={paused} change={next => save(layout.map((old, i) => i === index ? next : old))}
                    remove={() => {
                      keys.current.push(...keys.current.splice(index, 1))
                      setFocus(null)
                      save(layout.filter((_, i) => i !== index))
                    }} />
                  {divider && (columns === 2 && index % 2 === 0 ? (
                    <TrackDivider axis="width" label={t('Chart column widths')} value={splitWidth}
                      min={minWidth} max={100 - minWidth} reset={50} onDrag={setResizing} onChange={next => saveSize('width', next)} />
                  ) : (
                    <TrackDivider axis="row" row={row} label={t('Chart row heights')} value={rows.stops[row]}
                      min={rows.stops[row - 1] + rows.gap} max={rows.stops[row + 1] - rows.gap}
                      reset={(rows.stops[row - 1] + rows.stops[row + 1]) / 2} onDrag={setResizing}
                      onChange={next => saveSize(`rows-${rowCount}-${row}`, next)} />
                  ))}
                </Fragment>
              )
            })}
          </div>
        </div>
      )}
      {!initialRuns && <TrackDivider axis="height" label={t('Chart and log heights')} value={splitHeight}
        min={minHeight} max={maxHeight} reset={defaultHeight} onDrag={resizeHeight}
        onChange={next => {
          if (focused) setFocus({ ...focus, height: next })
          else {
            setExpanded(false)
            saveSize('height', next === defaultHeight ? 0 : next)
          }
        }} />}
    </section>
  )
})
