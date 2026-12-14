import { useEffect, useRef, useState } from 'react'
import { Download, FileDown } from 'lucide-react'
import { useTranslation } from '@/i18n'
import { exportTrackCsv } from '@/api'
import DataDialog from '@/components/shared/DataDialog'
import { errorMessage } from '@/utils/errors'
import { rawValue, type TrackPoint } from './trackSeries'
import { downloadChartFile, formatValue } from './trackPlot'
import { comparisonLabel, comparisonMetric, ELAPSED, runLabel, type Card, type RunData, type RunRef } from './trackView'

export function CurveDownload({ run, className = 'track-link', label = runLabel(run) }: {
  run: RunRef; className?: string; label?: string
}) {
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const request = useRef<AbortController>()
  useEffect(() => () => request.current?.abort(), [])

  async function download() {
    const controller = request.current = new AbortController()
    setPending(true)
    setError('')
    try {
      const blob = await exportTrackCsv(run.task, run.run, controller.signal)
      if (!controller.signal.aborted) downloadChartFile(blob, run.task + '-run' + run.run, 'csv')
    } catch (err) {
      if (!controller.signal.aborted) setError(errorMessage(err))
    } finally {
      if (!controller.signal.aborted) setPending(false)
    }
  }
  return <>
    <button className={className} disabled={pending} onClick={() => void download()}>
      <FileDown size={15} /><span className="truncate">{label}</span>{pending && '…'}
    </button>
    {error && <span role="alert" title={error} className="truncate">{error}</span>}
  </>
}


export default function TrackSummary({ runs, card, title, save, close, locate }: {
  runs: RunData[]; card: Card; title: string; save?: () => void; close: () => void
  locate: (slot: number, x: number, point: TrackPoint) => void
}) {
  const { t } = useTranslation()
  const source = runs.map(run => ({ run, metric: comparisonMetric(card, run),
    label: runs.length === 1 ? card.metric : comparisonLabel(card, run) }))
  const aggregate = runs.length > 1 && card.mean
  if (!aggregate && !card.histogram) {
    for (const metric of card.extra ?? []) source.push({ run: runs[0], metric, label: metric })
  }
  return (
    <DataDialog className="track-summary" title={t('Statistics') + ' · ' + title} close={close}
      actions={<button className="track-add" disabled={!save} onClick={save}><Download size={14} />{t('Save SVG')}</button>}>
      <div className="overflow-auto px-5 py-4">
        <div className="mb-2 text-txt-secondary">{runs.some(r => r.more) ? t('Loading history…') : t('All raw samples · gaps excluded')}</div>
        <table>
          <thead><tr>
            <th>{t('Series')}</th>
            <th>{t('Min')}</th><th>{t('Max')}</th><th>{t('Last')}</th><th>{t('Mean')}</th>
            <th>{t('Valid')}</th><th>{t('Gaps')}</th>
          </tr></thead>
          <tbody>{source.map(({ run, label, metric }, slot) => {
            const data = run.traces.get(metric)
            const stats = data?.stats
            if (!stats || !data) return <tr key={slot}><th>{label}</th><td colSpan={6}>{t('Missing')}</td></tr>
            const name = card.axis === undefined ? data.axis : card.axis
            const axis = name === ELAPSED ? run.timeline?.axes.get(metric) : name ? run.traces.get(name) : undefined
            const axisLabel = name === ELAPSED ? 's' : name || t('Sample')
            function cell(p: TrackPoint) {
              const x = !name ? p.n : name === data!.axis ? p.x :
                axis?.raw && axis.ordered && axis.count === data!.count ? rawValue(axis, p.n - 1) : undefined
              const content = <>{formatValue(p.y, 7)}{x !== undefined && <small>{axisLabel} {formatValue(x, 8)}</small>}</>
              const jump = x !== undefined && !aggregate && !card.histogram && !card.smoothing &&
                (!card.logX || x > 0) && (!card.logY || p.y > 0)
              return <td title={String(p.y)}>{jump ?
                <button onClick={() => locate(slot, x, p)}>{content}</button> : content}</td>
            }
            return <tr key={slot}>
              <th title={label}>{label}</th>{cell(stats.min)}{cell(stats.max)}{cell(stats.last)}
              <td title={String(stats.mean)}>{formatValue(stats.mean, 7)}</td><td>{stats.valid}</td><td>{data.count - stats.valid}</td>
            </tr>
          })}</tbody>
        </table>
        <h3 className="mb-1 mt-5 font-semibold">{t('Raw curves · CSV')}</h3>
        {runs.map(run => <CurveDownload key={runLabel(run)} run={run} />)}
      </div>
    </DataDialog>
  )
}
