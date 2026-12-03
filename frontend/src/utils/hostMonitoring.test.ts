import { describe, expect, it } from 'vitest'
import { historyFields, parseHostRecording, trendPath } from './hostHistory'
import { processRows } from './processTree'

describe('host snapshots', () => {
  const proc = (pid: number, parent_pid: number, created_at: number) =>
    ({ pid, parent_pid, name: 'p' + pid, cpu_percent: pid, rss_bytes: null, created_at })
  it('keeps ancestors, drops recycled parent links and terminates on cycles', () => {
    const list = [proc(40, 30, 5), proc(30, 1, 3), proc(1, 0, 1), proc(7, 40, 2), proc(8, 9, 1), proc(9, 8, 1)]
    expect(processRows(list, 'p40', 'tree').map(r => [r.process.pid, r.depth])).toEqual([[1, 0], [30, 1], [40, 2]])
    expect(processRows(list, 'p7', 'tree')[0].depth).toBe(0)
    expect(new Set(processRows(list, '', 'tree').map(r => r.process.pid)).size).toBe(6)
    expect(processRows(list, '', 'cpu_percent')[0].process.pid).toBe(40)
  })
  it('reads timestamps, preserves zero and unknown GPU values, and leaves sampling gaps', () => {
    const header = ['utc', ...historyFields].join(',')
    const samples = ['00', '01', '09'].map(s => '2026-01-01T00:00:' + s + 'Z,0,50,,,10,20,30,40')
    const rows = parseHostRecording([header, ...samples].join('\r\n'))
    expect(rows[0].cpu_percent).toBe(0)
    expect(rows[0].gpu_percent).toBeUndefined()
    expect(trendPath(rows, 'ram_percent', 2000).match(/M/g)).toHaveLength(2)
    expect(() => parseHostRecording(header + '\ninvalid')).toThrow()
  })
  it('bounds the chart even when a long recording alternates missing readings and spikes', () => {
    const samples = Array.from({ length: 80_000 }, (_, i) => ({
      time: i, gpu_percent: i % 2 ? undefined : i % 10 ? 0 : 100,
    }))
    const path = trendPath(samples, 'gpu_percent', 10)
    expect(path.match(/[ML]/g)!.length).toBeLessThanOrEqual(802)
    expect(path).toContain(',0')
    expect(path).toContain(',56')
  })
})
