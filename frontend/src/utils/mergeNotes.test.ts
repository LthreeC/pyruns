import { describe, expect, it } from 'vitest'
import { mergeSeparateNoteChanges as merge } from './mergeNotes'

describe('merging independent note edits', () => {
  it.each([
    ['开头\n中间\n末尾\n', '新开头\n中间\n末尾\n', '开头\n中间\n新末尾\n', '新开头\n中间\n新末尾\n'],
    ['a\nb', 'A\nb', 'a\nB', 'A\nB'],
    ['a\n\nb\nc', '\nb\nc', 'a\n\nb\nc\nd', '\nb\nc\nd'],
  ])('preserves both edits and line endings', (base, mine, saved, expected) => {
    expect(merge(base, mine, saved)).toBe(expected)
    expect(merge(base, saved, mine)).toBe(expected)
  })

  it.each([
    ['a', 'mine', 'saved'],
    ['a\nb', 'a\nx\nb', 'a\ny\nb'],
    ['a\na', 'a', 'X\na'],
    ['a\nb', 'x\nb', 'a\nx\nb'],
    ['a\nb\nc', 'A\nb\nC', 'a\nB\nc'],
    ['a', 'mine', 'a'],
    ['a', 'same', 'same'],
    ['x'.repeat(128001), 'first', 'second'],
  ])('leaves ambiguous or large edits for review', (base, mine, saved) => {
    expect(merge(base, mine, saved)).toBeNull()
    expect(merge(base, saved, mine)).toBeNull()
  })
})
