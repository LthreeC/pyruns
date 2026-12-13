import { describe, expect, it } from 'vitest'
import { appendPage, axisValue, metricNames, nearest, rawValue, SERIES_LIMIT, type Series } from './trackSeries'
import type { TrackPage } from '@/api'

const page = (series: TrackPage['series'], reset = false) => ({ series, reset, cursor: '', more: false })

describe('Monitor metric plots', () => {
  it('pairs sparse validation with its own steps and falls back to sample numbers without matching axes', () => {
    const traces = new Map<string, Series>()
    appendPage(traces, page({
      step: [10, 20, 30], loss: [0.5, 0.4, 0.3], val_step: [20, 30], val_loss: [0.45, 0.39],
      sparse: [9], bad: [null, null], time_per_step: [6, 7, 8],
    }))
    expect(metricNames(traces)).toEqual(['loss', 'val_loss', 'sparse', 'time_per_step'])
    expect(traces.get('val_loss')?.axis).toBe('val_step')
    expect(traces.get('sparse')?.axis).toBe('')
    const loss = traces.get('loss')!
    expect(nearest(loss, 19)).toBe(1)
    appendPage(traces, page({ step: [2], loss: [0.2] }))
    expect(loss.axis).toBe('')
    expect(axisValue(loss, loss.points[0])).toBe(1)
    appendPage(traces, page({ new_run: [1] }, true))
    expect(metricNames(traces)).toEqual(['new_run'])
  })

  it('keeps the original X values across leading empty pages and nested metric names', () => {
    const traces = new Map<string, Series>()
    appendPage(traces, page({ step: [10, 20], val_step: [3, 6], val_best_loss: [null, null] }))
    expect(metricNames(traces)).not.toContain('val_best_loss')
    appendPage(traces, page({ step: [30], val_step: [9], val_best_loss: [0.25] }))
    const loss = traces.get('val_best_loss')!
    expect(loss.axis).toBe('val_step')
    expect(loss.points).toEqual([{ n: 3, x: 9, y: .25 }])
    expect(rawValue(loss, 0)).toBeNaN()
    expect(rawValue(loss, 2)).toBe(.25)
    appendPage(traces, page({ 'val/accuracy/top1': [null] }))
    appendPage(traces, page({ 'val/step': [5], 'val/accuracy/top1': [.9] }, true))
    expect(traces.get('val/accuracy/top1')?.axis).toBe('val/step')
    expect(traces.get('val/accuracy/top1')?.count).toBe(1)
  })

  it('falls back to sample numbers when later pages advance only one metric', () => {
    const traces = new Map<string, Series>()
    appendPage(traces, page({ step: [2, 4], score: [.1, .2], loss: [.5, .4] }))
    appendPage(traces, page({ step: [6], loss: [.3] }))
    expect(traces.get('score')?.axis).toBe('')
    expect(traces.get('loss')?.axis).toBe('step')
    appendPage(traces, page({ step: [8], score: [.4], loss: [.2] }))
    expect(traces.get('score')?.axis).toBe('')
    expect(traces.get('loss')?.axis).toBe('step')
  })

  it('keeps the endpoints, narrow peaks and troughs across a million streamed samples', () => {
    const traces = new Map<string, Series>()
    for (let offset = 0; offset < 1_000_000; offset += 4000) {
      const step = Array.from({ length: 4000 }, (_, i) => offset + i)
      const loss = step.map(i => i === 93 ? 80 : i === 94 ? -70 : i % 5)
      appendPage(traces, page({ step, loss }))
      expect(traces.get('loss')!.points.length).toBeLessThanOrEqual(2048)
    }
    const series = traces.get('loss')!
    expect(series.count).toBe(1_000_000)
    expect(series.points[0].x).toBe(0)
    expect(series.points[series.points.length - 1].x).toBe(999_999)
    expect(series.points[nearest(series, 93)].y).toBe(80)
    expect(series.points[nearest(series, 94)].y).toBe(-70)
    expect(series.points.every((p, i, points) => !i || p.x > points[i - 1].x)).toBe(true)
    // Repeatedly compacting old data must not turn earlier windows into a
    // straight line connecting two outliers and the end of the run.
    for (let i = 0; i < 10; i++) {
      const window = series.points.filter(p => Math.floor(p.x / 100_000) === i)
      expect(window.length).toBeGreaterThan(40)
      expect(window.some(p => p.y === 0)).toBe(true)
      expect(window.some(p => p.y === 4)).toBe(true)
    }
  })

  it('keeps arbitrary metric names as data and limits series in memory', () => {
    const traces = new Map<string, Series>()
    appendPage(traces, page(JSON.parse('{"__proto__":[1],"constructor":[2],"empty":[null]}')))
    expect(metricNames(traces)).toEqual(['__proto__', 'constructor'])
    appendPage(traces, page(Object.fromEntries(Array.from({ length: 500 }, (_, i) => ['field' + i, [i]]))))
    expect(traces.size).toBe(SERIES_LIMIT)
  })
})
