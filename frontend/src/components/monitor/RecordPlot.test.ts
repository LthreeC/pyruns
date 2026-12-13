import { expect, it } from 'vitest'
import { numericFields } from './trackView'

it('compares only shared, safe numeric results and centers constant axes', () => {
  const fields = numericFields([
    { key: 'steps', cells: ['2', '2'] },
    { key: 'score', cells: ['-1.5', '0'] },
    { key: 'missing', cells: ['—', '0'] },
    { key: 'string', cells: ['"2"', '2'] },
    { key: 'empty', cells: ['', '1'] },
    { key: 'seed', cells: ['9007199254740993', '9007199254740992'] },
    { key: 'array', cells: ['[1]', '2'] },
  ])
  expect(fields.map(f => f.key)).toEqual(['score', 'steps'])
  expect(fields.map(f => [f.fraction(0), f.fraction(1)])).toEqual([[0, 1], [.5, .5]])
})
