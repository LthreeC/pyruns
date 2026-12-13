import { memo, useEffect, useState } from 'react'
import { ChartColumn, ChartLine, Check, Plus, X } from 'lucide-react'
import { compareRuns, getTasks } from '@/api'
import ConfirmDialog from '@/components/shared/ConfirmDialog'
import { useTranslation } from '@/i18n'
import type { RunComparison, Task } from '@/types'
import { errorMessage } from '@/utils/errors'
import { useThemeStore } from '@/store'
import { metricRows } from '@/utils/runComparison'
import RecordPlot from './RecordPlot'
import { lineColor } from './trackPlot'
import { MAX_LINES, runLabel, type Card, type RunData, type RunRef } from './trackView'

export function TrackOptions({ card, runs, metrics, close, apply }: {
  card: Card; runs: RunData[]; metrics: string[]; close: () => void; apply: (next: Card) => void
}) {
  const { t } = useTranslation()
  const [draft, set] = useState(card)
  const extra = draft.extra ?? []
  const columns = runs[0].traces
  const primary = columns.get(card.metric)
  const axes = [...columns].filter(([key, s]) => key !== card.metric && s.ordered && s.count === primary?.count)
  const grouping = runs.length > 1 && draft.mean
  return (
    <ConfirmDialog open title={t('Chart settings') + ' · ' + (card.title || card.metric)} confirmLabel={t('Apply')}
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
        {draft.histogram ? <p>{t('Each bar shows the share of samples in a value range. Runs use the same bins.')}</p> : <>
          {runs.length > 1 && <label className="track-check">
            <input type="checkbox" checked={!!draft.mean} onChange={e => set({ ...draft, mean: e.target.checked })} />
            {t('Mean ± SD at shared steps')} · {runs.length} {t('runs')}
          </label>}
          {!grouping && metrics.length > 1 && <fieldset>
            <legend>{t('Overlay metrics')}</legend>
            <div className="track-checks">
              {metrics.filter(name => name !== card.metric).map(name => {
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
          <label className="track-setting">
            <span>{t('X axis')}</span>
            <select aria-label={t('X axis')} value={JSON.stringify(draft.axis) ?? 'auto'}
              onChange={e => set({ ...draft, axis: e.target.value === 'auto' ? undefined : JSON.parse(e.target.value) })}>
              <option value="auto">{t('Auto')} · {primary?.axis || t('Sample')}</option>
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
        </>}
        <button className="track-link" onClick={() => set({ metric: card.metric, title: card.title })}>{t('Reset chart settings')}</button>
      </div>
    </ConfirmDialog>
  )
}

type View = 'choose' | 'table' | 'scatter' | 'parallel'

const Summary = memo(function Summary({ refs, view }: { refs: RunRef[]; view: View }) {
  const { t } = useTranslation()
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
  if (!data) return <p role="status">{error || t('Loading…')}</p>
  // Use the server's exact text. JSON.parse can silently round integer seeds.
  const rows = data.map(item => item.metric_rows ?? metricRows(item.left.record ?? {}, item.right.record ?? {}))
  const records = [new Map(rows[0].map(r => [r.key, r.left])), ...rows.map(list => new Map(list.map(r => [r.key, r.right])))]
  const keys = [...new Set(records.flatMap(r => [...r.keys()]))].sort()
  const fields = keys.map(key => ({
    key, cells: records.map(r => r.has(key) && r.get(key) !== 'Not recorded' ? r.get(key)! : '—'),
  }))
  if (view !== 'table') return <RecordPlot rows={fields} runs={refs} parallel={view === 'parallel'} />
  const shown = different ? fields.filter(f => new Set(f.cells).size > 1) : fields
  return <>
    {fields.length > 0 && <label className="track-check">
      <input type="checkbox" checked={different} onChange={e => setDifferent(e.target.checked)} />
      {t('Show differences only')}
    </label>}
    <div className="track-results">
      {shown.length ? <table>
        <thead><tr><th scope="col">{t('Field')}</th>{refs.map(r => <th key={runLabel(r)} scope="col">{runLabel(r)}</th>)}</tr></thead>
        <tbody>{shown.map(({ key, cells }) => <tr key={key}><th scope="row">{key}</th>{cells.map((cell, i) =>
          <td className={cell !== cells[0] ? 'changed' : ''} key={i}>{cell}</td>)}</tr>)}</tbody>
      </table> : <p>{different ? t('All recorded fields match.') : t('No recorded fields.')}</p>}
      {data.every(item => !item.input_diff.available) ? <p>{t('Input snapshot unavailable')}</p> :
        data.map(({ input_diff: diff, right }) => {
          if (!diff.available || diff.equal) return <p key={right.reference}>
            {right.reference} · {diff.available ? t('Run inputs are identical.') : t('Input snapshot unavailable')}
          </p>
          return <details key={right.reference}>
            <summary>{right.reference} · {t('{{count}} input fields changed.', { count: diff.changed_fields.length })}</summary>
            {diff.diff && <pre>{diff.diff}</pre>}
            {diff.truncated && <span>{t('Diff truncated')}</span>}
          </details>
        })}
    </div>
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
  const [view, setView] = useState<View>('choose')
  const summary = view !== 'choose'
  const tabs = { choose: t('Choose runs'), table: t('Parameters & results'), scatter: t('Scatter plot'), parallel: t('Parallel coordinates') }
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
        {(Object.keys(tabs) as View[]).map(key => <button key={key} aria-pressed={view === key}
          disabled={key !== 'choose' && selected.length < 2} onClick={() => setView(key)}>{tabs[key]}</button>)}
      </div>
      {summary ? <Summary refs={selected} view={view} /> : <>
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
