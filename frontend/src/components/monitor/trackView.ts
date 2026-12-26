import { axisValue, compact, MAX_POINTS, nearest, rawValue, type Series, type TrackPoint } from './trackSeries'

export interface Field {
  key: string
  cells: string[]
}

export function numericFields(rows: Field[]) {
  return rows.flatMap(({ key, cells }) => {
    // Never silently convert a missing result, a quoted number or an unsafe seed to a coordinate.
    const values = cells.map(Number)
    if (!values.every((v, i) => cells[i].trim() && Number.isFinite(v) &&
      (!Number.isInteger(v) || Number.isSafeInteger(v)))) return []
    const min = Math.min(...values), max = Math.max(...values)
    return [{ key, values, min, max, fraction: (i: number) => min === max ? .5 : (values[i] - min) / (max - min) }]
  }).sort((a, b) => Number(a.max === a.min) - Number(b.max === b.min))
}

export interface Card {
  metric: string
  title: string
  extra?: string[]
  comparisons?: Record<string, string>
  smoothing?: number
  axis?: string | null // undefined = inferred, null = sample number
  logX?: boolean
  logY?: boolean
  mean?: boolean
  histogram?: boolean
}

export interface RunRef { task: string; run: number }
export interface RunData extends RunRef {
  traces: Map<string, Series>
  warnings?: string[]
  timeline?: import('./trackSeries').Timeline
  error: string
  more: boolean
  live: boolean
  cursor: string
}
export interface Zoom { left: number; right: number; bottom?: number; top?: number }
export interface Curve {
  label: string
  series: Series
  raw?: Series
  mean?: boolean
  samples?: Input
  slot: number
}

export const ELAPSED = '\0elapsed'
export type PlotIssue = 'axis' | 'time' | 'missing' | 'log' | 'limit' | 'overlap' | 'repeated' | 'range'
export const MAX_LINES = 6
export const runLabel = (ref: RunRef) => ref.task + ' #' + ref.run

export function comparisonMetric(card: Card, run: RunRef) {
  return card.comparisons?.[runLabel(run)] || card.metric
}

export function comparisonLabel(card: Card, run: RunRef) {
  const metric = comparisonMetric(card, run)
  return metric === card.metric ? runLabel(run) : runLabel(run) + ' · ' + metric
}

export function readCards(key: string): Card[] | null {
  try {
    const list = JSON.parse(localStorage.getItem(key) ?? 'null')
    if (!Array.isArray(list)) return null
    return list.slice(0, 12).map(card => {
      if (typeof card?.metric !== 'string' || typeof card.title !== 'string') throw Error()
      return {
        metric: card.metric, title: card.title,
        extra: Array.isArray(card.extra) ? [...new Set<string>(card.extra.filter((v: unknown) =>
          typeof v === 'string' && v !== card.metric))].slice(0, MAX_LINES - 1) : [],
        smoothing: Number.isFinite(card.smoothing) ? Math.max(0, Math.min(.99, card.smoothing)) : 0,
        axis: card.axis === null || typeof card.axis === 'string' ? card.axis : undefined,
        histogram: card.histogram === true, logX: card.logX === true, logY: card.logY === true, mean: card.mean === true,
      }
    })
  } catch { return null }
}

interface Input { data: Series; axis?: Series; name: string; label: string; slot: number }
function lowerBound(xs: Series | undefined, count: number, value: number) {
  let lo = 0, hi = count
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if ((xs ? rawValue(xs, mid) : mid + 1) < value) lo = mid + 1
    else hi = mid
  }
  return lo
}

// A drawing bucket can span hundreds of steps. Look up the original sample
// without scanning history or rebuilding the plot on every pointer move.
export function pointAt(line: Curve, x: number, direction = 0): TrackPoint {
  const { series, samples } = line
  const { points } = series
  const pos = nearest(series, x)
  const fallback = points[Math.max(0, Math.min(points.length - 1, pos + direction))]
  // New pages can evict the raw cache between paints.
  if (!samples?.data.raw || (samples.axis && (!samples.axis.raw ||
      !samples.axis.ordered || samples.axis.count !== samples.data.count))) return fallback
  const { data, axis } = samples
  const at = (i: number) => axis ? rawValue(axis, i) : i + 1
  let i = Math.min(data.count - 1, lowerBound(axis, data.count, x))
  if (i && x - at(i - 1) < at(i) - x) i--
  i += direction
  if (i < 0 || i >= data.count) return fallback
  const step = at(i), y = rawValue(data, i)
  if (!Number.isFinite(y) || step < axisValue(series, points[0]) ||
      step > axisValue(series, points[points.length - 1])) return fallback
  return { x: step, y, n: i + 1 }
}

function emptySeries(axis: string): Series {
  return { axis: axis || 'Sample', points: [], count: 0, ordered: false }
}

function push(series: Series, x: number, y: number, sd?: number, gap = false, rawY?: number) {
  const point: TrackPoint = { n: ++series.count, x, y }
  if (sd !== undefined) point.sd = sd
  if (rawY !== undefined) point.rawY = rawY
  if (gap) point.gap = true
  series.points.push(point)
  if (series.points.length > MAX_POINTS) compact(series)
}

function kind(axis: string) {
  return axis.match(/(?:^|[./_])(step|epoch)$/)?.[1] ?? axis
}

// A chart owns this state only while its settings and viewport stay the same.
// A reset page replaces the source Series, invalidating its derived points.
interface ViewCache {
  bins?: WeakMap<Series, { start: number; width: number; counts: number[]; next: number; total: number }>
  mean?: { inputs: Input[]; positions: number[]; series: Series; gap: boolean }
  projections?: Map<number, {
    data: Series; axis?: Series; series: Series; raw?: Series
    next: number; mass: number; value: number; gap: boolean
  }>
}

// Align runs on actual X values. A missing seed never silently changes the
// denominator, and the lines displayed in the overview are never averaged.
function aggregate(inputs: Input[], cache: ViewCache, zoom?: Zoom) {
  const previous = cache.mean?.inputs
  if (!cache.mean || !previous || inputs.length !== previous.length ||
      inputs.some((s, i) => s.data !== previous[i].data || s.axis !== previous[i].axis)) {
    cache.mean = {
      inputs, series: emptySeries(inputs[0].name), gap: false,
      positions: inputs.map(input => lowerBound(input.axis, input.data.count, zoom?.left ?? -Infinity)),
    }
  }
  const { series, positions } = cache.mean
  const xAt = (k: number) => inputs[k].axis ? rawValue(inputs[k].axis!, positions[k]) : positions[k] + 1
  const end = zoom?.right ?? Infinity
  outer: while (positions[0] < inputs[0].data.count) {
    const x = xAt(0)
    if (x > end) break
    let mean = 0, squares = 0
    for (let k = 0; k < inputs.length; k++) {
      const { data } = inputs[k]
      while (positions[k] < data.count && xAt(k) < x) positions[k]++
      if (positions[k] === data.count) break outer
      if (xAt(k) !== x) { positions[0]++; continue outer }
      const y = rawValue(data, positions[k])
      if (!Number.isFinite(y)) { cache.mean.gap = true; positions[0]++; continue outer }
      const delta = y - mean
      mean += delta / (k + 1)
      squares += delta * (y - mean)
    }
    push(series, x, mean, Math.sqrt(Math.max(0, squares / inputs.length)), cache.mean.gap)
    cache.mean.gap = false
    for (let k = 0; k < inputs.length; k++) positions[k]++
  }
  return series
}

function project(input: Input, weight: number, cache: ViewCache, zoom?: Zoom): Curve | undefined {
  const { data, axis: xs, name, slot, label } = input
  if (!weight && !zoom && (name === data.axis || !name)) {
    return { series: name === data.axis ? data : { ...data, axis: '' }, label, slot }
  }
  if (!data.raw || (xs && !xs.raw)) {
    const points = zoom ? data.points.filter(p => axisValue(data, p) >= zoom.left && axisValue(data, p) <= zoom.right) : data.points
    return points.length ? { series: { ...data, points, count: points.length }, label, slot } : undefined
  }
  const projections = cache.projections ??= new Map()
  let state = projections.get(slot)
  if (!state || state.data !== data || state.axis !== xs) {
    state = {
      data, axis: xs, series: emptySeries(name),
      raw: weight ? (!zoom && name === data.axis ? data : emptySeries(name)) : undefined,
      next: zoom && !weight ? lowerBound(xs, data.count, zoom.left) : 0,
      value: 0, mass: 0, gap: false,
    }
    projections.set(slot, state)
  }
  const { series, raw } = state
  let { value, mass, gap, next } = state
  for (; next < data.count; next++) {
    const x = xs ? rawValue(xs, next) : next + 1
    if (zoom && x > zoom.right) break
    const y = rawValue(data, next)
    if (!Number.isFinite(y)) { gap = true; continue }
    // Debiased EMA over the original samples, including the pre-zoom history.
    if (weight) {
      mass = mass * weight + 1
      value += (y - value) / mass
    }
    if (zoom && x < zoom.left) continue
    if (raw && raw !== data) push(raw, x, y, undefined, gap)
    push(series, x, weight ? value : y, undefined, gap, weight ? y : undefined)
    gap = false
  }
  Object.assign(state, { value, mass, gap, next })
  return series.points.length ? { series, label, raw, slot } : undefined
}

// Equal-width bins across runs. Reuse the counts for new observations while
// the bin edges are unchanged. The overview cannot supply frequencies.
function distribution(card: Card, runs: RunData[], cache: ViewCache) {
  const { metric } = card
  const issues = new Set<PlotIssue>()
  const lines: Curve[] = []
  const bins = cache.bins ??= new WeakMap()
  let low = Infinity, high = -Infinity
  runs.forEach((run, slot) => {
    const series = run.traces.get(comparisonMetric(card, run))
    if (!series?.points.length) { issues.add('missing'); return }
    if (!series.raw) { issues.add('limit'); return }
    for (const p of series.points) {
      low = Math.min(low, p.y)
      high = Math.max(high, p.y)
    }
    lines.push({ series, label: runs.length > 1 ? comparisonLabel(card, run) : metric, slot })
  })
  if (lines.length) {
    const stride = (high - low) / 20
    const unit = 10 ** Math.floor(Math.log10(stride))
    const width = low === high ? Math.abs(low) * .1 || 1 :
      ([1, 2, 2.5, 5, 10].find(n => n * unit >= stride) ?? 10) * unit
    const start = low === high ? low - width / 2 : Math.floor(low / width) * width
    const length = Math.max(1, Math.ceil((high - start) / width - 1e-10))
    if (!Number.isFinite(start) || !Number.isFinite(width) || !Number.isFinite(length) || length > 24) {
      issues.add('range')
      lines.length = 0
    }
    for (const line of lines) {
      const data = line.series
      let state = bins.get(data)
      if (!state || state.start !== start || state.width !== width || state.counts.length !== length) {
        state = { start, width, counts: Array(length).fill(0), next: 0, total: 0 }
        bins.set(data, state)
      }
      for (; state.next < data.count; state.next++) {
        const value = rawValue(data, state.next)
        if (!Number.isFinite(value)) continue
        const position = (value - start) / width
        // Decimal boundaries such as 0.3 / 0.1 can fall one ULP below the edge.
        const index = Math.floor(position + Number.EPSILON * Math.max(1, Math.abs(position)) * 2)
        state.counts[Math.max(0, Math.min(index, length - 1))]++
        state.total++
      }
      const { total, counts } = state
      line.series = { axis: metric, ordered: false, count: total, points: counts.map((count, i) => ({
        x: start + width * (i + .5), y: 100 * count / total, n: i + 1,
        bin: { from: start + width * i, to: start + width * (i + 1), count },
      })) }
    }
  }
  return { lines, issues, axis: metric, aggregating: false }
}

export function buildView(card: Card, runs: RunData[], zoom?: Zoom, cache: ViewCache = {}) {
  const issues = new Set<PlotIssue>()
  const lines: Curve[] = []
  if (card.histogram) return distribution(card, runs, cache)
  const sources: Input[] = []
  const aggregating = Boolean(card.mean && runs.length > 1)
  const extras = aggregating ? [] : card.extra ?? []
  function add(run: RunData, metric: string, slot: number, label: string) {
    const data = run.traces.get(metric)
    if (!data?.points.length || (aggregating && run.error)) { issues.add('missing'); return }
    const name = card.axis === undefined ? data.axis : card.axis || ''
    const axis = name === ELAPSED ? run.timeline?.axes.get(metric) : name ? run.traces.get(name) : undefined
    if (name && (!axis || axis.count !== data.count || !axis.ordered)) {
      issues.add(name === ELAPSED ? 'time' : 'axis')
      return
    }
    if (aggregating && axis?.repeated) { issues.add('repeated'); return }
    const exact = data.raw && (!axis || axis.raw)
    if (!exact) {
      issues.add('limit')
      if (aggregating || (card.axis !== undefined && name !== data.axis) || card.smoothing) return
    }
    sources.push({ data, axis, name, slot, label })
  }
  runs.forEach((run, i) => add(run, comparisonMetric(card, run), i,
    runs.length > 1 ? comparisonLabel(card, run) : card.metric))
  extras.forEach((key, i) => add(runs[0], key, runs.length + i, key))
  const axis = sources[0]?.name ?? ''
  if (sources.some(s => kind(s.name) !== kind(axis))) issues.add('axis')
  if (aggregating) {
    if (!issues.size && sources.length === runs.length) {
      const series = aggregate(sources, cache, zoom)
      if (series.points.length) lines.push({ series, label: 'μ ± σ', mean: true, slot: 0 })
      else issues.add('overlap')
    }
  } else {
    for (const input of sources) {
      if (kind(input.name) !== kind(axis)) continue
      const line = project(input, card.smoothing ?? 0, cache, zoom)
      if (!line) continue
      if (!card.smoothing && !card.logY && input.data.count > MAX_POINTS) line.samples = input
      lines.push(line)
    }
  }
  const valid = (p: TrackPoint, s: Series) =>
    (!card.logX || axisValue(s, p) > 0) && (!card.logY || p.y > 0)
  const filtered = lines.flatMap(line => {
    if (!card.logX && !card.logY) return [line]
    const keep = (s: Series) => {
      const points: TrackPoint[] = []
      let gap = false
      for (const p of s.points) {
        if (!valid(p, s)) { gap = true; continue }
        points.push(gap ? { ...p, gap: true } : p)
        gap = false
      }
      if (points.length !== s.points.length || (card.logY && points.some(p => p.sd && p.y <= p.sd))) issues.add('log')
      return { ...s, points }
    }
    const series = keep(line.series)
    return series.points.length ? [{ ...line, series, raw: line.raw && keep(line.raw) }] : []
  })
  return { lines: filtered, axis: kind(axis), issues, aggregating }
}
