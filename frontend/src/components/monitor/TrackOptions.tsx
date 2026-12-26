import { memo, useEffect, useMemo, useState } from 'react'
import { ChartColumn, ChartLine, Check, Plus, X } from 'lucide-react'
import { compareRuns, getTasks } from '@/api'
import ConfirmDialog from '@/components/shared/ConfirmDialog'
import CopyButton from '@/components/shared/CopyButton'
import { useTranslation } from '@/i18n'
import type { RunComparison, Task } from '@/types'
import { errorMessage } from '@/utils/errors'
import { useThemeStore } from '@/store'
import { metricRows, signedDelta } from '@/utils/runComparison'
import RecordPlot from './RecordPlot'
import { lineColor } from './trackPlot'
import { metricNames } from './trackSeries'
import { ELAPSED, MAX_LINES, comparisonMetric, numericFields, runLabel, type Card, type RunData, type RunRef } from './trackView'

export function TrackOptions({ card, runs, metrics, close, apply }: {
  card: Card; runs: RunData[]; metrics: string[]; close: () => void; apply: (next: Card) => void
}) {
  const { t } = useTranslation()
  const [draft, set] = useState(card)
  const extra = draft.extra ?? []
  const columns = (runs.find(r => r.traces.has(card.metric)) ?? runs[0]).traces
  const primary = columns.get(card.metric)
  const axes = [...columns].filter(([key, s]) => key !== card.metric && s.ordered && s.count === primary?.count)
  const grouping = runs.length > 1 && draft.mean
  const comparisons = runs[0].traces.has(card.metric) ? runs.slice(1) : runs
  const overlays = metrics.filter(name => name !== card.metric && runs[0].traces.has(name))
  const needsChoice = comparisons.some(run => !run.traces.has(card.metric) || comparisonMetric(card, run) !== card.metric)
  return (
    <ConfirmDialog open title={t('Chart settings') + ' · ' + (card.title || primary?.title || card.metric)} confirmLabel={t('Apply')}
      onConfirm={() => apply(draft)} onCancel={close}>
      <div className="track-form">
        <div className="track-switch" role="group" aria-label={t('Chart type')}>
          <button aria-pressed={!draft.histogram} onClick={() => set({ ...draft, histogram: false })}>
            <ChartLine size={16} />{t('Line chart')}
          </button>
          <button aria-pressed={!!draft.histogram} onClick={() => set({ ...draft, histogram: true })}>
            <ChartColumn size={16} />{t('Histogram')}
          </button>
        </div>
        {comparisons.length > 0 && (
          <details className="track-scale" open={needsChoice}>
            <summary>{t('Compare metrics')} · {card.metric}</summary>
            {comparisons.map(run => {
              const label = runLabel(run)
              const keys = metricNames(run.traces)
              const value = comparisonMetric(draft, run)
              return <label className="track-setting track-mapping" key={label}>
                <span className="truncate" title={label}>{label}</span>
                <select aria-label={t('Metric for {{run}}', { run: label })} value={value}
                  onChange={e => {
                    const next = { ...draft.comparisons }
                    if (e.target.value === card.metric) delete next[label]
                    else next[label] = e.target.value
                    set({ ...draft, comparisons: next, mean: false })
                  }}>
                  {!keys.includes(value) && <option value={value}>{value} · {t('Missing')}</option>}
                  {keys.map(key => <option key={key} value={key}>{key}</option>)}
                </select>
              </label>
            })}
          </details>
        )}
        {draft.histogram ? <p>{t('Each bar shows the share of samples in a value range. Runs use the same bins.')}</p> : <>
          {runs.length > 1 && <label className="track-check">
            <input type="checkbox" checked={!!draft.mean} onChange={e => set({ ...draft, mean: e.target.checked })} />
            {t('Mean ± SD at shared steps')} · {runs.length} {t('runs')}
          </label>}
          {!grouping && overlays.length > 0 && <fieldset>
            <legend>{t('Overlay metrics')}</legend>
            <div className="track-checks">
              {overlays.map(name => {
                const on = extra.includes(name)
                return <label className="track-check" key={name} title={name}>
                  <input type="checkbox" checked={on} disabled={!on && extra.length + runs.length >= MAX_LINES}
                    onChange={() => set({ ...draft, extra: on ? extra.filter(x => x !== name) : [...extra, name] })} />
                  <span className="truncate">{name}</span>
                </label>
              })}
            </div>
          </fieldset>}
          {!grouping && <label className="track-setting">
            <span>{t('Smoothing')}</span>
            <input type="range" min="0" max="0.99" step="0.01" value={draft.smoothing ?? 0}
              aria-label={t('Smoothing')} onChange={e => set({ ...draft, smoothing: Number(e.target.value) })} />
            <output>{(draft.smoothing ?? 0).toFixed(2)}</output>
          </label>}
          <details className="track-scale" open={card.axis !== undefined || !!card.logX || !!card.logY}>
            <summary>{t('Axis settings')}</summary>
            <label className="track-setting">
              <span>{t('X axis')}</span>
              <select aria-label={t('X axis')} value={JSON.stringify(draft.axis) ?? 'auto'}
                onChange={e => set({ ...draft, axis: e.target.value === 'auto' ? undefined : JSON.parse(e.target.value) })}>
                <option value="auto">{t('Auto')} · {primary?.axis || t('Sample')}</option>
                <option value={JSON.stringify(ELAPSED)}>{t('Elapsed time (s)')}</option>
                <option value="null">{t('Sample')}</option>
                {axes.map(([name]) => <option key={name} value={JSON.stringify(name)}>{name}</option>)}
              </select>
            </label>
            <div className="track-checks">
              {(['logX', 'logY'] as const).map(key => <label key={key} className="track-check">
                <input type="checkbox" checked={!!draft[key]} onChange={e => set({ ...draft, [key]: e.target.checked })} />
                {key === 'logX' ? t('Log X') : t('Log Y')}
              </label>)}
            </div>
          </details>
        </>}
        <button className="track-link" onClick={() => set({ metric: card.metric, title: card.title })}>{t('Reset chart settings')}</button>
      </div>
    </ConfirmDialog>
  )
}

export function RunSummaryComparison({ refs }: { refs: RunRef[] }) {
  const { t } = useTranslation()
  const [baseline, setBaseline] = useState('')
  const ordered = useMemo(() => {
    const first = refs.find(r => runLabel(r) === baseline)
    return first ? [first, ...refs.filter(r => r !== first)] : refs
  }, [baseline, refs])
  return <>
    <label className="track-baseline">{t('Baseline')}
      <select aria-label={t('Baseline')} value={runLabel(ordered[0])} onChange={e => setBaseline(e.target.value)}>
        {refs.map(r => <option key={runLabel(r)} value={runLabel(r)}>{runLabel(r)}</option>)}
      </select>
    </label>
    <Summary refs={ordered} key={JSON.stringify(ordered.map(runLabel))} />
  </>
}

function resultCells(key: string, cells: string[]) {
  if (key !== 'checkpoint' && !key.endsWith('/checkpoint')) return cells
  const paths = cells.map(cell => {
    if (!cell.startsWith('"')) return undefined
    try {
      const path: unknown = JSON.parse(cell)
      return typeof path === 'string' && path ? path : undefined
    } catch { return undefined }
  })
  const parts = paths.map(path => path?.split(/[\\/]/))
  // Keep the first differing directory. Shortening every path to run1/best.pt
  // makes distinct checkpoints look identical.
  const first = parts.find(p => p !== undefined)
  if (!first) return cells
  let common = 0
  while (common < first.length - 2 && parts.every(p => !p || (common < p.length - 2 && p[common] === first[common]))) common++
  return cells.map((cell, i) => {
    const path = paths[i]
    return path ? <div className="flex min-w-0 items-center gap-2">
      <span className="min-w-0 [overflow-wrap:anywhere]" title={path}>{parts[i]!.slice(common).join('/')}</span>
      <CopyButton label="Copy path" size="xs" value={path} />
    </div> : cell
  })
}

const Summary = memo(function Summary({ refs }: { refs: RunRef[] }) {
  const { t } = useTranslation()
  const [view, setView] = useState('table')
  const [different, setDifferent] = useState(false)
  const [data, setData] = useState<RunComparison[]>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const [base, ...peers] = refs
    // The API compares other_task (left, baseline) to the requested task (right).
    Promise.all(peers.map(p => compareRuns(p.task, p.run, base.task, base.run, controller.signal)))
      .then(next => { if (!controller.signal.aborted) setData(next) })
      .catch(err => { if (!controller.signal.aborted) setError(errorMessage(err)) })
    return () => controller.abort()
  }, [refs])
  if (error) return <p role="alert">{error}</p>
  if (!data) return <p role="status">{t('Loading…')}</p>
  // Use the server's exact text. JSON.parse can silently round integer seeds.
  const rows = data.map(item => item.metric_rows ?? metricRows(item.left.record ?? {}, item.right.record ?? {}))
  const deltas = rows.map(list => new Map(list.map(r => [r.key, r.delta])))
  const records = [new Map(rows[0].map(r => [r.key, r.left])), ...rows.map(list => new Map(list.map(r => [r.key, r.right])))]
  const keys = [...new Set(records.flatMap(r => [...r.keys()]))].sort()
  const fields = keys.map(key => ({
    key, cells: records.map(r => r.has(key) && r.get(key) !== 'Not recorded' ? r.get(key)! : '—'),
  }))
  const changes = fields.filter(f => new Set(f.cells).size > 1)
  const shown = different ? changes : fields
  const numeric = numericFields(fields)
  const canPlot = numeric.length >= 2 && numeric.some(f => f.min !== f.max)
  return <>
    {fields.length > 0 && <div className="track-results-bar">
      {!changes.length ? <p role="status">{t('All recorded fields match.')}</p> :
        view === 'table' && changes.length < fields.length && <label className="track-check">
          <input type="checkbox" checked={different} onChange={e => setDifferent(e.target.checked)} />
          {t('Show differences only')}
        </label>}
      {canPlot && <select aria-label={t('Comparison view')} value={view} onChange={e => setView(e.target.value)}>
        <option value="table">{t('Table')}</option>
        <option value="scatter">{t('Scatter plot')}</option>
        <option value="parallel">{t('Parallel coordinates')}</option>
      </select>}
    </div>}
    {view !== 'table' ? <RecordPlot fields={numeric} runs={refs} parallel={view === 'parallel'} /> :
      <div className="track-results">
        {shown.length ? <table>
          <thead><tr><th scope="col">{t('Field')}</th>{refs.map(r => <th key={runLabel(r)} scope="col">{runLabel(r)}</th>)}</tr></thead>
          <tbody>{shown.map(({ key, cells }) => <tr key={key}><th scope="row">{key}</th>{resultCells(key, cells).map((cell, i) => {
            const delta = deltas[i - 1]?.get(key)
            const changed = cells[i] !== cells[0]
            return <td className={changed ? 'changed' : ''} key={i}>{cell}
              {changed && delta != null && <small title={t('Δ = selected run − baseline. Metric direction depends on the experiment.')}>
                Δ {signedDelta(delta)}</small>}
            </td>
          })}</tr>)}</tbody>
        </table> : <p>{t('No recorded fields.')}</p>}
        {data.some(item => item.input_diff.available) && data.map(({ input_diff: diff, right }) => {
            if (!diff.available || diff.equal) return <p key={right.reference}>
              {right.reference} · {diff.available ? t('Run inputs are identical.') : t('Input snapshot unavailable')}
            </p>
            return <details key={right.reference}>
              <summary>{right.reference} · {t('{{count}} input fields changed.', { count: diff.changed_fields.length })}</summary>
              {diff.diff && <pre>{diff.diff}</pre>}
              {diff.truncated && <span>{t('Diff truncated')}</span>}
            </details>
          })}
      </div>}
  </>
})

export function CompareTracks({ runs, limit, close, apply }: {
  runs: RunData[]; limit: number; close: () => void; apply: (next: RunRef[]) => void
}) {
  const { t } = useTranslation()
  const [selected, setSelected] = useState<RunRef[]>(runs)
  const [search, setSearch] = useState('')
  const [offset, setOffset] = useState(0)
  const [tasks, setTasks] = useState<Task[]>()
  const [more, setMore] = useState(false)
  const [error, setError] = useState('')
  const dark = useThemeStore(s => s.theme === 'dark')
  const [summary, setSummary] = useState(false)
  const [numbers, setNumbers] = useState<Record<string, string>>({})
  useEffect(() => {
    if (summary) return
    setTasks(undefined)
    setError('')
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      getTasks({ query: search.trim(), searchField: 'name', compact: true, summary: true, includeLogs: false,
        offset, limit: 30, refresh: false }, controller.signal)
        .then(page => {
          if (controller.signal.aborted) return
          setTasks(page.items.filter(task => task.run_index > 0))
          setMore(page.has_more)
          setError('')
        }).catch(err => { if (!controller.signal.aborted) setError(errorMessage(err)) })
    }, search ? 220 : 0)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [search, offset, summary])
  return <ConfirmDialog open size="lg" title={t('Compare runs')} confirmLabel={t('Apply')}
    onCancel={close} onConfirm={() => apply(selected)}>
    <div className="track-form track-compare">
      <div className="track-switch" role="group" aria-label={t('Compare runs')}>
        <button aria-pressed={!summary} onClick={() => setSummary(false)}>{t('Choose runs')}</button>
        <button aria-pressed={summary} disabled={selected.length < 2} onClick={() => setSummary(true)}>
          {t('Parameters & results')}
        </button>
      </div>
      {summary ? <RunSummaryComparison refs={selected} /> : <>
        <div className="track-selected">
          {selected.map((item, i) => <div key={runLabel(item)} title={runLabel(item)}>
            <i style={{ background: lineColor(i, dark) }} />
            <span className="truncate">{runLabel(item)}</span>
            {i > 0 && <button aria-label={t('Remove') + ' ' + runLabel(item)}
              onClick={() => setSelected(selected.filter(r => r !== item))}><X size={13} /></button>}
          </div>)}
        </div>
        <div className="track-search">
          <input type="search" aria-label={t('Search tasks')} value={search} placeholder={t('Search tasks')}
            onChange={e => { setSearch(e.target.value); setOffset(0) }} />
          <span>{t('Selected runs')} {selected.length} / {limit}</span>
        </div>
        <div className="track-candidates">
          {error && <p role="alert">{error}</p>}
          {!error && !tasks?.length && <p>{tasks ? t('No runs found') : t('Loading…')}</p>}
          {tasks?.map(item => {
            const name = item.name
            const preferred = name === runs[0].task && item.run_index === runs[0].run && item.run_index > 1
              ? item.run_index - 1 : item.run_index
            const choice = Object.prototype.hasOwnProperty.call(numbers, name) ? numbers[name] : String(preferred)
            const run = Number(choice)
            const valid = Number.isSafeInteger(run) && run > 0 && run <= item.run_index
            const position = selected.findIndex(x => x.task === name && x.run === run)
            const added = position !== -1
            const choose = (value: string) => setNumbers({ ...numbers, [name]: value })
            const label = t('Run') + ' · ' + name
            return <div className="track-candidate" key={name}>
              <button aria-label={(added ? t('Remove run') : t('Add run')) + ' · ' + name}
                aria-pressed={added} title={name} disabled={!valid || position === 0 || (!added && selected.length >= limit)}
                onClick={() => setSelected(added ? selected.filter((_, i) => i !== position) : [...selected, { task: name, run }])}>
                {added ? <Check size={16} /> : <Plus size={16} />}
                <span className="truncate">{item.display_name || name}</span>
                {item.run_index === 1 && <span className="track-run-index">{t('Run #{{run}}', { run })}</span>}
              </button>
              {item.run_index > 100 ? <input type="number" min={1} max={item.run_index} value={choice}
                aria-label={label} aria-invalid={!valid} onChange={e => choose(e.target.value)} /> :
                item.run_index > 1 && <select aria-label={label} value={choice} onChange={e => choose(e.target.value)}>
                  {Array.from({ length: item.run_index }, (_, i) => item.run_index - i).map(n =>
                    <option key={n} value={n}>{t('Run #{{run}}', { run: n })}</option>)}
                </select>}
            </div>
          })}
        </div>
        {(offset > 0 || more) && <div className="track-paging">
          {offset > 0 && <button onClick={() => setOffset(offset - 30)}>{t('Previous')}</button>}
          {more && <button onClick={() => setOffset(offset + 30)}>{t('Next')}</button>}
        </div>}
      </>}
    </div>
  </ConfirmDialog>
}
