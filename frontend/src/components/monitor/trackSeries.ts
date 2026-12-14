import type { TrackPage } from '@/api'

export interface TrackPoint {
  n: number
  x: number
  y: number
  rawY?: number
  sd?: number
  gap?: boolean
  bin?: { from: number; to: number; count: number }
}

export interface Series {
  title?: string
  stats?: { min: TrackPoint; max: TrackPoint; last: TrackPoint; valid: number; mean: number }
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
// A metric can start with a whole page of nulls. Keep only its offset
// until the first numeric value, without filling the legend with text fields.
const leadingNulls = new WeakMap<Map<string, Series>, Map<string, number>>()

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

function matchingAxis(columns: TrackPage['series'], key: string, length: number) {
  // Try the closest scope first, e.g. val/accuracy/top1 → val/step → step.
  for (let i = key.length - 1; i >= -1; i--) {
    if (i >= 0 && !'_./'.includes(key[i])) continue
    const prefix = key.slice(0, i + 1)
    for (const name of [prefix + 'step', prefix + 'epoch']) {
      if (name !== key && Object.prototype.hasOwnProperty.call(columns, name) && columns[name].length === length) return name
    }
  }
  return ''
}

export function appendPage(traces: Map<string, Series>, page: TrackPage) {
  if (page.reset) {
    traces.clear()
    leadingNulls.delete(traces)
  }
  let chunks = 0
  for (const series of traces.values()) chunks += series.raw?.length ?? 0
  const columns = page.series
  for (const [key, values] of Object.entries(columns)) {
    let series = traces.get(key)
    if (!series && traces.size >= SERIES_LIMIT) continue
    const axis = matchingAxis(columns, key, values.length)
    if (!series) {
      const skipped = leadingNulls.get(traces)
      const count = skipped?.get(key) ?? 0
      if (!values.some(Number.isFinite)) {
        const offsets = skipped ?? new Map<string, number>()
        if (!skipped) leadingNulls.set(traces, offsets)
        if (count || offsets.size < SERIES_LIMIT) offsets.set(key, count + values.length)
        continue
      }
      skipped?.delete(key)
      const required = Math.ceil(count / CHUNK)
      const raw = chunks + required <= MAX_CHUNKS
        ? Array.from({ length: required }, () => new Float64Array(CHUNK).fill(NaN)) : undefined
      chunks += raw?.length ?? 0
      series = { axis, count, points: [], raw, ordered: !count }
      traces.set(key, series)
    }
    const title = page.titles?.[key]
    if (typeof title === 'string' && title.trim()) series.title = title.slice(0, 80)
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
      // Compute before reducing drawing points. Keep exact extrema even after cache eviction.
      const stats = series.stats
      if (stats) {
        stats.valid++
        const delta = y - stats.mean
        stats.mean = Number.isFinite(delta) ? stats.mean + delta / stats.valid :
          stats.mean * ((stats.valid - 1) / stats.valid) + y / stats.valid
        stats.last = point
        if (y < stats.min.y) stats.min = point
        if (y > stats.max.y) stats.max = point
      } else series.stats = { min: point, max: point, last: point, mean: y, valid: 1 }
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

// Timelines are loaded on demand, with their own bounded cache. A batch
// import has no observation time, so never derive one from its arrival.
export interface Timeline { origin?: number; axes: Map<string, Series> }

export function appendTimes(timeline: Timeline, page: TrackPage) {
  if (page.reset) timeline.origin = undefined
  if (timeline.origin === undefined) {
    let first = Infinity
    for (const times of Object.values(page.times ?? {})) {
      for (const t of times) if (t !== null && t < first) first = t
    }
    if (Number.isFinite(first)) timeline.origin = first
  }
  const origin = timeline.origin
  const series: TrackPage['series'] = Object.create(null)
  for (const [key, times] of Object.entries(page.times ?? {})) {
    series[key] = times.map(t => t === null || origin === undefined ? null : (t - origin) / 1e6)
  }
  appendPage(timeline.axes, { ...page, series })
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
