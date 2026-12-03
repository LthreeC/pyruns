import { useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronRight } from 'lucide-react'
import * as api from '@/api'
import { useLiveResource } from '@/hooks/useLiveResource'
import { t } from '@/i18n'
import type { ActivityKind, DeviceSnapshot, NetworkLink } from '@/types'
import { formatByteRate, formatMemoryBytes } from '@/utils/resourceFormat'
import { trendPath, type HostFrame } from '@/utils/hostHistory'

function DeviceTrend({ time, incoming, outgoing, kind, intervalSec }: {
  time: number; incoming?: number; outgoing?: number; kind: ActivityKind; intervalSec: number
}) {
  const [frames, setFrames] = useState<HostFrame[]>([])
  const rx = kind === 'disk' ? 'disk_read_Bps' : 'network_recv_Bps'
  const tx = kind === 'disk' ? 'disk_write_Bps' : 'network_send_Bps'
  useEffect(() => {
    setFrames(prev => [...prev.filter(p => p.time < time && time - p.time <= 120).slice(-119),
      { time, [rx]: incoming, [tx]: outgoing }])
  }, [time, incoming, outgoing, rx, tx])
  if (frames.length < 2) return null
  const peak = frames.reduce((max, row) => Math.max(max, row[rx] ?? -1, row[tx] ?? -1), -1)
  return <figure aria-label={t('Recent throughput')} className="pt-2">
    <figcaption className="flex gap-3 text-xs">
      <span className="inline-flex items-center gap-1.5 text-sky-700 dark:text-sky-300">
        <i aria-hidden="true" className="w-4 border-t-2" />{t(kind === 'disk' ? 'Read' : 'Receive')}
      </span>
      <span className="inline-flex items-center gap-1.5 text-emerald-700 dark:text-emerald-300">
        <i aria-hidden="true" className="w-4 border-t-2 border-dashed" />{t(kind === 'disk' ? 'Write' : 'Send')}
      </span>
      <span className="ml-auto text-txt-secondary">{t('Peak')} {peak < 0 ? '—' : formatByteRate(peak)}</span>
    </figcaption>
    <svg aria-hidden="true" viewBox="-1 -2 402 60" preserveAspectRatio="none" className="h-10 w-full">
      {([rx, tx] as const).map(key => <path key={key} d={trendPath(frames, key, intervalSec * 1.75, Math.max(peak, 1))}
        className={key === rx ? 'text-sky-700 dark:text-sky-300' : 'text-emerald-700 dark:text-emerald-300'}
        fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray={key === tx ? '5 3' : undefined} vectorEffect="non-scaling-stroke" />)}
    </svg>
  </figure>
}

export default function DeviceActivity({ kind, intervalSec }: { kind: ActivityKind; intervalSec: number }) {
  const last = useRef<DeviceSnapshot | null>(null)
  const links = useRef<Record<string, NetworkLink>>({})
  const [expanded, setExpanded] = useState<string | null>(null)
  const [showAll, setShowAll] = useState(false)
  const { data, error } = useLiveResource(async (signal, first) => {
    const initial = first || last.current == null
    const sample = await api.getDeviceActivity(kind, initial, signal)
    signal.throwIfAborted()
    if (initial) links.current = sample.links ?? {}
    const previous = initial ? sample.previous : last.current
    last.current = sample.current
    return { current: sample.current, previous }
  }, intervalSec)

  const network = kind === 'network'
  const current = data?.current
  const names = Object.keys(current?.devices ?? {}).sort()
  if (error || !current || !names.length) {
    return <p role="status" className="py-2 text-xs text-txt-secondary">
      {error || t(!data ? 'Sampling devices…' : network ? 'No network counters reported.' : 'No device counters reported.')}
    </p>
  }
  const previous = data?.previous
  const seconds = previous ? current.time - previous.time : 0
  const labels = network ? ['Receive', 'Send'] : ['Read', 'Write']
  const countFields = network ? ['packets_recv', 'packets_sent'] : ['read_count', 'write_count']
  const byteFields = network ? ['bytes_recv', 'bytes_sent'] : ['read_bytes', 'write_bytes']
  const grid = 'grid grid-cols-[minmax(0,1fr)_6rem_6rem] items-center gap-x-1 sm:grid-cols-[minmax(0,1fr)_7rem_7rem]'
  return (
    <section>
      <div className={`${grid} px-2 pb-1.5 text-right text-2xs font-medium text-txt-secondary`}>
        <span className="text-left">{t(network ? 'Interface' : 'Device')}</span>
        {labels.map(label => <span key={label}>{t(label)}</span>)}
      </div>
      <div className="divide-y divide-border-subtle border-y border-border-subtle">
        {(showAll ? names : names.slice(0, 12)).map(name => {
          const now = current.devices[name]
          const before = previous?.devices[name]
          const delta = (key: string) => {
            const value = now[key] - (before?.[key] ?? NaN)
            return seconds > 0 && Number.isFinite(value) && value >= 0 ? value : null
          }
          const rate = (key: string, bytes = false) => {
            const value = delta(key)
            if (value == null) return '—'
            return bytes ? formatByteRate(value / seconds) : (value / seconds).toFixed(1)
          }
          const open = expanded === name
          const [incoming, outgoing] = byteFields.map(key => delta(key))
          const busy = delta('busy_time')
          const link = links.current[name]
          const Icon = open ? ChevronDown : ChevronRight
          const row = (label: string, values: string[]) => (
            <div className={`${grid} py-1.5`}>
              <dt className="text-txt-secondary">{t(label)}</dt>
              {values.map((value, index) => <dd key={index} className="text-right tabular-nums">{value}</dd>)}
            </div>
          )
          return <div key={name}>
            <button type="button" aria-expanded={open} onClick={() => setExpanded(open ? null : name)}
              className={`${grid} touch-target min-h-11 w-full px-2 text-left text-xs hover:bg-surface-overlay focus-visible:outline-accent`}>
              <span className="flex min-w-0 items-center gap-1 font-medium"><Icon aria-hidden="true" className="size-3 shrink-0" /><span className="break-all">{name}</span></span>
              {byteFields.map(key => <span key={key} className="text-right font-mono text-2xs tabular-nums">{rate(key, true)}</span>)}
            </button>
            {open && <div className="bg-surface-overlay/50 px-2 py-1 text-2xs">
              <DeviceTrend kind={kind} intervalSec={intervalSec} time={current.time}
                incoming={incoming == null ? undefined : incoming / seconds}
                outgoing={outgoing == null ? undefined : outgoing / seconds} />
              <dl>
              {link && <div className="flex flex-wrap items-center gap-x-3 py-1.5">
                <dt>{t('Link')}</dt><dd>{t(link.up ? 'Link up' : 'Link down')}</dd>
                {link.speed_mbps > 0 && <dd>{link.speed_mbps.toLocaleString()} Mb/s</dd>}
                {link.mtu > 0 && <dd>MTU {link.mtu}</dd>}
              </div>}
              {row('Total bytes', byteFields.map(key => formatMemoryBytes(now[key])))}
              {row(network ? 'Packets/s' : 'Operations/s', countFields.map(key => rate(key)))}
              {row(network ? 'Mean packet size' : 'Mean request size', byteFields.map((key, i) => {
                const bytes = delta(key), count = delta(countFields[i])
                return bytes != null && count ? formatMemoryBytes(bytes / count) : '—'
              }))}
              {row(network ? 'Total packets' : 'Total operations', countFields.map(key => now[key]?.toLocaleString() ?? '—'))}
              {network ? <>
                {row('Total errors', ['errin', 'errout'].map(key => now[key]?.toLocaleString() ?? '—'))}
                {row('Total drops', ['dropin', 'dropout'].map(key => now[key]?.toLocaleString() ?? '—'))}
              </> : now.read_time != null && now.write_time != null && row('Mean I/O time', ['read_time', 'write_time'].map((key, i) => {
                const time = delta(key), operations = delta(countFields[i])
                return time != null && operations ? `${(time / operations).toFixed(1)} ms` : '—'
              }))}
              {!network && now.busy_time != null && <div className="flex justify-between gap-2 py-1.5">
                <dt>{t('Device busy')}</dt><dd>{busy == null ? '—'
                  : `${Math.min(100, busy / (seconds * 10)).toFixed(1)}%`}</dd>
              </div>}
            </dl></div>}
          </div>
        })}
      </div>
      {names.length > 12 && <button type="button" className="min-h-11 px-2 text-xs font-medium text-accent" onClick={() => setShowAll(!showAll)}>
        {showAll ? t('Show fewer') : t('Show all {{count}} devices', { count: names.length })}
      </button>}
    </section>
  )
}
