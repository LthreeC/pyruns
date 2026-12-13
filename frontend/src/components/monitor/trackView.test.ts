import { describe, expect, it } from 'vitest'
import { appendPage, axisValue } from './trackSeries'
import { buildView, type RunData } from './trackView'

function run(series: Record<string, (number | null)[]>, task = 'train'): RunData {
  const traces: RunData['traces'] = new Map()
  appendPage(traces, { series, cursor: 'a', reset: true, more: false })
  return { task, run: 1, traces, cursor: 'a', more: false, live: false, error: '' }
}

const base = { metric: 'loss', title: '' }

describe('Chart transforms', () => {
  it('preserves sparse step alignment, with independent runs and no interpolation', () => {
    const a = run({ step: [0, 2, 4, 6], loss: [6, 4, 2, 0], val_step: [2, 6], val_loss: [5, 3] })
    const b = run({ step: [1, 2, 5, 6, 7], loss: [3, 2, 1, 2, 0] }, 'peer')
    const { lines } = buildView({ ...base, extra: ['val_loss'] }, [a, b])
    expect(lines.map(l => l.label)).toEqual(['train #1', 'peer #1', 'val_loss'])
    expect(lines[2].series.points.map(p => p.x)).toEqual([2, 6])
    const group = buildView({ ...base, mean: true }, [a, b])
    expect(group.lines[0].series.points.map(p => [p.x, p.y, p.sd])).toEqual([[2, 3, 1], [6, 1, 1]])
    expect(buildView({ ...base, mean: true }, [a, run({ step: [3], loss: [1] })]).issues.has('overlap')).toBe(true)
    expect(buildView({ ...base, mean: true }, [a, run({ score: [1] })]).lines).toHaveLength(0)
  })

  it('uses debiased EMA before zoom and leaves original values unchanged', () => {
    const source = run({ step: [1, 3, 8], loss: [3, 9, 0] })
    const { lines } = buildView({ ...base, smoothing: .5 }, [source], { left: 3, right: 8 })
    expect(lines[0].series.points.map(p => p.y)).toEqual([7, 3])
    expect(lines[0].raw!.points.map(p => p.y)).toEqual([9, 0])
    expect(source.traces.get('loss')!.points.map(p => p.y)).toEqual([3, 9, 0])
  })

  it('uses exact values when zooming a compacted curve or averaging multiple runs', () => {
    const step = Array.from({ length: 100000 }, (_, i) => i)
    const a = run({ step, loss: step.map(i => i % 10) })
    const b = run({ step, loss: step.map(i => 10 - i % 10) }, 'second')
    const range = { left: 100, right: 120 }
    expect(a.traces.get('loss')!.points.length).toBeLessThanOrEqual(2048)
    const zoom = buildView(base, [a], range).lines[0].series.points
    expect(zoom.map(p => p.y)).toEqual(step.slice(100, 121).map(i => i % 10))
    const band = buildView({ ...base, mean: true }, [a, b], range).lines[0].series.points
    expect(band.length).toBe(21)
    expect(band.every(p => p.y === 5 && p.sd === Math.abs(p.x % 10 - 5))).toBe(true)
    a.traces.get('loss')!.raw = undefined
    expect(buildView({ ...base, mean: true }, [a, b]).lines).toHaveLength(0)
    expect(buildView({ ...base, smoothing: .5 }, [a]).issues.has('limit')).toBe(true)
  })

  it('rejects incompatible axes and reports non-positive log points', () => {
    const source = run({ step: [0, 1, 2, 3], loss: [5, 1, -1, 2], elapsed: [1, 3, 8, 20], bad: [4, 3, 2, 1] })
    const log = buildView({ ...base, logX: true, logY: true }, [source])
    expect(log.lines[0].series.points.map(p => p.x)).toEqual([1, 3])
    expect(log.lines[0].series.points[1].gap).toBe(true)
    expect(log.issues.has('log')).toBe(true)
    const custom = buildView({ ...base, axis: 'elapsed' }, [source])
    expect(custom.lines[0].series.points.map(p => p.x)).toEqual([1, 3, 8, 20])
    expect(buildView({ ...base, axis: 'bad' }, [source]).issues.has('axis')).toBe(true)
    const samples = buildView({ ...base, axis: null }, [source], { left: 3, right: 4 }).lines[0].series
    expect(samples.points.map(p => axisValue(samples, p))).toEqual([3, 4])
  })

  it('continues from independent cursors, never counts retries twice and resets on replacement', () => {
    const a = run({ step: [1, 2], loss: [8, 4] }), b = run({ step: [1], loss: [6] }, 'b')
    const groupCache = {}, smoothCache = {}
    const mean = () => buildView({ ...base, mean: true }, [a, b], undefined, groupCache).lines[0].series.points
    const ema = () => buildView({ ...base, smoothing: .5 }, [a, b], undefined, smoothCache).lines[1].series.points
    expect(mean().map(p => p.y)).toEqual([7])
    expect(ema().map(p => p.y)).toEqual([6])
    const page = { cursor: 'more', reset: false, more: false, series: { step: [2, 4], loss: [3, 0] } }
    appendPage(b.traces, page)
    expect(mean().map(p => p.y)).toEqual([7, 3.5])
    expect(mean().map(p => p.sd)).toEqual([1, .5])
    expect(ema().map(p => p.y)).toEqual([6, 4, expect.closeTo(12 / 7, 12)])
    appendPage(a.traces, { ...page, series: { step: [3, 4], loss: [1, 2] } })
    expect(mean().map(p => p.y)).toEqual([7, 3.5, 1])
    appendPage(b.traces, { ...page, reset: true, series: { step: [3], loss: [9] } })
    expect(mean().map(p => p.y)).toEqual([5])
    expect(ema().map(p => p.y)).toEqual([9])
  })

  it('rejects ambiguous repeated steps, marks missing data and limits overview zoom to its actual range', () => {
    const a = run({ step: [1, 1, 3, 4], loss: [1, null, 2, 3] })
    const b = run({ step: [1, 2, 3, 4], loss: [2, 3, 4, 5] })
    const group = buildView({ ...base, mean: true }, [a, b])
    expect(group.issues.has('repeated')).toBe(true)
    expect(group.lines).toHaveLength(0)
    expect(buildView(base, [a]).lines[0].series.points[1].gap).toBe(true)
    expect(buildView({ ...base, smoothing: .5 }, [a]).lines[0].series.points[1].gap).toBe(true)
    b.traces.get('loss')!.raw = undefined
    const view = buildView(base, [b], { left: 2, right: 3 })
    expect(view.issues.has('limit')).toBe(true)
    expect(view.lines[0].series.points.map(p => p.x)).toEqual([2, 3])
  })

  it('uses raw samples and common bins for distributions even when run lengths differ', () => {
    const a = run({ loss: [0, .3, 1, null] })
    const b = run({ loss: [1, 1] }, 'peer')
    const cache = {}
    const view = () => buildView({ ...base, histogram: true, mean: true, logX: true, smoothing: .9 }, [a, b], undefined, cache)
    const [first, second] = view().lines.map(line => line.series)
    expect(first.count).toBe(3)
    expect(second.count).toBe(2)
    expect(first.points.map(p => p.x)).toEqual(second.points.map(p => p.x))
    expect(first.points.reduce((n, p) => n + p.y, 0)).toBeCloseTo(100)
    expect(first.points[6].bin?.count).toBe(1)
    expect(second.points.at(-1)?.y).toBe(100)
    const append = (loss: number[]) => appendPage(a.traces, { series: { loss }, cursor: '2', reset: false, more: false })
    append([.5])
    expect(view().lines[0].series.count).toBe(4)
    expect(view().lines[0].series.count).toBe(4)
    append([-1, 2])
    expect(view().lines[0].series.points.reduce((n, p) => n + p.bin!.count, 0)).toBe(6)
    expect(view().lines[1].series.count).toBe(2)
    b.traces.get('loss')!.raw = undefined
    expect(view().issues.has('limit')).toBe(true)
    expect(view().lines).toHaveLength(1)
  })

  it('preserves a constant distribution and counts all samples after compaction', () => {
    const a = run({ loss: Array(10000).fill(-2) })
    const hist = buildView({ ...base, histogram: true }, [a])
    expect(hist.lines[0].series.points).toMatchObject([{ x: -2, y: 100, bin: { count: 10000 } }])
  })
})
