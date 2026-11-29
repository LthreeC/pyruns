import { describe, expect, it, vi } from 'vitest'
import { Terminal } from '@xterm/xterm'
import { compactTerminalHistory, createTerminalLogWriter } from './monitorTerminal'

async function terminalState(text: string, columns: number) {
  const term = new Terminal({ cols: columns, rows: 4, convertEol: true, allowProposedApi: true })
  try {
    await new Promise<void>(done => term.write(text, done))
    const buffer = term.buffer.active
    const lines = Array.from({ length: buffer.length }, (_, y) => {
      const line = buffer.getLine(y)!
      return [line.isWrapped, Array.from({ length: columns }, (_, x) => {
        const cell = line.getCell(x)!
        return [cell.getChars(), cell.getWidth(), cell.getFgColorMode(), cell.getFgColor(),
          cell.getBgColorMode(), cell.getBgColor(), cell.isBold(), cell.isUnderline(), cell.isInverse()]
      })]
    })
    return [lines, buffer.cursorX, buffer.cursorY, buffer.baseY]
  } finally {
    term.dispose()
  }
}

describe('compactTerminalHistory', () => {
  it('folds fixed-width progress redraws while preserving lines and colors', () => {
    const header = '\x1b[32mStart\x1b[0m\r\n'
    const progress = '\r[█  ] 25%\r[██ ] 50%\r[███] 99%'
    const footer = '\r\nFinished\n'
    expect(compactTerminalHistory(header + progress + footer)).toBe(header + '[███] 99%' + footer)
  })

  it('folds progress on either side of tabulated, colored output in a byte-limited tail', () => {
    const frames = '\r' + 'old'.padEnd(159, '█')
    const lastFrame = 'latest'.padEnd(159, '█')
    const table = '\r\nKey\t\x1b[1mStatus\x1b[0m\r\nweights\tloaded\r\n'
    const progress = frames.repeat(9_000) + '\r' + lastFrame
    const history = '\ufffdpartial' + progress + table + progress + '\rpart'
    expect(compactTerminalHistory(history, 80)).toBe(lastFrame + table + lastFrame + '\rpart')
  })

  it('keeps a partial final redraw and a carry-over from the previous full frame', () => {
    expect(compactTerminalHistory('cut\rframe01\rframe02\rfra')).toBe('frame02\rfra')
    expect(compactTerminalHistory('cut\rframe01\rframe02\r')).toBe('frame02\r')
  })

  it('folds long variable-width progress, preserving the cursor for the next live write', () => {
    const redraws = '\rstep 1\rstep 22'.repeat(25_000)
    expect(compactTerminalHistory(redraws + '\rstep 100')).toBe('step 100')
    expect(compactTerminalHistory(redraws + '\rstep 99\rste')).toBe('step 99\rste')
    const uneven = redraws + '\rstep 100\rstep 7\rste'
    expect(compactTerminalHistory(uneven)).toBe('step 100\rstep 7\rste')
  })

  it('keeps wrapped variable-width redraws when the terminal is narrow', () => {
    const row = '\rphase 9\rphase 10\rphase 100\rstep'
    expect(compactTerminalHistory(row, 6)).toBe(row)
    expect(compactTerminalHistory(row, 9)).toBe('phase 100\rstep')
  })

  it.each([
    ['shorter redraws', '\r' + 'header'.padEnd(96) + ('\r' + 'step'.padEnd(40)).repeat(22_000) + '\rlast'],
    ['bell in a header', 'ready\x07\r\n' + '\rprogress'.repeat(22_000)],
    ['background and foreground', '\x1b[4;44mstart\r\n' + '\r\x1b[33mone\x1b[0m'.repeat(22_000) + '\r\x1b[32mtwo'],
    ['erase to end', '\r\x1b[Kprogress'.repeat(22_000) + '\rdone\x1b[0K'],
    ['erase entire row', '\r\x1b[2Kprogress'.repeat(22_000) + '\rpart'],
  ])('bounds the xterm input for %s independently of the number of overwritten frames', (_, raw) => {
    expect(raw.length).toBeGreaterThan(100_000)
    expect(compactTerminalHistory(raw, 180).length).toBeLessThan(256)
  })

  it('matches xterm cells, attributes and cursor before and after subsequent live writes', async () => {
    const rows = [
      'longer text\rshort\rfinal',
      '\rheader123\r\x1b[1;31mred\r\x1b[32mgreen\rxy',
      '\x1b[44mold contents\r\x1b[2K\x1b[33mstep\r\x1b[0m\rnext',
      '\r\x1b[41mabc\x1b[K\r\x1b[42mxy\x1b[0K\rx',
      '\rA\x1b[m\x1b[4m\r\x1b[3mB\x1b[0m\rC',
      'initial\rabc\rab\ra\r',
    ]
    for (const row of rows) {
      const input = '\x1b[4;43mstart\r\n' + row
      const compact = compactTerminalHistory(input, 20)
      for (const live of ['', 'Z\x1b[0m!\r\nlive']) {
        expect(await terminalState(compact + live, 20)).toEqual(await terminalState(input + live, 20))
      }
    }
    const wrapped = '\r123456789\x1b[2K\r123456789\x1b[2K\rx'
    expect(compactTerminalHistory(wrapped, 6)).toBe(wrapped)
  })

  it.each([
    'ordinary\r\nWindows text\r\n',
    '\x1b[1A\n\rframe01\rframe02',
    '\x1b]0;partial title\n\rframe01\rframe02',
    '\x1b[?7l\n\rframe01\rframe02',
    '\rKey\tValue\rA\told\rB\tnew',
    '\r一二三\r四五六\r七八九',
  ])('preserves output whose cursor or cell widths cannot be inferred: %j', text => {
    expect(compactTerminalHistory(text)).toBe(text)
  })
})

describe('createTerminalLogWriter', () => {
  it('reuses a dispatched empty reset but still cancels pending text from intermediate selections', () => {
    const writes: { text: string; done: () => void }[] = []
    const writer = createTerminalLogWriter((text, done) => writes.push({ text, done }))
    writer.replace('')
    writer.replace('abandoned')
    writer.replace('selected')
    writes[0].done()
    expect(writes.map(write => write.text)).toEqual(['\x18\x1bc', 'selected'])
    writer.replace('next')
    writes[1].done()
    expect(writes[2].text).toBe('\x18\x1bcnext')
  })

  it('drops all unsent text from the previous log and waits for the replacement to finish', () => {
    const writes: { text: string; done: () => void }[] = []
    const writer = createTerminalLogWriter((text, done) => writes.push({ text, done }))
    const abandoned = vi.fn()
    const ready = vi.fn()

    writer.replace('old'.repeat(50_000))
    writer.append('queued live text')
    writer.whenIdle(abandoned)
    expect(writes).toHaveLength(1)
    expect(writer.queuedChars).toBeGreaterThan(32 * 1024)

    writer.replace('selected log')
    writer.append(' + live text')
    writer.whenIdle(ready)
    writes[0].done()
    expect(writes[1].text).toBe('\x18\x1bcselected log')
    writes[1].done()
    expect(writes[2].text).toBe(' + live text')
    expect(ready).not.toHaveBeenCalled()
    writes[2].done()

    expect(writes).toHaveLength(3)
    expect(ready).toHaveBeenCalledOnce()
    expect(abandoned).not.toHaveBeenCalled()
    expect(writer.queuedChars).toBe(0)
  })

  it('releases queued output and callbacks when the terminal unmounts', () => {
    const writes: (() => void)[] = []
    const writer = createTerminalLogWriter((_text, done) => writes.push(done))
    const ready = vi.fn()
    writer.append('first')
    writer.append('pending')
    writer.whenIdle(ready)
    writer.dispose()
    writes[0]()
    expect(writes).toHaveLength(1)
    expect(ready).not.toHaveBeenCalled()
  })
})
