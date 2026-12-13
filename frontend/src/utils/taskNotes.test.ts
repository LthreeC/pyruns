import { expect, it } from 'vitest'
import { groupRecords, splitNotes } from './taskNotes'

it('honors only the SDK boundary, even with emoji or hand-typed run labels', () => {
  const manual = '📝 写在前面\n\n[Run #1]\nmy example'
  const records = '[Run #1]\nhello\nworld\n\n[Run #1]\nagain\n\n[Run #2]\nend'
  const notes = manual + '\n\n' + records
  expect(splitNotes({ notes, record_notes_start: [...manual].length })).toEqual({ manual, records })
  expect(splitNotes({ notes })).toEqual({ manual: notes, records: '' })
  expect(splitNotes({ notes, record_notes_start: 2 })).toEqual({ manual: notes, records: '' })
  expect(splitNotes({ notes: records, record_notes_start: 0 })).toEqual({ manual: '', records })
  expect(groupRecords(records)).toEqual([{ run: '2', text: 'end' }, { run: '1', text: 'hello\nworld\nagain' }])
})
