import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { ChevronRight, RefreshCw } from 'lucide-react'
import { ApiError, getHostProcesses, getLocalFilesystems } from '@/api'
import { t } from '@/i18n'
import type { HostProcess } from '@/types'
import { errorMessage } from '@/utils/errors'
import { processRows, type ProcessOrder } from '@/utils/processTree'
import { formatMemoryBytes } from '@/utils/resourceFormat'

function Snapshot<T>({ load, children }: {
  load: (signal: AbortSignal) => Promise<T>
  children: (data: T, refreshButton: ReactNode) => ReactNode
}) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [loading, setLoading] = useState(true)
  useEffect(() => {
    let active = true
    const controller = new AbortController()
    const timeout = window.setTimeout(() => controller.abort(), 10_000)
    setLoading(true)
    setError('')
    void load(controller.signal).then(result => { if (active) setData(result) },
      err => { if (active) setError(err instanceof ApiError && err.status === 404
        ? t('This UI service lacks this metric. Restart it after updating Pyruns.') : errorMessage(err)) }
    ).finally(() => { window.clearTimeout(timeout); if (active) setLoading(false) })
    return () => { active = false; window.clearTimeout(timeout); controller.abort() }
  }, [load, refresh])
  const refreshButton = <button type="button" disabled={loading} onClick={() => setRefresh(n => n + 1)}
    className="ml-auto flex min-h-9 shrink-0 items-center gap-1.5 px-2 text-xs text-accent hover:bg-surface-hover disabled:text-txt-secondary">
    <RefreshCw aria-hidden="true" className="size-3.5" />{t(loading ? 'Loading…' : 'Refresh snapshot')}
  </button>
  return <div className="space-y-2" aria-busy={loading}>
    {error && <p role="alert" className="text-xs text-txt-secondary">{error}</p>}
    {data === undefined ? refreshButton : children(data, refreshButton)}
  </div>
}

export function Filesystems() {
  return <Snapshot load={getLocalFilesystems}>{(rows, refreshButton) => <>{refreshButton}{rows.length === 0
    ? <p role="status" className="text-xs text-txt-secondary">{t('No readable local volumes.')}</p>
    : <table className="w-full text-right text-xs"><thead><tr>
      <th className="text-left">{t('Local volume')}</th><th>{t('Free space')}</th><th>{t('Total')}</th>
    </tr></thead><tbody>{rows.map(r => <tr key={r.mount} className="border-t border-border-subtle">
      <th className="break-all py-2 text-left font-medium">{r.mount} <small className="text-txt-secondary">{r.kind}</small></th>
      <td className="whitespace-nowrap pl-2 tabular-nums">{formatMemoryBytes(r.free)}</td><td className="whitespace-nowrap pl-2 tabular-nums">{formatMemoryBytes(r.total)}</td>
    </tr>)}</tbody></table>}</>}</Snapshot>
}

type RenderDetails = (process: HostProcess, close: () => void) => ReactNode

export function ProcessExplorer({ renderDetails }: { renderDetails: RenderDetails }) {
  return <Snapshot load={getHostProcesses}>{(rows, refreshButton) =>
    <ProcessList processes={rows} renderDetails={renderDetails} refreshButton={refreshButton} />}</Snapshot>
}

function ProcessList({ processes, renderDetails, refreshButton }: {
  processes: HostProcess[]; renderDetails: RenderDetails; refreshButton: ReactNode
}) {
  const [order, setOrder] = useState<ProcessOrder>('tree')
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(0)
  const [selected, select] = useState<HostProcess | null>(null)
  const trigger = useRef<HTMLButtonElement | null>(null)
  const rows = useMemo(() => processRows(processes, query, order), [processes, query, order])
  const size = 40
  const last = Math.max(0, Math.ceil(rows.length / size) - 1)
  const current = Math.min(page, last)
  const columns = 'grid grid-cols-[3.75rem_minmax(0,1fr)_4rem_4.75rem_0.75rem] items-center gap-x-2 px-2'
  const close = () => { select(null); trigger.current?.focus({ preventScroll: true }) }
  return <div onKeyDown={e => { if (e.key === 'Escape' && selected && processes.includes(selected)) { e.preventDefault(); close() } }}>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <input type="search" aria-label={t('Search all processes')} placeholder={t('Search all processes')} value={query}
        onChange={e => { setQuery(e.target.value); setPage(0); select(null) }}
        className="min-h-9 min-w-28 flex-1 border-b border-border-subtle bg-transparent px-2 text-xs" />
      <select aria-label={t('Process order')} value={order} className="min-h-9 border border-border-subtle bg-surface-raised px-2 text-xs"
        onChange={e => { setOrder(e.target.value as ProcessOrder); setPage(0); select(null) }}>
        {Object.entries({ tree: 'Process tree', cpu_percent: 'CPU', rss_bytes: 'RAM', pid: 'PID', name: 'Name' }).map(([key, label]) =>
          <option value={key} key={key}>{t(label)}</option>)}
      </select>
      {refreshButton}
    </div>
    <div className={`${columns} py-1.5 text-xs font-medium text-txt-secondary`}>
      <span>PID</span><span>{t('Process')}</span><span className="text-right">CPU</span><span className="text-right">RSS</span>
    </div>
    {rows.slice(current * size, (current + 1) * size).map(({ process: p, depth }) => {
      const open = selected === p
      return <div key={p.pid} className="border-t border-border-subtle">
        <button type="button" aria-expanded={open}
          onClick={e => { trigger.current = e.currentTarget; select(open ? null : p) }}
          className={`${columns} min-h-9 w-full py-1 text-left text-xs hover:bg-surface-hover aria-expanded:bg-surface-overlay focus-visible:outline-accent`}>
          <span className="tabular-nums text-txt-secondary">{p.pid}</span>
          <span className="break-all" style={{ paddingInlineStart: Math.min(6, depth) * 7 }}>
            {depth > 0 && <span aria-hidden="true" className="text-txt-tertiary">└ </span>}{p.name || t('Unknown')}
          </span>
          <span className="whitespace-nowrap text-right tabular-nums"><span className="sr-only">CPU </span>{p.cpu_percent == null ? '—' : p.cpu_percent + '%'}</span>
          <span className="whitespace-nowrap text-right tabular-nums"><span className="sr-only">RSS </span>{p.rss_bytes == null ? '—' : formatMemoryBytes(p.rss_bytes)}</span>
          <ChevronRight aria-hidden="true" className={open ? 'size-3 rotate-90' : 'size-3'} />
        </button>
        {open && renderDetails(p, close)}
      </div>
    })}
    {rows.length === 0 ? <p role="status" className="p-2 text-xs">{t('No matching processes.')}</p>
      : <div className="flex min-h-10 items-center justify-end gap-3 text-xs">
        <span className="mr-auto tabular-nums">{current * size + 1}–{Math.min(rows.length, (current + 1) * size)} / {rows.length}</span>
        {last > 0 && ([[-1, 'Previous'], [1, 'Next']] as const).map(([step, label]) =>
          <button key={step} type="button" disabled={step === -1 ? current === 0 : current === last}
            onClick={() => { setPage(current + step); select(null) }} className="min-h-10 px-2 text-accent disabled:opacity-40">{t(label)}</button>)}
      </div>}
  </div>
}
