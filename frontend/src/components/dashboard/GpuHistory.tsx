import { useDashboardStore } from '@/store'
import { t } from '@/i18n'

export default function GpuHistory({ card, intervalSec }: { card: string; intervalSec: number }) {
  const history = useDashboardStore(state => state.gpuHistory)
  const frames = history.filter(frame => card in frame.cards)
  const latest = frames[frames.length - 1]
  if (!latest) return null
  const span = latest.time - frames[0].time
  const stale = Date.now() - latest.received > Math.max(10, intervalSec * 2.5) * 1000
  return <section aria-label={t('Recent GPU activity')} className="border-t border-border-subtle pt-3">
    <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-2">
      <h3 className="text-xs font-semibold">{t('Recent GPU activity')}</h3>
      <span className="text-2xs text-txt-secondary">{stale ? t('Awaiting a fresh GPU reading') :
        t('{{count}} samples · {{seconds}} s', { count: frames.length, seconds: Math.round(span) })}</span>
    </div>
    <div className="grid gap-3 sm:grid-cols-2">{(['compute', 'memory'] as const).map(field => {
      const points = frames.flatMap((frame, index) => {
        const value = frame.cards[card][field]
        const prev = frames[index - 1]
        const connect = prev?.cards[card][field] != null && frame.time - prev.time <= intervalSec * 1.75
        return value == null ? [] : [{
          time: frame.time, value, connect,
          x: span ? 2 + 236 * (frame.time - frames[0].time) / span : 238, y: 26 - value / 4,
        }]
      })
      const current = latest.cards[card][field]
      const label = t(field === 'compute' ? 'Compute' : 'VRAM')
      return <figure key={field} className="min-w-0">
        <figcaption className="flex justify-between gap-2 text-xs">
          <span>{label}</span><span className="font-mono">{current == null ? '—' : `${Math.round(current)}%`}</span>
        </figcaption>
        <svg aria-hidden="true" viewBox="0 0 240 28" preserveAspectRatio="none"
          className={`my-1 block h-8 w-full border-b border-border-subtle ${field === 'compute' ? 'text-emerald-600 dark:text-emerald-400' : 'text-sky-600 dark:text-sky-400'}`}>
          <path d={points.map(p => `${p.connect ? 'L' : 'M'}${p.x},${p.y}`).join(' ')}
            fill="none" stroke="currentColor" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
          {points.map(p => <line key={p.time} x1={p.x} x2={p.x} y1={p.y} y2={p.y + .1}
            stroke="currentColor" strokeWidth="3" strokeLinecap="round" vectorEffect="non-scaling-stroke" />)}
        </svg>
        {points.length > 0 && <span className="text-2xs text-txt-secondary">
          {t('Observed range: {{min}}–{{max}}%', { min: Math.round(Math.min(...points.map(p => p.value))),
            max: Math.round(Math.max(...points.map(p => p.value))) })}
        </span>}
      </figure>
    })}</div>
  </section>
}
