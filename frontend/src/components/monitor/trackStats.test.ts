import { expect, it } from 'vitest'
import { appendPage, appendTimes, MAX_POINTS, type Series, type Timeline } from './trackSeries'
import { buildView, ELAPSED, type RunData } from './trackView'

it('computes exact raw extrema, counts and mean across pages before downsampling', () => {
  const traces = new Map<string, Series>()
  appendPage(traces, { series: { step: [0], loss: [null] }, cursor: '', reset: true, more: true })
  const values = Array.from({ length: 100_000 }, (_, i) => i === 999 ? 300 : i === 10001 ? -100 : 2)
  appendPage(traces, { series: { step: values.map((_, i) => 10 * (i + 1)), loss: values }, cursor: '', reset: false, more: true })
  appendPage(traces, { series: { step: [1000010], loss: [null] }, cursor: '', reset: false, more: false })
  const loss = traces.get('loss')!
  expect(loss.points.length).toBeLessThanOrEqual(MAX_POINTS)
  expect(loss.stats?.valid).toBe(100000)
  expect(loss.count - loss.stats!.valid).toBe(2)
  expect(loss.stats?.min).toMatchObject({ x: 100020, y: -100 })
  expect(loss.stats?.max).toMatchObject({ x: 10000, y: 300 })
  expect(loss.stats?.last).toMatchObject({ x: 1000000, y: 2 })
  expect(loss.stats?.mean).toBeCloseTo(2.00196, 10)
  appendPage(traces, { series: { loss: [2] }, cursor: '', reset: true, more: false })
  expect(traces.get('loss')?.stats?.valid).toBe(1)
})
it('uses each explicit group step even when the global step has the same length', () => {
  const run: RunData = { task: 'groups', run: 1, traces: new Map(), live: false, error: '', cursor: '', more: false }
  appendPage(run.traces, { cursor: '', more: false, reset: true, series: {
    step: [100, 200], 'A/step': [1, 2], 'A/loss': [4, 2], 'B/step': [2, 4], 'B/loss': [8, 4],
  } })
  const { lines, axis, issues } = buildView({ title: '', metric: 'A/loss', extra: ['B/loss'] }, [run])
  expect(issues.size).toBe(0)
  expect(axis).toBe('step')
  expect(lines.map(l => l.series.points.map(p => p.x))).toEqual([[1, 2], [2, 4]])
})


it('projects each run from its own first observation and refuses to approximate missing times', () => {
  const card = { metric: 'loss', title: '', axis: ELAPSED }
  function run(id: number, base: number) {
    const timeline: Timeline = { axes: new Map() }
    const r: RunData = { task: 'task', run: id, traces: new Map(), timeline, live: false, error: '', cursor: '', more: false }
    const page = { series: { step: [1, 2], loss: [0.5, 0.4], valid: [1] }, reset: true, cursor: '', more: false,
      times: { loss: [base, base + 500000], valid: [base + 800000] } }
    appendPage(r.traces, page)
    appendTimes(timeline, page)
    return r
  }
  const a = run(1, 1000000), b = run(2, 8000000)
  expect(buildView(card, [a, b]).lines.map(l => l.series.points.map(p => p.x))).toEqual([[0, 0.5], [0, 0.5]])
  expect(buildView({ ...card, metric: 'valid' }, [a]).lines[0].series.points[0].x).toBe(0.8)
  appendPage(a.traces, { series: { loss: [9] }, reset: false, cursor: '', more: false })
  const result = buildView(card, [a, b])
  expect(result.issues.has('time')).toBe(true)
  expect(result.lines.map(l => l.slot)).toEqual([1])
})
