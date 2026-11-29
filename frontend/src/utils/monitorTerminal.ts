// Cancel a partial escape sequence before resetting the terminal in write order.
const TERMINAL_RESET = '\x18\x1bc'
export const TERMINAL_WRITE_CHARS = 32 * 1024
const MAX_PROGRESS_COLUMNS = 500
// U+FFFD can occur at the byte boundary of a tail. Like the block glyphs it
// occupies one cell in xterm's default width table.
const NON_PROGRESS_CHARACTER = /[^\r\x1b\x20-\x7e\u2580-\u259f\ufffd]/
const UNSUPPORTED_CONTROLS = /[\x00-\x06\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f]|\x1b(?!\[(?:[0-9:;]*m|[02]?K))/
const ROW_CONTROLS = /\x1b\[(?:[0-9:;]*m|[02]?K)/g

/**
 * Retain the visible state of CR redraws in a history preview.
 * A frame may wrap at the Monitor's width even though it fit on the original
 * terminal. Show the latest redraw once instead of retaining those extra wraps.
 */
export function compactTerminalHistory(text: string, columns = 80) {
  if (!/\r[^\n]/.test(text)) return text
  // Cursor movement, escape strings and mode changes can affect other rows.
  // A tab or a bell stays on its original row.
  if (UNSUPPORTED_CONTROLS.test(text)) return text

  return text.split('\n').map(line => {
    const lastReturn = line.lastIndexOf('\r')
    if (lastReturn <= 0 || line.indexOf('\r') === lastReturn) return line
    const decorated = line.includes('\x1b')
    if (NON_PROGRESS_CHARACTER.test(line)) return line

    const keep: string[] = []
    let covered = -1
    let widestBeforeLast = 0
    let narrowestRedraw = Infinity
    let needsStyle = true
    let nextStyle = ''
    let erased = false
    // Walk backwards. A shorter redraw can still be the last writer of some
    // cells, even if an earlier banner was wider than every subsequent frame.
    for (let end = line.length;;) {
      const separator = end > 0 ? line.lastIndexOf('\r', end - 1) : -1
      const start = separator + 1
      const frame = decorated ? line.slice(start, end) : ''
      const controls = decorated ? frame.match(ROW_CONTROLS) : null
      let width = end - start
      let clearsRow = false
      if (controls) {
        for (const control of controls) {
          width -= control.length
          if (control.endsWith('K')) clearsRow = true
        }
        erased ||= clearsRow
      }
      if (width > MAX_PROGRESS_COLUMNS || (clearsRow && width > columns)) return line
      if (end < line.length) {
        widestBeforeLast = Math.max(widestBeforeLast, width)
        if (separator >= 0) narrowestRedraw = Math.min(narrowestRedraw, width)
      }
      // A frame starts at column zero. Printing its prefix and then erasing
      // to the right (or erasing the entire line) covers the whole row.
      const coverage = clearsRow ? Infinity : width
      if (coverage > covered) {
        keep.push(decorated ? frame : line.slice(start, end))
        covered = coverage
        needsStyle = !frame.startsWith('\x1b[0m') && !frame.startsWith('\x1b[m')
        nextStyle = ''
      } else if (needsStyle && controls) {
        const styles = controls.filter(control => control.endsWith('m'))
        if (styles.length) {
          // SGR sets attributes. Replay those still needed by the next kept
          // frame, leaving xterm to interpret colors, styles and inheritance.
          const reset = Math.max(styles.lastIndexOf('\x1b[m'), styles.lastIndexOf('\x1b[0m'))
          const effect = (reset < 0 ? styles : styles.slice(reset)).join('')
          if (effect !== nextStyle) keep.push(effect)
          nextStyle = effect
          needsStyle = reset < 0
        }
      }
      if (separator < 0) break
      end = separator
    }
    // Variable-width wrapped frames can leave earlier screen rows visible.
    // EL also operates on a physical screen row, so keep its wrapped history.
    if (widestBeforeLast > columns && (erased || narrowestRedraw !== widestBeforeLast)) return line
    return keep.reverse().join('\r')
  }).join('\n')
}

export function createTerminalLogWriter(write: (text: string, done: () => void) => void,
  onBulkReplay?: (replaying: boolean) => void) {
  const queue: { text: string; offset: number; history: boolean }[] = []
  const idleCallbacks = new Set<() => void>()
  let queuedChars = 0
  let writing = false
  let disposed = false
  let lastWriteWasReset = false
  let replaying = false

  function drain() {
    if (writing || disposed) return
    const next = queue[0]
    if (replaying !== Boolean(next?.history)) {
      replaying = Boolean(next?.history)
      onBulkReplay?.(replaying)
    }
    if (!next) {
      for (const callback of idleCallbacks) {
        idleCallbacks.delete(callback)
        callback()
      }
      return
    }
    const chunk = next.text.slice(next.offset, next.offset + TERMINAL_WRITE_CHARS)
    next.offset += chunk.length
    queuedChars -= chunk.length
    if (next.offset === next.text.length) queue.shift()
    writing = true
    lastWriteWasReset = chunk === TERMINAL_RESET
    write(chunk, () => {
      writing = false
      drain()
    })
  }

  function enqueue(text: string, history: boolean) {
    if (!text || disposed) return
    queue.push({ text, offset: 0, history })
    queuedChars += text.length
    drain()
  }

  return {
    get queuedChars() { return queuedChars },
    get busy() { return writing || queue.length > 0 },
    append(text: string) { enqueue(text, false) },
    replace(text: string) {
      // One chunk may already be in xterm. Nothing else from the old log should
      // remain ahead of the replacement, even after expanding large histories.
      queue.length = 0
      queuedChars = 0
      idleCallbacks.clear()
      enqueue(lastWriteWasReset ? text : TERMINAL_RESET + text, text.length > TERMINAL_WRITE_CHARS)
    },
    whenIdle(callback: () => void) {
      idleCallbacks.add(callback)
      drain()
      return () => { idleCallbacks.delete(callback) }
    },
    dispose() {
      disposed = true
      queue.length = 0
      queuedChars = 0
      idleCallbacks.clear()
    },
  }
}
