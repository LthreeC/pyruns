// A conflict preview is enough for two localized edits. Leave overlapping or
// ambiguous changes to the editor, including insertions between repeated lines.
function changedRange(base: string[], next: string[]) {
  const length = Math.min(base.length, next.length)
  let start = 0
  while (start < length && base[start] === next[start]) start++
  let suffix = 0
  while (suffix < length && base[base.length - 1 - suffix] === next[next.length - 1 - suffix]) suffix++
  if (start + suffix > length) return null
  return { start, end: base.length - suffix, lines: next.slice(start, next.length - suffix) }
}

export function mergeSeparateNoteChanges(original: string, mine: string, saved: string): string | null {
  // Bound transient line-array allocations for large pasted logs.
  if (Math.max(original.length, mine.length, saved.length) > 128_000) return null
  if (mine === original || saved === original || mine === saved) return null
  const base = original.split('\n')
  const local = changedRange(base, mine.split('\n'))
  const remote = changedRange(base, saved.split('\n'))
  if (!local || !remote) return null
  const [first, second] = local.start < remote.start ? [local, remote] : [remote, local]
  if (first.end > second.start || first.start === second.start) return null
  if (first.end === second.start && second.start === second.end) return null
  return [
    ...base.slice(0, first.start), ...first.lines, ...base.slice(first.end, second.start),
    ...second.lines, ...base.slice(second.end),
  ].join('\n')
}
