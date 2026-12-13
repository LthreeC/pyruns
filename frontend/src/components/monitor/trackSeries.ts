import type { TrackPage } from '@/api'

export interface TrackPoint {
  n: number
  x: number
  y: number
  sd?: number
  gap?: boolean
  bin?: { from: number; to: number; count: number }
}

export interface Series {
  axis: string
  count: number
  points: TrackPoint[]
  raw?: Float64Array[]
  ordered: boolean
  repeated?: boolean
}

export const SERIES_LIMIT = 128
export const MAX_POINTS = 2048
const CHUNK = 4096
// Per open run. Preserve the overview even if a very large run exhausts
// its exact-value cache. Never compute statistics from overview extrema.
const MAX_CHUNKS = 512

export function rawValue(series: Series, i: number) {
  return series.raw![Math.floor(i / CHUNK)][i % CHUNK]
}

// Size buckets by elapsed samples, not by how many times the tail filled.
// Power-of-two widths keep old bucket boundaries aligned when merging.
export function compact(series: Series) {
  const { points } = series
  const bucket = 2 ** Math.ceil(Math.log2(series.count / (MAX_POINTS / 4)))
  const kept = [points[0]]
  let start = 1
  while (start < points.length - 1) {
    let lo = points[start], hi = lo
    let gap = false
    const end = (Math.floor(lo.n / bucket) + 1) * bucket
    while (start < points.length - 1 && points[start].n < end) {
      const p = points[start++]
      if (p.gap) gap = true
      if (p.y - (p.sd ?? 0) < lo.y - (lo.sd ?? 0)) lo = p
      if (p.y + (p.sd ?? 0) > hi.y + (hi.sd ?? 0)) hi = p
    }
    if (hi.n < lo.n) [lo, hi] = [hi, lo]
    if (gap) lo.gap = true
    kept.push(lo)
    if (lo !== hi) kept.push(hi)
  }
  kept.push(points[points.length - 1])
  series.points = kept
}

export function appendPage(traces: Map<string, Series>, page: TrackPage) {
  if (page.reset) traces.clear()
  let chunks = 0
  for (const series of traces.values()) chunks += series.raw?.length ?? 0
  const columns = page.series
  for (const [key, values] of Object.entries(columns)) {
    let series = traces.get(key)
    if (!series && (traces.size >= SERIES_LIMIT || !values.some(Number.isFinite))) continue
    const prefix = key.slice(0, Math.max(key.lastIndexOf('_'), key.lastIndexOf('/'), key.lastIndexOf('.')) + 1)
    const axis = [prefix + 'step', prefix + 'epoch', 'step', 'epoch'].find(name =>
      name !== key && Object.prototype.hasOwnProperty.call(columns, name) && columns[name].length === values.length
    ) ?? ''
    if (!series) {
      series = { axis, count: 0, points: [], raw: [], ordered: true }
      traces.set(key, series)
    }
    if (series.axis !== axis) series.axis = ''
    for (let i = 0; i < values.length; i++) {
      const n = ++series.count
      const y = values[i]
      if (series.raw) {
        if ((n - 1) % CHUNK === 0) {
          if (chunks >= MAX_CHUNKS) {
            chunks -= series.raw.length
            series.raw = undefined
          } else {
            series.raw.push(new Float64Array(CHUNK))
            chunks++
          }
        }
        if (series.raw) series.raw[series.raw.length - 1][(n - 1) % CHUNK] = y ?? NaN
      }
      if (y === null || !Number.isFinite(y) || (series.points.length && y < series.points[series.points.length - 1].y)) {
        series.ordered = false
      }
      if (y === null || !Number.isFinite(y)) continue
      const x = series.axis ? columns[series.axis][i] : null
      const last = series.points[series.points.length - 1]
      if (last && y === last.y) series.repeated = true
      if (x === null || !Number.isFinite(x) || (last && x < last.x)) series.axis = ''
      const point: TrackPoint = { n, x: x ?? n, y }
      if (last && n > last.n + 1) point.gap = true
      series.points.push(point)
      if (series.points.length > MAX_POINTS) compact(series)
    }
  }
  // A page may contain a step without every metric. A previous length
  // match is then no longer an offset into the shared X column.
  for (const series of traces.values()) {
    if (!series.axis) continue
    const axis = traces.get(series.axis)
    if (!axis?.ordered || axis.count !== series.count) series.axis = ''
  }
}

export function metricNames(traces: Map<string, Series>) {
  const all = [...traces.keys()]
  const axes = new Set([...traces.values()].map(series => series.axis))
  const metrics = all.filter(key => key !== 'step' && key !== 'epoch' && !axes.has(key))
  return metrics.length ? metrics : all
}

export function axisValue(series: Series, point: TrackPoint) {
  return series.axis ? point.x : point.n
}

export function nearest(series: Series, x: number) {
  const points = series.points
  let low = 0, high = points.length - 1
  while (low < high) {
    const mid = (low + high) >>> 1
    if (axisValue(series, points[mid]) < x) low = mid + 1
    else high = mid
  }
  if (low > 0 && x - axisValue(series, points[low - 1]) < axisValue(series, points[low]) - x) return low - 1
  return low
}
