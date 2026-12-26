import { expect, it } from 'vitest'
import type { RunResult } from '@/api'
import { fieldValue, filterResults, groupResults, matchesField, resultKeys, resultsCsv, sortResults } from './runResults'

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
it('combines criteria, keeps data types distinct and exports the visible fields in order', () => {
  const matched = filterResults(rows, 'completed', [
    { field: 'set', query: '=dev' }, { field: 'score', query: '>= 2' }, { field: '', query: 'TASK' },
  ])
  expect(matched).toEqual(rows.slice(0, 2))
  const view = sortResults(groupResults(matched, [], []), { key: 'score', field: true, desc: true }, [])
  expect(resultsCsv(view, [], ['score'])).toBe(
    'task,run,status,start_time,duration_seconds,record.score\r\ntask2,1,completed,,,4\r\ntask1,1,completed,,,2\r\n')
  const groups = groupResults(rows, ['set'], ['score'])
  expect(resultsCsv(groups, ['set'], ['score'])).toBe(
    'runs,group.set,mean.score,sd.score,n.score\r\n4,dev,3,1,2\r\n1,test,1,0,1\r\n')
  expect(groupResults([undefined, null, '—', '1', 1].map((v, i) => row(String(i), { v })), ['v'], [])).toHaveLength(5)
})
it('protects spreadsheet formulas, quotes and newlines without changing numeric negatives', () => {
  const items = groupResults([row('=1+2', { name: '  @test', score: -3, note: 'a,\n"b"', task: 'other' })], [], [])
  const text = resultsCsv(items, [], ['name', 'score', 'note', 'task'])
  expect(text).toContain('record.name,record.score,record.note,record.task\r\n')
  expect(text).toContain("'=1+2,1,completed,,,'  @test,-3,\"a,\n\"\"b\"\"\",other\r\n")
})
it('avoids overflow in population statistics and breaks equal values by task then run', () => {
  const big = Number.MAX_VALUE
  const data = [row('a', { score: big }), row('b', { score: -big })]
  expect(groupResults(data, ['method'], ['score'])[0].stats.get('score')).toEqual({ count: 2, mean: 0, sd: big })
  const ties = [row('t2', {}), row('t10', {}), { ...row('t2', {}), run: 2 }]
  expect(sortResults(groupResults(ties, [], []), { key: 'start_time', desc: true }, []).map(x => x.id))
    .toEqual(['t10@1', 't2@2', 't2@1'])
})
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
