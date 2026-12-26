import { useEffect, useMemo, useState } from 'react'
import { ArrowDown, ArrowLeft, ArrowUp, ChartLine, ChevronRight, Columns3, Download, FolderTree, Plus, RefreshCw, Search, TriangleAlert, X } from 'lucide-react'
import { fetchRunResults, type RunResult } from '@/api'
import { useTranslation } from '@/i18n'
import { STATUS_LABELS, type TaskStatus } from '@/theme/tokens'
import { formatElapsedDuration } from '@/utils/taskRuntime'
import { errorMessage } from '@/utils/errors'
import { metricWarning } from '@/utils/metricWarnings'
import DataDialog from '@/components/shared/DataDialog'
import CopyButton from '@/components/shared/CopyButton'
import Pagination from '@/components/shared/Pagination'
import TrackPanel from '@/components/monitor/TrackPanel'
import { CurveDownload } from '@/components/monitor/TrackSummary'
import { MAX_LINES, runLabel, type RunRef } from '@/components/monitor/trackView'
import { downloadChartFile, formatValue } from '@/components/monitor/trackPlot'
import { RunSummaryComparison } from '@/components/monitor/TrackOptions'
import { fieldValue, filterResults, formatField, groupResults, resultKeys, resultsCsv, sortResults, type Criterion, type Order, type ResultGroup } from './runResults'
import './results.css'

const PAGE = 40
const recent = { key: 'start_time', desc: true }

function durationLabel(seconds?: number) {
  if (typeof seconds !== 'number') return '—'
  if (seconds < 1) return Math.round(seconds * 1000) + ' ms'
  return formatElapsedDuration(seconds)
}

function Checkpoint({ entry }: { entry: RunResult['checkpoints'][number] }) {
  return <div className="result-checkpoint">
    <div className="flex items-center gap-2">
      <FolderTree size={15} className="shrink-0 text-accent-ink" />
      <strong className="truncate font-medium" title={entry.key}>{entry.key}</strong>
      <CopyButton label="Copy path" value={entry.path} size="xs" />
    </div>
    <code className="block select-text py-1 text-xs text-txt-secondary">{entry.path}</code>
    <div className="flex flex-wrap gap-x-5 text-txt-secondary">
      {Object.entries(entry.metrics).map(([key, value]) => <span key={key}>{key} <b>{value}</b></span>)}
    </div>
  </div>
}

export default function ResultsPanel({ workspace, sources, close }: {
  workspace: string; sources: string[] | null; close: () => void
}) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<RunResult[]>([])
  const [busy, setBusy] = useState(true)
  const [progress, setProgress] = useState('')
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [order, setOrder] = useState<Order>(recent)
  const [query, setQuery] = useState('')
  const [field, setField] = useState('')
  const [criteria, setCriteria] = useState<Criterion[]>([])
  const [status, setStatus] = useState('completed')
  const [group, setGroup] = useState<string[]>([])
  const [menu, setMenu] = useState<'columns' | 'group'>()
  const [offset, setOffset] = useState(0)
  const [selection, setSelection] = useState<RunRef[]>([])
  const [compare, setCompare] = useState<RunRef[]>()
  const [summary, setSummary] = useState(false)
  const [detail, setDetail] = useState<ResultGroup>()
  const [visible, setVisible] = useState(!document.hidden)
  const columnKey = 'pyruns.results.' + workspace
  const [chosen, setChosen] = useState<string[] | null>(() => {
    try {
      const keys = JSON.parse(localStorage.getItem(columnKey) ?? 'null')
      return Array.isArray(keys) && keys.every(k => typeof k === 'string') ? keys : null
    } catch { return null }
  })
  useEffect(() => {
    const visibility = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', visibility)
    return () => document.removeEventListener('visibilitychange', visibility)
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    setBusy(true)
    setError('')
    setProgress('')
    fetchRunResults(false, sources, controller.signal, (done, total, first) => {
      if (controller.signal.aborted) return
      setProgress(done + ' / ' + total)
      if (first && !refresh) setRows(first)
    }).then(next => {
      if (controller.signal.aborted) return
      setRows(next)
      setProgress('')
      if (refresh) setDetail(undefined)
      setSelection(prev => prev.filter(ref => next.some(r => r.task === ref.task && r.run === ref.run)))
    }).catch(err => {
      if (!controller.signal.aborted) setError(errorMessage(err))
    }).finally(() => { if (!controller.signal.aborted) setBusy(false) })
    return () => controller.abort()
  }, [refresh, sources])

  const { keys, numeric } = useMemo(() => resultKeys(rows), [rows])
  const shown = useMemo(() => {
    const known = chosen && keys.filter(k => chosen.includes(k))
    if (known && (known.length || chosen?.length === 0)) return known
    return keys.filter(k => k !== 'checkpoint' && !k.endsWith('/checkpoint')).slice(0, 8)
  }, [chosen, keys])
  const fields = useMemo(() => group.length ? shown.filter(k => numeric.has(k) && !group.includes(k)) : shown,
    [shown, group, numeric])
  const filtered = useMemo(() => filterResults(rows, status, [...criteria, { field, query }]), [rows, status, criteria, field, query])
  const grouped = useMemo(() => groupResults(filtered, group, fields), [filtered, group, fields])
  const items = useMemo(() => sortResults(grouped, order, group), [group, grouped, order])
  const addFilter = () => {
    const text = query.trim()
    if (!text) return
    if (!criteria.some(c => c.field === field && c.query === text)) setCriteria([...criteria, { field, query: text }])
    setQuery('')
    setOffset(0)
  }
  const clearFilters = () => {
    setCriteria([])
    setQuery('')
    setField('')
    setStatus('')
    setOffset(0)
  }
  const download = () => downloadChartFile(new Blob(['\uFEFF', resultsCsv(items, group, fields)],
    { type: 'text/csv;charset=utf-8' }), group.length ? 'pyruns-groups' : 'pyruns-results', 'csv')
  const start = offset < items.length ? offset : 0
  const current = items.slice(start, start + PAGE)
  const header = (key: string, label: string, record = false) => {
    const active = key === order.key && !!order.field === record
    return <th key={(record ? 'field:' : '') + key} aria-sort={!active ? 'none' : order.desc ? 'descending' : 'ascending'}>
      <button title={label} onClick={() => {
        setOffset(0)
        setOrder({ key, field: record, desc: active ? !order.desc : record ? numeric.has(key) : key !== 'task' })
      }}><span className="truncate">{label}</span>{active && (order.desc ? <ArrowDown size={14} /> : <ArrowUp size={14} />)}</button>
    </th>
  }
  const setColumns = (next: string[] | null) => {
    setChosen(next)
    if (order.field && !next?.includes(order.key)) setOrder(group.length ? { key: 'count', desc: true } : recent)
    try { localStorage.setItem(columnKey, JSON.stringify(next)) } catch { /* Session only. */ }
  }
  const changeGroup = (keys: string[]) => {
    setGroup(keys)
    setOffset(0)
    setOrder(keys.length ? { key: 'count', desc: true } : recent)
    setSelection([])
  }
  const checked = (run: RunRef) => selection.some(r => r.task === run.task && r.run === run.run)
  const checkbox = (run: RunRef) => <input type="checkbox" aria-label={runLabel(run)} checked={checked(run)}
    disabled={!checked(run) && selection.length >= MAX_LINES}
    onChange={() => setSelection(checked(run) ? selection.filter(r => r.task !== run.task || r.run !== run.run) :
      [...selection, { task: run.task, run: run.run }])} />
  const compareButton = <button className="result-action result-primary" disabled={!selection.length}
    onClick={() => { setDetail(undefined); setCompare(selection) }}>
    <ChartLine size={15} />{t('Compare runs')}{selection.length > 0 && ' · ' + selection.length + '/' + MAX_LINES}
  </button>
  const editingGroup = menu === 'group'
  const detailRow = !group.length && detail?.rows[0]
  const statusText = (value: string) => t(STATUS_LABELS[value as TaskStatus] ?? 'Unknown')
  const single = (row: RunResult) => <>
    <td>{checkbox(row)}</td>
    <td>
      <button className="result-run" title={runLabel(row)} onClick={() => setDetail({ rows: [row], id: runLabel(row), stats: new Map() })}>
        {row.warnings.length > 0 && <TriangleAlert aria-label={t('Metric warning')} size={14} className="text-amber-600" />}
        <span className="truncate">{row.task}</span><span>#{row.run}</span>{row.checkpoints.length > 0 && <FolderTree size={14} />}
      </button>
    </td>
    <td><span className="task-status-dot mr-2" data-task-tone={row.status} />{statusText(row.status)}</td>
    <td>{row.start_time?.replace(/_(\d\d)-(\d\d)-(\d\d)$/, ' $1:$2:$3') || '—'}</td>
    <td>{durationLabel(row.duration_seconds)}</td>
  </>
  return <DataDialog title={t('Results')} className={compare ? 'results-dialog comparing' : 'results-dialog'} close={close}
    actions={compare ? <button className="result-action" onClick={() => setCompare(undefined)}><ArrowLeft size={15} />{t('Back to results')}</button> :
      <><button className="result-action" title={t('Export filtered rows and visible columns')} disabled={busy || !!error || !items.length} onClick={download}>
          <Download size={15} />CSV</button>
        <button aria-label={t('Refresh results')} title={t('Refresh results')} className="result-action" disabled={busy}
        onClick={() => setRefresh(v => v + 1)}><RefreshCw size={15} className={busy ? 'motion-safe:animate-spin' : ''} /></button>
        {compareButton}</>}>
    {compare ? <div className="flex min-h-0 flex-1 flex-col">
      <TrackPanel workspace={workspace} {...compare[0]} initialRuns={compare} live={false} visible={visible} onClose={() => setCompare(undefined)} />
    </div> : <>
      <div className="result-tools">
        <select aria-label={t('Run status')} value={status} onChange={e => { setStatus(e.target.value); setOffset(0) }}>
          <option value="">{t('All runs')}</option>
          {['completed', 'running', 'failed', 'cancelled', 'unavailable', 'unknown'].map(key => <option key={key} value={key}>{statusText(key)}</option>)}
        </select>
        <div className="result-search">
          <select aria-label={t('Filter field')} value={field} onChange={e => { setField(e.target.value); setOffset(0) }}>
            <option value="">{t('Task name')}</option>
            {keys.map(key => <option key={key} value={key}>{key}</option>)}
          </select>
          <Search size={15} />
          <input aria-label={t('Filter results')} type="search" placeholder={field && numeric.has(field) ? t('e.g. >= 0.8') : t('Filter results')}
            onKeyDown={e => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) addFilter() }}
            value={query} onChange={e => { setQuery(e.target.value); setOffset(0) }} />
          <button type="button" aria-label={t('Add filter')} title={t('Add filter') + ' · Enter'} disabled={!query.trim()} onClick={addFilter}><Plus size={16} /></button>
        </div>
        <button className="result-action" aria-expanded={editingGroup} disabled={!keys.length || busy || !!error}
          onClick={() => setMenu(editingGroup ? undefined : 'group')}><FolderTree size={15} />{t('Group by')}{group.length > 0 && ' · ' + group.length}</button>
        <button className="result-action" disabled={!keys.length || busy} aria-expanded={menu === 'columns'}
          onClick={() => setMenu(menu === 'columns' ? undefined : 'columns')}><Columns3 size={15} />{t('Columns')}</button>
      </div>
      {criteria.length > 0 && <div className="result-filters">
        {criteria.map(({ field, query }, i) => <button key={i} title={query} onClick={() => {
          setCriteria(criteria.filter((_, n) => n !== i))
          setOffset(0)
        }}><span className="truncate">{field || t('Task name')} · {query}</span><X size={13} /></button>)}
        <button onClick={clearFilters}>{t('Clear filters')}</button>
      </div>}
      {menu && <div className="result-fields">
        {keys.map(key => {
          const selection = editingGroup ? group : shown
          const selected = selection.includes(key)
          return <label key={key}><input type="checkbox" checked={selected} onChange={() => {
            const next = selected ? selection.filter(k => k !== key) : [...selection, key]
            if (editingGroup) changeGroup(next)
            else setColumns(next)
          }} />{key}</label>
        })}
        <button className="result-action" onClick={() => editingGroup ? changeGroup([]) : setColumns(null)}>{t('Reset')}</button>
        <button className="result-action" onClick={() => setMenu(undefined)} aria-label={t('Close')}><X size={15} /></button>
      </div>}
      {error && <p role="alert" className="mx-4 my-2">{t('Results incomplete. Refresh to retry.')} {t(error)}</p>}
      {current.length ? <div className="result-table" data-grouped={group.length > 0 || undefined} key={start}>
        <table>
          <thead><tr>{group.length ? <>
            {header('count', t('Runs'))}{group.map(k => header(k, k, true))}
          </> : <>
            <th aria-label={t('Select runs')} />{header('task', t('Task'))}{header('status', t('Status'))}
            {header('start_time', t('Started'))}{header('duration_seconds', t('Duration'))}
          </>}{fields.map(k => header(k, k, true))}</tr></thead>
          <tbody>{current.map(item => {
            const row = item.rows[0]
            return <tr key={item.id} data-selected={!group.length && checked(row) || undefined}>
              {group.length ? <>
                <td><button className="result-run" onClick={() => setDetail(item)}>{item.rows.length}<ChevronRight size={14} /></button></td>
                {group.map(key => <td key={key}>{formatField(fieldValue(row, key))}</td>)}
              </> : single(row)}
              {fields.map(key => {
                const s = item.stats.get(key)
                const text = !group.length ? formatField(fieldValue(row, key)) : s ? formatValue(s.mean, 7) + ' ± ' + formatValue(s.sd, 5) : '—'
                return <td key={key} title={s ? text + ' · n=' + s.count : text}>{text}
                  {s && s.count < item.rows.length && <small> n={s.count}</small>}</td>
              })}
            </tr>
          })}</tbody>
        </table>
      </div> : <div className="m-auto py-12 text-txt-secondary">{busy ? t('Loading…') : !rows.length ? t('No runs yet.') :
        <button className="result-action" onClick={clearFilters}>{t('No matching runs. Show all')}</button>}</div>}
      <div className="result-footer">
        <span>{t('{{count}} runs', { count: filtered.length })}{group.length > 0 && ' · ' + t('Mean ± population SD')}
          {progress && <span className="result-progress">{t('Tasks')} {progress}</span>}</span>
        {selection.length >= 2 && <button className="result-action" onClick={() => setSummary(true)}>{t('Parameters & results')}</button>}
        {selection.length > 0 && <button className="result-action" onClick={() => setSelection([])}>{t('Clear selection')}</button>}
        <Pagination showTotal={false} total={items.length} offset={start} limit={PAGE} onOffsetChange={setOffset} />
      </div>
      {summary && selection.length >= 2 && <DataDialog className="result-detail result-comparison" title={t('Parameters & results')} close={() => setSummary(false)}>
        <div className="track-form overflow-auto p-4"><RunSummaryComparison refs={selection} /></div>
      </DataDialog>}
      {detail && <DataDialog className="result-detail" title={detailRow ? runLabel(detailRow) :
        group.map(key => key + ' = ' + formatField(fieldValue(detail.rows[0], key))).join(' · ')}
        close={() => setDetail(undefined)} actions={detailRow ?
          <><CurveDownload run={detailRow} className="result-action" label={t('Raw curves · CSV')} />
            <button className="result-action" onClick={() => { setDetail(undefined); setCompare([detailRow]) }}><ChartLine size={15} />{t('Charts')}</button></> : compareButton}>
        <div className="overflow-auto p-4">
          {detailRow ? <>
            {detailRow.warnings.map(w => <div role="status" className="mb-3 flex items-center gap-2" key={w}>
              <TriangleAlert size={15} className="text-amber-600 dark:text-amber-400" />{metricWarning(w)}
            </div>)}
            {detailRow.checkpoints.map((entry, i) => <Checkpoint key={i} entry={entry} />)}
            <dl className="result-record">{Object.entries(detailRow.record).map(([key, value]) => {
              const links = detailRow.checkpoints.filter(item => item.key === key)
              if (links.length === 1 && links[0].path === value) return null
              return <div key={key}><dt>{key}</dt><dd>{formatField(value)}</dd></div>
            })}</dl>
          </> : detail.rows.map(row => <label className="result-member" key={runLabel(row)}>
            {checkbox(row)}<span>{runLabel(row)}</span><span>{statusText(row.status)}</span>
          </label>)}
        </div>
      </DataDialog>}
    </>}
  </DataDialog>
}
