import { expect, it } from 'vitest'
import type { RunResult } from '@/api'
import { fieldValue, groupResults, matchesField, resultKeys, sortResults } from './runResults'

function row(task: string, record: RunResult['record']): RunResult {
  return { task, record, run: 1, status: 'completed', warnings: [], checkpoints: [] }
}
const rows = [
  row('task1', { method: 'A', set: 'dev', score: 2, name: 'other' }),
  row('task2', { method: 'A', set: 'dev', score: 4 }),
  row('task3', { method: 'A', set: 'test', score: 1 }),
  row('task4', { method: 'A', set: 'dev', score: null }),
  row('task5', { method: 'B', set: 'dev', score: '5' }),
]
it('includes missing runs in group sizes without treating nulls or strings as numbers', () => {
  const group = ['method', 'set']
  const grouped = groupResults(rows, group, ['score'])
  expect(grouped).toHaveLength(3)
  expect(grouped[0].rows).toHaveLength(3)
  expect(grouped[0].stats.get('score')).toEqual({ count: 2, mean: 3, sd: 1 })
  expect(grouped[1].stats.get('score')?.sd).toBe(0)
  expect(grouped[2].stats.has('score')).toBe(false)
  expect(resultKeys(rows).keys).toContain('name')
  expect(sortResults(grouped, { key: 'score', field: true, desc: false }, group).map(item => item.stats.get('score')?.mean))
    .toEqual([1, 3, undefined])
})
it('sorts raw values, holds blanks at the end, and compares explicit numeric thresholds only against numbers', () => {
  const source = rows.slice(0, 4)
  const filtered = source.filter(row => matchesField(row.record.score, '>= 2'))
  expect(filtered).toEqual(rows.slice(0, 2))
  expect(matchesField('5', '> 4')).toBe(false)
  expect(matchesField('Baseline', 'BASE')).toBe(true)
  expect(matchesField(0, '=0')).toBe(true)
  expect(matchesField(0.8, '= 0.80')).toBe(true)
  expect(matchesField(0, '=')).toBe(false)
  expect(fieldValue(row('other', {}), 'constructor')).toBeUndefined()
  expect(fieldValue(row('other', { constructor: 12 }), 'constructor')).toBe(12)
  expect(matchesField(0, '>')).toBe(false)
  const sorted = sortResults(groupResults(source, [], []), { field: true, key: 'score', desc: true }, [])
  expect(sorted.map(item => item.rows[0].record.score)).toEqual([4, 2, 1, null])
})
