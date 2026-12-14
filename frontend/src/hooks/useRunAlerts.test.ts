import { expect, it } from 'vitest'
import { runChanges, quietLog } from './useRunAlerts'

it('distinguishes a new run from repeated notifications and unavailable status', () => {
  const row = (status: string, run = 1, warnings: string[] = []) => ({ task: 'demo', status, run, warnings })
  expect(runChanges(row('queued'), row('running'))).toEqual(['started'])
  expect(runChanges(row('running'), row('completed', 1, ['non-finite']))).toEqual(['completed', 'warning'])
  expect(runChanges(row('completed', 1, ['non-finite']), row('completed', 1, ['non-finite']))).toEqual([])
  expect(runChanges(row('completed'), row('failed', 2))).toEqual(['failed'])
  expect(runChanges(row('running', 2), row('failed', 1))).toEqual([])
  expect(runChanges(row('running'), row('unavailable'))).toEqual([])
})
it('reports quiet output once, then rearms on same-size writes, reruns or rotation', () => {
  const log = { name: 'demo', run_index: 1, identity: 'a', size: 10, modified_at_ms: 100 }
  const a = quietLog(undefined, log, 60_000, 1)
  expect(a.notify).toBe(false)
  const b = quietLog(a.state, log, 60_100, 1)
  expect(b.notify).toBe(true)
  expect(quietLog(b.state, log, 120_000, 1).notify).toBe(false)
  for (const change of [{ modified_at_ms: 500 }, { identity: 'b' }, { run_index: 2 }, { size: 9 }]) {
    const observed = { ...log, ...change }
    const c = quietLog(b.state, observed, 121_000, 1)
    expect(c.notify).toBe(false)
    expect(quietLog(c.state, observed, 181_000, 1).notify).toBe(true)
  }
})
