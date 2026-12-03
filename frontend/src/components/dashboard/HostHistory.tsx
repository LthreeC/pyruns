import { useEffect, useMemo, useRef, useState } from 'react'
import { t } from '@/i18n'
import { useDashboardStore } from '@/store'
import { formatByteRate } from '@/utils/resourceFormat'
import { historyFields, parseHostRecording, trendPath, type HistoryField, type HostFrame } from '@/utils/hostHistory'

const labels = ['CPU', 'RAM', 'GPU Avg', 'GPU VRAM', 'Disk read', 'Disk write', 'Network receive', 'Network send']

export default function HostHistory({ intervalSec }: { intervalSec: number }) {
  const live = useDashboardStore(s => s.hostHistory)
  const [recording, setRecording] = useState<{ name: string; frames: HostFrame[]; gap: number }>()
  const [field, setField] = useState<HistoryField>('cpu_percent')
  const [index, setIndex] = useState<number>()
  const [error, setError] = useState('')
  const request = useRef(0)
  useEffect(() => () => { request.current++ }, [])
  const rows = recording?.frames ?? live
  const maxGap = recording?.gap ?? intervalSec * 1750
  const path = useMemo(() => rows.length ? trendPath(rows, field, maxGap) : '', [rows, field, maxGap])
  const pos = Math.min(index ?? rows.length - 1, rows.length - 1)
  const sample = rows[pos]
  const value = sample?.[field]
  const first = rows[0]?.time, last = rows[rows.length - 1]?.time
  const open = async (file: File) => {
    const ticket = ++request.current
    setError('')
    if (file.size > 8 * 1024 ** 2) { setError(t('Open recordings up to 8 MiB here, or use a spreadsheet.')); return }
    try {
      const content = await file.text()
      if (ticket !== request.current) return
      const frames = parseHostRecording(content).sort((a, b) => a.time - b.time)
      const gaps = frames.slice(1).map((r, i) => r.time - frames[i].time).sort((a, b) => a - b)
      setRecording({ name: file.name, frames, gap: (gaps[Math.floor((gaps.length - 1) / 2)] ?? 0) * 2 })
      setIndex(frames.length - 1)
    } catch { if (ticket === request.current) setError(t('Choose a CSV created by pyr metrics --record.')) }
  }
  return <div className="space-y-2 text-xs">
    <div className="flex flex-wrap items-center gap-2">
      <select aria-label={t('History metric')} value={field} className="min-h-9 border border-border-subtle bg-surface-raised px-2"
        onChange={e => setField(e.target.value as HistoryField)}>
        {(recording ? historyFields : historyFields.slice(0, 2)).map((key, i) => <option key={key} value={key}>{t(labels[i])}</option>)}
      </select>
      <label className="ml-auto inline-flex min-h-10 cursor-pointer items-center px-2 text-accent focus-within:outline">
        {t('Open recording…')}<input type="file" accept=".csv,text/csv" className="sr-only" onChange={e => {
          const file = e.target.files?.[0]; e.target.value = ''; if (file) void open(file)
        }} />
      </label>
      {recording && <button type="button" className="min-h-10 px-2 text-accent" onClick={() => {
        request.current++; setRecording(undefined); setIndex(undefined); setField('cpu_percent'); setError('')
      }}>{t('Back to live')}</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {recording && <p className="break-all text-txt-secondary">{recording.name}</p>}
    {sample && <figure>
      <figcaption className="flex items-baseline justify-between gap-2">
        <time dateTime={new Date(sample.time).toISOString()}>{new Date(sample.time).toLocaleString()}</time>
        <strong className="font-mono">{value == null ? '—' : field.endsWith('_percent') ? value + '%' : formatByteRate(value)}</strong>
      </figcaption>
      <svg aria-hidden="true" viewBox="-1 -2 402 60" preserveAspectRatio="none" className="my-2 h-16 w-full border-b border-border-subtle text-accent">
        <path d={path} fill="none" stroke="currentColor" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
        <line x1={(sample.time - first) / Math.max(1, last - first) * 400} x2={(sample.time - first) / Math.max(1, last - first) * 400}
          y1="0" y2="56" stroke="currentColor" opacity=".4" />
      </svg>
      {recording && rows.length > 1 && <>
        <input type="range" aria-label={t('Recording time')} aria-valuetext={new Date(sample.time).toLocaleString()}
          min={0} max={rows.length - 1} value={pos} onChange={e => setIndex(Number(e.target.value))} className="w-full accent-accent" />
        <div className="flex justify-between gap-3 text-2xs text-txt-secondary">
          <span>{new Date(first).toLocaleString()}</span><span>{new Date(last).toLocaleString()}</span>
        </div>
      </>}
    </figure>}
    <p className="select-text text-txt-secondary">{t('Record on the host')} <code>pyr metrics --record host.csv</code></p>
  </div>
}
