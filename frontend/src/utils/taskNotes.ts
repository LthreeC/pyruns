import type { Task } from '@/types'

// Only the writer knows where its append-only suffix begins. Handwritten
// text (including a pasted "[Run #1]") must never be guessed from syntax.
export function splitNotes({ notes = '', record_notes_start: offset }: Pick<Task, 'notes' | 'record_notes_start'>) {
  const entire = { manual: notes || '', records: '' }
  if (offset == null || !Number.isInteger(offset) || offset < 0 || !notes || offset >= notes.length) return entire
  // Python counts Unicode code points, JS indexes UTF-16 code units.
  let end = 0
  for (let i = 0; i < offset && end < notes.length; i++) end += notes.codePointAt(end)! > 0xffff ? 2 : 1
  if (!notes.startsWith((end ? '\n\n' : '') + '[Run #', end)) return entire
  return { manual: notes.slice(0, end), records: notes.slice(end ? end + 2 : end) }
}

export function groupRecords(records: string) {
  const groups = new Map<string, string[]>()
  for (const entry of records.split(/\n\n(?=\[Run #\d+\]\n)/)) {
    const header = entry.match(/^\[Run #(\d+)\]\n/)
    const run = header?.[1] ?? ''
    if (!groups.has(run)) groups.set(run, [])
    groups.get(run)!.push(entry.slice(header?.[0].length ?? 0))
  }
  return [...groups].reverse().map(([run, messages]) => ({ run, text: messages.join('\n') }))
}
