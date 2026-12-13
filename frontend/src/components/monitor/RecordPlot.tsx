import { useRef, useState } from 'react'
import { Download } from 'lucide-react'
import { useThemeStore } from '@/store'
import { useTranslation } from '@/i18n'
import { dashes, formatValue, lineColor } from './trackPlot'
import { numericFields, runLabel, type Field, type RunRef } from './trackView'

// With at most six runs, actual observations are more useful than
// interpolated labels such as "seed 15.75". Keep the two endpoints.
function ticks(field: ReturnType<typeof numericFields>[number]) {
  const sorted = field.values.map((v, i) => ({ v, f: field.fraction(i) })).sort((a, b) => a.v - b.v)
  const result = [sorted[0]]
  if (field.max !== field.min) {
    for (const tick of sorted) {
      if (tick.f - result[result.length - 1].f >= .16 && tick.f < .84) result.push(tick)
    }
    result.push(sorted[sorted.length - 1])
  }
  return result
}

function saveSvg(svg: SVGSVGElement, name: string) {
  const copy = svg.cloneNode(true) as SVGSVGElement
  const count = copy.querySelectorAll('.track-svg-key').length
  const height = 292 + Math.ceil(count / 3) * 25
  copy.setAttribute('viewBox', '0 0 740 ' + height)
  copy.setAttribute('width', '1480')
  copy.setAttribute('height', String(height * 2))
  for (const item of copy.querySelectorAll('g[opacity]')) item.removeAttribute('opacity')
  const blob = new Blob([new XMLSerializer().serializeToString(copy)], { type: 'image/svg+xml;charset=utf-8' })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = name + '.svg'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(link.href), 30_000)
}

const shorten = (s: string, max: number) => s.length <= max ? s : s.slice(0, max - 1) + '…'

export default function RecordPlot({ rows, runs, parallel }: { rows: Field[]; runs: RunRef[]; parallel: boolean }) {
  const { t } = useTranslation()
  const dark = useThemeStore(s => s.theme === 'dark')
  const svg = useRef<SVGSVGElement>(null)
  const fields = numericFields(rows)
  const [xKey, setX] = useState(fields.find(f => f.key === 'seed' && f.min !== f.max)?.key ?? fields[0]?.key)
  const [yKey, setY] = useState(fields.find(f => f.key !== xKey)?.key)
  const [chosen, setChosen] = useState(() => {
    const varying = fields.filter(f => f.min !== f.max)
    return (varying.length >= 2 ? varying : fields).slice(0, 6).map(f => f.key)
  })
  const [focus, setFocus] = useState<number>()
  if (fields.length < 2) return <p role="status">{t('Record at least two numeric fields in every run, e.g. pyr.record(lr=lr, score=score).')}</p>

  const x = fields.find(f => f.key === xKey)!, y = fields.find(f => f.key === yKey)!
  const axes = parallel ? fields.filter(f => chosen.includes(f.key)) : [x, y]
  const title = parallel ? t('Parallel coordinates') : t('Scatter plot')
  const ink = dark ? '#eef1f7' : '#202938', muted = dark ? '#b4bed0' : '#505d70'
  const grid = dark ? '#3c4354' : '#e1e6ee', paper = dark ? '#1c1f28' : '#ffffff'
  const groups = parallel ? [] : runs.map((_, i) => runs.map((_, j) => j)
    .filter(j => x.values[i] === x.values[j] && y.values[i] === y.values[j]))
  const margin = Math.max(20, ...groups.map(g => g.length * 8 + 6))
  const left = 78 + margin, right = 662, top = 48, bottom = 226
  const across = (f: number) => left + f * (right - left)
  const up = (f: number) => bottom - f * (bottom - top)
  const axisX = (i: number) => across(i / (axes.length - 1))
  const toggle = (i: number) => setFocus(focus === i ? undefined : i)
  const description = (i: number) => runLabel(runs[i]) + ' · ' + axes.map(f => f.key + ' ' + f.values[i]).join(', ')
  const selector = (label: string, value: string, set: (v: string) => void, other: string, swap: (v: string) => void) =>
    <label>{label}<select aria-label={label} value={value} onChange={e => {
      if (e.target.value === other) swap(value)
      set(e.target.value)
    }}>{fields.map(f => <option key={f.key} value={f.key}>{f.key}</option>)}</select></label>

  return <div className="track-record-plot">
    <div className="track-axes">
      {parallel ? <div className="track-fields">
        {fields.map(f => {
          const checked = chosen.includes(f.key)
          return <label key={f.key} className="track-check">
            <input type="checkbox" checked={checked} disabled={checked ? chosen.length <= 2 : chosen.length >= 6}
              onChange={() => setChosen(checked ? chosen.filter(k => k !== f.key) : [...chosen, f.key])} />
            <span className="truncate" title={f.key}>{f.key}</span>
          </label>
        })}
      </div> : <>
        {selector(t('X axis'), x.key, setX, y.key, setY)}
        {selector(t('Y axis'), y.key, setY, x.key, setX)}
      </>}
      <button className="track-add" onClick={() => svg.current && saveSvg(svg.current, parallel ? 'parallel-coordinates' : 'scatter')}>
        <Download aria-hidden="true" size={15} />{t('Save SVG')}
      </button>
    </div>
    <svg ref={svg} role="img" aria-label={title + ' · ' + runs.map((_, i) => description(i)).join(' / ')}
      viewBox="0 0 740 282" fontFamily="Segoe UI, sans-serif" fontSize="13">
      <title>{title}</title>
      <rect width="100%" height="100%" fill={paper} />
      {parallel ? axes.map((field, i) => <g key={field.key} textAnchor="middle">
        <title>{field.key}</title>
        <text x={axisX(i)} y={18} fill={ink} fontWeight="600">{shorten(field.key, 14)}</text>
        <line x1={axisX(i)} x2={axisX(i)} y1={top} y2={bottom} stroke={grid} strokeWidth="2" />
        <text x={axisX(i)} y={top - 8} fill={muted}>{formatValue(field.max)}</text>
        {field.min !== field.max && <text x={axisX(i)} y={bottom + 19} fill={muted}>{formatValue(field.min)}</text>}
      </g>) : <>
        <text x={left} y={19} fill={ink} fontWeight="600">{shorten(y.key, 60)}</text>
        <text x={across(.5)} y={272} fill={ink} textAnchor="middle" fontWeight="600">{shorten(x.key, 60)}</text>
        {ticks(y).map(({ v, f }) => <g key={'y' + v}>
          <line x1={left} x2={right} y1={up(f)} y2={up(f)} stroke={grid} />
          <text x={left - margin} y={up(f) + 4} fill={muted} textAnchor="end">{formatValue(v)}</text>
        </g>)}
        {ticks(x).map(({ v, f }) => <g key={'x' + v}>
          <line x1={across(f)} x2={across(f)} y1={top} y2={bottom} stroke={grid} />
          <text x={across(f)} y={bottom + 26} fill={muted} textAnchor="middle">{formatValue(v)}</text>
        </g>)}
      </>}
      {runs.map((r, i) => {
        const color = lineColor(i, dark)
        const group = parallel ? [i] : groups[i]
        const dots = parallel ? axes.map((a, j) => [axisX(j), up(a.fraction(i))]) :
          group[0] === i ? [[across(x.fraction(i)), up(y.fraction(i))]] : []
        const grouped = group.length > 1
        return <g key={runLabel(r)} opacity={focus === undefined || group.includes(focus) ? 1 : .18}
          className="track-record-mark" onClick={() => {
            const current = focus === undefined ? -1 : group.indexOf(focus)
            setFocus(group[current + 1])
          }}>
          <title>{group.map(description).join(' / ')}</title>
          {parallel && <polyline points={dots.map(pair => pair.join(',')).join(' ')} fill="none"
            stroke={color} strokeWidth="2.5" strokeDasharray={dashes[i].join(' ')} />}
          {dots.map(([cx, cy], j) => <g key={j}>
            {grouped ? <rect x={cx - group.length * 8} y={cy - 11} width={group.length * 16} height={22} fill={ink} /> :
              <circle cx={cx} cy={cy} r={parallel ? 5 : 11} fill={color} stroke={paper} strokeWidth="1.5" />}
            {!parallel && <text pointerEvents="none" x={cx} y={cy + 4} fill={paper} fontSize="12" fontWeight="700" textAnchor="middle">
              {group.map(index => index + 1).join('·')}
            </text>}
          </g>)}
          <text className="track-svg-key" x={18 + i % 3 * 242} y={296 + Math.floor(i / 3) * 25} fill={color} fontWeight="600">
            {i + 1} · {shorten(runLabel(r), 26)}
          </text>
        </g>
      })}
    </svg>
    <div className="track-plot-keys">
      {runs.map((r, i) => <button key={runLabel(r)} aria-pressed={focus === i} title={description(i)}
        onClick={() => toggle(i)} style={{ color: lineColor(i, dark) }}>
        {i + 1} · <span className="truncate">{runLabel(r)}</span>
      </button>)}
    </div>
    <div className="track-plot-values" aria-live="polite">{focus !== undefined ? description(focus) : t('Select a run to see exact values.')}</div>
  </div>
}
